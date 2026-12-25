"""Tests for cluster_set.py, the merges' reader of the scope's cluster set (#10284 step 4)."""

import argparse
import copy
import json
import os
import sys
import threading
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cluster_set  # noqa: E402

# The Go lib's own marshalled set (a2a/lib/scope_cluster_set_fixture_test.go
# holds it byte-stable), shared so the two languages can't drift apart.
REPO_ROOT = Path(__file__).resolve().parents[5]
SHARED_FIXTURE = REPO_ROOT / "a2a" / "lib" / "testdata" / "scope-cluster-set.json"

AT = "2026-12-18T10:00:00Z"
AT_TIME = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)


def a_set():
    """A valid set, as a document, for the refusal cases to break one way each,
    marked as the gateway marks every set it builds (excludedNamed)."""
    return {
        "excludedNamed": True,
        "projects": [
            {"project": "team-a", "at": AT, "complete": True, "clusters": [["us-central1-a", "prod"], ["us-east1", "prod"]]},
            {"project": "team-b", "at": "2026-12-18T09:45:00Z", "complete": False, "clusters": [["europe-west1", "edge"]]},
            {"project": "team-c", "complete": False, "clusters": []},
        ],
        "notCarried": ["team-z"],
    }


class ClusterSetTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.n = 0

    def write(self, content) -> str:
        """content (bytes, str, or a document to encode) in a new file; its path."""
        self.n += 1
        path = self.dir / f"set-{self.n}.json"
        if isinstance(content, bytes):
            path.write_bytes(content)
        elif isinstance(content, str):
            path.write_text(content)
        else:
            path.write_text(json.dumps(content))
        return str(path)

    def load(self, content):
        path = self.write(content)
        return cluster_set.load(path, environ={cluster_set.ENV_VAR: path})

    def loaded(self, content) -> "cluster_set.ClusterSet":
        cs = self.load(content)
        self.assertIsNotNone(cs, "a valid set was refused")
        return cs


