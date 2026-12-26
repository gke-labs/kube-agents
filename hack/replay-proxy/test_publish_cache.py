"""Publishing a nightly's recorded answers: every one a graded run gave, passing or failing, each name written once."""

import csv
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import publish_cache as P
from test_run_attribution import World, created, front, worker

VERSION = "f246cb61aa625224"
BUCKET = "replay-cache-bucket"
POD = "inference-replay-shadow-abc12-xyz34"
# A second proxy pod, whose name sorts before POD's.
EARLIER_POD = "inference-replay-shadow-abc12-aaaaa"


def fp(n):
    return f"{n:064x}"


class FakeBucket:
    """`gcloud storage cp --no-clobber` into a directory: an existing object is never replaced."""

    def __init__(self, root):
        self.root = root
        self.fail = False
        # Command kinds (the Publisher's: publish, publish_record) that fail.
        self.fail_kinds = set()
        self.calls = []
        # Each call's timeout, by kind, in call order.
        self.timeouts = []

    def path(self, url):
        assert url.startswith("gs://"), url
        return os.path.join(self.root, url[len("gs://"):])

    def __call__(self, kind, cmd, timeout, input=None, env=None):
        self.calls.append((kind, list(cmd)))
        self.timeouts.append((kind, timeout))
        assert cmd[:3] == ["gcloud", "storage", "cp"] and "--no-clobber" in cmd, cmd
        if self.fail or kind in self.fail_kinds:
            return None
        if "-I" in cmd:
            dest = self.path(cmd[-1])
            os.makedirs(dest, exist_ok=True)
            rows = []
            for src in filter(None, input.decode().split("\n")):
                target = os.path.join(dest, os.path.basename(src))
                rows.append((src, "skip" if os.path.exists(target) else "OK"))
                if not os.path.exists(target):
                    shutil.copyfile(src, target)
            manifest = next((a.split("=", 1)[1] for a in cmd if a.startswith("--manifest-path=")), None)
            if manifest is not None:
                # As `gcloud storage cp --manifest-path` writes it, sources as given.
                with open(manifest, "w", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["Source", "Destination", "Start", "End", "Md5", "Source Size",
                                     "Bytes Transferred", "Result", "Description"])
                    for src, result in rows:
                        writer.writerow([src, f"gs://dest/{os.path.basename(src)}", "", "", "", "", "", result, ""])
        else:
            target = self.path(cmd[-1])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if not os.path.exists(target):
                shutil.copyfile(cmd[-2], target)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def objects(self):
        """Every object but the bundles (`*.tar.gz`), by key under the bucket, as text."""
        out = {}
        for dirpath, _, names in os.walk(self.root):
            for name in names:
                full = os.path.join(dirpath, name)
                if name.endswith(P.BUNDLE_SUFFIX):
                    continue
                with open(full) as handle:
                    out[os.path.relpath(full, os.path.join(self.root, BUCKET))] = handle.read()
        return out


class PublishTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.world = World(root)
        self.keep = root
        self.pod_dir = os.path.join(root, "pods", POD)
        os.makedirs(os.path.join(self.pod_dir, "logs"))
        self.bucket = FakeBucket(os.path.join(root, "bucket"))
        self.publisher = P.Publisher(keep_dir=self.keep, verdicts_dir=self.world.verdicts, bucket=BUCKET,
                                     build="1790000000000000000", run=self.bucket, clock=self.clock)
        self.now = 1_800_000_000.0

    def clock(self):
        self.now += 1
        return self.now

    def cache_file(self, rel, content, pod_dir=None):
        path = os.path.join(pod_dir or self.pod_dir, "cache", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(content)

    def answer(self, n, version=VERSION, pod_dir=None):
        self.cache_file(f"answers/{fp(n)}.json", json.dumps(
            {"fingerprint": fp(n), "answer": {"content": f"answer {n}"}, "normalizer_version": version}), pod_dir)

    def write_logs(self, pod_dir=None, lines=None):
        pod_dir = pod_dir or self.pod_dir
        os.makedirs(os.path.join(pod_dir, "logs"), exist_ok=True)
        lines = [{"event": "replay_shadow_start", "normalizer_version": VERSION}] + (
            self.world.lines if lines is None else lines)
        with open(os.path.join(pod_dir, "logs", "seg-1.jsonl"), "w") as handle:
            handle.write("\n".join(json.dumps(l) for l in lines) + "\n")

    def test_answers_from_passing_and_failing_runs_go_up(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "fail", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.world.request(worker("t_22222222"), fp(2), recorded=True)
        self.answer(1)
        self.answer(2)
        self.answer(3)  # saved, but no line of this pod recorded it
        self.write_logs()
        report = self.publisher.publish(final=True)
        objects = self.bucket.objects()
        self.assertIn(f"replay-cache/{VERSION}/answers/{fp(1)}.json", objects)
        self.assertIn(f"replay-cache/{VERSION}/answers/{fp(2)}.json", objects, "a failing run's answer too")
        self.assertNotIn(f"replay-cache/{VERSION}/answers/{fp(3)}.json", objects)
        self.assertEqual(report["decisions"], {"pass": 1, "fail": 1, "no_recording_line": 1})

    def test_an_answer_saved_by_background_traffic_goes_up_when_a_passing_run_gave_it(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_99999999"), fp(1), recorded=True, answer="A")
        self.world.request(worker("t_11111111"), fp(1), answer="A")
        self.world.request(worker("t_99999999"), fp(2), recorded=True, answer="A")
        self.world.request(worker("t_11111111"), fp(2), answer="B")
        self.answer(1)
        self.answer(2)
        self.write_logs()
        report = self.publisher.publish(final=True)
        objects = self.bucket.objects()
        self.assertIn(f"replay-cache/{VERSION}/answers/{fp(1)}.json", objects)
        self.assertNotIn(f"replay-cache/{VERSION}/answers/{fp(2)}.json", objects, "the run got another answer")
        self.assertEqual(report["decisions"], {"pass": 1, "unattributed": 1})

    def test_a_slot_goes_up_only_with_its_answer_and_variants_go_up_flat(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.world.request(worker("t_99999999"), fp(2), recorded=True)  # no graded run's card
        self.answer(1)
        self.answer(2)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)))
        self.cache_file(f"slots/{fp(11)}.json", json.dumps(fp(2)))
        self.cache_file(f"variants/{fp(20)}/{'a' * 16}.json", "")
        self.cache_file(f"messages/{'b' * 16}.json", json.dumps("text"))
        self.write_logs()
        self.publisher.publish(final=True)
        objects = self.bucket.objects()
        prefix = f"replay-cache/{VERSION}"
        self.assertIn(f"{prefix}/slots/{fp(10)}.json", objects)
        self.assertNotIn(f"{prefix}/slots/{fp(11)}.json", objects, "its answer came from no graded run")
        self.assertIn(f"{prefix}/variants/{fp(20)}-{'a' * 16}.json", objects)
        self.assertIn(f"{prefix}/messages/{'b' * 16}.json", objects)

    def two_pods_one_slot(self):
        """Each pod saved its own answer for one slot key, and its own pointer to it; EARLIER_POD sorts first.

        EARLIER_POD's answer came from a card no graded run worked, so it never goes up."""
        earlier = os.path.join(self.keep, "pods", EARLIER_POD)
        mine = self.world.request(worker("t_11111111"), fp(1), recorded=True)
        theirs = self.world.request(worker("t_22222222"), fp(2), recorded=True)
        self.answer(1, pod_dir=earlier)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)), pod_dir=earlier)
        self.write_logs(pod_dir=earlier, lines=[mine])
        self.answer(2)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(2)))
        self.write_logs(lines=[theirs])

    def test_a_slot_whose_answer_did_not_go_up_does_not_hide_another_pods_for_the_same_key(self):
        self.two_pods_one_slot()
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.publisher.publish(final=True)
        slot = f"replay-cache/{VERSION}/slots/{fp(10)}.json"
        self.assertEqual(json.loads(self.bucket.objects().get(slot, "null")), fp(2),
                         "the graded pod's pointer goes up, though the other pod's sorts first")
        objects = {o["name"]: o for o in self._records()[-1]["objects"][VERSION]}
        self.assertEqual(objects[f"slots/{fp(10)}.json"]["target"], fp(2))

    def test_a_slot_waits_for_its_answer_across_calls(self):
        self.two_pods_one_slot()
        self.publisher.publish()
        self.assertEqual(self.bucket.objects().get(f"replay-cache/{VERSION}/slots/{fp(10)}.json"), None,
                         "the second pod's answer is not graded yet")
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.publisher.publish()
        self.assertEqual(json.loads(self.bucket.objects()[f"replay-cache/{VERSION}/slots/{fp(10)}.json"]), fp(2))

    def test_a_pointer_whose_answer_is_already_up_wins_over_one_that_may_fail_to_go_up(self):
        # The other pod's answer went up on an earlier call; the earlier pod's
        # (sorting first) is graded only now, and its upload fails. The slot
        # still goes up, with the pointer whose answer is in the bucket.
        earlier = os.path.join(self.keep, "pods", EARLIER_POD)
        mine = self.world.request(worker("t_11111111"), fp(1), recorded=True)
        theirs = self.world.request(worker("t_22222222"), fp(2), recorded=True)
        self.answer(1, pod_dir=earlier)
        self.write_logs(pod_dir=earlier, lines=[mine])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.answer(2)
        self.write_logs(lines=[theirs])
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 1})
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)), pod_dir=earlier)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(2)))
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        bucket = self.bucket

        def answers_fail(kind, cmd, timeout, input=None, env=None):
            if "/answers" in cmd[-1]:
                bucket.calls.append((kind, list(cmd)))
                return None
            return bucket(kind, cmd, timeout, input=input, env=env)

        self.publisher.run = answers_fail
        self.publisher.publish(final=True)
        self.assertEqual(json.loads(self.bucket.objects()[f"replay-cache/{VERSION}/slots/{fp(10)}.json"]), fp(2))

    def test_a_slot_kept_after_its_answer_went_up_follows_it(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 1})
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)))
        self.assertEqual(self.publisher.publish(final=True)["uploaded"], {"slots": 1},
                         "its answer is in the bucket from an earlier call")

    def alternate(self, n, answer, version=VERSION, pod_dir=None, root=None):
        entry = {"fingerprint": fp(n), "answer": {"content": f"answer {answer[0]}"}, "normalizer_version": version}
        if root is not None:
            # (settings hash, first message's diagnosis hash), as replay_proxy.py
            # saves them; the key's message hash drifts, so it differs.
            entry.update(diag_settings_hash=root[0], diag_message_hashes=[root[1], "e" * 16],
                         message_hashes=["f" * 16, "e" * 16])
        self.cache_file(f"alts/{fp(n)}/{answer}.json", json.dumps(entry), pod_dir)

    def test_each_reps_answer_goes_up_whether_its_run_passed_or_failed(self):
        # Two reps answered one request differently: rep 1 (failed) and rep 2
        # (passed) each keep their answer, beside each other.
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=True, answer=b)
        self.alternate(1, a)
        self.alternate(1, b)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)))
        self.write_logs()
        report = self.publisher.publish(final=True)
        objects = self.bucket.objects()
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{b}.json", objects)
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{a}.json", objects, "the failing run's answer too")
        self.assertIn(f"replay-cache/{VERSION}/slots/{fp(10)}.json", objects, "the key has an answer up")
        self.assertEqual(report["decisions"], {"pass": 1, "fail": 1})
        record = self._records()[-1]
        self.assertEqual(record["produced"], {VERSION: {fp(1): [a, b]}})
        self.assertEqual(record["produced_counts"], {VERSION: {fp(1): {a: 1, b: 1}}})
        slot = next(o for o in record["objects"][VERSION] if o["name"].startswith("slots/"))
        self.assertEqual(slot["target"], fp(1))

    def test_the_same_answer_from_a_failing_and_a_passing_rep_goes_up_counted_twice(self):
        # Rep 1 failed and saved the shared answer first; rep 2 passed with the
        # same answer, which record mode did not save again (recorded=false).
        a = "a" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=False, answer=a)
        self.alternate(1, a)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{a}.json", self.bucket.objects())
        self.assertEqual(report["decisions"], {"fail": 1}, "decided by both graded runs, one of which failed")
        self.assertEqual(self._records()[-1]["produced"], {VERSION: {fp(1): [a]}})
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 2}}})

    def test_look_alike_answers_are_each_decided_by_their_own_stored_answer(self):
        # kanban_show(12) and kanban_show(13): one answer_variant identity,
        # two stored answers. Each rep vouches for its own file only.
        identity, x, y = "a" * 64, "c" * 64, "d" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=identity, answer_hash=x)
        self.world.request(worker("t_22222222"), fp(1), recorded=True, answer=identity, answer_hash=y)
        self.alternate(1, x)
        self.alternate(1, y)
        self.write_logs()
        report = self.publisher.publish(final=True)
        objects = self.bucket.objects()
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{x}.json", objects)
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{y}.json", objects)
        self.assertEqual(report["decisions"], {"pass": 1, "fail": 1})
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {x: 1, y: 1}}})

    def test_an_untagged_cardless_answer_is_not_published_even_after_a_passing_continuation(self):
        # Two reps' front doors sent one request and answered in different
        # stored bytes; each went on to its own card, and nothing tags the
        # openings. Neither answer can be tied to a run, so neither goes up.
        x, y = "1" * 64, "2" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=x)
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=y)
        self.world.request(front({"role": "assistant", "content": "X"}, *created("t_11111111")), fp(2),
                           prior=(f"ctx-{fp(1)}", "V"))
        self.world.request(front({"role": "assistant", "content": "Y"}, *created("t_22222222")), fp(3),
                           prior=(f"ctx-{fp(1)}", "V"))
        self.alternate(1, x)
        self.alternate(1, y)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertFalse(self.published(x))
        self.assertFalse(self.published(y))
        self.assertEqual(report["decisions"], {"untagged": 2})

    # Two front doors sent one request with no card of their own; the failing
    # rep answered X, the passing rep a look-alike Y (same answer_variant "V",
    # an age or a number apart). Each line carries its rep's tag.
    X, Y = "1" * 64, "2" * 64

    def tagged_openings(self, x_answer=None):
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=self.X, tag=World.tag("case-a", 1))
        self.world.request(front(), fp(1), recorded=x_answer is None, answer="V", answer_hash=x_answer or self.Y,
                           tag=World.tag("case-a", 2))
        self.alternate(1, self.X)
        if x_answer is None:
            self.alternate(1, self.Y)

    def published(self, answer):
        return f"replay-cache/{VERSION}/alts/{fp(1)}-{answer}.json" in self.bucket.objects()

    def test_tagged_cardless_answers_from_a_failing_and_a_passing_rep_are_both_published(self):
        # No card, no continuation logged: the tag alone decides each.
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.tagged_openings()
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertTrue(self.published(self.X))
        self.assertTrue(self.published(self.Y))
        self.assertEqual(report["decisions"], {"fail": 1, "pass": 1})

    def test_an_interval_pass_holds_an_ungraded_reps_answer_until_its_case_is_graded(self):
        self.world.run("case-a", 2, "pass", ["t_22222222"])  # rep 1 still running
        self.tagged_openings()
        self.write_logs()
        report = self.publisher.publish(final=False)
        self.assertFalse(self.published(self.X))
        self.assertTrue(self.published(self.Y))
        self.assertEqual(report["decisions"], {"pending": 1, "pass": 1})
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.publisher.publish(final=True)
        self.assertTrue(self.published(self.X), "graded later, a fail, which publishes too")

    def test_a_cardless_answer_a_failing_and_a_passing_rep_gave_identically_goes_up(self):
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.tagged_openings(x_answer=self.X)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertTrue(self.published(self.X))
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {self.X: 2}}})

    def test_a_retried_attempts_cardless_answer_is_not_published(self):
        # Rep 2's first attempt answered Y and was retried; the graded attempt
        # (another run id) passed without asking again.
        self.world.run("case-a", 2, "pass", ["t_22222222"], run_id="devops-bench-retry")
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=self.Y,
                           tag=World.tag("case-a", 2, "devops-bench-first"))
        self.alternate(1, self.Y)
        self.write_logs()
        report = self.publisher.publish(final=False)
        self.assertFalse(self.published(self.Y))
        self.assertEqual(report["decisions"], {"unattributed": 1})

    def test_a_tag_and_card_that_disagree_refuse_the_answer_and_are_counted(self):
        a = "a" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a, tag=World.tag("case-a", 1))
        self.world.request(worker("t_11111111"), fp(1), answer=a, tag=World.tag("case-a", 2))
        self.alternate(1, a)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertFalse(self.published(a), "one producer agrees and passed, but the other's attribution is broken")
        self.assertEqual(report["decisions"], {"disagree": 1})
        self.assertEqual(report["tag_card_disagreements"], 1)
        self.assertEqual(self._records()[-1]["tag_card_disagreements"], 1)

    def test_a_record_counts_tagged_cardless_producers_like_carded_ones(self):
        a = "a" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.run("case-a", 3, "fail", ["t_33333333"])
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=a, tag=World.tag("case-a", 1))
        self.world.request(front(), fp(1), answer="V", answer_hash=a, tag=World.tag("case-a", 1))
        self.world.request(worker("t_22222222"), fp(1), answer="V", answer_hash=a)
        self.world.request(front(), fp(1), answer="V", answer_hash=a, tag=World.tag("case-a", 3))
        self.world.request(front(), fp(1), answer="V", answer_hash=a)
        self.alternate(1, a)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 4}}},
                         "rep 1 twice by tag, rep 2 by card, failing rep 3 by tag; the untagged line counts nothing")

    def test_the_same_answer_from_failing_reps_only_goes_up(self):
        a = "a" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.run("case-a", 2, "fail", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=False, answer=a)
        self.alternate(1, a)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{a}.json", self.bucket.objects())
        self.assertEqual(report["decisions"], {"fail": 1})
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 2}}})

    def test_an_infra_or_blocked_attempts_answers_go_up_and_count(self):
        # bench-gate graded these attempts as neither pass nor fail, but the
        # model really gave these answers to these requests.
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "infra", ["t_11111111"])
        self.world.run("case-a", 2, "blocked", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(front(), fp(1), recorded=True, answer="V", answer_hash=b, tag=World.tag("case-a", 2))
        self.alternate(1, a)
        self.alternate(1, b)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertTrue(self.published(a))
        self.assertTrue(self.published(b))
        self.assertEqual(report["decisions"], {"fail": 2}, "decided as not passing, and published")
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 1, b: 1}}})

    def test_an_answer_only_background_traffic_gave_stays(self):
        # A card no graded run worked (an alert's triage, another Cluster
        # Agent's turn): not an eval run's answer, so it neither goes up nor counts.
        a = "a" * 64
        self.world.run("case-a", 1, "fail", ["t_11111111"])
        self.world.request(worker("t_99999999"), fp(1), recorded=True, answer=a)
        self.alternate(1, a)
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertFalse(self.published(a))
        self.assertEqual(report["decisions"], {"unattributed": 1})

    def test_a_passing_reps_unstorable_copy_of_the_answer_is_no_evidence(self):
        a = "a" * 64
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_99999999"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), answer=a, unstorable=["fallback"])
        self.alternate(1, a)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertNotIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{a}.json", self.bucket.objects())

    def test_two_passing_reps_answers_both_go_up(self):
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=True, answer=b)
        self.alternate(1, a)
        self.alternate(1, b)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["produced"], {VERSION: {fp(1): [a, b]}})

    def test_an_alternate_is_decided_by_the_line_that_gave_that_answer(self):
        # A line that recorded another answer to the key is no evidence for this one.
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.alternate(1, b)  # saved, but no line recorded this answer
        self.write_logs()
        report = self.publisher.publish(final=True)
        self.assertNotIn(f"replay-cache/{VERSION}/alts/{fp(1)}-{b}.json", self.bucket.objects())
        self.assertEqual(report["decisions"], {"no_recording_line": 1})

    def test_an_alternate_already_in_the_bucket_is_never_overwritten(self):
        b = "b" * 64
        earlier = self.bucket.path(f"gs://{BUCKET}/replay-cache/{VERSION}/alts/{fp(1)}-{b}.json")
        os.makedirs(os.path.dirname(earlier))
        with open(earlier, "w") as handle:
            handle.write("an earlier night's copy of the same answer")
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=b)
        self.alternate(1, b)
        self.write_logs()
        self.publisher.publish(final=True)
        with open(earlier) as handle:
            self.assertEqual(handle.read(), "an earlier night's copy of the same answer")
        self.assertEqual(self._records()[-1]["produced"], {VERSION: {fp(1): [b]}},
                         "tonight's graded run produced that answer, whichever night wrote the object")

    def test_a_record_counts_how_often_graded_runs_produced_each_answer(self):
        # Rep 1 asked twice and got a both times; rep 2 got a once and b once;
        # rep 3 failed with a, which counts too.
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.run("case-a", 3, "fail", ["t_33333333"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_11111111"), fp(1), answer=a)
        self.world.request(worker("t_22222222"), fp(1), answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=True, answer=b)
        self.world.request(worker("t_33333333"), fp(1), answer=a)
        self.alternate(1, a)
        self.alternate(1, b)
        self.write_logs()
        self.publisher.publish(final=True)
        record = self._records()[-1]
        self.assertEqual(record["produced"], {VERSION: {fp(1): [a, b]}})
        self.assertEqual(record["produced_counts"], {VERSION: {fp(1): {a: 4, b: 1}}})

    def test_a_later_call_counts_again_an_answer_an_earlier_call_put_up(self):
        a = "a" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])  # rep 2 still running
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), answer=a)
        self.alternate(1, a)
        self.write_logs()
        self.publisher.publish(final=False)
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 1}}})
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.publisher.publish(final=True)
        last = self._records()[-1]
        self.assertEqual(last["produced"], {}, "already up: this call confirmed nothing new")
        self.assertEqual(last["produced_counts"], {VERSION: {fp(1): {a: 2}}}, "but it counted it again")

    def test_an_answer_not_put_up_is_not_counted(self):
        a, b = "a" * 64, "b" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_99999999"), fp(1), recorded=True, answer=b)
        self.alternate(1, a)
        self.alternate(1, b)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["produced_counts"], {VERSION: {fp(1): {a: 1}}})

    def test_a_record_sums_its_counts_by_conversation_root(self):
        # Keys 1 and 2 start from one root (the same system prompt and tools),
        # key 3 from another; key 4's entry has no hashes and counts for no root.
        a, b = "a" * 64, "b" * 64
        front_root, worker_root = ("1" * 64, "2" * 16), ("3" * 64, "4" * 16)
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "fail", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), recorded=True, answer=b)
        self.world.request(worker("t_11111111"), fp(2), recorded=True, answer=a)
        self.world.request(worker("t_11111111"), fp(3), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(3), answer=a)
        self.world.request(worker("t_11111111"), fp(4), recorded=True, answer=a)
        self.alternate(1, a, root=front_root)
        self.alternate(1, b, root=front_root)
        self.alternate(2, a, root=front_root)
        self.alternate(3, a, root=worker_root)
        self.alternate(4, a)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["root_counts"],
                         {VERSION: {"1" * 64 + "-" + "2" * 16: 3, "3" * 64 + "-" + "4" * 16: 2}})

    def test_a_later_call_counts_a_root_again_for_an_answer_already_up(self):
        a = "a" * 64
        root = ("1" * 64, "2" * 16)
        self.world.run("case-a", 1, "pass", ["t_11111111"])  # rep 2 still running
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.world.request(worker("t_22222222"), fp(1), answer=a)
        self.alternate(1, a, root=root)
        self.write_logs()
        self.publisher.publish(final=False)
        self.assertEqual(self._records()[-1]["root_counts"], {VERSION: {"1" * 64 + "-" + "2" * 16: 1}})
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["root_counts"], {VERSION: {"1" * 64 + "-" + "2" * 16: 2}},
                         "the newest record holds the fullest count, as produced_counts does")

    def test_an_entry_root_needs_both_hashes_in_their_shape(self):
        good = {"diag_settings_hash": "1" * 64, "diag_message_hashes": ["2" * 16, "3" * 16]}
        self.assertEqual(P.entry_root(good), "1" * 64 + "-" + "2" * 16)
        for broken in ({}, {"diag_settings_hash": "1" * 64}, {"diag_message_hashes": ["2" * 16]},
                       dict(good, diag_message_hashes=[]), dict(good, diag_settings_hash="not hex"),
                       dict(good, diag_message_hashes=[None])):
            with self.subTest(entry=broken):
                self.assertEqual(P.entry_root(broken), "")

    def test_an_entry_root_takes_the_diagnosis_hash_of_the_first_message(self):
        # The key's message hash shares a placeholder mapping with the rest of
        # the request, so it drifts; the diagnosis hash does not.
        entry = {"diag_settings_hash": "1" * 64, "diag_message_hashes": ["2" * 16], "message_hashes": ["9" * 16]}
        self.assertEqual(P.entry_root(entry), "1" * 64 + "-" + "2" * 16)
        older = {"diag_settings_hash": "1" * 64, "message_hashes": ["9" * 16]}
        self.assertEqual(P.entry_root(older), "1" * 64 + "-" + "9" * 16,
                         "an entry saved before diag_message_hashes falls back to the key's")

    def test_the_first_night_to_record_a_key_keeps_it(self):
        earlier = self.bucket.path(f"gs://{BUCKET}/replay-cache/{VERSION}/answers/{fp(1)}.json")
        os.makedirs(os.path.dirname(earlier))
        with open(earlier, "w") as handle:
            handle.write("an earlier night's answer")
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.publisher.publish(final=True)
        with open(earlier) as handle:
            self.assertEqual(handle.read(), "an earlier night's answer")
        record = self._records()[-1]
        self.assertEqual([o["name"] for o in record["objects"][VERSION]], [f"answers/{fp(1)}.json"],
                         "the record still names it, so the lane fetches the earlier night's copy")

    def test_an_answer_waits_until_its_case_is_graded_and_goes_up_once(self):
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.assertEqual(self.publisher.publish()["decisions"], {"pending": 1})
        self.assertEqual(self.bucket.objects(), {})
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 1})
        self.assertEqual(self.publisher.publish()["uploaded"], {}, "never uploaded twice")

    def test_a_tagged_opening_waits_for_its_case_then_goes_up(self):
        self.world.request(front(), fp(1), recorded=True, answer="A", tag=World.tag("case-a", 1))
        self.answer(1)
        self.write_logs()
        self.assertEqual(self.publisher.publish()["decisions"], {"pending": 1})
        self.world.run("case-a", 1, "pass", ["t_00000001"])
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 1})

    def test_records_name_the_recording_job(self):
        self.publisher.job = P.job_identity("ci-kube-agents-eval-nightly", "", "ab" * 20)
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertEqual(self._records()[-1]["job"],
                         {"name": "ci-kube-agents-eval-nightly", "mode": "next", "forge": "github",
                          "commit": "ab" * 20})
        self.assertEqual(P.job_identity("gl", "gitlab"),
                         {"name": "gl", "mode": "next", "forge": "gitlab", "commit": ""})

    def test_records_give_each_objects_size_and_each_slots_target(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)))
        self.write_logs()
        self.publisher.publish(final=True)
        objects = {o["name"]: o for o in self._records()[-1]["objects"][VERSION]}
        self.assertEqual(objects[f"slots/{fp(10)}.json"]["target"], fp(1))
        self.assertEqual(objects[f"answers/{fp(1)}.json"]["bytes"],
                         os.path.getsize(os.path.join(self.pod_dir, "cache", "answers", f"{fp(1)}.json")))

    def test_a_kept_segment_is_read_again_only_once_it_changes(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        reads = []
        original = P.RA.read_lines
        P.RA.read_lines = lambda paths: reads.append(list(paths)) or original(paths)
        self.addCleanup(setattr, P.RA, "read_lines", original)
        self.publisher.publish()
        first = len(reads)
        self.publisher.publish()
        self.assertEqual(len(reads), first, "nothing changed, nothing is parsed again")

    def test_an_answer_from_another_normalizer_version_is_dropped(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1, version="0000000000000000")
        self.write_logs()
        self.assertEqual(self.publisher.publish(final=True)["decisions"], {"version_mismatch": 1})

    def test_a_failed_upload_is_retried_and_its_names_recorded_then(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.bucket.fail = True
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 0})
        self.bucket.fail = False
        self.publisher.publish(final=True)
        self.assertIn(f"answers/{fp(1)}.json", [o["name"] for o in self._records()[-1]["objects"][VERSION]])
        runs = self._records()[-1]["runs"]
        self.assertEqual(runs, [{"case": "case-a", "rep": 1, "outcome": "pass"}])

    def test_names_whose_record_failed_go_in_the_next_record(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.run("case-a", 2, "pass", ["t_22222222"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True)
        self.answer(1)
        self.write_logs()
        self.bucket.fail_kinds = {"publish_record"}
        self.assertEqual(self.publisher.publish()["uploaded"], {"answers": 1})
        self.assertEqual(self._records(), [], "the record did not go up")
        self.bucket.fail_kinds = set()
        self.world.request(worker("t_22222222"), fp(2), recorded=True)
        self.answer(2)
        self.write_logs()
        self.publisher.publish()
        [record] = self._records()
        self.assertEqual(sorted(o["name"] for o in record["objects"][VERSION]),
                         [f"answers/{fp(1)}.json", f"answers/{fp(2)}.json"],
                         "the earlier call's names ride in the next record, or no lane would ever fetch them")

    def test_every_cache_layout_shape_maps_to_a_name_the_lane_accepts(self):
        import fetch_cache
        import replay_cache
        shapes = [(sub, f"{fp(1)}.json") for sub in ("answers", "slots", "messages")]
        shapes.append(("variants", f"{fp(2)}/{'a' * 16}.json"))
        shapes.append(("alts", f"{fp(2)}/{fp(3)}.json"))
        fetcher = fetch_cache.Fetcher(bucket=BUCKET, version=VERSION, run=self.bucket)
        for sub, rel in shapes:
            with self.subTest(sub=sub):
                self.assertTrue(replay_cache.CACHE_REL_RE.match(f"{sub}/{rel}"))
                name = P.object_name(sub, rel)
                self.assertTrue(P.OBJECT_NAME_RE.match(name), name)
                item = {"name": name, "bytes": 1}
                if sub == "slots":
                    item["target"] = fp(1)
                self.assertEqual(fetcher._confirmed({"objects": {VERSION: [item]}})[0][0], name)

    def test_object_names_refuse_anything_outside_the_layout(self):
        self.assertEqual(P.object_name("variants", f"{fp(1)}/{'a' * 16}.json"), f"variants/{fp(1)}-{'a' * 16}.json")
        for sub, rel in (("answers", "../x.json"), ("answers", f"{fp(1)}.tmp"), ("slots", f"a/{fp(1)}.json"),
                         ("variants", f"{fp(1)}.json"), ("other", f"{fp(1)}.json"), ("answers", "ABC.json")):
            with self.subTest(sub=sub, rel=rel):
                self.assertIsNone(P.object_name(sub, rel))

    def test_names_with_a_trailing_newline_are_refused(self):
        self.assertIsNone(P.object_name("answers", f"{fp(1)}.json\n"))
        for pattern, good in ((P.SAFE_HEX, fp(1)), (P.OBJECT_NAME_RE, f"variants/{fp(1)}-{'a' * 16}.json"),
                              (P.NORMALIZER_VERSION_RE, VERSION), (P.POD_NAME_RE, POD),
                              (P.BUILD_RE, "1790000000000000000"), (P.BUCKET_RE, BUCKET)):
            with self.subTest(pattern=pattern.pattern):
                self.assertTrue(pattern.match(good))
                self.assertIsNone(pattern.match(good + "\n"))
        self.assertFalse(P.valid_bucket_and_build(BUCKET + "\n", "1790000000000000000"))
        self.assertFalse(P.valid_bucket_and_build(BUCKET, "1790000000000000000\n"))

    def graded_alternate_slot_variant_message(self):
        """One graded alternate, a slot to its key, a variant and a stored message, all on one call."""
        a = "a" * 64
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.world.request(worker("t_11111111"), fp(1), recorded=True, answer=a)
        self.alternate(1, a)
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(1)))
        self.cache_file(f"variants/{fp(20)}/{'c' * 16}.json", "")
        self.cache_file(f"messages/{'d' * 16}.json", json.dumps("text"))
        self.write_logs()
        return [f"alts/{fp(1)}-{a}.json", f"slots/{fp(10)}.json", f"variants/{fp(20)}-{'c' * 16}.json"]

    def bundle_members(self, record):
        """The bundle a record names, read from the bucket: member -> bytes."""
        import tarfile
        path = self.bucket.path(f"gs://{BUCKET}/replay-cache/bundles/1790000000000000000/{record['bundle']['name']}")
        with open(path, "rb") as handle:
            self.assertEqual(P.hashlib.sha256(handle.read()).hexdigest(), record["bundle"]["sha256"])
        self.assertEqual(os.path.getsize(path), record["bundle"]["bytes"])
        with tarfile.open(path, "r:gz") as archive:
            return {m.name: archive.extractfile(m).read() for m in archive.getmembers()}

    def test_a_call_bundles_the_served_objects_its_record_confirms_and_no_message(self):
        served = self.graded_alternate_slot_variant_message()
        self.publisher.publish(final=True)
        record = self._records()[-1]
        bundle = record["bundle"]
        self.assertRegex(bundle["name"], P.BUNDLE_NAME_RE)
        self.assertEqual(bundle["name"][len("bundle-"):-len(".tar.gz")],
                         [n for n in self.bucket.objects() if "/publish-" in n][-1].rsplit("publish-")[1][:-5],
                         "named by the record's own time")
        expected = sorted(f"{VERSION}/{name}" for name in served)
        self.assertEqual(bundle["members"], expected, "no stored message")
        members = self.bundle_members(record)
        self.assertEqual(sorted(members), expected)
        objects = self.bucket.objects()
        for name in served:
            self.assertEqual(members[f"{VERSION}/{name}"].decode(), objects[f"replay-cache/{VERSION}/{name}"],
                             "each member is the object that went up")
        sizes = {o["name"]: o["bytes"] for o in record["objects"][VERSION]}
        self.assertEqual({n: len(members[f"{VERSION}/{n}"]) for n in served}, {n: sizes[n] for n in served})

    def test_a_bundle_is_written_once_under_bundles_never_under_builds(self):
        self.graded_alternate_slot_variant_message()
        self.publisher.publish(final=True)
        [cmd] = [cmd for kind, cmd in self.bucket.calls if kind == "publish_bundle"]
        self.assertIn("--no-clobber", cmd, "write-once: never replaces an object at its key")
        self.assertEqual(cmd[-1], f"gs://{BUCKET}/replay-cache/bundles/1790000000000000000/"
                                  f"{self._records()[-1]['bundle']['name']}",
                         "a fetch from before bundles refuses any key under builds/ that is not a record")

    def test_a_record_names_no_bundle_when_the_bundle_did_not_go_up(self):
        self.graded_alternate_slot_variant_message()
        self.bucket.fail_kinds = {"publish_bundle"}
        self.publisher.publish(final=True)
        record = self._records()[-1]
        self.assertNotIn("bundle", record)
        self.assertEqual(len(record["objects"][VERSION]), 4, "the objects are still confirmed one by one")

    def test_a_call_that_confirms_only_messages_writes_no_bundle(self):
        self.world.run("case-a", 1, "pass", ["t_11111111"])
        self.cache_file(f"messages/{'d' * 16}.json", json.dumps("text"))
        self.write_logs()
        self.publisher.publish(final=True)
        self.assertNotIn("bundle", self._records()[-1])
        self.assertNotIn("publish_bundle", [kind for kind, _ in self.bucket.calls])

    def test_objects_whose_record_failed_go_in_the_next_calls_bundle(self):
        served = self.graded_alternate_slot_variant_message()
        self.bucket.fail_kinds = {"publish_record"}
        self.publisher.publish(final=False)
        self.bucket.fail_kinds = set()
        self.publisher.publish(final=True)
        record = self._records()[-1]
        self.assertEqual(record["bundle"]["members"], sorted(f"{VERSION}/{name}" for name in served))
        self.assertEqual(sorted(self.bundle_members(record)), record["bundle"]["members"])

    def test_a_file_copied_over_since_it_went_up_is_left_out_of_the_bundle(self):
        served = self.graded_alternate_slot_variant_message()
        self.bucket.fail_kinds = {"publish_record"}
        self.publisher.publish(final=False)
        self.bucket.fail_kinds = set()
        # The slot's local copy now points elsewhere, at another size than the record gives.
        self.cache_file(f"slots/{fp(10)}.json", json.dumps(fp(123456)) + " ")
        self.publisher.publish(final=True)
        members = self._records()[-1]["bundle"]["members"]
        self.assertNotIn(f"{VERSION}/{served[1]}", members)
        self.assertIn(f"{VERSION}/{served[0]}", members)

    def test_a_bundle_cut_short_by_an_error_is_abandoned_whole(self):
        import tarfile
        self.graded_alternate_slot_variant_message()
        original = tarfile.TarFile.addfile
        calls = []

        def addfile(archive, info, fileobj=None):
            calls.append(info.name)
            if len(calls) == 2:
                # A member's header and part of its data are out when the read fails.
                archive.fileobj.write(b"x" * tarfile.BLOCKSIZE)
                raise OSError("unexpected end of data")
            return original(archive, info, fileobj)

        with mock.patch.object(tarfile.TarFile, "addfile", addfile):
            report = self.publisher.publish(final=True)
        self.assertEqual(len(calls), 2, "nothing after the failed member is added")
        self.assertNotIn("bundle", self._records()[-1])
        self.assertNotIn("publish_bundle", [kind for kind, _ in self.bucket.calls])
        self.assertEqual(report["bundle"], P.BUNDLE_FAILED)

    def test_a_bundle_upload_has_its_own_bound_and_leaves_the_record_its_time(self):
        for left, expected in ((None, P.BUNDLE_UPLOAD_TIMEOUT_SECONDS), (1000.0, P.BUNDLE_UPLOAD_TIMEOUT_SECONDS),
                               (60.0, 60.0 - P.BUNDLE_RECORD_RESERVE_SECONDS)):
            with self.subTest(left=left):
                self.setUp()
                self.publisher.time_left = lambda: left
                self.graded_alternate_slot_variant_message()
                report = self.publisher.publish(final=True)
                self.assertEqual([t for kind, t in self.bucket.timeouts if kind == "publish_bundle"], [expected])
                self.assertEqual(report["bundle"], P.BUNDLE_UPLOADED)
                self.assertIn("bundle", self._records()[-1])

    def test_the_time_writing_the_bundle_took_is_counted_before_its_upload(self):
        # Time enough before the bundle is written; past the reserve once it is.
        lefts = iter([1000.0, P.BUNDLE_RECORD_RESERVE_SECONDS + P.BUNDLE_MIN_UPLOAD_SECONDS - 1])
        self.publisher.time_left = lambda: next(lefts)
        self.graded_alternate_slot_variant_message()
        report = self.publisher.publish(final=True)
        self.assertNotIn("publish_bundle", [kind for kind, _ in self.bucket.calls])
        self.assertNotIn("bundle", self._records()[-1])
        self.assertEqual(report["bundle"], P.BUNDLE_SKIPPED_DEADLINE)

    def test_a_bundle_upload_is_bound_by_the_time_left_after_it_was_written(self):
        lefts = iter([1000.0, 55.0])
        self.publisher.time_left = lambda: next(lefts)
        self.graded_alternate_slot_variant_message()
        self.publisher.publish(final=True)
        self.assertEqual([t for kind, t in self.bucket.timeouts if kind == "publish_bundle"],
                         [55.0 - P.BUNDLE_RECORD_RESERVE_SECONDS])

    def test_a_call_near_its_deadline_writes_its_record_without_a_bundle(self):
        self.publisher.time_left = lambda: P.BUNDLE_RECORD_RESERVE_SECONDS + P.BUNDLE_MIN_UPLOAD_SECONDS - 1
        self.graded_alternate_slot_variant_message()
        report = self.publisher.publish(final=True)
        self.assertNotIn("publish_bundle", [kind for kind, _ in self.bucket.calls])
        record = self._records()[-1]
        self.assertNotIn("bundle", record)
        self.assertEqual(len(record["objects"][VERSION]), 4)
        self.assertEqual(report["bundle"], P.BUNDLE_SKIPPED_DEADLINE)

    def test_an_object_an_earlier_night_wrote_stays_out_of_the_bundle(self):
        served = self.graded_alternate_slot_variant_message()
        earlier = self.bucket.path(f"gs://{BUCKET}/replay-cache/{VERSION}/{served[0]}")
        os.makedirs(os.path.dirname(earlier))
        with open(earlier, "w") as handle:
            handle.write("an earlier night's copy, which --no-clobber keeps")
        self.publisher.publish(final=True)
        record = self._records()[-1]
        self.assertIn(served[0], [o["name"] for o in record["objects"][VERSION]], "still confirmed in the bucket")
        self.assertEqual(record["bundle"]["members"], sorted(f"{VERSION}/{n}" for n in served[1:]),
                         "the fetch downloads the bucket's copy of it on its own")
        self.assertNotIn(f"{VERSION}/{served[0]}", self.bundle_members(record))

    def test_an_upload_whose_manifest_cannot_be_read_names_nothing_written(self):
        stage = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stage, ignore_errors=True)
        items = {f"alts/{fp(1)}-{'a' * 64}.json": "/x"}
        self.assertEqual(P.written_names(os.path.join(stage, "missing.csv"), items), set())
        manifest = os.path.join(stage, "m.csv")
        with open(manifest, "w") as handle:
            handle.write("Source,Result\n")
            handle.write(f"file://{stage}/{fp(1)}-{'a' * 64}.json,OK\n")
            handle.write(f"{stage}/other.json,OK\n")
        self.assertEqual(P.written_names(manifest, items), set(items), "a file:// source counts by its base name")

    def _records(self):
        out = []
        for name, content in sorted(self.bucket.objects().items()):
            if name.startswith("replay-cache/builds/1790000000000000000/publish-"):
                out.append(json.loads(content))
        return out


if __name__ == "__main__":
    unittest.main()
