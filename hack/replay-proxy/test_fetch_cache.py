"""The replay lane's download: what recent records confirmed, at this version, and nothing outside the layout."""

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import fetch_cache as FC

BUCKET = "replay-cache-bucket"
VERSION = "f246cb61aa625224"
OTHER_VERSION = "0123456789abcdef"
NOW = 1_800_000_000.0
HOUR = 3600
# A record's runs unless a test says otherwise: a build that graded nothing never sets the night.
GRADED = ({"case": "a", "rep": 1, "outcome": "pass"},)


def fp(n):
    return f"{n:064x}"


class FakeBucket:
    """`gcloud storage ls -l` and `cp -I` over a directory; each object carries a creation time."""

    def __init__(self, root):
        self.root = root
        self.created = {}
        self.extra_listing = ""
        # The listing's outcome when not a plain success: (status, stderr), or None for a timed-out call.
        self.ls_result = ("ok",)
        self.copied = []

    def put(self, key, content, created=NOW):
        path = os.path.join(self.root, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb" if isinstance(content, bytes) else "w") as handle:
            handle.write(content)
        self.created[key] = created

    def __call__(self, kind, cmd, timeout, input=None, env=None):
        prefix = f"gs://{BUCKET}/"
        if cmd[:4] == ["gcloud", "storage", "ls", "-l"]:
            if self.ls_result is None:
                return None
            if self.ls_result[0] != "ok":
                return subprocess.CompletedProcess(cmd, self.ls_result[0], b"", self.ls_result[1])
            listed = cmd[4][len(prefix):].rstrip("*")
            lines = []
            for key, created in sorted(self.created.items()):
                if key.startswith(listed):
                    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
                    path = os.path.join(self.root, key)
                    size = os.path.getsize(path) if os.path.isfile(path) else 0
                    lines.append(f"{size:>10}  {stamp}  {prefix}{key}")
            lines.append(f"TOTAL: {len(lines)} objects")
            return subprocess.CompletedProcess(cmd, 0, ("\n".join(lines) + "\n" + self.extra_listing).encode(), b"")
        assert cmd[:3] == ["gcloud", "storage", "cp"] and "-I" in cmd, cmd
        dest = cmd[-1]
        os.makedirs(dest, exist_ok=True)
        for url in filter(None, input.decode().split("\n")):
            self.copied.append(url[len(prefix):])
            src = os.path.join(self.root, url[len(prefix):])
            if os.path.exists(src):
                shutil.copyfile(src, os.path.join(dest, os.path.basename(url)))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


class FetchTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.bucket = FakeBucket(os.path.join(root, "bucket"))
        self.dest = os.path.join(root, "cache")
        self.runs_out = os.path.join(root, "runs.json")
        self.sizes = {}
        self.targets = {}

    def fetcher(self, **overrides):
        settings = dict(bucket=BUCKET, version=VERSION, run=self.bucket, clock=lambda: NOW)
        settings.update(overrides)
        return FC.Fetcher(**settings)

    NEXT_GITHUB = {"name": "ci-kube-agents-eval-nightly", "mode": "next", "forge": "github"}

    def record(self, build, ms, objects, runs=GRADED, created=NOW, job=NEXT_GITHUB, produced=None, counts=None,
               roots=None, bundle=None):
        """A publish record; `objects` maps a version to names, or to (name, bytes, target) entries."""
        described = {}
        for version, names in objects.items():
            described[version] = []
            for item in names:
                name, size, target = (item, self.sizes.get(item, 1), self.targets.get(item, "")) \
                    if isinstance(item, str) else item
                entry = {"name": name, "bytes": size}
                if name.startswith("slots/"):
                    entry["target"] = target
                described[version].append(entry)
        self.bucket.put(f"replay-cache/builds/{build}/publish-{ms}.json",
                        json.dumps({"build": build, "objects": described, "runs": list(runs),
                                    **({"job": job} if job is not None else {}),
                                    **({"produced": produced} if produced is not None else {}),
                                    **({"produced_counts": counts} if counts is not None else {}),
                                    **({"root_counts": roots} if roots is not None else {}),
                                    **({"bundle": bundle} if bundle is not None else {})}), created)

    def objects(self, version, *names, content=None):
        for name in names:
            body = content if content is not None else json.dumps(name)
            if name.startswith("slots/"):
                body = json.dumps(self.targets.get(name, fp(1)))
            self.bucket.put(f"replay-cache/{version}/{name}", body)
            self.sizes[name] = len(body)

    def test_fetches_what_recent_records_confirmed_at_this_version(self):
        names = [f"answers/{fp(1)}.json", f"slots/{fp(2)}.json", f"variants/{fp(3)}-{'a' * 16}.json",
                 f"messages/{'b' * 16}.json"]
        self.targets[names[1]] = fp(1)
        self.objects(VERSION, *names, f"answers/{fp(9)}.json")
        self.objects(OTHER_VERSION, f"answers/{fp(1)}.json")
        self.record("101", 1, {VERSION: names[:2], OTHER_VERSION: [f"answers/{fp(1)}.json"]},
                    runs=[{"case": "a", "rep": 1, "outcome": "pass"}])
        self.record("101", 2, {VERSION: names[2:]}, runs=[{"case": "a", "rep": 1, "outcome": "pass"},
                                                          {"case": "b", "rep": 1, "outcome": "fail"}])
        result = self.fetcher().fetch(self.dest, self.runs_out)
        self.assertEqual((result.records, result.objects, result.downloaded), (2, 4, 4))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "answers", f"{fp(1)}.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "variants", fp(3), f"{'a' * 16}.json")),
                        "variants nest again, as replay_cache.py reads them")
        self.assertFalse(os.path.exists(os.path.join(self.dest, "answers", f"{fp(9)}.json")), "no record named it")
        with open(self.runs_out) as handle:
            self.assertEqual(len(json.load(handle)["101"]), 2, "the fullest record's runs")

    def test_an_alternate_comes_in_only_from_a_recent_record_whose_night_produced_it(self):
        import replay_cache
        old, new, slot = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json", f"slots/{fp(2)}.json"
        self.targets[slot] = fp(1)
        self.objects(VERSION, old, new, slot)
        self.record("100", 1, {VERSION: [old]}, created=NOW - 40 * HOUR, produced={VERSION: {fp(1): [fp(7)]}})
        # Tonight's record names the old answer too (found in the bucket), but its runs produced only the new one.
        self.record("101", 1, {VERSION: [old, new, slot]}, produced={VERSION: {fp(1): [fp(8)]}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(os.listdir(os.path.join(self.dest, "alts", fp(1))), [f"{fp(8)}.json"],
                         "alternates nest again, one directory per key, as replay_cache.py reads them")
        self.assertEqual(result.skipped, {"not_produced": 1})
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1}, "the slot's key has an answer")
        self.assertEqual([name for name, _ in replay_cache.AnswerCache(self.dest).answers(fp(1))], [fp(8)])
        self.assertTrue(FC.answers_arrived(self.dest))

    def weights(self, fingerprint):
        import replay_cache
        return replay_cache.AnswerCache(self.dest).weights(fingerprint)

    def test_counts_sum_across_builds_and_a_builds_newest_record_holds_its_count(self):
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        produced = {VERSION: {fp(1): [fp(7), fp(8)]}}
        # Build 100 counted again on its second call: 4 and 1, not 2+4 and 1+1.
        self.record("100", 1, {VERSION: [a, b]}, created=NOW - 10 * HOUR, produced=produced,
                    counts={VERSION: {fp(1): {fp(7): 2, fp(8): 1}}})
        self.record("100", 2, {VERSION: []}, created=NOW - 9 * HOUR, produced={VERSION: {}},
                    counts={VERSION: {fp(1): {fp(7): 4, fp(8): 1}}})
        # Build 101, another night's runs: 5 more of the first.
        self.record("101", 1, {VERSION: [a]}, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 5}}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.weights(fp(1)), {fp(7): 9, fp(8): 1})
        self.assertEqual(result.by_kind, {"alts": 2, "weights": 1})

    def test_a_build_whose_records_give_no_count_adds_one_per_answer(self):
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        self.record("100", 1, {VERSION: [a, b]}, created=NOW - 10 * HOUR, produced={VERSION: {fp(1): [fp(7), fp(8)]}})
        self.record("101", 1, {VERSION: [a]}, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 3}}})
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.weights(fp(1)), {fp(7): 1 + 3, fp(8): 1})

    def test_a_build_whose_first_record_aged_out_still_loads_and_weighs_its_counted_answer(self):
        # Build 100 listed fp(7) as produced in its first record, now past the
        # window; its newer in-window record only counts it. Build 101 gave fp(8).
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        self.record("100", 1, {VERSION: [a]}, created=NOW - 40 * HOUR, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 1}}})
        self.record("100", 2, {VERSION: []}, created=NOW - 10 * HOUR, produced={VERSION: {}},
                    counts={VERSION: {fp(1): {fp(7): 4}}})
        self.record("101", 1, {VERSION: [b]}, produced={VERSION: {fp(1): [fp(8)]}},
                    counts={VERSION: {fp(1): {fp(8): 1}}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "alts", fp(1)))), [f"{fp(7)}.json", f"{fp(8)}.json"])
        self.assertEqual(self.weights(fp(1)), {fp(7): 4, fp(8): 1})
        self.assertEqual(result.skipped, {})

    def test_an_answer_whose_newest_count_is_zero_in_every_producing_build_is_refused(self):
        # An interval pass put fp(7) up; the final pass found a disagreeing
        # producer and counts it 0. fp(8) keeps the key answered.
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        self.record("100", 1, {VERSION: [a, b]}, created=NOW - 10 * HOUR, produced={VERSION: {fp(1): [fp(7), fp(8)]}},
                    counts={VERSION: {fp(1): {fp(7): 1, fp(8): 2}}})
        self.record("100", 2, {VERSION: []}, created=NOW - 9 * HOUR, produced={VERSION: {}},
                    counts={VERSION: {fp(1): {fp(7): 0, fp(8): 2}}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(os.listdir(os.path.join(self.dest, "alts", fp(1))), [f"{fp(8)}.json"])
        self.assertEqual(result.skipped, {"zero_count": 1})
        self.assertFalse(any(c.endswith(a) for c in self.bucket.copied), "never downloaded")

    def test_a_zero_count_in_one_build_is_outweighed_by_another_builds_positive_or_missing_count(self):
        a = f"alts/{fp(1)}-{fp(7)}.json"
        b = f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        self.record("100", 1, {VERSION: [a, b]}, created=NOW - 10 * HOUR, produced={VERSION: {fp(1): [fp(7), fp(8)]}},
                    counts={VERSION: {fp(1): {fp(7): 0, fp(8): 1}}})
        self.record("101", 1, {VERSION: [a]}, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 3}}})
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.weights(fp(1)), {fp(7): 3, fp(8): 1}, "build 100 adds nothing, build 101 its 3")
        self.record("102", 1, {VERSION: [a]}, produced={VERSION: {fp(1): [fp(7)]}})
        shutil.rmtree(self.dest, ignore_errors=True)
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.weights(fp(1)), {fp(7): 3 + 1, fp(8): 1}, "a build with no count adds 1")

    def test_a_key_with_one_answer_gets_no_weights_file(self):
        a = f"alts/{fp(1)}-{fp(7)}.json"
        self.objects(VERSION, a)
        self.record("101", 1, {VERSION: [a]}, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 3}}})
        result = self.fetcher().fetch(self.dest)
        self.assertFalse(os.path.exists(os.path.join(self.dest, "weights")))
        self.assertEqual(result.by_kind, {"alts": 1})

    def weighed_keys(self, keys, extra=()):
        """`keys` keys of two counted alternates each, plus `extra` names, in one record; the alternates' and weights' cost."""
        alts = [f"alts/{fp(k)}-{fp(a)}.json" for k in range(1, keys + 1) for a in (7, 8)]
        self.objects(VERSION, *alts, *extra)
        counts = {fp(k): {fp(7): 3, fp(8): 1} for k in range(1, keys + 1)}
        self.record("101", 1, {VERSION: [*alts, *extra]}, produced={VERSION: {k: sorted(c) for k, c in counts.items()}},
                    counts={VERSION: counts})
        alts_cost = sum(FC.disk_cost(self.sizes[a]) for a in alts) + keys * FC.DISK_BLOCK_BYTES
        return alts_cost, sum(FC.weights_cost(c) for c in counts.values())

    def test_weights_are_charged_before_slots_variants_and_messages(self):
        slot = f"slots/{fp(20)}.json"
        self.targets[slot] = fp(1)
        variant = f"variants/{fp(21)}-{'a' * 16}.json"
        messages = [f"messages/{n:016x}.json" for n in range(1, 6)]
        alts_cost, weights_cost = self.weighed_keys(3, (slot, variant, *messages))
        # No room for messages in their own budget either, so every lower kind is left out.
        result = self.fetcher(max_bytes=alts_cost + weights_cost, max_message_bytes=0).fetch(self.dest)
        self.assertEqual(result.by_kind, {"alts": 6, "weights": 3})
        self.assertEqual(result.left_out, {"slots": 1, "variants": 1, "messages": 5})
        for key in (1, 2, 3):
            self.assertEqual(self.weights(fp(key)), {fp(7): 3, fp(8): 1})
        self.assertEqual(result.disk, alts_cost + weights_cost)
        self.assertEqual(result.left_out_bytes,
                         {"slots": FC.disk_cost(self.sizes[slot]),
                          "variants": FC.disk_cost(self.sizes[variant]) + FC.DISK_BLOCK_BYTES,
                          "messages": sum(FC.disk_cost(self.sizes[m]) for m in messages)})

    def test_the_summary_gives_the_disk_used_and_the_disk_left_out_by_kind(self):
        import contextlib
        import io
        message = f"messages/{'b' * 16}.json"
        alts_cost, weights_cost = self.weighed_keys(1, (message,))
        room = alts_cost + weights_cost - 1
        original = FC.default_run
        FC.default_run = self.bucket
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION,
                                  "--max-bytes", str(room), "--max-message-bytes", "0"], clock=lambda: NOW)
        finally:
            FC.default_run = original
        summary = json.loads(out.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(summary[FC.SUMMARY_DISK], alts_cost)
        self.assertLessEqual(summary[FC.SUMMARY_DISK], room)
        self.assertEqual(summary[FC.SUMMARY_DISK_BY_BUDGET], {FC.BUDGET_SERVED: alts_cost, FC.BUDGET_MESSAGES: 0})
        self.assertEqual(summary[FC.SUMMARY_LEFT_OUT_BYTES],
                         {"weights": weights_cost, "messages": FC.disk_cost(self.sizes[message])})
        self.assertEqual(summary["left_out"], {"weights": 1, "messages": 1})

    def test_weights_are_left_out_only_when_the_alternates_leave_no_room_for_them(self):
        message = f"messages/{'b' * 16}.json"
        alts_cost, weights_cost = self.weighed_keys(1, (message,))
        # The message arrives either way, in its own budget (#7036); only the weights file depends on the room.
        for room, by_kind, left_out in ((weights_cost, {"alts": 2, "weights": 1, "messages": 1}, {}),
                                        (weights_cost - 1, {"alts": 2, "messages": 1}, {"weights": 1})):
            with self.subTest(room=room):
                shutil.rmtree(self.dest, ignore_errors=True)
                result = self.fetcher(max_bytes=alts_cost + room).fetch(self.dest)
                self.assertEqual((result.by_kind, result.left_out), (by_kind, left_out))

    def test_weights_are_written_before_lower_kinds_when_an_alternate_costs_more_than_planned(self):
        # Build 100's record confirming fp(7) aged out, so fp(7) is planned at
        # no size; its real copy then takes the room the variant was planned in.
        # (A variant, not a message: messages have their own budget, #7036.)
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        variant = f"variants/{fp(21)}-{'a' * 16}.json"
        self.objects(VERSION, a, content="x" * (3 * FC.DISK_BLOCK_BYTES))
        self.objects(VERSION, b, variant)
        self.record("100", 1, {VERSION: [a]}, created=NOW - 40 * HOUR, produced={VERSION: {fp(1): [fp(7)]}})
        self.record("100", 2, {VERSION: []}, created=NOW - 10 * HOUR, counts={VERSION: {fp(1): {fp(7): 4}}})
        self.record("101", 1, {VERSION: [b, variant]}, produced={VERSION: {fp(1): [fp(8)]}})
        weights = FC.weights_cost({fp(7): 4, fp(8): 1})
        room = FC.disk_cost(self.sizes[a]) + FC.disk_cost(self.sizes[b]) + FC.DISK_BLOCK_BYTES + weights
        result = self.fetcher(max_bytes=room).fetch(self.dest)
        self.assertEqual(result.by_kind, {"alts": 2, "weights": 1})
        self.assertEqual(result.removed, {"variants": 1})
        self.assertEqual(self.weights(fp(1)), {fp(7): 4, fp(8): 1})
        self.assertEqual(result.left_out_bytes, {"variants": FC.disk_cost(self.sizes[variant]) + FC.DISK_BLOCK_BYTES},
                         "a file removed at download for want of room counts at its real size")

    def test_a_weights_file_the_real_alternates_leave_no_room_for_is_left_out_at_download(self):
        # fp(7) is planned at no size (its confirming record aged out); its
        # real copy leaves one byte less than the weights file the plan charged.
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, content="x" * (2 * FC.DISK_BLOCK_BYTES))
        self.objects(VERSION, b)
        self.record("100", 1, {VERSION: [a]}, created=NOW - 40 * HOUR, produced={VERSION: {fp(1): [fp(7)]}})
        self.record("100", 2, {VERSION: []}, created=NOW - 10 * HOUR, counts={VERSION: {fp(1): {fp(7): 4}}})
        self.record("101", 1, {VERSION: [b]}, produced={VERSION: {fp(1): [fp(8)]}})
        alts = FC.disk_cost(self.sizes[a]) + FC.disk_cost(self.sizes[b]) + FC.DISK_BLOCK_BYTES
        max_bytes = alts + FC.weights_cost({fp(7): 4, fp(8): 1}) - 1
        result = self.fetcher(max_bytes=max_bytes).fetch(self.dest)
        self.assertEqual((result.by_kind, result.left_out), ({"alts": 2}, {"weights": 1}))
        self.assertFalse(os.path.exists(os.path.join(self.dest, "weights")))
        self.assertLessEqual(alts, max_bytes)

    def test_a_weights_file_the_plan_had_no_room_for_is_written_when_the_alternates_arrive_smaller(self):
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a, b)
        recorded = 3 * FC.DISK_BLOCK_BYTES
        self.record("101", 1, {VERSION: [(a, recorded, ""), (b, recorded, "")]},
                    produced={VERSION: {fp(1): [fp(7), fp(8)]}}, counts={VERSION: {fp(1): {fp(7): 3, fp(8): 1}}})
        planned = 2 * FC.disk_cost(recorded) + FC.DISK_BLOCK_BYTES
        result = self.fetcher(max_bytes=planned).fetch(self.dest)
        self.assertEqual((result.by_kind, result.left_out), ({"alts": 2, "weights": 1}, {}))
        self.assertEqual(self.weights(fp(1)), {fp(7): 3, fp(8): 1})

    def test_a_key_whose_second_alternate_did_not_arrive_counts_no_weights_left_out(self):
        a, b = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, a)  # b has expired since its record
        self.record("101", 1, {VERSION: [(a, self.sizes[a], ""), (b, self.sizes[a], "")]},
                    produced={VERSION: {fp(1): [fp(7), fp(8)]}})
        planned = 2 * FC.disk_cost(self.sizes[a]) + FC.DISK_BLOCK_BYTES
        result = self.fetcher(max_bytes=planned).fetch(self.dest)
        self.assertEqual((result.by_kind, result.left_out), ({"alts": 1}, {}))

    def test_produced_counts_outside_their_shape_refuse_the_whole_download(self):
        message = f"messages/{'b' * 16}.json"
        for counts in ([1], {VERSION: [1]}, {VERSION: {"../x": {fp(7): 1}}}, {VERSION: {fp(1): [fp(7)]}},
                       {VERSION: {fp(1): {"../y": 1}}}, {VERSION: {fp(1): {fp(7): -1}}},
                       {VERSION: {fp(1): {fp(7): True}}}, {VERSION: {fp(1): {fp(7): "2"}}}):
            with self.subTest(counts=counts):
                shutil.rmtree(self.bucket.root, ignore_errors=True)
                self.bucket.created.clear()
                self.objects(VERSION, message)
                self.record("101", 1, {VERSION: [message]}, counts=counts)
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_a_slot_whose_keys_alternates_were_all_left_out_is_removed(self):
        alt, slot = f"alts/{fp(1)}-{fp(7)}.json", f"slots/{fp(2)}.json"
        self.targets[slot] = fp(1)
        self.objects(VERSION, alt, slot)
        self.record("101", 1, {VERSION: [alt, slot]}, produced={VERSION: {}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual((result.by_kind, result.left_out), ({}, {"slots": 1}))
        self.assertFalse(FC.answers_arrived(self.dest))

    def test_a_produced_list_outside_the_layout_refuses_the_whole_download(self):
        message = f"messages/{'b' * 16}.json"  # a name in every version of the layout
        for produced in ([fp(7)], {VERSION: [fp(7)]}, {VERSION: {"../x": [fp(7)]}}, {VERSION: {fp(1): ["../y"]}},
                         {VERSION: {fp(1): fp(7)}}):
            with self.subTest(produced=produced):
                shutil.rmtree(self.bucket.root, ignore_errors=True)
                self.bucket.created.clear()
                self.objects(VERSION, message)
                self.record("101", 1, {VERSION: [message]}, produced=produced)
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_records_older_than_the_window_are_left_out(self):
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 40 * HOUR)
        self.record("101", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 2 * HOUR)
        result = self.fetcher(max_age_hours=30).fetch(self.dest)
        self.assertEqual(result.builds, ["101"])
        self.assertEqual(os.listdir(os.path.join(self.dest, "answers")), [f"{fp(2)}.json"])

    def test_a_key_outside_the_layout_refuses_the_whole_download(self):
        self.objects(VERSION, f"answers/{fp(1)}.json")
        self.record("101", 1, {VERSION: [f"answers/{fp(1)}.json"]})
        for key in ("replay-cache/builds/101/../../f246cb61aa625224/answers/x.json",
                    "replay-cache/builds/101//publish-2.json", "replay-cache/builds/101/notes.txt"):
            with self.subTest(key=key):
                self.bucket.created[key] = NOW
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)
                self.assertFalse(os.path.exists(self.dest), "nothing was written")
                del self.bucket.created[key]

    def test_a_listing_line_that_is_not_an_object_refuses(self):
        self.record("101", 1, {})
        self.bucket.extra_listing = "something unexpected\n"
        with self.assertRaises(FC.Refused):
            self.fetcher().records()

    def test_a_record_naming_something_outside_the_layout_refuses(self):
        for name in ("answers/../../etc.json", f"answers/{fp(1)}.tmp", f"variants/{fp(1)}/{'a' * 16}.json",
                     "store/requests/x.json", f"answers/{fp(1)}.json\n"):
            with self.subTest(name=name):
                self.record("101", 1, {VERSION: [(name, 1, "")]})
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_a_slot_without_a_named_answer_or_an_object_without_a_size_refuses(self):
        for item in ((f"slots/{fp(1)}.json", 1, ""), (f"answers/{fp(1)}.json", -1, ""),
                     (f"answers/{fp(1)}.json", True, "")):
            with self.subTest(item=item):
                self.record("101", 1, {VERSION: [item]})
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_the_bound_leaves_out_by_priority_and_never_refuses(self):
        answers = [f"answers/{fp(n)}.json" for n in (1, 2)]
        slot = f"slots/{fp(10)}.json"
        self.targets[slot] = fp(1)
        message = f"messages/{'b' * 16}.json"
        self.objects(VERSION, *answers, slot, message)
        self.record("101", 1, {VERSION: [answers[0], slot, message]})
        self.record("101", 2, {VERSION: [answers[1]]})
        # Room for two files: both answers; the slot is left out, and the message has no budget.
        result = self.fetcher(max_bytes=2 * FC.disk_cost(100), max_message_bytes=0).fetch(self.dest)
        self.assertEqual(result.by_kind, {"answers": 2})
        self.assertEqual(result.left_out, {"slots": 1, "messages": 1})

    # ── Two budgets (#7036): stored messages are never served, so they get their own. ──

    def two_budget_records(self):
        """Two answers and three messages, all the same size, in one record."""
        answers = [f"answers/{fp(n)}.json" for n in (1, 2)]
        messages = [f"messages/{n:016x}.json" for n in (1, 2, 3)]
        self.objects(VERSION, *answers, *messages, content="x" * 100)
        self.record("101", 1, {VERSION: [*answers, *messages]})
        return answers, messages, FC.disk_cost(100)

    def test_a_message_overflow_never_leaves_out_a_served_object(self):
        answers, messages, each = self.two_budget_records()
        # Room for both answers, and for one message of three in the messages' own budget.
        result = self.fetcher(max_bytes=2 * each, max_message_bytes=each).fetch(self.dest)
        self.assertEqual(result.by_kind, {"answers": 2, "messages": 1})
        self.assertEqual(result.left_out, {"messages": 2})
        self.assertEqual(result.left_out_bytes, {"messages": 2 * each})
        self.assertEqual(result.disk_by_budget, {FC.BUDGET_SERVED: 2 * each, FC.BUDGET_MESSAGES: each})
        self.assertEqual(result.disk, 3 * each)

    def test_a_served_overflow_leaves_the_messages_their_budget(self):
        answers, messages, each = self.two_budget_records()
        # Room for one answer; the messages still have all of theirs.
        result = self.fetcher(max_bytes=each, max_message_bytes=3 * each).fetch(self.dest)
        self.assertEqual(result.by_kind, {"answers": 1, "messages": 3})
        self.assertEqual(result.left_out, {"answers": 1})
        self.assertEqual(result.disk_by_budget, {FC.BUDGET_SERVED: each, FC.BUDGET_MESSAGES: 3 * each})

    def test_each_budget_is_held_at_the_real_sizes_after_the_download(self):
        # The records give one byte; the real copies are bigger, so the plan takes all of them
        # and the download removes, within each budget, what its own bound has no room for.
        answers = [f"answers/{fp(n)}.json" for n in (1, 2)]
        messages = [f"messages/{n:016x}.json" for n in (1, 2)]
        body = "x" * (FC.DISK_BLOCK_BYTES + 1)
        self.objects(VERSION, *answers, *messages, content=body)
        self.record("101", 1, {VERSION: [(n, 1, "") for n in (*answers, *messages)]})
        real = FC.disk_cost(len(body))
        planned = FC.disk_cost(1)
        # Each budget plans both of its objects but holds only one at the real size.
        self.assertLess(real, 2 * planned)
        result = self.fetcher(max_bytes=2 * planned, max_message_bytes=2 * planned).fetch(self.dest)
        self.assertEqual(result.by_kind, {"answers": 1, "messages": 1})
        self.assertEqual(result.removed, {"answers": 1, "messages": 1})
        self.assertEqual(result.disk_by_budget, {FC.BUDGET_SERVED: real, FC.BUDGET_MESSAGES: real})

    def test_a_weights_file_is_charged_to_the_served_budget(self):
        message = f"messages/{'b' * 16}.json"
        alts_cost, weights_cost = self.weighed_keys(1, (message,))
        # Exactly the alternates and their weights in the served budget, the message in its own.
        result = self.fetcher(max_bytes=alts_cost + weights_cost,
                              max_message_bytes=FC.disk_cost(self.sizes[message])).fetch(self.dest)
        self.assertEqual(result.by_kind, {"alts": 2, "weights": 1, "messages": 1})
        self.assertEqual(result.disk_by_budget,
                         {FC.BUDGET_SERVED: alts_cost + weights_cost, FC.BUDGET_MESSAGES: FC.disk_cost(self.sizes[message])})

    def test_the_cli_passes_the_message_budget_and_reports_both(self):
        answers, messages, each = self.two_budget_records()
        original = FC.default_run
        FC.default_run = self.bucket
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION,
                                  "--max-bytes", str(2 * each), "--max-message-bytes", str(2 * each)],
                                 clock=lambda: NOW)
        finally:
            FC.default_run = original
        summary = json.loads(out.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(summary[FC.SUMMARY_DISK_BY_BUDGET], {FC.BUDGET_SERVED: 2 * each, FC.BUDGET_MESSAGES: 2 * each})
        self.assertEqual(summary[FC.SUMMARY_DISK], 4 * each)
        self.assertEqual(summary["left_out"], {"messages": 1})
        self.assertNotIn(FC.SUMMARY_MESSAGES_NOT_FETCHED, summary, "without --no-messages the summary is what it was")

    # ── --no-messages: a pull request's replay downloads no stored message. ──

    def no_messages_summary(self, *extra):
        original = FC.default_run
        FC.default_run = self.bucket
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION, *extra])
        finally:
            FC.default_run = original
        return status, json.loads(out.getvalue())

    def test_no_messages_downloads_none_and_counts_them_apart_from_left_out(self):
        answers, messages, each = self.two_budget_records()
        # A budget with room for one message only: the flag, not the room, keeps them all out.
        status, summary = self.no_messages_summary("--no-messages", "--max-message-bytes", str(each))
        self.assertEqual(status, 0)
        self.assertEqual(summary["fetched"], {"answers": 2})
        self.assertEqual(summary[FC.SUMMARY_MESSAGES_NOT_FETCHED], 3)
        self.assertEqual(summary["left_out"], {}, "nothing ran out of room")
        self.assertEqual(summary[FC.SUMMARY_LEFT_OUT_BYTES], {})
        self.assertEqual(summary[FC.SUMMARY_DISK_BY_BUDGET], {FC.BUDGET_SERVED: 2 * each, FC.BUDGET_MESSAGES: 0})
        self.assertEqual((summary[FC.SUMMARY_DISK], summary["objects"]), (2 * each, 2))
        self.assertFalse(os.path.exists(os.path.join(self.dest, "messages")))
        self.assertFalse(any("/messages/" in key for key in self.bucket.copied), self.bucket.copied)

    def test_no_messages_counts_a_message_several_records_confirm_once_and_leaves_ungraded_ones_alone(self):
        shared, graded_only, ungraded_only = (f"messages/{n:016x}.json" for n in (1, 2, 3))
        answer = f"answers/{fp(1)}.json"
        self.objects(VERSION, answer, shared, graded_only, ungraded_only)
        self.record("100", 1, {VERSION: [answer, shared]}, created=NOW - 2 * HOUR)
        self.record("100", 2, {VERSION: [shared, graded_only]}, created=NOW - HOUR)
        self.record("300", 1, {VERSION: [ungraded_only]}, runs=(), job=self.SLACK_NIGHTLY)
        result = self.fetcher(no_messages=True).fetch(self.dest)
        self.assertEqual(result.messages_not_fetched, 2)
        self.assertEqual(result.ungraded_build, {"messages": 1}, "counted where it was before")
        self.assertEqual((result.by_kind, result.left_out), ({"answers": 1}, {}))

    def test_no_messages_changes_nothing_served(self):
        self.weighed_keys(1, (f"messages/{'b' * 16}.json",))
        with_messages = self.fetcher().fetch(os.path.join(self.dest, "with"))
        without = self.fetcher(no_messages=True).fetch(self.dest)
        served = {k: v for k, v in with_messages.by_kind.items() if k != "messages"}
        self.assertEqual(without.by_kind, served)
        self.assertEqual(without.disk_by_budget[FC.BUDGET_SERVED], with_messages.disk_by_budget[FC.BUDGET_SERVED])
        import replay_cache
        self.assertEqual(self.weights(fp(1)), replay_cache.AnswerCache(os.path.join(self.dest, "with")).weights(fp(1)))
        self.assertEqual(self.weights(fp(1)), {fp(7): 3, fp(8): 1})

    def test_no_messages_is_for_a_fetch_only(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            FC.main(["--bucket", BUCKET, "--print-commit", "--no-messages"])
        self.assertEqual(caught.exception.code, 2)

    # ── #8230: only builds that graded a run supply objects other than alternates. ──

    SLACK_NIGHTLY = {"name": "ci-kube-agents-eval-nightly-slack", "mode": "next", "forge": "github"}

    def test_a_build_that_graded_no_run_supplies_no_messages_variants_or_slots(self):
        answer = f"answers/{fp(1)}.json"
        kept = [f"slots/{fp(2)}.json", f"variants/{fp(3)}-{'a' * 16}.json", f"messages/{'b' * 16}.json"]
        ungraded = [f"slots/{fp(4)}.json", f"variants/{fp(5)}-{'c' * 16}.json", f"messages/{'d' * 16}.json"]
        self.targets[kept[0]] = self.targets[ungraded[0]] = fp(1)
        self.objects(VERSION, answer, *kept, *ungraded)
        self.record("100", 1, {VERSION: [answer, *kept]}, created=NOW - 7 * HOUR)
        # The Slack nightly records as the lane's mode and forge, newer, and never lists a run.
        self.record("300", 1, {VERSION: ungraded}, runs=(), created=NOW - 1 * HOUR, job=self.SLACK_NIGHTLY)
        self.record("300", 2, {VERSION: ungraded}, runs=(), created=NOW, job=self.SLACK_NIGHTLY)
        original = FC.default_run
        FC.default_run = self.bucket
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION], clock=lambda: NOW)
        finally:
            FC.default_run = original
        summary = json.loads(out.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(summary["fetched"], {"answers": 1, "slots": 1, "variants": 1, "messages": 1})
        for name in ungraded:
            self.assertFalse(os.path.exists(FC.object_path(self.dest, name)), name)
        self.assertEqual(summary[FC.SUMMARY_UNGRADED_BUILD], {"slots": 1, "variants": 1, "messages": 1},
                         "each object once, however many of the build's records confirmed it")
        self.assertEqual((summary["records"], summary["builds"], summary["objects"]), (3, 2, 4))

    def test_an_ungraded_builds_newer_messages_leave_a_graded_builds_older_one_its_room(self):
        graded_message, *newer = [f"messages/{n:016x}.json" for n in (1, 2, 3)]
        self.objects(VERSION, graded_message, *newer, content="x" * 100)
        self.record("100", 1, {VERSION: [graded_message]}, created=NOW - 10 * HOUR)
        self.record("300", 1, {VERSION: newer}, runs=(), created=NOW - 1 * HOUR, job=self.SLACK_NIGHTLY)
        # Room for one message: newest first would have given it to the ungraded build.
        result = self.fetcher(max_message_bytes=FC.disk_cost(100)).fetch(self.dest)
        self.assertEqual(result.by_kind, {"messages": 1})
        self.assertTrue(os.path.isfile(FC.object_path(self.dest, graded_message)))
        self.assertEqual(result.left_out, {})
        self.assertEqual(result.ungraded_build, {"messages": 2})

    def test_an_object_an_ungraded_and_a_graded_build_both_confirmed_comes_in(self):
        message = f"messages/{'b' * 16}.json"
        self.objects(VERSION, message)
        self.record("100", 1, {VERSION: [message]}, created=NOW - 10 * HOUR)
        self.record("300", 1, {VERSION: [message]}, runs=(), created=NOW - 1 * HOUR, job=self.SLACK_NIGHTLY)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.by_kind, {"messages": 1})
        self.assertEqual(result.ungraded_build, {})

    def test_a_build_whose_newest_record_lists_no_runs_still_supplies_objects_when_an_older_one_does(self):
        # publish_cache.py rebuilds `runs` each pass; a pass that can't read its verdicts lists none.
        first, last = f"messages/{'b' * 16}.json", f"messages/{'c' * 16}.json"
        self.objects(VERSION, first, last)
        self.record("202", 1, {VERSION: [first]}, created=NOW - 2 * HOUR)
        self.record("202", 2, {VERSION: [last]}, runs=(), created=NOW)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.by_kind, {"messages": 2})
        self.assertEqual(result.ungraded_build, {})

    def test_the_default_message_budget_is_the_lanes(self):
        # hack/ci-env.sh passes REPLAY_LANE_MESSAGE_MAX_BYTES; the default is the same figure.
        env = (pathlib.Path(__file__).resolve().parents[1] / "ci-env.sh").read_text(encoding="utf-8")
        m = re.search(r"^readonly REPLAY_LANE_MESSAGE_MAX_BYTES=\$\(\((\d+) \* 1024 \* 1024\)\)$", env, re.MULTILINE)
        self.assertIsNotNone(m, "REPLAY_LANE_MESSAGE_MAX_BYTES moved or changed shape")
        self.assertEqual(int(m.group(1)) * 1024 * 1024, FC.DEFAULT_MAX_MESSAGE_BYTES)
        self.assertIn('--max-message-bytes "${REPLAY_LANE_MESSAGE_MAX_BYTES}"', env)

    def test_the_message_budget_defaults_to_512_mib_through_the_cli_and_the_class(self):
        # lapis2002's ask: the default itself, not only its agreement with hack/ci-env.sh.
        self.assertEqual(FC.DEFAULT_MAX_MESSAGE_BYTES, 512 * 1024 * 1024)
        self.assertEqual(self.fetcher().max_message_bytes, FC.DEFAULT_MAX_MESSAGE_BYTES)
        seen = {}
        original_fetcher, original_run = FC.Fetcher, FC.default_run

        class Capturing(FC.Fetcher):
            def __init__(self, **kwargs):
                seen.update(kwargs)
                super().__init__(**kwargs)

        FC.Fetcher, FC.default_run = Capturing, self.bucket
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION], clock=lambda: NOW)
        finally:
            FC.Fetcher, FC.default_run = original_fetcher, original_run
        self.assertEqual(seen["max_message_bytes"], FC.DEFAULT_MAX_MESSAGE_BYTES)

    def test_the_newest_records_answers_come_first(self):
        old, new = f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"
        self.objects(VERSION, old, new)
        self.record("100", 1, {VERSION: [old]}, created=NOW - 10)
        self.record("101", 1, {VERSION: [new]})
        result = self.fetcher(max_bytes=FC.disk_cost(100)).fetch(self.dest)
        self.assertEqual(os.listdir(os.path.join(self.dest, "answers")), [f"{fp(2)}.json"])
        self.assertEqual(result.left_out, {"answers": 1})

    def test_a_slot_whose_answer_was_left_out_is_left_out(self):
        slot = f"slots/{fp(10)}.json"
        self.targets[slot] = fp(1)
        self.objects(VERSION, f"answers/{fp(1)}.json", slot)
        too_big = FC.DEFAULT_MAX_BYTES + 1
        self.record("101", 1, {VERSION: [(f"answers/{fp(1)}.json", too_big, ""), slot]})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.left_out, {"answers": 1, "slots": 1})
        self.assertEqual(result.left_out_bytes, {"answers": FC.disk_cost(too_big),
                                                 "slots": FC.disk_cost(self.sizes[slot])})
        self.assertEqual(result.disk, 0)
        self.assertFalse(os.path.exists(os.path.join(self.dest, "slots")))

    def test_a_slot_whose_answer_did_not_arrive_is_removed(self):
        slot = f"slots/{fp(10)}.json"
        self.targets[slot] = fp(1)
        self.objects(VERSION, f"answers/{fp(2)}.json", slot)
        # The record names the slot's answer, but the object has expired.
        self.record("101", 1, {VERSION: [(f"answers/{fp(1)}.json", 10, ""), f"answers/{fp(2)}.json", slot]})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.removed, {"slots": 1})
        self.assertFalse(os.path.exists(os.path.join(self.dest, "slots", f"{fp(10)}.json")))

    def test_a_copy_larger_than_its_record_is_costed_at_its_real_size(self):
        big = "x" * (3 * FC.DISK_BLOCK_BYTES)
        self.objects(VERSION, f"answers/{fp(1)}.json", content=big)
        self.objects(VERSION, f"answers/{fp(2)}.json")
        self.record("101", 1, {VERSION: [(f"answers/{fp(1)}.json", 10, ""), (f"answers/{fp(2)}.json", 10, "")]})
        result = self.fetcher(max_bytes=2 * FC.disk_cost(10)).fetch(self.dest)
        self.assertEqual(result.removed, {"answers": 1})
        self.assertEqual(result.downloaded, 1)

    def test_disk_cost_rounds_to_blocks_and_counts_the_entry(self):
        self.assertEqual(FC.disk_cost(0), FC.FILE_OVERHEAD_BYTES)
        self.assertEqual(FC.disk_cost(1), FC.DISK_BLOCK_BYTES + FC.FILE_OVERHEAD_BYTES)
        self.assertEqual(FC.disk_cost(FC.DISK_BLOCK_BYTES + 1), 2 * FC.DISK_BLOCK_BYTES + FC.FILE_OVERHEAD_BYTES)

    def test_an_object_expired_since_its_record_is_skipped(self):
        self.objects(VERSION, f"answers/{fp(1)}.json")
        self.record("101", 1, {VERSION: [f"answers/{fp(1)}.json", (f"answers/{fp(2)}.json", 10, "")]})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual((result.objects, result.downloaded), (2, 1))

    def test_an_empty_bucket_lists_empty_and_a_failed_listing_says_so(self):
        self.bucket.ls_result = (1, b"ERROR: (gcloud.storage.ls) One or more URLs matched no objects.")
        self.assertEqual(self.fetcher().fetch(self.dest).records, 0)
        for result, cls in (((1, b"ERROR: 403 caller does not have storage.objects.list access to gs://b"),
                             "list_failed_permission_denied"),
                            ((1, b"ERROR: (gcloud.storage.ls) Your credentials are invalid. Please run reauthenticate"),
                             "list_failed_unauthenticated"),
                            (None, "list_failed")):
            with self.subTest(cls=cls):
                self.bucket.ls_result = result
                with self.assertRaises(FC.ListFailed) as raised:
                    self.fetcher().fetch(self.dest)
                self.assertEqual(raised.exception.args[0], cls)

    def test_main_names_a_failed_listing_and_reads_an_empty_one_as_empty(self):
        import contextlib
        import io
        for result, error in (((1, b"ERROR: 403 AccessDenied on gs://secret-bucket-name"), "list_failed_permission_denied"),
                              ((1, b"ERROR: One or more URLs matched no objects."), None),
                              (("ok",), None)):
            with self.subTest(error=error, result=result[0]):
                self.bucket.ls_result = result
                original = FC.default_run
                FC.default_run = self.bucket
                out = io.StringIO()
                try:
                    with contextlib.redirect_stdout(out):
                        status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION],
                                         clock=lambda: NOW)
                finally:
                    FC.default_run = original
                summary = json.loads(out.getvalue())
                self.assertEqual(summary.get("error"), error)
                self.assertEqual(status, 1, "nothing to replay either way")
                self.assertNotIn("secret-bucket-name", out.getvalue())
                if error is None:
                    self.assertEqual(summary["records"], 0)

    def test_runs_come_from_records_back_to_the_lifecycle_and_objects_from_the_window(self):
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        old_runs = [{"case": "a", "rep": 1, "outcome": "pass"}]
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, runs=old_runs[:0], created=NOW - 48 * HOUR)
        self.record("100", 2, {VERSION: []}, runs=old_runs, created=NOW - 47 * HOUR)
        self.record("99", 1, {}, runs=old_runs, created=NOW - 40 * 24 * HOUR)
        self.record("101", 1, {VERSION: [f"answers/{fp(2)}.json"]}, runs=old_runs)
        result = self.fetcher(max_age_hours=30).fetch(self.dest, self.runs_out)
        self.assertEqual(os.listdir(os.path.join(self.dest, "answers")), [f"{fp(2)}.json"], "objects: the window only")
        self.assertEqual((result.records, result.verdict_records), (1, 1))
        with open(self.runs_out) as handle:
            runs = json.load(handle)
        self.assertEqual(sorted(runs), ["100", "101"], "build 99 is past the lifecycle")
        self.assertEqual(runs["100"], old_runs, "an older build's newest record")
        self.assertEqual([k for k in self.bucket.copied if "builds/100/" in k],
                         ["replay-cache/builds/100/publish-2.json"], "one record per older build: its newest")

    def test_the_real_runner_hands_back_a_failed_listing_for_the_fetcher_to_class(self):
        import sys
        failing = [sys.executable, "-c", "import sys; sys.stderr.write('matched no objects'); sys.exit(1)"]
        proc = FC.default_run("list_records", failing, 30)
        self.assertEqual((proc.returncode, proc.stderr), (1, b"matched no objects"))
        self.assertIsNone(FC.default_run("upload", failing, 30), "other kinds still fail as None")

    def test_only_records_of_the_lanes_mode_and_forge_give_objects(self):
        names = {key: f"answers/{fp(n)}.json" for n, key in enumerate(("github-next", "gitlab", "today", "old"), 1)}
        self.objects(VERSION, *names.values())
        runs = [{"case": "a", "rep": 1, "outcome": "pass"}]
        self.record("101", 1, {VERSION: [names["github-next"]]}, runs=runs)
        self.record("102", 1, {VERSION: [names["gitlab"]]}, runs=runs,
                    job={"name": "ci-kube-agents-eval-nightly-gitlab", "mode": "today", "forge": "gitlab"})
        self.record("103", 1, {VERSION: [names["today"]]}, runs=runs,
                    job={"name": "ci-kube-agents-eval-nightly-today", "mode": "today", "forge": "github"})
        self.record("104", 1, {VERSION: [names["old"]]}, runs=runs, job=None)
        result = self.fetcher().fetch(self.dest, self.runs_out)
        self.assertEqual(os.listdir(os.path.join(self.dest, "answers")), [f"{fp(1)}.json"])
        self.assertEqual(result.other_job_records, 3, "a record naming no job counts as another job's")
        with open(self.runs_out) as handle:
            self.assertEqual(sorted(json.load(handle)), ["101", "102", "103", "104"], "verdicts from every record")
        gitlab = self.fetcher(mode="today", forge="gitlab").fetch(os.path.join(self.dest, "gl"))
        self.assertEqual(gitlab.downloaded, 1)

    def test_another_jobs_record_with_a_name_outside_the_layout_still_refuses(self):
        self.record("102", 1, {VERSION: [("answers/../x.json", 1, "")]},
                    job={"name": "gl", "mode": "today", "forge": "gitlab"})
        with self.assertRaises(FC.Refused):
            self.fetcher().fetch(self.dest)

    def test_a_build_with_a_dot_is_a_record_like_any_other(self):
        self.objects(VERSION, f"answers/{fp(1)}.json")
        self.record("101.2", 1, {VERSION: [f"answers/{fp(1)}.json"]})
        self.assertEqual(self.fetcher().fetch(self.dest).builds, ["101.2"])