class LoadTest(ClusterSetTestCase):
    def test_accepts_the_go_libs_shared_fixture(self):
        path = str(SHARED_FIXTURE)
        cs = cluster_set.load(path, environ={cluster_set.ENV_VAR: path})
        self.assertIsNotNone(cs)
        payments = frozenset({("us-central1", "payments")})
        excluded = frozenset({("us-central1", "payments-old")})
        billing = cs.status("billing-prod", excluded_ok=True)
        self.assertEqual(billing, cluster_set.ProjectStatus(True, payments, AT, "", excluded))
        reason = cluster_set.REASON_EXCLUDED.format(cluster="us-central1/payments-old")
        self.assertEqual(cs.status("billing-prod"), cluster_set.ProjectStatus(False, payments, AT, reason, excluded))
        self.assertEqual(cs.status("web-frontend").excluded, frozenset())
        self.assertEqual(cs.status("data-eng").reason, cluster_set.REASON_INCOMPLETE)
        self.assertEqual(cs.status("ml-research"), cluster_set.ProjectStatus(False, frozenset(), None, cluster_set.REASON_INCOMPLETE))
        self.assertEqual(len(cs.status("web-frontend").clusters), 3)
        self.assertTrue(cs.status("web-frontend").complete, "the fixture carries the excludedNamed marker")
        self.assertEqual(cs.status("legacy-batch").reason, cluster_set.REASON_NOT_CARRIED)

    def test_accepts_the_edges_the_go_validator_accepts(self):
        cases = {
            "an empty set": {"projects": []},
            "an unknown empty set": {"unknown": True, "projects": []},
            "63-character names": {"projects": [{"project": "a" * 63, "at": AT, "complete": True, "clusters": [["b" * 63, "c" * 63]]}]},
            "a null at, complete and notCarried, as Go reads them": {
                "projects": [{"project": "p", "at": None, "complete": None, "clusters": []}],
                "notCarried": None,
                "unknown": None,
            },
            "an empty at with no clusters": {"projects": [{"project": "p", "at": "", "complete": False, "clusters": []}]},
            "excludedNamed false": {"excludedNamed": False, "projects": []},
            "a null excludedNamed, as Go reads it": {"excludedNamed": None, "projects": []},
            "an empty excluded list": {"projects": [{"project": "p", "at": AT, "complete": True, "clusters": [], "excluded": []}]},
            "a null excluded list": {"projects": [{"project": "p", "at": AT, "complete": True, "clusters": [], "excluded": None}]},
            "one pair excluded in two projects": {
                "projects": [
                    {"project": "p", "at": AT, "complete": True, "clusters": [], "excluded": [["l", "c"]]},
                    {"project": "q", "at": AT, "complete": True, "clusters": [], "excluded": [["l", "c"]]},
                ]
            },
            "exactly the excluded cap": {
                "projects": [{"project": "p", "at": AT, "complete": True, "clusters": [], "excluded": [["l", f"c-{i}"] for i in range(cluster_set.MAX_EXCLUDED)]}]
            },
            "exactly the cluster cap": {
                "projects": [{"project": "p", "at": AT, "complete": True, "clusters": [["l", f"c-{i}"] for i in range(cluster_set.MAX_CLUSTERS)]}]
            },
        }
        for name, doc in cases.items():
            with self.subTest(name):
                self.assertIsNotNone(self.load(doc))

    def test_refuses_each_shape_the_go_validator_refuses(self):
        def broken(fn):
            doc = a_set()
            fn(doc)
            return doc

        def project(i, **kw):
            def fn(doc):
                doc["projects"][i].update(kw)

            return fn

        def drop(i, key):
            def fn(doc):
                del doc["projects"][i][key]

            return fn

        cases = {
            "not an object": [],
            "no projects list": {"notCarried": []},
            "a null projects list": {"projects": None},
            "projects not a list": {"projects": {"team-a": {}}},
            "a project entry not an object": broken(lambda d: d["projects"].append("team-d")),
            "a project name with capitals": broken(project(0, project="Team-a")),
            "a project name with an underscore": broken(project(0, project="team_a")),
            "a project name starting with a dash": broken(project(0, project="-team-a")),
            "a project name ending with a dash": broken(project(0, project="team-a-")),
            "an empty project name": broken(project(0, project="")),
            "a 64-character project name": broken(project(0, project="a" * 64)),
            "a non-string project name": broken(project(0, project=7)),
            "no project name": broken(drop(0, "project")),
            "a project listed twice": broken(lambda d: d["projects"].insert(1, copy.deepcopy(d["projects"][0]))),
            "projects out of order": broken(lambda d: d["projects"].reverse()),
            "an at with an offset": broken(project(0, at="2026-12-18T10:00:00+00:00")),
            "an at with fractions": broken(project(0, at="2026-12-18T10:00:00.000Z")),
            "an at with a space": broken(project(0, at="2026-12-18 10:00:00Z")),
            "an at with a lowercase z": broken(project(0, at="2026-12-18T10:00:00z")),
            "an at not zero-padded": broken(project(0, at="2026-12-8T10:00:00Z")),
            "an at on a day that isn't": broken(project(0, at="2026-02-30T10:00:00Z")),
            "an at at second 60": broken(project(0, at="2026-12-31T23:59:60Z")),
            "a non-string at": broken(project(0, at=1766052000)),
            "complete with no at": broken(drop(0, "at")),
            "clusters with no at": broken(lambda d: d["projects"][1].pop("at")),
            "clusters with an empty at": broken(project(1, at="")),
            "complete not a bool": broken(project(0, complete="true")),
            "complete as a number": broken(project(0, complete=1)),
            "no clusters list": broken(drop(2, "clusters")),
            "a null clusters list": broken(project(2, clusters=None)),
            "clusters not a list": broken(project(2, clusters={})),
            "a pair of three": broken(project(0, clusters=[["us-east1", "prod", "x"]])),
            "a pair of one": broken(project(0, clusters=[["us-east1"]])),
            "a null pair": broken(project(0, clusters=[None])),
            "a pair as an object": broken(project(0, clusters=[{"location": "us-east1", "name": "prod"}])),
            "a pair with a number": broken(project(0, clusters=[["us-east1", 5]])),
            "a pair with a bad location": broken(project(0, clusters=[["US-EAST1", "prod"]])),
            "a pair with a bad name": broken(project(0, clusters=[["us-east1", "prod_1"]])),
            "a cluster listed twice in a project": broken(project(0, clusters=[["us-east1", "prod"], ["us-east1", "prod"]])),
            "past the cluster cap": {
                "projects": [
                    {"project": "p", "at": AT, "complete": True, "clusters": [["l", f"c-{i}"] for i in range(600)]},
                    {"project": "q", "at": AT, "complete": True, "clusters": [["l", f"c-{i}"] for i in range(cluster_set.MAX_CLUSTERS - 600 + 1)]},
                ]
            },
            "excluded not a list": broken(project(0, excluded={})),
            "an excluded pair of three": broken(project(0, excluded=[["us-west1", "old", "x"]])),
            "an excluded pair of one": broken(project(0, excluded=[["us-west1"]])),
            "a null excluded pair": broken(project(0, excluded=[None])),
            "an excluded pair with a number": broken(project(0, excluded=[["us-west1", 5]])),
            "an excluded pair with a bad location": broken(project(0, excluded=[["us.west1", "old"]])),
            "an excluded pair with a bad name": broken(project(0, excluded=[["us-west1", "Old"]])),
            "an excluded pair with an empty name": broken(project(0, excluded=[["us-west1", ""]])),
            "a cluster excluded twice in a project": broken(project(0, excluded=[["us-west1", "old"], ["us-west1", "old"]])),
            "a cluster excluded and listed": broken(project(0, excluded=[["us-east1", "prod"]])),
            "excluded with no at": broken(project(2, excluded=[["us-west1", "old"]])),
            "past the excluded cap": {
                "projects": [
                    {"project": "p", "at": AT, "complete": True, "clusters": [], "excluded": [["l", f"c-{i}"] for i in range(600)]},
                    {"project": "q", "at": AT, "complete": True, "clusters": [], "excluded": [["l", f"c-{i}"] for i in range(cluster_set.MAX_EXCLUDED - 600 + 1)]},
                ]
            },
            "a string excludedNamed": broken(lambda d: d.update(excludedNamed="true")),
            "a numeric excludedNamed": broken(lambda d: d.update(excludedNamed=1)),
            "a list excludedNamed": broken(lambda d: d.update(excludedNamed=[])),
            "notCarried not a list": broken(lambda d: d.update(notCarried="team-z")),
            "a non-string notCarried": broken(lambda d: d.update(notCarried=[3])),
            "a bad notCarried name": broken(lambda d: d.update(notCarried=["Team-Z"])),
            "notCarried named twice": broken(lambda d: d.update(notCarried=["team-z", "team-z"])),
            "notCarried also listed": broken(lambda d: d.update(notCarried=["team-z", "team-b"])),
            "unknown not a bool": broken(lambda d: d.update(unknown="false")),
            "not JSON": "{\"projects\": [",
            "NaN, which isn't JSON": "{\"projects\": [], \"x\": NaN}",
            "trailing data": json.dumps(a_set()) + " []",
        }
        for name, content in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.load(content))

    def test_refuses_a_file_not_utf_8(self):
        # Go would read the byte as U+FFFD; refusing is the safe side, and the
        # worker writes the gateway's own (UTF-8) JSON.
        self.assertIsNone(self.load(b"{\"projects\": [], \"x\": \"\xff\"}"))

    def test_refuses_a_file_over_256_kib(self):
        doc = json.dumps({"projects": []})
        at_cap = doc + " " * (cluster_set.MAX_BYTES - len(doc))
        self.assertIsNotNone(self.load(at_cap))
        self.assertIsNone(self.load(at_cap + " "))

    def test_refuses_any_key_but_the_known_ones(self):
        # Go's json matches keys case-insensitively (Unicode folding, last
        # match wins), so a variant spelling would read differently there;
        # the gateway writes only the known keys, so refuse every other.
        def entry(i, key, value):
            doc = a_set()
            doc["projects"][i][key] = value
            return doc

        def top(key, value):
            doc = a_set()
            doc[key] = value
            return doc

        cases = {
            "Unknown": json.dumps(top("Unknown", True)),
            "the Kelvin-sign unknown": json.dumps(top("un\u212anown", True), ensure_ascii=False),
            "COMPLETE": json.dumps(entry(0, "COMPLETE", False)),
            "a second Clusters": json.dumps(entry(0, "Clusters", [["us-central1-a", "prod"]])),
            "notcarried": json.dumps(top("notcarried", ["team-a"])),
            "Excluded": json.dumps(entry(0, "Excluded", [["us-west1", "old"]])),
            "ExcludedNamed": json.dumps(top("ExcludedNamed", True)),
            "an unknown top-level field": json.dumps(top("extra", 1)),
            "an unknown entry field": json.dumps(entry(2, "note", "x")),
        }
        for name, content in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.load(content))

    def test_refuses_a_set_go_would_marshal_past_256_kib(self):
        # Go re-marshals the set and refuses it past the byte bound, writing
        # "complete":false on every entry that omitted it: bare entries fit the
        # raw cap here and not the canonical one.
        doc = {"projects": [{"project": f"p{i:05d}", "clusters": []} for i in range(7000)]}
        doc["projects"].append({"project": "zz-complete", "at": AT, "complete": True, "clusters": [["us-east1", "prod"]]})
        raw = json.dumps(doc, separators=(",", ":"))
        self.assertLess(len(raw), cluster_set.MAX_BYTES)
        for e in doc["projects"]:
            e.setdefault("complete", False)
        self.assertGreater(len(json.dumps(doc, separators=(",", ":"))), cluster_set.MAX_BYTES)
        self.assertIsNone(self.load(raw))

    def test_counts_excluded_in_go_s_marshalled_size(self):
        # Go re-marshals an entry's excluded pairs after its clusters: bare
        # entries plus one with excluded pairs fit the raw cap, and fit the
        # canonical one only if the excluded pairs are left uncounted.
        bare = [{"project": f"p{i:05d}-" + "a" * 56, "clusters": []} for i in range(2000)]
        pairs = [["l" * 63, f"c{i:04d}-" + "x" * 57] for i in range(430)]
        doc = {"projects": bare + [{"project": "zz", "at": AT, "complete": True, "clusters": [], "excluded": pairs}]}
        raw = json.dumps(doc, separators=(",", ":"))
        canonical = copy.deepcopy(doc)
        for e in canonical["projects"]:
            e.setdefault("complete", False)
        without = copy.deepcopy(canonical)
        del without["projects"][-1]["excluded"]
        self.assertLess(len(raw), cluster_set.MAX_BYTES)
        self.assertLess(len(json.dumps(without, separators=(",", ":"))), cluster_set.MAX_BYTES)
        self.assertGreater(len(json.dumps(canonical, separators=(",", ":"))), cluster_set.MAX_BYTES)
        self.assertIsNone(self.load(raw))

    def test_counts_the_excluded_named_marker_in_go_s_marshalled_size(self):
        # Go re-marshals `"excludedNamed":true,` with the rest: this set fits
        # the canonical cap only if the marker is left uncounted.
        bare = [{"project": f"p{i:05d}-" + "a" * 50, "clusters": []} for i in range(2544)]
        last = {"project": "zz" + "b" * 18, "at": AT, "complete": True, "clusters": []}
        doc = {"excludedNamed": True, "projects": bare + [last]}
        raw = json.dumps(doc, separators=(",", ":"))
        canonical = copy.deepcopy(doc)
        for e in canonical["projects"]:
            e.setdefault("complete", False)
        without = {"projects": canonical["projects"]}
        self.assertLess(len(raw), cluster_set.MAX_BYTES)
        self.assertLessEqual(len(json.dumps(without, separators=(",", ":"))), cluster_set.MAX_BYTES)
        self.assertGreater(len(json.dumps(canonical, separators=(",", ":"))), cluster_set.MAX_BYTES)
        self.assertIsNone(self.load(raw))
        self.assertIsNotNone(self.load(json.dumps({"projects": bare + [last]}, separators=(",", ":"))), "unmarked, it fits")

    def finishes_promptly(self, path):
        """load(path) as the env's own path, in a thread: (finished in 2s, result)."""
        out = []
        t = threading.Thread(target=lambda: out.append(cluster_set.load(path, environ={cluster_set.ENV_VAR: path})), daemon=True)
        t.start()
        t.join(2)
        if t.is_alive():  # unblock a reader stuck opening a FIFO
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            t.join(2)
            return False, out
        return True, out

    def test_refuses_a_fifo_promptly(self):
        fifo = str(self.dir / "set.fifo")
        os.mkfifo(fifo)
        finished, out = self.finishes_promptly(fifo)
        self.assertTrue(finished, "load blocked on a FIFO")
        self.assertEqual(out, [None])

    def test_refuses_a_fifo_holding_a_valid_set(self):
        fifo = str(self.dir / "full.fifo")
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        os.write(writer, json.dumps(a_set()).encode())
        finished, out = self.finishes_promptly(fifo)
        self.assertTrue(finished)
        self.assertEqual(out, [None], "only a regular file is read")

    def test_refuses_a_symlink(self):
        target = self.write(a_set())
        link = str(self.dir / "link.json")
        os.symlink(target, link)
        finished, out = self.finishes_promptly(link)
        self.assertTrue(finished)
        self.assertEqual(out, [None], "a symlink to a valid set")

    def test_refuses_non_ascii_digits_in_at(self):
        for at in ("２０２６-12-18T10:00:00Z", "٢٠٢٦-12-18T10:00:00Z", "2026-12-18T10:00:0٠Z"):
            with self.subTest(at=at):
                doc = a_set()
                doc["projects"][0]["at"] = at
                self.assertIsNone(self.load(json.dumps(doc, ensure_ascii=False)))

    def test_refuses_a_missing_or_unreadable_file(self):
        missing = str(self.dir / "absent.json")
        self.assertIsNone(cluster_set.load(missing, environ={cluster_set.ENV_VAR: missing}))
        directory = str(self.dir)
        self.assertIsNone(cluster_set.load(directory, environ={cluster_set.ENV_VAR: directory}))

    def test_ignores_a_path_that_isnt_the_env_vars(self):
        path = self.write(a_set())
        other = self.write(a_set())
        self.assertIsNotNone(cluster_set.load(path, environ={cluster_set.ENV_VAR: path}))
        self.assertIsNone(cluster_set.load(path, environ={}), "no env var: a typed path doesn't count")
        self.assertIsNone(cluster_set.load(path, environ={cluster_set.ENV_VAR: other}), "another file than the worker's")
        self.assertIsNone(cluster_set.load(path, environ={cluster_set.ENV_VAR: ""}))
        self.assertIsNone(cluster_set.load(None, environ={cluster_set.ENV_VAR: path}), "path unset")
        self.assertIsNone(cluster_set.load("", environ={cluster_set.ENV_VAR: ""}))

    def test_refuses_a_relative_path(self):
        self.write(a_set())
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        self.assertIsNone(cluster_set.load("set-1.json", environ={cluster_set.ENV_VAR: "set-1.json"}))
        self.assertIsNone(cluster_set.load("./set-1.json", environ={cluster_set.ENV_VAR: "./set-1.json"}))
        self.assertIsNotNone(cluster_set.load(str(self.dir / "set-1.json"), environ={cluster_set.ENV_VAR: str(self.dir / "set-1.json")}))

    def test_never_raises(self):
        for path in (None, "", 5, b"/x", object()):
            with self.subTest(path=path):
                self.assertIsNone(cluster_set.load(path, environ={cluster_set.ENV_VAR: path}))
        self.assertIsNone(cluster_set.load("x", environ=None))


