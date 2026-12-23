"""Tests for kubectl-admit.py: how a command is keyed and charged, and when it runs, waits or is refused."""

import importlib.machinery
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load(name: str, filename: str):
    loader = importlib.machinery.SourceFileLoader(name, str(Path(__file__).with_name(filename)))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


admit = load("kubectl_admit", "kubectl-admit.py")
guard = load("shell_memory_guard_for_admit", "shell-memory-guard.py")

MIB = admit.MIB
GIB = 1024 * MIB
TABLE_PATH = Path(__file__).with_name("kubectl-costs.json")
TABLE = {"tiers": {
    "default": {"commands": {"get pods cluster json": {"peak_mib": 80}}, "other": {"peak_mib": 256}},
    "fleet": {"commands": {
        "get cronjobs,daemonsets,deployments,pods,statefulsets cluster json": {"peak_mib": 15309},
        "get pods cluster json": {"peak_mib": 14307},
        "get pods cluster table": {"peak_mib": 4371},
        "get replicasets cluster json": {"peak_mib": 205},
        "get services cluster json": {"peak_mib": 101},
        "get nodes cluster json": {"peak_mib": 255},
    }, "other": {"peak_mib": 256}},
}}
# The one pin that may run ahead of the cost table, as (the image's KUBECTL_VERSION, the kubectl the
# table may still be measured with), or None. The image moved to 1.36.7, to the 1.36.8 patch, and
# then to 1.38.0 for its security corrections, while neither tier's reference cluster existed to
# measure on, so the table keeps its v1.35.10 figures until
# https://github.com/gke-labs/kube-agents/issues/8113 measures it again. It admits this pair only:
# another pin, or another table version, fails as before, so a bump passes only by an edit of this
# line that a reviewer sees, with its reason here. The re-profile sets this to None in the same
# change; a table that matches the pin fails while it is set.
PIN_AHEAD_OF_TABLE = ("1.38.0", "v1.35.10")
# The images that install kubectl-costs.json beside their kubectl: the sandbox and the session worker.
TABLE_IMAGE_DOCKERFILES = (
    Path(__file__).with_name("Dockerfile"),
    Path(__file__).resolve().parents[2] / "a2a" / "Dockerfile.worker",
)


def parsed(*argv):
    return admit.parse(list(argv))


def table_version_problem(pin: str, recorded: str, ahead) -> "str | None":
    """Why a tier's recorded kubectl (`v1.35.10 linux/x86_64`) doesn't stand for the pinned one, or None.

    It stands when it is the pin's own version and no pin is listed as ahead of the table, or when
    the pin and the table's version are exactly the listed pair."""
    measured = recorded.split(" ", 1)[0]
    if measured == f"v{pin}":
        if ahead is not None:
            return (f"the table is measured with the pinned kubectl v{pin}, so PIN_AHEAD_OF_TABLE {ahead} "
                    "has nothing left to admit: set it to None")
        return None
    if ahead == (pin, measured):
        return None
    return (f"the table is measured with kubectl {measured} and the image pins v{pin}: a kubectl bump "
            "re-profiles every tier (.agents/skills/update-kubectl-cost-table)")


def key(*argv):
    return admit.command_key(parsed(*argv))