def _runs(*cases):
    return [{"case": case, "rep": 1, "outcome": "pass"} for case in cases]


class CasesFilterTest(FetchTest):
    """--cases: a pull request's replay fetches only from builds that graded a listed case."""

    def _main(self, *extra):
        original = FC.default_run
        FC.default_run = self.bucket
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION, *extra],
                                 clock=lambda: NOW)
        except SystemExit as exc:
            status = exc.code
        finally:
            FC.default_run = original
        return status, out.getvalue(), err.getvalue()

    def test_only_builds_that_graded_a_listed_case_give_objects_and_weights(self):
        a, b, c = f"alts/{fp(1)}-{fp(7)}.json", f"alts/{fp(1)}-{fp(8)}.json", f"alts/{fp(2)}-{fp(9)}.json"
        self.objects(VERSION, a, b, c)
        # Build 100 graded "probe-a": its answers and its count come in.
        self.record("100", 1, {VERSION: [a, b]}, runs=_runs("probe-a", "other"),
                    produced={VERSION: {fp(1): [fp(7), fp(8)]}}, counts={VERSION: {fp(1): {fp(7): 2, fp(8): 1}}})
        # Build 101 graded only other cases: neither its own answer nor its count of fp(7).
        self.record("101", 1, {VERSION: [a, c]}, runs=_runs("other", "another"),
                    produced={VERSION: {fp(1): [fp(7)], fp(2): [fp(9)]}},
                    counts={VERSION: {fp(1): {fp(7): 5}, fp(2): {fp(9): 1}}})
        result = self.fetcher(cases=["probe-a", "probe-b"]).fetch(self.dest)
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "alts"))), [fp(1)])
        self.assertEqual(self.weights(fp(1)), {fp(7): 2, fp(8): 1}, "build 101's count stays out")
        self.assertEqual((result.case_builds, result.other_case_records), (["100"], 1))
        unfiltered = self.fetcher().fetch(os.path.join(self.dest, "all"))
        self.assertEqual(unfiltered.by_kind["alts"], 3, "without --cases every build counts")

    def test_a_build_is_kept_when_any_of_its_in_window_records_lists_the_case(self):
        older, newer = f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"
        self.objects(VERSION, older, newer)
        # The case's run is graded in the second call; the first record's objects come in too.
        self.record("100", 1, {VERSION: [older]}, runs=_runs("other"), created=NOW - HOUR)
        self.record("100", 2, {VERSION: [newer]}, runs=_runs("other", "probe-a"))
        result = self.fetcher(cases=["probe-a"]).fetch(self.dest)
        self.assertEqual(result.downloaded, 2)
        self.assertEqual(result.other_case_records, 0)

    def test_no_build_of_a_listed_case_fetches_nothing_and_exits_1(self):
        self.objects(VERSION, f"answers/{fp(1)}.json")
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, runs=_runs("other"))
        status, out, _ = self._main("--cases", "probe-a")
        summary = json.loads(out)
        self.assertEqual(status, 1)
        self.assertEqual((summary["cases"], summary["case_builds"], summary["other_case_records"]), (["probe-a"], 0, 1))
        self.assertFalse(FC.answers_arrived(self.dest))

    def test_a_run_case_that_is_not_a_string_matches_nothing(self):
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        odd = [{"case": ["probe-a"], "rep": 1, "outcome": "pass"}, {"case": {"probe-a": 1}, "rep": 1, "outcome": "pass"},
               {"case": None, "rep": 1, "outcome": "pass"}]
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, runs=odd)
        self.record("101", 1, {VERSION: [f"answers/{fp(2)}.json"]}, runs=odd + _runs("probe-a"))
        result = self.fetcher(cases=["probe-a"]).fetch(self.dest)
        self.assertEqual((result.case_builds, result.downloaded), (["101"], 1))

    def test_the_summary_names_the_cases_and_the_builds_kept(self):
        self.objects(VERSION, f"answers/{fp(1)}.json")
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, runs=_runs("probe-b"))
        status, out, _ = self._main("--cases", " probe-b,probe-a,probe-b ")
        summary = json.loads(out)
        self.assertEqual(status, 0)
        self.assertEqual((summary["cases"], summary["case_builds"]), (["probe-a", "probe-b"], 1))
        status, out, _ = self._main()
        self.assertNotIn("cases", json.loads(out), "without --cases the summary is what it was")

    def test_an_empty_or_malformed_list_is_refused_never_read_as_every_case(self):
        for value in ("", ",", "probe-a,", "probe a", "../x", "probe-a,probe/b", ".probe", "p" * 81):
            with self.subTest(value=value):
                status, _, err = self._main("--cases", value)
                self.assertEqual(status, 2)
                self.assertIn("--cases", err)
        status, _, err = self._main("--cases", "probe-a", "--print-commit")
        self.assertEqual(status, 2)

    def test_the_filter_still_refuses_a_name_outside_the_layout_in_a_build_it_leaves_out(self):
        self.record("101", 1, {VERSION: [("answers/../x.json", 1, "")]}, runs=_runs("other"))
        with self.assertRaises(FC.Refused):
            self.fetcher(cases=["probe-a"]).fetch(self.dest)

    def test_the_case_shape_is_the_proxys(self):
        import replay_proxy
        self.assertEqual(FC.CASE_ID_RE.pattern, f"^{replay_proxy.CASE_ID_RE.pattern}\\Z")