class AddArgumentTest(unittest.TestCase):
    def test_adds_cluster_set_unset_by_default(self):
        parser = argparse.ArgumentParser()
        cluster_set.add_argument(parser)
        self.assertIsNone(parser.parse_args([]).cluster_set)
        self.assertEqual(parser.parse_args(["--cluster-set", "/w/set.json"]).cluster_set, "/w/set.json")


class StatusTest(ClusterSetTestCase):
    def test_complete_only_when_listed_complete(self):
        cs = self.loaded(a_set())
        self.assertEqual(
            cs.status("team-a"),
            cluster_set.ProjectStatus(True, frozenset({("us-central1-a", "prod"), ("us-east1", "prod")}), AT, ""),
        )

    def test_each_not_complete_case_with_its_reason(self):
        cs = self.loaded(a_set())
        cases = {
            "absent": ("team-q", cluster_set.REASON_NOT_LISTED),
            "not carried": ("team-z", cluster_set.REASON_NOT_CARRIED),
            "complete false": ("team-b", cluster_set.REASON_INCOMPLETE),
            "admitted with no listing": ("team-c", cluster_set.REASON_INCOMPLETE),
        }
        for name, (project, reason) in cases.items():
            with self.subTest(name):
                st = cs.status(project)
                self.assertFalse(st.complete)
                self.assertEqual(st.reason, reason)
        self.assertEqual(cs.status("team-b").clusters, frozenset({("europe-west1", "edge")}))
        self.assertEqual(cs.status("team-b").at, "2026-12-18T09:45:00Z")

    def test_an_unknown_set_completes_nothing(self):
        doc = a_set()
        doc["unknown"] = True
        cs = self.loaded(doc)
        for project in ("team-a", "team-b", "team-q", "team-z"):
            with self.subTest(project):
                st = cs.status(project)
                self.assertFalse(st.complete)
                self.assertEqual(st.reason, cluster_set.REASON_NO_SET)

    def test_stale_past_max_age(self):
        cs = self.loaded(a_set())
        st = cs.status("team-a", now=AT_TIME + timedelta(hours=2), max_age=timedelta(hours=1))
        self.assertFalse(st.complete)
        self.assertEqual(st.reason, cluster_set.REASON_STALE)
        self.assertEqual(st.at, AT)
        self.assertTrue(cs.status("team-a", now=AT_TIME + timedelta(days=30)).complete, "no max_age: no bound of its own")

    def test_the_max_age_edge(self):
        cs = self.loaded(a_set())
        max_age = timedelta(minutes=40)
        at_edge = cs.status("team-a", now=AT_TIME + max_age, max_age=max_age)
        self.assertTrue(at_edge.complete, "exactly max_age old is not older than it")
        past = cs.status("team-a", now=AT_TIME + max_age + timedelta(seconds=1), max_age=max_age)
        self.assertEqual((past.complete, past.reason), (False, cluster_set.REASON_STALE))
        self.assertEqual(
            cs.covers("team-a", [("us-central1-a", "prod"), ("us-east1", "prod")], now=AT_TIME + max_age + timedelta(seconds=1), max_age=max_age),
            (False, cluster_set.REASON_STALE),
        )
        self.assertEqual(
            cs.covers("team-a", [("us-central1-a", "prod"), ("us-east1", "prod")], now=AT_TIME + max_age, max_age=max_age),
            (True, ""),
        )

    def test_a_future_at_past_the_clock_skew_allowance_is_stale(self):
        cs = self.loaded(a_set())
        allowance = cluster_set.CLOCK_SKEW_ALLOWANCE
        self.assertEqual(allowance, timedelta(minutes=5))
        self.assertTrue(cs.status("team-a", now=AT_TIME - allowance).complete, "exactly the allowance ahead")
        past = cs.status("team-a", now=AT_TIME - allowance - timedelta(seconds=1))
        self.assertEqual((past.complete, past.reason), (False, cluster_set.REASON_STALE), "with no max_age")
        past = cs.status("team-a", now=AT_TIME - allowance - timedelta(seconds=1), max_age=timedelta(hours=1))
        self.assertEqual(past.reason, cluster_set.REASON_STALE)
        self.assertTrue(cs.status("team-a").complete, "no now: no future check")

    def test_an_overflowing_bound_is_no_bound(self):
        cs = self.loaded(a_set())
        self.assertTrue(cs.status("team-a", now=AT_TIME, max_age=timedelta.max).complete)
        self.assertTrue(cs.status("team-a", max_age=timedelta.max).complete)
        self.assertTrue(cs.status("team-a", now=datetime.max.replace(tzinfo=timezone.utc)).complete)
        long_ago = datetime.min.replace(tzinfo=timezone.utc) + timedelta(days=1)
        self.assertEqual(cs.status("team-a", now=long_ago, max_age=timedelta.max).reason, cluster_set.REASON_STALE, "at is in its future")

    def test_a_naive_now_is_a_caller_bug(self):
        cs = self.loaded(a_set())
        naive = datetime(2026, 12, 18, 10, 40, 1)
        with self.assertRaises(TypeError):
            cs.status("team-a", now=naive, max_age=timedelta(minutes=40))
        with self.assertRaises(TypeError):
            cs.covers("team-a", [], now=naive, max_age=timedelta(minutes=40))
        with self.assertRaises(TypeError, msg="even with no max_age to compare it to"):
            cs.status("team-a", now=naive)
        for doc, projects in ((a_set(), ["team-a"]), (dict(a_set(), unknown=True), ["team-a"]), (a_set(), [])):
            with self.subTest(projects=projects, unknown=doc.get("unknown")), self.assertRaises(TypeError):
                self.loaded(doc).covers_all({}, projects=projects, now=naive, max_age=timedelta(minutes=40))