class KeyTest(unittest.TestCase):
    def test_keys_by_kinds_scope_and_format(self):
        cases = [
            (("get", "deploy,sts,ds,cronjob,pod", "-A", "-o", "json"),
             "get cronjobs,daemonsets,deployments,pods,statefulsets cluster json"),
            (("--context", "c", "get", "po", "--all-namespaces"), "get pods cluster table"),
            (("get", "pods", "-A", "-o", "name"), "get pods cluster json"),       # kubectl decodes full objects
            (("get", "pods", "-A", "-ojsonpath={.items}"), "get pods cluster json"),
            (("get", "nodes"), "get nodes cluster table"),                         # cluster-scoped kind
            (("get", "pods", "-n", "x"), "get pods namespace table"),
            (("get", "pods", "-n", "x", "-A"), "get pods cluster table"),          # -A wins, as in kubectl
            (("get", "pod", "p1", "-n", "x", "-o", "json"), "get pods object json"),
            (("get", "pod/p1", "-o", "json"), "get pods object json"),
            (("get", "pods.v1", "-A"), "get pods cluster table"),                  # a group or version suffix
            (("get", "deployments.apps", "-A", "-o", "json"), "get deployments cluster json"),
            (("get", "widgets.example.com", "-A", "-o", "json"), "get widgets.example.com cluster json"),
            (("get", "pods", "--all-namespaces=false"), "get pods namespace table"),
            (("get", "pods", "-A", "--watch=false"), "get pods cluster table"),    # not a watch
            (("get", "pods", "-A=false", "-nteam"), "get pods namespace table"),   # glued -n, -A off
            (("get", "pods", "-Ao", "json"), "get pods cluster json"),             # a stacked shorthand
            (("describe", "pods", "-A"), "get pods cluster json"),                 # describe holds every object
            (("describe", "nodes"), "get nodes cluster json"),
            (("describe", "pod", "x", "-n", "y"), "get pods object json"),          # one object: passes through
            # --show-events is not a word: the wrappers' KUBERC default adds it inside kubectl, never
            # on this argv, and one a caller writes changes neither the key nor the charge.
            (("describe", "pods", "-A", "--show-events=false"), "get pods cluster json"),
            (("describe", "--show-events", "pods", "-A"), "get pods cluster json"),
            (("describe", "pod", "x", "-n", "y", "--show-events=true"), "get pods object json"),
            (("get", "pods", "-A", "--sort-by=.status.startTime"), "get pods cluster json"),  # carries each object
            (("get", "pods", "-A", "--sort-by", ".metadata.name"), "get pods cluster json"),
            (("get", "pods", "-Aojson"), "get pods cluster json"),
            (("get", "pods", "-Ao", "wide"), "get pods cluster table"),
            (("get", "pods", "-Alapp=x", "-o", "json"), "get pods cluster json"),
            (("get", "pods.metrics.k8s.io", "-A"), "get pods.metrics.k8s.io cluster table"),  # PodMetrics
            (("get", "nodes.metrics.k8s.io"), "get nodes.metrics.k8s.io namespace table"),
            (("get", "deployments.v1.apps", "-A", "-o", "json"), "get deployments cluster json"),
            (("get", "deployments.batch", "-A"), "get deployments.batch cluster table"),  # not its group
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(key(*argv), expected)

    def test_get_all_expands_to_its_kinds(self):
        self.assertEqual(key("get", "all", "-A", "-o", "json"),
                         "get cronjobs,daemonsets,deployments,jobs,pods,replicasets,services,statefulsets cluster json")

    def test_non_lists_are_not_keyed(self):
        for argv in [("logs", "x"), ("top", "pods", "-A"), ("get", "--raw", "/api/v1/pods"), ("get", "pods", "-w"),
                     ("get", "-k", "dir"), ("get", "-f", "x.yaml"), ("get",), ()]:
            with self.subTest(argv=argv):
                self.assertIsNone(key(*argv))

    def test_a_stacked_selector_is_a_selector(self):
        self.assertTrue(parsed("get", "pods", "-Al", "app=x")["selector"])
        self.assertTrue(parsed("get", "pods", "-Alapp=x")["all_namespaces"])

    def test_a_glued_selector_is_a_selector(self):
        self.assertTrue(parsed("get", "pods", "-A", "-lapp=x")["selector"])

    def test_value_flags_before_the_verb_do_not_move_it(self):
        self.assertEqual(key("--vmodule", "x=2", "--kuberc", "f", "get", "pods", "-A"), "get pods cluster table")
        # kubectl has --proxy-url as a global flag since 1.37: its value is not the verb.
        self.assertEqual(key("--proxy-url", "http://x", "get", "pods", "-A"), "get pods cluster table")

    def test_the_later_spelling_of_a_flag_wins_as_in_kubectl(self):
        cases = [
            (("get", "pods", "-A", "--all-namespaces=false"), "get pods namespace table"),
            (("get", "pods", "--all-namespaces", "-A=false"), "get pods namespace table"),
            (("get", "pods", "-A=false", "--all-namespaces"), "get pods cluster table"),
            (("get", "pods", "-A", "-o", "wide", "--output=json"), "get pods cluster json"),
            (("get", "pods", "-A", "--output", "json", "-o", "wide"), "get pods cluster table"),
            (("get", "pods", "-A", "-w", "--watch=false"), "get pods cluster table"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(key(*argv), expected)
        self.assertIsNone(key("get", "pods", "-A", "--watch=false", "-w"))
        self.assertIsNone(key("get", "pods", "-A", "-w=false", "--watch-only"))  # its own flag, not --watch
        self.assertFalse(parsed("get", "pods", "-A", "-l", "app=x", "--selector=")["selector"])
        self.assertFalse(parsed("get", "pods", "-A", "-h", "--help=false")["help"])

    def test_the_later_follow_flag_decides_whether_logs_stream(self):
        for argv, unslotted in [(("logs", "x", "-f", "--follow=false"), False),
                                (("logs", "x", "--follow=false", "-f"), True),
                                (("logs", "x", "-f=false"), False),
                                (("logs", "x", "--follow=true"), True)]:
            with self.subTest(argv=argv):
                self.assertEqual(admit.unslotted(parsed(*argv), list(argv)), unslotted)


class CostTest(unittest.TestCase):
    def charge(self, tier, *argv):
        return admit.cost(TABLE, tier, parsed(*argv))

    def test_a_listed_key_is_charged_its_peak(self):
        self.assertEqual(self.charge("fleet", "get", "pods", "-A"), (4371 * MIB, True))

    def test_an_unlisted_key_is_charged_the_sum_of_its_listed_kinds(self):
        # get all: pods, replicasets and services are listed; the others add nothing.
        self.assertEqual(self.charge("fleet", "get", "all", "-A", "-o", "json"), ((14307 + 205 + 101) * MIB, True))
        self.assertEqual(self.charge("fleet", "get", "po,svc", "-A", "-o", "json"), ((14307 + 101) * MIB, True))
        self.assertEqual(self.charge("fleet", "get", "pods.v1", "-A", "-o", "json"), (14307 * MIB, True))

    def test_a_table_read_with_no_table_entry_is_charged_its_full_object_entry(self):
        self.assertEqual(self.charge("fleet", "get", "rs", "-A"), (205 * MIB, True))
        self.assertEqual(self.charge("fleet", "get", "rs,svc", "-A"), ((205 + 101) * MIB, True))

    def test_logs_value_flags_take_their_values(self):
        self.assertEqual(parsed("logs", "--since", "1h", "--tail", "50", "pod")["args"], ["pod"])

    def test_a_key_with_no_listed_kind_is_charged_other(self):
        self.assertEqual(self.charge("fleet", "get", "widgets.example.com", "-A", "-o", "json"), (256 * MIB, False))

    def test_an_unknown_tier_falls_back_to_default(self):
        self.assertEqual(self.charge("nosuch", "get", "pods", "-A", "-o", "json"), (80 * MIB, True))

    def test_the_shipped_table(self):
        table = json.loads(TABLE_PATH.read_text())
        self.assertIn("default", table["tiers"])
        for tier, column in table["tiers"].items():
            with self.subTest(tier=tier):
                self.assertGreater(column["other"]["peak_mib"], 0)
                for name, entry in column["commands"].items():
                    self.assertTrue(name.startswith("get ") and " cluster " in name, name)  # only cluster reads are charged
                    self.assertGreater(entry["peak_mib"], 0)
                    self.assertEqual(key(*entry["example"].split()[1:]), name)  # the example keys to its entry
                # Every kind with a full-object figure has a table charge below `other`.
                for name in column["commands"]:
                    verb, kinds, scope, fmt = name.split(" ")
                    if fmt == "json" and scope == "cluster":
                        need, listed = admit.cost(table, tier, parsed("get", kinds, "-A"))
                        self.assertTrue(listed, name)

    def test_the_table_is_measured_with_the_kubectl_the_images_pin_or_the_listed_pair(self):
        # Both images carry the table, so both pins are held to it.
        for dockerfile in TABLE_IMAGE_DOCKERFILES:
            lines = dockerfile.read_text().splitlines()
            pin = next(l.split("=", 1)[1] for l in lines if l.startswith("ARG KUBECTL_VERSION="))
            for tier, column in json.loads(TABLE_PATH.read_text())["tiers"].items():
                with self.subTest(dockerfile=dockerfile.name, tier=tier):
                    # A kubectl bump re-profiles every tier (.agents/skills/update-kubectl-cost-table).
                    self.assertIsNone(table_version_problem(pin, column["kubectl"], PIN_AHEAD_OF_TABLE))

    def test_a_pin_ahead_of_the_table_stands_only_as_the_listed_pair(self):
        ahead = ("1.36.7", "v1.35.10")
        cases = [
            ("1.35.10", "v1.35.10 linux/x86_64", None, True),    # the table is measured with the pin
            ("1.36.7", "v1.36.7 linux/x86_64", None, True),
            ("1.36.7", "v1.35.10 linux/x86_64", ahead, True),    # exactly the listed pair
            ("1.36.7", "v1.35.10 linux/x86_64", None, False),    # a stale table and nothing listed
            ("1.36.8", "v1.35.10 linux/x86_64", ahead, False),   # another pin, the same stale table
            ("1.37.0", "v1.35.10 linux/x86_64", ahead, False),
            ("1.36.7", "v1.34.3 linux/x86_64", ahead, False),    # the listed pin, a third table version
            ("1.36.7", "v1.35.1 linux/x86_64", ahead, False),    # a prefix of the listed version is not it
            ("1.36.7", "v1.35.100 linux/x86_64", ahead, False),
            ("1.36.7", "unknown linux/x86_64", ahead, False),    # the profiler could not read the version
            ("1.36.7", "v1.36.7 linux/x86_64", ahead, False),    # re-profiled: the listing is dead
            ("1.37.0", "v1.37.0 linux/x86_64", ahead, False),    # and left behind by a later bump
            ("1.36.7", "v1.36.70 linux/x86_64", None, False),    # the pin as a prefix of the table's
        ]
        for pin, recorded, listed, stands in cases:
            with self.subTest(pin=pin, recorded=recorded, listed=listed):
                problem = table_version_problem(pin, recorded, listed)
                self.assertEqual(problem is None, stands, problem)

    def test_a_dead_listing_says_to_remove_it(self):
        self.assertIn("set it to None", table_version_problem("1.36.7", "v1.36.7 linux/x86_64", ("1.36.7", "v1.35.10")))
        self.assertIn("re-profiles every tier", table_version_problem("1.36.8", "v1.35.10 linux/x86_64", ("1.36.7", "v1.35.10")))


class CollectionTest(unittest.TestCase):
    def test_the_count_path_of_the_first_kind(self):
        cases = [(["pods"], "/api/v1/pods"), (["deployments", "pods"], "/apis/apps/v1/deployments"),
                 (["cronjobs"], "/apis/batch/v1/cronjobs"), (["widgets.example.com"], admit.UNKNOWN_COLLECTION)]
        for kinds, expected in cases:
            with self.subTest(kinds=kinds):
                self.assertEqual(admit.collection(kinds), expected)


class BudgetTest(unittest.TestCase):
    def test_every_reservation_counts_at_full_size(self):
        high = 1792 * MIB
        free = admit.free_budget(high, 600 * MIB, [{"child": 7, "bytes": 1000 * MIB}], rss_of=lambda pid: 100 * MIB)
        self.assertEqual(free, high - 500 * MIB - 1000 * MIB)

    def test_a_reservation_without_a_child_yet_counts_in_full(self):
        free = admit.free_budget(1792 * MIB, 300 * MIB, [{"bytes": 500 * MIB}], rss_of=lambda pid: 0)
        self.assertEqual(free, (1792 - 300 - 500) * MIB)


class ReservationsTest(unittest.TestCase):
    def test_dead_and_temp_entries_are_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            admit.write_shared(os.path.join(tmp, str(os.getpid())), {"bytes": 7})
            Path(tmp, "999999999").write_text('{"bytes": 9}')       # no such process
            Path(tmp, f"{os.getpid()}.tmp").write_text('{"bytes": 5}')  # a write in flight
            self.assertEqual(admit.live_reservations(tmp), [{"bytes": 7}])


class StateTest(unittest.TestCase):
    def test_a_shared_write_is_atomic_and_readable_by_every_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "123")
            old = os.umask(0o077)  # a session's umask
            try:
                admit.write_shared(path, {"bytes": 5})
            finally:
                os.umask(old)
            self.assertEqual(json.loads(Path(path).read_text()), {"bytes": 5})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), admit.SHARED_FILE_MODE)
            self.assertEqual(os.listdir(tmp), ["123"])  # no temp file left behind

    def test_the_event_log_holds_no_command_line_and_stops_at_its_cap(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(admit, "EVENTS_LOG", os.path.join(tmp, "e")), \
                mock.patch.object(admit, "EVENTS_LOG_MAX_BYTES", 200):
            for _ in range(10):
                admit.log({"event": "other", "key": "get x cluster json"})
            text = Path(tmp, "e").read_text()
        self.assertLess(len(text), 400)
        self.assertNotIn("argv", text)


class AdmitFixture(unittest.TestCase):
    """A state directory in a temporary tree, a guard reading a fixed figure, and no kubectl."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        (state / "reservations").mkdir()
        (state / "slots").mkdir()
        (state / "waiting").mkdir()
        for name, value in [("LEDGER_DIR", str(state / "reservations")), ("SLOT_DIR", str(state / "slots")),
                            ("WAIT_DIR", str(state / "waiting")), ("LEDGER_LOCK", str(state / "ledger.lock")),
                            ("EVENTS_LOG", str(state / "events.log")), ("ADMIT_WAIT_SECONDS", 0.0),
                            ("ADMIT_POLL_SECONDS", 0.0)]:
            patcher = mock.patch.object(admit, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.events = state / "events.log"
        self.used = 200 * MIB
        self.guard = mock.Mock(memory_in_use=lambda: self.used, high_watermark=guard.high_watermark,
                               effective_watermark=guard.effective_watermark, on_gvisor=lambda: False,
                               process_count=lambda: 0)
        self.stderr = io.StringIO()
        for target, attr, value in [(admit.sys, "stderr", self.stderr),
                                    (admit, "run", mock.Mock(return_value=0)),
                                    (admit, "pass_through", mock.Mock(side_effect=SystemExit("pass_through")))]:
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def admit(self, *argv, tier="fleet", limit=2 * GIB):
        return admit.admit(list(argv), self.guard, TABLE, tier, limit)

    def booked(self):
        return admit.run.call_args.args[1]["bytes"]

    def logged(self):
        return [json.loads(l)["event"] for l in self.events.read_text().splitlines()] if self.events.exists() else []

    def fill(self, directory, count, base):
        for pid in range(base, base + count):
            admit.write_shared(os.path.join(directory, str(pid)), {"pid": pid})



class AdmitTest(AdmitFixture):
    def test_a_read_that_fits_runs_under_a_reservation(self):
        self.assertEqual(self.admit("get", "nodes", "-o", "json"), 0)
        self.assertEqual(self.booked(), 255 * MIB)
        self.assertEqual(self.logged(), ["admitted"])

    def test_a_read_larger_than_one_read_may_take_is_refused_at_once(self):
        self.assertEqual(self.admit("get", "deploy,sts,ds,cronjob,pod", "-A", "-o", "json"), admit.REFUSED_NOW)
        admit.run.assert_not_called()
        reason = self.stderr.getvalue()
        self.assertTrue(reason.startswith("capacity: `kubectl get deploy,sts,ds,cronjob,pod` across this fleet"))
        self.assertIn("the install cannot take this read", reason)
        self.assertIn("kubectl get --raw '/apis/batch/v1/cronjobs?limit=1'", reason)
        self.assertIn("the total is that 1 plus `metadata.remainingItemCount`", reason)
        self.assertIn("kubectl get deploy,sts,ds,cronjob,pod -n <namespace>", reason)
        self.assertEqual(self.logged(), ["refused-size"])

    def test_get_all_is_refused_by_the_sum_of_its_kinds(self):
        self.assertEqual(self.admit("get", "all", "-A", "-o", "json"), admit.REFUSED_NOW)

    def test_the_same_read_on_a_small_fleet_runs(self):
        self.assertEqual(self.admit("get", "pods", "-A", "-o", "json", tier="default"), 0)
        self.assertEqual(self.booked(), 80 * MIB)

    def test_a_read_that_does_not_fit_now_waits_then_is_refused_busy(self):
        self.used = 1700 * MIB
        self.assertEqual(self.admit("get", "nodes", "-o", "json"), admit.REFUSED_BUSY)
        self.assertIn("Retry in a minute", self.stderr.getvalue())
        self.assertEqual(self.logged(), ["refused-busy"])

    def test_a_running_reservation_is_seen_by_the_next_read(self):
        admit.write_shared(os.path.join(admit.LEDGER_DIR, str(os.getpid())), {"bytes": 1400 * MIB})
        self.assertEqual(self.admit("get", "nodes", "-o", "json"), admit.REFUSED_BUSY)

    def test_a_selector_read_is_not_refused_for_size_and_books_what_is_free(self):
        self.used = 900 * MIB  # more than the shell floor in use
        self.assertEqual(self.admit("get", "pods", "-A", "-o", "json", "-l", "app=x"), 0)
        self.assertEqual(self.booked(), guard.high_watermark(2 * GIB) - 900 * MIB)

    def test_a_selector_read_waits_while_nothing_is_free(self):
        self.used = 1900 * MIB  # over the watermark: nothing is free
        self.assertEqual(self.admit("get", "pods", "-A", "-o", "json", "-l", "app=x"), admit.REFUSED_BUSY)

    def test_an_unlisted_read_is_charged_other_and_recorded(self):
        self.assertEqual(self.admit("get", "widgets.example.com", "-A", "-o", "json"), 0)
        self.assertEqual(self.booked(), 256 * MIB)
        self.assertEqual(self.logged(), ["other", "admitted"])

    def test_namespace_and_object_reads_and_other_verbs_pass_through(self):
        for argv in [("get", "pods", "-n", "x", "-o", "json"), ("get", "pod", "p1"), ("logs", "x")]:
            with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "pass_through"):
                self.admit(*argv)
        self.assertEqual(self.logged(), [])

    def test_a_command_past_the_slot_cap_waits_then_is_refused(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.assertEqual(slots, 13)  # (1,792 - 256) MiB in pairs of 96 + 16 MiB
        for pid in range(slots):
            admit.write_shared(os.path.join(admit.SLOT_DIR, str(10000 + pid)), {"pid": 10000 + pid})
        with mock.patch.object(admit, "alive", return_value=True):
            for argv in [("logs", "x"), ("get", "nodes", "-o", "json")]:
                with self.subTest(argv=argv):
                    self.assertEqual(self.admit(*argv), admit.REFUSED_BUSY)
                    reason = self.stderr.getvalue()
                    self.assertTrue(reason.startswith("capacity: the shell is already running 13 kubectl commands"))
                    self.assertIn("Options: ", reason)
                    self.stderr.truncate(0), self.stderr.seek(0)
        admit.run.assert_not_called()
        self.assertEqual(self.logged(), ["refused-slots", "refused-slots"])

    def test_a_passed_through_command_holds_its_slot_and_an_admitted_read_frees_its_own(self):
        mine = os.path.join(admit.SLOT_DIR, str(os.getpid()))
        with self.assertRaisesRegex(SystemExit, "pass_through"):
            self.admit("logs", "x")
        self.assertTrue(os.path.exists(mine))  # held across the exec, by the same pid
        os.unlink(mine)
        self.assertEqual(self.admit("get", "nodes", "-o", "json"), 0)
        self.assertFalse(os.path.exists(mine))

    def test_a_read_that_cannot_be_spawned_is_refused_and_leaves_no_slot_or_reservation(self):
        with mock.patch.object(admit, "run", side_effect=OSError("EAGAIN")):
            self.assertEqual(self.admit("get", "nodes", "-o", "json"), admit.REFUSED_BUSY)
        self.assertEqual(os.listdir(admit.SLOT_DIR) + os.listdir(admit.LEDGER_DIR), [])
        self.assertEqual(self.logged(), ["admitted", "refused-spawn"])

    def test_local_verbs_watches_and_streams_take_no_slot(self):
        for argv in [("config", "view"), ("version",), ("get", "pods", "-A", "-w"), ("port-forward", "svc/x", "80"),
                     ("get", "pods", "-A", "--help"), ("get", "pods", "-Ah"),
                     ("logs", "-f", "x"), ("logs", "x", "--follow"), ("exec", "-it", "x", "--", "sh"),
                     ("rollout", "status", "deploy/x"), ("wait", "--for=condition=Ready", "pod/x")]:
            with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "pass_through"):
                self.admit(*argv)
        self.assertEqual(os.listdir(admit.SLOT_DIR), [])

    def test_no_readable_memory_passes_through(self):
        self.used = None
        with self.assertRaisesRegex(SystemExit, "pass_through"):
            self.admit("get", "pods", "-A", "-o", "json")

    def test_a_lock_it_cannot_take_is_refused_at_once_and_never_runs_unslotted(self):
        with mock.patch.object(admit, "take_lock", return_value=False):
            for argv in [("get", "nodes", "-o", "json"), ("logs", "x")]:
                with self.subTest(argv=argv):
                    self.assertEqual(self.admit(*argv), admit.REFUSED_BUSY)
        admit.run.assert_not_called()
        self.assertTrue(self.stderr.getvalue().startswith("capacity: the shell is too busy"))
        self.assertEqual(self.logged(), ["refused-lock"] * 2)

    def test_a_flood_is_refused_at_once_without_the_lock(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.fill(admit.SLOT_DIR, slots, 10000)
        self.fill(admit.WAIT_DIR, slots, 20000)
        with mock.patch.object(admit, "alive", return_value=True), \
                mock.patch.object(admit, "take_lock", side_effect=AssertionError("took the lock")), \
                mock.patch.object(admit.time, "sleep", side_effect=AssertionError("waited")):
            self.assertEqual(self.admit("logs", "x"), admit.REFUSED_BUSY)
        self.assertTrue(self.stderr.getvalue().startswith(
            f"capacity: the shell is already running {slots} kubectl commands and {slots} more are waiting"))
        self.assertIn("Options: ", self.stderr.getvalue())
        self.assertEqual(self.logged(), ["refused-flood"])

    def test_a_waiter_holds_a_place_in_the_queue_only_while_it_waits(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.fill(admit.SLOT_DIR, slots, 10000)
        seen = []
        clock = [100.0]

        def advance_sleep(_s):
            seen.append(os.listdir(admit.WAIT_DIR))
            clock[0] += admit.ADMIT_WAIT_SECONDS + 1.0

        with mock.patch.object(admit, "alive", side_effect=lambda pid: pid != 99999), \
                mock.patch.object(admit.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(admit.time, "sleep", side_effect=advance_sleep), \
                mock.patch.object(admit, "ADMIT_WAIT_SECONDS", 1.0):
            self.assertEqual(self.admit("logs", "x"), admit.REFUSED_BUSY)
        self.assertIn([str(os.getpid())], seen)
        self.assertEqual(os.listdir(admit.WAIT_DIR), [])
        self.assertEqual(self.logged(), ["refused-slots"])

    def test_dead_entries_do_not_count_toward_a_flood(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.fill(admit.WAIT_DIR, slots, 20000)  # dead pids: nothing waits
        with mock.patch.object(admit, "alive", return_value=False):
            self.assertEqual(admit.count_alive(admit.WAIT_DIR), 0)
            self.assertEqual(self.admit("get", "nodes", "-o", "json"), 0)


class OnBusyRunTest(AdmitFixture):
    """ON_BUSY=run, as a session pod sets it: whatever the sandbox refuses as busy runs, and only
    a read larger than one read may ever take is still refused."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(admit, "ON_BUSY", admit.ON_BUSY_RUN)
        patcher.start()
        self.addCleanup(patcher.stop)

    def logged_records(self):
        return [json.loads(l) for l in self.events.read_text().splitlines()] if self.events.exists() else []

    def test_a_command_past_the_slot_cap_runs_after_the_wait(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.fill(admit.SLOT_DIR, slots, 10000)
        waited = []
        clock = [100.0]

        def advance_sleep(s):
            waited.append(s)
            clock[0] += admit.ADMIT_WAIT_SECONDS + 1.0

        with mock.patch.object(admit, "alive", side_effect=lambda pid: pid != 99999), \
                mock.patch.object(admit.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(admit.time, "sleep", side_effect=advance_sleep), \
                mock.patch.object(admit, "ADMIT_WAIT_SECONDS", 1.0):
            for argv in [("logs", "x"), ("get", "nodes", "-o", "json")]:
                with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "pass_through"):
                    self.admit(*argv)
        self.assertTrue(waited)  # it waited first, as in the sandbox
        admit.pass_through.assert_called_with(["get", "nodes", "-o", "json"])
        admit.run.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual([(r["event"], r["reason"]) for r in self.logged_records()], [("ran-busy", "slots")] * 2)
        self.assertEqual(os.listdir(admit.WAIT_DIR), [])  # its place in the queue is given back
        self.assertEqual(len(os.listdir(admit.SLOT_DIR)), slots)  # and it took no slot

    def test_a_read_that_does_not_fit_by_the_deadline_runs(self):
        self.used = 1700 * MIB
        with self.assertRaisesRegex(SystemExit, "pass_through"):
            self.admit("get", "nodes", "-o", "json")
        admit.run.assert_not_called()
        self.assertEqual([(r["event"], r["reason"]) for r in self.logged_records()], [("ran-busy", "memory")])
        self.assertEqual(os.listdir(admit.LEDGER_DIR) + os.listdir(admit.SLOT_DIR), [])

    def test_a_read_that_can_never_fit_is_still_refused_at_once(self):
        self.assertEqual(self.admit("get", "deploy,sts,ds,cronjob,pod", "-A", "-o", "json"), admit.REFUSED_NOW)
        admit.run.assert_not_called()
        admit.pass_through.assert_not_called()
        self.assertTrue(self.stderr.getvalue().startswith("capacity: `kubectl get deploy,sts,ds,cronjob,pod`"))
        self.assertEqual(self.logged(), ["refused-size"])

    def test_a_flood_runs_at_once(self):
        slots = admit.max_slots(guard.high_watermark(2 * GIB))
        self.fill(admit.SLOT_DIR, slots, 10000)
        self.fill(admit.WAIT_DIR, slots, 20000)
        with mock.patch.object(admit, "alive", return_value=True), \
                mock.patch.object(admit, "take_lock", side_effect=AssertionError("took the lock")), \
                mock.patch.object(admit.time, "sleep", side_effect=AssertionError("waited")), \
                self.assertRaisesRegex(SystemExit, "pass_through"):
            self.admit("logs", "x")
        self.assertEqual([(r["event"], r["reason"]) for r in self.logged_records()], [("ran-busy", "flood")])

    def test_a_lock_it_cannot_take_runs_the_command(self):
        with mock.patch.object(admit, "take_lock", return_value=False):
            for argv in [("get", "nodes", "-o", "json"), ("logs", "x")]:
                with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "pass_through"):
                    self.admit(*argv)
        admit.run.assert_not_called()
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(self.logged(), ["ran-busy"] * 2)

    def test_a_read_that_cannot_be_spawned_runs_in_this_process(self):
        with mock.patch.object(admit, "run", side_effect=OSError("EAGAIN")), \
                self.assertRaisesRegex(SystemExit, "pass_through"):
            self.admit("get", "nodes", "-o", "json")
        self.assertEqual(os.listdir(admit.SLOT_DIR) + os.listdir(admit.LEDGER_DIR), [])
        self.assertEqual(self.logged(), ["admitted", "ran-busy"])

    def test_a_read_that_fits_is_admitted_as_in_the_sandbox(self):
        self.assertEqual(self.admit("get", "nodes", "-o", "json"), 0)
        self.assertEqual(self.booked(), 255 * MIB)
        self.assertEqual(self.logged(), ["admitted"])


class SettingsTest(unittest.TestCase):
    """The environment overrides a session pod sets, and the sandbox defaults when none is set."""

    def load_with(self, environ):
        with mock.patch.dict(os.environ, environ, clear=False):
            for name in ("KUBECTL_ADMIT_RUN_DIR", "KUBECTL_ADMIT_GUARD_PATH", "KUBECTL_ADMIT_ON_BUSY"):
                if name not in environ:
                    os.environ.pop(name, None)
            return load("kubectl_admit_settings", "kubectl-admit.py")

    def test_unset_is_the_sandbox_layout(self):
        module = self.load_with({})
        self.assertEqual(module.RUN_DIR, "/run/kube-agents-sandbox")
        self.assertEqual(module.TIER_FILE, "/run/kube-agents-sandbox/kubectl-cost-tier")
        self.assertEqual(module.LIMIT_FILE, "/run/kube-agents-sandbox/memory-limit-bytes")
        self.assertEqual(module.LEDGER_DIR, "/run/kube-agents-sandbox/kubectl-admission/reservations")
        self.assertEqual(module.GUARD_PATH, "/usr/local/libexec/shell-memory-guard")
        self.assertEqual(module.ON_BUSY, module.ON_BUSY_REFUSE)

    def test_the_run_dir_moves_every_state_path(self):
        module = self.load_with({"KUBECTL_ADMIT_RUN_DIR": "/tmp/x"})
        self.assertEqual(module.RUN_DIR, "/tmp/x")
        self.assertEqual(module.TIER_FILE, "/tmp/x/kubectl-cost-tier")
        self.assertEqual(module.LIMIT_FILE, "/tmp/x/memory-limit-bytes")
        for path in (module.STATE_DIR, module.LEDGER_DIR, module.LEDGER_LOCK, module.SLOT_DIR, module.WAIT_DIR,
                     module.EVENTS_LOG):
            self.assertTrue(path.startswith("/tmp/x/kubectl-admission"), path)

    def test_a_relative_path_is_ignored(self):
        module = self.load_with({"KUBECTL_ADMIT_RUN_DIR": "tmp/x", "KUBECTL_ADMIT_GUARD_PATH": "guard"})
        self.assertEqual(module.RUN_DIR, "/run/kube-agents-sandbox")
        self.assertEqual(module.GUARD_PATH, "/usr/local/libexec/shell-memory-guard")

    def test_the_guard_path_and_on_busy(self):
        module = self.load_with({"KUBECTL_ADMIT_GUARD_PATH": "/opt/g", "KUBECTL_ADMIT_ON_BUSY": "run"})
        self.assertEqual(module.GUARD_PATH, "/opt/g")
        self.assertEqual(module.ON_BUSY, module.ON_BUSY_RUN)
        for value in ("refuse", "", "yes", "running"):
            with self.subTest(value=value):
                self.assertEqual(self.load_with({"KUBECTL_ADMIT_ON_BUSY": value}).ON_BUSY, module.ON_BUSY_REFUSE)

    def test_a_tier_is_a_plain_lowercase_name_as_the_entrypoint_takes_it(self):
        for value, want in [("fleet", "fleet"), (" fleet-2 ", "fleet-2"), ("Fleet", None), ("2fleet", None),
                            ("-fleet", None), ("fleet_x", None), ("../x", None), ("fl\u00e9et", None), ("", None),
                            (None, None), ("a" * 32, "a" * 32), ("a" * 33, None)]:
            with self.subTest(value=value):
                self.assertEqual(admit.plain_tier(value), want)


class MainSettingsTest(unittest.TestCase):
    """main() under a session pod's settings: the tier from the environment, the state made on first use."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run"
        state = self.run_dir / "kubectl-admission"
        self.guard = mock.Mock(memory_in_use=lambda: 200 * MIB, effective_watermark=guard.effective_watermark,
                               on_gvisor=lambda: False, process_count=lambda: 0, memory_limit=lambda _env: 2 * GIB)
        self.loaded = []
        for name, value in [("RUN_DIR", str(self.run_dir)), ("TIER_FILE", str(self.run_dir / "kubectl-cost-tier")),
                            ("LIMIT_FILE", str(self.run_dir / "memory-limit-bytes")), ("STATE_DIR", str(state)),
                            ("LEDGER_DIR", str(state / "reservations")), ("SLOT_DIR", str(state / "slots")),
                            ("WAIT_DIR", str(state / "waiting")), ("LEDGER_LOCK", str(state / "ledger.lock")),
                            ("EVENTS_LOG", str(state / "events.log")), ("GUARD_PATH", "/opt/guard"),
                            ("COST_TABLE", str(TABLE_PATH)),
                            ("load_guard", lambda path: self.loaded.append(path) or self.guard),
                            ("admit", mock.Mock(return_value=0))]:
            patcher = mock.patch.object(admit, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, environ):
        with mock.patch.dict(os.environ, environ):
            if "KUBEAGENTS_KUBECTL_COST_TIER" not in environ:
                os.environ.pop("KUBEAGENTS_KUBECTL_COST_TIER", None)
            self.assertEqual(admit.main(["get", "pods", "-A"]), 0)
        return admit.admit.call_args.args

    def test_the_tier_comes_from_the_environment_when_no_file_names_one(self):
        for value, want in [("fleet", "fleet"), ("FLEET", "default"), ("x/../y", "default"), ("", "default")]:
            with self.subTest(value=value):
                self.assertEqual(self.main({"KUBEAGENTS_KUBECTL_COST_TIER": value})[3], want)
        self.assertEqual(self.main({})[3], "default")

    def test_the_tier_file_wins_over_the_environment(self):
        self.run_dir.mkdir()
        (self.run_dir / "kubectl-cost-tier").write_text("small\n")
        self.assertEqual(self.main({"KUBEAGENTS_KUBECTL_COST_TIER": "fleet"})[3], "small")

    def test_the_guard_loads_from_its_path_and_the_limit_from_the_cgroup(self):
        args = self.main({})
        self.assertEqual(self.loaded, ["/opt/guard"])
        self.assertEqual(args[4], 2 * GIB)  # no limit file: the guard's figure

    def test_the_limit_file_wins_over_the_environment_and_the_cgroup(self):
        """The shell sandbox's production path on gVisor: its root-owned limit file is the
        operator's figure, read before SANDBOX_MEMORY_LIMIT_BYTES and the guard's reading, in
        the sandbox's run dir and in a pod's own."""
        self.run_dir.mkdir()
        (self.run_dir / "memory-limit-bytes").write_text(f"{3 * GIB}\n")
        seen = []
        self.guard.memory_limit = lambda env: seen.append(dict(env)) or 6 * GIB
        for name, run_dir in [("pod", str(self.run_dir)), ("sandbox", admit.DEFAULT_RUN_DIR)]:
            with self.subTest(run_dir=name), mock.patch.object(admit, "RUN_DIR", run_dir):
                args = self.main({"SANDBOX_MEMORY_LIMIT_BYTES": str(6 * GIB)})
                self.assertEqual(args[4], 3 * GIB)
        self.assertEqual(seen, [])

    def test_a_limit_file_that_is_not_a_positive_number_falls_through(self):
        self.run_dir.mkdir()
        self.guard.memory_limit = lambda _env: 6 * GIB
        for text in ["0\n", "-1\n", "2Gi\n", "\n"]:
            with self.subTest(text=text):
                (self.run_dir / "memory-limit-bytes").write_text(text)
                self.assertEqual(self.main({"SANDBOX_MEMORY_LIMIT_BYTES": str(6 * GIB)})[4], 6 * GIB)

    def test_a_pods_own_run_dir_takes_the_downward_api_limit_from_the_environment(self):
        seen = []
        self.guard.memory_limit = lambda env: seen.append(dict(env)) or 6 * GIB
        args = self.main({"SANDBOX_MEMORY_LIMIT_BYTES": str(6 * GIB)})
        self.assertEqual(args[4], 6 * GIB)
        self.assertEqual(seen[-1].get("SANDBOX_MEMORY_LIMIT_BYTES"), str(6 * GIB))

    def test_a_pods_own_run_dir_with_no_readable_limit_fails_closed(self):
        """#8100: under gVisor neither the file, the variable nor the cgroup gives a limit;
        the admission then charges against FAIL_CLOSED_LIMIT_BYTES, not against nothing."""
        self.guard.memory_limit = lambda _env: None
        args = self.main({})
        self.assertEqual(args[4], admit.FAIL_CLOSED_LIMIT_BYTES)
        events = (self.run_dir / "kubectl-admission" / "events.log").read_text().splitlines()
        self.assertEqual([json.loads(e)["event"] for e in events], ["no-limit"])

    def test_fail_closed_refuses_a_fleet_pod_list_and_keeps_default_tier_reads(self):
        limit = admit.FAIL_CLOSED_LIMIT_BYTES
        cap = guard.effective_watermark(limit, False, 0) - admit.SHELL_FLOOR_BYTES
        need, _ = admit.cost(json.loads(TABLE_PATH.read_text()), "fleet", admit.parse(["get", "pods", "-A"]))
        self.assertGreater(need, cap)
        default_need, _ = admit.cost(json.loads(TABLE_PATH.read_text()), "default", admit.parse(["get", "pods", "-A", "-o", "json"]))
        self.assertLessEqual(default_need, cap)

    def test_the_sandbox_run_dir_never_reads_the_environment(self):
        seen = []
        self.guard.memory_limit = lambda env: seen.append(dict(env)) or None
        with mock.patch.object(admit, "RUN_DIR", admit.DEFAULT_RUN_DIR):
            args = self.main({"SANDBOX_MEMORY_LIMIT_BYTES": str(64 * GIB)})
        self.assertEqual(seen, [{}])
        self.assertIsNone(args[4])

    def test_an_overridden_run_dir_gets_its_state_dirs(self):
        self.main({})
        for name in ("reservations", "slots", "waiting"):
            self.assertTrue((self.run_dir / "kubectl-admission" / name).is_dir(), name)

    def test_the_sandbox_run_dir_is_left_to_the_entrypoint(self):
        with mock.patch.object(admit, "RUN_DIR", admit.DEFAULT_RUN_DIR):
            self.main({})
        self.assertFalse(self.run_dir.exists())


class LockTest(unittest.TestCase):
    def test_waits_in_the_kernel_and_gives_up_at_its_deadline(self):
        with tempfile.NamedTemporaryFile() as held, open(held.name, "rb") as other, \
                mock.patch.object(admit, "LOCK_WAIT_SECONDS", 0.2):
            admit.fcntl.flock(held, admit.fcntl.LOCK_EX)
            self.assertFalse(admit.take_lock(other))
            admit.fcntl.flock(held, admit.fcntl.LOCK_UN)
            self.assertTrue(admit.take_lock(other))
        self.assertEqual(admit.signal.getitimer(admit.signal.ITIMER_REAL), (0.0, 0.0))

    def test_an_alarm_after_the_lock_is_taken_reads_as_a_timeout_and_restores_the_handler(self):
        before = admit.signal.getsignal(admit.signal.SIGALRM)
        with tempfile.NamedTemporaryFile() as held, \
                mock.patch.object(admit.fcntl, "flock", side_effect=lambda *_: admit._lock_timeout(0, None)):
            self.assertFalse(admit.take_lock(held))
        self.assertIs(admit.signal.getsignal(admit.signal.SIGALRM), before)


class FastPathTest(unittest.TestCase):
    def test_an_unslotted_command_passes_through_before_the_guard_or_the_table_loads(self):
        for argv in (["version"], ["config", "view"], ["logs", "-f", "x"], ["get", "pods", "-w"]):
            with self.subTest(argv=argv), \
                    mock.patch.object(admit, "load_guard", side_effect=AssertionError("loaded the guard")), \
                    mock.patch.object(admit, "pass_through", side_effect=SystemExit("pass_through")):
                with self.assertRaisesRegex(SystemExit, "pass_through"):
                    admit.main(argv)


class PassThroughTest(unittest.TestCase):
    def test_restores_sigpipe_before_exec(self):
        with mock.patch.object(admit.signal, "signal") as sig, mock.patch.object(admit.os, "execv") as execv:
            admit.pass_through(["logs", "x"])
        sig.assert_called_once_with(admit.signal.SIGPIPE, admit.signal.SIG_DFL)
        execv.assert_called_once_with(admit.KUBECTL_NEXT, [admit.KUBECTL_NEXT, "logs", "x"])

    def test_an_admission_error_runs_the_command_unchanged(self):
        stderr = io.StringIO()
        with mock.patch.object(admit, "load_guard", side_effect=FileNotFoundError("no guard")), \
                mock.patch.object(admit, "pass_through", side_effect=SystemExit("pass_through")) as through, \
                mock.patch.object(admit.sys, "stderr", stderr):
            with self.assertRaisesRegex(SystemExit, "pass_through"):
                admit.main(["get", "pods", "-A"])
        through.assert_called_once_with(["get", "pods", "-A"])
        self.assertIn("kubectl admission skipped", stderr.getvalue())


class RunTest(unittest.TestCase):
    def run_child(self, rc, ledger=None):
        child = mock.Mock(pid=4242)
        child.wait.return_value = rc
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(admit, "LEDGER_DIR", ledger or tmp), \
                mock.patch.object(admit.subprocess, "Popen", return_value=child) as popen, \
                mock.patch.object(admit.signal, "signal"), mock.patch.object(admit.sys, "stderr", stderr):
            out = admit.run(["get", "pods", "-A"], {"bytes": 1}, parsed("get", "pods", "-A"))
        return out, popen, stderr.getvalue()

    def test_a_ledger_write_error_after_the_spawn_does_not_run_the_command_again(self):
        out, popen, _ = self.run_child(0, ledger="/nonexistent/ledger")
        self.assertEqual(out, 0)
        popen.assert_called_once()

    def test_a_child_stopped_by_sigkill_explains_why(self):
        out, _, err = self.run_child(-admit.signal.SIGKILL)
        self.assertEqual(out, 128 + admit.signal.SIGKILL)
        self.assertTrue(err.startswith("capacity: this read was stopped (SIGKILL)"))

    def test_a_signal_exit_is_reported_as_the_shell_does(self):
        self.assertEqual(self.run_child(-admit.signal.SIGTERM)[0], 128 + admit.signal.SIGTERM)


class FleetSessionMemoryTest(unittest.TestCase):
    """The session pod's memory limit default on a fleet-tier install
    (DefaultSessionMemoryLimitFleet, k8s-operator/api/v1alpha1/session_resources.go, #6988)
    admits every cluster-wide list the shipped fleet column charges, except the full-object
    pod lists, which the platform pod's shell and credential broker refuse on that tier too.
    A cost table re-measure that outgrows it fails here, not on a fleet install."""

    # What a session turn's harness holds besides the read: the session pod's memory request,
    # sized from the harness's measured peak (DefaultSessionMemoryRequest).
    HARNESS = 320 * MIB

    def limit(self, constant):
        source = (Path(__file__).parents[2] / "k8s-operator" / "api" / "v1alpha1" / "session_resources.go").read_text()
        match = re.search(constant + r'\s*=\s*"(\d+)Gi"', source)
        self.assertIsNotNone(match, f"{constant} not found as a whole number of Gi")
        return int(match.group(1)) * GIB

    def one_read(self, limit):
        return guard.effective_watermark(limit, False, 0) - admit.SHELL_FLOOR_BYTES - self.HARNESS

    def test_the_fleet_default_admits_every_cluster_list_but_full_object_pod_lists(self):
        table = json.loads(TABLE_PATH.read_text())
        cap = self.one_read(self.limit("DefaultSessionMemoryLimitFleet"))
        refused = []
        for key, entry in table["tiers"]["fleet"]["commands"].items():
            if " cluster " not in key:
                continue
            if entry["peak_mib"] * MIB > cap:
                refused.append(key)
        self.assertEqual(sorted(refused), ["get cronjobs,daemonsets,deployments,pods,statefulsets cluster json",
                                           "get pods cluster json"])

    def test_the_default_limit_refuses_the_fleet_pod_table_the_fleet_default_takes(self):
        table = json.loads(TABLE_PATH.read_text())
        need = table["tiers"]["fleet"]["commands"]["get pods cluster table"]["peak_mib"] * MIB
        self.assertGreater(need, self.one_read(self.limit("DefaultSessionMemoryLimit")))
        self.assertLessEqual(need, self.one_read(self.limit("DefaultSessionMemoryLimitFleet")))


class ChildEnvironmentTest(unittest.TestCase):
    """kubectl gets the admission's environment on both ways out of it. The wrappers name kubectl's
    preferences file in KUBERC before they start the admission; an admission that built the child's
    environment itself would drop it, and a describe of several objects would lose its Events."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seen = Path(tmp.name) / "seen"
        self.stub = Path(tmp.name) / "kubectl"
        self.stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "${{KUBERC-unset}}" >"{self.seen}"\n')
        self.stub.chmod(0o755)
        self.tmp = tmp.name

    def test_a_charged_read_run_as_a_child_sees_it(self):
        with mock.patch.object(admit, "KUBECTL_NEXT", str(self.stub)), mock.patch.object(admit, "LEDGER_DIR", self.tmp), \
                mock.patch.object(admit.signal, "signal"), mock.patch.dict(os.environ, {"KUBERC": "/image/kuberc.yaml"}):
            self.assertEqual(admit.run(["describe", "pods", "-A"], {"bytes": 1}, parsed("describe", "pods", "-A")), 0)
        self.assertEqual(self.seen.read_text(), "/image/kuberc.yaml\n")

    def test_a_pass_through_sees_it(self):
        code = ("import importlib.machinery, importlib.util, sys\n"
                "loader = importlib.machinery.SourceFileLoader('kubectl_admit', sys.argv[1])\n"
                "module = importlib.util.module_from_spec(importlib.util.spec_from_loader('kubectl_admit', loader))\n"
                "loader.exec_module(module)\n"
                "module.KUBECTL_NEXT = sys.argv[2]\n"
                "module.pass_through(['describe', 'pod', 'x'])\n")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(Path(__file__).with_name("kubectl-admit.py")),
                               str(self.stub)], env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                     "KUBERC": "/image/kuberc.yaml"},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.seen.read_text(), "/image/kuberc.yaml\n")


if __name__ == "__main__":
    unittest.main()