COMMIT_A, COMMIT_B, COMMIT_C = "a" * 40, "b" * 40, "c" * 40


class PrintCommitTest(FetchTest):
    """--print-commit: the commit the newest night of the lane's mode and forge ran, or nothing."""

    def job(self, commit, **overrides):
        job = dict(self.NEXT_GITHUB, commit=commit)
        job.update(overrides)
        return job

    def main(self, *extra):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        original = FC.default_run
        FC.default_run = self.bucket
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = FC.main(["--bucket", BUCKET, "--print-commit", *extra], clock=lambda: NOW)
        finally:
            FC.default_run = original
        return status, out.getvalue(), err.getvalue()

    def test_it_prints_the_newest_nights_commit_at_any_version(self):
        # Last night (builds 100, 101, one still publishing hours later), tonight
        # (200, 201, answers at another normalizer version than this checkout's),
        # and a night past the window.
        self.record("150", 1, {}, created=NOW - 40 * HOUR, job=self.job("f" * 40))
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 26 * HOUR, job=self.job(COMMIT_A))
        self.record("100", 2, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 20 * HOUR, job=self.job(COMMIT_A))
        self.record("101", 1, {}, created=NOW - 25 * HOUR, job=self.job(COMMIT_A))
        self.record("200", 1, {OTHER_VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("201", 1, {}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B))
        night = self.fetcher(max_age_hours=30).night_commit()
        self.assertEqual((night.commit, night.builds, night.commit_builds), (COMMIT_B, ["200", "201"],
                                                                             {COMMIT_B: ["200", "201"]}))
        self.assertEqual(night.answers, {}, "one commit: no answers need counting")
        self.assertEqual(sorted(self.bucket.copied),
                         [f"replay-cache/builds/{b}/publish-{ms}.json" for b, ms in
                          (("100", 2), ("101", 1), ("200", 1), ("201", 1))],
                         "each young build's newest record, and nothing else")
        status, out, err = self.main()
        self.assertEqual((status, out), (0, COMMIT_B + "\n"))
        self.assertNotIn("commits;", err)

    def test_two_commits_in_one_night_print_the_one_with_the_most_answers_and_say_so(self):
        self.targets[f"slots/{fp(9)}.json"] = fp(1)
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json", f"slots/{fp(9)}.json"]},
                    created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("200", 2, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 2 * HOUR, job=self.job(COMMIT_B))
        # The newer build, but fewer answers: one, confirmed twice.
        self.record("201", 1, {VERSION: [f"answers/{fp(5)}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_C))
        self.record("201", 2, {VERSION: [f"answers/{fp(5)}.json"]}, created=NOW, job=self.job(COMMIT_C))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.answers), (COMMIT_B, {COMMIT_B: 2, COMMIT_C: 1}))
        self.assertIn("replay-cache/builds/200/publish-1.json", self.bucket.copied, "contested: every record read")
        status, out, err = self.main()
        self.assertEqual((status, out), (0, COMMIT_B + "\n"))
        self.assertIn(f"name 2 commits; printing {COMMIT_B}", err)

    def test_a_rerun_from_earlier_in_the_day_is_not_tonights_night(self):
        # A Deck rerun of a nightly 11 hours before tonight's shards records under
        # its own (older) commit, with more answers; it is not part of tonight.
        self.record("190", 1, {VERSION: [f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"]},
                    created=NOW - 12 * HOUR, job=self.job(COMMIT_C))
        self.record("200", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds), (COMMIT_B, ["200"]))

    # The nightly schedule's eight shards, each its own job (#8230).
    SHARDS = tuple(f"ci-kube-agents-eval-nightly-{s}" for s in
                   ("main-a", "main-b", "main-c", "main-d", "main-e", "writers", "writers-b", "writers-c"))

    def shards(self, first, commit, start, shards=SHARDS, ungraded=()):
        """One night: a build per shard named `first`, `first`+1, ..., starting a minute apart from `start`.

        A shard in `ungraded` has written a record but not yet graded a run.
        """
        builds = []
        for i, shard in enumerate(shards):
            build = str(int(first) + i)
            self.record(build, 1, {VERSION: [f"answers/{fp(int(build))}.json"]}, created=start + 60 * i,
                        runs=() if shard in ungraded else GRADED, job=self.job(commit, name=shard))
            builds.append(build)
        return builds

    def night_file(self, **fetcher):
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        self.fetcher(**fetcher).fetch(self.dest, None, night_out)
        with open(night_out) as handle:
            return json.load(handle)

    def chosen(self, hours=30):
        """The night --print-commit chooses, after checking --night-out writes the same builds."""
        night = self.fetcher(max_age_hours=hours).night_commit()
        self.assertEqual(self.night_file(max_age_hours=hours)["builds"], night.builds,
                         "--night-out and --print-commit choose the same night")
        return night

    def test_a_rerun_of_one_shard_after_the_night_does_not_take_over(self):
        # Last night ran every shard on A; one of them was rerun from Deck this
        # afternoon on a newer main, B, and graded runs.
        night = self.shards("100", COMMIT_A, NOW - 14 * HOUR)
        self.shards("300", COMMIT_B, NOW - 2 * HOUR, shards=self.SHARDS[1:2])
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.builds, chosen.commit_builds), (COMMIT_A, night, {COMMIT_A: night}))
        status, out, _ = self.main()
        self.assertEqual((status, out), (0, COMMIT_A + "\n"))

    def test_a_rerun_of_most_shards_takes_over_and_of_half_does_not(self):
        for count, wins in ((5, True), (4, False)):
            with self.subTest(shards=count):
                self.bucket.created.clear()
                last = self.shards("100", COMMIT_A, NOW - 14 * HOUR)
                rerun = self.shards("300", COMMIT_B, NOW - 3 * HOUR, shards=self.SHARDS[:count])
                chosen = self.chosen()
                self.assertEqual((chosen.commit, chosen.builds),
                                 (COMMIT_B, rerun) if wins else (COMMIT_A, last))

    def test_tonight_takes_over_once_most_of_its_shards_have_graded_a_run(self):
        # Last night on A; tonight's shards on B started at 00:20, and at the
        # first look only four of eight have reached a first verdict.
        last = self.shards("100", COMMIT_A, NOW - 25 * HOUR)
        tonight = self.shards("200", COMMIT_B, NOW - 1 * HOUR, ungraded=self.SHARDS[4:])
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.builds), (COMMIT_A, last), "half is not most")
        self.record(tonight[4], 2, {}, created=NOW, job=self.job(COMMIT_B, name=self.SHARDS[4]))
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.builds), (COMMIT_B, tonight[:5]))

    def test_a_night_missing_two_shards_takes_over(self):
        # As on 2026-11-20: six of eight shards graded a run.
        self.shards("100", COMMIT_A, NOW - 25 * HOUR)
        tonight = self.shards("200", COMMIT_B, NOW - 5 * HOUR, shards=self.SHARDS[:6])
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.builds, chosen.passed_over_builds), (COMMIT_B, tonight, []))

    def test_a_one_shard_rerun_loses_while_the_older_night_ages_out_shard_by_shard(self):
        # Last night's builds leave the window one by one; seven are gone and
        # only Z's is left. Tonight ran every shard; Z was then rerun alone.
        # Measured against the whole window's jobs, the rerun is one of eight.
        old = self.shards("100", COMMIT_A, NOW - 40 * HOUR)
        self.record(old[2], 2, {}, created=NOW - 29 * HOUR, job=self.job(COMMIT_A, name=self.SHARDS[2]))
        tonight = self.shards("200", COMMIT_B, NOW - 14 * HOUR)
        self.shards("300", COMMIT_C, NOW - 2 * HOUR, shards=self.SHARDS[2:3])
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.builds, chosen.passed_over_builds), (COMMIT_B, tonight, ["300"]))
        # With tonight not in the window yet, the shrunken night and the rerun
        # are one job each: the rerun is the newest night with most of them.
        self.bucket.created.clear()
        self.shards("100", COMMIT_A, NOW - 40 * HOUR)
        self.record(old[2], 2, {}, created=NOW - 29 * HOUR, job=self.job(COMMIT_A, name=self.SHARDS[2]))
        self.shards("300", COMMIT_C, NOW - 2 * HOUR, shards=self.SHARDS[2:3])
        self.assertEqual(self.chosen().commit, COMMIT_C, "known limit: no full night left in the window")

    def test_with_no_night_of_most_shards_the_one_with_the_most_wins_the_older_on_a_tie(self):
        # Tonight has graded nothing yet; last night has aged down to its build
        # on shard A, and a Deck rerun of shard B came after it. One job each:
        # what is left of last night stays, and the summary says no night had most.
        self.record("100", 1, {}, created=NOW - 40 * HOUR, job=self.job(COMMIT_A, name=self.SHARDS[0]))
        self.record("100", 2, {}, created=NOW - 29 * HOUR, job=self.job(COMMIT_A, name=self.SHARDS[0]))
        self.record("300", 1, {}, created=NOW - 10 * HOUR, job=self.job(COMMIT_B, name=self.SHARDS[1]))
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.passed_over_builds, chosen.no_majority), (COMMIT_A, ["300"], True))
        _, out, err = self.main("--max-age-hours", "30")
        self.assertEqual(out, COMMIT_A + "\n")
        self.assertIn('"no_majority": true', err)
        # Different counts: the night with more jobs wins, newer or not.
        self.bucket.created.clear()
        older = self.shards("100", COMMIT_A, NOW - 25 * HOUR, shards=self.SHARDS[:3])
        self.shards("200", COMMIT_B, NOW - 14 * HOUR, shards=self.SHARDS[3:5])
        self.shards("300", COMMIT_C, NOW - 2 * HOUR, shards=self.SHARDS[5:6])
        chosen = self.chosen()
        self.assertEqual((chosen.builds, chosen.no_majority), (older, True))
        self.bucket.created.clear()
        self.shards("100", COMMIT_A, NOW - 14 * HOUR)
        self.shards("300", COMMIT_B, NOW - 2 * HOUR, shards=self.SHARDS[:1])
        self.assertNotIn("no_majority", self.main()[2], "a night of most shards: nothing to say")

    def test_missing_jobs_are_the_windows_not_only_the_chosen_nights(self):
        # Tonight graded six of eight and is chosen; a rerun of one shard came
        # after. The rerun lacks seven of the window's eight jobs, two of
        # which tonight lacks too.
        self.shards("100", COMMIT_A, NOW - 25 * HOUR)
        self.shards("200", COMMIT_B, NOW - 10 * HOUR, shards=self.SHARDS[:6])
        self.shards("300", COMMIT_C, NOW - 1 * HOUR, shards=self.SHARDS[:1])
        chosen = self.chosen()
        self.assertEqual((chosen.commit, chosen.passed_over_builds, chosen.missing_jobs),
                         (COMMIT_B, ["300"], list(self.SHARDS[1:])))

    def test_a_builds_job_comes_from_its_newest_record_only(self):
        # Tonight's builds 300-303 name four of the eight shards, and build
        # 304's newest record names one of those again. Its older record names
        # a fifth, which would make most of them, but only the newest counts.
        last = self.shards("100", COMMIT_A, NOW - 25 * HOUR)
        self.shards("300", COMMIT_B, NOW - 3 * HOUR, shards=self.SHARDS[:4])
        self.record("304", 1, {}, created=NOW - 2 * HOUR, job=self.job(COMMIT_B, name=self.SHARDS[4]))
        self.record("304", 2, {}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B, name=self.SHARDS[3]))
        chosen = self.chosen()
        self.assertEqual((chosen.builds, chosen.missing_jobs), (last, list(self.SHARDS[4:])))

    def test_a_full_night_after_a_passed_over_one_leaves_the_summary_silent(self):
        self.shards("100", COMMIT_A, NOW - 25 * HOUR)
        self.shards("200", COMMIT_B, NOW - 18 * HOUR, shards=self.SHARDS[1:2])
        tonight = self.shards("300", COMMIT_C, NOW - 5 * HOUR)
        chosen = self.chosen()
        self.assertEqual((chosen.builds, chosen.passed_over_builds, chosen.missing_jobs), (tonight, [], []))
        _, _, err = self.main("--max-age-hours", "30")
        self.assertNotIn("passed_over_builds", err)

    def test_a_night_that_adds_a_shard_takes_over(self):
        self.shards("100", COMMIT_A, NOW - 25 * HOUR, shards=self.SHARDS[:7])
        tonight = self.shards("200", COMMIT_B, NOW - 5 * HOUR)
        self.assertEqual(self.chosen().builds, tonight)

    def test_a_build_naming_no_job_counts_for_no_job(self):
        # A newer night of builds whose records name no job names none of the
        # window's jobs, so it does not take over; nameless builds alone still
        # form a night, and the newest wins.
        last = self.shards("100", COMMIT_A, NOW - 14 * HOUR)
        self.record("300", 1, {}, created=NOW - 2 * HOUR, job={**self.job(COMMIT_B), "name": ""})
        self.assertEqual(self.chosen().builds, last)
        self.bucket.created.clear()
        self.record("100", 1, {}, created=NOW - 14 * HOUR, job={**self.job(COMMIT_A), "name": ""})
        self.record("300", 1, {}, created=NOW - 2 * HOUR, job={**self.job(COMMIT_B), "name": ""})
        self.assertEqual(self.chosen().commit, COMMIT_B)
        # A nameless build adds nothing to the jobs a night is measured against.
        self.bucket.created.clear()
        self.record("100", 1, {}, created=NOW - 14 * HOUR, job={**self.job(COMMIT_A), "name": ""})
        self.record("101", 1, {}, created=NOW - 14 * HOUR, job=self.job(COMMIT_A, name=self.SHARDS[0]))
        tonight = self.shards("300", COMMIT_B, NOW - 2 * HOUR, shards=self.SHARDS[:1])
        self.assertEqual(self.chosen().builds, tonight)

    def test_shards_join_a_night_while_each_starts_within_the_span_of_the_one_before(self):
        # The third shard waited for a pool project: 7 hours after the first,
        # but 3.5 after the second, so all three are one night.
        for i, offset in enumerate((0, 3.5, 7)):
            self.record(str(200 + i), 1, {}, created=NOW - (12 - offset) * HOUR,
                        job=self.job(COMMIT_B, name=self.SHARDS[i]))
        self.assertEqual(self.chosen().builds, ["200", "201", "202"])
        # A rerun of one shard exactly the span after the last start joins the
        # night; a second later it is a night of its own, passed over.
        last = NOW - 5 * HOUR
        for name, created, builds, passed in (
                ("at the span", last + FC.NIGHT_SPAN_HOURS * HOUR, ["200", "201", "202", "300"], []),
                ("past the span", last + FC.NIGHT_SPAN_HOURS * HOUR + 1, ["200", "201", "202"], ["300"])):
            with self.subTest(name):
                self.record("300", 1, {}, created=created, job=self.job(COMMIT_B, name=self.SHARDS[0]))
                night = self.chosen()
                self.assertEqual((night.builds, night.passed_over_builds), (builds, passed))

    def test_the_summary_names_a_newer_night_passed_over_and_the_jobs_it_lacked(self):
        self.shards("100", COMMIT_A, NOW - 14 * HOUR)
        self.shards("300", COMMIT_B, NOW - 2 * HOUR, shards=self.SHARDS[1:2])
        status, out, err = self.main()
        self.assertEqual((status, out), (0, COMMIT_A + "\n"))
        summary = json.loads(err.splitlines()[0])
        self.assertEqual((summary["passed_over_builds"], summary["missing_jobs"]),
                         (["300"], sorted(set(self.SHARDS) - {self.SHARDS[1]})))
        self.bucket.created.clear()
        self.shards("100", COMMIT_A, NOW - 14 * HOUR)
        _, _, err = self.main()
        self.assertNotIn("passed_over_builds", err, "nothing passed over, nothing said")

    def test_an_answer_two_builds_of_one_commit_confirmed_counts_once(self):
        # Two shards of commit B both confirm fp(1); commit C confirms two answers.
        self.record("202", 1, {VERSION: [f"answers/{fp(5)}.json", f"answers/{fp(6)}.json"]},
                    created=NOW - 3 * HOUR, job=self.job(COMMIT_C))
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 2 * HOUR, job=self.job(COMMIT_B))
        self.record("201", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.answers), (COMMIT_C, {COMMIT_B: 1, COMMIT_C: 2}))

    def test_a_commit_with_more_alternates_but_fewer_keys_loses(self):
        # Commit C confirmed three alternates of one key; commit B one answer
        # each to two keys. Requests covered, not objects, decide.
        a, b, c = "a" * 64, "b" * 64, "c" * 64
        self.record("202", 1, {VERSION: [f"alts/{fp(5)}-{a}.json", f"alts/{fp(5)}-{b}.json",
                                         f"alts/{fp(5)}-{c}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_C))
        self.record("200", 1, {VERSION: [f"alts/{fp(1)}-{a}.json", f"answers/{fp(2)}.json"]},
                    created=NOW - 2 * HOUR, job=self.job(COMMIT_B))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.answers), (COMMIT_B, {COMMIT_B: 2, COMMIT_C: 1}))

    def test_no_commit_prints_nothing_and_exits_1(self):
        for name, records in (("empty bucket", ()),
                              ("records before the commit", (("200", None), ("201", ""))),
                              ("only last night named one", (("100", COMMIT_A), ("200", None)))):
            with self.subTest(name):
                self.bucket.created.clear()
                for build, commit in records:
                    job = dict(self.NEXT_GITHUB) if commit is None else self.job(commit)
                    created = NOW - 26 * HOUR if build == "100" else NOW
                    self.record(build, 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=created, job=job)
                if not records:
                    self.bucket.ls_result = (1, b"ERROR: One or more URLs matched no objects.")
                status, out, err = self.main()
                self.bucket.ls_result = ("ok",)
                self.assertEqual((status, out), (1, ""))
                self.assertIn("stays on main", err)

    def test_other_modes_and_forges_are_ignored(self):
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("300", 1, {VERSION: [f"answers/{fp(2)}.json", f"answers/{fp(3)}.json"]}, created=NOW,
                    job=self.job(COMMIT_C, name="ci-kube-agents-eval-nightly-gitlab", forge="gitlab"))
        self.record("301", 1, {VERSION: [f"answers/{fp(4)}.json"]}, created=NOW,
                    job=self.job(COMMIT_A, mode="today"))
        self.record("302", 1, {VERSION: [f"answers/{fp(5)}.json"]}, created=NOW, job=None)
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds, night.other_job_records), (COMMIT_B, ["200"], 3))
        status, out, _ = self.main()
        self.assertEqual((status, out), (0, COMMIT_B + "\n"))
        status, out, _ = self.main("--forge", "gitlab")
        self.assertEqual((status, out), (0, COMMIT_C + "\n"), "the lane's own mode and forge pick the night")

    def test_the_fetch_writes_the_newest_nights_builds_by_commit_as_print_commit_chose_them(self):
        # Last night on commit A (its answer still served), tonight's shards on
        # B (one publishing later), a rerun on C, and another forge's build.
        self.objects(VERSION, *(f"answers/{fp(i)}.json" for i in (1, 2, 3, 4)))
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 26 * HOUR, job=self.job(COMMIT_A))
        self.record("200", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("200", 2, {}, created=NOW, job=self.job(COMMIT_B))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 2 * HOUR, job=self.job(COMMIT_B))
        self.record("202", 1, {}, created=NOW - 1 * HOUR, job=self.job(COMMIT_C))
        self.record("300", 1, {VERSION: [f"answers/{fp(4)}.json"]}, created=NOW,
                    job=self.job(COMMIT_A, name="gl", mode="today", forge="gitlab"))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        result = self.fetcher(max_age_hours=30).fetch(self.dest, self.runs_out, night_out)
        night = self.fetcher(max_age_hours=30).night_commit()
        with open(night_out) as handle:
            written = json.load(handle)
        self.assertEqual(written, {"builds": ["200", "201", "202"],
                                   "commit_builds": {COMMIT_B: ["200", "201"], COMMIT_C: ["202"]}})
        self.assertEqual((written["builds"], written["commit_builds"]), (night.builds, night.commit_builds))
        self.assertEqual(result.night_commit_builds, written["commit_builds"])

    def test_a_malformed_commit_leaves_its_build_out_of_the_night_and_the_fetch_goes_on(self):
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 2 * HOUR, job=self.job("HEAD"))
        self.record("201", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        result = self.fetcher().fetch(self.dest, self.runs_out, night_out)
        self.assertEqual(result.downloaded, 2)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": ["200", "201"], "commit_builds": {COMMIT_B: ["201"]}})

    def test_records_without_a_commit_are_tolerated(self):
        # A night of records some of which predate the commit: they count for
        # nothing, the others decide. fetch() reads them as it always has.
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 2 * HOUR)
        self.record("201", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 1 * HOUR, job=self.job(COMMIT_B))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.uncommitted_builds), (COMMIT_B, 1))
        self.assertEqual(self.fetcher().fetch(self.dest).downloaded, 2)

    def test_a_record_out_of_shape_refuses_and_prints_nothing(self):
        for name, objects, commit in (("a commit that is not one", {}, "HEAD"),
                                      ("an uppercase commit", {}, "A" * 40),
                                      ("a name outside the layout at another version",
                                       {OTHER_VERSION: [("answers/../x.json", 1, "")]}, COMMIT_B)):
            with self.subTest(name):
                self.bucket.created.clear()
                self.record("200", 1, objects, job=self.job(commit))
                with self.assertRaises(FC.Refused):
                    self.fetcher().night_commit()
                status, out, err = self.main()
                self.assertEqual((status, out), (1, ""))
                self.assertIn('"refused"', err)

    def test_a_newer_build_that_graded_nothing_does_not_set_the_night(self):
        # The Slack nightly records as the lane's mode and forge every morning
        # with no runs, under a newer commit; the shards' commit still wins.
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 7 * HOUR, job=self.job(COMMIT_B))
        self.record("201", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 6 * HOUR, job=self.job(COMMIT_B))
        self.record("300", 1, {OTHER_VERSION: [f"answers/{fp(3)}.json"]}, runs=(), created=NOW - 1 * HOUR,
                    job=self.job(COMMIT_C, name="ci-kube-agents-eval-nightly-slack"))
        self.record("300", 2, {}, runs=(), created=NOW, job=self.job(COMMIT_C, name="ci-kube-agents-eval-nightly-slack"))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds, night.commit_builds), (COMMIT_B, ["200", "201"],
                                                                             {COMMIT_B: ["200", "201"]}))
        status, out, _ = self.main()
        self.assertEqual((status, out), (0, COMMIT_B + "\n"))

    def test_the_night_file_and_the_fetch_leave_out_a_build_that_graded_nothing(self):
        self.objects(VERSION, f"answers/{fp(1)}.json", f"answers/{fp(2)}.json")
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 7 * HOUR, job=self.job(COMMIT_B))
        self.record("300", 1, {VERSION: [f"answers/{fp(2)}.json"]}, runs=(), created=NOW - 1 * HOUR,
                    job=self.job(COMMIT_C, name="ci-kube-agents-eval-nightly-slack"))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        result = self.fetcher().fetch(self.dest, self.runs_out, night_out)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": ["200"], "commit_builds": {COMMIT_B: ["200"]}})
        self.assertEqual(os.listdir(os.path.join(self.dest, "answers")), [f"{fp(1)}.json"],
                         "only a build that graded a run supplies objects other than alternates")
        self.assertEqual(result.ungraded_build, {"answers": 1})
        with open(self.runs_out) as handle:
            self.assertEqual(json.load(handle), {"200": list(GRADED)},
                             "runs as before: a build with none never had an entry")
        self.assertEqual((result.records, result.builds), (2, ["300", "200"]), "its record still counts")

    def test_a_shard_whose_newest_record_graded_nothing_drops_out_and_its_siblings_set_the_night(self):
        # Shard 202 started last and has not reached its first verdict yet.
        self.record("200", 1, {}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("201", 1, {}, created=NOW - 2 * HOUR, job=self.job(COMMIT_B))
        self.record("202", 1, {}, runs=(), created=NOW - 1 * HOUR, job=self.job(COMMIT_C))
        self.record("202", 2, {}, runs=(), created=NOW, job=self.job(COMMIT_C))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds, night.commit_builds), (COMMIT_B, ["200", "201"],
                                                                             {COMMIT_B: ["200", "201"]}))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        self.fetcher().fetch(self.dest, None, night_out)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": ["200", "201"], "commit_builds": {COMMIT_B: ["200", "201"]}})

    def test_a_build_whose_newest_record_lists_no_runs_stays_out_of_the_night_file_whatever_its_older_ones_list(self):
        # publish_cache.py rebuilds `runs` from the verdicts on each pass, so a
        # build's newest record can list none where an older one listed some.
        self.record("200", 1, {}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
        self.record("202", 1, {}, created=NOW - 2 * HOUR, job=self.job(COMMIT_C))
        self.record("202", 2, {}, runs=(), created=NOW, job=self.job(COMMIT_C))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds, night.commit_builds), (COMMIT_B, ["200"], {COMMIT_B: ["200"]}))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        self.fetcher().fetch(self.dest, None, night_out)
        with open(night_out) as handle:
            written = json.load(handle)
        self.assertEqual((written["builds"], written["commit_builds"]), (night.builds, night.commit_builds))

    def test_an_older_graded_record_behind_an_unreadable_or_jobless_newest_one_does_not_set_the_night(self):
        for name, write_newest in (
                ("unreadable", lambda: self.bucket.put("replay-cache/builds/202/publish-2.json", "{not json", NOW)),
                ("names no job", lambda: self.record("202", 2, {}, created=NOW, job=None))):
            with self.subTest(name):
                self.bucket.created.clear()
                self.record("200", 1, {}, created=NOW - 3 * HOUR, job=self.job(COMMIT_B))
                self.record("202", 1, {}, created=NOW - 2 * HOUR, job=self.job(COMMIT_C))
                write_newest()
                night = self.fetcher().night_commit()
                self.assertEqual((night.builds, night.commit_builds), (["200"], {COMMIT_B: ["200"]}))
                night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
                self.fetcher().fetch(self.dest, None, night_out)
                with open(night_out) as handle:
                    written = json.load(handle)
                self.assertEqual((written["builds"], written["commit_builds"]), (night.builds, night.commit_builds))

    def test_no_build_that_graded_anything_prints_nothing_and_exits_1(self):
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json"]}, runs=(), created=NOW - 2 * HOUR,
                    job=self.job(COMMIT_B))
        self.record("300", 1, {}, runs=(), created=NOW, job=self.job(COMMIT_C, name="ci-kube-agents-eval-nightly-slack"))
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds, night.records), ("", [], 2))
        status, out, err = self.main()
        self.assertEqual((status, out), (1, ""))
        self.assertIn("stays on main", err)

    def test_print_commit_needs_no_dest_and_fetch_still_does(self):
        import contextlib
        import io
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            FC.main(["--bucket", BUCKET], clock=lambda: NOW)
        status, out, _ = self.main("--version", "bad")
        self.assertEqual((status, out), (1, ""), "a bad argument keeps stdout empty too")


