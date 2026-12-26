"""Unit tests for cluster_agent_reconcile — the orphaned-profile pruner.

Run: python3 -m unittest agents.platform.scripts.test_cluster_agent_reconcile

The safety-critical invariant under test: a profile is deleted ONLY on a definitive
GKE NotFound. Missing identity, transient errors, and reserved profiles are never
deleted.
"""

import json
import random
import time
from datetime import datetime, timezone
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_platforms  # noqa: E402
import cluster_agent_profile as cap  # noqa: E402
import cluster_agent_reconcile as rec  # noqa: E402


def _delete_each(names):
    """The prune's batch, forwarded to delete_profile one name at a time in the
    batch's order, so these tests' patches of delete_profile see every prune.
    delete_profiles itself is tested in test_cluster_agent_profile.py, and
    PruneBatchTest below checks the reconcile hands it the whole prune at once."""
    return {name: rec.delete_profile(name) or "deleted" for name in sorted(set(names))}


rec.delete_profiles = _delete_each

# The ScopeTest timing tests prove "these lookups overlapped" and "the run went on without
# this one" by synchronising with the stubbed lookups rather than timing them: a stub meets
# its peers at a Barrier, or blocks on an Event the test releases only after reconcile()
# has returned. Only a regression reaches either bound, so a loaded runner cannot fail a
# passing test; a sequential map breaks the barrier and a map that waits for a stalled
# lookup returns after it, both inside this ceiling rather than hanging the suite.
SYNC_FAILURE_TIMEOUT_SECONDS = 10.0
# How long a released worker gets to leave threading.enumerate() once the stub it was
# running has returned, before the test calls it a leaked thread.
THREAD_EXIT_DEADLINE_SECONDS = 5.0


class _Stall:
    """A stubbed lookup the test holds until after reconcile() has returned.

    ``hold()`` is the stub's body: it blocks on ``release`` and sets ``finished`` on the way
    out. The test releases it only once reconcile() has returned (``assert_run_went_on``),
    and cleanup releases it on a failing path so a failed assertion does not hold the worker
    into the next test. ``finished`` still unset at return is the proof the run went on
    without the lookup; a map that waited for it returns only after
    SYNC_FAILURE_TIMEOUT_SECONDS, with ``finished`` set and the lookup's result read.
    """

    def __init__(self, case: unittest.TestCase):
        self._case = case
        self.release = threading.Event()
        self.finished = threading.Event()
        case.addCleanup(self.release.set)

    def hold(self) -> None:
        self.release.wait(SYNC_FAILURE_TIMEOUT_SECONDS)
        self.finished.set()

    def assert_run_went_on(self, what: str) -> None:
        """Called once reconcile() has returned: the lookup is still held, then released."""
        self._case.assertFalse(self.finished.is_set(), f"the run waited out {what}")
        self.release.set()



# The relay helper runs in the sandbox, which no test has: every test starts from the
# gcloud path (the fallback when the helper cannot run), and the relay tests patch
# `_relay_reads` themselves.
_no_relay = mock.patch.object(rec, "_relay_reads", return_value=None)
_real_relay_reads = rec._relay_reads


def setUpModule():
    _no_relay.start()


def tearDownModule():
    _no_relay.stop()

def _identity(project="p", cluster="c", location="us-central1"):
    return {"project": project, "cluster": cluster, "location": location}


def _home_factory(root: Path, incomplete=frozenset()):
    """A ``profile_home`` stub over real directories.

    reconcile() reads the filesystem to tell a finished scaffold from one killed
    after the identity stamp, so these have to exist. Names in ``incomplete`` get
    the directory without the artifacts ``create_profile`` writes last. The
    kubeconfig is written here too, for ``_local_kubeconfig_landed`` to find --
    on a real install it is on the sandbox's volume, not this one.
    """
    made: set[str] = set()

    def factory(name: str) -> Path:
        home = root / name
        # Created once: a home the test's delete stub removed stays removed, so the
        # script's "is it still on disk" checks see what production would.
        if name not in made:
            made.add(name)
            home.mkdir(parents=True, exist_ok=True)
            if name not in incomplete:
                for artifact in (*rec.SCAFFOLD_ARTIFACTS, rec.KUBECONFIG_ARTIFACT):
                    (home / artifact).touch()
        return home

    return factory


def _listing(clusters):
    """What `_list_project` returns for a stubbed cluster list: the list and its outcome."""
    if clusters is None:
        return None, rec.OUTCOME_UNREACHABLE
    return clusters, rec.OUTCOME_OK


def _local_kubeconfig_landed(path: Path) -> bool:
    """A ``kubeconfig_landed`` stub that answers from this filesystem.

    The real one asks the sandbox over SSH. Patching it keeps these tests off
    that path and off whatever HERMES_SANDBOX_* happens to be set in the
    environment running them.
    """
    return path.exists()


class HomesMixin(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.homes = Path(self._tmp.name)
        # Answer the kubeconfig question from this filesystem for every test in
        # these classes. The real one asks the sandbox over SSH, so leaving it
        # in place would make the result depend on the environment running the
        # suite. IncompleteScaffoldTest patches it again, per test, to say what
        # the sandbox answered.
        landed = mock.patch.object(rec, "kubeconfig_landed", side_effect=_local_kubeconfig_landed)
        landed.start()
        self.addCleanup(landed.stop)
        # The scope snapshot is written beside the profiles; keep it in the temp dir, and
        # start every test from no declared scope.
        env = mock.patch.dict(os.environ, {"HERMES_HOME": self._tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(rec.SCOPE_FILE_ENV, None)


class ReconcileTest(HomesMixin):
    def _run(self, profiles, identities, existence, dry_run=False):
        """Drive reconcile() with stubbed enumeration/identity/liveness/delete.

        identities: name -> identity dict or None
        existence:  name -> True/False/None (cluster exists / gone / unknown)
        Returns (report, list_of_deleted_names).
        """
        deleted: list[str] = []
        # _project_source() -> None disables the CREATE direction, isolating the prune behavior
        # under test (and avoiding any real metadata/gcloud calls).
        with mock.patch.object(rec, "_project_source", return_value=(None, True)), \
             mock.patch.object(rec, "list_profiles", return_value=profiles), \
             mock.patch.object(rec, "profile_home", side_effect=_home_factory(self.homes)), \
             mock.patch.object(rec, "read_cluster_identity", side_effect=lambda home: identities[home.name]), \
             mock.patch.object(rec, "_cluster_exists", side_effect=lambda **kw: existence[_name_for(kw, identities)]), \
             mock.patch.object(rec, "delete_profile", side_effect=deleted.append):
            report = rec.reconcile(dry_run=dry_run)
        return report, deleted

    def test_orphan_deleted_live_kept(self):
        profiles = ["cluster-a", "cluster-b"]
        identities = {"cluster-a": _identity(cluster="a"), "cluster-b": _identity(cluster="b")}
        existence = {"cluster-a": False, "cluster-b": True}  # a is gone, b is live
        report, deleted = self._run(profiles, identities, existence)
        self.assertEqual(deleted, ["cluster-a"])
        self.assertEqual(report["pruned"], ["cluster-a"])
        self.assertEqual(report["kept"], ["cluster-b"])

    def test_transient_error_never_deletes(self):
        # The critical safety case: an inconclusive liveness check must NOT prune.
        profiles = ["cluster-a"]
        identities = {"cluster-a": _identity(cluster="a")}
        existence = {"cluster-a": None}  # unknown (auth/network/timeout)
        report, deleted = self._run(profiles, identities, existence)
        self.assertEqual(deleted, [])
        self.assertEqual(report["pruned"], [])
        self.assertEqual(report["skipped_error"], ["cluster-a"])

    def test_missing_identity_skipped(self):
        profiles = ["cluster-a"]
        identities = {"cluster-a": None}  # unreadable/absent cluster_identity
        existence: dict = {}
        report, deleted = self._run(profiles, identities, existence)
        self.assertEqual(deleted, [])
        self.assertEqual(report["skipped_no_identity"], ["cluster-a"])

    def test_dry_run_deletes_nothing_but_reports(self):
        profiles = ["cluster-a"]
        identities = {"cluster-a": _identity(cluster="a")}
        existence = {"cluster-a": False}  # gone
        report, deleted = self._run(profiles, identities, existence, dry_run=True)
        self.assertEqual(deleted, [])            # delete_profile never called
        self.assertEqual(report["pruned"], ["cluster-a"])  # still reported as would-prune


def _name_for(identity_kwargs, identities):
    """Reverse-map an identity dict back to its profile name for the existence stub.

    The prune's describe passes a `timeout` the identity does not carry; it is not
    part of the identity.
    """
    identity = {k: v for k, v in identity_kwargs.items() if k != "timeout"}
    for name, ident in identities.items():
        if ident == identity:
            return name
    raise KeyError(identity_kwargs)


class PruneBatchTest(HomesMixin):
    """The reconcile hands its whole prune to delete_profiles in one call (#4574)."""

    def test_every_pruned_name_goes_in_one_batch(self):
        profiles = ["cluster-a", "cluster-b", "cluster-c", "cluster-live"]
        identities = {n: _identity(cluster=n.split("-", 1)[1]) for n in profiles}
        existence = {"cluster-a": False, "cluster-b": False, "cluster-c": False, "cluster-live": True}
        batches = []
        with mock.patch.object(rec, "delete_profiles", side_effect=lambda names: batches.append(list(names)) or {}):
            report, deleted = ReconcileTest._run(self, profiles, identities, existence)
        self.assertEqual(batches, [["cluster-a", "cluster-b", "cluster-c"]])
        self.assertEqual(deleted, [])  # not one delete_profile per name
        self.assertEqual(sorted(report["pruned"]), ["cluster-a", "cluster-b", "cluster-c"])

    def test_a_dry_run_deletes_nothing(self):
        profiles = ["cluster-a"]
        identities = {"cluster-a": _identity(cluster="a")}
        with mock.patch.object(rec, "delete_profiles", side_effect=AssertionError("a dry run deleted")):
            report, _ = ReconcileTest._run(self, profiles, identities, {"cluster-a": False}, dry_run=True)
        self.assertEqual(report["pruned"], ["cluster-a"])

class CreateDirectionTest(HomesMixin):
    def test_creates_missing_including_the_management_cluster(self):
        # "mgmt" is the cluster this pod runs on. It used to be excluded by name via the
        # metadata server; it is now managed like any other, because the triage session for
        # an event on it is created on its own profile and there would otherwise be none.
        created: list = []
        with mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=_listing([
                 ("p", "alpha", "us-central1"),   # no profile -> CREATE
                 ("p", "beta", "us-central1"),    # already has a profile -> skip
                 ("p", "mgmt", "us-central1"),    # the management cluster -> CREATE too
             ])), \
             mock.patch.object(rec, "list_profiles", return_value=["cluster-beta"]), \
             mock.patch.object(rec, "profile_home", side_effect=_home_factory(self.homes)), \
             mock.patch.object(rec, "read_cluster_identity",
                               side_effect=lambda home: {"project": "p", "cluster": "beta", "location": "us-central1"}), \
             mock.patch.object(rec, "_cluster_exists", return_value=True), \
             mock.patch.object(rec, "delete_profile"), \
             mock.patch.object(rec, "create_profile",
                               side_effect=lambda pr, c, l: created.append((pr, c, l)) or f"cluster-{c}"):
            report = rec.reconcile(dry_run=False)
        self.assertEqual(created, [("p", "alpha", "us-central1"), ("p", "mgmt", "us-central1")])
        self.assertEqual(report["created"], ["cluster-alpha", "cluster-mgmt"])
        self.assertEqual(report["kept"], ["cluster-beta"])

    def test_an_excluded_cluster_loses_the_profile_it_already_has(self):
        # RECONCILE_EXCLUDE is now the only opt-out, so it has to prune as well as skip:
        # adding a name after the fact must remove the profile, not leave it orphaned.
        deleted: list[str] = []
        with mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "EXTRA_EXCLUDE", {"skipme"}), \
             mock.patch.object(rec, "_list_project", return_value=_listing([("p", "skipme", "us-central1")])), \
             mock.patch.object(rec, "list_profiles", return_value=["cluster-skipme"]), \
             mock.patch.object(rec, "profile_home", side_effect=_home_factory(self.homes)), \
             mock.patch.object(rec, "read_cluster_identity",
                               side_effect=lambda home: {"project": "p", "cluster": "skipme", "location": "us-central1"}), \
             mock.patch.object(rec, "_cluster_exists", return_value=True), \
             mock.patch.object(rec, "create_profile", side_effect=AssertionError("must not create an excluded cluster")), \
             mock.patch.object(rec, "delete_profile", side_effect=deleted.append):
            report = rec.reconcile(dry_run=False)
        self.assertEqual(deleted, ["cluster-skipme"])
        self.assertEqual(report["pruned"], ["cluster-skipme"])

    def test_extra_exclude_names_skipped(self):
        created: list = []
        with mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "EXTRA_EXCLUDE", {"skipme"}), \
             mock.patch.object(rec, "_list_project", return_value=_listing([
                 ("p", "keep", "us-central1"), ("p", "skipme", "us-central1")])), \
             mock.patch.object(rec, "list_profiles", return_value=[]), \
             mock.patch.object(rec, "profile_home", side_effect=_home_factory(self.homes)), \
             mock.patch.object(rec, "read_cluster_identity", return_value=None), \
             mock.patch.object(rec, "_cluster_exists", return_value=True), \
             mock.patch.object(rec, "delete_profile"), \
             mock.patch.object(rec, "create_profile", side_effect=lambda pr, c, l: created.append(c) or f"cluster-{c}"):
            rec.reconcile(dry_run=False)
        self.assertEqual(created, ["keep"])  # skipme excluded via RECONCILE_EXCLUDE


class IncompleteScaffoldTest(HomesMixin):
    """A scaffold killed after the identity stamp must be finished, not adopted.

    The bootstrap gate runs this script under a timeout and Python SIGKILLs on
    expiry. ``create_profile`` writes ``cluster_identity`` into ``config.yaml``
    before it fetches the kubeconfig and writes ``USER.md``, so a kill in that
    window leaves a home that reads as managed: CREATE would skip the cluster and
    PRUNE would keep it, stranding the profile for the life of the volume.
    """

    def _reconcile(self, incomplete):
        created: list = []
        with mock.patch.object(rec, "kubeconfig_landed", side_effect=_local_kubeconfig_landed), \
             mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=_listing([("p", "beta", "us-central1")])), \
             mock.patch.object(rec, "list_profiles", return_value=["cluster-beta"]), \
             mock.patch.object(rec, "profile_home",
                               side_effect=_home_factory(self.homes, incomplete=incomplete)), \
             mock.patch.object(rec, "read_cluster_identity", side_effect=lambda home: _identity(cluster="beta")), \
             mock.patch.object(rec, "_cluster_exists", return_value=True), \
             mock.patch.object(rec, "delete_profile", side_effect=AssertionError("must never prune a live cluster")), \
             mock.patch.object(rec, "create_profile",
                               side_effect=lambda pr, c, l: created.append(c) or f"cluster-{c}"):
            report = rec.reconcile(dry_run=False)
        return report, created

    def test_a_half_scaffolded_profile_is_recreated(self):
        report, created = self._reconcile(incomplete={"cluster-beta"})
        self.assertEqual(created, ["beta"])
        self.assertEqual(report["incomplete"], ["cluster-beta"])

    def test_a_finished_profile_is_left_alone(self):
        report, created = self._reconcile(incomplete=frozenset())
        self.assertEqual(created, [])
        self.assertEqual(report["incomplete"], [])
        self.assertEqual(report["kept"], ["cluster-beta"])

    def test_scaffold_gaps_names_what_is_missing(self):
        home = self.homes / "cluster-beta"
        home.mkdir()
        with mock.patch.object(rec, "kubeconfig_landed", side_effect=_local_kubeconfig_landed):
            self.assertEqual(rec._scaffold_gaps(home), ["kubeconfig.yaml", "USER.md"])
            (home / "kubeconfig.yaml").touch()
            self.assertEqual(rec._scaffold_gaps(home), ["USER.md"])
            (home / "USER.md").touch()
            self.assertEqual(rec._scaffold_gaps(home), [])

    def test_a_kubeconfig_only_the_sandbox_can_see_is_not_a_gap(self):
        """The regression the sandbox split introduces.

        With a sandbox, `gcloud container clusters get-credentials` runs in the
        shell pod and writes to the shell pod's volume. Stat'ing the path on
        this pod finds nothing, so every profile would read as half-scaffolded
        on every hourly tick: the whole fleet re-scaffolded, and a credential
        re-fetched per cluster, forever.
        """
        home = self.homes / "cluster-beta"
        home.mkdir()
        (home / "USER.md").touch()
        # Nothing at home/kubeconfig.yaml on this filesystem; the sandbox has it.
        with mock.patch.object(rec, "kubeconfig_landed", return_value=True) as landed:
            self.assertEqual(rec._scaffold_gaps(home), [])
        self.assertEqual(landed.call_args.args[0], home / "kubeconfig.yaml")

    def test_a_sandbox_that_cannot_answer_reads_as_a_gap(self):
        """kubeconfig_landed returns False when it cannot ask, and that must count.

        A recreated sandbox PVC is exactly this: the profile is on the gateway's
        volume, its credential is not, and re-scaffolding is the repair.
        """
        home = self.homes / "cluster-beta"
        home.mkdir()
        (home / "USER.md").touch()
        with mock.patch.object(rec, "kubeconfig_landed", return_value=False):
            self.assertEqual(rec._scaffold_gaps(home), ["kubeconfig.yaml"])


class AllClustersTest(unittest.TestCase):
    """A failed `gcloud list` must be loud and must not look like an empty project."""

    def test_parses_name_and_location(self):
        done = subprocess.CompletedProcess([], 0, stdout="a us-central1\nb europe-west1\n")
        with mock.patch.object(rec.subprocess, "run", return_value=done):
            self.assertEqual(
                rec._list_project("p")[0],
                [("p", "a", "us-central1"), ("p", "b", "europe-west1")],
            )

    def test_gcloud_failure_is_logged_with_stderr_not_silently_empty(self):
        # Without check=True this path returns a 0-length stdout and no log at all,
        # which the CREATE pass cannot tell apart from "the project has no clusters".
        err = subprocess.CalledProcessError(
            1, ["gcloud"], stderr="ERROR: (gcloud) Reauthentication required."
        )
        with mock.patch.object(rec.subprocess, "run", side_effect=err), \
             mock.patch.object(rec, "log") as logged:
            self.assertIsNone(rec._list_project("p")[0])
        self.assertIn("Reauthentication required", " ".join(str(c) for c in logged.call_args_list))

    def test_uses_check_true_so_nonzero_exit_cannot_pass_silently(self):
        seen = {}
        with mock.patch.object(rec.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout="")
            rec._list_project("p")[0]
            seen = run.call_args.kwargs
        self.assertTrue(seen.get("check"), "gcloud list must run with check=True")

    def test_timeout_degrades_to_empty_and_logs(self):
        with mock.patch.object(rec.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(["gcloud"], 120)), \
             mock.patch.object(rec, "log") as logged:
            self.assertIsNone(rec._list_project("p")[0])
        self.assertTrue(logged.called)


class IncompleteListingTest(unittest.TestCase):
    """gcloud exits 0 on a `clusters list` some locations did not answer, lists the clusters
    it reached, and says which locations were silent on stderr (#10388). The warning text is
    the one the fleet-audit collectors' fixtures carry (fleet_drift's ZONE_TIMEOUT_MARKER)."""

    ONE_ZONE = "WARNING: The following zones did not respond: us-central1-b. List results may be incomplete.\n"
    SEVERAL = ("WARNING: The following zones did not respond: "
               "[us-central1-a, us-central1-b]. List results may be incomplete.\n")
    REGION = "WARNING: The following zones did not respond: us-east1, europe-west1-c. List results may be incomplete.\n"

    def _listed(self, stderr, stdout="a us-central1-a\nb europe-west1\n"):
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=stderr)
        with mock.patch.object(rec.subprocess, "run", return_value=done):
            return rec._list_project("p")

    def test_the_zone_warning_on_exit_zero_is_an_incomplete_listing_with_its_locations(self):
        for stderr, missing in ((self.ONE_ZONE, ("us-central1-b",)),
                                (self.SEVERAL, ("us-central1-a", "us-central1-b")),
                                (self.REGION, ("europe-west1-c", "us-east1"))):
            with self.subTest(stderr=stderr):
                listing = self._listed(stderr)
                clusters, outcome = listing
                # The clusters that did answer are kept, and the project still listed.
                self.assertEqual([("p", "a", "us-central1-a"), ("p", "b", "europe-west1")], clusters)
                self.assertEqual(rec.OUTCOME_OK, outcome)
                self.assertEqual(missing, listing.missing_locations)

    def test_a_warning_that_names_no_location_is_still_incomplete(self):
        listing = self._listed("WARNING: zone did not respond\n")
        self.assertEqual((), listing.missing_locations)

    def test_only_location_shaped_tokens_after_the_marker_are_read(self):
        # Another "did not respond" warning is still read as incomplete, but nothing after the
        # marker that is not a GCP location is taken for one (review L2).
        metadata = "WARNING: The metadata server did not respond; using cached creds in /tmp/gcloud-config.\n"
        self.assertEqual((), self._listed(metadata).missing_locations)
        lowercase = "WARNING: The following zones did not respond: us-central1-b. list results may be incomplete-ish.\n"
        self.assertEqual(("us-central1-b",), self._listed(lowercase).missing_locations)

    def test_the_location_shape_takes_real_regions_and_zones(self):
        names = ("us-central1", "us-central1-b", "europe-west1", "europe-west1-c", "northamerica-northeast1",
                 "northamerica-northeast1-a", "me-central2", "me-central2-b", "asia-southeast1", "us-east5-a",
                 "southamerica-east1", "africa-south1-c")
        stderr = f"WARNING: The following zones did not respond: {', '.join(names)}. List results may be incomplete.\n"
        self.assertEqual(tuple(sorted(names)), self._listed(stderr).missing_locations)

    def test_the_location_shape_takes_universe_locations(self):
        # A sovereign or universe install's locations carry a `u-` prefix (api_policy.GKE_LOCATION).
        names = ("u-region-north1", "u-region-north1-a", "us-central1-b")
        stderr = f"WARNING: The following zones did not respond: {', '.join(names)}. List results may be incomplete.\n"
        self.assertEqual(tuple(sorted(names)), self._listed(stderr).missing_locations)
        only = "WARNING: The following zones did not respond: u-region-north1-a. List results may be incomplete.\n"
        self.assertEqual(("u-region-north1-a",), self._listed(only).missing_locations)

    def test_a_dotted_hostname_after_the_marker_is_not_a_location(self):
        for stderr in ("WARNING: The endpoint did not respond: container-v1.googleapis.com\n",
                       "WARNING: Backend did not respond at us-central1.googleapis.com\n"):
            with self.subTest(stderr=stderr):
                self.assertEqual((), self._listed(stderr).missing_locations)
        # A sentence-ending period still ends a location.
        self.assertEqual(("us-central1-b",), self._listed(self.ONE_ZONE).missing_locations)

    def test_an_unrelated_warning_or_none_is_a_complete_listing(self):
        for stderr in ("", None, "WARNING: Accessing a Kubernetes Engine cluster requires the kubernetes "
                       "commandline client [kubectl].\n"):
            with self.subTest(stderr=stderr):
                self.assertIsNone(self._listed(stderr).missing_locations)

    def test_the_relays_missing_zones_is_an_incomplete_listing(self):
        row = {"status": 200, "clusters": [["a", "us-central1-a"]], "missingZones": ["us-central1-f", "us-central1-b"]}
        listing = rec._read_list("p", row)
        self.assertEqual(([("p", "a", "us-central1-a")], rec.OUTCOME_OK), listing)
        self.assertEqual(("us-central1-b", "us-central1-f"), listing.missing_locations)
        for row in ({"status": 200, "clusters": [], "missingZones": []}, {"status": 200, "clusters": []}):
            with self.subTest(row=row):
                self.assertIsNone(rec._read_list("p", row).missing_locations)

    def test_a_malformed_missing_zones_is_incomplete_with_unknown_locations(self):
        # The relay said something about missing zones that can't be read: not complete, and no
        # location made up from a string's characters (review L1).
        for missing in ("us-central1-b", [1, 2], ["us-central1-b", 3], {"zone": "us-central1-b"}, 7):
            with self.subTest(missing=missing):
                listing = rec._read_list("p", {"status": 200, "clusters": [["a", "us-central1-a"]],
                                               "missingZones": missing})
                self.assertEqual(([("p", "a", "us-central1-a")], rec.OUTCOME_OK), listing)
                self.assertEqual((), listing.missing_locations)

    def test_the_create_pass_creates_what_came_back_and_logs_the_silent_locations(self):
        created: list = []
        logged: list = []
        listing = rec.ClusterListing([("p", "alpha", "us-central1-a")], rec.OUTCOME_OK, ["us-central1-b"])
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with mock.patch.dict(os.environ, {"HERMES_HOME": tmp}), \
             mock.patch.object(rec, "list_profiles", return_value=[]), \
             mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=listing), \
             mock.patch.object(rec, "create_profile",
                               side_effect=lambda pr, c, l: created.append((pr, c, l)) or f"cluster-{c}"), \
             mock.patch.object(rec, "log", side_effect=logged.append):
            report = rec.reconcile(dry_run=False)
        self.assertEqual([("p", "alpha", "us-central1-a")], created)
        self.assertTrue(report["create_pass_ran"])
        self.assertEqual(rec.OUTCOME_OK, report["projects"]["p"])
        silent = [line for line in logged if "us-central1-b" in line]
        self.assertEqual(1, len(silent), logged)
        self.assertIn("did not respond", silent[0])