class CoversTest(ClusterSetTestCase):
    def test_a_complete_project_fully_collected(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.covers("team-a", [("us-east1", "prod"), ("us-central1-a", "prod")]), (True, ""))
        self.assertEqual(cs.covers("team-a", (c for c in [["us-east1", "prod"], ["us-central1-a", "prod"]])), (True, ""))

    def test_one_listed_cluster_not_collected(self):
        cs = self.loaded(a_set())
        ok, why = cs.covers("team-a", [("us-east1", "prod")])
        self.assertFalse(ok)
        self.assertTrue(why.startswith(cluster_set.REASON_NOT_DELEGATED), why)
        self.assertIn("1 of 2", why)
        self.assertEqual(cs.covers("team-a", [])[1], cluster_set.REASON_NOT_DELEGATED + " (2 of 2 missing)")

    def test_a_complete_project_of_no_clusters_is_covered_by_nothing(self):
        # By design: a complete listing of no clusters needs no record.
        doc = a_set()
        doc["projects"].append({"project": "team-e", "at": AT, "complete": True, "clusters": []})
        self.assertEqual(self.loaded(doc).covers("team-e", []), (True, ""))

    def test_collected_takes_only_pairs_of_strings(self):
        cs = self.loaded(a_set())
        for bad in (["us-east1"], ["ab"], [None], [("us-east1", "prod", "x")], [("us-east1", 1)], [b"ab"], "us", None, [{"us-east1", "prod"}]):
            with self.subTest(collected=bad):
                with self.assertRaises(TypeError):
                    cs.covers("team-a", bad)
                with self.assertRaises(TypeError, msg="even for a project that isn't complete"):
                    cs.covers("team-b", bad)
                with self.assertRaises(TypeError):
                    cs.covers_all({"team-a": bad}, projects=["team-a"])
        self.assertEqual(cs.covers("team-a", [["us-east1", "prod"], ("us-central1-a", "prod")]), (True, ""), "lists and tuples")

    def test_extra_collected_clusters_are_allowed(self):
        cs = self.loaded(a_set())
        collected = [("us-east1", "prod"), ("us-central1-a", "prod"), ("us-west1", "new-since-listing")]
        self.assertEqual(cs.covers("team-a", collected), (True, ""))

    def test_an_absent_project_is_not_listed_and_never_raises(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.covers("team-q", [("us-east1", "prod")]), (False, cluster_set.REASON_NOT_LISTED))

    def test_a_not_complete_project_gives_its_reason(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.covers("team-b", [("europe-west1", "edge")]), (False, cluster_set.REASON_INCOMPLETE))
        self.assertEqual(cs.covers("team-z", []), (False, cluster_set.REASON_NOT_CARRIED))

    def test_an_unknown_set_covers_nothing(self):
        doc = a_set()
        doc["unknown"] = True
        cs = self.loaded(doc)
        self.assertEqual(cs.covers("team-a", [("us-east1", "prod"), ("us-central1-a", "prod")]), (False, cluster_set.REASON_NO_SET))