class AncestorOfTest(unittest.TestCase):
    """--ancestor-of: the newest night whose commit is the given commit or an ancestor of it."""

    # FetchTest's fixtures without rerunning its tests.
    NEXT_GITHUB = FetchTest.NEXT_GITHUB
    setUp = FetchTest.setUp
    fetcher = FetchTest.fetcher
    record = FetchTest.record
    objects = FetchTest.objects
    job = PrintCommitTest.job
    main = PrintCommitTest.main

    @classmethod
    def setUpClass(cls):
        cls.repo = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.repo, ignore_errors=True)

        def git(*args):
            return subprocess.run(["git", "-C", cls.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                                   *args], check=True, capture_output=True, text=True).stdout.strip()

        def commit(message):
            git("commit", "--allow-empty", "-q", "-m", message)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "main")
        # base -> head on main; side branches off base, so it is no ancestor of head.
        cls.base = commit("base")
        cls.head = commit("head")
        git("switch", "-q", "-c", "side", cls.base)
        cls.side = commit("side")
        git("switch", "-q", "main")
        # Well-formed, but in no object store here (a shallow clone's missing history).
        cls.absent = "d" * 40

    def ancestry(self, target=None):
        return FC.GitAncestry.resolve(self.repo, target or self.head)

    def two_nights(self, tonight):
        """Last night on base, tonight's shards on `tonight`."""
        self.record("100", 1, {VERSION: [f"answers/{fp(1)}.json"]}, created=NOW - 26 * HOUR, job=self.job(self.base))
        self.record("200", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 2 * HOUR, job=self.job(tonight))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 1 * HOUR, job=self.job(tonight))

    def test_without_the_option_the_newest_night_wins_as_before(self):
        self.two_nights(self.side)
        night = self.fetcher(max_age_hours=30).night_commit()
        self.assertEqual((night.commit, night.builds), (self.side, ["200", "201"]))
        status, out, err = self.main("--max-age-hours", "30")
        self.assertEqual((status, out), (0, self.side + "\n"))
        self.assertNotIn("ancestor_of", err, "the summary is unchanged without the option")

    def test_a_newest_night_that_is_no_ancestor_gives_way_to_an_older_one(self):
        self.two_nights(self.side)
        night = self.fetcher(max_age_hours=30, ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.builds, night.not_ancestor_builds), (self.base, ["100"], 2))
        status, out, err = self.main("--max-age-hours", "30", "--ancestor-of", self.head, "--repo", self.repo)
        self.assertEqual((status, out), (0, self.base + "\n"))
        self.assertIn(f'"ancestor_of": "{self.head}"', err)

    def test_the_commit_itself_counts_as_an_ancestor(self):
        self.two_nights(self.head)
        status, out, _ = self.main("--max-age-hours", "30", "--ancestor-of", "HEAD", "--repo", self.repo)
        self.assertEqual((status, out), (0, self.head + "\n"), "HEAD resolves in --repo")

    def test_no_ancestor_night_prints_nothing_and_exits_1(self):
        self.record("200", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 1 * HOUR, job=self.job(self.side))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW, job=dict(self.NEXT_GITHUB))
        night = self.fetcher(ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.builds, night.not_ancestor_builds, night.unknown_ancestry_builds),
                         ("", [], 1, 1), "a build naming no commit can't be shown to be an ancestor")
        status, out, err = self.main("--ancestor-of", self.head, "--repo", self.repo)
        self.assertEqual((status, out), (1, ""))
        self.assertIn("nothing to anchor on", err)

    def test_the_search_is_bounded_by_the_window_and_says_so(self):
        # Tonight is on side; the ancestor night on base is 26 hours old.
        self.two_nights(self.side)
        for hours, status, commit in ((24, 1, ""), (30, 0, self.base)):
            with self.subTest(hours=hours):
                fetcher = self.fetcher(max_age_hours=hours, ancestry=self.ancestry())
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    got = FC.print_commit(fetcher)
                self.assertEqual((got, out.getvalue().strip()), (status, commit))
                message = f"with a record in the last {hours} hours ran an ancestor"
                self.assertEqual(message in err.getvalue(), not commit, err.getvalue())
                self.assertEqual("wider --max-age-hours" in err.getvalue(), not commit, err.getvalue())

    def test_a_contested_night_is_decided_among_its_ancestors_only(self):
        # Tonight names side (more answers) and head; only head descends to head.
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"]},
                    created=NOW - 2 * HOUR, job=self.job(self.side))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 1 * HOUR, job=self.job(self.head))
        self.assertEqual(self.fetcher().night_commit().commit, self.side, "without it, the most answers win")
        night = self.fetcher(ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.builds, night.commit_builds), (self.head, ["201"], {self.head: ["201"]}))
        # Both ancestors of head: the existing tie-break decides between them.
        self.bucket.created.clear()
        self.record("200", 1, {VERSION: [f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"]},
                    created=NOW - 2 * HOUR, job=self.job(self.base))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 1 * HOUR, job=self.job(self.head))
        night = self.fetcher(ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.answers), (self.base, {self.base: 2, self.head: 1}))

    def test_a_rerun_of_one_shard_on_an_ancestor_does_not_take_over_a_presubmits_anchor(self):
        # A presubmit on head: last night ran every shard on base; tonight's
        # full night is on side (no ancestor, so it neither wins nor counts);
        # then one shard was rerun on head itself, after both.
        shards = ("ci-kube-agents-eval-nightly-main-b", "ci-kube-agents-eval-nightly-main-c")
        for i, shard in enumerate(shards):
            self.record(str(100 + i), 1, {}, created=NOW - 25 * HOUR, job=self.job(self.base, name=shard))
            self.record(str(200 + i), 1, {}, created=NOW - 10 * HOUR, job=self.job(self.side, name=shard))
        self.record("300", 1, {}, created=NOW - 1 * HOUR, job=self.job(self.head, name=shards[0]))
        night = self.fetcher(max_age_hours=30, ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.builds, night.not_ancestor_builds), (self.base, ["100", "101"], 2))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        self.fetcher(max_age_hours=30, ancestry=self.ancestry()).fetch(self.dest, None, night_out)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": ["100", "101"], "commit_builds": {self.base: ["100", "101"]}})

    def test_a_commit_git_cannot_read_is_unknown_and_never_an_ancestor(self):
        self.two_nights(self.absent)
        night = self.fetcher(max_age_hours=30, ancestry=self.ancestry()).night_commit()
        self.assertEqual((night.commit, night.unknown_ancestry_builds, night.not_ancestor_builds), (self.base, 2, 0))
        status, out, err = self.main("--max-age-hours", "30", "--ancestor-of", self.head, "--repo", self.repo)
        self.assertEqual((status, out), (0, self.base + "\n"))
        self.assertIn('"unknown_ancestry_builds": 2', err)

    def test_an_ancestor_of_that_does_not_resolve_prints_nothing_and_exits_1(self):
        self.two_nights(self.head)
        for target in (self.absent, "no-such-ref"):
            with self.subTest(target):
                status, out, err = self.main("--ancestor-of", target, "--repo", self.repo)
                self.assertEqual((status, out), (1, ""))
                self.assertIn(FC.ANCESTOR_UNRESOLVED, err)

    def test_the_night_out_follows_the_ancestor_anchor(self):
        self.objects(VERSION, *(f"answers/{fp(i)}.json" for i in (1, 2, 3)))
        self.two_nights(self.side)
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        result = self.fetcher(max_age_hours=30, ancestry=self.ancestry()).fetch(self.dest, self.runs_out, night_out)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": ["100"], "commit_builds": {self.base: ["100"]}})
        self.assertEqual(result.downloaded, 3, "what is fetched does not change: only the night does")

    def test_the_fetch_anchors_on_the_ancestor_night_when_nights_differ(self):
        # Last night on base, tonight on side with a changed worker prompt.
        # The lane on head (--print-commit chose base) anchors on base, as
        # without the option it would anchor on tonight.
        names = {7: f"alts/{fp(1)}-{fp(7)}.json", 8: f"alts/{fp(1)}-{fp(8)}.json", 11: f"alts/{fp(1)}-{fp(11)}.json"}
        self.objects(VERSION, *names.values())
        for build, created, commit, counts, root in (
                ("100", NOW - 26 * HOUR, self.base, {7: 3, 8: 5}, WORKER_ROOT),
                ("200", NOW - 1 * HOUR, self.side, {7: 4, 11: 2}, CHANGED_WORKER_ROOT)):
            self.record(build, 1, {VERSION: [names[a] for a in counts]}, created=created, job=self.job(commit),
                        produced={VERSION: {fp(1): sorted(fp(a) for a in counts)}},
                        counts={VERSION: {fp(1): {fp(a): c for a, c in counts.items()}}},
                        roots={VERSION: {root: MANY}})
        for ancestry, anchor, arrived in ((None, ["200"], [7, 11]), (self.ancestry(), ["100"], [7, 8])):
            with self.subTest(ancestry=ancestry is not None):
                shutil.rmtree(self.dest, ignore_errors=True)
                result = self.fetcher(max_age_hours=30, ancestry=ancestry).fetch(self.dest)
                self.assertEqual(result.night_builds, anchor)
                self.assertEqual(result.skipped, {FC.ANCHOR_PREFERRED: 1})
                self.assertEqual(sorted(int(n[:-len(".json")], 16)
                                        for n in os.listdir(os.path.join(self.dest, "alts", fp(1)))), arrived)

    def test_the_night_out_is_empty_with_no_ancestor_night(self):
        self.objects(VERSION, *(f"answers/{fp(i)}.json" for i in (2, 3)))
        self.record("200", 1, {VERSION: [f"answers/{fp(2)}.json"]}, created=NOW - 2 * HOUR, job=self.job(self.side))
        self.record("201", 1, {VERSION: [f"answers/{fp(3)}.json"]}, created=NOW - 1 * HOUR, job=self.job(self.side))
        night_out = os.path.join(os.path.dirname(self.runs_out), FC.NIGHT_FILE)
        result = self.fetcher(max_age_hours=30, ancestry=self.ancestry()).fetch(self.dest, self.runs_out, night_out)
        with open(night_out) as handle:
            self.assertEqual(json.load(handle), {"builds": [], "commit_builds": {}})
        self.assertEqual(result.downloaded, 2, "the fetch goes on: only the night is empty")