class CreatePassSignalTest(unittest.TestCase):
    """`create_pass_ran` is the only honest answer to "is the roster reconciled?".

    Everything in this script is caught and logged so the cron path always exits 0,
    which leaves the exit code saying nothing. The bootstrap scan gate has to know
    the difference: filing its sweep against a roster the CREATE pass never touched
    produces a solo audit that `.bootstrap_scan_filed` then makes permanent.
    """

    def _reconcile(self, clusters):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"HERMES_HOME": tmp}), \
             mock.patch.object(rec, "list_profiles", return_value=[]), \
             mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=_listing(clusters)), \
             mock.patch.object(rec, "log"):
            return rec.reconcile(dry_run=True)

    def test_an_empty_project_still_counts_as_reconciled(self):
        self.assertTrue(self._reconcile([])["create_pass_ran"])

    def test_a_failed_cluster_list_does_not(self):
        self.assertFalse(self._reconcile(None)["create_pass_ran"])

    def test_an_unresolvable_project_does_not(self):
        with mock.patch.object(rec, "list_profiles", return_value=[]), \
             mock.patch.object(rec, "_project_source", return_value=(None, True)), \
             mock.patch.object(rec, "log"):
            self.assertFalse(rec.reconcile(dry_run=True)["create_pass_ran"])

    def test_the_flag_turns_a_skipped_create_pass_into_an_exit_code(self):
        with mock.patch.object(rec, "reconcile", return_value={"create_pass_ran": False}), \
             mock.patch.object(rec.sys, "argv", ["x", "--require-create-pass"]), \
             mock.patch.object(rec, "log"):
            with self.assertRaises(SystemExit) as caught:
                rec.main()
        self.assertEqual(caught.exception.code, rec.EXIT_CREATE_PASS_SKIPPED)

    def test_without_the_flag_the_cron_path_still_exits_zero(self):
        with mock.patch.object(rec, "reconcile", return_value={"create_pass_ran": False}), \
             mock.patch.object(rec.sys, "argv", ["x"]), \
             mock.patch.object(rec, "_notify"), \
             mock.patch.object(rec, "log"):
            self.assertIsNone(rec.main())

    def test_a_failed_create_is_recorded_rather_than_only_logged(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with mock.patch.dict(os.environ, {"HERMES_HOME": tmp}), \
             mock.patch.object(rec, "list_profiles", return_value=[]), \
             mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=_listing([("p", "alpha", "us-central1")])), \
             mock.patch.object(rec, "create_profile", side_effect=SystemExit("no credentials")), \
             mock.patch.object(rec, "log"):
            report = rec.reconcile(dry_run=False)
        self.assertEqual(report["create_failed"], ["alpha/us-central1"])
        self.assertEqual(report["created"], [])

    def _main(self, report, argv=("x", "--require-create-pass")):
        """Run main() over a hand-built report; returns the exit code or None."""
        with mock.patch.object(rec, "reconcile", return_value=report), \
             mock.patch.object(rec.sys, "argv", list(argv)), \
             mock.patch.object(rec, "_notify"), \
             mock.patch.object(rec, "log"):
            try:
                rec.main()
            except SystemExit as e:
                return e.code
        return None

    def test_the_flag_fails_when_the_pass_ran_but_every_create_did(self):
        # The half-built home a failed create leaves behind is worse than no profile:
        # the gate would file its one-shot sweep and fan a card out to a profile with
        # no kubeconfig.
        code = self._main({"create_pass_ran": True, "created": [],
                           "create_failed": ["alpha/us-central1"]})
        self.assertEqual(code, rec.EXIT_CREATE_PASS_SKIPPED)

    def test_one_failed_create_among_several_still_reconciles(self):
        # Holding the whole fleet report back for one unscaffoldable cluster buys
        # nothing: the cause is often permanent, and the sweep records it as a gap.
        self.assertIsNone(self._main({"create_pass_ran": True, "created": ["cluster-beta"],
                                      "create_failed": ["alpha/us-central1"]}))

    def test_a_failure_against_an_already_populated_roster_still_reconciles(self):
        self.assertIsNone(self._main({"create_pass_ran": True, "created": [],
                                      "kept": ["cluster-beta"],
                                      "create_failed": ["alpha/us-central1"]}))

    def test_the_wreckage_of_a_failed_create_does_not_count_as_a_roster(self):
        # Tick 2 of the same permanent failure: PRUNE keeps the half-built home the
        # step-2b identity stamp left behind, so `kept` is non-empty while the roster
        # is no more usable than it was on tick 1.
        code = self._main({"create_pass_ran": True, "created": [],
                           "kept": ["cluster-alpha"], "incomplete": ["cluster-alpha"],
                           "create_failed": ["alpha/us-central1"]})
        self.assertEqual(code, rec.EXIT_CREATE_PASS_SKIPPED)

    def test_a_scaffolded_profile_alongside_a_broken_one_still_reconciles(self):
        self.assertIsNone(self._main({"create_pass_ran": True, "created": [],
                                      "kept": ["cluster-alpha", "cluster-beta"],
                                      "incomplete": ["cluster-alpha"],
                                      "create_failed": ["alpha/us-central1"]}))

    def test_the_cron_path_exits_zero_even_when_every_create_failed(self):
        # The hourly producer must never exit non-zero; only --require-create-pass
        # turns a bad roster into an exit code.
        self.assertIsNone(self._main({"create_pass_ran": True, "created": [],
                                      "create_failed": ["alpha/us-central1"]}, argv=("x",)))

    def test_a_failed_create_alone_does_not_post_to_chat(self):
        # It repeats every run until the cause is fixed, and during onboarding the gate
        # re-runs this script every minute.
        with mock.patch.object(rec, "reconcile",
                               return_value={"create_pass_ran": True, "created": [],
                                             "create_failed": ["alpha/us-central1"]}), \
             mock.patch.object(rec.sys, "argv", ["x"]), \
             mock.patch.object(rec, "_notify") as notify, \
             mock.patch.object(rec, "log"):
            rec.main()
        notify.assert_not_called()

    def test_a_failed_create_is_named_when_a_message_goes_out_anyway(self):
        with mock.patch.object(rec, "reconcile",
                               return_value={"create_pass_ran": True,
                                             "created": ["cluster-beta"],
                                             "create_failed": ["alpha/us-central1"]}), \
             mock.patch.object(rec.sys, "argv", ["x"]), \
             mock.patch.object(rec, "_notify") as notify, \
             mock.patch.object(rec, "log"):
            rec.main()
        self.assertIn("alpha/us-central1", notify.call_args[0][0])