def a_carried_set():
    """a_set with every project carried: what a fleet-wide check can judge over."""
    doc = a_set()
    del doc["notCarried"]
    return doc


class CoversAllTest(ClusterSetTestCase):
    def test_true_only_when_every_project_is_covered(self):
        doc = a_carried_set()
        doc["projects"][1]["complete"] = True
        cs = self.loaded(doc)
        collected = {"team-a": [("us-east1", "prod"), ("us-central1-a", "prod")], "team-b": [("europe-west1", "edge")]}
        self.assertEqual(cs.covers_all(collected, projects=["team-b", "team-a"]), (True, ""))

    def test_names_the_first_failing_project_in_sorted_order(self):
        cs = self.loaded(a_carried_set())
        collected = {"team-a": [("us-east1", "prod"), ("us-central1-a", "prod")]}
        self.assertEqual(
            cs.covers_all(collected, projects=["team-q", "team-b", "team-a"]),
            (False, f"team-b: {cluster_set.REASON_INCOMPLETE}"),
        )
        self.assertEqual(
            cs.covers_all({}, projects=["team-c", "team-a"]),
            (False, f"team-a: {cluster_set.REASON_NOT_DELEGATED} (2 of 2 missing)"),
            "a project missing from the mapping has nothing collected",
        )

    def test_an_unknown_set_covers_no_fleet(self):
        doc = a_carried_set()
        doc["unknown"] = True
        self.assertEqual(self.loaded(doc).covers_all({}, projects=[]), (False, cluster_set.REASON_NO_SET))

    def test_no_projects_is_no_fleet_to_judge(self):
        cs = self.loaded(a_carried_set())
        self.assertEqual(cs.covers_all({}, projects=[]), (False, cluster_set.REASON_NO_PROJECTS))

    def test_a_project_left_out_of_the_set_fails_the_fleet(self):
        doc = a_carried_set()
        doc["projects"][1]["complete"] = True
        doc["notCarried"] = ["team-z", "team-y"]
        collected = {"team-a": [("us-east1", "prod"), ("us-central1-a", "prod")], "team-b": [("europe-west1", "edge")]}
        self.assertEqual(
            self.loaded(doc).covers_all(collected, projects=["team-a", "team-b"]),
            (False, f"team-y: {cluster_set.REASON_NOT_CARRIED}"),
        )

    def test_passes_max_age_through(self):
        cs = self.loaded(a_carried_set())
        collected = {"team-a": [("us-east1", "prod"), ("us-central1-a", "prod")]}
        self.assertEqual(
            cs.covers_all(collected, projects=["team-a"], now=AT_TIME + timedelta(hours=1), max_age=timedelta(minutes=40)),
            (False, f"team-a: {cluster_set.REASON_STALE}"),
        )