# Conversation roots (publish_cache.RECORD_ROOT_COUNTS): the front door's and a
# worker's, and the worker's after a prompt change.
FRONT_ROOT = "1" * 64 + "-" + "2" * 16
WORKER_ROOT = "3" * 64 + "-" + "4" * 16
CHANGED_WORKER_ROOT = "5" * 64 + "-" + "6" * 16
# Comfortably above the rare-root threshold.
MANY = FC.ROOT_MIN_COUNT + 10
# Each extra shard of a multi-shard night gives its own key from here (PreferAnchorTest.shards).
SHARD_KEY = 100
OLDER, ANCHOR = "100", "101"


class PreferAnchorTest(unittest.TestCase):
    """Two nights pool when their roots match; when they differ the anchor night is preferred per key (#7881)."""

    setUp = FetchTest.setUp
    fetcher = FetchTest.fetcher
    record = FetchTest.record
    objects = FetchTest.objects
    weights = FetchTest.weights
    NEXT_GITHUB = FetchTest.NEXT_GITHUB

    def alts(self, key, *answers):
        names = [f"alts/{fp(key)}-{fp(a)}.json" for a in answers]
        self.objects(VERSION, *names)
        return names

    def night(self, build, created, counts, roots, job=None, runs=GRADED):
        """One night's build: `counts` maps a key to {answer: count}; `roots` its root counts, or None for none."""
        names = [f"alts/{fp(k)}-{fp(a)}.json" for k, answers in counts.items() for a in answers]
        self.objects(VERSION, *names)
        self.record(build, 1, {VERSION: names}, created=created, job=job or self.NEXT_GITHUB, runs=runs,
                    produced={VERSION: {fp(k): sorted(fp(a) for a in answers) for k, answers in counts.items()}},
                    counts={VERSION: {fp(k): {fp(a): c for a, c in answers.items()} for k, answers in counts.items()}},
                    roots=None if roots is None else {VERSION: roots})

    def shards(self, builds, created, jobs, counts, roots):
        """A night of one build per job: the first gives `counts` and `roots`, each other its own key and no root."""
        for i, (build, job) in enumerate(zip(builds, jobs)):
            self.night(build, created + i, counts if i == 0 else {SHARD_KEY + i: {SHARD_KEY + i: 1}},
                       roots if i == 0 else {}, job=dict(self.NEXT_GITHUB, name=job))

    def arrived(self, key):
        try:
            return sorted(int(n[:-len(".json")], 16) for n in os.listdir(os.path.join(self.dest, "alts", fp(key))))
        except OSError:
            return []

    def rules(self, result):
        return {tuple(r.builds): r.rule for r in result.night_rules}

    # Key 1 is shared: the anchor gave answer 7, the older night 7 and 8. Key
    # 2 only the older night recorded.
    SHARED = {1: {7: 3, 8: 5}, 2: {9: 2, 10: 1}}
    NEWEST = {1: {7: 4}}

    def test_nights_whose_roots_match_pool_fully(self):
        roots = {FRONT_ROOT: MANY, WORKER_ROOT: MANY}
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, roots)
        self.night(ANCHOR, NOW, self.NEWEST, roots)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.night_builds, [ANCHOR])
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_POOLED})
        self.assertEqual(self.arrived(1), [7, 8], "today's pooling: the older night's alternate stays")
        self.assertEqual(self.weights(fp(1)), {fp(7): 3 + 4, fp(8): 5})
        self.assertEqual(result.skipped, {})

    def test_nights_whose_roots_differ_prefer_the_anchor_at_a_key_it_produced(self):
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {FRONT_ROOT: MANY, CHANGED_WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_ANCHOR_PREFERRED})
        self.assertEqual(self.arrived(1), [7], "the alternate only the older night gave is left out")
        self.assertEqual(self.weights(fp(1)), {}, "one answer left: nothing to weigh")
        self.assertEqual(result.skipped, {FC.ANCHOR_PREFERRED: 1})
        rule = result.night_rules[0]
        self.assertEqual((rule.left_out, rule.roots_only_anchor, rule.roots_only_night), (1, 1, 1))

    def test_a_differing_night_still_gives_keys_the_anchor_lacks(self):
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(2), [9, 10])
        self.assertEqual(self.weights(fp(2)), {fp(9): 2, fp(10): 1}, "weighed by the older night's counts, as today")

    def test_weights_follow_what_a_differing_night_keeps(self):
        # The anchor gave 7 and 11 at key 1; the older night 7 and 8. The
        # older night's count of 7, an answer the anchor gave too, still adds.
        self.night(OLDER, NOW - 24 * HOUR, {1: {7: 3, 8: 5}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, {1: {7: 4, 11: 2}}, {CHANGED_WORKER_ROOT: MANY})
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(1), [7, 11])
        self.assertEqual(self.weights(fp(1)), {fp(7): 4 + 3, fp(11): 2})

    def test_a_matching_night_keeps_an_alternate_a_differing_night_also_gave(self):
        # Three nights: 99 matches the anchor and gave 8 too, so 8 stays, weighed by 99 alone.
        self.night("99", NOW - 28 * HOUR, {1: {8: 2}}, {CHANGED_WORKER_ROOT: MANY})
        self.night(OLDER, NOW - 16 * HOUR, {1: {7: 3, 8: 5}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {("99",): FC.NIGHT_POOLED, (OLDER,): FC.NIGHT_ANCHOR_PREFERRED})
        self.assertEqual(self.arrived(1), [7, 8])
        self.assertEqual(self.weights(fp(1)), {fp(7): 4 + 3, fp(8): 2})
        self.assertEqual(result.skipped, {})
        self.assertEqual(result.night_rules[1].left_out, 0, "nothing of its went missing")

    def test_a_root_below_the_threshold_does_not_split_two_nights(self):
        rare = FC.ROOT_MIN_COUNT - 1
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {WORKER_ROOT: MANY, CHANGED_WORKER_ROOT: rare})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_POOLED})
        self.assertEqual(self.arrived(1), [7, 8])

    def test_a_root_at_the_threshold_splits_two_nights(self):
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {WORKER_ROOT: MANY, CHANGED_WORKER_ROOT: FC.ROOT_MIN_COUNT})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_ANCHOR_PREFERRED})

    def test_a_root_both_nights_saw_is_no_difference_whatever_its_counts(self):
        # One night counts it past the threshold, the other once: the same prompt either way.
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY, CHANGED_WORKER_ROOT: 1})
        self.night(ANCHOR, NOW, self.NEWEST, {WORKER_ROOT: MANY, CHANGED_WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_POOLED})

    def test_a_night_counts_its_builds_roots_together(self):
        # Two shards of the anchor night each saw the changed worker root under
        # the threshold; together they reach it, and the older night never saw it.
        half = -(-FC.ROOT_MIN_COUNT // 2)
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {FRONT_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {FRONT_ROOT: MANY, CHANGED_WORKER_ROOT: half})
        self.night("102", NOW + 60, {3: {12: 1}}, {CHANGED_WORKER_ROOT: half})
        result = self.fetcher(clock=lambda: NOW + 120).fetch(self.dest)
        self.assertEqual(result.night_builds, [ANCHOR, "102"])
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_ANCHOR_PREFERRED})

    def test_a_partial_anchor_missing_a_root_the_older_night_has_pools_fully(self):
        # Tonight's shards have not reached the cluster an older full night ran
        # (a Cluster Agent's root names its cluster): the same prompts, so no difference.
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {FRONT_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_POOLED})
        self.assertEqual(self.arrived(1), [7, 8])
        self.assertEqual(result.skipped, {})
        rule = result.night_rules[0]
        self.assertEqual((rule.roots_only_anchor, rule.roots_only_night), (0, 1), "reported, not decisive")

    # The anchor's four shards; only the first ran the worker whose root the others lack.
    ANCHOR_SHARDS = ("201", "202", "203", "204")
    JOBS = ("shard-a", "shard-b", "shard-c", "shard-d")

    def test_a_one_shard_rerun_newer_than_the_anchor_is_not_compared(self):
        # A rerun of shard-b lacks the root of the worker only shard-a ran: one
        # shard of four says nothing about a prompt change, so it pools.
        self.shards(self.ANCHOR_SHARDS, NOW - 8 * HOUR, self.JOBS, self.NEWEST, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
        self.night("210", NOW, {1: {8: 5}}, {FRONT_ROOT: MANY}, job=dict(self.NEXT_GITHUB, name=self.JOBS[1]))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS))
        self.assertEqual(self.rules(result), {("210",): FC.NIGHT_UNCOMPARED})
        self.assertEqual(self.arrived(1), [7, 8])
        self.assertEqual(result.skipped, {})

    def test_an_older_night_with_half_its_shards_aged_out_is_not_compared(self):
        self.shards(self.ANCHOR_SHARDS, NOW, self.JOBS, self.NEWEST, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
        self.shards(("101", "102"), NOW - 24 * HOUR, self.JOBS[2:], self.SHARED, {FRONT_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {("101", "102"): FC.NIGHT_UNCOMPARED})
        self.assertEqual(self.arrived(1), [7, 8])

    def test_coverage_is_of_the_anchors_jobs_not_the_windows(self):
        # The older night ran three of the window's five jobs but one of the anchor's three.
        self.shards(self.ANCHOR_SHARDS[:3], NOW, self.JOBS[:3], self.NEWEST, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
        self.shards(("101", "102", "103"), NOW - 24 * HOUR, ("shard-a", "shard-d", "shard-e"), self.SHARED,
                    {FRONT_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS[:3]))
        self.assertEqual(self.rules(result), {("101", "102", "103"): FC.NIGHT_UNCOMPARED})

    def test_an_older_night_of_most_shards_lacking_an_anchor_root_prefers_the_anchor(self):
        # The worker's root changed in shard-a, which the older night ran: a
        # prompt change, whether or not the older night ran shard-d too.
        for kept in (4, 3):
            with self.subTest(shards=kept):
                self.setUp()
                self.shards(self.ANCHOR_SHARDS, NOW, self.JOBS, self.NEWEST, {FRONT_ROOT: MANY, WORKER_ROOT: MANY})
                older = ("101", "102", "103", "104")[:kept]
                self.shards(older, NOW - 24 * HOUR, self.JOBS[:kept], self.SHARED, {FRONT_ROOT: MANY})
                result = self.fetcher().fetch(self.dest)
                self.assertEqual(self.rules(result), {older: FC.NIGHT_ANCHOR_PREFERRED})
                self.assertEqual(self.arrived(1), [7])

    def per_shard_nights(self, older_jobs):
        """Two nights of the four JOBS (the older one only `older_jobs`), the same prompts.

        Each shard counts the front door's root and a root of its own, each
        MANY times, and gives its own key: the anchor answer 7, the older night
        7 and 8. Returns the keys of the older night's shards.
        """
        own_roots = {job: f"{i + 7:x}" * 64 + "-" + f"{i + 7:x}" * 16 for i, job in enumerate(self.JOBS)}
        keys = {job: SHARD_KEY + i for i, job in enumerate(self.JOBS)}
        for build, job in zip(self.ANCHOR_SHARDS, self.JOBS):
            self.night(build, NOW, {keys[job]: {7: 4}}, {FRONT_ROOT: MANY, own_roots[job]: MANY},
                       job=dict(self.NEXT_GITHUB, name=job))
        for i, job in enumerate(older_jobs):
            self.night(str(101 + i), NOW - 24 * HOUR + i, {keys[job]: {7: 3, 8: 5}},
                       {FRONT_ROOT: MANY, own_roots[job]: MANY}, job=dict(self.NEXT_GITHUB, name=job))
        return [keys[job] for job in older_jobs]

    def test_an_older_night_missing_a_shard_pools_on_the_shards_it_ran(self):
        # The anchor's shard-a counts a root of its own cluster that the older
        # night, which did not run shard-a, cannot have: no prompt change.
        keys = self.per_shard_nights(self.JOBS[1:])
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS))
        self.assertEqual(self.rules(result), {("101", "102", "103"): FC.NIGHT_POOLED})
        for key in keys:
            self.assertEqual(self.arrived(key), [7, 8], f"key {key}")
        self.assertEqual(result.skipped, {})
        rule = result.night_rules[0]
        self.assertEqual((rule.left_out, rule.roots_only_anchor, rule.roots_only_night), (0, 0, 0))

    def test_a_night_counts_every_builds_roots_against_the_anchor(self):
        # Each shard's own root is in a build of its own; the older night has
        # them all only summed over its four builds.
        self.per_shard_nights(self.JOBS)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {("101", "102", "103", "104"): FC.NIGHT_POOLED})

    def test_root_counts_at_another_normalizer_version_are_ignored(self):
        # The anchor counts the changed worker root only at another version:
        # those are other fingerprints, so at this one the nights match.
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        names = self.alts(1, 7)
        self.record(ANCHOR, 1, {VERSION: names}, produced={VERSION: {fp(1): [fp(7)]}},
                    counts={VERSION: {fp(1): {fp(7): 4}}},
                    roots={VERSION: {WORKER_ROOT: MANY}, OTHER_VERSION: {CHANGED_WORKER_ROOT: MANY}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_POOLED})
        self.assertEqual(self.arrived(1), [7, 8])

    def test_cases_narrow_what_is_fetched_after_the_anchor_is_chosen_from_every_build(self):
        # probe-a ran on one shard of each night: anchor 202, older 101. The
        # anchor's roots come from 201, which ran other cases only.
        def nights():
            older = ("101", "102", "103", "104")
            for i, (build, job) in enumerate(zip(self.ANCHOR_SHARDS, self.JOBS)):
                self.night(build, NOW + i, self.NEWEST if i == 0 else {SHARD_KEY + i: {1: 1}},
                           {FRONT_ROOT: MANY, WORKER_ROOT: MANY} if i == 0 else {},
                           job=dict(self.NEXT_GITHUB, name=job), runs=_runs("probe-a" if i == 1 else "other"))
            for i, (build, job) in enumerate(zip(older, self.JOBS)):
                self.night(build, NOW - 24 * HOUR + i, self.SHARED if i == 0 else {2 * SHARD_KEY + i: {1: 1}},
                           {FRONT_ROOT: MANY} if i == 0 else {},
                           job=dict(self.NEXT_GITHUB, name=job), runs=_runs("probe-a" if i == 0 else "other"))
            return older

        older = nights()
        every = self.fetcher().fetch(os.path.join(self.dest, "every"))
        self.assertEqual((every.night_builds, self.rules(every)),
                         (list(self.ANCHOR_SHARDS), {older: FC.NIGHT_ANCHOR_PREFERRED}))
        result = self.fetcher(cases=["probe-a"]).fetch(self.dest)
        self.assertEqual(result.case_builds, ["101", "202"])
        self.assertEqual((result.night_builds, self.rules(result)), (every.night_builds, self.rules(every)),
                         "the anchor and each night's rule are the unfiltered run's")
        self.assertEqual(FC.nights_summary(result)[FC.NIGHT_ANCHOR_PREFERRED][0][FC.NIGHT_BUILDS_FIELD], list(older))
        self.assertEqual(sorted(os.listdir(os.path.join(self.dest, "alts"))),
                         sorted(fp(k) for k in (1, 2, SHARD_KEY + 1)), "only probe-a's builds' keys arrive")
        self.assertEqual(self.arrived(1), [7], "101's answer the anchor gave too; 8 is left out for the anchor")
        self.assertEqual(self.arrived(2), [9, 10])
        self.assertEqual(result.skipped, {FC.ANCHOR_PREFERRED: 1})

    def test_a_key_whose_anchor_answer_never_arrives_gets_the_differing_nights_back(self):
        # The anchor's only answer at key 1 is gone from the bucket (lifecycle,
        # a failed copy): the alternates the rule left out there are restored
        # and weighed by the older night's counts, as pooling would.
        self.night(OLDER, NOW - 24 * HOUR, {1: {7: 3, 8: 5, 12: 2}, 2: {9: 2}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, {1: {7: 4}, 2: {9: 1}}, {CHANGED_WORKER_ROOT: MANY})
        os.remove(os.path.join(self.bucket.root, "replay-cache", VERSION, f"alts/{fp(1)}-{fp(7)}.json"))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_ANCHOR_PREFERRED})
        self.assertEqual(self.arrived(1), [8, 12])
        self.assertEqual(self.weights(fp(1)), {fp(8): 5, fp(12): 2})
        self.assertEqual(self.arrived(2), [9], "a key whose anchor answer arrived keeps the rule")
        self.assertEqual((result.restored, result.skipped, result.night_rules[0].left_out), (2, {}, 0))
        self.assertEqual((result.objects, result.downloaded), (4, 3), "the restored alternates count as objects")

    def test_a_restored_alternate_comes_out_of_its_nights_bundle(self):
        # As above, and the older night's record has a bundle: the alternates
        # restored for key 1 come out of it with the key-2 answer it gives,
        # not as single downloads.
        import gzip
        import hashlib
        import tarfile
        self.night(OLDER, NOW - 24 * HOUR, {1: {7: 3, 8: 5, 12: 2}, 2: {9: 2}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, {1: {7: 4}, 2: {9: 1}}, {CHANGED_WORKER_ROOT: MANY})
        os.remove(os.path.join(self.bucket.root, "replay-cache", VERSION, f"alts/{fp(1)}-{fp(7)}.json"))
        names = [f"alts/{fp(k)}-{fp(a)}.json" for k, a in ((1, 8), (1, 12), (2, 9))]
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name in names:
                with open(os.path.join(self.bucket.root, "replay-cache", VERSION, name), "rb") as handle:
                    data = handle.read()
                info = tarfile.TarInfo(f"{VERSION}/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        body = gzip.compress(raw.getvalue(), mtime=0)
        self.bucket.put(f"replay-cache/bundles/{OLDER}/bundle-1.tar.gz", body)
        key = os.path.join(self.bucket.root, f"replay-cache/builds/{OLDER}/publish-1.json")
        with open(key) as handle:
            record = json.load(handle)
        record["bundle"] = {"name": "bundle-1.tar.gz", "sha256": hashlib.sha256(body).hexdigest(),
                            "bytes": len(body), "members": sorted(f"{VERSION}/{n}" for n in names)}
        with open(key, "w") as handle:
            json.dump(record, handle)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(1), [8, 12])
        self.assertEqual(result.restored, 2)
        single = [k for k in self.bucket.copied if k.startswith(f"replay-cache/{VERSION}/")]
        self.assertFalse([k for k in single if f"{fp(1)}-{fp(8)}" in k or f"{fp(1)}-{fp(12)}" in k],
                         "the restored alternates came out of the bundle")
        self.assertEqual((result.bundles_fetched, result.bundled_objects), (1, 3))

    def test_a_restored_alternate_left_out_for_room_is_counted_once(self):
        # The anchor's answer is gone and no room is left: the restored 8 arrives
        # and is removed for room, so it leaves `skipped` and counts as removed.
        self.night(OLDER, NOW - 24 * HOUR, {1: {7: 3, 8: 5}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        os.remove(os.path.join(self.bucket.root, "replay-cache", VERSION, f"alts/{fp(1)}-{fp(7)}.json"))
        result = self.fetcher(max_bytes=1).fetch(self.dest)
        self.assertEqual(self.arrived(1), [])
        self.assertEqual((result.restored, result.skipped, result.removed), (0, {}, {"alts": 1}))
        self.assertEqual((result.objects, result.downloaded, result.night_rules[0].left_out), (2, 0, 0))

    def test_a_key_with_a_pooling_nights_answer_restores_nothing(self):
        # The anchor's answer is gone, but a night that pools with it gave 8: the key has an answer.
        self.night("99", NOW - 28 * HOUR, {1: {8: 2}}, {CHANGED_WORKER_ROOT: MANY})
        self.night(OLDER, NOW - 16 * HOUR, {1: {7: 3, 8: 5, 12: 2}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        os.remove(os.path.join(self.bucket.root, "replay-cache", VERSION, f"alts/{fp(1)}-{fp(7)}.json"))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(1), [8])
        self.assertEqual((result.restored, result.skipped), (0, {FC.ANCHOR_PREFERRED: 1}))

    def test_an_alternate_a_kept_build_counts_zero_times_is_left_out_by_the_rule(self):
        # The anchor lists 8 with a count of 0; only the older, differing night
        # vouched for it, so the rule left it out, not a zero count.
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, {1: {7: 4, 8: 0}}, {CHANGED_WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(1), [7])
        self.assertEqual(result.skipped, {FC.ANCHOR_PREFERRED: 1})
        self.assertEqual(result.night_rules[0].left_out, 1)

    def test_an_alternate_no_build_vouches_for_stays_a_zero_count(self):
        # The differing night counts 12 0 times itself: refused for that, whatever the rule.
        self.night(OLDER, NOW - 24 * HOUR, {1: {7: 3, 12: 0}}, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.skipped, {FC.ZERO_COUNT: 1})
        self.assertEqual(result.night_rules[0].left_out, 0)

    def test_a_night_without_root_counts_pools_as_before(self):
        for older_roots, anchor_roots in (({WORKER_ROOT: MANY}, None), (None, {CHANGED_WORKER_ROOT: MANY})):
            with self.subTest(older=older_roots, anchor=anchor_roots):
                self.setUp()
                self.night(OLDER, NOW - 24 * HOUR, self.SHARED, older_roots)
                self.night(ANCHOR, NOW, self.NEWEST, anchor_roots)
                result = self.fetcher().fetch(self.dest)
                self.assertEqual(self.rules(result), {(OLDER,): FC.NIGHT_UNCOMPARED})
                self.assertEqual(self.arrived(1), [7, 8])

    def test_an_anchor_answer_counted_zero_times_does_not_claim_its_key(self):
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, {1: {7: 0}}, {CHANGED_WORKER_ROOT: MANY})
        self.fetcher().fetch(self.dest)
        self.assertEqual(self.arrived(1), [7, 8], "the older night's answers serve the key")

    def test_a_build_that_produced_nothing_is_no_night(self):
        # A Slack nightly's build records with no answers at this version.
        self.night("90", NOW - 12 * HOUR, {}, {})
        self.night(ANCHOR, NOW, self.NEWEST, {WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.night_rules, [])

    def test_one_night_alone_has_nothing_to_compare(self):
        self.night(ANCHOR, NOW, self.SHARED, {WORKER_ROOT: MANY})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual((result.night_builds, result.night_rules), ([ANCHOR], []))

    def test_a_root_count_outside_its_shape_refuses(self):
        for roots in ("not a map", {VERSION: ["a list"]}, {VERSION: {"not-a-root": 1}},
                      {VERSION: {FRONT_ROOT: -1}}, {VERSION: {FRONT_ROOT: True}}):
            with self.subTest(roots=roots):
                self.setUp()
                self.alts(1, 7)
                self.record(ANCHOR, 1, {VERSION: [f"alts/{fp(1)}-{fp(7)}.json"]},
                            produced={VERSION: {fp(1): [fp(7)]}}, roots=roots)
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_a_root_count_outside_its_shape_refuses_on_any_record(self):
        # A record of another job is checked too, as --print-commit checks it.
        self.night(ANCHOR, NOW, self.NEWEST, {FRONT_ROOT: MANY})
        self.record("103", 1, {VERSION: []}, job={"name": "x", "mode": "today", "forge": "github"},
                    roots="not a map")
        with self.assertRaises(FC.Refused):
            self.fetcher().fetch(self.dest)
        with self.assertRaises(FC.Refused):
            self.fetcher().night_commit()

    def test_the_summary_names_the_nights_by_rule(self):
        self.night(OLDER, NOW - 24 * HOUR, self.SHARED, {WORKER_ROOT: MANY})
        self.night(ANCHOR, NOW, self.NEWEST, {CHANGED_WORKER_ROOT: MANY})
        original = FC.default_run
        FC.default_run = self.bucket
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION], clock=lambda: NOW)
        finally:
            FC.default_run = original
        summary = json.loads(out.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual(summary[FC.SUMMARY_NIGHTS], {
            FC.NIGHTS_ANCHOR: [ANCHOR],
            FC.NIGHT_POOLED: [],
            FC.NIGHT_ANCHOR_PREFERRED: [{"builds": [OLDER], "left_out": 1, "roots_only_anchor": 1,
                                         "roots_only_night": 1}],
            FC.NIGHT_UNCOMPARED: [],
        })
        self.assertEqual(summary["skipped"], {FC.ANCHOR_PREFERRED: 1})
        self.assertEqual(summary[FC.SUMMARY_ANCHOR_MISSING_RESTORED], 0)



def tar_member(name, data=b"", kind=None, link="", pax=None):
    """A TarInfo for a crafted bundle: a regular file unless `kind` says otherwise."""
    import tarfile
    info = tarfile.TarInfo(name)
    info.size = len(data) if kind is None else 0
    if kind is not None:
        info.type = kind
        info.linkname = link
    if pax:
        info.pax_headers = dict(pax)
    return info, data


class BundleFetchTest(unittest.TestCase):
    """A fetch takes what a record's bundle (publish_cache.RECORD_BUNDLE) holds, and refuses one it can't trust."""

    NEXT_GITHUB = FetchTest.NEXT_GITHUB
    setUp = FetchTest.setUp
    fetcher = FetchTest.fetcher
    record = FetchTest.record
    objects = FetchTest.objects

    ALT, SLOT, VARIANT = f"alts/{fp(1)}-{fp(7)}.json", f"slots/{fp(2)}.json", f"variants/{fp(3)}-{'a' * 16}.json"
    MESSAGE = f"messages/{'b' * 16}.json"
    PRODUCED = {VERSION: {fp(1): [fp(7)]}}

    def served(self):
        self.targets[self.SLOT] = fp(1)
        self.objects(VERSION, self.ALT, self.SLOT, self.VARIANT, self.MESSAGE)
        return [self.ALT, self.SLOT, self.VARIANT]

    def tar_bytes(self, members):
        import tarfile
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for info, data in members:
                tar.addfile(info, io.BytesIO(data) if info.isreg() else None)
        return raw.getvalue()

    def bundle(self, members, build="101", ms=1, listed=None, sha=None, size=None, tar=None):
        """Put a bundle of `members` ((TarInfo, bytes) pairs), or of raw `tar` bytes, in the bucket; returns its record field."""
        import gzip
        import hashlib
        body = gzip.compress(tar if tar is not None else self.tar_bytes(members), mtime=0)
        name = f"bundle-{ms}.tar.gz"
        self.bucket.put(f"replay-cache/bundles/{build}/{name}", body)
        return {"name": name, "sha256": sha or hashlib.sha256(body).hexdigest(),
                "bytes": len(body) if size is None else size,
                "members": sorted(listed if listed is not None else [i.name for i, _ in members])}

    def member(self, name, version=VERSION):
        with open(os.path.join(self.bucket.root, f"replay-cache/{version}/{name}"), "rb") as handle:
            return tar_member(f"{version}/{name}", handle.read())

    def single(self):
        """The objects downloaded one by one, by name under the version."""
        return sorted(key.split("/", 2)[2] for key in self.bucket.copied if key.startswith(f"replay-cache/{VERSION}/"))

    def bundles_copied(self):
        return sorted(key for key in self.bucket.copied if key.startswith("replay-cache/bundles/"))

    def counts(self, result):
        return {"fetched": result.bundles_fetched, "objects": result.bundled_objects,
                "fallback": result.fallback_objects, "missing": result.bundles_missing,
                "unusable": result.bundles_unusable}

    def test_a_bundle_brings_every_served_object_and_messages_still_come_one_by_one(self):
        served = self.served()
        self.record("101", 1, {VERSION: served + [self.MESSAGE]}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(n) for n in served]))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.single(), [self.MESSAGE], "nothing a bundle held was downloaded on its own")
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1, "messages": 1})
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "alts", fp(1), f"{fp(7)}.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, "variants", fp(3), f"{'a' * 16}.json")))
        self.assertEqual(self.counts(result), {"fetched": 1, "objects": 3, "fallback": 0, "missing": 0, "unusable": 0})
        self.assertGreater(result.bundle_bytes, 0)

    def test_an_object_no_bundle_holds_is_downloaded_on_its_own(self):
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, bundle=self.bundle([self.member(self.ALT)]))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.single(), sorted([self.SLOT, self.VARIANT]))
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})
        self.assertEqual((result.bundled_objects, result.fallback_objects), (1, 2))

    def test_a_record_written_before_bundles_is_fetched_one_by_one(self):
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.single(), sorted(served))
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})
        self.assertEqual((result.bundles_fetched, result.fallback_objects), (0, 3))

    def test_a_bundle_that_did_not_arrive_leaves_its_objects_to_single_downloads(self):
        served = self.served()
        bundle = self.bundle([self.member(n) for n in served])
        os.remove(os.path.join(self.bucket.root, "replay-cache/bundles/101/bundle-1.tar.gz"))
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, bundle=bundle)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.single(), sorted(served))
        self.assertEqual(self.counts(result), {"fetched": 0, "objects": 0, "fallback": 3, "missing": 1, "unusable": 0})

    def test_a_bundle_not_the_size_or_sha256_its_record_gives_is_unusable_and_its_objects_come_one_by_one(self):
        # Innocent cause: a write-once copy found the name taken, so the record describes the recorder's own file.
        for field, value in (("sha", "0" * 64), ("size", 1)):
            with self.subTest(field=field):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([self.member(n) for n in served], **{field: value}))
                result = self.fetcher().fetch(self.dest)
                self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})
                self.assertEqual(self.single(), sorted(served))
                self.assertEqual(self.counts(result),
                                 {"fetched": 0, "objects": 0, "fallback": 3, "missing": 0, "unusable": 1})

    def test_each_member_a_bundle_must_not_hold_refuses_the_download(self):
        import tarfile
        alt = f"{VERSION}/{self.ALT}"
        sparse = {"GNU.sparse.map": "0,2", "GNU.sparse.size": "2"}
        never = "tar header type publishing never writes"
        cases = {
            # The header scan refuses what write_bundle never emits before tarfile reads it.
            "a link": ([tar_member(alt, kind=tarfile.SYMTYPE, link="/etc/passwd")], never),
            "a hard link": ([tar_member(alt, kind=tarfile.LNKTYPE, link="x")], never),
            "a directory": ([tar_member(alt, kind=tarfile.DIRTYPE)], never),
            "a fifo": ([tar_member(alt, kind=tarfile.FIFOTYPE)], never),
            "sparse": ([tar_member(f"{VERSION}/{self.SLOT}", b"{}", pax=sparse)], "PAX header carries a key other"),
            "another pax key": ([tar_member(f"{VERSION}/{self.SLOT}", b"{}", pax={"comment": "x"})],
                                "PAX header carries a key other"),
            "absolute": ([tar_member(f"/{alt}", b"{}")], "absolute path"),
            "climbs": ([tar_member(f"{VERSION}/alts/../{self.ALT}", b"{}")], "climbs out"),
            "outside the layout": ([tar_member(f"{VERSION}/weights/{fp(1)}.json", b"{}")], "outside the cache layout"),
            "no version": ([tar_member(self.ALT, b"{}")], "outside the cache layout"),
            "unlisted": ([tar_member(f"{VERSION}/alts/{fp(1)}-{fp(8)}.json", b"{}")], "not in its record's list"),
            "twice": (None, "in the bundle twice"),
            "wrong size": (None, "not the size its record gives"),
        }
        for case, (bad, reason) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                served = self.served()
                good = self.member(self.ALT)
                members = {"twice": [good, good], "wrong size": [tar_member(alt, b"{}")]}.get(case) or [good, *bad]
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle(members, listed=[f"{VERSION}/{n}" for n in served]))
                with self.assertRaisesRegex(FC.Refused, reason):
                    self.fetcher().fetch(self.dest)
                self.assertFalse(FC.answers_arrived(self.dest), "nothing of the cache is written")

    def test_a_member_tarfile_reads_is_checked_whatever_the_header_scan_let_through(self):
        import tarfile
        alt = f"{VERSION}/{self.ALT}"
        listed = {alt: (10, "")}

        def info(kind=None, size=10, sparse=None, pax=None):
            member = tarfile.TarInfo(alt)
            member.size = size
            if kind is not None:
                member.type = kind
            member.sparse = sparse
            member.pax_headers = pax or {}
            return member

        cases = {
            "a link": (info(tarfile.SYMTYPE), "is a link"),
            "a hard link": (info(tarfile.LNKTYPE), "is a link"),
            "a directory": (info(tarfile.DIRTYPE), "not a regular file"),
            "a fifo": (info(tarfile.FIFOTYPE), "not a regular file"),
            "sparse": (info(sparse=[(0, 2)]), "sparse file"),
            "a size key": (info(pax={"path": alt, "size": "10"}), "PAX key other than path"),
            "another pax key": (info(pax={"path": alt, "comment": "x"}), "PAX key other than path"),
        }
        for case, (member, reason) in cases.items():
            with self.subTest(case=case):
                self.assertIn(reason, FC.bundle_member_problem(member, listed, set()))
        self.assertEqual(FC.bundle_member_problem(info(pax={"path": alt}), listed, set()), "")

    def test_a_pax_size_or_any_header_type_publishing_never_writes_refuses_the_download(self):
        import tarfile
        alt = f"{VERSION}/{self.ALT}"
        listed = [f"{VERSION}/{n}" for n in (self.ALT, self.SLOT, self.VARIANT)]
        end = b"\0" * (2 * tarfile.BLOCKSIZE)

        def pax(headers, kind=tarfile.XHDTYPE):
            return tarfile.TarInfo._create_pax_generic_header(headers, kind, "utf-8")

        def ustar(name="x", size=0, kind=tarfile.REGTYPE):
            member = tarfile.TarInfo(name)
            member.size, member.type = size, kind
            return member.tobuf(tarfile.USTAR_FORMAT)

        def raw_pax(payload):
            member = tarfile.TarInfo("p")
            member.size, member.type = len(payload), tarfile.XHDTYPE
            pad = -len(payload) % tarfile.BLOCKSIZE
            return member.tobuf(tarfile.USTAR_FORMAT) + payload + b"\0" * pad

        def pad_record(name):
            record = f"path={name}\n"
            record = f"{len(record) + 4} {record}"
            assert len(record) == int(record.split()[0])
            payload = record.encode()
            member = tarfile.TarInfo("p")
            member.size, member.type = len(payload), tarfile.XHDTYPE
            hidden = b"15 size=1024\n"
            return (member.tobuf(tarfile.USTAR_FORMAT) + payload + hidden
                    + b"\0" * (tarfile.BLOCKSIZE - len(payload) - len(hidden)))

        def with_type(block, kind):
            block = bytearray(block)
            block[156:157] = kind
            return bytes(block)

        def long_name():
            member = tarfile.TarInfo(alt)
            member.size = 0
            return member.tobuf(tarfile.GNU_FORMAT)

        def long_link():
            member = tarfile.TarInfo("x")
            member.type, member.linkname = tarfile.SYMTYPE, "y" * 200
            return member.tobuf(tarfile.GNU_FORMAT)

        cases = {
            # The reviewer's reproduction: a PAX size makes tarfile read 1024 bytes the header calls 0.
            "pax size": (pax({"path": alt, "size": "1024"}) + ustar() + b"\0" * 1024
                         + pax({"comment": "y" * 2000}) + ustar("z") + end, "key other than path"),
            # A record in the PAX block's padding, which tarfile would apply and the scan would not read.
            "pax padding": (pad_record(alt) + ustar() + b"\0" * 1024 + pax({"comment": "y" * 2000})
                            + ustar("z") + end, "more than NUL after its records"),
            "global pax": (pax({"path": alt}, tarfile.XGLTYPE) + ustar() + end, "never writes"),
            "gnu long name": (long_name() + end, "never writes"),
            "gnu long link": (long_link() + end, "never writes"),
            "gnu sparse": (with_type(ustar(), tarfile.GNUTYPE_SPARSE) + end, "never writes"),
            "pax record out of format": (raw_pax(b"garbage\n") + ustar() + end, "not in the format"),
            "pax record length wrong": (raw_pax(b"99 path=x\n") + ustar() + end, "not in the format"),
            "pax record without a key": (raw_pax(b"9 =value\n") + ustar() + end, "not in the format"),
            "pax record without its newline": (raw_pax(b"9 path=xy") + ustar() + end, "not in the format"),
            "pax record without =": (raw_pax(b"9 pathxy\n") + ustar() + end, "not in the format"),
        }
        for case, (raw, reason) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([], listed=listed, tar=raw))
                with self.assertRaisesRegex(FC.Refused, reason):
                    self.fetcher().fetch(self.dest)
        self.assertEqual(FC.pax_keys(b"12 path=abc\n"), {"path"})
        # As reproduced, with a 64 KiB header after it: the decompression bound stops it before
        # anything parses it, and the bundle is set aside rather than the fetch refused.
        self.setUp()
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                    bundle=self.bundle([], listed=listed, tar=pax({"path": alt, "size": "1024"}) + ustar()
                                       + b"\0" * 1024 + pax({"comment": "y" * 65536}) + ustar("z") + end))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual((result.bundles_unusable, result.fallback_objects), (1, 3))

    def test_a_bundle_decompressing_past_its_records_bound_is_set_aside_before_anything_parses_it(self):
        served = self.served()
        listed = [f"{VERSION}/{n}" for n in served]
        cap = FC.decompressed_cap([self.sizes[n] for n in served])
        alt = f"{VERSION}/{self.ALT}"
        raw = self.tar_bytes([tar_member(alt, b"x" * cap)])
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, bundle=self.bundle([], listed=listed, tar=raw))
        written = []
        real = FC.decompress_bounded

        def spy(path, into, limit):
            done = real(path, into, limit)
            written.append(os.path.getsize(into))
            return done

        with mock.patch.object(FC, "scan_bundle_headers", side_effect=AssertionError("parsed")), \
                mock.patch.object(FC, "decompress_bounded", spy):
            result = self.fetcher().fetch(self.dest)
        self.assertLessEqual(written[0], cap, "decompression stops at the bound")
        self.assertEqual(self.counts(result), {"fetched": 0, "objects": 0, "fallback": 3, "missing": 0, "unusable": 1})
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})

    def test_the_bound_fits_write_bundle_output_for_the_longest_name_the_layout_allows(self):
        # Format drift (a writer or Python change emitting another block) shows here, not as unusable bundles.
        import gzip
        import re
        longest = re.sub(r"\{16,64\}", "{64}", FC.P.OBJECT_NAME_RE.pattern)
        name = f"alts/{'f' * 64}-{'e' * 64}.json"
        self.assertTrue(FC.P.OBJECT_NAME_RE.match(name) and re.match(longest, name))
        self.assertIsNone(re.match(longest, f"alts/{'f' * 65}-{'e' * 64}.json"), "no longer name is in the layout")
        stage = self.dest + "-stage"
        os.makedirs(stage)
        for size in (0, 1, 511, 512, 513, FC.TAR_RECORD_BYTES - FC.TAR_PAX_HEADER_BYTES - FC.TAR_BLOCK_BYTES
                     - FC.TAR_END_BYTES, 100_000):
            with self.subTest(size=size):
                local = os.path.join(stage, f"m{size}")
                with open(local, "wb") as handle:
                    handle.write(b"x" * size)
                built = os.path.join(stage, f"b{size}.tar.gz")
                members = [(f"{'f' * 16}/{name}", local, size), (f"{'f' * 16}/{name.replace('alts', 'variants')}",
                                                                   local, size)]
                self.assertEqual(len(FC.P.write_bundle(built, members)), 2)
                with gzip.open(built, "rb") as handle:
                    decompressed = len(handle.read())
                cap = FC.decompressed_cap([size, size])
                self.assertLessEqual(decompressed, cap)
                self.assertGreater(decompressed, cap - FC.TAR_RECORD_BYTES, "the bound is no looser than a record")

    def test_staging_holds_one_decompressed_bundle_at_a_time_and_none_after(self):
        served = self.served()
        self.record("101", 1, {VERSION: [self.ALT, self.VARIANT]}, created=NOW - HOUR, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT), self.member(self.VARIANT)], ms=1))
        self.record("101", 2, {VERSION: [self.ALT, self.SLOT]}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT), self.member(self.SLOT)], ms=2))
        stage = self.dest + "-stage"
        seen = []
        real = FC.decompress_bounded

        def staged():
            return sorted(os.path.relpath(os.path.join(d, f), stage) for d, _, fs in os.walk(stage) for f in fs
                          if f.endswith(FC.DECOMPRESSED_SUFFIX))

        def spy(path, into, limit):
            seen.append(staged())
            return real(path, into, limit)

        bundles = [self.fetcher()._bundle(json.loads(self.read_record(ms)), "101") for ms in (2, 1)]
        planned = {n: (self.sizes[n], self.targets.get(n, "")) for n in served}
        with mock.patch.object(FC, "decompress_bounded", spy):
            out = self.fetcher()._fetch_bundles(bundles, planned, {}, {"101"}, stage, FC.Fetched())
        self.assertEqual(sorted(out), sorted(served))
        self.assertEqual(seen, [[], []], "the first bundle's decompressed copy is gone before the second's")
        left = sorted(f for _, _, fs in os.walk(stage) for f in fs if f.endswith((".tar", ".tar.gz")))
        self.assertEqual(left, [], "no download or decompressed copy is left")

    def read_record(self, ms):
        with open(os.path.join(self.bucket.root, f"replay-cache/builds/101/publish-{ms}.json")) as handle:
            return handle.read()

    def test_a_bundle_exactly_as_large_as_its_bound_is_taken(self):
        # One member whose PAX header, header, data and end blocks fill one tar record exactly.
        size = FC.TAR_RECORD_BYTES - FC.TAR_PAX_HEADER_BYTES - FC.TAR_BLOCK_BYTES - FC.TAR_END_BYTES
        self.objects(VERSION, self.ALT, content="x" * size)
        self.assertEqual(FC.decompressed_cap([size]), FC.TAR_RECORD_BYTES)
        stage = self.dest + "-stage"
        os.makedirs(stage)
        built = os.path.join(stage, "bundle-1.tar.gz")
        local = os.path.join(self.bucket.root, f"replay-cache/{VERSION}/{self.ALT}")
        self.assertEqual(FC.P.write_bundle(built, [(f"{VERSION}/{self.ALT}", local, size)]), [f"{VERSION}/{self.ALT}"])
        import gzip
        with gzip.open(built, "rb") as handle:
            self.assertEqual(len(handle.read()), FC.TAR_RECORD_BYTES, "write_bundle fills the bound exactly")
        with open(built, "rb") as handle:
            body = handle.read()
        self.bucket.put("replay-cache/bundles/101/bundle-1.tar.gz", body)
        import hashlib
        self.record("101", 1, {VERSION: [self.ALT]}, produced=self.PRODUCED,
                    bundle={"name": "bundle-1.tar.gz", "sha256": hashlib.sha256(body).hexdigest(),
                            "bytes": len(body), "members": [f"{VERSION}/{self.ALT}"]})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.counts(result), {"fetched": 1, "objects": 1, "fallback": 0, "missing": 0, "unusable": 0})

    def test_the_scan_and_tarfile_read_only_the_bounded_decompressed_file(self):
        import tarfile
        opened, scanned = [], []
        real_open, real_scan = tarfile.open, FC.scan_bundle_headers

        def spy_open(name=None, mode="r", *args, **kwargs):
            opened.append((name, mode))
            return real_open(name, mode, *args, **kwargs)

        def spy_scan(path, *args):
            scanned.append(path)
            return real_scan(path, *args)

        with mock.patch.object(FC.tarfile, "open", spy_open), mock.patch.object(FC, "scan_bundle_headers", spy_scan):
            self.assertIsNotNone(self.open_bundle([self.ALT], self.dest + "-out"))
        opened = [(name, mode) for name, mode in opened if mode.startswith("r")]  # the test's own writes aside
        self.assertEqual([mode for _, mode in opened], ["r:"])
        self.assertTrue(opened[0][0].endswith(FC.DECOMPRESSED_SUFFIX))
        self.assertEqual(scanned, [opened[0][0]])

    def test_the_bound_counts_every_members_header_and_whole_blocks(self):
        # Five one-byte members: each takes a PAX header, a header and a whole
        # data block, so the archive passes one tar record by two blocks and the
        # bound is two records; a bound short by any member's header or partial
        # block would be one.
        stage = self.dest + "-stage"
        os.makedirs(stage)
        names = [f"alts/{fp(1)}-{fp(n)}.json" for n in range(10, 15)]
        members = []
        for name in names:
            local = os.path.join(stage, os.path.basename(name))
            with open(local, "w") as handle:
                handle.write("x")
            members.append((f"{VERSION}/{name}", local, 1))
        built = os.path.join(stage, "bundle-1.tar.gz")
        self.assertEqual(len(FC.P.write_bundle(built, members)), 5)
        import gzip
        with gzip.open(built, "rb") as handle:
            self.assertEqual(len(handle.read()), 2 * FC.TAR_RECORD_BYTES)
        self.assertEqual(FC.decompressed_cap([1] * 5), 2 * FC.TAR_RECORD_BYTES)
        bundle = FC.Bundle(key="bundles/101/bundle-1.tar.gz", build="101", sha256=FC.P.file_sha256(built),
                           bytes=os.path.getsize(built), members={m: (1, "") for m, _, _ in members})
        out = self.fetcher()._open_bundle(built, bundle, {m for m, _, _ in members}, self.dest + "-out")
        self.assertEqual(sorted(out), sorted(m for m, _, _ in members))

    def test_a_size_field_is_read_as_tarfile_reads_it(self):
        import tarfile
        alt = f"{VERSION}/{self.ALT}"
        listed = [f"{VERSION}/{n}" for n in (self.ALT, self.SLOT, self.VARIANT)]
        end = b"\0" * (2 * tarfile.BLOCKSIZE)

        def with_size(field):
            member = tarfile.TarInfo("x")
            block = bytearray(member.tobuf(tarfile.USTAR_FORMAT))
            block[124:136] = field
            return bytes(block)

        hidden = tarfile.TarInfo("y")
        hidden.type, hidden.linkname = tarfile.SYMTYPE, "/etc/passwd"
        cases = {
            # tarfile cuts at the first NUL and reads size 0, so the next block is a header it parses.
            "a NUL before the digits": (with_size(b"\x000000011000\x00") + hidden.tobuf(tarfile.USTAR_FORMAT)
                                        + b"\0" * (8 * tarfile.BLOCKSIZE) + end, "never writes"),
            "a signed size": (with_size(b"-0000001000\x00") + end, "size is negative"),
        }
        for case, (raw, reason) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([], listed=listed, tar=raw))
                with self.assertRaisesRegex(FC.Refused, reason):
                    self.fetcher().fetch(self.dest)
        self.assertEqual(FC.tar_size(b"0000011000\x00 "), 0o11000)
        self.assertEqual(FC.tar_size(b"0\x0000001000\x00"), 0, "digits past the first NUL are not read")
        self.assertEqual(FC.tar_size(b"   11000 \x00\x00"), 0o11000)
        self.assertEqual(FC.tar_size(b"\x00" * 12), 0)

    def test_a_pax_header_must_be_followed_by_its_member(self):
        import tarfile
        alt = f"{VERSION}/{self.ALT}"
        listed = [f"{VERSION}/{n}" for n in (self.ALT, self.SLOT, self.VARIANT)]
        end = b"\0" * (2 * tarfile.BLOCKSIZE)
        pax = tarfile.TarInfo._create_pax_generic_header({"path": alt}, tarfile.XHDTYPE, "utf-8")
        for case in ("two in a row", "one before the end"):
            with self.subTest(case=case):
                self.setUp()
                served = self.served()
                # The member's own PAX header, header and one data block, without tar's record padding, which
                # would take the archive past its decompression bound.
                member = self.tar_bytes([self.member(self.ALT)])[:4 * tarfile.BLOCKSIZE] + end
                raw = pax + (member if case == "two in a row" else end)
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([], listed=listed, tar=raw))
                with self.assertRaisesRegex(FC.Refused, "PAX header is not followed by a member"):
                    self.fetcher().fetch(self.dest)

    def test_what_tarfile_cannot_parse_refuses_rather_than_crashing_the_fetch(self):
        for error in (RecursionError("deep"), MemoryError(), ValueError("bad")):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([self.member(n) for n in served]))
                with mock.patch.object(FC.tarfile, "open", side_effect=error), \
                        self.assertRaisesRegex(FC.Refused, "could not be read"):
                    self.fetcher().fetch(self.dest)

    def test_a_type_nul_header_publishing_never_writes_refuses_the_download(self):
        # The reviewer's shape: tarfile reads a type-NUL header named `d/` as a directory with no data, so it
        # would parse the block the scan skips: a GNU long-name header whose base-256 size makes tarfile ask
        # to read 2**62 bytes (MemoryError).
        import tarfile
        directory = tarfile.TarInfo("d/")
        directory.size, directory.type = tarfile.BLOCKSIZE, tarfile.AREGTYPE
        block = bytearray(directory.tobuf(tarfile.USTAR_FORMAT))
        block[156:157] = tarfile.AREGTYPE
        long_name = bytearray(tarfile.TarInfo("././@LongLink").tobuf(tarfile.USTAR_FORMAT))
        long_name[156:157] = tarfile.GNUTYPE_LONGNAME
        long_name[124:136] = b"\x80" + (2 ** 62).to_bytes(11, "big")
        for header in (block, long_name):
            # A valid checksum, so tarfile reads the patched headers rather than stopping at them.
            header[148:156] = b" " * 8
            header[148:156] = b"%06o\0 " % sum(header)
        raw = bytes(block) + bytes(long_name) + b"\0" * (2 * tarfile.BLOCKSIZE)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            self.assertEqual(archive.next().type, tarfile.DIRTYPE, "tarfile reads `d/` as a directory with no data")
        member = f"alts/{fp(1)}-{fp(7)}.json"
        self.record("101", 1, {VERSION: [(member, tarfile.BLOCKSIZE, "")]}, produced=self.PRODUCED,
                    bundle=self.bundle([], listed=[f"{VERSION}/{member}"], tar=raw))
        with self.assertRaisesRegex(FC.Refused, "tar header type publishing never writes"):
            self.fetcher().fetch(self.dest)

    def test_a_bundled_records_objects_at_another_version_must_be_a_list(self):
        served = self.served()
        for entry in (5, "x", {"a": 1}):
            with self.subTest(entry=entry):
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([self.member(n) for n in served]))
                path = os.path.join(self.bucket.root, "replay-cache/builds/101/publish-1.json")
                with open(path) as handle:
                    record = json.load(handle)
                record["objects"][OTHER_VERSION] = entry
                with open(path, "w") as handle:
                    json.dump(record, handle)
                with self.assertRaises(FC.Refused):
                    self.fetcher().fetch(self.dest)

    def test_a_local_read_error_on_a_downloaded_bundle_leaves_it_unusable(self):
        with mock.patch.object(FC.P, "file_sha256", side_effect=OSError("io")):
            self.assertIsNone(self.open_bundle([self.ALT], self.dest + "-out"))
        with mock.patch.object(FC.os.path, "getsize", side_effect=OSError("io")):
            self.assertIsNone(self.open_bundle([self.ALT], self.dest + "-out2"))

    def test_a_bundle_whose_raw_headers_tarfile_should_not_read_refuses_the_download(self):
        alt = f"{VERSION}/{self.ALT}"
        listed = [f"{VERSION}/{n}" for n in (self.ALT, self.SLOT, self.VARIANT)]

        def base256(raw):
            raw = bytearray(raw)
            raw[124] = 0x80
            return bytes(raw)

        cases = {
            "metadata header": (lambda good: self.tar_bytes([tar_member(alt, good[1], pax={"x" * 8: "y" * 5000})]),
                                "metadata header is too large"),
            "more members": (lambda good: self.tar_bytes([good] + [tar_member(f"{VERSION}/{self.SLOT}", b"")] * 3),
                             "more members than its record lists"),
            # Within the decompression bound (its slack for PAX headers and padding), past the record's sizes.
            "more data": (lambda good: self.tar_bytes([tar_member(alt, b"x" * 3000)]),
                          "more data than its record gives"),
            "base-256 size": (lambda good: base256(self.tar_bytes([good])), "size is in base-256"),
            "not octal": (lambda good: b"9" * 124 + b"9" * 12 + self.tar_bytes([good])[136:], "size is not octal"),
            "cut inside a PAX header's data": (lambda good: self.tar_bytes([good])[:FC.TAR_BLOCK_BYTES + 1],
                                               "ends inside a member"),
            "cut inside a PAX header's padding": (
                lambda good: self.tar_bytes([good])[:FC.TAR_BLOCK_BYTES + len(f"000 path={alt}\n") + 5],
                "ends inside a member"),
            "cut inside a member": (lambda good: self.tar_bytes([good])[:3 * FC.TAR_BLOCK_BYTES + 10],
                                    "ends inside a member"),
            "cut inside a header": (lambda good: self.tar_bytes([good])[:2 * FC.TAR_BLOCK_BYTES + 100],
                                    "ends inside a tar header"),
        }
        for case, (make, reason) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                            bundle=self.bundle([], listed=listed, tar=make(self.member(self.ALT))))
                with self.assertRaisesRegex(FC.Refused, reason):
                    self.fetcher().fetch(self.dest)

    def test_an_archive_that_matches_its_sha256_but_does_not_decompress_refuses_the_download(self):
        import hashlib
        served = self.served()
        body = b"not gzip at all"
        self.bucket.put("replay-cache/bundles/101/bundle-1.tar.gz", body)
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                    bundle={"name": "bundle-1.tar.gz", "sha256": hashlib.sha256(body).hexdigest(),
                            "bytes": len(body), "members": [f"{VERSION}/{self.ALT}"]})
        with self.assertRaisesRegex(FC.Refused, "could not be read"):
            self.fetcher().fetch(self.dest)

    def test_a_record_whose_bundle_lists_an_object_it_does_not_confirm_is_refused(self):
        served = self.served()
        bundle = self.bundle([self.member(n) for n in served])
        self.record("101", 1, {VERSION: served[:1]}, produced=self.PRODUCED, bundle=bundle)
        with self.assertRaisesRegex(FC.Refused, "does not confirm"):
            self.fetcher().fetch(self.dest)

    def test_a_record_whose_bundle_is_not_in_its_shape_is_refused(self):
        served = self.served()
        good = self.bundle([self.member(n) for n in served])
        for field, value in (("name", "../bundle-1.tar.gz"), ("name", "bundle-1.tar.gz/x"), ("sha256", "z" * 64),
                             ("bytes", -1), ("bytes", True), ("members", "x")):
            with self.subTest(field=field, value=value):
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, bundle={**good, field: value})
                with self.assertRaisesRegex(FC.Refused, "bundle is not in its shape"):
                    self.fetcher().fetch(self.dest)

    def test_only_planned_members_come_out_and_each_is_costed_on_its_own(self):
        served = self.served()
        other = f"answers/{fp(9)}.json"
        self.objects(OTHER_VERSION, other)
        self.record("101", 1, {VERSION: served, OTHER_VERSION: [other]}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(n) for n in served] + [self.member(other, OTHER_VERSION)]))
        # Room for the alternate and its key's directory, not the slot or variant after it.
        result = self.fetcher(max_bytes=FC.disk_cost(self.sizes[self.ALT]) + FC.DISK_BLOCK_BYTES).fetch(self.dest)
        self.assertEqual(result.by_kind, {"alts": 1})
        self.assertFalse(os.path.exists(os.path.join(self.dest, "answers")), "another version's member stays in")
        self.assertEqual(self.single(), [], "what the plan left out is not downloaded either")

    def open_bundle(self, wanted, into):
        served = self.served()
        field = self.bundle([self.member(n) for n in served])
        bundle = FC.Bundle(key="bundles/101/bundle-1.tar.gz", build="101", sha256=field["sha256"],
                           bytes=field["bytes"], members={f"{VERSION}/{n}": (self.sizes[n], self.targets.get(n, ""))
                                                          for n in served})
        return self.fetcher()._open_bundle(os.path.join(self.bucket.root, "replay-cache", bundle.key), bundle,
                                           {f"{VERSION}/{n}" for n in wanted}, into)

    def test_a_checked_bundle_gives_up_only_the_members_asked_for(self):
        into = self.dest + "-out"
        out = self.open_bundle([self.ALT], into)
        self.assertEqual(list(out), [f"{VERSION}/{self.ALT}"])
        on_disk = sorted(os.path.relpath(os.path.join(d, f), into) for d, _, fs in os.walk(into) for f in fs)
        self.assertEqual(on_disk, [f"{VERSION}/{self.ALT}"], "no other member is written")

    def test_a_member_is_never_written_over_an_existing_file_or_through_a_link(self):
        for case in ("file", "link"):
            with self.subTest(case=case):
                self.setUp()
                into = self.dest + "-out"
                outside = self.dest + "-outside"
                with open(outside, "w") as handle:
                    handle.write("untouched")
                # The variant sorts after the alternate: the alternate is written, then the variant can't be.
                target = os.path.join(into, VERSION, self.VARIANT)
                os.makedirs(os.path.dirname(target))
                if case == "file":
                    shutil.copyfile(outside, target)
                else:
                    os.symlink(outside, target)
                self.assertIsNone(self.open_bundle([self.ALT, self.VARIANT], into),
                                  "a local write that fails leaves the bundle unusable, not the fetch refused")
                with open(outside) as handle:
                    self.assertEqual(handle.read(), "untouched")
                self.assertFalse(os.path.exists(os.path.join(into, VERSION, self.ALT)), "what it wrote is removed")

    def test_a_slot_comes_from_no_bundle_of_a_build_the_plan_did_not_take_it_from(self):
        # 101 graded the case and gives the slot; 102, newer, graded nothing, and
        # its bundle holds the slot pointing elsewhere, or even at the same answer.
        for target in (fp(5), fp(1)):
            with self.subTest(target=target):
                self.setUp()
                served = self.served()
                self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, created=NOW - HOUR)
                other = tar_member(f"{VERSION}/{self.SLOT}", json.dumps(target).encode())
                self.record("102", 1, {VERSION: [(self.SLOT, len(other[1]), target)]}, runs=[],
                            bundle=self.bundle([other], build="102"))
                result = self.fetcher().fetch(self.dest)
                self.assertEqual(self.bundles_copied(), [])
                self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})
                with open(os.path.join(self.dest, self.SLOT)) as handle:
                    self.assertEqual(json.load(handle), fp(1))

    def test_a_bundle_gives_an_object_only_at_the_size_and_target_the_plan_took_it_at(self):
        served = self.served()
        other = tar_member(f"{VERSION}/{self.SLOT}", json.dumps(fp(5)).encode())
        # The older record's bundle points the slot elsewhere; the newer, which the plan takes it from, has no bundle.
        self.record("101", 1, {VERSION: [(self.SLOT, len(other[1]), fp(5))]}, created=NOW - HOUR,
                    bundle=self.bundle([other]))
        self.record("101", 2, {VERSION: served}, produced=self.PRODUCED)
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.bundles_copied(), [])
        with open(os.path.join(self.dest, self.SLOT)) as handle:
            self.assertEqual(json.load(handle), fp(1))
        self.assertEqual(result.removed, {})

    def test_a_bundled_slot_naming_another_answer_is_downloaded_on_its_own(self):
        served = self.served()
        wrong = tar_member(f"{VERSION}/{self.SLOT}", json.dumps(fp(5)).encode())
        self.assertEqual(len(wrong[1]), self.sizes[self.SLOT], "the same size as the record gives")
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT), wrong, self.member(self.VARIANT)]))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(result.removed, {})
        self.assertEqual(result.by_kind, {"alts": 1, "slots": 1, "variants": 1})
        with open(os.path.join(self.dest, self.SLOT)) as handle:
            self.assertEqual(json.load(handle), fp(1))
        self.assertEqual(self.single(), [self.SLOT])
        self.assertEqual((result.bundled_objects, result.fallback_objects), (2, 1))

    def test_the_newest_bundle_that_covers_an_object_is_the_one_downloaded(self):
        served = self.served()
        self.record("101", 1, {VERSION: [self.ALT]}, created=NOW - HOUR, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT)], ms=1))
        self.record("101", 2, {VERSION: served}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(n) for n in served], ms=2))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.bundles_copied(), ["replay-cache/bundles/101/bundle-2.tar.gz"],
                         "the older bundle holds nothing the newer does not")
        self.assertEqual(self.counts(result), {"fetched": 1, "objects": 3, "fallback": 0, "missing": 0, "unusable": 0})

    def test_two_bundles_holding_one_object_each_give_what_the_other_does_not(self):
        served = self.served()
        self.record("101", 1, {VERSION: [self.ALT, self.VARIANT]}, created=NOW - HOUR, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT), self.member(self.VARIANT)], ms=1))
        self.record("101", 2, {VERSION: [self.ALT, self.SLOT]}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(self.ALT), self.member(self.SLOT)], ms=2))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(len(self.bundles_copied()), 2)
        self.assertEqual(self.counts(result), {"fetched": 2, "objects": 3, "fallback": 0, "missing": 0, "unusable": 0})
        self.assertEqual(self.single(), [])

    def test_a_left_out_alternate_comes_out_of_a_chosen_bundle_for_its_restore(self):
        served = self.served()
        left_out = f"alts/{fp(1)}-{fp(8)}.json"
        self.objects(VERSION, left_out)
        self.record("101", 1, {VERSION: served + [left_out]}, produced={VERSION: {fp(1): [fp(7), fp(8)]}},
                    bundle=self.bundle([self.member(n) for n in served + [left_out]]))
        bundle = self.fetcher()._bundle(json.loads(self.bundle_record()), "101")
        out = self.fetcher()._fetch_bundles([bundle], {self.SLOT: (self.sizes[self.SLOT], fp(1))},
                                            {left_out: (self.sizes[left_out], "")}, {"101"},
                                            self.dest + "-stage", FC.Fetched())
        self.assertEqual(sorted(out), sorted([self.SLOT, left_out]))

    def test_a_build_the_case_filter_leaves_out_brings_no_bundle(self):
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                    runs=[{"case": "other", "rep": 1, "outcome": "pass"}],
                    bundle=self.bundle([self.member(n) for n in served]))
        self.record("102", 1, {VERSION: served}, produced=self.PRODUCED,
                    runs=[{"case": "a", "rep": 1, "outcome": "pass"}])
        result = self.fetcher(cases=["a"]).fetch(self.dest)
        self.assertEqual(self.bundles_copied(), [])
        self.assertEqual((result.bundles_fetched, result.fallback_objects), (0, 3))

    def test_the_summary_reports_bundles(self):
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED,
                    bundle=self.bundle([self.member(n) for n in served[:2]]))
        out = io.StringIO()
        original = FC.default_run
        FC.default_run = self.bucket
        try:
            with contextlib.redirect_stdout(out):
                # The records' clock, not the wall clock: the window is 30 hours from NOW.
                self.assertEqual(FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION],
                                         clock=lambda: NOW), 0)
        finally:
            FC.default_run = original
        self.assertEqual(json.loads(out.getvalue())["bundles"],
                         {"fetched": 1, "bytes": json.loads(self.bundle_record())["bundle"]["bytes"], "objects": 2,
                          "fallback_objects": 1, "missing": 0, "unusable": 0})

    def test_main_reads_the_window_from_the_clock_it_is_given(self):
        # A record 40 hours before NOW is outside the 30-hour window on NOW's clock, whatever the date today.
        served = self.served()
        self.record("101", 1, {VERSION: served}, produced=self.PRODUCED, created=NOW - 40 * HOUR,
                    bundle=self.bundle([self.member(n) for n in served]))
        out = io.StringIO()
        original = FC.default_run
        FC.default_run = self.bucket
        try:
            with contextlib.redirect_stdout(out):
                status = FC.main(["--bucket", BUCKET, "--dest", self.dest, "--version", VERSION], clock=lambda: NOW)
        finally:
            FC.default_run = original
        self.assertEqual((status, json.loads(out.getvalue())["records"]), (1, 0))

    def bundle_record(self):
        return self.read_record(1)