class ExclusiveRunTest(unittest.TestCase):
    """Two schedules run this script, and the cron lock is per job id.

    The hourly `cluster-agent-reconcile` job and the bootstrap scan gate (every
    minute until the roster is usable) would otherwise call create_profile and
    delete_profile against the same profile homes concurrently.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.dict(rec.os.environ, {"HERMES_HOME": self._tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _hold_the_lock(self):
        import fcntl
        handle = open(Path(self._tmp.name) / rec.RECONCILE_LOCK, "w")
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.addCleanup(handle.close)

    def test_the_second_run_does_not_reconcile(self):
        self._hold_the_lock()
        with mock.patch.object(rec, "reconcile", side_effect=AssertionError("must not run")), \
             mock.patch.object(rec.sys, "argv", ["x"]), \
             mock.patch.object(rec, "log"):
            self.assertIsNone(rec.main())  # the cron producer still exits 0

    def test_the_gate_is_told_to_retry_rather_than_that_the_roster_failed(self):
        self._hold_the_lock()
        with mock.patch.object(rec, "reconcile", side_effect=AssertionError("must not run")), \
             mock.patch.object(rec.sys, "argv", ["x", "--require-create-pass"]), \
             mock.patch.object(rec, "log"):
            with self.assertRaises(SystemExit) as caught:
                rec.main()
        self.assertEqual(caught.exception.code, rec.EXIT_ALREADY_RUNNING)
        self.assertNotEqual(rec.EXIT_ALREADY_RUNNING, rec.EXIT_CREATE_PASS_SKIPPED)

    def test_an_uncontended_run_proceeds(self):
        with mock.patch.object(rec, "reconcile", return_value={"create_pass_ran": True}), \
             mock.patch.object(rec.sys, "argv", ["x", "--require-create-pass"]), \
             mock.patch.object(rec, "_notify"), \
             mock.patch.object(rec, "log"):
            self.assertIsNone(rec.main())


class ListProfilesReservedTest(unittest.TestCase):
    def test_reserved_profiles_excluded(self):
        base = Path(tempfile.mkdtemp()) / "profiles"
        for name in ("default", "platform", "cluster-a", "cluster-b"):
            (base / name).mkdir(parents=True)
        (base / "a-file").write_text("not a dir")
        with mock.patch.object(cap, "PROFILES_BASE", base):
            self.assertEqual(cap.list_profiles(), ["cluster-a", "cluster-b"])


class ClusterExistsTest(unittest.TestCase):
    def _stub(self, **kw):
        return mock.patch.object(rec.subprocess, "run", **kw)

    def test_exists_true_on_success(self):
        with self._stub(return_value=mock.Mock(stdout='{"status":"RUNNING"}')):
            self.assertIs(rec._cluster_exists("p", "c", "us-central1"), True)

    def test_false_on_notfound(self):
        err = subprocess.CalledProcessError(1, "gcloud", stderr="Error: (gcloud) ... NotFound: 404")
        with self._stub(side_effect=err):
            self.assertIs(rec._cluster_exists("p", "c", "us-central1"), False)

    def test_unknown_on_other_error(self):
        err = subprocess.CalledProcessError(1, "gcloud", stderr="PERMISSION_DENIED: caller lacks access")
        with self._stub(side_effect=err):
            self.assertIsNone(rec._cluster_exists("p", "c", "us-central1"))

    def test_unknown_on_timeout(self):
        with self._stub(side_effect=subprocess.TimeoutExpired("gcloud", 30)):
            self.assertIsNone(rec._cluster_exists("p", "c", "us-central1"))

    def test_the_describe_tells_the_shim_a_deadline_under_which_no_retry_fits(self):
        # The cap holds no admission wait, but the watermark gate's 429 is answered
        # at once and the shim's default admits three or four of its waits, so the
        # describe passes its cap less the broker's gcloud run bound: 0 at the
        # default and at any prune budget under the run bound, and the gate's
        # refusal is logged with its reason instead of as a timeout.
        client = rec.credential_proxy_client
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="{}")) as run:
            self.assertIs(rec._cluster_exists("p", "c", "us-central1"), True)
        self.assertEqual(run.call_args.kwargs["timeout"], rec.DESCRIBE_TIMEOUT_SECONDS)
        deadline = max(0, rec.DESCRIBE_TIMEOUT_SECONDS - rec.BROKER_GCLOUD_RUN_SECONDS)
        self.assertEqual({client.RETRY_DEADLINE_ENV: str(deadline)}, run.call_args.kwargs["remote_env"])
        self.assertEqual("0", run.call_args.kwargs["remote_env"][client.RETRY_DEADLINE_ENV])
        shortest = client.BROKER_ADMISSION_WAIT_SECONDS + client.RETRY_JITTER_FLOOR * client.RETRY_BACKOFF_BASE_SECONDS
        self.assertGreater(shortest, deadline)
        self.assertIsNone(client.retry_wait(1, 0.0, None, random.Random(1), lambda: 0.0, deadline=float(deadline)))
        # The gate's shortest wait, half a 5 s Retry-After, does not fit it either.
        self.assertIsNone(client.retry_wait(1, 0.0, "5", random.Random(1), lambda: 0.0, deadline=float(deadline)))
        # A describe under the prune budget derives the deadline from the cap it is given.
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="{}")) as run:
            rec._cluster_exists("p", "c", "us-central1", timeout=7.5)
        self.assertEqual({client.RETRY_DEADLINE_ENV: "0"}, run.call_args.kwargs["remote_env"])
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="{}")) as run:
            rec._cluster_exists("p", "c", "us-central1", timeout=rec.BROKER_GCLOUD_RUN_SECONDS + 20)
        self.assertEqual({client.RETRY_DEADLINE_ENV: "20"}, run.call_args.kwargs["remote_env"])


class ReadClusterIdentityTest(unittest.TestCase):
    def _write(self, text):
        home = Path(tempfile.mkdtemp())
        (home / "config.yaml").write_text(text, encoding="utf-8")
        return home

    def test_valid(self):
        home = self._write(
            "cluster_identity:\n  project: proj\n  cluster: clus\n  location: us-central1\n"
        )
        self.assertEqual(
            cap.read_cluster_identity(home),
            {"project": "proj", "cluster": "clus", "location": "us-central1"},
        )

    def test_missing_file(self):
        self.assertIsNone(cap.read_cluster_identity(Path(tempfile.mkdtemp())))

    def test_missing_block(self):
        self.assertIsNone(cap.read_cluster_identity(self._write("model:\n  provider: custom\n")))

    def test_incomplete_block(self):
        self.assertIsNone(
            cap.read_cluster_identity(self._write("cluster_identity:\n  project: proj\n  cluster: clus\n"))
        )


class NotificationGatingTest(unittest.TestCase):
    def _main_with(self, report, argv):
        with mock.patch.object(rec, "reconcile", return_value=report), \
             mock.patch.object(rec, "_notify") as notify, \
             mock.patch.object(sys, "argv", argv):
            rec.main()
        return notify

    def _report(self, pruned=None, skipped_error=None):
        return {
            "pruned": pruned or [],
            "kept": [],
            "skipped_no_identity": [],
            "skipped_error": skipped_error or [],
        }

    def test_notifies_when_pruned(self):
        notify = self._main_with(self._report(pruned=["cluster-a"]), ["prog"])
        notify.assert_called_once()

    def test_silent_when_nothing_pruned(self):
        # Inconclusive errors alone must not spam chat every hour.
        notify = self._main_with(self._report(skipped_error=["cluster-a"]), ["prog"])
        notify.assert_not_called()

    def test_dry_run_never_notifies(self):
        notify = self._main_with(self._report(pruned=["cluster-a"]), ["prog", "--dry-run"])
        notify.assert_not_called()


class NotifyTargetTest(unittest.TestCase):
    """Where _notify sends. Regression cover for #989, where it sent to the
    literal `google_chat` and a Slack-only install heard nothing at all."""

    def _sends(self, platforms, run=None):
        """Run _notify with a stubbed resolver; return the `--to` value of each send."""
        with mock.patch.object(rec, "enabled_chat_platforms", return_value=platforms), \
             mock.patch.object(rec.subprocess, "run", side_effect=run) as sub:
            rec._notify("hello")
        return [call.args[0][3] for call in sub.call_args_list]

    def test_posts_to_every_resolved_platform(self):
        self.assertEqual(self._sends(["google_chat", "slack"]), ["google_chat", "slack"])

    def test_slack_only_install_gets_the_summary(self):
        # The reported bug: this used to send to google_chat regardless, and the
        # failure was swallowed into a log line on a run that still exits 0.
        self.assertEqual(self._sends(["slack"]), ["slack"])

    def test_one_platform_failing_does_not_cost_the_other_the_summary(self):
        def run(cmd, **kwargs):
            if cmd[3] == "google_chat":
                raise subprocess.CalledProcessError(1, cmd, stderr="no home channel")
            return mock.DEFAULT

        self.assertEqual(self._sends(["google_chat", "slack"], run=run),
                         ["google_chat", "slack"])

    def test_the_message_is_the_same_on_every_platform(self):
        # Asserts the whole argv of every call, not the set of messages: a set is
        # equally satisfied by one send, so the set form passed against the
        # pre-#989 `--to google_chat` and pinned nothing this class exists to pin.
        with mock.patch.object(rec, "enabled_chat_platforms", return_value=["google_chat", "slack"]), \
             mock.patch.object(rec.subprocess, "run") as sub:
            rec._notify("hello")
        self.assertEqual([call.args[0] for call in sub.call_args_list],
                         [[rec.HERMES_BIN, "send", "--to", "google_chat", "hello"],
                          [rec.HERMES_BIN, "send", "--to", "slack", "hello"]])

    def test_a_slack_only_environment_reaches_slack_through_the_real_resolver(self):
        # Every other case here stubs enabled_chat_platforms, so none of them would
        # notice the two halves being wired together wrongly. This one drives the
        # real resolver off the environment the operator renders for a Slack-only
        # install, which is the configuration #989 was reported against.
        #
        # Both path constants are pinned away, not just CONFIG_PATH. They are computed
        # at import time, so `clear=True` does not move them, and the managed scope is
        # consulted first and wins outright — on a machine that has an /etc/hermes
        # (the agent pod itself) this assertion would be decided by that host's CR
        # rather than by the fixture below.
        with mock.patch.multiple(chat_platforms,
                                 CONFIG_PATH="/nonexistent/config.yaml",
                                 MANAGED_CONFIG_PATH="/nonexistent/managed.yaml"), \
             mock.patch.dict(os.environ, {"SLACK_RELAY_URL": "http://127.0.0.1:8780"}, clear=True), \
             mock.patch.object(rec.subprocess, "run") as sub:
            rec._notify("created 1 profile(s): demo")
        self.assertEqual([call.args[0] for call in sub.call_args_list],
                         [[rec.HERMES_BIN, "send", "--to", "slack", "created 1 profile(s): demo"]])


class FormatNotificationTest(unittest.TestCase):
    def test_lists_pruned_and_errors(self):
        msg = rec._format_notification(
            {"pruned": ["cluster-a", "cluster-b"], "skipped_error": ["cluster-c"],
             "kept": [], "skipped_no_identity": []}
        )
        self.assertIn("pruned 2", msg)
        self.assertIn("cluster-a", msg)
        self.assertIn("cluster-b", msg)
        self.assertIn("cluster-c", msg)  # unverified profiles surfaced too


class ScopeTest(HomesMixin):
    """spec.scope, phase 1: explicit projects, exclusions, outcomes, the prune rules, the snapshot."""

    MGMT = "mgmt-proj"

    def _write_scope(self, scope: dict | None):
        if scope is None:
            return
        path = Path(self._tmp.name) / "scope.json"
        # The operator writes `present`, `folders`, `organizations`, `sharedVpcHosts` and
        # `metricsScopes` on every render; a test that passes a dict without them is declaring
        # a block the way the operator would for a CR that carries one. A test modelling an
        # older render writes the file itself.
        if isinstance(scope, dict):
            scope = {rec.SCOPE_PRESENT_KEY: True, "folders": [], "organizations": [],
                     rec.SELECTOR_KIND_SHARED_VPC: [], rec.SELECTOR_KIND_METRICS_SCOPE: [], **scope}
        path.write_text(json.dumps(scope), encoding="utf-8")
        os.environ[rec.SCOPE_FILE_ENV] = str(path)

    def _write_previous(self, projects: list[dict], containers: list[dict] | None = None, declared: dict | None = None):
        # No `containers` key and no `declared` stands for a snapshot from before folders, or
        # one written with none declared: every container declared next run then reads as
        # newly declared. `declared` is what the last run read (or carried forward unread).
        snapshot = {"projects": projects}
        if containers is not None:
            snapshot["containers"] = containers
        if declared is not None:
            snapshot["declared"] = declared
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(snapshot), encoding="utf-8")

    def _snapshot(self) -> dict:
        return json.loads((Path(self._tmp.name) / rec.SNAPSHOT_FILE).read_text(encoding="utf-8"))

    def _run(self, scope, listings, profiles=None, identities=None, exists=True,
             management=MGMT, extra_exclude=frozenset(), delete_removes=True, dry_run=False,
             authoritative=True, searches=None, create_raises=None, selectors=None, numbers=None):
        """listings: project -> (clusters list | None, outcome) or a list (ok); or a callable
        used as the lister itself.

        delete_removes: whether the stubbed delete also removes the profile home,
        as the real one does; False models a delete that failed.
        searches: container -> (members dict | None, outcome) for the Asset Inventory stub,
        or a callable used as the searcher itself. create_raises: an exception every create
        raises, modelling get-credentials failing. selectors: `sharedVpcHosts/<h>` or
        `metricsScopes/<s>` -> (raw member list | None, outcome) for the selector lookup stub,
        or a callable; numbers: project number -> (project ID | None, outcome) for the
        `projects describe` stub, or a callable (default: every number is unknown).
        """
        self._write_scope(scope)
        profiles = profiles or []
        identities = identities or {}
        created: list = []
        deleted: list = []

        def delete(name):
            deleted.append(name)
            if delete_removes:
                shutil.rmtree(self.homes / name, ignore_errors=True)

        def create(pr, c, l):
            if callable(create_raises):
                create_raises(pr, c, l)  # raises for the clusters it wants to fail
            elif create_raises is not None:
                raise create_raises
            created.append((pr, c, l))
            return f"cluster-{c}"

        # A test that patched create_profile itself keeps its own stub; the harness only
        # supplies one when the caller did not.
        create_stub = rec.create_profile if isinstance(rec.create_profile, mock.Mock) else create

        def list_project(project, timeout=None):
            value = listings.get(project, ([], rec.OUTCOME_OK))
            return value if isinstance(value, tuple) else (value, rec.OUTCOME_OK)

        with mock.patch.object(rec, "_project_source", return_value=(management, authoritative)), \
             mock.patch.object(rec, "EXTRA_EXCLUDE", set(extra_exclude)), \
             mock.patch.object(rec, "_list_project", side_effect=listings if callable(listings) else list_project), \
             mock.patch.object(rec, "_search_container",
                               side_effect=searches if callable(searches) else
                               (lambda c, timeout=None: (searches or {}).get(c, (None, rec.OUTCOME_UNREACHABLE)))), \
             mock.patch.object(rec, "_resolve_selector",
                               side_effect=selectors if callable(selectors) else
                               (lambda s, timeout=None: (selectors or {}).get(s, (None, rec.OUTCOME_UNREACHABLE)))), \
             mock.patch.object(rec, "_project_id_of",
                               side_effect=numbers if callable(numbers) else
                               (lambda n, timeout=None: (numbers or {}).get(n, (None, rec.OUTCOME_DENIED)))), \
             mock.patch.object(rec, "list_profiles", return_value=list(profiles)), \
             mock.patch.object(rec, "profile_home", side_effect=_home_factory(self.homes)), \
             mock.patch.object(rec, "read_cluster_identity",
                               side_effect=lambda home: identities.get(home.name)), \
             mock.patch.object(rec, "_cluster_exists", **({"side_effect": exists} if callable(exists) else {"return_value": exists})), \
             mock.patch.object(rec, "delete_profile", side_effect=delete), \
             mock.patch.object(rec, "create_profile", side_effect=create_stub):
            report = rec.reconcile(dry_run=dry_run)
        return report, created, deleted

    def test_no_scope_file_is_the_management_project_alone(self):
        report, created, _ = self._run(None, {self.MGMT: [(self.MGMT, "a", "us-central1")],
                                              "other": [("other", "x", "us-central1")]})
        self.assertEqual(created, [(self.MGMT, "a", "us-central1")])
        snap = self._snapshot()
        self.assertEqual([p["id"] for p in snap["projects"]], [self.MGMT])
        self.assertEqual(snap["resolver"], rec.RESOLVER_EXPLICIT)
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK})

    def test_explicit_projects_are_listed_after_the_management_project_in_sorted_order(self):
        scope = {"projects": ["zeta", "alpha"]}
        report, created, _ = self._run(scope, {
            self.MGMT: [(self.MGMT, "m", "us-central1")],
            "alpha": [("alpha", "a", "us-central1")],
            "zeta": [("zeta", "z", "europe-west1")],
        })
        self.assertEqual(created, [(self.MGMT, "m", "us-central1"), ("alpha", "a", "us-central1"),
                                   ("zeta", "z", "europe-west1")])
        snap = self._snapshot()
        # Listed in fill order (management first), written sorted by ID.
        self.assertEqual([(p["id"], p["via"], p["outcome"], p["clusters"]) for p in snap["projects"]],
                         [("alpha", ["explicit"], "ok", 1), (self.MGMT, ["management"], "ok", 1),
                          ("zeta", ["explicit"], "ok", 1)])
        self.assertTrue(report["create_pass_ran"])

    def test_exclude_projects_takes_ids_and_globs_and_never_the_management_project(self):
        scope = {"projects": ["team-sandbox", "team-prod", "legacy"],
                 "exclude": {"projects": ["*-sandbox", "legacy", "mgmt-*"]}}
        report, created, _ = self._run(scope, {
            self.MGMT: [(self.MGMT, "m", "us-central1")],
            "team-prod": [("team-prod", "p", "us-central1")],
            "team-sandbox": [("team-sandbox", "s", "us-central1")],
            "legacy": [("legacy", "l", "us-central1")],
        })
        self.assertEqual(created, [(self.MGMT, "m", "us-central1"), ("team-prod", "p", "us-central1")])
        snap = self._snapshot()
        self.assertEqual([p["id"] for p in snap["projects"]], sorted([self.MGMT, "team-prod"]))
        self.assertEqual(snap["ignoredExcludes"], [{"project": self.MGMT, "pattern": "mgmt-*"}])
        self.assertEqual(self._snapshot()[rec.SCOPE_EXCLUDED_KEY], ["legacy", "team-sandbox"],
                         "the explicit projects an exclude entry dropped are written for the audits' reader")

    def test_exclude_clusters_by_triple_skips_create_and_prunes_the_existing_profile(self):
        scope = {"projects": ["other"],
                 "exclude": {"clusters": [{"projectId": "other", "location": "us-central1", "clusterName": "scratch"},
                                          {"projectId": self.MGMT, "location": "us-central1", "clusterName": "old"}]}}
        report, created, deleted = self._run(
            scope,
            {self.MGMT: [(self.MGMT, "old", "us-central1")],
             "other": [("other", "scratch", "us-central1"), ("other", "keep", "us-central1")]},
            profiles=["cluster-old"],
            identities={"cluster-old": _identity(self.MGMT, "old")},
        )
        self.assertEqual(created, [("other", "keep", "us-central1")])
        self.assertEqual(deleted, ["cluster-old"])
        self.assertEqual(report["pruned"], ["cluster-old"])

    def test_a_denied_project_keeps_its_profiles_and_is_reported(self):
        scope = {"projects": ["locked"]}
        report, created, deleted = self._run(
            scope,
            {self.MGMT: [], "locked": (None, rec.OUTCOME_DENIED)},
            profiles=["cluster-l"], identities={"cluster-l": _identity("locked", "l")},
        )
        self.assertEqual(created, [])
        self.assertEqual(deleted, [])
        self.assertEqual(report["projects"], {self.MGMT: "ok", "locked": "denied"})
        self.assertEqual(report["kept"], ["cluster-l"])
        self.assertTrue(report["create_pass_ran"])  # the management project listed fine
        snap = self._snapshot()
        locked = next(p for p in snap["projects"] if p["id"] == "locked")
        self.assertEqual((locked["outcome"], locked["clusters"]), ("denied", None))
        self.assertIn("`locked` (denied)", rec._format_notification(report))

    def test_list_failures_are_classified(self):
        self.assertEqual(rec._classify_list_failure("ResponseError: code=403, message=Permission denied"),
                         rec.OUTCOME_DENIED)
        self.assertEqual(rec._classify_list_failure("Kubernetes Engine API has not been used in project x"),
                         rec.OUTCOME_API_DISABLED)
        self.assertEqual(rec._classify_list_failure("SERVICE_DISABLED"), rec.OUTCOME_API_DISABLED)
        self.assertEqual(rec._classify_list_failure("Unable to connect"), rec.OUTCOME_UNREACHABLE)

    def test_a_project_dropped_from_the_scope_is_pruned_only_under_all_three_conditions_and_two_runs(self):
        gone_profile = {"cluster-g": _identity("gone", "g")}
        # (1) absent from the resolved set, (2) lookups clean, (3) in the previous snapshot -> retiring
        # on the first clean run, pruned on the next.
        self._write_previous([{"id": "gone", "state": rec.STATE_IN_SCOPE}])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities=gone_profile)
        self.assertEqual(deleted, [])
        self.assertEqual(report["retiring"], ["gone"])
        retiring = next(p for p in self._snapshot()["projects"] if p["id"] == "gone")
        self.assertEqual((retiring["state"], retiring["clusters"]), (rec.STATE_RETIRING, 1))
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        described: list = []

        def exists(project, cluster, location, timeout=None):
            described.append(cluster)
            return True

        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities=gone_profile, exists=exists)
        self.assertEqual(deleted, ["cluster-g"])
        self.assertEqual([p for p in self._snapshot()["projects"] if p["id"] == "gone"], [])
        # The scope prune is on the strength of the declaration; the profile's cluster is
        # not described (its project has usually lost the read roles by now).
        self.assertEqual(described, [])

    def test_a_profile_the_scope_never_produced_is_kept_and_listed_unmanaged(self):
        # Condition (3) fails: no previous snapshot names the project.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-h"], identities={"cluster-h": _identity("hand", "h")})
        self.assertEqual(deleted, [])
        self.assertEqual(report["unmanaged"], ["cluster-h"])
        self.assertEqual(report["kept"], ["cluster-h"])
        self.assertEqual(self._snapshot()["unmanaged"],
                         [{"profile": "cluster-h", "project": "hand", "reason": "never in scope"}])

    def test_an_unreachable_lookup_blocks_the_scope_prune(self):
        # Condition (2) fails: one listed project was unreachable, so absence proves nothing,
        # and a project already retiring is not pruned.
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        report, _, deleted = self._run({"projects": ["flaky"]},
                                       {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, [])
        self.assertEqual(report["unmanaged"], ["cluster-g"])
        self.assertEqual(self._snapshot()["unmanaged"][0]["reason"], "retiring; waiting for a clean run")
        self.assertEqual(report["retiring"], ["gone"])

    def test_a_management_project_that_cannot_list_its_own_clusters_is_not_a_clean_run(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: (None, rec.OUTCOME_DENIED)},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual((deleted, report["retiring"]), ([], ["gone"]))

    def test_a_changed_management_project_that_cannot_be_listed_retires_nothing(self):
        # RECONCILE_PROJECT set to a project the agent cannot read: two such ticks must not
        # read as the real management project confirmed gone.
        mgmt_profiles = {"cluster-m1": _identity(self.MGMT, "m1")}
        self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                  profiles=["cluster-m1"], identities=mgmt_profiles)
        for _ in range(2):
            report, _, deleted = self._run({"projects": []}, {"typo": (None, rec.OUTCOME_DENIED)}, management="typo",
                                           profiles=["cluster-m1"], identities=mgmt_profiles)
            self.assertEqual((deleted, report["retiring"]), ([], []))
            self.assertEqual(report["unmanaged"], ["cluster-m1"])
            rows = {p["id"]: p["state"] for p in self._snapshot()["projects"]}
            self.assertEqual(rows[self.MGMT], rec.STATE_IN_SCOPE)
        # The typo fixed: the management project lists again, nothing lost.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                       profiles=["cluster-m1"], identities=mgmt_profiles)
        self.assertEqual((deleted, report["kept"]), ([], ["cluster-m1"]))

    def test_a_retiring_project_stays_while_a_profile_of_unknown_identity_is_on_the_volume(self):
        # The last snapshot attributed cluster-g to gone; this tick its identity is unreadable.
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": "gone", "state": rec.STATE_RETIRING}], "profiles": {"cluster-g": "gone"}}),
            encoding="utf-8")
        # Two unreadable ticks in a row: the attribution is carried forward, not lost.
        for _ in range(2):
            report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                           profiles=["cluster-g"], identities={"cluster-g": None})
            self.assertEqual((deleted, report["skipped_no_identity"], report["retiring"]), ([], ["cluster-g"], ["gone"]))
            self.assertEqual(self._snapshot()["profiles"], {"cluster-g": "gone"})
        # Identity readable again on the next clean run: pruned, not "never in scope".
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, ["cluster-g"])

    def test_a_project_dropped_while_its_only_profile_is_unreadable_still_retires(self):
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": "p", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}], "profiles": {"cluster-p": "p"}}),
            encoding="utf-8")
        # The drop tick is clean but cluster-p's identity cannot be read: retiring by attribution.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-p"], identities={"cluster-p": None})
        self.assertEqual((deleted, report["retiring"]), ([], ["p"]))
        rows = {q["id"]: (q["state"], q["clusters"]) for q in self._snapshot()["projects"]}
        self.assertEqual(rows["p"], (rec.STATE_RETIRING, 1))
        # Readable again on the next clean run: pruned, as the two-run rule promises.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-p"], identities={"cluster-p": _identity("p", "p1")})
        self.assertEqual(deleted, ["cluster-p"])

    def test_a_project_dropped_while_its_only_profile_is_unreadable_on_an_unclean_tick_is_carried(self):
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": "p", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}], "profiles": {"cluster-p": "p"}}),
            encoding="utf-8")
        report, _, deleted = self._run({"projects": ["flaky"]}, {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-p"], identities={"cluster-p": None})
        self.assertEqual((deleted, report["retiring"]), ([], []))
        rows = {q["id"]: q["state"] for q in self._snapshot()["projects"]}
        self.assertEqual(rows["p"], rec.STATE_IN_SCOPE)

    def test_a_changed_management_projects_unreadable_profile_retires_on_the_change_tick(self):
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}],
             "profiles": {"cluster-m1": self.MGMT}}), encoding="utf-8")
        report, _, deleted = self._run({"projects": []}, {"new": []}, management="new",
                                       profiles=["cluster-m1"], identities={"cluster-m1": None})
        self.assertEqual((deleted, report["retiring"]), ([], [self.MGMT]))
        rows = {q["id"]: q["state"] for q in self._snapshot()["projects"]}
        self.assertEqual(rows[self.MGMT], rec.STATE_RETIRING)

    def test_a_pruned_profile_whose_home_survives_a_failed_delete_stays_attributed(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")},
                                       delete_removes=False)
        self.assertEqual((deleted, report["retiring"]), (["cluster-g"], ["gone"]))
        self.assertEqual(self._snapshot()["profiles"], {"cluster-g": "gone"})

    def test_an_unreadable_declaration_keeps_the_last_declarations_exclusions(self):
        # Rollback to an operator without the field: the file is gone, but the cluster the
        # operator excluded must not be re-onboarded, and the snapshot keeps naming that
        # declaration so the next unreadable tick reads the same exclusions.
        declared = {"projects": ["p2"], "exclude": {"projects": ["*-scratch"], "clusters": [
            {"projectId": self.MGMT, "location": "us-central1", "clusterName": "kept-out"}]}}
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}], "declared": declared,
             rec.SCOPE_EXCLUDED_KEY: ["team-a"]}),
            encoding="utf-8")
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        for _ in range(2):
            report, created, deleted = self._run(None, {self.MGMT: [(self.MGMT, "kept-out", "us-central1"), (self.MGMT, "m1", "us-central1")]})
            self.assertEqual(created, [(self.MGMT, "m1", "us-central1")])
            self.assertEqual(deleted, [])
            self.assertEqual(self._snapshot()["declared"], rec._normalize_scope(declared))
            self.assertEqual([p["id"] for p in self._snapshot()["projects"]], [self.MGMT])
            # The carried tick keeps the boundary: the previous snapshot predates
            # the key and names p2, so the audits must not widen to the listing.
            self.assertTrue(self._snapshot()[rec.SCOPE_BOUNDARY_KEY], "a carried declaration is a boundary in force")
            self.assertFalse(self._snapshot()[rec.SCOPE_PRESENT_KEY])
            # The carried tick resolves no explicit project, so it drops none
            # itself; the projects the last readable tick dropped by id or by
            # number ride on, or the audits' reader would carry them as unresolved.
            self.assertEqual(self._snapshot()[rec.SCOPE_EXCLUDED_KEY], ["team-a"], "the carried tick repeats the last readable tick's dropped projects")

    def test_a_declaration_with_scalar_fields_is_read_as_absent_fields(self):
        # A hand-edited file or snapshot must not abort the run or come apart into characters.
        for parsed in ({"projects": 5}, {"projects": "abc"}, {"exclude": {"clusters": 7}}, {"exclude": {"projects": True}}, {"exclude": 3}):
            self.assertEqual(rec._normalize_scope(parsed), rec._empty_scope(), parsed)
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}], "declared": {"projects": 5}}),
            encoding="utf-8")
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        report, created, _ = self._run(None, {self.MGMT: [(self.MGMT, "m1", "us-central1")]})
        self.assertEqual(created, [(self.MGMT, "m1", "us-central1")])
        self._write_scope({"projects": "abc", "exclude": {"clusters": 7}})
        report, created, _ = self._run(None, {self.MGMT: [(self.MGMT, "m1", "us-central1")]})
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK})

    def test_a_cr_without_a_scope_block_retires_nothing_and_keeps_the_last_exclusions(self):
        # The operator renders present=false when the CR has no scope block, which is what a
        # write through an older webhook leaves behind: the previously explicit project is
        # carried in scope, its profiles kept, and the last declaration's exclusions still hold.
        declared = {"projects": ["p2"], "exclude": {"projects": [], "clusters": [
            {"projectId": self.MGMT, "location": "us-central1", "clusterName": "kept-out"}]}}
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                          {"id": "p2", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
             "declared": declared, "profiles": {"cluster-p2": "p2"}}), encoding="utf-8")
        ids = {"cluster-p2": _identity("p2", "x")}
        for _ in range(3):
            report, created, deleted = self._run({rec.SCOPE_PRESENT_KEY: False, "projects": [], "exclude": {"projects": [], "clusters": []}},
                                                 {self.MGMT: [(self.MGMT, "kept-out", "us-central1")]},
                                                 profiles=["cluster-p2"], identities=ids)
            self.assertEqual((created, deleted, report["retiring"]), ([], [], []))
            rows = {p["id"]: p["state"] for p in self._snapshot()["projects"]}
            self.assertEqual(rows["p2"], rec.STATE_IN_SCOPE)
            self.assertEqual(self._snapshot()["declared"], rec._normalize_scope(declared))
            self.assertEqual(self._snapshot()["unmanaged"][0]["reason"], "no scope block declared this run; carried forward")
        # A present block with an empty projects list is the declaration that drops p2.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-p2"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), ([], ["p2"]))
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-p2"], identities=ids)
        self.assertEqual(deleted, ["cluster-p2"])

    def test_a_cr_without_a_scope_block_still_has_clean_runs_for_what_an_earlier_block_marked(self):
        # A project an earlier present block marked retiring, and a management project that changes
        # identity, are still pruned on a no-block install: the mark came from a real declaration and
        # the identity change from the metadata server, neither from the absence of the block.
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                          {"id": "gone", "via": [], "state": rec.STATE_RETIRING}],
             "declared": {"projects": [], "exclude": {"projects": [], "clusters": []}}}), encoding="utf-8")
        absent = {rec.SCOPE_PRESENT_KEY: False, "projects": [], "exclude": {"projects": [], "clusters": []}}
        ids = {"cluster-g": _identity("gone", "g"), "cluster-m1": _identity(self.MGMT, "m1")}
        report, _, deleted = self._run(absent, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                       profiles=["cluster-g", "cluster-m1"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), (["cluster-g"], []))
        # The management project changes (metadata names another): retiring on the change tick,
        # pruned on the next clean run, block or no block.
        report, _, deleted = self._run(absent, {"new-mgmt": []}, management="new-mgmt",
                                       profiles=["cluster-m1"], identities={"cluster-m1": _identity(self.MGMT, "m1")})
        self.assertEqual((deleted, report["retiring"]), ([], [self.MGMT]))
        report, _, deleted = self._run(absent, {"new-mgmt": []}, management="new-mgmt",
                                       profiles=["cluster-m1"], identities={"cluster-m1": _identity(self.MGMT, "m1")})
        self.assertEqual(deleted, ["cluster-m1"])

    def test_an_empty_reconcile_project_reads_as_unset(self):
        # The operator pins RECONCILE_PROJECT empty; the empty value must not become the project.
        with mock.patch.dict(os.environ, {"RECONCILE_PROJECT": "", "GKE_PROJECT_ID": "from-harness"}):
            self.assertEqual(rec._project_source(), ("from-harness", True))
        with mock.patch.dict(os.environ, {"RECONCILE_PROJECT": "override", "GKE_PROJECT_ID": "from-harness"}):
            self.assertEqual(rec._project_source(), ("override", True))

    def test_an_unreadable_declaration_with_no_previous_snapshot_excludes_nothing(self):
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        report, created, _ = self._run(None, {self.MGMT: [(self.MGMT, "m1", "us-central1")]})
        self.assertEqual(created, [(self.MGMT, "m1", "us-central1")])
        self.assertEqual(self._snapshot()["declared"], rec._empty_scope())
        self.assertFalse(self._snapshot()[rec.SCOPE_PRESENT_KEY], "no scope block declared this run")
        self.assertFalse(self._snapshot()[rec.SCOPE_BOUNDARY_KEY], "with no previous snapshot nothing is carried: an install that never declared a scope has no boundary on an unreadable tick")

    def test_projects_are_listed_concurrently_and_created_in_the_fixed_order(self):
        # The three explicit listings meet at a barrier, so each is held until all three are
        # in flight: a map that ran them in turn, or fewer than three at a time, would never
        # fill it, and the barrier breaks at the failure timeout (BrokenBarrierError out of
        # the lookup, which reconcile() raises) instead of the test timing the overlap.
        # The management listing runs alone before the pool and does not take part.
        seen: list[str] = []
        lock = threading.Lock()
        all_in_flight = threading.Barrier(3, timeout=SYNC_FAILURE_TIMEOUT_SECONDS)

        def meeting_list(project, timeout=None):
            with lock:
                seen.append(project)
            if project != self.MGMT:
                all_in_flight.wait()
            return [(project, "c", "us-central1")], rec.OUTCOME_OK
        report, created, _ = self._run({"projects": ["b", "a", "c"]}, meeting_list)
        self.assertFalse(all_in_flight.broken)
        self.assertEqual(sorted(seen), ["a", "b", "c", self.MGMT])
        self.assertEqual([c[0] for c in created], [self.MGMT, "a", "b", "c"])

    def test_an_unmanaged_profile_whose_cluster_is_gone_is_pruned_and_not_listed_as_unmanaged(self):
        # exists=False on a profile the scope never produced: the orphan prune removes it, and a
        # pruned profile must not be advertised in the snapshot's unmanaged list.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-h"],
                                       identities={"cluster-h": _identity("hand", "h")}, exists=False)
        self.assertEqual((deleted, report["pruned"], report["unmanaged"]), (["cluster-h"], ["cluster-h"], []))
        self.assertEqual(self._snapshot()["unmanaged"], [])
        # Inconclusive lookups keep it and list it, as before.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-h2"],
                                       identities={"cluster-h2": _identity("hand", "h2")}, exists=None)
        self.assertEqual((deleted, report["skipped_error"], report["unmanaged"]), ([], ["cluster-h2"], ["cluster-h2"]))
        self.assertEqual([u["profile"] for u in self._snapshot()["unmanaged"]], ["cluster-h2"])

    def test_the_management_project_is_listed_first_and_alone(self):
        import threading, time
        delay = 0.2
        spans: dict[str, tuple[float, float]] = {}
        lock = threading.Lock()

        def lister(project, timeout=None):
            start = time.monotonic(); time.sleep(delay); end = time.monotonic()
            with lock:
                spans[project] = (start, end)
            return [], rec.OUTCOME_OK
        self._run({"projects": ["a", "b"]}, lister)
        self.assertEqual(sorted(spans), ["a", "b", self.MGMT])
        self.assertLessEqual(spans[self.MGMT][1], min(spans["a"][0], spans["b"][0]))

    def test_a_listing_still_running_at_the_budget_reads_unreachable_and_the_run_goes_on(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        cuts: dict[str, float] = {}
        stall = _Stall(self)

        def lister(project, timeout=None):
            cuts[project] = timeout
            if project == "slow":
                stall.hold()
            return [], rec.OUTCOME_OK
        before = set(threading.enumerate())
        with mock.patch.object(rec, "LIST_BUDGET_SECONDS", 0.3), mock.patch.object(rec, "LIST_GRACE_SECONDS", 0.05):
            report, _, deleted = self._run({"projects": ["slow", "quick"]}, lister,
                                           profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        stall.assert_run_went_on("a listing that was still running at the budget")
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK, "quick": rec.OUTCOME_OK, "slow": rec.OUTCOME_UNREACHABLE})
        # Unreachable switches the scope prune off; the snapshot is still written.
        self.assertEqual((deleted, report["retiring"]), ([], ["gone"]))
        self.assertEqual({p["id"]: p["outcome"] for p in self._snapshot()["projects"]}["slow"], rec.OUTCOME_UNREACHABLE)
        # The worker's own timeout was cut to the budget left, so no thread outlives the run
        # by more than the grace: the interpreter joins the pool's threads at exit.
        self.assertLessEqual(cuts["slow"], 1.0)
        # And once its lookup has returned (it was released above), the worker leaves: no
        # thread the run started is still alive at the deadline. Threads, not a count: an
        # earlier test's pool worker can still be exiting when this starts.
        leftover = [t for t in threading.enumerate() if t not in before]
        exit_deadline = time.monotonic() + THREAD_EXIT_DEADLINE_SECONDS
        for thread in leftover:
            thread.join(max(0.0, exit_deadline - time.monotonic()))
        self.assertEqual([t for t in leftover if t.is_alive()], [])

    # ---- phase 2: folders and organisations through Cloud Asset Inventory ----

    FOLDER = "folders/123456789012"

    def _asset(self, project, cluster, location, zonal=False):
        kind = "zones" if zonal else "locations"
        return {"name": f"//container.googleapis.com/projects/{project}/{kind}/{location}/clusters/{cluster}",
                "location": location, "project": "projects/757207957170"}

    def test_asset_names_parse_in_both_shapes_and_key_on_the_project_id(self):
        regional = self._asset("team-a", "prod", "us-central1")
        zonal = self._asset("team-a", "dev", "us-central1-a", zonal=True)
        self.assertEqual(rec._parse_asset(regional), ("team-a", "prod", "us-central1"))
        self.assertEqual(rec._parse_asset(zonal), ("team-a", "dev", "us-central1-a"))
        self.assertIsNone(rec._parse_asset({"name": "//compute.googleapis.com/projects/x/zones/z/instances/i"}))
        self.assertIsNone(rec._parse_asset("not a dict"))

    def test_a_folder_resolves_its_members_with_their_clusters_and_via(self):
        members = {"team-a": [("team-a", "prod", "us-central1")], "team-b": [("team-b", "dev", "us-central1-a")]}
        report, created, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(sorted(created), [("team-a", "prod", "us-central1"), ("team-b", "dev", "us-central1-a")])
        snap = self._snapshot()
        self.assertEqual(snap["resolver"], rec.RESOLVER_ASSET_INVENTORY)
        self.assertEqual(snap["containers"], [{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 2}])
        rows = {p["id"]: p for p in snap["projects"]}
        self.assertEqual((rows["team-a"]["via"], rows["team-a"]["outcome"], rows["team-a"]["clusters"]), ([self.FOLDER], rec.OUTCOME_OK, 1))
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK, "team-a": rec.OUTCOME_OK, "team-b": rec.OUTCOME_OK})

    def test_a_member_that_is_also_explicit_or_the_management_project_keeps_both_vias(self):
        members = {self.MGMT: [(self.MGMT, "m1", "us-central1")], "team-a": [("team-a", "prod", "us-central1")]}
        report, created, _ = self._run({"projects": ["team-a"], "folders": ["123456789012"]},
                                       {self.MGMT: [(self.MGMT, "m1", "us-central1")], "team-a": [("team-a", "prod", "us-central1")]},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        rows = {p["id"]: p["via"] for p in self._snapshot()["projects"]}
        self.assertEqual(rows[self.MGMT], [self.FOLDER, rec.VIA_MANAGEMENT])
        self.assertEqual(rows["team-a"], [rec.VIA_EXPLICIT, self.FOLDER])
        self.assertEqual(sorted(created), [(self.MGMT, "m1", "us-central1"), ("team-a", "prod", "us-central1")])

    def test_an_excluded_member_is_dropped_after_the_folder_resolved(self):
        members = {"team-scratch": [("team-scratch", "x", "us-central1")], "team-a": [("team-a", "prod", "us-central1")]}
        report, created, _ = self._run({"folders": ["123456789012"], "exclude": {"projects": ["*-scratch"]}}, {self.MGMT: []},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(created, [("team-a", "prod", "us-central1")])
        self.assertNotIn("team-scratch", {p["id"] for p in self._snapshot()["projects"]})

    def test_an_unreadable_tick_does_not_make_the_folder_newly_declared_on_the_next(self):
        # Tick N-1 could not read the declaration: it resolved no container (`containers: []`)
        # and carried `declared` forward. Tick N reads a declaration that has dropped the
        # explicit project p2. The folder is not new, so p2 is the declaration's to retire,
        # not held for a day under the index's reason.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE},
                              {"id": "p2", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
                             containers=[],
                             declared={"projects": ["p2"], "folders": ["123456789012"], "organizations": [],
                                       "exclude": {"projects": [], "clusters": []}})
        ids = {"cluster-a": _identity("team-a", "prod"), "cluster-p2": _identity("p2", "x")}
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=["cluster-a", "cluster-p2"], identities=ids,
                                       searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual(deleted, [])
        self.assertEqual(report["retiring"], ["p2"])
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertNotIn(rec.ABSENT_SINCE_KEY, rows["p2"])

    def test_a_folder_that_cannot_be_read_freezes_its_previous_members_and_the_prune(self):
        # Last run: the folder resolved team-a; an explicit project p2 was in scope too. The
        # folder is in the previous snapshot, so p2's hold below is the freeze's and not the
        # one-edit migration rule's (a container declared this run for the first time).
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE},
                              {"id": "p2", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod"), "cluster-p2": _identity("p2", "x")}
        # This run: the folder is denied and p2 was dropped from the declaration.
        report, created, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                             profiles=["cluster-a", "cluster-p2"], identities=ids,
                                             searches={self.FOLDER: (None, rec.OUTCOME_DENIED)})
        self.assertEqual((created, deleted, report["retiring"]), ([], [], []))
        snap = self._snapshot()
        self.assertEqual(snap["containers"], [{"id": self.FOLDER, "outcome": rec.OUTCOME_DENIED, "projects": 1}])
        rows = {p["id"]: p for p in snap["projects"]}
        self.assertEqual((rows["team-a"]["outcome"], rows["team-a"]["state"], rows["team-a"]["via"]), (rec.OUTCOME_DENIED, rec.STATE_IN_SCOPE, [self.FOLDER]))
        # p2 is carried, not retired: the frozen container holds back the prune.
        self.assertEqual(rows["p2"]["state"], rec.STATE_IN_SCOPE)
        self.assertNotIn(rec.ABSENT_SINCE_KEY, rows["p2"])
        self.assertIn("cluster-p2", report["unmanaged"])
        # The same edit with the folder readable retires p2, so the hold above was the freeze's.
        report, _, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                 profiles=["cluster-a", "cluster-p2"], identities=ids,
                                 searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual(report["retiring"], ["p2"])

    def test_an_over_cap_folder_carries_its_members_without_holding_back_the_prune(self):
        # The folder was declared before this run (the previous snapshot carries it), so the
        # dropped explicit project is the declaration's to retire, not a same-edit migration.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE},
                              {"id": "p2", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod"), "cluster-p2": _identity("p2", "x")}
        big = {f"proj-{i:03d}": [(f"proj-{i:03d}", "c", "us-central1")] for i in range(rec.RESOLVED_SET_CAP)}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                                 profiles=["cluster-a", "cluster-p2"], identities=ids,
                                                 searches={self.FOLDER: (big, rec.OUTCOME_OK)})
        self.assertEqual(created, [])
        snap = self._snapshot()
        self.assertEqual(snap["containers"][0], {"id": self.FOLDER, "outcome": rec.OUTCOME_OVER_CAP, "projects": len(big)})
        rows = {p["id"]: p for p in snap["projects"]}
        # The members the run resolved are carried reading over-cap, with no CREATE.
        self.assertEqual({rows[p]["outcome"] for p in big}, {rec.OUTCOME_OVER_CAP})
        self.assertEqual(rows["proj-000"]["via"], [self.FOLDER])
        # over-cap is a decided outcome: the dropped explicit project starts retiring; team-a, a
        # member the index no longer places under the still-declared folder, is kept instead.
        self.assertEqual(report["retiring"], ["p2"])
        self.assertEqual(rows["team-a"]["state"], rec.STATE_IN_SCOPE)

    def test_the_cap_is_the_declarations_max_projects(self):
        # spec.scope.maxProjects, rendered into the declaration, replaces the fixed constant:
        # the management project and two explicit projects fit a cap of 3, the rest read
        # over-cap, and the snapshot records the cap in force beside the declaration.
        scope = {"projects": ["alpha", "beta", "gamma", "delta"], rec.SCOPE_MAX_PROJECTS_KEY: 3}
        listings = {p: [(p, "c", "us-central1")] for p in [self.MGMT, "alpha", "beta", "gamma", "delta"]}
        report, created, _ = self._run(scope, listings)
        self.assertEqual(sorted(p for p, _c, _l in created), sorted([self.MGMT, "alpha", "beta"]))
        self.assertEqual(report["projects"]["gamma"], rec.OUTCOME_OVER_CAP)
        self.assertEqual(report["projects"]["delta"], rec.OUTCOME_OVER_CAP)
        self.assertEqual(report["maxProjects"], 3)
        snap = self._snapshot()
        self.assertEqual(snap[rec.SCOPE_MAX_PROJECTS_KEY], 3)
        self.assertEqual(snap["declared"][rec.SCOPE_MAX_PROJECTS_KEY], 3)
        self.assertTrue(snap[rec.SCOPE_PRESENT_KEY], "a declared block is recorded as present, beside what it declares")
        self.assertTrue(snap[rec.SCOPE_BOUNDARY_KEY], "a read block is a boundary in force")

    def test_a_declaration_without_a_cap_or_with_a_bad_one_reads_the_default(self):
        # A render from an operator that predates the field carries no key; a value that is
        # not a positive integer (a string, zero, a boolean) is not a cap either. Both read
        # as the default, never as no cap.
        listings = {self.MGMT: []}
        for declared in ({}, {rec.SCOPE_MAX_PROJECTS_KEY: "lots"}, {rec.SCOPE_MAX_PROJECTS_KEY: 0},
                         {rec.SCOPE_MAX_PROJECTS_KEY: True}, {rec.SCOPE_MAX_PROJECTS_KEY: -5}):
            with self.subTest(declared=declared):
                report, _, _ = self._run(declared, listings)
                self.assertEqual(report["maxProjects"], rec.RESOLVED_SET_CAP)
                self.assertEqual(self._snapshot()[rec.SCOPE_MAX_PROJECTS_KEY], rec.RESOLVED_SET_CAP)

    def test_the_workers_are_fixed_and_the_budget_scales_with_the_cap(self):
        # The pool is the credential proxy's admitted count at every cap, so a larger cap
        # lists with the same workers and the budget grows per default cap's worth of
        # projects; a smaller cap keeps the default budget.
        self.assertEqual(rec.LIST_WORKERS, 4)
        budget = rec.LIST_BUDGET_SECONDS
        self.assertEqual(budget, 300)
        self.assertEqual(rec._list_budget_seconds(1), budget)
        self.assertEqual(rec._list_budget_seconds(rec.RESOLVED_SET_CAP // 2), budget)
        self.assertEqual(rec._list_budget_seconds(rec.RESOLVED_SET_CAP), budget)
        self.assertEqual(rec._list_budget_seconds(rec.RESOLVED_SET_CAP + 1), 2 * budget)
        self.assertEqual(rec._list_budget_seconds(2 * rec.RESOLVED_SET_CAP), 2 * budget)
        self.assertEqual(rec._list_budget_seconds(5 * rec.RESOLVED_SET_CAP), 5 * budget)
        self.assertEqual(rec._list_budget_seconds(50 * rec.RESOLVED_SET_CAP), 50 * budget)
        self.assertEqual(rec._prune_budget_seconds(rec.RESOLVED_SET_CAP), rec.PRUNE_BUDGET_SECONDS)
        self.assertEqual(rec._prune_budget_seconds(5 * rec.RESOLVED_SET_CAP), 5 * rec.PRUNE_BUDGET_SECONDS, "the prune floor scales with the list budget")
        # The prune's budget follows the profiles too, per describe rather than per round
        # of workers: the sandbox's CPU serialises the describes, so 120 profiles get the
        # sequential walk's time whatever the worker count, and eight stay on the floor.
        self.assertEqual(rec._prune_budget_seconds(rec.RESOLVED_SET_CAP, 120), 120 * rec.PRUNE_SECONDS_PER_DESCRIBE)
        self.assertEqual(rec._prune_budget_seconds(rec.RESOLVED_SET_CAP, 8), rec.PRUNE_BUDGET_SECONDS)

    def test_each_describe_takes_the_budget_left_not_its_full_timeout(self):
        # The bounded map cuts each describe's timeout to the budget remaining, so no
        # worker outlives the deadline by more than the grace; the first round's finding
        # was describes still at DESCRIBE_TIMEOUT_SECONDS past the prune deadline.
        seen: list = []

        def exists(project, cluster, location, timeout=None):
            seen.append(timeout)
            return True

        ids = {f"cluster-{i}": _identity(self.MGMT, f"c{i}") for i in range(3)}
        with mock.patch.object(rec, "PRUNE_BUDGET_SECONDS", 2), mock.patch.object(rec, "PRUNE_SECONDS_PER_DESCRIBE", 0.5):
            self._run({}, {self.MGMT: []}, profiles=list(ids), identities=ids, exists=exists)
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(t is not None and 0 < t <= 2 for t in seen), seen)
        # And it is the budget left, not DESCRIBE_TIMEOUT_SECONDS: under the pool a
        # describe waits for the sandbox CPU its pool-mates hold, and the 30 s cut read 44
        # of 120 live clusters as unknown on a two-CPU sandbox at eight workers.
        seen.clear()
        with mock.patch.object(rec, "PRUNE_BUDGET_SECONDS", 50), mock.patch.object(rec, "DESCRIBE_TIMEOUT_SECONDS", 1):
            self._run({}, {self.MGMT: []}, profiles=list(ids), identities=ids, exists=exists)
        self.assertTrue(all(t is not None and 1 < t <= 50 for t in seen), seen)
        with mock.patch.object(rec.sandbox_exec, "run") as run:
            rec._cluster_exists("p", "c", "us-central1", timeout=7)
        self.assertEqual(run.call_args.kwargs["timeout"], 7)


    def test_prune_describes_run_in_parallel_under_their_own_budget(self):
        # Three profiles, one whose describe stalls past the prune budget: the stalled one
        # reads inconclusive and is kept, the other two are judged, and the run does not
        # wait out the stall (the walk used to be sequential at 30 s per stalled cluster).
        ids = {"cluster-a": _identity(self.MGMT, "a"), "cluster-b": _identity(self.MGMT, "b"),
               "cluster-c": _identity(self.MGMT, "c")}
        stall = _Stall(self)

        def exists(project, cluster, location, timeout=None):
            if cluster == "a":
                stall.hold()
            return True if cluster != "c" else False

        # No cluster on the list, so all three are described: a listed one would skip its
        # describe (#3703) and leave only one completing describe beside the stall.
        listings = {self.MGMT: []}
        with mock.patch.object(rec, "PRUNE_BUDGET_SECONDS", 0.2), mock.patch.object(rec, "PRUNE_SECONDS_PER_DESCRIBE", 0.05), \
                mock.patch.object(rec, "LIST_GRACE_SECONDS", 0.05):
            report, _, deleted = self._run({}, listings, profiles=list(ids), identities=ids, exists=exists)
        stall.assert_run_went_on("a stalled describe")
        self.assertEqual(report["skipped_error"], ["cluster-a"])
        self.assertEqual(report["kept"], ["cluster-b"])
        self.assertEqual(deleted, ["cluster-c"])

    def test_an_excluded_cluster_is_pruned_without_a_describe(self):
        calls: list = []

        def exists(project, cluster, location, timeout=None):
            calls.append(cluster)
            return True

        ids = {"cluster-a": _identity(self.MGMT, "a"), "cluster-b": _identity(self.MGMT, "b")}
        scope = {"exclude": {"projects": [], "clusters": [{"projectId": self.MGMT, "location": "us-central1", "clusterName": "a"}]}}
        report, _, deleted = self._run(scope, {self.MGMT: []}, profiles=list(ids), identities=ids, exists=exists)
        self.assertEqual(deleted, ["cluster-a"])
        self.assertEqual(calls, ["b"])

    def test_a_project_that_moved_into_an_over_cap_folder_is_kept_not_retired(self):
        # x was reached through F1; it moves to F2, whose membership crosses the cap. The run
        # knows x is under F2, so x is carried over-cap rather than judged absent.
        f1, f2 = "folders/111111111111", "folders/222222222222"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "x", "via": [f1], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-x": _identity("x", "c")}
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(4)} | {"x": [("x", "c", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            for _ in range(2):
                report, _, deleted = self._run({"folders": [f1[8:], f2[8:]]}, {self.MGMT: []}, profiles=["cluster-x"], identities=ids,
                                               searches={f1: ({}, rec.OUTCOME_OK), f2: (big, rec.OUTCOME_OK)})
                self.assertEqual((deleted, report["retiring"]), ([], []))
                rows = {p["id"]: p for p in self._snapshot()["projects"]}
                self.assertEqual((rows["x"]["outcome"], rows["x"]["via"]), (rec.OUTCOME_OVER_CAP, [f2]))

    def test_a_project_under_two_containers_takes_the_live_listing_whichever_sorted_first(self):
        # F1 (sorts first) is denied and carries x frozen; F2 lists x live: the listing wins.
        f1, f2 = "folders/111111111111", "folders/222222222222"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "x", "via": [f1, f2], "state": rec.STATE_IN_SCOPE}])
        report, created, _ = self._run({"folders": [f1[8:], f2[8:]]}, {self.MGMT: []},
                                       searches={f1: (None, rec.OUTCOME_DENIED), f2: ({"x": [("x", "c", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual(created, [("x", "c", "us-central1")])
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["x"]["outcome"], rows["x"]["via"], rows["x"]["clusters"]), (rec.OUTCOME_OK, [f1, f2], 1))
        # The denied container still holds the prune.
        self.assertEqual(report["retiring"], [])

    def test_a_first_run_with_a_frozen_or_over_cap_container_contributes_what_it_knows(self):
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(5)}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"folders": ["111111111111", "222222222222"]}, {self.MGMT: []},
                                           searches={"folders/111111111111": (None, rec.OUTCOME_UNREACHABLE), "folders/222222222222": (big, rec.OUTCOME_OK)})
        self.assertEqual(created, [])
        containers = {c["id"]: c for c in self._snapshot()["containers"]}
        self.assertEqual(containers["folders/111111111111"], {"id": "folders/111111111111", "outcome": rec.OUTCOME_UNREACHABLE, "projects": 0})
        self.assertEqual(containers["folders/222222222222"]["projects"], 5)
        self.assertEqual(len([p for p in self._snapshot()["projects"] if p["outcome"] == rec.OUTCOME_OVER_CAP]), 5)

    def test_a_member_project_the_account_cannot_read_is_probed_once_and_not_scaffolded(self):
        # The index names the member's clusters without a permission check; one describe
        # before the first create answers 403, and nothing is scaffolded under it this run.
        members = {"team-a": [("team-a", "prod", "us-central1"), ("team-a", "dev", "us-central1")]}
        probes: list[tuple] = []

        def describe(project, cluster, location, timeout=None):
            probes.append((project, cluster))
            rec._denied_this_run.add(project)
            return None
        report, created, _ = self._run({"projects": ["p2"], "folders": ["123456789012"]},
                                       {self.MGMT: [], "p2": [("p2", "x", "us-central1")]},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)}, exists=describe)
        self.assertEqual(probes, [("team-a", "dev")])  # the first cluster answers 403; the second is not probed
        self.assertEqual(created, [("p2", "x", "us-central1")])  # the explicit project is not probed
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)
        self.assertEqual(report["create_failed"], [])

    def test_a_member_cluster_the_index_still_names_but_describe_says_is_gone_is_skipped(self):
        members = {"team-a": [("team-a", "gone", "us-central1"), ("team-a", "live", "us-central1")]}
        answers = {"gone": False, "live": True}
        report, created, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                       exists=lambda project, cluster, location: answers[cluster])
        self.assertEqual(created, [("team-a", "live", "us-central1")])
        self.assertEqual(report["create_failed"], [])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_OK)

    def test_a_local_permission_error_on_create_is_not_an_iam_denial_and_skips_nothing_else(self):
        # An EACCES writing the profile home, or the shim's own "Permission denied", must not read
        # as a 403: the next cluster in the same project is still attempted, in a member project
        # and in the management project alike.
        members = {"team-a": [("team-a", "a1", "us-central1"), ("team-a", "a2", "us-central1")]}
        attempts: list[str] = []

        def failing_create(pr, c, l):
            attempts.append(c)
            raise OSError(13, "Permission denied", f"/opt/data/profiles/cluster-{c}")
        with mock.patch.object(rec, "create_profile", side_effect=failing_create):
            report, created, _ = self._run({"folders": ["123456789012"]},
                                           {self.MGMT: [(self.MGMT, "m1", "us-central1"), (self.MGMT, "m2", "us-central1")]},
                                           searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                           create_raises=None)
        self.assertEqual(sorted(attempts), ["a1", "a2", "m1", "m2"])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_OK)
        self.assertEqual(len(report["create_failed"]), 4)

    def test_a_carried_row_keeps_the_via_it_had(self):
        # An unjudged run carries a member with its container via, so a freeze on a later run
        # still finds it among the container's previous members.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        # Unclean tick: an explicit project unreachable; the folder itself is not declared this run.
        report, _, deleted = self._run({"projects": ["flaky"]}, {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-a"], identities=ids)
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["team-a"]["state"], rows["team-a"]["via"]), (rec.STATE_IN_SCOPE, [self.FOLDER]))
        self.assertEqual(rec._previous_container_members(self._snapshot(), self.FOLDER), ["team-a"])

    def test_a_403_on_create_marks_a_member_denied_and_never_an_explicit_project(self):
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        report, _, _ = self._run({"projects": ["p2"], "folders": ["123456789012"]},
                                 {self.MGMT: [], "p2": [("p2", "x", "us-central1")]},
                                 searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                 create_raises=SystemExit("ERROR: code=403 PERMISSION_DENIED"))
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)
        # The explicit project's own listing decides its outcome; a per-cluster 403 there is not a revision.
        self.assertEqual(report["projects"]["p2"], rec.OUTCOME_OK)
        self.assertEqual(sorted(report["create_failed"]), ["prod/us-central1", "x/us-central1"])

    def test_a_403_on_create_in_an_explicit_project_skips_none_of_its_other_clusters(self):
        attempts: list[str] = []

        def failing_create(pr, c, l):
            attempts.append(c)
            raise SystemExit("ERROR: failed to fetch credentials for 'x': ResponseError: code=403, message=Required permission")
        with mock.patch.object(rec, "create_profile", side_effect=failing_create):
            report, _, _ = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "a", "us-central1"), (self.MGMT, "b", "us-central1"), (self.MGMT, "c", "us-central1")]})
        self.assertEqual(attempts, ["a", "b", "c"])
        self.assertEqual(report["projects"][self.MGMT], rec.OUTCOME_OK)

    def test_container_searches_share_the_listing_budget_and_the_management_listing_comes_first(self):
        calls: dict[str, float] = {}
        order: list[str] = []
        stall = _Stall(self)

        def search(container, timeout=None):
            order.append(container)
            calls[container] = timeout
            stall.hold()
            return None, rec.OUTCOME_UNREACHABLE

        def lister(project, timeout=None):
            order.append(project)
            calls[project] = timeout
            return [], rec.OUTCOME_OK
        with mock.patch.object(rec, "LIST_BUDGET_SECONDS", 0.3), mock.patch.object(rec, "LIST_GRACE_SECONDS", 0.05):
            report, _, _ = self._run({"projects": ["p2"], "folders": ["111111111111"]}, lister, searches=search)
        stall.assert_run_went_on("a container search still running at the budget")
        # Management first, with its full timeout; the container and the explicit project are
        # cut to the budget left, which is the floor once the container has spent it.
        self.assertEqual(order[0], self.MGMT)
        self.assertIsNone(calls[self.MGMT])
        self.assertLessEqual(calls["folders/111111111111"], 1.0)
        self.assertLessEqual(calls["p2"], 1.0)
        self.assertTrue(report["create_pass_ran"])
        self.assertEqual(self._snapshot()["containers"][0]["outcome"], rec.OUTCOME_UNREACHABLE)

    def test_a_member_the_index_no_longer_places_under_its_folder_is_kept_until_the_declaration_speaks(self):
        # The asset index lags a move by minutes to hours; the declaration did not change, so the
        # member is kept and listed, run after run, and returns to scope when the index does.
        prev = [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE}]
        self._write_previous(prev)
        ids = {"cluster-a": _identity("team-a", "prod")}
        stamps = set()
        for _ in range(3):
            report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                           searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
            self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], [], ["cluster-a"]))
            rows = {p["id"]: p for p in self._snapshot()["projects"]}
            self.assertEqual((rows["team-a"]["state"], rows["team-a"]["via"]), (rec.STATE_IN_SCOPE, [self.FOLDER]))
            self.assertIn("asset index", self._snapshot()["unmanaged"][0]["reason"])
            stamps.add(rows["team-a"][rec.ABSENT_SINCE_KEY])
        self.assertEqual(len(stamps), 1)  # the first absent run's time, carried, not restarted
        # The member's own folder freezing in between carries the stamp too: the frozen
        # container pulls the member back in as an entry, and the stamp rides along.
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: (None, rec.OUTCOME_DENIED)})
        self.assertEqual(deleted, [])
        self.assertEqual({p["id"]: p.get(rec.ABSENT_SINCE_KEY) for p in self._snapshot()["projects"]}["team-a"], next(iter(stamps)))
        # An unclean run in between (an explicit project unreachable) carries the stamp too.
        report, _, deleted = self._run({"projects": ["flaky"], "folders": ["123456789012"]},
                                       {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-a"], identities=ids, searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual(deleted, [])
        self.assertEqual({p["id"]: p.get(rec.ABSENT_SINCE_KEY) for p in self._snapshot()["projects"]}["team-a"], next(iter(stamps)))
        # The index places it again: back in scope, nothing lost, the clock gone.
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["unmanaged"], report["kept"]), ([], [], ["cluster-a"]))
        self.assertNotIn(rec.ABSENT_SINCE_KEY, {p["id"]: p for p in self._snapshot()["projects"]}["team-a"])
        # A project deleted, or moved under a parent the CR does not declare: absent past the
        # grace, the ordinary two-run retire applies, so the leak has a ceiling.
        old = "2020-01-01T00:00:00Z"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: old}])
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], ["team-a"]))
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual(deleted, ["cluster-a"])
        # The declaration speaks, two ways: the folder leaves the CR, or a glob names the project.
        # On an unstamped row, and on a row already stamped (the operator reacting to
        # `unmanaged` by dropping the folder): both retire at once.
        stamped = [{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                   {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE,
                    rec.ABSENT_SINCE_KEY: datetime.now(timezone.utc).strftime(rec.SNAPSHOT_TIME_FORMAT)}]
        for scope, previous in (({"projects": []}, prev), ({"projects": []}, stamped),
                                ({"folders": ["123456789012"], "exclude": {"projects": ["team-*"]}}, prev),
                                ({"folders": ["123456789012"], "exclude": {"projects": ["team-*"]}}, stamped)):
            self._write_previous(previous, containers=[{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 1}],
                                 declared={"projects": [], "folders": ["123456789012"], "organizations": [],
                                           "exclude": {"projects": [], "clusters": []}})
            report, _, deleted = self._run(scope, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                           searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
            self.assertEqual((deleted, report["retiring"]), ([], ["team-a"]), scope)
            report, _, deleted = self._run(scope, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                           searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
            self.assertEqual(deleted, ["cluster-a"], scope)

    def test_dropping_the_explicit_entry_of_a_project_still_under_a_declared_folder_keeps_it(self):
        # The ordinary migration: the project moves into the folder and leaves `projects` in the
        # same edit, while the index is still behind on the move. The container route is still
        # declared, so the keep-for-a-day rule applies.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit", self.FOLDER], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        for _ in range(2):
            report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                           profiles=["cluster-a"], identities=ids, searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
            self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], [], ["cluster-a"]))
        # The index catches up: listed through the folder, nothing lost.
        report, created, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                             profiles=["cluster-a"], identities=ids,
                                             searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["kept"]), ([], ["cluster-a"]))

    def test_a_project_moved_into_a_folder_declared_in_the_same_edit_is_kept_through_the_lag(self):
        # The other ordering of the migration: the folder is declared and the explicit entry
        # dropped in one edit, within the index's lag after the move. The previous row's via
        # names no container, so the newly declared container is what keeps it, for a day.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        stamps = set()
        for _ in range(3):
            report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                           profiles=["cluster-a"], identities=ids, searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
            self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], [], ["cluster-a"]))
            rows = {p["id"]: p for p in self._snapshot()["projects"]}
            self.assertEqual(rows["team-a"]["state"], rec.STATE_IN_SCOPE)
            stamps.add(rows["team-a"][rec.ABSENT_SINCE_KEY])
        self.assertEqual(len(stamps), 1)  # the container is no longer new on the later runs; the stamp carries
        # The index catches up: listed through the folder, nothing lost, the clock gone.
        report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["kept"]), ([], ["cluster-a"]))
        self.assertNotIn(rec.ABSENT_SINCE_KEY, {p["id"]: p for p in self._snapshot()["projects"]}["team-a"])
        # Past the grace, the ordinary two-run retire: the leak has the same ceiling.
        old = "2020-01-01T00:00:00Z"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit"], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: old}])
        report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids, searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], ["team-a"]))
        # Dropped from `projects` with no new container declared: the declaration decides, as before.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), ([], ["team-a"]))

    def test_a_retiring_project_is_not_rescued_by_a_newly_declared_folder_on_an_unclean_run(self):
        # X was dropped from `projects` and is retiring. The operator declares a folder whose
        # first search is denied (the grant not yet there), so the run is unclean and the
        # folder is new: X stays retiring, and is neither stamped nor carried back in scope.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "x", "via": [], "state": rec.STATE_RETIRING}])
        ids = {"cluster-x": _identity("x", "c")}
        report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=["cluster-x"], identities=ids,
                                       searches={self.FOLDER: (None, rec.OUTCOME_DENIED)})
        self.assertEqual(deleted, [])
        self.assertEqual(report["retiring"], ["x"])
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual(rows["x"]["state"], rec.STATE_RETIRING)
        self.assertNotIn(rec.ABSENT_SINCE_KEY, rows["x"])
        # The next clean run prunes it, as the declaration asked.
        report, _, deleted = self._run({"projects": [], "folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=["cluster-x"], identities=ids,
                                       searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual(deleted, ["cluster-x"])

    def test_a_member_whose_get_credentials_is_refused_is_rolled_back_not_left_half_built(self):
        # describe succeeds (the account holds clusters.get in the member project) but
        # get-credentials answers 403: the profile was registered and its layout pushed
        # before the failure, so the reconcile deletes it again rather than leave a home the
        # next run reads as incomplete and scaffolds once more.
        def refuse_credentials(pr, c, l):
            if pr == "team-a":
                raise SystemExit("ERROR: failed to fetch credentials for team-a/prod: code=403 PERMISSION_DENIED")
        report, created, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                             searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)},
                                             create_raises=refuse_credentials)
        self.assertEqual(created, [])
        self.assertEqual(report["create_failed"], ["prod/us-central1"])
        self.assertEqual(deleted, [rec.profile_name("team-a", "prod", "us-central1")])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)

    def test_an_over_cap_folder_does_not_close_the_cap_on_the_folders_after_it(self):
        # F1 sorts first and crosses the cap; F2 is small. F1's members are carried over-cap
        # without counting, so F2 still fits and its cluster is created (design §3: a
        # container that does not fit is skipped and the next one is still tried).
        f1, f2 = "folders/111111111111", "folders/222222222222"
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(5)}
        small = {"small": [("small", "s", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"folders": [f1[8:], f2[8:]]}, {self.MGMT: []},
                                           searches={f1: (big, rec.OUTCOME_OK), f2: (small, rec.OUTCOME_OK)})
        self.assertEqual(created, [("small", "s", "us-central1")])
        containers = {c["id"]: c for c in self._snapshot()["containers"]}
        self.assertEqual((containers[f1]["outcome"], containers[f2]["outcome"]), (rec.OUTCOME_OVER_CAP, rec.OUTCOME_OK))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["q-0"]["outcome"], rows["small"]["outcome"]), (rec.OUTCOME_OVER_CAP, rec.OUTCOME_OK))

    def test_a_later_container_cannot_lift_an_over_cap_members_past_the_cap(self):
        # Cap 3, management plus explicit p and q already listed. F1 = {a} crosses the cap and
        # carries a over-cap; F2 = {a} would list a live, so a counts against the cap for F2
        # and F2 reads over-cap too: nothing is created, three projects listed.
        f1, f2 = "folders/111111111111", "folders/222222222222"
        a = {"a": [("a", "c", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"projects": ["p", "q"], "folders": [f1[8:], f2[8:]]},
                                           {self.MGMT: [], "p": [], "q": []},
                                           searches={f1: (a, rec.OUTCOME_OK), f2: (a, rec.OUTCOME_OK)})
        self.assertEqual(created, [])
        containers = {c["id"]: c for c in self._snapshot()["containers"]}
        self.assertEqual((containers[f1]["outcome"], containers[f2]["outcome"]), (rec.OUTCOME_OVER_CAP, rec.OUTCOME_OVER_CAP))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["a"]["outcome"], rows["a"]["via"]), (rec.OUTCOME_OVER_CAP, [f1, f2]))
        self.assertEqual(len([p for p in rows.values() if p["outcome"] != rec.OUTCOME_OVER_CAP]), 3)

    def test_a_sub_folder_that_fits_lifts_its_members_out_of_the_parents_over_cap(self):
        # The CRD page's remedy: the parent crosses the cap, the declared sub-folder that holds
        # the clusters fits, and its members take the live listing; the rest stay over-cap.
        parent, sub = "folders/111111111111", "folders/222222222222"
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(5)}
        small = {"q-0": big["q-0"], "q-1": big["q-1"]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"folders": [parent[8:], sub[8:]]}, {self.MGMT: []},
                                           searches={parent: (big, rec.OUTCOME_OK), sub: (small, rec.OUTCOME_OK)})
        self.assertEqual(created, [("q-0", "c", "us-central1"), ("q-1", "c", "us-central1")])
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["q-0"]["outcome"], rows["q-2"]["outcome"]), (rec.OUTCOME_OK, rec.OUTCOME_OVER_CAP))
        containers = {c["id"]: c for c in self._snapshot()["containers"]}
        self.assertEqual((containers[parent]["outcome"], containers[sub]["outcome"]), (rec.OUTCOME_OVER_CAP, rec.OUTCOME_OK))

    def test_a_frozen_folder_that_was_over_cap_does_not_shut_its_siblings_out(self):
        # A read over-cap last run (its five members written over-cap); this run its search
        # fails and B, small, is ok. A's members are carried frozen under `unreachable` but
        # were not listed last run either, so they do not count against the cap: B lists
        # and its cluster is created.
        a, b = "folders/111111111111", "folders/222222222222"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}]
                             + [{"id": f"q-{i}", "via": [a], "state": rec.STATE_IN_SCOPE, "outcome": rec.OUTCOME_OVER_CAP}
                                for i in range(5)],
                             containers=[{"id": a, "outcome": rec.OUTCOME_OVER_CAP, "projects": 5},
                                         {"id": b, "outcome": rec.OUTCOME_OK, "projects": 1}])
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"folders": [a[8:], b[8:]]}, {self.MGMT: []},
                                           searches={a: (None, rec.OUTCOME_UNREACHABLE),
                                                     b: ({"small": [("small", "s", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual(created, [("small", "s", "us-central1")])
        containers = {c["id"]: c for c in self._snapshot()["containers"]}
        self.assertEqual((containers[a]["outcome"], containers[a]["projects"], containers[b]["outcome"]),
                         (rec.OUTCOME_UNREACHABLE, 5, rec.OUTCOME_OK))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["q-0"]["outcome"], rows["small"]["outcome"]), (rec.OUTCOME_UNREACHABLE, rec.OUTCOME_OK))
        # A frozen member that WAS listed last run still counts, so the cap does not flap
        # when the folder recovers: the same run with A's members recorded ok reads B over-cap.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}]
                             + [{"id": f"q-{i}", "via": [a], "state": rec.STATE_IN_SCOPE, "outcome": rec.OUTCOME_OK}
                                for i in range(2)],
                             containers=[{"id": a, "outcome": rec.OUTCOME_OK, "projects": 2}])
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run({"folders": [a[8:], b[8:]]}, {self.MGMT: []},
                                           searches={a: (None, rec.OUTCOME_UNREACHABLE),
                                                     b: ({"small": [("small", "s", "us-central1")]}, rec.OUTCOME_OK)})
        self.assertEqual(created, [])
        self.assertEqual({c["id"]: c["outcome"] for c in self._snapshot()["containers"]}[b], rec.OUTCOME_OVER_CAP)

    def test_a_get_credentials_403_on_a_home_that_predates_the_run_leaves_it_in_place(self):
        # The home exists but its cluster_identity cannot be read, so the create path
        # reaches it (the triple is not among the existing keys); get-credentials answers
        # 403. PRUNE keeps an unverifiable profile on purpose, so the rollback must not
        # remove it: the project reads denied, the home stays.
        home = rec.profile_name("team-a", "prod", "us-central1")

        def refuse_credentials(pr, c, l):
            if pr == "team-a":
                raise SystemExit("ERROR: failed to fetch credentials for team-a/prod: code=403 PERMISSION_DENIED")
        report, created, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                             profiles=[home], identities={home: None},
                                             searches={self.FOLDER: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)},
                                             create_raises=refuse_credentials)
        self.assertEqual(created, [])
        self.assertEqual(deleted, [])
        self.assertEqual(report["create_failed"], ["prod/us-central1"])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)
        self.assertIn(home, report["skipped_no_identity"])

    def test_a_member_whose_gke_api_is_disabled_reads_api_disabled_not_denied_on_the_create_path(self):
        # gcloud's API-disabled answer is itself a 403; the create path classifies it first,
        # the way the listing classifier does, so the snapshot sends the operator to the API
        # and not to IAM, and the second cluster in the project is not attempted.
        def api_off(pr, c, l):
            if pr == "team-a":
                raise SystemExit("ERROR: failed to fetch credentials for team-a/prod: ResponseError: code=403, "
                                 "message=Kubernetes Engine API has not been used in project team-a before or it is disabled.")
        members = {"team-a": [("team-a", "prod", "us-central1"), ("team-a", "dev", "us-central1")]}
        report, created, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                             searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                             create_raises=api_off)
        self.assertEqual(created, [])
        self.assertEqual(report["create_failed"], ["dev/us-central1"])
        self.assertEqual(deleted, [rec.profile_name("team-a", "dev", "us-central1")])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_API_DISABLED)

    def test_a_folder_to_folder_move_in_one_edit_is_held_through_the_index_lag(self):
        # team-a sat under folder 111; the operator moves it into folder 222 and swaps the
        # declaration from 111 to 222 in one edit. The index lags, so 222 resolves without
        # it: team-a is held the same day the explicit case is (its previous route names no
        # declared container, and the new container marks the edit), and lists once placed.
        old, new = "folders/111111111111", "folders/222222222222"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [old], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": old, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        report, _, deleted = self._run({"folders": [new[8:]]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       searches={new: ({}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], []))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual(rows["team-a"]["state"], rec.STATE_IN_SCOPE)
        self.assertIn(rec.ABSENT_SINCE_KEY, rows["team-a"])
        report, _, deleted = self._run({"folders": [new[8:]]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       searches={new: ({"team-a": [("team-a", "prod", "us-central1")]}, rec.OUTCOME_OK)})
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((deleted, rows["team-a"]["outcome"], rows["team-a"]["via"]), ([], rec.OUTCOME_OK, [new]))
        self.assertNotIn(rec.ABSENT_SINCE_KEY, rows["team-a"])
        # Removing 111 while 222 was already declared is the declaration speaking: retiring.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [old], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": old, "outcome": rec.OUTCOME_OK, "projects": 1},
                                         {"id": new, "outcome": rec.OUTCOME_OK, "projects": 0}])
        report, _, _ = self._run({"folders": [new[8:]]}, {self.MGMT: []},
                                 profiles=["cluster-a"], identities=ids,
                                 searches={new: ({}, rec.OUTCOME_OK)})
        self.assertEqual(report["retiring"], ["team-a"])

    def test_a_dry_run_previews_the_creates_and_outcomes_the_real_run_makes(self):
        # The per-cluster probe runs on a dry run too: a member the account cannot read
        # previews as denied with no WOULD-create, and a cluster the index still names but
        # describe says is gone is left out, the way the real run leaves them.
        members = {"team-a": [("team-a", "prod", "us-central1")], "team-b": [("team-b", "old", "us-central1")],
                   "team-c": [("team-c", "live", "us-central1")]}

        def probe(project, cluster, location, timeout=None):
            if project == "team-a":
                rec._denied_this_run.add(project)
                return None
            return project != "team-b"
        report, created, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, exists=probe, dry_run=True,
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(created, [])
        self.assertEqual(report["created"], ["live/us-central1"])
        self.assertEqual((report["projects"]["team-a"], report["projects"]["team-b"], report["projects"]["team-c"]),
                         (rec.OUTCOME_DENIED, rec.OUTCOME_OK, rec.OUTCOME_OK))

    def test_an_over_cap_members_stamp_clears_because_the_index_placed_it(self):
        old = "2020-01-01T00:00:00Z"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: old}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(4)} | {"team-a": [("team-a", "prod", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 2):
            report, _, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                     searches={self.FOLDER: (big, rec.OUTCOME_OK)})
        row = {p["id"]: p for p in self._snapshot()["projects"]}["team-a"]
        self.assertEqual(row["outcome"], rec.OUTCOME_OVER_CAP)
        self.assertNotIn(rec.ABSENT_SINCE_KEY, row)
        # A malformed stamp restarts the clock instead of keeping for ever or retiring at once.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: "yesterday"}])
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                       searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], []))
        stamp = {p["id"]: p for p in self._snapshot()["projects"]}["team-a"][rec.ABSENT_SINCE_KEY]
        self.assertNotEqual(stamp, "yesterday")

    def test_a_stamp_on_a_project_listed_as_explicit_or_placed_by_a_later_container_clears(self):
        old = "2020-01-01T00:00:00Z"
        ids = {"cluster-a": _identity("team-a", "prod")}
        # Explicit and under the folder, with a stamp from an earlier lag: listed live, the
        # stamp clears, so removing the explicit entry weeks later starts a fresh day.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit", self.FOLDER], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: old}])
        self._run({"projects": ["team-a"], "folders": ["123456789012"]}, {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")]},
                  profiles=["cluster-a"], identities=ids, searches={self.FOLDER: ({}, rec.OUTCOME_OK)})
        self.assertNotIn(rec.ABSENT_SINCE_KEY, {p["id"]: p for p in self._snapshot()["projects"]}["team-a"])
        # A container sorted first freezes and carries it; a later over-cap container's
        # successful lookup places it: the index saw it, the stamp clears.
        f1, f2 = "folders/111111111111", "folders/222222222222"
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [f1], "state": rec.STATE_IN_SCOPE, rec.ABSENT_SINCE_KEY: old}])
        big = {f"q-{i}": [(f"q-{i}", "c", "us-central1")] for i in range(4)} | {"team-a": [("team-a", "prod", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 2):
            self._run({"folders": [f1[8:], f2[8:]]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                      searches={f1: (None, rec.OUTCOME_DENIED), f2: (big, rec.OUTCOME_OK)})
        self.assertNotIn(rec.ABSENT_SINCE_KEY, {p["id"]: p for p in self._snapshot()["projects"]}["team-a"])

    def test_a_render_that_predates_containers_keeps_their_members(self):
        # Rollback to the previous release: its render has present and projects but no folders
        # or organizations key, and the CRD pruned the lists from the stored CR. It declares
        # nothing about containers, so a member reached through one is kept, not retired.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.FOLDER], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        old_render = {rec.SCOPE_PRESENT_KEY: True, "projects": [], "exclude": {"projects": [], "clusters": []}}
        path = Path(self._tmp.name) / "scope.json"
        path.write_text(json.dumps(old_render), encoding="utf-8")
        os.environ[rec.SCOPE_FILE_ENV] = str(path)
        for _ in range(2):
            report, _, deleted = self._run(None, {self.MGMT: []}, profiles=["cluster-a"], identities=ids)
            self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], [], ["cluster-a"]))
            self.assertIn("does not know", self._snapshot()["unmanaged"][0]["reason"])

    def test_a_member_whose_describe_answers_403_reads_denied(self):
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        ids = {"cluster-a": _identity("team-a", "prod")}

        def describe(project, cluster, location, timeout=None):
            rec._denied_this_run.add(project)
            return None
        report, _, _ = self._run({"folders": ["123456789012"]}, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                 searches={self.FOLDER: (members, rec.OUTCOME_OK)}, exists=describe)
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)
        self.assertEqual({p["id"]: p["outcome"] for p in self._snapshot()["projects"]}["team-a"], rec.OUTCOME_DENIED)

    def test_describe_classifies_a_403_as_denied_for_the_project(self):
        err = subprocess.CalledProcessError(1, ["gcloud"], stderr='ERROR: (gcloud.container.clusters.describe) ResponseError: code=403, message=Required "container.clusters.get" permission')
        with mock.patch.object(rec.sandbox_exec, "run", side_effect=err):
            rec._denied_this_run.clear()
            self.assertIsNone(rec._cluster_exists("team-a", "prod", "us-central1"))
            self.assertEqual(rec._denied_this_run, {"team-a"})

    def test_search_container_parses_results_and_classifies_failures(self):
        out = json.dumps([self._asset("team-a", "prod", "us-central1"), self._asset("team-a", "dev", "us-central1-a", zonal=True)])
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout=out)) as run:
            members, outcome = rec._search_container(self.FOLDER)
        self.assertEqual(outcome, rec.OUTCOME_OK)
        self.assertEqual(members, {"team-a": [("team-a", "prod", "us-central1"), ("team-a", "dev", "us-central1-a")]})
        # A row this parser cannot read is a shape this run does not know, not a foreign asset
        # to skip: the search is filtered to clusters, so the container freezes rather than
        # resolving empty and retiring every member a day later.
        odd = json.dumps([self._asset("team-a", "prod", "us-central1"), {"name": "//container.googleapis.com/projects/x/regions/r/clusters/c"}])
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout=odd)), mock.patch.object(rec, "log") as logged:
            self.assertEqual(rec._search_container(self.FOLDER), (None, rec.OUTCOME_UNREACHABLE))
        self.assertIn("shape this run cannot read", " ".join(str(c) for c in logged.call_args_list))
        self.assertIn(f"--scope={self.FOLDER}", run.call_args[0][0])
        self.assertIn(f"--asset-types={rec.ASSET_TYPE_CLUSTER}", run.call_args[0][0])
        self.assertIn(f"--format={rec.ASSET_SEARCH_FORMAT}", run.call_args[0][0])
        # Output the proxy cut at its cap is not a transient: the log names the cause, the
        # outcome stays unreachable, and the container freezes rather than resolving empty.
        cut = mock.Mock(stdout='[{"name": "//container.googleapis.com/projects/a/locations/l/clu', stderr="credential proxy output truncated at 8388608 bytes")
        with mock.patch.object(rec.sandbox_exec, "run", return_value=cut), mock.patch.object(rec, "log") as logged:
            self.assertEqual(rec._search_container(self.FOLDER), (None, rec.OUTCOME_UNREACHABLE))
        self.assertIn("cut the search output at its cap", " ".join(str(c) for c in logged.call_args_list))
        # The shipped shim exits 74 on a cut reply, which `check=True` raises; the marker is
        # still read first, so the log names the cap rather than a failed call.
        cut_74 = subprocess.CalledProcessError(74, ["gcloud"], output='[{"name": "//container.googleapis.com/projects/a/locations/l/clu',
                                               stderr="credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)")
        with mock.patch.object(rec.sandbox_exec, "run", side_effect=cut_74), mock.patch.object(rec, "log") as logged:
            self.assertEqual(rec._search_container(self.FOLDER), (None, rec.OUTCOME_UNREACHABLE))
        self.assertIn("cut the search output at its cap", " ".join(str(c) for c in logged.call_args_list))
        self.assertNotIn("Cloud Asset Inventory failed", " ".join(str(c) for c in logged.call_args_list))
        for stderr, want in (("PERMISSION_DENIED", rec.OUTCOME_DENIED),
                             ("Cloud Asset API has not been used in project 1 before or it is disabled", rec.OUTCOME_API_DISABLED),
                             ("connection reset", rec.OUTCOME_UNREACHABLE)):
            err = subprocess.CalledProcessError(1, ["gcloud"], stderr=stderr)
            with mock.patch.object(rec.sandbox_exec, "run", side_effect=err):
                self.assertEqual(rec._search_container(self.FOLDER), (None, want), stderr)

    def test_the_scope_lookups_go_through_the_command_runner_when_one_is_set(self):
        # The scope publisher runs these four lookups with its broker runner; unset, they keep
        # the sandbox route, so the reconcile's own path does not change.
        lookups = (
            (lambda: rec._list_project("team-a"),
             ["gcloud", "container", "clusters", "list", "--project", "team-a", "--format=value(name,location)"]),
            (lambda: rec._search_container(self.FOLDER),
             ["gcloud", "asset", "search-all-resources", f"--scope={self.FOLDER}",
              "--asset-types=container.googleapis.com/Cluster", "--format=json(name,location)"]),
            (lambda: rec._resolve_selector("sharedVpcHosts/host-project"),
             ["gcloud", "compute", "shared-vpc", "list-associated-resources", "host-project", "--format=json(id,type)"]),
            (lambda: rec._resolve_selector("metricsScopes/scope-project"),
             ["gcloud", "beta", "monitoring", "metrics-scopes", "describe",
              "locations/global/metricsScopes/scope-project", "--format=json(name,monitoredProjects)"]),
            (lambda: rec._project_id_of("123456789012"),
             ["gcloud", "projects", "describe", "123456789012", "--format=value(projectId)"]),
        )
        for lookup, argv in lookups:
            runner = mock.Mock(return_value=mock.Mock(stdout="", stderr=""))
            with mock.patch.object(rec, "COMMAND_RUNNER", runner), \
                    mock.patch.object(rec.sandbox_exec, "run") as sandboxed, mock.patch.object(rec, "log"):
                lookup()
            self.assertEqual(runner.call_args[0][0], argv)
            self.assertTrue(runner.call_args[1]["check"])
            # A COMMAND_RUNNER sets the shim's deadline in its own environment (scope_publisher).
            self.assertNotIn("remote_env", runner.call_args[1])
            sandboxed.assert_not_called()
            with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="", stderr="")) as sandboxed, \
                    mock.patch.object(rec, "log"):
                lookup()
            self.assertEqual(sandboxed.call_args[0][0], argv)
            self.assertEqual(
                {rec.credential_proxy_client.RETRY_DEADLINE_ENV: str(rec.SHIM_RETRY_DEADLINE_SECONDS)},
                sandboxed.call_args[1]["remote_env"],
            )

    def test_the_lookups_cap_leaves_the_shim_no_retry(self):
        # The cap holds one admission wait and part of one gcloud run, so the
        # deadline the lookups pass admits not even a refusal answered at once.
        client = rec.credential_proxy_client
        deadline = float(rec.SHIM_RETRY_DEADLINE_SECONDS)
        self.assertEqual(max(0, rec.LIST_TIMEOUT_SECONDS - rec.BROKER_GCLOUD_RUN_SECONDS), deadline)
        shortest = client.BROKER_ADMISSION_WAIT_SECONDS + client.RETRY_JITTER_FLOOR * client.RETRY_BACKOFF_BASE_SECONDS
        self.assertGreater(shortest, deadline)
        self.assertIsNone(client.retry_wait(1, 0.0, None, random.Random(1), lambda: 0.0, deadline=deadline))

    def test_the_notification_counts_unlisted_projects_past_a_limit_and_names_containers(self):
        report = {"created": ["cluster-x"], "pruned": [], "create_failed": [], "skipped_error": [],
                  "projects": {f"proj-{i:04d}": rec.OUTCOME_OVER_CAP for i in range(30)} | {self.MGMT: rec.OUTCOME_OK},
                  "containers": [{"id": "organizations/111", "outcome": rec.OUTCOME_OVER_CAP, "projects": 30}]}
        text = rec._format_notification(report)
        # An over-cap container resolved; it is not reported as one that could not.
        self.assertNotIn("could not be resolved", text)
        self.assertIn(f"1 folder(s)/organisation(s) resolved past the listing cap of {rec.RESOLVED_SET_CAP}", text)
        self.assertIn("`organizations/111` (30 project(s))", text)
        self.assertIn("exclude.projects", text)
        report["containers"].append({"id": "folders/222", "outcome": rec.OUTCOME_DENIED, "projects": 2})
        text = rec._format_notification(report)
        self.assertIn("1 scope selector(s) (folder, organisation, Shared VPC host or Metrics Scope) could not be resolved (members carried, profiles kept): `folders/222` (denied, 2 project(s)).", text)
        self.assertIn("30 project(s) in scope could not be listed", text)
        self.assertIn(f"and {30 - rec.NOTIFY_UNLISTED_LIMIT} more (see fleet_scope.json)", text)
        self.assertEqual(text.count("`proj-"), rec.NOTIFY_UNLISTED_LIMIT)
        self.assertLess(len(text), 1500)

    def test_an_unrelated_profile_of_unknown_identity_does_not_keep_a_project_retiring(self):
        # gone's last profile goes this tick; a hand-made directory with no identity, never
        # attributed to gone, must not pin gone in the snapshot, or a cluster onboarded there
        # by hand later would be pruned instead of kept as never in scope.
        (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(json.dumps(
            {"projects": [{"id": "gone", "state": rec.STATE_RETIRING}], "profiles": {"cluster-g": "gone"}}),
            encoding="utf-8")
        ids = {"cluster-g": _identity("gone", "g"), "hand-made": None}
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-g", "hand-made"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), (["cluster-g"], []))
        self.assertEqual([p["id"] for p in self._snapshot()["projects"]], [self.MGMT])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-g2", "hand-made"],
                                       identities={"cluster-g2": _identity("gone", "g2"), "hand-made": None})
        self.assertEqual((deleted, report["unmanaged"]), ([], ["cluster-g2"]))
        self.assertEqual(self._snapshot()["unmanaged"][0]["reason"], "never in scope")

    def test_the_snapshot_attributes_every_readable_profile_to_its_project(self):
        report, _, _ = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                 profiles=["cluster-m1", "cluster-h"],
                                 identities={"cluster-m1": _identity(self.MGMT, "m1"), "cluster-h": _identity("hand", "h")})
        self.assertEqual(self._snapshot()["profiles"], {"cluster-h": "hand", "cluster-m1": self.MGMT})

    def test_a_retiring_project_stays_in_the_snapshot_until_its_profiles_are_gone(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        # The delete fails this tick: the home survives, so the project stays retiring and the
        # next run tries again rather than reading the survivor as never in scope.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")},
                                       delete_removes=False)
        self.assertEqual(deleted, ["cluster-g"])
        self.assertIn("gone", report["retiring"])
        self.assertEqual([(p["id"], p["clusters"]) for p in self._snapshot()["projects"] if p["state"] == rec.STATE_RETIRING], [("gone", 1)])

    def test_explicit_projects_past_the_cap_read_over_cap_and_are_not_listed(self):
        scope = {"projects": ["b", "c", "a"]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, created, _ = self._run(scope, {
                self.MGMT: [], "a": [("a", "x", "us-central1")], "b": [("b", "y", "us-central1")],
                "c": [("c", "z", "us-central1")],
            })
        self.assertEqual(created, [("a", "x", "us-central1"), ("b", "y", "us-central1")])
        self.assertEqual(report["projects"], {self.MGMT: "ok", "a": "ok", "b": "ok", "c": rec.OUTCOME_OVER_CAP})

    def test_reconcile_exclude_still_works_beside_a_scope(self):
        scope = {"projects": ["other"]}
        report, created, _ = self._run(scope, {self.MGMT: [], "other": [("other", "skipme", "us-central1"),
                                                                        ("other", "keep", "us-central1")]},
                                       extra_exclude={"skipme"})
        self.assertEqual(created, [("other", "keep", "us-central1")])

    def test_an_unreadable_scope_file_falls_back_to_the_management_project(self):
        path = Path(self._tmp.name) / "scope.json"
        path.write_text("{not json", encoding="utf-8")
        os.environ[rec.SCOPE_FILE_ENV] = str(path)
        report, created, _ = self._run(None, {self.MGMT: [(self.MGMT, "m", "us-central1")],
                                              "other": [("other", "o", "us-central1")]})
        self.assertEqual(created, [(self.MGMT, "m", "us-central1")])

    def test_an_unresolved_management_project_switches_the_scope_prune_off(self):
        # The previous snapshot always names the management project, so a tick that
        # cannot resolve it would otherwise read every management profile as dropped.
        self._write_previous([{"id": self.MGMT, "state": rec.STATE_IN_SCOPE}])
        report, _, deleted = self._run({"projects": []}, {}, management=None,
                                       profiles=["cluster-m1", "cluster-m2"],
                                       identities={"cluster-m1": _identity(self.MGMT, "m1"),
                                                   "cluster-m2": _identity(self.MGMT, "m2")})
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["unmanaged"]), ["cluster-m1", "cluster-m2"])
        self.assertEqual(report["kept"], ["cluster-m1", "cluster-m2"])

    def test_a_corrupt_scope_file_switches_the_scope_prune_off(self):
        self._write_previous([{"id": "other", "state": rec.STATE_IN_SCOPE}])
        path = Path(self._tmp.name) / "scope.json"
        path.write_text("[1, 2]", encoding="utf-8")   # valid JSON, not a declaration
        os.environ[rec.SCOPE_FILE_ENV] = str(path)
        report, created, deleted = self._run(None, {self.MGMT: [(self.MGMT, "m", "us-central1")]},
                                             profiles=["cluster-o"], identities={"cluster-o": _identity("other", "o")})
        self.assertEqual(deleted, [])
        self.assertEqual(created, [(self.MGMT, "m", "us-central1")])  # the management project still reconciles
        self.assertEqual(report["unmanaged"], ["cluster-o"])

    def test_an_empty_declaration_from_the_operator_is_a_declaration(self):
        # The operator renders {"present": true, "projects": [], "exclude": {...}} for a CR
        # whose scope block is present but empty; that is a declaration, and a project
        # dropped from it retires (an absent block, present=false, is the case that does not).
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        report, _, deleted = self._run({"projects": [], "exclude": {"projects": [], "clusters": []}},
                                       {self.MGMT: []}, profiles=["cluster-g"],
                                       identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, ["cluster-g"])

    def test_a_missing_scope_file_is_not_a_declaration(self):
        # Variable set, file absent: the render did not reach the pod (a rollback, a
        # ConfigMap mid-resync). Create still runs; the scope prune does not.
        self._write_previous([{"id": "gone", "state": rec.STATE_IN_SCOPE}])
        os.environ[rec.SCOPE_FILE_ENV] = str(Path(self._tmp.name) / "absent.json")
        report, created, deleted = self._run(None, {self.MGMT: [(self.MGMT, "m", "us-central1")]},
                                             profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, [])
        self.assertEqual(created, [(self.MGMT, "m", "us-central1")])
        self.assertTrue(report["create_pass_ran"])
        # Nothing dropped it, so it is carried forward in scope, not written as retiring.
        carried = next(p for p in self._snapshot()["projects"] if p["id"] == "gone")
        self.assertEqual((carried["state"], carried["outcome"]), (rec.STATE_IN_SCOPE, rec.OUTCOME_UNREACHABLE))
        self.assertEqual(report["retiring"], [])

    def test_a_project_dropped_on_an_unclean_tick_is_carried_and_takes_two_clean_runs(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_IN_SCOPE}])
        gone = {"cluster-g": _identity("gone", "g")}
        # Tick 1: a flaky lookup; the drop is not judged, the project is carried forward.
        report, _, deleted = self._run({"projects": ["flaky"]},
                                       {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-g"], identities=gone)
        self.assertEqual((deleted, report["retiring"]), ([], []))
        rows = {p["id"]: p["state"] for p in self._snapshot()["projects"]}
        self.assertEqual(rows["gone"], rec.STATE_IN_SCOPE)
        # Tick 2: the first clean run marks it retiring.
        report, _, deleted = self._run({"projects": ["flaky"]}, {self.MGMT: [], "flaky": []},
                                       profiles=["cluster-g"], identities=gone)
        self.assertEqual((deleted, report["retiring"]), ([], ["gone"]))
        # Tick 3: unclean again; still retiring, not pruned, count not restarted.
        report, _, deleted = self._run({"projects": ["flaky"]},
                                       {self.MGMT: [], "flaky": (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=["cluster-g"], identities=gone)
        self.assertEqual((deleted, report["retiring"]), ([], ["gone"]))
        # Tick 4: the next clean run prunes.
        report, _, deleted = self._run({"projects": ["flaky"]}, {self.MGMT: [], "flaky": []},
                                       profiles=["cluster-g"], identities=gone)
        self.assertEqual(deleted, ["cluster-g"])

    def test_a_malformed_previous_snapshot_does_not_abort_the_run(self):
        for body in ("[1, 2]", '{"projects": null}', '{"projects": [1, "x", {"id": "z"}]}'):
            (Path(self._tmp.name) / rec.SNAPSHOT_FILE).write_text(body, encoding="utf-8")
            report, created, deleted = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m", "us-central1")]},
                                                 profiles=["cluster-h"], identities={"cluster-h": _identity("hand", "h")})
            self.assertEqual(created, [(self.MGMT, "m", "us-central1")], body)
            self.assertEqual(deleted, [], body)
            self.assertTrue(report["create_pass_ran"], body)

    def test_an_unresolved_management_project_leaves_the_roster_unreconciled_even_with_a_scope(self):
        report, created, _ = self._run({"projects": ["other"]}, {"other": [("other", "o", "us-central1")]},
                                       management=None)
        self.assertEqual(created, [("other", "o", "us-central1")])
        self.assertFalse(report["create_pass_ran"])

    def test_only_the_management_projects_own_listing_reconciles_the_roster(self):
        report, created, _ = self._run({"projects": ["other"]},
                                       {self.MGMT: (None, rec.OUTCOME_UNREACHABLE), "other": [("other", "o", "us-central1")]})
        self.assertEqual(created, [("other", "o", "us-central1")])
        self.assertFalse(report["create_pass_ran"])

    def test_a_changed_management_project_keeps_the_old_ones_profiles(self):
        # RECONCILE_PROJECT removed or re-pointed, or the metadata server naming another project
        # (a fallback answer that disagrees is the unresolved case, tested below): the old
        # management project reads as dropped, and nothing in the declaration changed.
        self._write_previous([{"id": "old-mgmt", "via": ["management"], "state": rec.STATE_IN_SCOPE}])
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-x"], identities={"cluster-x": _identity("old-mgmt", "x")})
        self.assertEqual(deleted, [])
        self.assertEqual(report["unmanaged"], ["cluster-x"])
        self.assertEqual(self._snapshot()["unmanaged"][0]["reason"],
                         "was the management project until this run; retiring, pruned on the next clean run")
        self.assertEqual([p["id"] for p in self._snapshot()["projects"] if p["state"] == rec.STATE_RETIRING], ["old-mgmt"])
        # The next clean run prunes it like any dropped project, unless it is named in the scope.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-x"], identities={"cluster-x": _identity("old-mgmt", "x")})
        self.assertEqual(deleted, ["cluster-x"])
        self.assertEqual(report["retiring"], [])

    def test_a_fallback_answer_that_disagrees_with_the_previous_run_is_treated_as_unresolved(self):
        # Metadata timed out and the broker's gcloud config named another project: two such
        # ticks in a row must not retire and then prune the real management project's profiles.
        mgmt_profiles = {"cluster-m1": _identity(self.MGMT, "m1")}
        self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                  profiles=["cluster-m1"], identities=mgmt_profiles)
        for _ in range(2):
            report, created, deleted = self._run({"projects": []}, {"other-proj": []}, management="other-proj",
                                                 profiles=["cluster-m1"], identities=mgmt_profiles, authoritative=False)
            self.assertEqual((deleted, created), ([], []))
            self.assertEqual(report["retiring"], [])
            self.assertFalse(report["create_pass_ran"])
            rows = {p["id"]: (p["via"], p["outcome"]) for p in self._snapshot()["projects"]}
            self.assertEqual(rows, {self.MGMT: ([rec.VIA_MANAGEMENT], rec.OUTCOME_UNREACHABLE)})
        # Metadata is back: the management project lists again and nothing was lost.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                       profiles=["cluster-m1"], identities=mgmt_profiles)
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-m1"])

    def test_a_fallback_answer_on_the_first_run_is_the_management_project(self):
        # No previous snapshot: nothing to disagree with, so the fallback answer stands.
        report, created, _ = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                       authoritative=False)
        self.assertTrue(report["create_pass_ran"])
        self.assertEqual(created, [(self.MGMT, "m1", "us-central1")])

    def test_a_retiring_project_re_declared_before_the_second_run_returns_to_scope(self):
        self._write_previous([{"id": "p", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-p": _identity("p", "p1")}
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-p"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), ([], ["p"]))
        report, _, deleted = self._run({"projects": ["p"]}, {self.MGMT: [], "p": [("p", "p1", "us-central1")]},
                                       profiles=["cluster-p"], identities=ids)
        self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], [], []))
        rows = {q["id"]: (q["state"], q["via"]) for q in self._snapshot()["projects"]}
        self.assertEqual(rows["p"], (rec.STATE_IN_SCOPE, [rec.VIA_EXPLICIT]))
        # Dropped again: the count starts over, retiring rather than pruned.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []}, profiles=["cluster-p"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), ([], ["p"]))

    def test_a_glob_newly_matching_an_explicit_project_retires_it_over_two_runs(self):
        ids = {"cluster-s": _identity("team-scratch", "s1")}
        self._run({"projects": ["team-scratch"]}, {self.MGMT: [], "team-scratch": [("team-scratch", "s1", "us-central1")]},
                  profiles=["cluster-s"], identities=ids)
        scope = {"projects": ["team-scratch"], "exclude": {"projects": ["*-scratch"]}}
        report, _, deleted = self._run(scope, {self.MGMT: []}, profiles=["cluster-s"], identities=ids)
        self.assertEqual((deleted, report["retiring"], report["unmanaged"]), ([], ["team-scratch"], ["cluster-s"]))
        report, _, deleted = self._run(scope, {self.MGMT: []}, profiles=["cluster-s"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), (["cluster-s"], []))

    def test_a_changed_management_project_named_in_the_scope_stays_managed(self):
        self._write_previous([{"id": "old-mgmt", "via": ["management"], "state": rec.STATE_IN_SCOPE}])
        report, _, deleted = self._run({"projects": ["old-mgmt"]}, {self.MGMT: [], "old-mgmt": []},
                                       profiles=["cluster-x"], identities={"cluster-x": _identity("old-mgmt", "x")})
        self.assertEqual(deleted, [])
        self.assertEqual(report["unmanaged"], [])
        self.assertEqual(report["retiring"], [])

    def test_a_retiring_project_stays_retiring_on_a_tick_that_could_not_read_the_declaration(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        self._write_scope("{not json")
        report, _, deleted = self._run(None, {self.MGMT: []},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, [])
        self.assertEqual(report["retiring"], ["gone"])
        rows = [(p["id"], p["state"]) for p in self._snapshot()["projects"] if p["id"] == "gone"]
        self.assertEqual(rows, [("gone", rec.STATE_RETIRING)])
        # The next clean run prunes: the unreadable tick did not restart the count.
        report, _, deleted = self._run({"projects": []}, {self.MGMT: []},
                                       profiles=["cluster-g"], identities={"cluster-g": _identity("gone", "g")})
        self.assertEqual(deleted, ["cluster-g"])

    def test_dry_run_deletes_nothing_and_writes_no_snapshot(self):
        self._write_previous([{"id": "gone", "state": rec.STATE_RETIRING}])
        before = (self.homes / rec.SNAPSHOT_FILE).read_bytes()
        report, created, deleted = self._run(
            {"projects": [], "exclude": {"clusters": [{"projectId": self.MGMT, "location": "us-central1", "clusterName": "x"}]}},
            {self.MGMT: [(self.MGMT, "new", "us-central1"), (self.MGMT, "x", "us-central1")]},
            profiles=["cluster-g", "cluster-x"],
            identities={"cluster-g": _identity("gone", "g"), "cluster-x": _identity(self.MGMT, "x")},
            dry_run=True)
        self.assertEqual((deleted, created), ([], []))
        self.assertEqual(sorted(report["pruned"]), ["cluster-g", "cluster-x"])
        self.assertEqual(report["created"], ["new/us-central1"])
        self.assertEqual(report["retiring"], ["gone"])
        self.assertEqual((self.homes / rec.SNAPSHOT_FILE).read_bytes(), before)

    def test_an_unresolved_tick_keeps_naming_the_management_project_so_the_next_tick_cannot_prune_it(self):
        mgmt_profiles = {"cluster-m1": _identity(self.MGMT, "m1")}
        # Tick 1: normal.
        self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                  profiles=["cluster-m1"], identities=mgmt_profiles)
        # Tick 2: the management project cannot be resolved.
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        report, _, deleted = self._run({"projects": []}, {}, management=None,
                                       profiles=["cluster-m1"], identities=mgmt_profiles)
        self.assertEqual(deleted, [])
        self.assertEqual(report["retiring"], [])
        carried = next(p for p in self._snapshot()["projects"] if p["id"] == self.MGMT)
        self.assertEqual((carried["via"], carried["outcome"], carried["state"]),
                         (["management"], rec.OUTCOME_UNREACHABLE, rec.STATE_IN_SCOPE))
        # Tick 3: resolved again; nothing was dropped, nothing is pruned.
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        report, _, deleted = self._run({"projects": []}, {self.MGMT: [(self.MGMT, "m1", "us-central1")]},
                                       profiles=["cluster-m1"], identities=mgmt_profiles)
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-m1"])
        # Tick 3': resolved to a different project instead; the old one is kept, not pruned.
        os.environ.pop(rec.SCOPE_FILE_ENV, None)
        report, _, deleted = self._run({"projects": []}, {"other-mgmt": []}, management="other-mgmt",
                                       profiles=["cluster-m1"], identities=mgmt_profiles)
        self.assertEqual(deleted, [])
        self.assertEqual(report["unmanaged"], ["cluster-m1"])

    def test_a_carried_forward_management_project_that_is_also_explicit_is_listed_once(self):
        self._write_previous([{"id": "p1", "via": ["management"], "state": rec.STATE_IN_SCOPE}])
        report, created, _ = self._run({"projects": ["p1"]}, {"p1": [("p1", "c", "us-central1")]}, management=None)
        rows = [p for p in self._snapshot()["projects"] if p["id"] == "p1"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["via"], ["explicit", "management"])
        self.assertEqual(rows[0]["outcome"], rec.OUTCOME_OK)
        self.assertEqual(created, [("p1", "c", "us-central1")])
        self.assertEqual(report["projects"], {"p1": rec.OUTCOME_OK})

    # ---- phase 3: Shared VPC hosts and Metrics Scopes, resolved to explicit projects ----

    HOST = "sharedVpcHosts/host-proj"
    SCOPE = "metricsScopes/mon-proj"

    def _recording_exists(self):
        calls: list = []

        def exists(project, cluster, location, timeout=None):
            calls.append((project, cluster, location))
            return True
        return exists, calls

    def test_a_shared_vpc_host_resolves_its_service_projects_which_list_their_own_clusters(self):
        exists, probes = self._recording_exists()
        report, created, _ = self._run({"sharedVpcHosts": ["host-proj"]},
                                       {self.MGMT: [], "svc-a": [("svc-a", "prod", "us-central1")],
                                        "svc-b": [("svc-b", "dev", "europe-west1")]},
                                       selectors={self.HOST: (["svc-b", "svc-a"], rec.OUTCOME_OK)}, exists=exists)
        # Filled after the management project, sorted by ID, each listed by its own call.
        self.assertEqual(created, [("svc-a", "prod", "us-central1"), ("svc-b", "dev", "europe-west1")])
        snap = self._snapshot()
        self.assertEqual(snap["resolver"], rec.RESOLVER_EXPLICIT)
        self.assertEqual(snap["containers"], [{"id": self.HOST, "outcome": rec.OUTCOME_OK, "projects": 2}])
        rows = {p["id"]: p for p in snap["projects"]}
        self.assertEqual((rows["svc-a"]["via"], rows["svc-a"]["outcome"], rows["svc-a"]["clusters"]), ([self.HOST], rec.OUTCOME_OK, 1))
        self.assertNotIn(rec.NUMBER_KEY, rows["svc-a"])
        self.assertEqual(snap["declared"]["sharedVpcHosts"], ["host-proj"])
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK, "svc-a": rec.OUTCOME_OK, "svc-b": rec.OUTCOME_OK})
        # A selector member's listing is its permission check: no per-cluster probe before create.
        self.assertEqual(probes, [])

    def test_a_metrics_scope_names_its_monitored_projects_by_number_and_keeps_the_number(self):
        report, created, _ = self._run({"metricsScopes": ["mon-proj"]},
                                       {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")],
                                        "team-b": [("team-b", "dev", "us-central1")]},
                                       selectors={self.SCOPE: (["222", "111"], rec.OUTCOME_OK)},
                                       numbers={"111": ("team-a", rec.OUTCOME_OK), "222": ("team-b", rec.OUTCOME_OK)})
        self.assertEqual(created, [("team-a", "prod", "us-central1"), ("team-b", "dev", "us-central1")])
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["team-a"]["via"], rows["team-a"]["outcome"], rows["team-a"][rec.NUMBER_KEY]),
                         ([self.SCOPE], rec.OUTCOME_OK, "111"))
        self.assertEqual(rows["team-b"][rec.NUMBER_KEY], "222")
        self.assertNotIn(rec.NUMBER_KEY, rows[self.MGMT])

    def test_a_monitored_project_that_cannot_be_named_is_reported_by_number_and_not_listed(self):
        listed: list[str] = []

        def lister(project, timeout=None):
            listed.append(project)
            return [(project, "c", "us-central1")], rec.OUTCOME_OK
        # First run: 222 has never been named; the account holds no role there.
        report, created, _ = self._run({"metricsScopes": ["mon-proj"]}, lister,
                                       selectors={self.SCOPE: (["111", "222"], rec.OUTCOME_OK)},
                                       numbers={"111": ("team-a", rec.OUTCOME_OK)})
        self.assertEqual(created, [(self.MGMT, "c", "us-central1"), ("team-a", "c", "us-central1")])
        self.assertNotIn("222", listed)
        snap = self._snapshot()
        self.assertEqual(snap["containers"], [{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 2}])
        rows = {p["id"]: p for p in snap["projects"]}
        self.assertEqual((rows["222"]["via"], rows["222"]["outcome"], rows["222"]["clusters"], rows["222"][rec.NUMBER_KEY]),
                         ([self.SCOPE], rec.OUTCOME_DENIED, None, "222"))
        self.assertEqual(report["projects"]["222"], rec.OUTCOME_DENIED)
        # A member no run has named holds the scope prune (its number could be any project);
        # one an earlier run named does not: reported under its ID, and a project the
        # declaration dropped still retires. (p-old was in scope last run and is named by nothing now.)
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"},
                              {"id": "p-old", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-old": _identity("p-old", "c"), "cluster-a": _identity("team-a", "c")}
        # Second run: the grant in team-a was revoked, so 111 cannot be named either; the
        # snapshot recorded its number, so it is reported under its ID and its profile kept.
        report, created, deleted = self._run({"metricsScopes": ["mon-proj"]}, lister,
                                             profiles=["cluster-old", "cluster-a"], identities=ids,
                                             selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)})
        self.assertEqual((created, deleted), ([(self.MGMT, "c", "us-central1")], []))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["team-a"]["outcome"], rows["team-a"][rec.NUMBER_KEY], rows["team-a"]["state"]),
                         (rec.OUTCOME_DENIED, "111", rec.STATE_IN_SCOPE))
        self.assertIn("cluster-a", report["kept"])
        self.assertNotIn("cluster-a", report["unmanaged"])
        self.assertEqual(report["retiring"], ["p-old"])

    def test_a_number_and_an_id_for_the_same_project_from_two_selectors_make_one_row(self):
        report, created, _ = self._run({"sharedVpcHosts": ["host-proj"], "metricsScopes": ["mon-proj"]},
                                       {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")]},
                                       selectors={self.HOST: (["team-a"], rec.OUTCOME_OK), self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                       numbers={"111": ("team-a", rec.OUTCOME_OK)})
        self.assertEqual(created, [("team-a", "prod", "us-central1")])
        rows = [p for p in self._snapshot()["projects"] if p["id"] == "team-a"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["via"], rows[0][rec.NUMBER_KEY]), ([self.SCOPE, self.HOST], "111"))

    def test_a_project_one_selector_names_live_is_listed_when_anothers_naming_call_fails(self):
        # Last run named 111 as team-a. This run the naming call fails (a slow pool, a revoked
        # grant on the resourcemanager read) while the Shared VPC host still names team-a by
        # ID: the live selector wins, the project lists, and the row carries both vias.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        for naming in (rec.OUTCOME_UNREACHABLE, rec.OUTCOME_DENIED):
            report, created, _ = self._run({"sharedVpcHosts": ["host-proj"], "metricsScopes": ["mon-proj"]},
                                           {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")]},
                                           selectors={self.HOST: (["team-a"], rec.OUTCOME_OK), self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                           numbers={"111": (None, naming)})
            self.assertEqual(created, [("team-a", "prod", "us-central1")], naming)
            rows = [p for p in self._snapshot()["projects"] if p["id"] == "team-a"]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["outcome"], rows[0]["via"], rows[0][rec.NUMBER_KEY]),
                             (rec.OUTCOME_OK, [self.SCOPE, self.HOST], "111"), naming)
            self.assertEqual(report["retiring"], [])
        # Without the live selector the same failure is reported under the recorded ID, not listed.
        report, created, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")]},
                                       selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)}, numbers={"111": (None, rec.OUTCOME_DENIED)})
        self.assertEqual(created, [])
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_DENIED)

    def test_a_retiring_row_keeps_its_number_so_a_relinked_project_the_run_cannot_name_is_kept(self):
        # Run N named 111 as team-a. Run N+1: unlinked, retiring. Run N+2: linked again while
        # the naming call is refused. Without the number on the retiring row the member would be
        # reported as the bare number and team-a, still retiring and absent, would be pruned.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        report, _, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], ["team-a"]))
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-a")
        self.assertEqual((row["state"], row[rec.NUMBER_KEY]), (rec.STATE_RETIRING, "111"))
        report, _, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)}, numbers={"111": (None, rec.OUTCOME_DENIED)})
        self.assertEqual((deleted, report["retiring"], report["projects"]["team-a"]), ([], [], rec.OUTCOME_DENIED))
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-a")
        self.assertEqual((row["state"], row["via"], row[rec.NUMBER_KEY]), (rec.STATE_IN_SCOPE, [self.SCOPE], "111"))
        self.assertIn("cluster-a", report["kept"])

    def test_a_project_that_is_also_explicit_or_the_management_project_keeps_the_number_it_was_named_by(self):
        # Declared in `projects` and named by the scope: the row carries the number, so the
        # documented migration (drop the explicit entry) survives a refused naming call.
        report, _, _ = self._run({"projects": ["team-b"], "metricsScopes": ["mon-proj"]},
                                 {self.MGMT: [], "team-b": [("team-b", "prod", "us-central1")]},
                                 selectors={self.SCOPE: (["222", "999"], rec.OUTCOME_OK)},
                                 numbers={"222": ("team-b", rec.OUTCOME_OK), "999": (self.MGMT, rec.OUTCOME_OK)})
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["team-b"]["via"], rows["team-b"][rec.NUMBER_KEY]), ([rec.VIA_EXPLICIT, self.SCOPE], "222"))
        self.assertEqual(rows[self.MGMT][rec.NUMBER_KEY], "999")
        ids = {"cluster-b": _identity("team-b", "prod")}
        report, _, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                       profiles=["cluster-b"], identities=ids,
                                       selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)}, numbers={"222": (None, rec.OUTCOME_DENIED)})
        self.assertEqual((deleted, report["retiring"], report["projects"]["team-b"]), ([], [], rec.OUTCOME_DENIED))
        self.assertIn("cluster-b", report["kept"])

    def test_a_container_that_places_a_project_whose_naming_call_failed_lists_it(self):
        # The scope named 222 last run as team-a; this run the naming call is cut, but the folder
        # places team-a with its clusters: the folder's listing wins, as it does over a frozen row.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "222"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        report, created, _ = self._run({"metricsScopes": ["mon-proj"], "folders": ["123456789012"]}, {self.MGMT: []},
                                       selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)}, numbers={"222": (None, rec.OUTCOME_UNREACHABLE)},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(created, [("team-a", "prod", "us-central1")])
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-a")
        self.assertEqual((row["outcome"], row["via"], row["clusters"], row[rec.NUMBER_KEY]),
                         (rec.OUTCOME_OK, [self.FOLDER, self.SCOPE], 1, "222"))
        # The naming failure was unreachable, and it did not hold the prune: a clean run.
        self.assertEqual(report["projects"]["team-a"], rec.OUTCOME_OK)

    def test_a_project_id_the_scope_cannot_carry_reads_denied_and_does_not_hold_the_prune(self):
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="example.com:legacy\n")), \
             mock.patch.object(rec, "log") as logged:
            self.assertEqual(rec._project_id_of("333"), ("example.com:legacy", rec.OUTCOME_DENIED))
        self.assertIn("cannot carry", " ".join(str(c) for c in logged.call_args_list))
        # End to end: the member is reported by number, and a project the declaration dropped
        # still retires this run, because a denied member does not hold the scope prune.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "p-old", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-old": _identity("p-old", "c")}
        report, _, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                 profiles=["cluster-old"], identities=ids,
                                 selectors={self.SCOPE: (["333"], rec.OUTCOME_OK)}, numbers={"333": ("example.com:legacy", rec.OUTCOME_DENIED)})
        self.assertEqual(report["projects"]["333"], rec.OUTCOME_DENIED)
        self.assertEqual(report["retiring"], ["p-old"])
        self.assertNotIn("unnamed", next(p for p in self._snapshot()["projects"] if p["id"] == "333"))

    def test_a_member_no_run_has_named_holds_the_scope_prune_so_a_one_edit_migration_is_safe(self):
        # team-b was explicit last run and was never named by number. This edit drops it from
        # `projects` and declares the scope that reaches it, and the naming call for its number
        # answers 403 (a custom role set without resourcemanager.projects.get, or a deny). The
        # run cannot tell 222 from team-b, so nothing retires; team-b is carried in scope.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-b", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-b": _identity("team-b", "prod")}
        with mock.patch.object(rec, "log") as logged:
            report, created, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                                 profiles=["cluster-b"], identities=ids,
                                                 selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)}, numbers={"222": (None, rec.OUTCOME_DENIED)})
        self.assertEqual((created, deleted, report["retiring"]), ([], [], []))
        self.assertIn("scope prune skipped this run: a Metrics Scope member could not be named and no run has named it (222)",
                      " ".join(str(c) for c in logged.call_args_list))
        rows = {p["id"]: p for p in self._snapshot()["projects"]}
        self.assertEqual((rows["222"]["outcome"], rows["222"][rec.NUMBER_KEY]), (rec.OUTCOME_DENIED, "222"))
        self.assertNotIn("unnamed", rows["222"])
        self.assertEqual(rows["team-b"]["state"], rec.STATE_IN_SCOPE)
        self.assertIn("cluster-b", report["kept"])
        # The same run, once the grant lets the number be named: team-b is the member, listed.
        report, _, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: [], "team-b": [("team-b", "prod", "us-central1")]},
                                       profiles=["cluster-b"], identities=ids,
                                       selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)}, numbers={"222": ("team-b", rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"], report["projects"]["team-b"]), ([], [], rec.OUTCOME_OK))

    def test_a_selector_member_held_on_an_unreadable_tick_carries_the_unreadable_reason(self):
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "svc-a", "via": [self.HOST], "state": rec.STATE_IN_SCOPE}])
        ids = {"cluster-a": _identity("svc-a", "prod")}
        path = Path(self._tmp.name) / "scope.json"
        path.write_text("{not json", encoding="utf-8")
        os.environ[rec.SCOPE_FILE_ENV] = str(path)
        report, _, deleted = self._run(None, {self.MGMT: []}, profiles=["cluster-a"], identities=ids)
        self.assertEqual((deleted, report["retiring"]), ([], []))
        self.assertEqual([u["reason"] for u in self._snapshot()["unmanaged"]],
                         ["not judged this run: the declaration could not be read; carried forward"])

    def test_every_later_row_for_a_project_keeps_the_number_whatever_route_built_it(self):
        # Named by the scope once (222 -> team-b), then reached by other routes on later runs
        # while the scope no longer names it: the explicit route, a frozen folder's carry, and a
        # frozen scope's carry beside the explicit entry. Each row keeps the number, so a relink
        # with the naming call refused still resolves under the ID.
        previous_row = {"id": "team-b", "via": ["explicit", self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "222"}
        mgmt_row = {"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}
        # Explicit only: the scope resolved live and dropped it.
        self._write_previous([mgmt_row, previous_row], containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        self._run({"projects": ["team-b"], "metricsScopes": ["mon-proj"]}, {self.MGMT: [], "team-b": []},
                  selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-b")
        self.assertEqual((row["via"], row[rec.NUMBER_KEY]), ([rec.VIA_EXPLICIT], "222"))
        # A frozen folder carrying it, the scope live and not naming it.
        self._write_previous([mgmt_row, {**previous_row, "via": [self.FOLDER, self.SCOPE]}],
                             containers=[{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 1},
                                         {"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        self._run({"folders": ["123456789012"], "metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                  selectors={self.SCOPE: ([], rec.OUTCOME_OK)}, searches={self.FOLDER: (None, rec.OUTCOME_UNREACHABLE)})
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-b")
        self.assertEqual((row["via"], row["outcome"], row[rec.NUMBER_KEY]), ([self.FOLDER], rec.OUTCOME_UNREACHABLE, "222"))
        # A frozen scope's carry beside the explicit entry.
        self._write_previous([mgmt_row, previous_row], containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        self._run({"projects": ["team-b"], "metricsScopes": ["mon-proj"]}, {self.MGMT: [], "team-b": []},
                  selectors={self.SCOPE: (None, rec.OUTCOME_UNREACHABLE)})
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-b")
        self.assertEqual((row["via"], row[rec.NUMBER_KEY]), ([rec.VIA_EXPLICIT, self.SCOPE], "222"))
        # And the relink with naming refused, from the explicit-only row: one row, under the ID.
        report, _, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                 selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)}, numbers={"222": (None, rec.OUTCOME_DENIED)})
        self.assertEqual(report["projects"].get("team-b"), rec.OUTCOME_DENIED)
        self.assertNotIn("222", report["projects"])

    def test_excluding_the_bare_number_drops_a_member_the_run_could_not_name(self):
        # An excluded number whose naming call is refused (the install path withheld the
        # grant on that entry) is dropped on the number, and is neither reported as unnamed
        # nor a hold on the prune: the number is the declaration speaking.
        with mock.patch.object(rec, "log") as logged:
            report, created, _ = self._run({"metricsScopes": ["mon-proj"], "exclude": {"projects": ["333"]}},
                                           {self.MGMT: [(self.MGMT, "m", "us-central1")]},
                                           selectors={self.SCOPE: (["333"], rec.OUTCOME_OK)}, numbers={"333": (None, rec.OUTCOME_DENIED)})
        self.assertEqual(created, [(self.MGMT, "m", "us-central1")])
        self.assertEqual(sorted(report["projects"]), [self.MGMT])
        self.assertNotIn("333", {p["id"] for p in self._snapshot()["projects"]})
        self.assertNotIn("prune is held", " ".join(str(c) for c in logged.call_args_list))
        self.assertEqual(self._snapshot()["containers"], [{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])

    def test_excluding_the_number_drops_a_member_a_past_run_named_once_its_grant_is_gone(self):
        # Run N named 111 as team-a and listed it. The operator then names 111 in
        # exclude.projects and applies: the install path withholds team-a's grant on that
        # entry, so this run's naming call is refused and the member is keyed under the ID
        # the snapshot remembers. The entry has to match that row by its number, or the
        # project reads denied under its ID on every tick, profiles kept, instead of leaving.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod")}
        declaration = {"metricsScopes": ["mon-proj"], "exclude": {"projects": ["111"]}}
        report, created, deleted = self._run(declaration, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                             selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                             numbers={"111": (None, rec.OUTCOME_DENIED)})
        self.assertEqual((created, deleted), ([], []))
        self.assertNotIn("team-a", report["projects"])
        self.assertEqual(report["retiring"], ["team-a"])
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-a")
        self.assertEqual((row["state"], row[rec.NUMBER_KEY]), (rec.STATE_RETIRING, "111"))
        # The same entry keeps the member out when the selector's own lookup fails and its
        # previous members are carried frozen.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        report, _, _ = self._run(declaration, {self.MGMT: []}, profiles=["cluster-a"], identities=ids,
                                 selectors={self.SCOPE: (None, rec.OUTCOME_DENIED)})
        self.assertNotIn("team-a", report["projects"])

    def test_excluding_the_number_drops_the_project_on_the_explicit_and_container_routes_too(self):
        # team-a is monitored by the scope (number 111), declared in `projects` and under a
        # declared folder; 111 is excluded. The explicit and folder routes reach it by ID, so
        # the entry has to be tied to the ID: by naming the number, which the grant those
        # routes carry allows, whether or not a past row kept it. Without that the project
        # stays fully managed with nothing saying the entry matched nothing.
        ids = {"cluster-a": _identity("team-a", "prod")}
        declaration = {"projects": ["team-a"], "folders": ["123456789012"], "metricsScopes": ["mon-proj"],
                       "exclude": {"projects": ["111"]}}
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        # `numberless`: the row a run before the scope was declared wrote, explicit and under
        # the folder with no number; the scope and the number entry arrive in one edit, so the
        # tie is this run's naming pass alone. The retire hold has to see that tie as the
        # resolution did, or the project is held a day as an index lag with its profile kept,
        # the declaration having named it.
        for previous in (None, "named", "numberless"):
            with self.subTest(previous_row=previous):
                if previous:
                    row = {"id": "team-a", "via": ["explicit", self.FOLDER, self.SCOPE], "state": rec.STATE_IN_SCOPE,
                           rec.NUMBER_KEY: "111"}
                    if previous == "numberless":
                        row = {"id": "team-a", "via": ["explicit", self.FOLDER], "state": rec.STATE_IN_SCOPE}
                    self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}, row],
                                         containers=[{"id": self.FOLDER, "outcome": rec.OUTCOME_OK, "projects": 1}]
                                         + ([{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}] if previous == "named" else []))
                report, created, deleted = self._run(declaration, {self.MGMT: [], "team-a": members["team-a"]},
                                                     profiles=["cluster-a"], identities=ids,
                                                     searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                                     selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                                     numbers={"111": ("team-a", rec.OUTCOME_OK)})
                self.assertEqual((created, deleted), ([], []))
                self.assertNotIn("team-a", report["projects"])
                # In scope last run: retiring now, its profile kept until the next clean run.
                self.assertEqual(report["retiring"], ["team-a"] if previous else [])
                snap = self._snapshot()
                self.assertEqual([u["reason"] for u in snap["unmanaged"]],
                                 ["left the scope this run; retiring, pruned on the next clean run" if previous else "never in scope"])
                if previous:
                    row = next(p for p in snap["projects"] if p["id"] == "team-a")
                    self.assertEqual((row["state"], row[rec.NUMBER_KEY]), (rec.STATE_RETIRING, "111"))
        # A snapshot that no longer carries the row (the project dropped last run, nothing
        # to retire) still drops it: the naming pass ties the number every run.
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}])
        report, _, _ = self._run(declaration, {self.MGMT: [], "team-a": members["team-a"]},
                                 searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                 selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                 numbers={"111": ("team-a", rec.OUTCOME_OK)})
        self.assertNotIn("team-a", report["projects"])
        # An ID no run can tie to the number (the naming call refused, no row kept) is beyond
        # the entry's reach on those routes: the number matches the bare-number row a
        # selector keys it under, and that only.
        declaration["exclude"]["projects"].append("222")
        report, created, _ = self._run(declaration, {self.MGMT: [], "team-b": [("team-b", "x", "us-central1")]},
                                       searches={self.FOLDER: ({"team-b": [("team-b", "x", "us-central1")]}, rec.OUTCOME_OK)},
                                       selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)})
        self.assertIn("team-b", report["projects"])
        self.assertNotIn("222", report["projects"])

    def test_a_transient_naming_failure_does_not_re_admit_a_project_excluded_by_number(self):
        # team-a is explicit, under a declared folder and monitored (111); 111 is excluded. Once
        # the exclusion has held for a run the project has no row, so the number -> ID pair has
        # to live somewhere else: the snapshot's `numbers` memo. On a run whose naming call is
        # cut, the memo ties the number and the project stays out; without it the explicit and
        # folder routes would admit it, create its profiles, and the next run would retire them.
        declaration = {"projects": ["team-a"], "folders": ["123456789012"], "metricsScopes": ["mon-proj"],
                       "exclude": {"projects": ["111"]}}
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}])
        report, created, _ = self._run(declaration, {self.MGMT: [], "team-a": members["team-a"]},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                       selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                       numbers={"111": ("team-a", rec.OUTCOME_OK)})
        self.assertEqual((created, sorted(report["projects"])), ([], [self.MGMT]))
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        self.assertEqual(rec._previous_numbers(self._snapshot()), {"111": "team-a"})
        # A tick that consults no selector keeps every pair, as it carries the last declaration
        # and every row: the CR without its scope block, a render from before the selector
        # keys, and an unreadable file. Each would otherwise forget the one pair no row holds.
        self._run({rec.SCOPE_PRESENT_KEY: False}, {self.MGMT: []})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        (Path(self._tmp.name) / "scope.json").write_text(json.dumps(
            {rec.SCOPE_PRESENT_KEY: True, "projects": ["team-a"], "folders": ["123456789012"], "organizations": [],
             "exclude": {"projects": ["111"], "clusters": []}}), encoding="utf-8")
        self._run(None, {self.MGMT: [], "team-a": members["team-a"]}, searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        (Path(self._tmp.name) / "scope.json").write_text("{not json", encoding="utf-8")
        self._run(None, {self.MGMT: []})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        for naming in (rec.OUTCOME_UNREACHABLE, rec.OUTCOME_DENIED):
            with self.subTest(naming=naming), mock.patch.object(rec, "log") as logged:
                report, created, _ = self._run(declaration, {self.MGMT: [], "team-a": members["team-a"]},
                                               searches={self.FOLDER: (members, rec.OUTCOME_OK)},
                                               selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                               numbers={"111": (None, naming)})
                self.assertEqual((created, sorted(report["projects"]), report["retiring"]), ([], [self.MGMT], []))
                logs = " ".join(str(c) for c in logged.call_args_list)
                self.assertNotIn("prune", logs)
                self.assertNotIn("could not be named", logs)
                # The pair outlives the run that could not name it, for the next one.
                self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        # The pair also serves the other direction: the exclusion lifted while the naming call
        # is refused, the member is reported under its ID rather than by number with the prune
        # held, the identity being one a run has named.
        with mock.patch.object(rec, "log") as logged:
            report, created, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                           selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)},
                                           numbers={"111": (None, rec.OUTCOME_DENIED)})
        self.assertEqual((report["projects"].get("team-a"), created), (rec.OUTCOME_DENIED, []))
        self.assertNotIn("111", report["projects"])
        self.assertNotIn("prune is held", " ".join(str(c) for c in logged.call_args_list))
        # The memo follows what needs the tie: kept while a lookup fails (what it would report
        # is unknown), kept while the entry names the number although the scope no longer
        # reports it, and dropped once neither holds.
        self._run(declaration, {self.MGMT: []}, selectors={self.SCOPE: (None, rec.OUTCOME_UNREACHABLE)})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        self._run(declaration, {self.MGMT: []}, selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        self._run({**declaration, "exclude": {"projects": []}}, {self.MGMT: []}, selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {})
        # No run has ever named the number and this one cannot: the entry drops the member by
        # number alone, and the log says the ID routes are beyond it until a run names it. A
        # refusal is the install path having withheld the grant, which no route lists without,
        # and stays silent.
        for naming, said in ((rec.OUTCOME_UNREACHABLE, True), (rec.OUTCOME_DENIED, False)):
            with self.subTest(never_named=naming), mock.patch.object(rec, "log") as logged:
                self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE}])
                report, _, _ = self._run(declaration, {self.MGMT: []},
                                         searches={self.FOLDER: ({}, rec.OUTCOME_OK)},
                                         selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)}, numbers={"111": (None, naming)})
                self.assertNotIn("111", report["projects"])
                logs = " ".join(str(c) for c in logged.call_args_list)
                self.assertEqual("reaches no route that names the project by ID" in logs, said, naming)
                self.assertNotIn("prune", logs)

    def test_an_entry_naming_a_number_only_a_row_tied_keeps_the_tie_past_the_row(self):
        # team-a was named 111 once (the row keeps it) and has since left the Metrics Scope, so
        # the memo no longer holds the pair; the operator now excludes 111 while team-a is still
        # explicit with profiles. The entry drops team-a on the row's number and retires it, the
        # profiles go on the next clean run, and the row with them: the memo has to keep the
        # pair for as long as the entry stands, or the third run, finding no row and no pair,
        # admits team-a again and scaffolds the profiles it just deleted.
        ids = {"cluster-a": _identity("team-a", "prod")}
        declaration = {"projects": ["team-a"], "metricsScopes": ["mon-proj"], "exclude": {"projects": ["111"]}}
        listings = {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")]}
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit", self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        report, created, deleted = self._run(declaration, listings, profiles=["cluster-a"], identities=ids,
                                             selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual((created, deleted, report["retiring"]), ([], [], ["team-a"]))
        self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        report, created, deleted = self._run(declaration, listings, profiles=["cluster-a"], identities=ids,
                                             selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual((created, deleted), ([], ["cluster-a"]))
        snap = self._snapshot()
        self.assertNotIn("team-a", {p["id"] for p in snap["projects"]})
        self.assertEqual(snap[rec.NUMBERS_KEY], {"111": "team-a"})
        for _ in range(2):
            report, created, _ = self._run(declaration, listings, selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
            self.assertEqual((created, sorted(report["projects"])), ([], [self.MGMT]))
            self.assertEqual(self._snapshot()[rec.NUMBERS_KEY], {"111": "team-a"})
        # The entry withdrawn, the number unreported: the pair leaves, and team-a is explicit again.
        report, created, _ = self._run({"projects": ["team-a"], "metricsScopes": ["mon-proj"]}, listings,
                                       selectors={self.SCOPE: ([], rec.OUTCOME_OK)})
        self.assertEqual((created, self._snapshot()[rec.NUMBERS_KEY]), ([("team-a", "prod", "us-central1")], {}))

    def test_a_glob_never_matches_a_project_number(self):
        # `*[0-9]*` is written against IDs, to keep numbered sandboxes out. Now that a number
        # matches on every route, a glob that happens to match twelve digits would drop every
        # monitored project once a run had named it, and retire its profiles, while the install
        # path (an exact filter) kept the binding. A number matches an entry by equality alone,
        # tied to an ID or keyed bare, on the explicit route, the selector route and the retire hold.
        ids = {"cluster-a": _identity("team-a", "prod")}
        declaration = {"projects": ["team-a"], "metricsScopes": ["mon-proj"], "exclude": {"projects": ["*[0-9]*"]}}
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": ["explicit", self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "461802785698"}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        report, created, deleted = self._run(declaration, {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1")],
                                                           "team1-dev": [("team1-dev", "x", "us-central1")]},
                                             profiles=["cluster-a"], identities=ids,
                                             selectors={self.SCOPE: (["461802785698", "222"], rec.OUTCOME_OK)},
                                             numbers={"461802785698": ("team-a", rec.OUTCOME_OK), "222": ("team1-dev", rec.OUTCOME_OK)})
        self.assertEqual((report["projects"].get("team-a"), report["retiring"], deleted), (rec.OUTCOME_OK, [], []))
        self.assertIn("cluster-a", report["kept"])
        self.assertNotIn("team1-dev", report["projects"])  # the glob still matches the ID it was written for
        self.assertEqual(created, [])
        self.assertEqual(self._snapshot()["ignoredExcludes"], [])
        # A bare-number key is a number too: the glob leaves the unnamed member, and its hold, alone.
        with mock.patch.object(rec, "log") as logged:
            report, _, _ = self._run({"metricsScopes": ["mon-proj"], "exclude": {"projects": ["*3*"]}}, {self.MGMT: []},
                                     selectors={self.SCOPE: (["333"], rec.OUTCOME_OK)}, numbers={"333": (None, rec.OUTCOME_DENIED)})
        self.assertEqual(report["projects"].get("333"), rec.OUTCOME_DENIED)
        self.assertIn("prune is held", " ".join(str(c) for c in logged.call_args_list))
        self.assertEqual(rec._excluded_by("333", ["*3*"]), None)
        self.assertEqual(rec._excluded_by("333", ["333"]), "333")

    def test_an_entry_naming_the_management_projects_number_is_ignored_and_recorded(self):
        # The scope monitors the management project too, and the operator's number entry
        # names it: ignored like an entry that names its ID, and recorded the same way, on the
        # run that names the number and on a later one whose naming call is refused, when the
        # tie is the row's.
        declaration = {"metricsScopes": ["mon-proj"], "exclude": {"projects": ["999"]}}
        for numbers in ({"999": (self.MGMT, rec.OUTCOME_OK)}, {"999": (None, rec.OUTCOME_DENIED)}):
            with self.subTest(numbers=numbers), mock.patch.object(rec, "log") as logged:
                report, created, _ = self._run(declaration, {self.MGMT: [(self.MGMT, "m", "us-central1")]},
                                               selectors={self.SCOPE: (["999"], rec.OUTCOME_OK)}, numbers=numbers)
                self.assertEqual(created, [(self.MGMT, "m", "us-central1")])
                self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK})
                snap = self._snapshot()
                self.assertEqual(snap["ignoredExcludes"], [{"project": self.MGMT, "pattern": "999"}])
                row = next(p for p in snap["projects"] if p["id"] == self.MGMT)
                self.assertEqual((row["via"], row[rec.NUMBER_KEY]), (["management", self.SCOPE], "999"))
                self.assertIn(f"matches the management project {self.MGMT} by its number 999",
                              " ".join(str(c) for c in logged.call_args_list))

    def test_a_row_written_under_the_bare_number_is_no_mapping(self):
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "222", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "222"}])
        self.assertEqual(rec._previous_numbers(self._snapshot()), {})
        with mock.patch.object(rec, "log") as logged:
            report, _, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                     selectors={self.SCOPE: (["222"], rec.OUTCOME_OK)})
        self.assertIn("reported by number, not listed", " ".join(str(c) for c in logged.call_args_list))
        self.assertEqual(report["projects"]["222"], rec.OUTCOME_DENIED)

    def test_an_excluded_selector_member_is_dropped_and_the_management_project_keeps_both_vias(self):
        report, created, _ = self._run({"sharedVpcHosts": ["host-proj"], "exclude": {"projects": ["*-scratch"]}},
                                       {self.MGMT: [(self.MGMT, "m", "us-central1")], "team-a": [("team-a", "prod", "us-central1")],
                                        "team-scratch": [("team-scratch", "x", "us-central1")]},
                                       selectors={self.HOST: ([self.MGMT, "team-scratch", "team-a"], rec.OUTCOME_OK)})
        self.assertEqual(created, [(self.MGMT, "m", "us-central1"), ("team-a", "prod", "us-central1")])
        rows = {p["id"]: p["via"] for p in self._snapshot()["projects"]}
        self.assertEqual(rows[self.MGMT], [rec.VIA_MANAGEMENT, self.HOST])
        self.assertNotIn("team-scratch", rows)

    def test_a_selector_that_cannot_be_read_freezes_its_previous_members_and_the_prune(self):
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "team-a", "via": [self.SCOPE], "state": rec.STATE_IN_SCOPE, rec.NUMBER_KEY: "111"},
                              {"id": "p2", "via": ["explicit"], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.SCOPE, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("team-a", "prod"), "cluster-p2": _identity("p2", "x")}
        # This run: the Metrics Scope cannot be read and p2 was dropped from the declaration.
        report, created, deleted = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                             profiles=["cluster-a", "cluster-p2"], identities=ids,
                                             selectors={self.SCOPE: (None, rec.OUTCOME_DENIED)})
        self.assertEqual((created, deleted, report["retiring"]), ([], [], []))
        snap = self._snapshot()
        self.assertEqual(snap["containers"], [{"id": self.SCOPE, "outcome": rec.OUTCOME_DENIED, "projects": 1}])
        rows = {p["id"]: p for p in snap["projects"]}
        self.assertEqual((rows["team-a"]["outcome"], rows["team-a"]["state"], rows["team-a"]["via"], rows["team-a"][rec.NUMBER_KEY]),
                         (rec.OUTCOME_DENIED, rec.STATE_IN_SCOPE, [self.SCOPE], "111"))
        self.assertEqual(rows["p2"]["state"], rec.STATE_IN_SCOPE)
        self.assertIn("cluster-p2", report["unmanaged"])
        # The same edit with the selector readable retires p2, so the hold above was the freeze's.
        report, _, _ = self._run({"metricsScopes": ["mon-proj"]}, {self.MGMT: []},
                                 profiles=["cluster-a", "cluster-p2"], identities=ids,
                                 selectors={self.SCOPE: (["111"], rec.OUTCOME_OK)}, numbers={"111": ("team-a", rec.OUTCOME_OK)})
        self.assertEqual(report["retiring"], ["p2"])

    def test_a_project_a_selector_no_longer_names_retires_over_two_clean_runs_without_a_hold(self):
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "svc-a", "via": [self.HOST], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.HOST, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("svc-a", "prod")}
        # Detached from the host: no index, no lag, the estate spoke. Retiring now.
        report, _, deleted = self._run({"sharedVpcHosts": ["host-proj"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       selectors={self.HOST: ([], rec.OUTCOME_OK)})
        self.assertEqual((deleted, report["retiring"]), ([], ["svc-a"]))
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "svc-a")
        self.assertEqual(row["state"], rec.STATE_RETIRING)
        self.assertNotIn(rec.ABSENT_SINCE_KEY, row)
        report, _, deleted = self._run({"sharedVpcHosts": ["host-proj"]}, {self.MGMT: []},
                                       profiles=["cluster-a"], identities=ids,
                                       selectors={self.HOST: ([], rec.OUTCOME_OK)})
        self.assertEqual(deleted, ["cluster-a"])

    def test_a_render_that_predates_selectors_keeps_their_members(self):
        self._write_previous([{"id": self.MGMT, "via": ["management"], "state": rec.STATE_IN_SCOPE},
                              {"id": "svc-a", "via": [self.HOST], "state": rec.STATE_IN_SCOPE}],
                             containers=[{"id": self.HOST, "outcome": rec.OUTCOME_OK, "projects": 1}])
        ids = {"cluster-a": _identity("svc-a", "prod")}
        # A phase 2 operator's render: present, containers known, no selector keys at all.
        path = Path(self._tmp.name) / "scope.json"
        path.write_text(json.dumps({rec.SCOPE_PRESENT_KEY: True, "projects": [], "folders": [], "organizations": []}), encoding="utf-8")
        os.environ[rec.SCOPE_FILE_ENV] = str(path)
        for _ in range(2):
            report, _, deleted = self._run(None, {self.MGMT: []}, profiles=["cluster-a"], identities=ids)
            self.assertEqual((deleted, report["retiring"]), ([], []))
            snap = self._snapshot()
            row = next(p for p in snap["projects"] if p["id"] == "svc-a")
            self.assertEqual((row["state"], row["via"]), (rec.STATE_IN_SCOPE, [self.HOST]))
            self.assertEqual([u["reason"] for u in snap["unmanaged"]],
                             ["reached through a selector the running render does not know; kept"])

    def test_selector_projects_fill_after_explicit_projects_and_before_containers_and_read_over_cap_each(self):
        listed: list[str] = []

        def lister(project, timeout=None):
            listed.append(project)
            return [], rec.OUTCOME_OK
        members = {"z-member": [("z-member", "c", "us-central1")]}
        with mock.patch.object(rec, "RESOLVED_SET_CAP", 3):
            report, _, _ = self._run({"projects": ["zz-explicit"], "sharedVpcHosts": ["host-proj"], "folders": ["123456789012"]},
                                     lister, selectors={self.HOST: (["svc-b", "svc-a"], rec.OUTCOME_OK)},
                                     searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        # Management, then the explicit project, then the selectors' projects by ID: svc-a is
        # the third and last listed; svc-b reads over-cap on its own, like an explicit project;
        # the folder, last in the fill order, reads over-cap as a container.
        self.assertEqual(listed, [self.MGMT, "zz-explicit", "svc-a"])
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK, "zz-explicit": rec.OUTCOME_OK,
                                              "svc-a": rec.OUTCOME_OK, "svc-b": rec.OUTCOME_OVER_CAP,
                                              "z-member": rec.OUTCOME_OVER_CAP})
        self.assertEqual({c["id"]: c["outcome"] for c in self._snapshot()["containers"]},
                         {self.HOST: rec.OUTCOME_OK, self.FOLDER: rec.OUTCOME_OVER_CAP})

    def test_a_project_reached_by_a_selector_and_a_container_lists_itself_and_keeps_both_vias(self):
        exists, probes = self._recording_exists()
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        report, created, _ = self._run({"sharedVpcHosts": ["host-proj"], "folders": ["123456789012"]},
                                       {self.MGMT: [], "team-a": [("team-a", "prod", "us-central1"), ("team-a", "new", "us-central1")]},
                                       selectors={self.HOST: (["team-a"], rec.OUTCOME_OK)},
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)}, exists=exists)
        # The project's own listing wins over the index (two clusters, not one), no probe runs
        # before its creates, and the row names both sources.
        self.assertEqual(sorted(created), [("team-a", "new", "us-central1"), ("team-a", "prod", "us-central1")])
        self.assertEqual(probes, [])
        row = next(p for p in self._snapshot()["projects"] if p["id"] == "team-a")
        self.assertEqual((row["via"], row["clusters"]), ([self.FOLDER, self.HOST], 2))
        self.assertEqual(self._snapshot()["resolver"], rec.RESOLVER_ASSET_INVENTORY)

    def test_selector_lookups_share_the_listing_budget_with_the_containers(self):
        calls: dict[str, float] = {}
        # One stall for the container search and the selector lookup both: `finished` unset
        # at return proves the run waited for neither.
        stall = _Stall(self)

        def stalled(group, timeout=None):
            calls[group] = timeout
            stall.hold()
            return None, rec.OUTCOME_UNREACHABLE

        def lister(project, timeout=None):
            calls[project] = timeout
            return [], rec.OUTCOME_OK
        with mock.patch.object(rec, "LIST_BUDGET_SECONDS", 0.3), mock.patch.object(rec, "LIST_GRACE_SECONDS", 0.05):
            report, _, _ = self._run({"projects": ["p2"], "folders": ["111111111111"], "metricsScopes": ["mon-proj"]},
                                     lister, searches=stalled, selectors=stalled)
        stall.assert_run_went_on("a lookup still running at the budget")
        self.assertIsNone(calls[self.MGMT])
        self.assertLessEqual(calls["folders/111111111111"], 1.0)
        self.assertLessEqual(calls[self.SCOPE], 1.0)
        self.assertLessEqual(calls["p2"], 1.0)
        self.assertEqual({c["id"]: c["outcome"] for c in self._snapshot()["containers"]},
                         {"folders/111111111111": rec.OUTCOME_UNREACHABLE, self.SCOPE: rec.OUTCOME_UNREACHABLE})

    def test_resolve_selector_parses_both_lookups_and_classifies_failures(self):
        xpn = json.dumps([{"id": "svc-b", "type": "PROJECT"}, {"id": "other", "type": "XPN_RESOURCE_TYPE_UNSPECIFIED"},
                          {"id": "svc-a", "type": "PROJECT"}])
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout=xpn)) as run:
            self.assertEqual(rec._resolve_selector(self.HOST), (["svc-a", "svc-b"], rec.OUTCOME_OK))
        self.assertEqual(run.call_args[0][0][:5], ["gcloud", "compute", "shared-vpc", "list-associated-resources", "host-proj"])
        self.assertIn(f"--format={rec.XPN_RESOURCES_FORMAT}", run.call_args[0][0])
        scope = json.dumps({"name": "locations/global/metricsScopes/111", "monitoredProjects": [
            {"name": "locations/global/metricsScopes/111/projects/222", "createTime": "1970-01-01T00:00:00Z"},
            {"name": "locations/global/metricsScopes/111/projects/111"}]})
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout=scope)) as run:
            self.assertEqual(rec._resolve_selector(self.SCOPE), (["111", "222"], rec.OUTCOME_OK))
        self.assertEqual(run.call_args[0][0][:6], ["gcloud", "beta", "monitoring", "metrics-scopes", "describe",
                                                  f"{rec.METRICS_SCOPE_NAME_PREFIX}mon-proj"])
        # A project that is not a Shared VPC host has no service projects: resolved, empty.
        not_host = subprocess.CalledProcessError(1, ["gcloud"], stderr="ERROR: HTTPError 400: Invalid resource usage: "
                                                 "''projects/host-proj' is not a shared VPC host project.'.")
        with mock.patch.object(rec.sandbox_exec, "run", side_effect=not_host), mock.patch.object(rec, "log") as logged:
            self.assertEqual(rec._resolve_selector(self.HOST), ([], rec.OUTCOME_OK))
        self.assertIn("is not a Shared VPC host project", " ".join(str(c) for c in logged.call_args_list))
        # A row this run cannot read freezes the selector rather than resolving it empty.
        for odd, selector in ((json.dumps([{"id": "svc-a", "type": "PROJECT"}, {"name": "x"}]), self.HOST),
                              (json.dumps({"monitoredProjects": [{"name": "projects/222"}]}), self.SCOPE),
                              (json.dumps({"unexpected": True}), self.HOST)):
            with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout=odd)):
                self.assertEqual(rec._resolve_selector(selector), (None, rec.OUTCOME_UNREACHABLE), odd)
        for stderr, want in (("PERMISSION_DENIED: Permission denied on resource project x", rec.OUTCOME_DENIED),
                             ("Projects instance [x] not found: The resource 'projects/x' was not found", rec.OUTCOME_UNREACHABLE),
                             ("Compute Engine API has not been used in project 1 before or it is disabled", rec.OUTCOME_API_DISABLED)):
            err = subprocess.CalledProcessError(1, ["gcloud"], stderr=stderr)
            with mock.patch.object(rec.sandbox_exec, "run", side_effect=err):
                self.assertEqual(rec._resolve_selector(self.SCOPE), (None, want), stderr)
        with mock.patch.object(rec.sandbox_exec, "run", side_effect=subprocess.TimeoutExpired(["gcloud"], 1)):
            self.assertEqual(rec._resolve_selector(self.HOST), (None, rec.OUTCOME_UNREACHABLE))

    def test_project_id_of_names_a_number_and_classifies_failures(self):
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="team-a\n")) as run:
            self.assertEqual(rec._project_id_of("111"), ("team-a", rec.OUTCOME_OK))
        self.assertEqual(run.call_args[0][0], ["gcloud", "projects", "describe", "111", f"--format={rec.PROJECT_ID_FORMAT}"])
        with mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="")):
            self.assertEqual(rec._project_id_of("111"), (None, rec.OUTCOME_UNREACHABLE))
        err = subprocess.CalledProcessError(1, ["gcloud"], stderr="PERMISSION_DENIED: The caller does not have permission")
        with mock.patch.object(rec.sandbox_exec, "run", side_effect=err):
            self.assertEqual(rec._project_id_of("111"), (None, rec.OUTCOME_DENIED))

    def test_selector_values_that_are_not_project_ids_are_dropped_from_the_declaration(self):
        with mock.patch.object(rec, "log") as logged:
            scope = rec._normalize_scope({"sharedVpcHosts": ["--impersonate-service-account=x", "ok-project", 5, "UPPER"],
                                          "metricsScopes": "mon-proj"})
        self.assertEqual((scope["sharedVpcHosts"], scope["metricsScopes"]), (["ok-project"], []))
        self.assertEqual(logged.call_count, 2)
        self.assertEqual(rec._selector_ids({"sharedVpcHosts": ["b-host", "a-host"], "metricsScopes": ["mon"]}),
                         ["metricsScopes/mon", "sharedVpcHosts/a-host", "sharedVpcHosts/b-host"])

    def test_the_notification_names_a_selector_that_could_not_be_resolved(self):
        report = {"created": [], "pruned": [], "projects": {"team-a": rec.OUTCOME_DENIED},
                  "containers": [{"id": self.SCOPE, "outcome": rec.OUTCOME_DENIED, "projects": 1}]}
        text = rec._format_notification(report)
        self.assertIn("1 scope selector(s) (folder, organisation, Shared VPC host or Metrics Scope) could not be resolved", text)
        self.assertIn(f"`{self.SCOPE}` (denied, 1 project(s))", text)



    # #3703: a cluster its project's own list named this run is not described again. The
    # list is proof of existence and never proof of absence: a cluster missing from it is
    # still described, and only that describe's NotFound deletes its profile.

    def _describes(self, answers):
        """An `_cluster_exists` stub that records which profiles it was asked about."""
        asked: list[str] = []

        def exists(project, cluster, location, timeout=None):
            asked.append(cluster)
            return answers[cluster]
        return asked, exists

    def _profiles(self, *clusters, project=None):
        project = project or self.MGMT
        names = [f"cluster-{c}" for c in clusters]
        return names, {f"cluster-{c}": _identity(project=project, cluster=c) for c in clusters}

    def test_a_cluster_on_its_projects_list_is_kept_without_a_describe(self):
        profiles, identities = self._profiles("a", "b")
        asked, exists = self._describes({})
        report, _, deleted = self._run(None, {self.MGMT: [(self.MGMT, "a", "us-central1"),
                                                          (self.MGMT, "b", "us-central1")]},
                                       profiles=profiles, identities=identities, exists=exists)
        self.assertEqual(asked, [])
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-b"])

    def test_a_cluster_missing_from_the_list_is_described_and_pruned_only_on_notfound(self):
        profiles, identities = self._profiles("a", "gone", "unsure")
        asked, exists = self._describes({"gone": False, "unsure": None})
        report, _, deleted = self._run(None, {self.MGMT: [(self.MGMT, "a", "us-central1")]},
                                       profiles=profiles, identities=identities, exists=exists)
        self.assertEqual(sorted(asked), ["gone", "unsure"])
        self.assertEqual(deleted, ["cluster-gone"])
        self.assertEqual(report["skipped_error"], ["cluster-unsure"])
        self.assertEqual(report["kept"], ["cluster-a"])

    def test_a_partial_list_cannot_delete_a_live_cluster(self):
        # The safety property: the list leaves out a cluster that exists (filtered, cut short,
        # or simply wrong). Absence from it is not a NotFound, so the describe decides, and a
        # live answer keeps the profile.
        profiles, identities = self._profiles("a", "omitted")
        asked, exists = self._describes({"omitted": True})
        report, _, deleted = self._run(None, {self.MGMT: [(self.MGMT, "a", "us-central1")]},
                                       profiles=profiles, identities=identities, exists=exists)
        self.assertEqual(asked, ["omitted"])
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-omitted"])

    def test_a_failed_list_describes_every_profile_in_the_project(self):
        profiles, identities = self._profiles("a", "b")
        asked, exists = self._describes({"a": True, "b": None})
        report, _, deleted = self._run(None, {self.MGMT: (None, rec.OUTCOME_UNREACHABLE)},
                                       profiles=profiles, identities=identities, exists=exists)
        self.assertEqual(sorted(asked), ["a", "b"])
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-a"])
        self.assertEqual(report["skipped_error"], ["cluster-b"])

    def test_an_asset_inventory_member_is_still_described(self):
        # The index lags, and a member's describe is the one call that sees an IAM deny on
        # its project, so index rows are not evidence here.
        members = {"team-a": [("team-a", "prod", "us-central1")]}
        profiles, identities = self._profiles("prod", project="team-a")
        asked, exists = self._describes({"prod": True})
        report, _, deleted = self._run({"folders": ["123456789012"]}, {self.MGMT: []},
                                       profiles=profiles, identities=identities, exists=exists,
                                       searches={self.FOLDER: (members, rec.OUTCOME_OK)})
        self.assertEqual(asked, ["prod"])
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-prod"])


    # #3703 at scale: many clusters in one project cost that project's one list, not a
    # describe each, and absence from the list is still never proof of absence. The call
    # counts are the pins; the run is also given a loose time bound, a smoke check on the
    # whole reconcile rather than a measurement, since every call here is a stub.

    PRUNE_SCALE_COUNTS = (50, 500)

    def _scale_run(self, count, unlisted=None):
        """Reconcile count profiles in one project whose list names all but unlisted, a map of
        cluster -> its describe answer (False gone, True live, None unknown). Returns
        (report, deleted, lists, describes, seconds)."""
        unlisted = unlisted or {}
        clusters = [f"c{i:04d}" for i in range(count)]
        profiles, identities = self._profiles(*clusters)
        listed = [(self.MGMT, c, "us-central1") for c in clusters if c not in unlisted]
        lists: list[str] = []

        def lister(project, timeout=None):
            lists.append(project)
            return listed, rec.OUTCOME_OK
        asked, exists = self._describes({c: unlisted.get(c, True) for c in clusters})
        started = time.monotonic()
        report, _, deleted = self._run(None, lister, profiles=profiles, identities=identities, exists=exists)
        return report, deleted, lists, asked, time.monotonic() - started

    @staticmethod
    def _every_tenth(count, answer_of):
        """Every tenth cluster, each mapped to answer_of(its position among them)."""
        picked = [f"c{i:04d}" for i in range(0, count, 10)]
        return {c: answer_of(k) for k, c in enumerate(picked)}

    def test_prune_at_scale_lists_the_project_once_and_describes_nothing(self):
        for count in self.PRUNE_SCALE_COUNTS:
            with self.subTest(clusters=count):
                report, deleted, lists, asked, seconds = self._scale_run(count)
                self.assertEqual(lists, [self.MGMT], "the project is listed once")
                self.assertEqual(asked, [], "a listed cluster is not described")
                self.assertEqual(deleted, [])
                self.assertEqual(len(report["kept"]), count)
                self.assertLess(seconds, 30, f"the reconcile over {count} clusters took {seconds:.1f}s")

    def test_prune_at_scale_describes_only_what_the_list_left_out(self):
        # A tenth of the clusters are missing from the list, and they answer gone, live or
        # unknown in turn: only the gone ones are deleted. A partial list cannot delete.
        answers = (False, True, None)
        for count in self.PRUNE_SCALE_COUNTS:
            with self.subTest(clusters=count):
                unlisted = self._every_tenth(count, lambda k: answers[k % 3])
                report, deleted, lists, asked, _ = self._scale_run(count, unlisted=unlisted)
                gone = sorted(c for c, a in unlisted.items() if a is False)
                unsure = sorted(c for c, a in unlisted.items() if a is None)
                self.assertEqual(lists, [self.MGMT])
                self.assertEqual(sorted(asked), sorted(unlisted))
                self.assertEqual(sorted(deleted), [f"cluster-{c}" for c in gone])
                self.assertEqual(sorted(report["skipped_error"]), [f"cluster-{c}" for c in unsure])
                self.assertEqual(len(report["kept"]), count - len(gone) - len(unsure))

    def test_prune_at_scale_through_the_relay_is_one_list_batch_and_gets_only_the_unlisted(self):
        for count in self.PRUNE_SCALE_COUNTS:
            with self.subTest(clusters=count):
                clusters = [f"c{i:04d}" for i in range(count)]
                unlisted = self._every_tenth(count, lambda k: k % 2 == 0)
                profiles, identities = self._profiles(*clusters)
                # A get answer for every cluster, so a regression that sends a listed one
                # fails the assertion below rather than the stub.
                gets = {self._key(c): ({"status": 200} if unlisted.get(c, True)
                                        else {"status": 404, "error": self.NOT_FOUND}) for c in clusters}
                batches, relay = self._relay(lists={self.MGMT: self._ok_list(*(c for c in clusters if c not in unlisted))},
                                             gets=gets)
                report, deleted, lists, describes = self._relayed_run(relay, profiles, identities)
                self.assertEqual(([], []), (lists, describes), "no gcloud at all")
                self.assertEqual([[self.MGMT]], [b.get("projects") for b in batches if b.get("projects")])
                self.assertEqual(sorted(unlisted), sorted(c[2] for b in batches for c in b.get("clusters", [])),
                                 "only the unlisted clusters reach a get")
                self.assertEqual(sorted(deleted), sorted(f"cluster-{c}" for c, live in unlisted.items() if not live))


    # #3703 step 2: the GKE reads go through the broker's relay, one sandbox process a batch.

    NOT_FOUND = {"error": {"code": 404, "status": "NOT_FOUND", "message": "Not found: cluster"}}

    def _relay(self, lists=None, gets=None):
        """A `_relay_reads` stub over canned rows, recording each batch it was sent."""
        batches: list = []

        def relay(request, timeout):
            batches.append(request)
            return {"lists": {p: (lists or {})[p] for p in request.get("projects", [])},
                    "gets": {"/".join(c): (gets or {})["/".join(c)] for c in request.get("clusters", [])}}
        return batches, relay

    @staticmethod
    def _ok_list(*clusters, location="us-central1"):
        return {"status": 200, "clusters": [[c, location] for c in clusters]}

    def _key(self, cluster, project=None):
        return f"{project or self.MGMT}/us-central1/{cluster}"

    def _relayed_run(self, relay, profiles, identities, lister=None, scope=None):
        gcloud_lists: list = []
        gcloud_describes: list = []

        def gcloud_list(project, timeout=None):
            gcloud_lists.append(project)
            return (lister or {}).get(project, ([], rec.OUTCOME_OK))

        def gcloud_describe(project, cluster, location, timeout=None):
            gcloud_describes.append(cluster)
            return True
        with mock.patch.object(rec, "_relay_reads", side_effect=relay):
            report, _, deleted = self._run(scope, gcloud_list, profiles=profiles, identities=identities,
                                           exists=gcloud_describe)
        return report, deleted, gcloud_lists, gcloud_describes

    def test_the_relay_lists_and_describes_with_no_gcloud(self):
        profiles, identities = self._profiles("a", "gone")
        batches, relay = self._relay(lists={self.MGMT: self._ok_list("a")},
                                     gets={self._key("gone"): {"status": 404, "error": self.NOT_FOUND}})
        report, deleted, lists, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(([], []), (lists, describes))
        self.assertEqual(deleted, ["cluster-gone"])
        self.assertEqual(report["kept"], ["cluster-a"])
        # The listed cluster is not looked up: only the unlisted one reaches a get.
        self.assertEqual([[self.MGMT, "us-central1", "gone"]], [c for b in batches for c in b.get("clusters", [])])

    def test_a_relayed_partial_list_cannot_delete_a_live_cluster(self):
        profiles, identities = self._profiles("a", "omitted")
        _, relay = self._relay(lists={self.MGMT: self._ok_list("a")},
                               gets={self._key("omitted"): {"status": 200}})
        report, deleted, _, _ = self._relayed_run(relay, profiles, identities)
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-omitted"])

    def test_only_the_apis_own_notfound_deletes(self):
        # A 404 that is not a Google NOT_FOUND (the broker's, a proxy's) is unknown.
        profiles, identities = self._profiles("broker404", "denied", "unreached")
        _, relay = self._relay(lists={self.MGMT: self._ok_list()}, gets={
            self._key("broker404"): {"status": 404, "error": {"text": "<html>not here</html>"}},
            self._key("denied"): {"status": 403, "error": {"error": {"code": 403, "status": "PERMISSION_DENIED"}}},
            self._key("unreached"): {"status": 0, "error": {"exception": "ConnectTimeout"}},
        })
        report, deleted, _, _ = self._relayed_run(relay, profiles, identities)
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["skipped_error"]), ["cluster-broker404", "cluster-denied", "cluster-unreached"])

    def test_a_relayed_list_failure_is_classified_as_gcloud_would_be(self):
        _, relay = self._relay(lists={self.MGMT: {"status": 403, "error": {"error": {
            "code": 403, "status": "PERMISSION_DENIED", "message": "does not have permission"}}}})
        report, _, lists, _ = self._relayed_run(relay, [], {})
        self.assertEqual([], lists)
        self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_DENIED})

    def test_a_broker_refusal_falls_back_to_gcloud_for_the_run(self):
        # A broker older than the routes answers SECURITY_POLICY_BLOCKED: that says nothing
        # about the clusters, so the tick lists and describes with gcloud instead.
        profiles, identities = self._profiles("a")
        _, relay = self._relay(lists={self.MGMT: {"status": 403, "error": {
            "code": "SECURITY_POLICY_BLOCKED", "rule": "gcp.api.host"}}})
        report, deleted, lists, describes = self._relayed_run(
            relay, profiles, identities, lister={self.MGMT: ([], rec.OUTCOME_OK)})
        self.assertEqual([self.MGMT], lists)
        self.assertEqual(["a"], describes)
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-a"])

    def test_a_refused_role_falls_back_to_gcloud_for_the_run(self):
        profiles, identities = self._profiles("a")
        _, relay = self._relay(lists={self.MGMT: {"status": 403, "error": {"code": "CALLER_ROLE_FORBIDDEN"}}})
        report, deleted, lists, describes = self._relayed_run(
            relay, profiles, identities, lister={self.MGMT: ([], rec.OUTCOME_OK)})
        self.assertEqual(([self.MGMT], ["a"]), (lists, describes))
        self.assertEqual(deleted, [])

    def test_an_unknown_relayed_describe_names_its_cluster_in_the_log(self):
        logged: list = []
        row = {"status": 500, "error": {"error": {"code": 500, "status": "INTERNAL", "message": "Internal error"}}}
        with mock.patch.object(rec, "log", side_effect=logged.append):
            self.assertIsNone(rec._read_get("p", "us-central1", "seeded-a", row))
        self.assertIn("seeded-a (p/us-central1)", logged[0])

    def test_a_not_found_body_under_another_status_is_unknown(self):
        profiles, identities = self._profiles("odd")
        _, relay = self._relay(lists={self.MGMT: self._ok_list()},
                               gets={self._key("odd"): {"status": 400, "error": self.NOT_FOUND}})
        report, deleted, _, _ = self._relayed_run(relay, profiles, identities)
        self.assertEqual(deleted, [])
        self.assertEqual(report["skipped_error"], ["cluster-odd"])

    def test_an_answer_the_broker_could_not_project_goes_to_gcloud(self):
        profiles, identities = self._profiles("a")
        _, relay = self._relay(lists={self.MGMT: self._ok_list()},
                               gets={self._key("a"): {"status": 502, "error": {"code": "UPSTREAM_UNEXPECTED"}}})
        report, deleted, _, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(["a"], describes)
        self.assertEqual(report["kept"], ["cluster-a"])

    def test_a_helper_that_cannot_run_falls_back_to_gcloud(self):
        profiles, identities = self._profiles("a")
        report, _, lists, describes = self._relayed_run(lambda request, timeout: None, profiles, identities)
        self.assertEqual(([self.MGMT], ["a"]), (lists, describes))
        self.assertEqual(report["kept"], ["cluster-a"])

    def test_a_batch_that_failed_in_the_relay_falls_back_to_gcloud(self):
        # No HTTP answer, a 401, or the broker's own transport code on every row is the
        # relay failing as a whole (an unreadable token, no broker), not an answer about
        # the projects: gcloud lists and describes, as it would have before the relay.
        for failed in ({"status": 0, "error": {"exception": "ConnectionError"}},
                       {"status": 401, "error": {"error": "unauthorized"}},
                       {"status": 503, "error": {"code": "RELAY_CREDENTIAL_UNAVAILABLE"}}):
            with self.subTest(failed=failed):
                profiles, identities = self._profiles("a")
                _, relay = self._relay(lists={self.MGMT: failed})
                report, deleted, lists, describes = self._relayed_run(
                    relay, profiles, identities, lister={self.MGMT: ([], rec.OUTCOME_OK)})
                self.assertEqual(([self.MGMT], ["a"]), (lists, describes))
                self.assertEqual(report["projects"], {self.MGMT: rec.OUTCOME_OK})
                self.assertEqual(deleted, [])

    def test_one_call_google_did_not_answer_is_that_reads_unknown_and_the_relay_stays_on(self):
        # The management project is a batch of one. An UPSTREAM_* answer comes after the
        # broker accepted the read and is about that call to Google, so it is that list's
        # failure, as a timed-out gcloud list is, and PRUNE still describes through the relay.
        profiles, identities = self._profiles("a")
        batches, relay = self._relay(
            lists={self.MGMT: {"status": 504, "error": {"code": "UPSTREAM_TIMEOUT", "error": "upstream timed out"}}},
            gets={self._key("a"): {"status": 200}})
        report, deleted, lists, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(([], []), (lists, describes))
        self.assertNotEqual(report["projects"][self.MGMT], rec.OUTCOME_OK)
        self.assertEqual(deleted, [])
        self.assertEqual(report["kept"], ["cluster-a"])
        self.assertEqual(2, len(batches))

    def test_calls_the_broker_was_slow_to_answer_are_unknown_and_the_relay_stays_on(self):
        # A ReadTimeout means the broker took the connection: those reads are unknown, as
        # UPSTREAM_TIMEOUT is, and PRUNE still describes through the relay.
        profiles, identities = self._profiles("a")
        batches, relay = self._relay(
            lists={self.MGMT: {"status": 0, "error": {"exception": "ReadTimeout", "text": "read timed out"}}},
            gets={self._key("a"): {"status": 200}})
        report, deleted, lists, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(([], []), (lists, describes))
        self.assertEqual(report["projects"][self.MGMT], rec.OUTCOME_UNREACHABLE)
        self.assertEqual(report["kept"], ["cluster-a"])
        self.assertEqual(2, len(batches))

    def test_the_whole_batch_fallback_logs_why(self):
        logged: list = []
        profiles, identities = self._profiles("a")
        _, relay = self._relay(lists={self.MGMT: {"status": 0, "error": {
            "exception": "RuntimeError", "text": "CREDENTIAL_PROXY_URL is not set"}}})
        with mock.patch.object(rec, "log", side_effect=logged.append):
            self._relayed_run(relay, profiles, identities, lister={self.MGMT: ([], rec.OUTCOME_OK)})
        self.assertTrue(any("CREDENTIAL_PROXY_URL is not set" in line and "not usable" in line for line in logged))

    def test_a_describe_batch_that_failed_in_the_relay_falls_back_to_gcloud(self):
        profiles, identities = self._profiles("a", "b")
        _, relay = self._relay(lists={self.MGMT: self._ok_list()}, gets={
            self._key("a"): {"status": 0, "error": {"exception": "ConnectTimeout"}},
            self._key("b"): {"status": 401, "error": {"error": "unauthorized"}}})
        report, deleted, lists, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual([], lists)
        self.assertEqual(["a", "b"], sorted(describes))
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-b"])

    def test_the_helper_gets_a_share_of_the_budget_and_its_own_deadline_under_it(self):
        # A stalled helper leaves gcloud the rest; the helper's own deadline sits under
        # the wait, so a slow call is one row's "unknown" and the batch comes back whole.
        with mock.patch.object(rec.time, "monotonic", return_value=1000.0):
            wait, helper = rec._relay_budget(1100.0)
            self.assertIsNone(rec._relay_budget(1000.0 + 2 * (rec.RELAY_MIN_BATCH_SECONDS + rec.RELAY_STARTUP_SECONDS) - 1))
        self.assertEqual((100.0 * rec.RELAY_BUDGET_SHARE, 100.0 * rec.RELAY_BUDGET_SHARE - rec.RELAY_STARTUP_SECONDS),
                         (wait, helper))
        waits: list = []
        profiles, identities = self._profiles("gone")
        batches, relay = self._relay(lists={self.MGMT: self._ok_list()},
                                     gets={self._key("gone"): {"status": 404, "error": self.NOT_FOUND}})

        def timed(request, timeout):
            waits.append(timeout)
            return relay(request, timeout)
        self._relayed_run(timed, profiles, identities)
        self.assertEqual(2, len(batches))
        for request, wait in zip(batches, waits):
            self.assertLess(request["budget_seconds"], wait)

    def test_a_spent_budget_skips_the_relay_and_leaves_it_on(self):
        with mock.patch.object(rec, "_relay_reads", side_effect=AssertionError("relay tried")):
            rec._relay_unusable_this_run = False
            self.assertIsNone(rec._relay_lists(["p"], time.monotonic()))
        self.assertFalse(rec._relay_unusable_this_run)

    def test_a_read_the_broker_refused_alone_goes_to_gcloud_and_the_relay_stays_on(self):
        # An over-cap list (a project with hundreds of clusters) and a path the table does
        # not take are answers about one read: that read goes to gcloud, the batch's other
        # answers stand, and PRUNE still describes through the relay.
        profiles, identities = self._profiles("a", "b", "c")
        identities["cluster-c"] = dict(identities["cluster-c"], project="p2")
        batches, relay = self._relay(
            lists={self.MGMT: {"status": 502, "error": {"code": "UPSTREAM_RESPONSE_TOO_LARGE"}},
                   "p2": self._ok_list()},
            gets={self._key("a"): {"status": 403, "error": {"code": "SECURITY_POLICY_BLOCKED", "rule": "gcp.api.path"}},
                  self._key("b"): {"status": 200}, self._key("c", "p2"): {"status": 200}})
        report, deleted, lists, describes = self._relayed_run(
            relay, profiles, identities, lister={self.MGMT: ([], rec.OUTCOME_OK)}, scope={"projects": ["p2"]})
        self.assertEqual([self.MGMT], lists)
        self.assertEqual(["a"], describes)
        self.assertEqual(deleted, [])
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-b", "cluster-c"])
        self.assertTrue(any(b.get("clusters") for b in batches))

    def test_a_malformed_identity_is_read_with_gcloud_not_the_relay(self):
        # `x/../y`, `y?a=b` or `y#f` would reach the API as cluster `y`; such an identity is
        # never put in a relay URL, and gcloud reads it as before.
        profiles, identities = self._profiles("ok", "dots", "query", "frag")
        identities["cluster-dots"] = dict(identities["cluster-dots"], cluster="x/../y")
        identities["cluster-query"] = dict(identities["cluster-query"], cluster="y?a=b")
        identities["cluster-frag"] = dict(identities["cluster-frag"], cluster="y#f")
        batches, relay = self._relay(lists={self.MGMT: self._ok_list()}, gets={self._key("ok"): {"status": 200}})
        report, deleted, _, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(["x/../y", "y#f", "y?a=b"], sorted(describes))
        self.assertEqual([[self.MGMT, "us-central1", "ok"]], [c for b in batches for c in b.get("clusters", [])])
        self.assertEqual(deleted, [])
        self.assertFalse(rec._relayable("p", "us-central1", "a/b"))
        self.assertTrue(rec._relayable("example.com:proj", "us-central1-a", "seeded-a"))

    def test_a_read_the_helper_never_started_goes_to_gcloud(self):
        profiles, identities = self._profiles("a", "b")
        _, relay = self._relay(lists={self.MGMT: self._ok_list()}, gets={
            self._key("a"): {"status": 0, "error": {"skipped": "budget"}},
            self._key("b"): {"status": 200}})
        report, _, _, describes = self._relayed_run(relay, profiles, identities)
        self.assertEqual(["a"], describes)
        self.assertEqual(sorted(report["kept"]), ["cluster-a", "cluster-b"])

    def test_a_helper_out_of_time_costs_the_batch_and_one_that_cannot_run_the_run(self):
        logged: list = []
        broken = subprocess.CalledProcessError(1, ["python3"], output="",
                                               stderr="Traceback ...\nModuleNotFoundError: No module named 'requests'\n")
        with mock.patch.object(rec, "log", side_effect=logged.append):
            for failure, off in ((subprocess.TimeoutExpired(["python3"], 30), False), (broken, True)):
                with self.subTest(failure=type(failure).__name__), \
                        mock.patch.object(rec.sandbox_exec, "run", side_effect=failure):
                    rec._relay_unusable_this_run = False
                    self.assertIsNone(_real_relay_reads({}, 30))
                    self.assertEqual(off, rec._relay_unusable_this_run)
        rec._relay_unusable_this_run = False
        self.assertIn("No module named 'requests'", logged[-1])

    def test_a_list_with_no_http_answer_is_logged_with_its_reason(self):
        logged: list = []
        with mock.patch.object(rec, "log", side_effect=logged.append):
            self.assertEqual((None, rec.OUTCOME_UNREACHABLE),
                             rec._read_list("p2", {"status": 0, "error": {"exception": "ConnectTimeout"}}))
        self.assertIn("p2", logged[0])
        self.assertIn("ConnectTimeout", logged[0])


class ProjectSourceTest(unittest.TestCase):
    """The management project comes from the operator before the metadata server.

    The gateway pod reaches no metadata server once its Workload Identity is gone,
    so the operator's GKE_PROJECT_ID has to answer first, and authoritatively.
    """

    def test_the_operators_project_answers_and_the_metadata_server_is_gone(self):
        # The gateway reaches no metadata server, and the script no longer asks one.
        self.assertFalse(hasattr(rec, "_metadata"))
        with mock.patch.dict(os.environ, {"GKE_PROJECT_ID": "mgmt-project", "RECONCILE_PROJECT": ""}):
            self.assertEqual(rec._project_source(), ("mgmt-project", True))

    def test_a_numeric_operator_project_is_resolved_to_its_id(self):
        # In the gateway the metadata server is closed, so the number is
        # resolved through the broker; the metadata answer is never reached.
        with mock.patch.dict(os.environ, {"GKE_PROJECT_ID": "123456789012", "RECONCILE_PROJECT": ""}), \
                mock.patch.object(rec, "_project_id_of", return_value=("mgmt-project", rec.OUTCOME_OK)) as resolve:
            self.assertEqual(rec._project_source(), ("mgmt-project", True))
        resolve.assert_called_once_with("123456789012")

    def test_a_numeric_operator_project_that_will_not_resolve_is_not_an_answer(self):
        # Not even through the gcloud config fallback, which the broker was
        # bootstrapped with from this same number: on a tick with no snapshot
        # the number would stand as the management project and key every
        # profile on it. The run is unresolved instead, and the next tick asks.
        for outcome in (rec.OUTCOME_DENIED, rec.OUTCOME_UNREACHABLE):
            with self.subTest(outcome=outcome), \
                    mock.patch.dict(os.environ, {"GKE_PROJECT_ID": "123456789012", "RECONCILE_PROJECT": ""}), \
                    mock.patch.object(rec, "_project_id_of", return_value=(None, outcome)), \
                    mock.patch.object(rec.sandbox_exec, "run", side_effect=AssertionError("gcloud config asked")):
                self.assertEqual(rec._project_source(), (None, False))

    def test_the_gcloud_config_fallback_tells_the_shim_a_deadline_under_which_no_retry_fits(self):
        # With no operator project the fallback asks the broker's gcloud config under a
        # 30 s cap, which holds no admission wait; the watermark gate's 429 chain would
        # still carry it past the cap on a high Retry-After draw, so the lookup passes
        # its cap less the broker's gcloud run bound and a refusal fails at once.
        client = rec.credential_proxy_client
        with mock.patch.dict(os.environ, {"GKE_PROJECT_ID": "", "RECONCILE_PROJECT": ""}), \
                mock.patch.object(rec.sandbox_exec, "run", return_value=mock.Mock(stdout="from-config\n")) as run:
            self.assertEqual(rec._project_source(), ("from-config", False))
        self.assertEqual(run.call_args.args[0], ["gcloud", "config", "get-value", "project"])
        self.assertEqual(run.call_args.kwargs["timeout"], rec.PROJECT_LOOKUP_TIMEOUT_SECONDS)
        deadline = rec.PROJECT_LOOKUP_SHIM_RETRY_DEADLINE_SECONDS
        self.assertEqual(max(0, rec.PROJECT_LOOKUP_TIMEOUT_SECONDS - rec.BROKER_GCLOUD_RUN_SECONDS), deadline)
        self.assertEqual({client.RETRY_DEADLINE_ENV: "0"}, run.call_args.kwargs["remote_env"])
        shortest = client.BROKER_ADMISSION_WAIT_SECONDS + client.RETRY_JITTER_FLOOR * client.RETRY_BACKOFF_BASE_SECONDS
        self.assertGreater(shortest, deadline)
        self.assertIsNone(client.retry_wait(1, 0.0, None, random.Random(1), lambda: 0.0, deadline=float(deadline)))
        self.assertIsNone(client.retry_wait(1, 0.0, "5", random.Random(1), lambda: 0.0, deadline=float(deadline)))


class CreateCapTest(unittest.TestCase):
    """The per-run create cap: a fleet too large for one run arrives in batches.

    The bootstrap gate runs this script under a ceiling and SIGKILLs it on expiry,
    so a run that tries to scaffold every missing profile at once on a large fleet
    dies mid-run every tick. The cap bounds the run; the rest is deferred to the
    next one, which finds those clusters still without a profile. Under
    `--require-create-pass` a run that deferred exits EXIT_CREATES_DEFERRED, which
    the gate reads as "ask again", never as a failed attempt.
    """

    CAP = 100

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.created: list[str] = []
        self.clusters = [("p", f"c{i:03d}", "us-central1") for i in range(250)]

    def _identity_of(self, home: Path):
        name = home.name
        if name not in self.created:
            return None
        return _identity(cluster=name[len("cluster-"):])

    def _run(self, argv=("x", "--require-create-pass"), create=None, dry_run=False):
        """One reconcile over the fleet, with the profiles earlier runs made still there.

        Returns (exit code or None, report); `create` may replace the scaffold stub.
        """
        report: dict = {}
        real = rec.reconcile

        def recording(dry_run=False):
            report.update(real(dry_run=dry_run))
            return report

        def scaffold(pr, c, l):
            name = f"cluster-{c}"
            self.created.append(name)
            return name

        with mock.patch.dict(os.environ, {"HERMES_HOME": self.tmp}), \
             mock.patch.object(rec, "MAX_CREATES_PER_RUN", self.CAP), \
             mock.patch.object(rec, "list_profiles", side_effect=lambda: list(self.created)), \
             mock.patch.object(rec, "profile_home", side_effect=lambda name: Path(self.tmp) / name), \
             mock.patch.object(rec, "read_cluster_identity", side_effect=self._identity_of), \
             mock.patch.object(rec, "_scaffold_gaps", return_value=[]), \
             mock.patch.object(rec, "_project_source", return_value=("p", True)), \
             mock.patch.object(rec, "_list_project", return_value=_listing(self.clusters)), \
             mock.patch.object(rec, "_cluster_exists", return_value=True), \
             mock.patch.object(rec, "delete_profile", side_effect=AssertionError("nothing is pruned here")), \
             mock.patch.object(rec, "create_profile", side_effect=create or scaffold), \
             mock.patch.object(rec, "reconcile", side_effect=recording), \
             mock.patch.object(rec.sys, "argv", list(argv) + (["--dry-run"] if dry_run else [])), \
             mock.patch.object(rec, "_notify"), \
             mock.patch.object(rec, "log"):
            try:
                rec.main()
            except SystemExit as e:
                return e.code, report
        return None, report

    def test_250_missing_clusters_arrive_100_100_50_over_three_runs(self):
        outcomes = [self._run() for _ in range(3)]
        self.assertEqual([code for code, _ in outcomes], [rec.EXIT_CREATES_DEFERRED, rec.EXIT_CREATES_DEFERRED, None])
        self.assertEqual([len(report["created"]) for _, report in outcomes], [100, 100, 50])
        self.assertEqual([len(report["create_deferred"]) for _, report in outcomes], [150, 50, 0])
        self.assertEqual(len(set(self.created)), 250, "a cluster was scaffolded twice or not at all")
        # The deferred list names the clusters the next run will take, in listing order.
        self.assertEqual(outcomes[0][1]["create_deferred"][:2], ["c100/us-central1", "c101/us-central1"])
        self.assertEqual(outcomes[0][1]["create_failed"], [])

    def test_a_run_under_the_cap_defers_nothing_and_exits_zero(self):
        self.clusters = self.clusters[:self.CAP]
        code, report = self._run()
        self.assertIsNone(code)
        self.assertEqual(len(report["created"]), self.CAP)
        self.assertEqual(report["create_deferred"], [])

    def test_failed_creates_do_not_take_a_place_in_the_batch(self):
        # Every create fails: all 250 are attempted, as they were before the cap, none is
        # deferred, and the exit is the failed-roster one, which the gate counts as an
        # attempt and can give up on.
        def failing(pr, c, l):
            raise SystemExit("ERROR: failed to fetch credentials")

        code, report = self._run(create=failing)
        self.assertEqual(len(report["create_failed"]), 250)
        self.assertEqual(report["create_deferred"], [])
        self.assertEqual(code, rec.EXIT_CREATE_PASS_SKIPPED)

    def test_a_failing_batch_beside_a_kept_profile_does_not_starve_the_rest(self):
        # The starvation shape: one profile already on the roster, the first hundred clusters
        # in listing order fail for good, and the rest can be made. The failures must not
        # fill the batch, or the rest would be deferred on every run, each run exiting 5,
        # and the gate would wait forever without spending an attempt.
        self.created.append("cluster-kept")
        self.clusters = [("p", "kept", "us-central1")] + self.clusters[:150]
        scaffolded: list[str] = []

        def failing_first_hundred(pr, c, l):
            if int(c[1:]) < 100:
                raise SystemExit("ERROR: failed to fetch credentials")
            name = f"cluster-{c}"
            self.created.append(name)
            scaffolded.append(name)
            return name

        code, report = self._run(create=failing_first_hundred)
        self.assertEqual(len(report["create_failed"]), 100)
        self.assertEqual(len(scaffolded), 50, "the clusters behind the failing ones were never tried")
        self.assertEqual(report["create_deferred"], [])
        self.assertIsNone(code, "a partial failure beside a scaffolded roster reconciles, as before the cap")

    def test_the_cron_path_exits_zero_and_defers_the_same(self):
        code, report = self._run(argv=("x",))
        self.assertIsNone(code)
        self.assertEqual((len(report["created"]), len(report["create_deferred"])), (100, 150))

    def test_a_dry_run_shows_the_cap_and_names_the_deferred(self):
        code, report = self._run(dry_run=True)
        self.assertEqual(code, rec.EXIT_CREATES_DEFERRED)
        self.assertEqual(self.created, [], "a dry run scaffolded a profile")
        self.assertEqual((len(report["created"]), len(report["create_deferred"])), (100, 150))

    def test_the_notification_names_the_deferred_and_counts_the_rest(self):
        text = rec._format_notification({"created": ["cluster-a"],
                                         "create_deferred": [f"c{i}/us-central1" for i in range(rec.NOTIFY_UNLISTED_LIMIT + 2)]})
        self.assertIn(f"{rec.NOTIFY_UNLISTED_LIMIT + 2} cluster(s) deferred to the next run", text)
        self.assertIn("and 2 more", text)

    def test_the_cap_is_read_from_the_environment_and_falls_back_on_nonsense(self):
        # Read at import, so each value is checked in a fresh interpreter.
        def cap_under(value):
            env = {k: v for k, v in os.environ.items() if k != rec.MAX_CREATES_PER_RUN_ENV}
            if value is not None:
                env[rec.MAX_CREATES_PER_RUN_ENV] = value
            proc = subprocess.run(
                [sys.executable, "-c", "import cluster_agent_reconcile as r; print(r.MAX_CREATES_PER_RUN)"],
                cwd=Path(__file__).parent, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return int(proc.stdout.strip())

        self.assertEqual(cap_under(None), rec.MAX_CREATES_PER_RUN_DEFAULT)
        self.assertEqual(cap_under("25"), 25)
        for nonsense in ("", "many", "0", "-3"):
            with self.subTest(value=nonsense):
                self.assertEqual(cap_under(nonsense), rec.MAX_CREATES_PER_RUN_DEFAULT)


if __name__ == "__main__":
    unittest.main()