def an_excluding_set():
    """a_carried_set with team-a complete and two of its clusters excluded,
    as the gateway writes them."""
    doc = a_carried_set()
    doc["projects"][0]["excluded"] = [["us-west1", "old"], ["asia-east1", "old"]]
    return doc


TEAM_A = [("us-east1", "prod"), ("us-central1-a", "prod")]
TEAM_A_EXCLUDED = cluster_set.REASON_EXCLUDED.format(cluster="asia-east1/old")


class ExcludedTest(ClusterSetTestCase):
    """A project whose clusters exclude.clusters dropped is complete only to a
    caller that says excluded clusters are fine (excluded_ok=True), as a
    sweep that drops them too is; any other caller is refused, with the
    smallest excluded cluster named."""

    def test_status_refuses_by_default_and_names_the_smallest_excluded_cluster(self):
        cs = self.loaded(an_excluding_set())
        st = cs.status("team-a")
        self.assertEqual((st.complete, st.reason), (False, TEAM_A_EXCLUDED))
        self.assertEqual(TEAM_A_EXCLUDED, "asia-east1/old is excluded from the scope, so this project's clusters aren't all here")
        self.assertEqual(st.excluded, frozenset({("us-west1", "old"), ("asia-east1", "old")}))
        self.assertEqual(st.clusters, frozenset(TEAM_A))
        ok = cs.status("team-a", excluded_ok=True)
        self.assertEqual((ok.complete, ok.reason, ok.excluded), (True, "", st.excluded))

    def test_a_set_naming_no_excluded_pairs_has_none(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.status("team-a").excluded, frozenset())
        self.assertEqual(cs.covers("team-a", TEAM_A), (True, ""))

    def test_a_project_that_isnt_otherwise_complete_keeps_its_reason(self):
        doc = an_excluding_set()
        doc["projects"][0]["complete"] = False
        cs = self.loaded(doc)
        self.assertEqual(cs.status("team-a").reason, cluster_set.REASON_INCOMPLETE)
        self.assertEqual(cs.status("team-a", now=AT_TIME + timedelta(hours=2), max_age=timedelta(hours=1)).reason, cluster_set.REASON_INCOMPLETE)

    def test_covers(self):
        cs = self.loaded(an_excluding_set())
        self.assertEqual(cs.covers("team-a", TEAM_A), (False, TEAM_A_EXCLUDED))
        self.assertEqual(cs.covers("team-a", TEAM_A, excluded_ok=True), (True, ""))
        self.assertEqual(cs.covers("team-a", TEAM_A[:1], excluded_ok=True), (False, f"{cluster_set.REASON_NOT_DELEGATED} (1 of 2 missing)"))

    def test_covers_all(self):
        doc = an_excluding_set()
        doc["projects"][1]["complete"] = True
        cs = self.loaded(doc)
        collected = {"team-a": TEAM_A, "team-b": [("europe-west1", "edge")]}
        self.assertEqual(cs.covers_all(collected, projects=["team-a", "team-b"]), (False, f"team-a: {TEAM_A_EXCLUDED}"))
        self.assertEqual(cs.covers_all(collected, projects=["team-a", "team-b"], excluded_ok=True), (True, ""))

    def test_locations_named_and_judgeable(self):
        cs = self.loaded(an_excluding_set())
        self.assertEqual(cs.locations_named("team-a", "prod"), frozenset())
        self.assertEqual(cs.locations_named("team-a", "prod", excluded_ok=True), frozenset({"us-central1-a", "us-east1"}))
        self.assertIs(cs.judgeable("team-a", "2026-12-18T09:00:00Z"), False)
        self.assertIs(cs.judgeable("team-a", "2026-12-18T09:00:00Z", excluded_ok=True), True)