class RerecordBuildTest(unittest.TestCase):
    """A re-record (one job, its own name, main's newer commit) is trusted, pools as uncompared, and never anchors."""

    setUp = FetchTest.setUp
    fetcher = FetchTest.fetcher
    record = FetchTest.record
    objects = FetchTest.objects
    NEXT_GITHUB = FetchTest.NEXT_GITHUB
    night = PreferAnchorTest.night
    arrived = PreferAnchorTest.arrived
    rules = PreferAnchorTest.rules
    ANCHOR_SHARDS = PreferAnchorTest.ANCHOR_SHARDS
    JOBS = PreferAnchorTest.JOBS
    NEWEST = PreferAnchorTest.NEWEST
    RERECORD = "300"
    NIGHT_COMMIT, RERECORD_COMMIT = "a" * 40, "e" * 40

    def plant(self, rerecord_roots):
        """The anchor night's four shards, then a re-record eight hours later of a listed case.

        The re-record gives an answer at the anchor's key 1 and at a key of
        its own, 3, and counts `rerecord_roots`.
        """
        jobs = [dict(self.NEXT_GITHUB, name=job, commit=self.NIGHT_COMMIT) for job in self.JOBS]
        for i, (build, job) in enumerate(zip(self.ANCHOR_SHARDS, jobs)):
            self.night(build, NOW - 8 * HOUR + i, self.NEWEST if i == 0 else {SHARD_KEY + i: {SHARD_KEY + i: 1}},
                       {FRONT_ROOT: MANY, WORKER_ROOT: MANY} if i == 0 else {}, job=job,
                       runs=_runs("probe-a", "other"))
        self.night(self.RERECORD, NOW, {1: {8: 3}, 3: {9: 3}}, rerecord_roots,
                   job=dict(self.NEXT_GITHUB, name="ci-kube-agents-replay-rerecord", commit=self.RERECORD_COMMIT),
                   runs=_runs("probe-a"))

    def test_it_pools_as_uncompared_beside_the_anchor_even_when_its_prompts_changed(self):
        for roots in ({FRONT_ROOT: MANY, WORKER_ROOT: MANY}, {FRONT_ROOT: MANY, CHANGED_WORKER_ROOT: MANY}):
            with self.subTest(changed=CHANGED_WORKER_ROOT in roots):
                self.setUp()
                self.plant(roots)
                result = self.fetcher(cases=["probe-a"]).fetch(self.dest)
                self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS), "the night of most shards anchors")
                self.assertEqual(self.rules(result), {(self.RERECORD,): FC.NIGHT_UNCOMPARED})
                self.assertIn(self.RERECORD, result.case_builds, "its records list a graded run of the case")
                self.assertEqual(self.arrived(1), [7, 8], "at the anchor's key it adds an answer")
                self.assertEqual(self.arrived(3), [9], "and it brings its own keys")
                self.assertEqual(result.skipped, {})

    def test_the_lane_still_replays_the_nightlys_commit(self):
        self.plant({FRONT_ROOT: MANY, CHANGED_WORKER_ROOT: MANY})
        night = self.fetcher().night_commit()
        self.assertEqual((night.commit, night.builds), (self.NIGHT_COMMIT, sorted(self.ANCHOR_SHARDS)))
        self.assertFalse(night.no_majority)

    # A night's shards publish their first records from 00:20 to 01:30 UTC; MIDNIGHT is that 00:00.
    MIDNIGHT = NOW - 10 * HOUR
    SHARD_STARTS = (20 * 60, 40 * 60, 60 * 60, 90 * 60)

    def around_the_night(self, rerecord_offset, name="ci-kube-agents-replay-rerecord"):
        """The night's four shards at their usual starts, and a build of `name` starting `rerecord_offset` from 00:00."""
        for i, (build, job) in enumerate(zip(self.ANCHOR_SHARDS, self.JOBS)):
            self.night(build, self.MIDNIGHT + self.SHARD_STARTS[i],
                       self.NEWEST if i == 0 else {SHARD_KEY + i: {SHARD_KEY + i: 1}},
                       {FRONT_ROOT: MANY, WORKER_ROOT: MANY} if i == 0 else {},
                       job=dict(self.NEXT_GITHUB, name=job, commit=self.NIGHT_COMMIT), runs=_runs("probe-a"))
        self.night(self.RERECORD, self.MIDNIGHT + rerecord_offset, {1: {8: 3}, 3: {9: 3}},
                   {FRONT_ROOT: MANY, CHANGED_WORKER_ROOT: MANY},
                   job=dict(self.NEXT_GITHUB, name=name, commit=self.RERECORD_COMMIT), runs=_runs("probe-a"))

    def test_a_rerecord_close_to_the_night_never_joins_it(self):
        # 21:00 the evening before and 03:25 after: both within NIGHT_SPAN_HOURS of a shard's start.
        for offset in (-3 * HOUR, 3 * HOUR + 25 * 60):
            with self.subTest(hours=offset / HOUR):
                self.setUp()
                self.around_the_night(offset)
                result = self.fetcher(cases=["probe-a"]).fetch(self.dest)
                self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS))
                self.assertEqual(result.night_commit_builds, {self.NIGHT_COMMIT: list(self.ANCHOR_SHARDS)})
                self.assertEqual(self.rules(result), {(self.RERECORD,): FC.NIGHT_UNCOMPARED})
                self.assertEqual(self.arrived(1), [7, 8], "it pools at the anchor's key, not as the anchor")
                self.assertEqual(self.arrived(3), [9])
                night = self.fetcher().night_commit()
                self.assertEqual((night.commit, night.builds, night.answers),
                                 (self.NIGHT_COMMIT, sorted(self.ANCHOR_SHARDS), {}))

    def test_a_rerecord_close_to_an_older_night_is_not_judged_with_it(self):
        # Yesterday's night lacks tonight's worker root, so it differs and gives up its answers at the
        # anchor's keys; a re-record that started within the span of its shards is not part of it.
        jobs = [dict(self.NEXT_GITHUB, name=job, commit=self.NIGHT_COMMIT) for job in self.JOBS]
        for i, (build, job) in enumerate(zip(self.ANCHOR_SHARDS, jobs)):
            self.night(build, NOW + i, self.NEWEST if i == 0 else {SHARD_KEY + i: {SHARD_KEY + i: 1}},
                       {FRONT_ROOT: MANY, WORKER_ROOT: MANY} if i == 0 else {}, job=job, runs=_runs("probe-a"))
        older = ("101", "102", "103", "104")
        for i, (build, job) in enumerate(zip(older, jobs)):
            self.night(build, NOW - 24 * HOUR + i, {SHARD_KEY + 10 + i: {1: 1}},
                       {FRONT_ROOT: MANY} if i == 0 else {}, job=job, runs=_runs("probe-a"))
        self.night(self.RERECORD, NOW - 24 * HOUR + 3 * HOUR, {1: {8: 3}}, {FRONT_ROOT: MANY},
                   job=dict(self.NEXT_GITHUB, name="ci-kube-agents-replay-rerecord", commit=self.RERECORD_COMMIT),
                   runs=_runs("probe-a"))
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {older: FC.NIGHT_ANCHOR_PREFERRED, (self.RERECORD,): FC.NIGHT_UNCOMPARED})
        self.assertEqual(self.arrived(1), [7, 8], "the re-record's answer at the anchor's key is kept")

    def test_a_rerecord_whose_newest_record_is_ungraded_still_joins_no_night(self):
        # Its last pass could not read verdicts (runs: []), so it names no job in `names`; its job name still decides.
        jobs = [dict(self.NEXT_GITHUB, name=job, commit=self.NIGHT_COMMIT) for job in self.JOBS]
        for i, (build, job) in enumerate(zip(self.ANCHOR_SHARDS, jobs)):
            self.night(build, NOW + i, self.NEWEST if i == 0 else {SHARD_KEY + i: {SHARD_KEY + i: 1}},
                       {FRONT_ROOT: MANY, WORKER_ROOT: MANY} if i == 0 else {}, job=job, runs=_runs("probe-a"))
        older = ("101", "102", "103", "104")
        for i, (build, job) in enumerate(zip(older, jobs)):
            self.night(build, NOW - 24 * HOUR + i, {SHARD_KEY + 10 + i: {1: 1}},
                       {FRONT_ROOT: MANY} if i == 0 else {}, job=job, runs=_runs("probe-a"))
        rerecord = dict(self.NEXT_GITHUB, name="ci-kube-agents-replay-rerecord", commit=self.RERECORD_COMMIT)
        self.night(self.RERECORD, NOW - 24 * HOUR + 3 * HOUR, {1: {8: 3}}, {FRONT_ROOT: MANY}, job=rerecord,
                   runs=_runs("probe-a"))
        self.record(self.RERECORD, 2, {}, runs=[], created=NOW - 24 * HOUR + 4 * HOUR, job=rerecord,
                    counts={VERSION: {fp(1): {fp(8): 3}}}, roots={VERSION: {FRONT_ROOT: MANY}})
        result = self.fetcher().fetch(self.dest)
        self.assertEqual(self.rules(result), {older: FC.NIGHT_ANCHOR_PREFERRED, (self.RERECORD,): FC.NIGHT_UNCOMPARED})
        self.assertEqual(self.arrived(1), [7, 8], "the re-record's answer at the anchor's key is kept")

    def test_print_commit_names_the_nightlys_commit(self):
        self.around_the_night(3 * HOUR + 25 * 60)
        status, out, _ = PrintCommitTest.main(self)
        self.assertEqual((status, out.strip()), (0, self.NIGHT_COMMIT))

    def test_a_shard_rerun_at_the_same_hour_still_chains_into_the_night(self):
        # Only the re-record's own name keeps a build out: another job at 21:00 joins as before.
        self.around_the_night(-3 * HOUR, name="ci-kube-agents-eval-nightly-main-e")
        result = self.fetcher().fetch(self.dest)
        self.assertIn(self.RERECORD, result.night_builds)

    def test_the_name_is_the_one_the_driver_and_the_gate_use(self):
        import rerecord_gate
        self.assertIs(rerecord_gate.RERECORD_JOB_NAME, FC.RERECORD_JOB_NAME)
        ci_env = pathlib.Path(__file__).resolve().parents[1] / "ci-env.sh"
        self.assertIn(f'readonly REPLAY_RERECORD_JOB_NAME="{FC.RERECORD_JOB_NAME}"', ci_env.read_text())

    def test_before_tonights_shards_it_is_still_not_the_anchor(self):
        # Only yesterday's night and the re-record are in the window: the night still has most jobs.
        self.plant({FRONT_ROOT: MANY})
        result = self.fetcher(clock=lambda: NOW + 21 * HOUR).fetch(self.dest)
        self.assertEqual(result.night_builds, list(self.ANCHOR_SHARDS))


if __name__ == "__main__":
    unittest.main()
