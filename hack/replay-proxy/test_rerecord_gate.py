"""The re-record gate: when main's prompts moved since the newest recording, and nothing else, it triggers."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

import rerecord_gate as G
import spool

CACHE = "replay-cache-bucket"
SHADOW = "replay-shadow-bucket"
BUILD = "2132700000000000000"
CASES = ("probe-a", "probe-b")
# 2026-12-15 12:00 UTC: outside the skip window.
NOON = 1_797_336_000.0
HOUR = 3600
VERSION = "f246cb61aa625224"
OTHER_VERSION = "0123456789abcdef"
FRONT = "1" * 64 + "-" + "2" * 16
PLATFORM = "3" * 64 + "-" + "4" * 16
NEW_PLATFORM = "5" * 64 + "-" + "6" * 16
NEW_FRONT = "7" * 64 + "-" + "8" * 16
CLUSTER_ROOT = "9" * 64 + "-" + "a" * 16
NEXT_GITHUB = {"name": "ci-kube-agents-eval-nightly", "mode": "next", "forge": "github", "commit": "c" * 40}
RERECORD_JOB = dict(NEXT_GITHUB, name="ci-kube-agents-replay-rerecord", commit="d" * 40)
MODEL = "gemini/gemini-4-argon"
OTHER_MODEL = "gemini/gemini-4-flash"
# The largest segment the collector writes: closed once it reaches its size, so a line past it at most.
COLLECTOR_SEGMENT_MAX = spool.SEGMENT_MAX_BYTES + G.MAX_LINE_CHARS


def snowflake(epoch):
    """A Prow build id that dates a job's start at `epoch`."""
    return str((int(epoch * 1000) - G.PROW_BUILD_ID_EPOCH_MS) << G.PROW_BUILD_ID_TIME_SHIFT)


def day(epoch):
    return time.strftime("%Y-%m-%d", time.gmtime(epoch))


class FakeBuckets:
    """The gcloud storage calls the gate makes, over a directory per bucket; each object has a creation time."""

    def __init__(self, root):
        self.root = root
        self.created = {}
        self.fail = {}
        self.calls = []
        # Each call's stdin, by kind: what a `cp -I` was asked to copy.
        self.inputs = []

    def put(self, bucket, key, content, created=NOON):
        path = os.path.join(self.root, bucket, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(content)
        self.created[(bucket, key)] = created

    def keys(self, bucket):
        return sorted(k for b, k in self.created if b == bucket)

    def _split(self, url):
        bucket, _, key = url[len("gs://"):].partition("/")
        return bucket, key

    def __call__(self, kind, cmd, timeout, input=None, env=None):
        self.calls.append((kind, list(cmd)))
        self.inputs.append((kind, (input or b"").decode()))
        if kind in self.fail:
            status = self.fail[kind]
            return None if status is None else subprocess.CompletedProcess(cmd, 1, b"", status.encode())
        args = cmd[2:]
        if args[0] == "ls":
            long = args[1] == "-l"
            bucket, prefix = self._split(args[-1])
            recursive = prefix.endswith("**")
            prefix = prefix.rstrip("*")
            lines = []
            children = set()
            for key in self.keys(bucket):
                if not key.startswith(prefix):
                    continue
                rest = key[len(prefix):]
                if not recursive and "/" in rest:
                    children.add(f"gs://{bucket}/{prefix}{rest.split('/', 1)[0]}/")
                    continue
                size = os.path.getsize(os.path.join(self.root, bucket, key))
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.created[(bucket, key)]))
                lines.append(f"{size:>10}  {stamp}  gs://{bucket}/{key}" if long else f"gs://{bucket}/{key}")
            lines += sorted(children) if not long else []
            if not lines:
                return subprocess.CompletedProcess(cmd, 1, b"", b"One or more URLs matched no objects.")
            if long:
                lines.append(f"TOTAL: {len(lines)} objects")
            return subprocess.CompletedProcess(cmd, 0, ("\n".join(lines) + "\n").encode(), b"")
        if args[0] == "cp" and "-I" in args:
            dest = args[-1]
            os.makedirs(dest, exist_ok=True)
            for url in filter(None, input.decode().split("\n")):
                bucket, key = self._split(url)
                src = os.path.join(self.root, bucket, key)
                if os.path.exists(src):
                    shutil.copyfile(src, os.path.join(dest, os.path.basename(key)))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if args[0] == "cp" and args[1:3] == ["--no-clobber", "-"]:
            bucket, key = self._split(args[3])
            if (bucket, key) not in self.created:
                self.put(bucket, key, input.decode(), created=self.now)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        raise AssertionError(cmd)


class GateTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.buckets = FakeBuckets(root)
        self.now = NOON
        self.buckets.now = NOON

    def gate(self, **overrides):
        settings = dict(cache_bucket=CACHE, shadow_bucket=SHADOW, cases=CASES, build=BUILD, run=self.buckets,
                        clock=lambda: self.now)
        settings.update(overrides)
        return G.Gate(**settings)

    def decide(self, switch="true", **overrides):
        self.buckets.now = self.now
        return self.gate(**overrides).decide(switch)

    def record(self, build, ms, created, roots, runs=(("probe-a", 1, "pass"),), job=NEXT_GITHUB, version=VERSION,
               recording_model=MODEL):
        body = {"build": build, "objects": {}, "runs": [{"case": c, "rep": r, "outcome": o} for c, r, o in runs],
                "job": job, "root_counts": {version: roots} if roots is not None else None}
        if roots is None:
            del body["root_counts"]
        self.buckets.put(CACHE, f"replay-cache/builds/{build}/publish-{ms}.json", json.dumps(body), created)
        if recording_model:
            self.recording_lines(build, created, recording_model)

    def recording_lines(self, build, created, model, day_of=None):
        """The recording's own trusted lines, under nightly/ on the day its collector started."""
        line = json.dumps({"event": "replay_shadow_request", "mode": "record", "litellm_model_name": model})
        self.buckets.put(SHADOW, f"replay-shadow/nightly/{day(created if day_of is None else day_of)}/{build}/logs/"
                                 f"p-1-000001.jsonl", (line + "\n") * 3, created)

    def nightly(self, created=NOON - 11 * HOUR, roots=None, build="2100"):
        """A trusted night that graded a listed case and counted the front door's and the platform's roots."""
        self.record(build, 1, created, roots or {FRONT: 60, PLATFORM: 80})

    def presubmit(self, started, pr, lines, build=None, pod="inference-replay-shadow-abc", seq=1, start_ms=1000,
                  tag="run-1/probe-a/1", mode="replay", model=MODEL):
        """A presubmit build's segment: `lines` are (agent profile, root, count), each tagged `tag`."""
        build = build or snowflake(started)
        out = []
        for agent, root, count in lines:
            settings, _, first = root.partition("-")
            for _ in range(count):
                out.append(json.dumps({"event": "replay_shadow_request", "eval_agent": f"{agent};card",
                                       "mode": mode, "litellm_model_name": model,
                                       **({"eval_run": tag} if tag is not None else {}),
                                       "diag_settings_hash": settings, "diag_message_hashes": [first, "f" * 16],
                                       "job": {"kind": "presubmit", "build": build, "pr": str(pr),
                                               "project": "p"}}))
        key = f"replay-shadow/presubmit/{day(started)}/{build}/logs/{pod}-{start_ms}-{seq:06d}.jsonl"
        self.buckets.put(SHADOW, key, "\n".join(out) + "\n", started + 1800)
        return build

    def claim(self, build, created):
        self.buckets.put(CACHE, f"rerecord-claims/{build}.json", "{}", created)

    def claims(self):
        return [k for k in self.buckets.keys(CACHE) if k.startswith("rerecord-claims/")]

    # ─── The order of the checks ─────────────────────────────────────────────

    def test_anything_but_true_in_the_switch_stops_it_before_any_read(self):
        for switch in ("", "false", "TRUE", "1"):
            with self.subTest(switch=switch):
                status, summary = self.decide(switch)
                self.assertEqual((status, summary["trigger"], summary["reason"]), (0, False, G.SWITCHED_OFF))
        self.assertEqual(self.buckets.calls, [])

    def test_the_skip_window_is_two_hours_before_the_nightly_and_none_after(self):
        midnight = NOON - 12 * HOUR
        for offset, skipped in ((-2 * HOUR - 1, False), (-2 * HOUR, True), (-1, True), (0, False),
                                (1, False), (2 * HOUR, False), (12 * HOUR, False)):
            with self.subTest(hours=offset / HOUR):
                self.assertEqual(G.in_skip_window(midnight + offset), skipped)

    def test_inside_the_skip_window_it_stops_before_any_read(self):
        self.now = NOON + 10 * HOUR
        status, summary = self.decide()
        self.assertEqual((status, summary["reason"]), (0, G.SKIP_WINDOW))
        self.assertEqual(self.buckets.calls, [])

    def test_four_claims_in_a_day_stop_it_and_an_older_one_does_not_count(self):
        for i in range(G.CAP):
            self.claim(f"{i}", NOON - (i + 1) * HOUR)
        status, summary = self.decide()
        self.assertEqual((status, summary["reason"], summary["claims_in_window"]), (0, G.CAP_REACHED, G.CAP))
        self.assertFalse(any(kind == "list_records" for kind, _ in self.buckets.calls), "no record is read")
        self.setUp()
        for i in range(G.CAP):
            self.claim(f"{i}", NOON - 25 * HOUR if i == 0 else NOON - i * HOUR)
        self.assertEqual(self.decide()[1]["reason"], G.NO_RECORD)

    def test_an_empty_case_list_records_nothing(self):
        self.assertEqual(self.decide(cases=())[1]["reason"], G.NO_CASES)

    # ─── The recordings ──────────────────────────────────────────────────────

    def test_with_no_trusted_recording_of_a_listed_case_there_is_nothing_to_compare_with(self):
        cases = {
            "no record": lambda: None,
            "another mode": lambda: self.record("1", 1, NOON - HOUR, {FRONT: 1}, job=dict(NEXT_GITHUB, mode="today")),
            "another forge": lambda: self.record("1", 1, NOON - HOUR, {FRONT: 1},
                                                 job=dict(NEXT_GITHUB, forge="gitlab")),
            "no job": lambda: self.record("1", 1, NOON - HOUR, {FRONT: 1}, job=None),
            "graded nothing": lambda: self.record("1", 1, NOON - HOUR, {FRONT: 1}, runs=()),
            "another case": lambda: self.record("1", 1, NOON - HOUR, {FRONT: 1}, runs=(("other", 1, "pass"),)),
            "out of the window": lambda: self.record("1", 1, NOON - 31 * HOUR, {FRONT: 1}),
        }
        for name, plant in cases.items():
            with self.subTest(name):
                self.setUp()
                plant()
                self.presubmit(NOON - HOUR, 1, [("platform", NEW_PLATFORM, 5)])
                self.presubmit(NOON - HOUR + 60, 2, [("platform", NEW_PLATFORM, 5)])
                status, summary = self.decide()
                self.assertEqual((status, summary["trigger"], summary["reason"]), (0, False, G.NO_RECORD))

    def test_the_newest_recording_is_the_build_whose_first_record_is_newest(self):
        # The newest is the build whose first record is newest, whatever the build ids or newest records say.
        self.nightly(created=NOON - 11 * HOUR, build="2100")
        self.record("2100", 2, NOON - HOUR, {FRONT: 60, PLATFORM: 80})
        self.record("2000", 1, NOON - 3 * HOUR, {NEW_PLATFORM: 9}, job=RERECORD_JOB)
        self.record("2000", 2, NOON - 2 * HOUR, {NEW_PLATFORM: 9, FRONT: 3}, job=RERECORD_JOB)
        status, summary = self.decide()
        self.assertEqual((summary["newest_record_build"], summary["newest_record_commit"],
                          summary["newest_record_started"]), ("2000", "d" * 40, G.iso(NOON - 3 * HOUR)))
        self.assertEqual((summary["record_builds"], summary["record_roots"]), (2, 3))

    def test_roots_come_from_every_kept_builds_newest_record_at_every_version(self):
        self.nightly(build="2100", roots={FRONT: 60})
        self.record("2101", 1, NOON - 10 * HOUR, {PLATFORM: 5}, version=OTHER_VERSION)
        self.record("2102", 1, NOON - 10 * HOUR, {NEW_PLATFORM: 5}, runs=(("other", 1, "pass"),))
        recordings = self.gate().recordings()
        self.assertEqual(recordings.roots, {FRONT, PLATFORM}, "a build of no listed case is not fetched")
        self.assertEqual(sorted(recordings.builds), ["2100", "2101"])

    def test_a_root_counted_zero_times_is_not_recorded(self):
        self.nightly(roots={FRONT: 60, PLATFORM: 0})
        self.assertEqual(self.gate().recordings().roots, {FRONT})

    def test_a_record_out_of_shape_is_an_error_not_a_trigger(self):
        self.buckets.put(CACHE, "replay-cache/builds/2100/publish-1.json",
                         json.dumps({"runs": [{"case": "probe-a"}], "job": NEXT_GITHUB, "root_counts": {VERSION: {"x": 1}}}),
                         NOON - HOUR)
        status, summary = self.decide()
        self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, G.REFUSED))

    # ─── The evidence ────────────────────────────────────────────────────────

    def two_prs(self, root=NEW_PLATFORM, agent="platform", count=5, start=NOON - 2 * HOUR):
        self.presubmit(start, 101, [(agent, root, count), ("default", FRONT, 5)])
        self.presubmit(start + 60, 102, [(agent, root, count), ("default", FRONT, 5)])

    def test_a_platform_root_two_pull_requests_show_triggers_and_claims(self):
        self.nightly()
        self.two_prs()
        status, summary = self.decide()
        self.assertEqual((status, summary["trigger"], summary["reason"], summary["agent"], summary["root"]),
                         (0, True, G.NEW_ROOT, "platform", NEW_PLATFORM[:G.ROOT_SHOWN_CHARS]))
        self.assertEqual(self.claims(), [f"rerecord-claims/{BUILD}.json"])
        write = [cmd for kind, cmd in self.buckets.calls if kind == "write_claim"]
        self.assertEqual(write, [["gcloud", "storage", "cp", "--no-clobber", "-",
                                  f"gs://{CACHE}/rerecord-claims/{BUILD}.json"]])

    def test_a_front_door_root_triggers_too(self):
        self.nightly()
        self.two_prs(root=NEW_FRONT, agent="default")
        self.assertEqual(self.decide()[1]["agent"], "default")

    def test_a_dry_run_says_it_would_trigger_and_writes_no_claim(self):
        self.nightly()
        self.two_prs()
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["trigger"], summary["dry_run"]), (0, True, True))
        self.assertEqual(self.claims(), [])

    def test_roots_the_recordings_have_are_no_evidence(self):
        self.nightly()
        self.two_prs(root=PLATFORM)
        status, summary = self.decide()
        self.assertEqual((status, summary["reason"], summary["absent_roots"]), (0, G.NO_EVIDENCE, []))
        self.assertEqual(summary["presubmit_builds_read"], 2)

    def test_one_pull_requests_runs_are_its_own_change_however_many(self):
        self.nightly()
        for i in range(3):
            self.presubmit(NOON - 2 * HOUR + i * 60, 101, [("platform", NEW_PLATFORM, 5)])
        status, summary = self.decide()
        self.assertEqual(summary["reason"], G.NO_EVIDENCE)
        self.assertEqual(summary["absent_roots"], [{"agent": "platform", "root": NEW_PLATFORM[:G.ROOT_SHOWN_CHARS],
                                                    "prs": 1, "builds": 3}])

    def test_two_pull_requests_showing_different_roots_do_not_trigger(self):
        self.nightly()
        self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)])
        self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_FRONT, 5)])
        self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)

    def test_a_run_shows_a_root_only_on_enough_lines(self):
        self.nightly()
        self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, G.MIN_LINES_PER_RUN)])
        self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, G.MIN_LINES_PER_RUN - 1)])
        self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)

    def test_only_the_front_door_and_the_platform_agent_count(self):
        self.nightly()
        self.two_prs(root=CLUSTER_ROOT, agent="cluster-kube-agents-evals-13-seeded-d-us-central1-a")
        self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)

    def test_only_lines_tagged_with_a_listed_case_count(self):
        # An untagged platform session (no card, no run) runs on every install and is never published.
        for tag in (None, "run-1/other-case/1", "malformed", "run-1/probe a/1"):
            with self.subTest(tag=tag):
                self.setUp()
                self.nightly()
                self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)], tag=tag)
                self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)], tag=tag)
                self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)
        self.setUp()
        self.nightly()
        self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)], tag="run-1/probe-b/2")
        self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)], tag="run-9/probe-a/3")
        self.assertEqual(self.decide()[1]["reason"], G.NEW_ROOT)

    def test_runs_that_started_before_the_newest_recording_are_not_read(self):
        self.nightly(created=NOON - 3 * HOUR)
        self.two_prs(start=NOON - 3 * HOUR - 120)
        status, summary = self.decide()
        self.assertEqual((summary["reason"], summary["presubmit_builds_read"]), (G.NO_EVIDENCE, 0))

    def test_a_rerecord_moves_the_line_and_its_roots_silence_the_trigger(self):
        self.nightly()
        self.two_prs(start=NOON - 4 * HOUR)
        self.assertTrue(self.decide(dry_run=True)[1]["trigger"])
        self.record("2200", 1, NOON - 2 * HOUR, {NEW_PLATFORM: 9, FRONT: 9}, job=RERECORD_JOB)
        self.two_prs(start=NOON - HOUR)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["trigger"], summary["reason"], summary["presubmit_builds_read"]),
                         (False, G.NO_EVIDENCE, 2))

    def test_a_root_a_claimed_rerecord_could_not_record_does_not_trigger_again(self):
        # Stacked pull requests share a prompt change main lacks: a re-record of main publishes without its root.
        self.nightly()
        self.two_prs(start=NOON - 4 * HOUR)
        status, summary = self.decide()
        self.assertEqual((summary["reason"], self.claims()), (G.NEW_ROOT, [f"rerecord-claims/{BUILD}.json"]))
        # The claiming job checked out main before its claim, so its own recording settles nothing.
        self.record(BUILD, 1, NOON + HOUR, {FRONT: 60, PLATFORM: 80}, job=RERECORD_JOB)
        self.now = NOON + 2 * HOUR
        self.two_prs(start=NOON + HOUR + 60)
        second = snowflake(self.now)
        self.assertEqual(self.decide(build=second)[1]["reason"], G.NEW_ROOT)
        # The next re-record started after the first claim, so it ran main after it.
        self.record(second, 1, NOON + 3 * HOUR, {FRONT: 60, PLATFORM: 80}, job=RERECORD_JOB)
        self.now = NOON + 4 * HOUR
        self.two_prs(start=NOON + 3 * HOUR + 60)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["reason"], summary["claims_in_window"], summary["settled_roots"]),
                         (G.NO_EVIDENCE, 2, 1), summary)
        self.two_prs(root=NEW_FRONT, agent="default", start=NOON + 3 * HOUR + 600)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["reason"], summary["agent"]), (G.NEW_ROOT, "default"), "another root still does")

    def test_only_a_recording_whose_build_started_after_the_claim_settles_its_root(self):
        # A night checks out at 00:00 and publishes later: its first record can follow a claim its checkout preceded.
        midnight = NOON + 12 * HOUR
        claimed = midnight + 65 * 60
        for name, build, settled in (("checked out before the claim", snowflake(midnight), False),
                                     ("started a second before the claim", snowflake(claimed - 1), False),
                                     ("started a second after the claim", snowflake(claimed + 1), True),
                                     ("a build id that dates nothing", "2200", False)):
            with self.subTest(name):
                self.setUp()
                self.nightly(created=midnight - 23 * HOUR, build=snowflake(midnight - 24 * HOUR))
                self.two_prs(start=midnight + HOUR // 2)
                self.now = claimed
                self.assertEqual(self.decide()[1]["reason"], G.NEW_ROOT)
                self.record(build, 1, midnight + 90 * 60, {FRONT: 60, PLATFORM: 80})
                for i in range(3):
                    self.presubmit(midnight + 95 * 60 + i * 60, 103 + i, [("platform", NEW_PLATFORM, 5)])
                self.now = midnight + 2 * HOUR
                status, summary = self.decide(dry_run=True)
                self.assertEqual((status, summary["reason"], summary["settled_roots"]),
                                 (0, G.NO_EVIDENCE if settled else G.NEW_ROOT, int(settled)), summary)

    def test_a_claimed_root_still_triggers_until_a_recording_newer_than_the_claim_publishes(self):
        self.nightly()
        self.two_prs(start=NOON - 4 * HOUR)
        self.assertEqual(self.decide()[1]["reason"], G.NEW_ROOT)
        self.now = NOON + HOUR
        self.assertEqual(self.decide(dry_run=True)[1]["reason"], G.NEW_ROOT, "the re-record has not published yet")

    def test_a_claim_older_than_the_window_settles_nothing(self):
        # A recording newer than either claim lacks the root; only the claim inside max_age_hours settles it.
        gate = self.gate()
        recordings = G.Recordings(roots={FRONT, PLATFORM}, builds=[snowflake(NOON - 10 * HOUR)])
        self.buckets.now = self.now
        for name, created, settled in (("inside", NOON - 29 * HOUR, {NEW_PLATFORM}),
                                       ("outside", NOON - 31 * HOUR, set())):
            with self.subTest(name):
                key = f"rerecord-claims/{name}.json"
                self.buckets.put(CACHE, key, json.dumps({"root": NEW_PLATFORM}), created)
                self.assertEqual(gate.settled_roots([(created, key)], recordings), settled)

    def test_lines_of_another_build_or_kind_or_without_a_pull_request_are_skipped(self):
        self.nightly()
        build = self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)])
        line = {"event": "replay_shadow_request", "eval_agent": "platform;card", "eval_run": "r/probe-a/1",
                "mode": "replay", "litellm_model_name": MODEL,
                "diag_settings_hash": NEW_PLATFORM[:64], "diag_message_hashes": [NEW_PLATFORM[65:]]}
        planted = []
        for job in ({"kind": "presubmit", "build": "1" * 19, "pr": "102"},
                    {"kind": "nightly", "build": None, "pr": "102"},
                    {"kind": "presubmit", "build": None, "pr": ""}):
            other = snowflake(NOON - HOUR + len(planted) * 60)
            planted.append(other)
            job = dict(job, build=job["build"] or other)
            self.buckets.put(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/{other}/logs/p-1-000001.jsonl",
                             "\n".join([json.dumps(dict(line, job=job))] * 5) + "\n")
        self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)
        self.assertTrue(build)

    def test_the_newest_builds_go_first_and_reading_stops_at_the_trigger(self):
        self.nightly()
        self.presubmit(NOON - 3 * HOUR, 100, [("platform", PLATFORM, 5)])
        self.two_prs(start=NOON - HOUR)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["trigger"], summary["presubmit_builds_read"]), (True, 2))

    def test_at_most_max_builds_are_read(self):
        self.nightly()
        for i in range(G.MAX_BUILDS + 2):
            self.presubmit(NOON - 3 * HOUR + i * 60, 100, [("platform", PLATFORM, 5)])
        self.assertEqual(self.decide()[1]["presubmit_builds_read"], G.MAX_BUILDS)

    def test_a_build_is_read_from_its_earliest_segments_up_to_the_budget(self):
        self.nightly()
        build = snowflake(NOON - HOUR)
        prefix = f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
        big = "x" * (G.MAX_BYTES_PER_BUILD // 2)
        for name in ("p-2000-000001.jsonl", "p-1000-000002.jsonl", "p-1000-000001.jsonl"):
            self.buckets.put(SHADOW, prefix + name, big)
        self.buckets.put(SHADOW, prefix + "stray.txt", "x")
        evidence = G.Evidence()
        urls = self.gate().segments(day(NOON), build, evidence)
        self.assertEqual([u.rsplit("/", 1)[1] for u, _ in urls], ["p-1000-000001.jsonl", "p-1000-000002.jsonl"])
        self.assertEqual(evidence.off_layout, 1)

    def test_a_folder_that_is_not_a_snowflake_build_is_skipped_and_counted(self):
        self.nightly()
        self.buckets.put(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/not-a-build/logs/p-1-000001.jsonl", "")
        self.assertEqual(self.decide()[1]["off_layout"], 1)

    def test_the_days_listed_run_from_the_newest_recordings_day_to_today(self):
        self.nightly(created=NOON - 20 * HOUR)
        self.two_prs(start=NOON - 19 * HOUR)
        status, summary = self.decide(dry_run=True)
        self.assertTrue(summary["trigger"], summary)
        listed = [cmd[-1] for kind, cmd in self.buckets.calls if kind == "list_presubmits"]
        self.assertEqual([u.rstrip("/").rsplit("/", 1)[1] for u in listed], [day(NOON - 20 * HOUR), day(NOON)])

    # ─── Pull-request data that must not stop or crash the gate (M1) ─────────

    def empty_folder(self, started, name="p-1-000001.jsonl", body=""):
        build = snowflake(started)
        self.buckets.put(SHADOW, f"replay-shadow/presubmit/{day(min(started, NOON))}/{build}/logs/{name}", body)
        return build

    def test_build_ids_dated_in_the_future_are_skipped_and_take_no_slot(self):
        self.nightly()
        for i in range(G.MAX_BUILDS + 5):
            self.empty_folder(NOON + 365 * 24 * HOUR + i)
        self.empty_folder(NOON + G.FUTURE_SLACK_SECONDS + 60)
        self.two_prs()
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["trigger"], summary["future_builds"]), (0, True, G.MAX_BUILDS + 6))

    def test_a_build_just_inside_the_slack_is_read(self):
        self.nightly()
        self.presubmit(NOON + G.FUTURE_SLACK_SECONDS - 60, 101, [("platform", NEW_PLATFORM, 5)])
        self.presubmit(NOON - HOUR, 102, [("platform", NEW_PLATFORM, 5)])
        self.assertEqual(self.decide(dry_run=True)[1]["future_builds"], 0)
        self.assertTrue(self.decide(dry_run=True)[1]["trigger"])

    def test_folders_with_nothing_to_count_take_no_slot(self):
        self.nightly()
        self.two_prs(start=NOON - 3 * HOUR)
        for i in range(G.MAX_BUILDS + 5):
            self.empty_folder(NOON - HOUR + i)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["trigger"], summary["presubmit_builds_read"]), (True, 2))
        self.assertEqual(summary["presubmit_builds_examined"], G.MAX_BUILDS + 5 + 2)

    def plant(self, started, lines=1):
        """A planted folder: one segment of a line that is no replaying run's."""
        line = json.dumps({"event": "replay_shadow_request", "mode": "shadow", "litellm_model_name": MODEL})
        return self.empty_folder(started, body=(line + "\n") * lines)

    def test_120_planted_folders_newer_than_the_real_runs_do_not_hide_them(self):
        self.nightly()
        self.two_prs(start=NOON - 3 * HOUR)
        for i in range(120):
            self.plant(NOON + G.FUTURE_SLACK_SECONDS - 120 - i)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["trigger"], summary["presubmit_builds_read"]), (0, True, 2))
        self.assertEqual(summary["presubmit_builds_examined"], 122)

    def test_a_folder_is_read_past_its_first_budget_only_once_it_shows_a_replaying_run(self):
        self.nightly()
        big = "x" * (G.FIRST_BYTES_PER_BUILD // 2) + "\n"
        planted = self.plant(NOON - HOUR)
        prefix = f"replay-shadow/presubmit/{day(NOON)}/{planted}/logs/"
        for seq in range(2, 6):
            self.buckets.put(SHADOW, f"{prefix}p-1-{seq:06d}.jsonl", big)
        real = self.presubmit(NOON - 2 * HOUR, 101, [("platform", PLATFORM, 5)])
        real_prefix = f"replay-shadow/presubmit/{day(NOON)}/{real}/logs/"
        for seq in range(2, 6):
            self.buckets.put(SHADOW, f"{real_prefix}inference-replay-shadow-abc-1000-{seq:06d}.jsonl", big)
        status, summary = self.decide()
        self.assertEqual((self.reads_of(planted), self.reads_of(real)), (1, 2),
                         "the plant is read once, for its first budget; the real run is read on")
        self.assertEqual(summary["presubmit_builds_read"], 1)
        planted_bytes = G.FIRST_BYTES_PER_BUILD
        self.assertLessEqual(summary["presubmit_bytes_read"], planted_bytes + 5 * len(big))

    def reads_of(self, build):
        """How many segment copies named `build`'s objects."""
        return sum(1 for kind, urls in self.buckets.inputs if kind == "read_segments" and f"/{build}/" in urls)

    def test_a_replaying_run_with_no_line_of_a_listed_case_takes_no_slot(self):
        self.nightly()
        self.two_prs(start=NOON - 3 * HOUR)
        for i in range(G.MAX_BUILDS + 2):
            self.presubmit(NOON - HOUR + i, 200 + i, [("platform", NEW_PLATFORM, 5)], tag="run-1/other-case/1")
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["trigger"], summary["presubmit_builds_read"]), (True, 2))

    def test_a_tick_reads_at_most_its_byte_bound(self):
        self.nightly()
        big = "x" * (G.FIRST_BYTES_PER_BUILD - 1024) + "\n"
        for i in range(20):
            self.empty_folder(NOON - HOUR + i, body=big)
        self.two_prs(start=NOON - 3 * HOUR)
        original = G.MAX_BYTES_PER_TICK
        G.MAX_BYTES_PER_TICK = 5 * G.FIRST_BYTES_PER_BUILD
        try:
            status, summary = self.decide(dry_run=True)
        finally:
            G.MAX_BYTES_PER_TICK = original
        self.assertEqual((summary["reason"], summary["presubmit_builds_examined"]), (G.NO_EVIDENCE, 5))
        self.assertLessEqual(summary["presubmit_bytes_read"], 5 * G.FIRST_BYTES_PER_BUILD)

    def test_at_most_max_builds_examined_are_listed_through(self):
        self.nightly()
        self.two_prs(start=NOON - 5 * HOUR)
        for i in range(G.MAX_BUILDS_EXAMINED):
            self.empty_folder(NOON - HOUR + i)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((summary["reason"], summary["presubmit_builds_examined"]),
                         (G.NO_EVIDENCE, G.MAX_BUILDS_EXAMINED))

    def test_lines_too_long_or_too_deep_are_skipped_and_counted(self):
        self.nightly()
        self.two_prs()
        build = snowflake(NOON - HOUR)
        prefix = f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
        self.buckets.put(SHADOW, prefix + "p-1-000001.jsonl",
                         "[" * 200000 + "\n" + "[" * (G.MAX_LINE_CHARS // 4) + "\n" + "x" * (G.MAX_LINE_CHARS + 1) + "\n")
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["trigger"], summary["skipped_lines"]), (0, True, 3))

    def test_parse_line_takes_only_request_objects(self):
        for raw in ("[" * 100000, "x" * (G.MAX_LINE_CHARS + 1), "[1]", '{"event": "replay_shadow_start"}', "nope"):
            with self.subTest(raw=raw[:10]):
                self.assertIsNone(G.parse_line(raw))
        self.assertEqual(G.parse_line('{"event": "replay_shadow_request"}'), {"event": "replay_shadow_request"})
        long_request = json.dumps({"event": "replay_shadow_request", "pad": "x" * G.MAX_LINE_CHARS})
        self.assertIsNone(G.parse_line(long_request), "a request line past the cap is not parsed at all")
        self.assertIsNone(G.parse_line("[" * (G.MAX_LINE_CHARS // 2)), "nesting deep enough to recurse is skipped")

    # ─── Only lines a re-record could record count (M2) ──────────────────────

    def test_lines_of_a_lane_that_does_not_replay_do_not_count(self):
        self.nightly()
        self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)], mode="shadow")
        self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)], mode="shadow")
        self.assertEqual(self.decide()[1]["reason"], G.NO_EVIDENCE)

    def test_lines_another_model_answered_do_not_count(self):
        # The -alt and -flash lanes: another model pair, whose roots no re-record records.
        self.nightly()
        self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)], model=OTHER_MODEL)
        self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)], model=OTHER_MODEL)
        status, summary = self.decide()
        self.assertEqual((summary["reason"], summary["recording_model"]), (G.NO_EVIDENCE, MODEL))
        self.presubmit(NOON - HOUR, 103, [("platform", NEW_PLATFORM, 5)])
        self.presubmit(NOON - HOUR + 60, 104, [("platform", NEW_PLATFORM, 5)])
        self.assertEqual(self.decide()[1]["reason"], G.NEW_ROOT)

    def test_the_recordings_model_is_read_from_its_own_trusted_lines(self):
        self.record("2100", 1, NOON - 11 * HOUR, {FRONT: 60}, recording_model=None)
        self.recording_lines("2100", NOON - 11 * HOUR, MODEL, day_of=NOON - 11 * HOUR - 5 * HOUR)
        self.assertEqual(self.gate().recording_model(self.gate().recordings()), MODEL,
                         "a collector that started the day before its first record")
        line = json.dumps({"event": "replay_shadow_request", "mode": "replay", "litellm_model_name": OTHER_MODEL})
        self.assertEqual(G.recording_model(line + "\n"), "", "only record-mode lines name the recording's model")

    def pad(self, bucket, key, size):
        """Grow an object past `size` bytes with lines that are no request (spool.py closes a segment at 8 MiB)."""
        path = os.path.join(self.buckets.root, bucket, key)
        filler = json.dumps({"event": "other", "pad": "x" * 1000}) + "\n"
        with open(path, "a") as handle:
            handle.write(filler * (size // len(filler) + 1))

    def test_a_first_segment_over_the_first_budget_is_still_read(self):
        self.nightly()
        for build in (self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)]),
                      self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)])):
            self.pad(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
                             f"inference-replay-shadow-abc-1000-000001.jsonl", 2 * G.FIRST_BYTES_PER_BUILD)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["reason"], summary["presubmit_builds_read"]), (0, G.NEW_ROOT, 2), summary)

    def test_a_recordings_first_segment_over_the_sample_is_still_read(self):
        self.nightly()
        self.pad(SHADOW, f"replay-shadow/nightly/{day(NOON - 11 * HOUR)}/2100/logs/p-1-000001.jsonl",
                 2 * G.RECORDING_SAMPLE_BYTES)
        self.assertEqual(self.gate().recording_model(self.gate().recordings()), MODEL)

    def pad_to(self, bucket, key, size):
        """Grow an object, made empty if absent, to exactly `size` bytes with lines that are no request."""
        path = os.path.join(self.buckets.root, bucket, key)
        if not os.path.exists(path):
            self.buckets.put(bucket, key, "")
        filler = json.dumps({"event": "other", "pad": "x" * 1000}) + "\n"
        need = size - os.path.getsize(path)
        with open(path, "a") as handle:
            handle.write(filler * (need // len(filler)))
            tail = need % len(filler)
            if tail:
                handle.write("x" * (tail - 1) + "\n")
        self.assertEqual(os.path.getsize(path), size)

    def test_a_first_segment_the_collector_closed_by_size_is_read(self):
        # spool.py closes a segment once it reaches SEGMENT_MAX_BYTES, so one closed by size is past the build budget.
        self.nightly()
        for build in (self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)]),
                      self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)])):
            self.pad_to(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
                                f"inference-replay-shadow-abc-1000-000001.jsonl", G.MAX_BYTES_PER_BUILD + 1)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["reason"], summary["presubmit_builds_read"]), (0, G.NEW_ROOT, 2), summary)

    def test_a_recordings_first_segment_closed_by_size_is_read(self):
        self.nightly()
        self.two_prs()
        self.pad_to(SHADOW, f"replay-shadow/nightly/{day(NOON - 11 * HOUR)}/2100/logs/p-1-000001.jsonl",
                    G.MAX_BYTES_PER_BUILD + 1)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary.get("recording_model"), summary["reason"]), (0, MODEL, G.NEW_ROOT), summary)

    def test_a_segment_larger_than_the_collector_writes_is_skipped_and_counted(self):
        self.nightly()
        for pr in (101, 102):
            build = self.presubmit(NOON - 2 * HOUR + pr, pr, [("platform", NEW_PLATFORM, 5)], seq=2)
            self.pad_to(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
                                f"inference-replay-shadow-abc-1000-000001.jsonl", COLLECTOR_SEGMENT_MAX + 1)
        status, summary = self.decide(dry_run=True)
        self.assertEqual((status, summary["reason"], summary.get("oversized_segments")), (0, G.NEW_ROOT, 2), summary)
        self.assertLess(summary["presubmit_bytes_read"], G.FIRST_BYTES_PER_BUILD, "the oversized segments are not read")
        build = snowflake(NOON - HOUR)
        prefix = f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
        self.pad_to(SHADOW, prefix + "p-1-000001.jsonl", COLLECTOR_SEGMENT_MAX)
        evidence = G.Evidence()
        self.assertEqual(len(self.gate().segments(day(NOON), build, evidence)), 1, "one at the bound is read")
        self.assertEqual(evidence.oversized_segments, 0)

    def test_a_first_segment_larger_than_the_tick_has_left_stops_the_reading(self):
        self.nightly()
        for build in (self.presubmit(NOON - 2 * HOUR, 101, [("platform", NEW_PLATFORM, 5)]),
                      self.presubmit(NOON - 2 * HOUR + 60, 102, [("platform", NEW_PLATFORM, 5)])):
            self.pad_to(SHADOW, f"replay-shadow/presubmit/{day(NOON)}/{build}/logs/"
                                f"inference-replay-shadow-abc-1000-000001.jsonl", 3 * G.FIRST_BYTES_PER_BUILD)
        original = G.MAX_BYTES_PER_TICK
        G.MAX_BYTES_PER_TICK = 2 * G.FIRST_BYTES_PER_BUILD
        try:
            status, summary = self.decide(dry_run=True)
        finally:
            G.MAX_BYTES_PER_TICK = original
        self.assertEqual((summary["reason"], summary["presubmit_bytes_read"]), (G.NO_EVIDENCE, 0), summary)

    def test_a_recording_whose_model_cannot_be_read_is_an_error(self):
        self.record("2100", 1, NOON - 11 * HOUR, {FRONT: 60}, recording_model=None)
        self.two_prs()
        status, summary = self.decide()
        self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, G.RECORDING_MODEL_UNKNOWN))

    # ─── Errors ──────────────────────────────────────────────────────────────

    def test_a_read_that_fails_is_an_error_naming_its_class(self):
        for kind, expected in (("list_claims", "list_claims_failed_permission_denied"),
                               ("list_records", "list_failed_permission_denied"),
                               ("fetch_records", "read_records_failed_permission_denied"),
                               ("list_presubmits", "list_presubmits_failed_permission_denied"),
                               ("list_segments", "list_segments_failed_permission_denied"),
                               ("read_segments", "read_segments_failed_permission_denied")):
            with self.subTest(kind=kind):
                self.setUp()
                self.nightly()
                self.two_prs()
                self.buckets.fail[kind] = "AccessDeniedException: 403 forbidden"
                status, summary = self.decide()
                self.assertEqual((status, summary["trigger"], summary["reason"], summary["error"]),
                                 (1, False, G.ERROR, expected))
                self.assertEqual(self.claims(), [])

    def test_a_claim_that_cannot_be_read_is_a_claim_read_error(self):
        claim = "2132600000000000000"
        for name, expected in (("refused", "read_claims_failed_permission_denied"),
                               ("not copied", "read_claims_failed_missing")):
            with self.subTest(name):
                self.setUp()
                self.nightly(build=snowflake(NOON - 11 * HOUR))
                self.claim(claim, NOON - 12 * HOUR)
                self.two_prs()

                def run(kind, cmd, timeout, input=None, env=None):
                    if kind == "read_claims" and name == "not copied":
                        return subprocess.CompletedProcess(cmd, 0, b"", b"")
                    return self.buckets(kind, cmd, timeout, input=input, env=env)

                if name == "refused":
                    self.buckets.fail["read_claims"] = "AccessDeniedException: 403 forbidden"
                status, summary = self.decide(run=run)
                self.assertEqual((status, summary["trigger"], summary["reason"], summary.get("error")),
                                 (1, False, G.ERROR, expected), summary)
                self.assertEqual(self.claims(), [f"rerecord-claims/{claim}.json"])

    def test_a_segment_the_copy_did_not_bring_is_an_error(self):
        self.nightly()
        self.two_prs()

        def copy_nothing(kind, cmd, timeout, input=None, env=None):
            if kind == "read_segments":
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return self.buckets(kind, cmd, timeout, input=input, env=env)

        status, summary = self.decide(run=copy_nothing)
        self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, "read_segments_failed_missing"))

    def test_a_timed_out_call_is_an_error(self):
        self.buckets.fail["list_claims"] = None
        self.assertEqual(self.decide()[1]["error"], "list_claims_failed")

    def test_a_claim_that_cannot_be_written_or_read_back_stops_the_trigger(self):
        for kind in ("write_claim",):
            with self.subTest(kind=kind):
                self.setUp()
                self.nightly()
                self.two_prs()
                self.buckets.fail[kind] = "503 backendError"
                status, summary = self.decide()
                self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, G.CLAIM_FAILED))
        self.setUp()
        self.nightly()
        self.two_prs()
        original = self.buckets.__class__.__call__

        def drop_write(buckets, kind, cmd, timeout, input=None, env=None):
            if kind == "write_claim":
                buckets.calls.append((kind, list(cmd)))
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            return original(buckets, kind, cmd, timeout, input=input, env=env)

        status, summary = self.decide(run=lambda *a, **k: drop_write(self.buckets, *a, **k))
        self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, G.CLAIM_FAILED))

    def test_a_claim_that_finds_the_cap_passed_by_a_racing_tick_stops_the_trigger(self):
        for i in range(G.CAP - 1):
            self.claim(f"{i}", NOON - HOUR)
        self.nightly()
        self.two_prs()
        original = self.buckets.__class__.__call__

        def racing(buckets, kind, cmd, timeout, input=None, env=None):
            if kind == "write_claim":
                self.claim("racer", NOON)
            return original(buckets, kind, cmd, timeout, input=input, env=env)

        status, summary = self.decide(run=lambda *a, **k: racing(self.buckets, *a, **k))
        self.assertEqual((status, summary["trigger"], summary["error"]), (1, False, G.CLAIM_FAILED))

    def test_an_object_under_the_claims_prefix_that_is_not_a_claim_is_refused(self):
        self.buckets.put(CACHE, "rerecord-claims/x/../y.json", "{}")
        status, summary = self.decide()
        self.assertEqual((status, summary["error"]), (1, G.REFUSED))

    # ─── Pieces ──────────────────────────────────────────────────────────────

    def test_a_snowflake_dates_the_start(self):
        self.assertAlmostEqual(G.snowflake_seconds(snowflake(NOON)), NOON, places=2)
        for build in ("123", "x" * 19, "1" * 20, ""):
            self.assertIsNone(G.snowflake_seconds(build))

    def test_a_line_root_is_the_recorders_root(self):
        import publish_cache as P
        entry = {"diag_settings_hash": "1" * 64, "diag_message_hashes": ["2" * 16, "3" * 16]}
        self.assertEqual(G.line_root(entry), P.entry_root(entry))
        self.assertEqual(G.line_root({"diag_settings_hash": "1" * 64}), "")

    def test_the_case_list_reads_as_the_roster_files_do(self):
        self.assertEqual(G.parse_case_list("# x\n\nprobe-a  # why\nprobe-b\nprobe-a\n"), ["probe-a", "probe-b"])
        self.assertIsNone(G.parse_case_list("probe a\n"))
        self.assertEqual(G.parse_case_list("# none\n"), [])

    def test_the_shipped_case_list_parses_and_is_the_one_ci_env_reads(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
        with open(os.path.join(root, G.DEFAULT_CASES_FILE)) as handle:
            self.assertTrue(G.parse_case_list(handle.read()))
        with open(os.path.join(root, "hack", "ci-env.sh")) as handle:
            self.assertIn(f'readonly REPLAY_PRESUBMIT_CASES_FILE="{G.DEFAULT_CASES_FILE}"', handle.read())


class MainTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.cases = os.path.join(root, "cases.txt")
        with open(self.cases, "w") as handle:
            handle.write("probe-a\n")

    def main(self, *argv, switch="false"):
        out, err = io.StringIO(), io.StringIO()
        saved = os.environ.get(G.SWITCH_ENV)
        os.environ[G.SWITCH_ENV] = switch
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = G.main(list(argv))
        except SystemExit as exc:
            status = exc.code
        finally:
            if saved is None:
                os.environ.pop(G.SWITCH_ENV, None)
            else:
                os.environ[G.SWITCH_ENV] = saved
        return status, out.getvalue(), err.getvalue()

    def test_it_prints_one_json_line(self):
        status, out, _ = self.main("--build", BUILD, "--cases-file", self.cases)
        self.assertEqual(status, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["reason"], G.SWITCHED_OFF)

    def test_arguments_out_of_shape_are_refused(self):
        for argv in ((), ("--build", "../x", "--cases-file", self.cases),
                     ("--build", BUILD, "--cases-file", self.cases, "--cache-bucket", "gs://x"),
                     ("--build", BUILD, "--cases-file", self.cases + ".missing")):
            with self.subTest(argv=argv):
                self.assertEqual(self.main(*argv)[0], 2)
        with open(self.cases, "w") as handle:
            handle.write("probe a\n")
        self.assertEqual(self.main("--build", BUILD, "--cases-file", self.cases)[0], 2)


if __name__ == "__main__":
    unittest.main()