def unmarked(doc):
    """doc without the excludedNamed marker: a set an older gateway wrote, or
    an older worker re-marshalled, dropping any excluded pairs it carried."""
    doc = copy.deepcopy(doc)
    del doc["excludedNamed"]
    return doc


class ExclusionsUnknownTest(ClusterSetTestCase):
    """A set without excludedNamed can't say which clusters the scope
    excludes: every completeness decision refuses it with
    REASON_EXCLUSIONS_UNKNOWN unless the caller passes excluded_ok=True."""

    def test_the_reason_text(self):
        self.assertEqual(
            cluster_set.REASON_EXCLUSIONS_UNKNOWN,
            "the cluster set doesn't say which of this project's clusters the scope excludes (an older gateway or worker wrote it)",
        )

    def test_every_decision_refuses_an_unmarked_set(self):
        cs = self.loaded(unmarked(a_carried_set()))
        why = cluster_set.REASON_EXCLUSIONS_UNKNOWN
        st = cs.status("team-a")
        self.assertEqual((st.complete, st.reason, st.clusters), (False, why, frozenset(TEAM_A)))
        self.assertEqual(cs.covers("team-a", TEAM_A), (False, why))
        doc = unmarked(a_carried_set())
        doc["projects"][1]["complete"] = True
        collected = {"team-a": TEAM_A, "team-b": [("europe-west1", "edge")]}
        self.assertEqual(self.loaded(doc).covers_all(collected, projects=["team-a", "team-b"]), (False, f"team-a: {why}"))
        self.assertEqual(cs.locations_named("team-a", "prod"), frozenset())
        self.assertIs(cs.judgeable("team-a", "2026-12-18T09:00:00Z"), False)

    def test_excluded_ok_takes_an_unmarked_set(self):
        cs = self.loaded(unmarked(a_carried_set()))
        self.assertEqual(cs.status("team-a", excluded_ok=True), cluster_set.ProjectStatus(True, frozenset(TEAM_A), AT, ""))
        self.assertEqual(cs.covers("team-a", TEAM_A, excluded_ok=True), (True, ""))
        doc = unmarked(a_carried_set())
        doc["projects"][1]["complete"] = True
        collected = {"team-a": TEAM_A, "team-b": [("europe-west1", "edge")]}
        self.assertEqual(self.loaded(doc).covers_all(collected, projects=["team-a", "team-b"], excluded_ok=True), (True, ""))
        self.assertEqual(cs.locations_named("team-a", "prod", excluded_ok=True), frozenset({"us-central1-a", "us-east1"}))
        self.assertIs(cs.judgeable("team-a", "2026-12-18T09:00:00Z", excluded_ok=True), True)

    def test_a_marked_set_with_no_excluded_pairs_is_complete(self):
        cs = self.loaded(a_carried_set())
        self.assertEqual(cs.status("team-a"), cluster_set.ProjectStatus(True, frozenset(TEAM_A), AT, ""))
        self.assertEqual(cs.covers("team-a", TEAM_A), (True, ""))
        self.assertIs(cs.judgeable("team-a", "2026-12-18T09:00:00Z"), True)

    def test_excluded_named_reads_the_marker(self):
        self.assertIs(self.loaded(a_set()).excluded_named, True)
        self.assertIs(self.loaded(unmarked(a_set())).excluded_named, False)
        with self.assertRaises(AttributeError):
            self.loaded(a_set()).excluded_named = False

    def test_a_marker_false_is_no_marker(self):
        doc = a_carried_set()
        doc["excludedNamed"] = False
        self.assertEqual(self.loaded(doc).status("team-a").reason, cluster_set.REASON_EXCLUSIONS_UNKNOWN)

    def test_a_project_that_isnt_otherwise_complete_keeps_its_reason(self):
        cs = self.loaded(unmarked(a_set()))
        self.assertEqual(cs.status("team-b").reason, cluster_set.REASON_INCOMPLETE)
        self.assertEqual(cs.status("team-z").reason, cluster_set.REASON_NOT_CARRIED)
        self.assertEqual(cs.status("team-q").reason, cluster_set.REASON_NOT_LISTED)


class ProjectsTest(ClusterSetTestCase):
    def test_every_listed_and_not_carried_project(self):
        """Complete or not, with clusters or none, and notCarried too: every
        project the set names."""
        cs = self.loaded(a_set())
        self.assertEqual(cs.projects, frozenset({"team-a", "team-b", "team-c", "team-z"}))
        self.assertIsInstance(cs.projects, frozenset)

    def test_an_empty_set_names_none(self):
        self.assertEqual(self.loaded({"projects": []}).projects, frozenset())

    def test_an_unknown_set_still_names_its_projects(self):
        doc = a_set()
        doc["unknown"] = True
        self.assertEqual(self.loaded(doc).projects, frozenset({"team-a", "team-b", "team-c", "team-z"}))

    def test_read_only(self):
        cs = self.loaded(a_set())
        with self.assertRaises(AttributeError):
            cs.projects = frozenset()


class LocationsNamedTest(ClusterSetTestCase):
    def test_two_listed_clusters_of_one_name(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.locations_named("team-a", "prod"), frozenset({"us-central1-a", "us-east1"}))
        self.assertEqual(cs.locations_named("team-a", "edge"), frozenset())

    def test_one_listed_cluster_of_a_name(self):
        path = str(SHARED_FIXTURE)
        cs = cluster_set.load(path, environ={cluster_set.ENV_VAR: path})
        self.assertEqual(cs.locations_named("web-frontend", "canary"), frozenset({"us-east1-b"}))
        self.assertEqual(cs.locations_named("web-frontend", "web"), frozenset({"asia-east1", "us-central1"}))

    def test_empty_unless_the_project_is_complete(self):
        cs = self.loaded(a_set())
        self.assertEqual(cs.locations_named("team-b", "edge"), frozenset(), "an incomplete list attributes nothing")
        self.assertEqual(cs.locations_named("team-q", "prod"), frozenset())
        doc = a_set()
        doc["unknown"] = True
        self.assertEqual(self.loaded(doc).locations_named("team-a", "prod"), frozenset())


class JudgeableTest(ClusterSetTestCase):
    def test_the_creation_time_rule(self):
        cs = self.loaded(a_set())  # team-a's at is 2026-12-18T10:00:00Z
        cases = {
            "Z, before": ("2026-12-18T09:59:59Z", True),
            "Z, equal": ("2026-12-18T10:00:00Z", False),
            "Z, after": ("2026-12-18T10:00:01Z", False),
            "lowercase t and z": ("2026-12-18t09:59:59z", True),
            "fractions, before": ("2026-12-18T09:59:59.999999999Z", True),
            "fractions, just after": ("2026-12-18T10:00:00.000000001Z", False),
            "fractions, equal": ("2026-12-18T10:00:00.000Z", False),
            "GCE's offset, before": ("2026-12-18T01:59:59.123-08:00", True),
            "an offset, equal": ("2026-12-18T02:00:00-08:00", False),
            "an offset, after": ("2026-12-18T02:00:00.001-08:00", False),
            "a positive offset, before": ("2026-12-18T15:29:59+05:30", True),
            "a previous day": ("2026-12-17T23:00:00Z", True),
        }
        for name, (created, want) in cases.items():
            with self.subTest(name):
                self.assertIs(cs.judgeable("team-a", created), want)

    def test_unparsable_is_never_judgeable(self):
        cs = self.loaded(a_set())
        for created in ("", "yesterday", "2026-12-18T09:59:59", "2026-12-18 09:59:59Z", "2026-12-18T09:59:59+0800",
                        "2026-12-18T9:59:59Z", "2026-02-30T09:59:59Z", "2026-12-18T09:59:59.Z", "1766052000", None, 1766052000):
            with self.subTest(created=created):
                self.assertIs(cs.judgeable("team-a", created), False)

    def test_an_out_of_range_offset_is_unparsable(self):
        cs = self.loaded(a_set())
        for created in ("2026-12-18T09:59:59+00:60", "2026-12-18T09:59:59+00:99", "2026-12-18T03:00:00-05:75",
                        "2026-12-18T09:59:59+24:00", "2026-12-18T09:59:59-23:60"):
            with self.subTest(created=created):
                self.assertIs(cs.judgeable("team-a", created), False)
        self.assertIs(cs.judgeable("team-a", "2026-12-18T08:59:59-00:59"), True, "the edge of the range still parses")
        self.assertIs(cs.judgeable("team-a", "2026-12-19T09:29:59+23:59"), True, "the edge of the range still parses")

    def test_non_ascii_digits_are_unparsable(self):
        cs = self.loaded(a_set())
        for created in ("２０２６-12-18T09:59:59Z", "٢٠٢٦-12-18T09:59:59Z", "2026-12-18T09:59:59.٥Z", "2026-12-18T01:59:59-0٨:00"):
            with self.subTest(created=created):
                self.assertIs(cs.judgeable("team-a", created), False)

    def test_needs_a_known_set_and_a_complete_project(self):
        cs = self.loaded(a_set())
        self.assertIs(cs.judgeable("team-b", "2020-01-01T00:00:00Z"), False, "incomplete, with an at")
        doc = a_set()
        doc["unknown"] = True
        self.assertIs(self.loaded(doc).judgeable("team-a", "2020-01-01T00:00:00Z"), False, "an unknown set")

    def test_a_future_at_past_the_allowance_is_not_judgeable(self):
        cs = self.loaded(a_set())
        allowance = cluster_set.CLOCK_SKEW_ALLOWANCE
        before = "2026-12-18T09:00:00Z"
        self.assertIs(cs.judgeable("team-a", before, now=AT_TIME - allowance), True, "exactly the allowance ahead")
        self.assertIs(cs.judgeable("team-a", before, now=AT_TIME - allowance - timedelta(seconds=1)), False)
        self.assertIs(cs.judgeable("team-a", before), True, "no now: no future check")

    def test_needs_the_projects_at(self):
        cs = self.loaded(a_set())
        self.assertIs(cs.judgeable("team-q", "2020-01-01T00:00:00Z"), False, "absent")
        self.assertIs(cs.judgeable("team-c", "2020-01-01T00:00:00Z"), False, "listed with no at")
        self.assertIs(cs.judgeable("team-z", "2020-01-01T00:00:00Z"), False, "not carried")


if __name__ == "__main__":
    unittest.main()
