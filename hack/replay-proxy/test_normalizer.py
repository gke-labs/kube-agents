"""The normalizer's rules, one test per rule, with the cases each rule must leave alone."""

import calendar
import dataclasses
import json
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import normalizer

NOW = calendar.timegm(datetime(2026, 11, 3, 12, 0, 0).timetuple())


def norm(text, keep_ips=False):
    return normalizer.Normalizer(NOW, keep_ips).text(text)


def request(*contents, **extra):
    body = {"model": "model-default", "messages": [{"role": "user", "content": c} for c in contents]}
    body.update(extra)
    return body


def fp(body, now=NOW, context=normalizer.KeyContext("sum", "litellm:1")):
    return normalizer.fingerprint(normalizer.normalize_request(body, now), context)


class IdentifierTest(unittest.TestCase):
    def test_kanban_task_ids_are_numbered_by_first_appearance(self):
        self.assertEqual(norm("t_3c176184 then t_9a02e1f7 then t_3c176184"), "⟦TASK_1⟧ then ⟦TASK_2⟧ then ⟦TASK_1⟧")

    def test_uuid(self):
        self.assertEqual(norm("uid 0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b"), "uid ⟦UID_1⟧")

    def test_hermes_session_id(self):
        self.assertEqual(norm("session 20261102_002640_791a68"), "session ⟦SESSION_1⟧")

    def test_a2a_task_and_inject_message_ids(self):
        self.assertEqual(norm("task-0123456789abcdef via inj-1793347681123"), "⟦A2ATASK_1⟧ via ⟦INJ_1⟧")

    def test_gke_node_keeps_cluster_and_pool(self):
        self.assertEqual(
            norm("on gke-seeded-a-default-pool-1a2b3c4d-wxyz"), "on gke-seeded-a-default-pool-⟦NODE_1⟧"
        )

    def test_replicaset_pod_keeps_workload_name(self):
        self.assertEqual(norm("pod web-7d4b9c8f6d-x2k9p"), "pod web-⟦PODHASH_1⟧-⟦POD_1⟧")

    def test_kubelet_pod_namespace_form_keys_as_the_same_pod(self):
        # Kubelet writes `<pod>_<namespace>(<uid>)`; `_` would defeat `\b`.
        self.assertEqual(
            norm("pod/web-7d4b9c8f6d-x2k9p: back-off restarting failed container=api pod=web-7d4b9c8f6d-x2k9p_shop("
                 "0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b)"),
            "pod/web-⟦PODHASH_1⟧-⟦POD_1⟧: back-off restarting failed container=api pod=web-⟦PODHASH_1⟧-⟦POD_1⟧_shop(⟦UID_1⟧)",
        )
        self.assertEqual(
            fp(request("in pod web-7d4b9c8f6d-x2k9p_shop(0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b)")),
            fp(request("in pod web-5c65f5fdf7-jz8qt_shop(1a2b3c4d-1b3d-4e5f-8a9b-0c1d2e3f4a5b)")),
        )
        self.assertEqual(norm("web-7d4b9c8f6d-x2k9p_shop( and web-5c65f5fdf7-jz8qt_shop("),
                         "web-⟦PODHASH_1⟧-⟦POD_1⟧_shop( and web-⟦PODHASH_2⟧-⟦POD_2⟧_shop(")

    def test_pod_shape_joined_by_underscore_without_the_kubelet_parenthesis_stays(self):
        for text in ("web-7d4b9c8f6d-x2k9p_shop", "web-7d4b9c8f6d-x2k9p_shop ()", "web-7d4b9c8f6d-x2k9p_Shop(",
                     "web-7d4b9c8f6d-x2k9p_(", "web-7d4b9c8f6d-x2k9p_shop-(", "web-7d4b9c8f6d-x2k9pz_shop("):
            self.assertEqual(norm(text), text)

    def test_word_with_vowels_is_not_a_pod_suffix(self):
        self.assertEqual(norm("kube-proxy-config-server"), "kube-proxy-config-server")

    def test_scratch_file_suffix(self):
        self.assertEqual(norm("/tmp/plan_1793347681_4821.json"), "/tmp/plan⟦SCRATCH_1⟧.json")

    def test_hermes_terminal_output_cache_file(self):
        self.assertEqual(
            norm("/opt/data/profiles/platform/cache/terminal-output/out-1793347681-125114-89b0.log"),
            "/opt/data/profiles/platform/cache/terminal-output/out-⟦TERMOUT_1⟧.log",
        )

    def test_keyed_numbers_in_text(self):
        self.assertEqual(
            norm('resourceVersion: "48213"\ngeneration: 7012\npid 4821\n"run_id": 1203, "id": 9901'),
            'resourceVersion: "⟦NUM_1⟧"\ngeneration: ⟦NUM_2⟧\npid ⟦NUM_5⟧\n"run_id": ⟦NUM_3⟧, "id": ⟦NUM_4⟧',
        )

    def test_keyed_numbers_in_structure(self):
        out = normalizer.Normalizer(NOW, False).walk({"metadata": {"resourceVersion": "48213", "generation": 3104}})
        self.assertEqual(out, {"metadata": {"generation": "⟦NUM_1⟧", "resourceVersion": "⟦NUM_2⟧"}})

    def test_short_keyed_numbers_are_swapped(self):
        # Kanban run ids are short counters that differ per run (190 vs 202).
        self.assertEqual(norm('"run_id": "190"'), norm('"run_id": "202"'))
        self.assertIn("⟦NUM_1⟧", norm("generation: 7"))

    def test_timing_jitter_within_the_hour_does_not_change_the_key(self):
        # A card read 50 s or 70 s after it was claimed must give the same key.
        self.assertEqual(norm('"created_at": %d' % (NOW - 50)), norm('"created_at": %d' % (NOW - 70)))
        # Inside the hour the side still counts: expired 20 minutes ago is not valid for 20 more.
        self.assertNotEqual(norm('"expires": %d' % (NOW + 20 * 60)), norm('"expires": %d' % (NOW - 20 * 60)))
        self.assertNotEqual(norm('"created_at": %d' % (NOW - 50)), norm('"created_at": %d' % (NOW - 3 * 3600)))

    def test_any_run_id_key_is_swapped(self):
        self.assertEqual(norm('"current_run_id": 190'), norm('"current_run_id": 200'))
        out = normalizer.Normalizer(NOW, False).walk({"current_run_id": 190, "parent_run_id": 7})
        self.assertNotIn("190", json.dumps(out))

    def test_kanban_comment_id_is_swapped(self):
        # kanban_comment's result: the comment's row id counts every comment on
        # the install's board, so each run gets a later one (41, then 43).
        def comment(cid, task="t_57626387"):
            return {"role": "tool", "tool_call_id": "call_1", "content": json.dumps({
                "ok": True, "task_id": task, "comment_id": cid, "task_status": "running",
                "comment_reaches": "the worker running this card right now", "completion_posts_to_chat": True})}
        self.assertEqual(fp({"model": "m", "messages": [comment(41)]}),
                         fp({"model": "m", "messages": [comment(43, task="t_f3c26f19")]}))
        out = normalizer.Normalizer(NOW, False).walk({"comment_id": 41})
        self.assertEqual(out, {"comment_id": "⟦NUM_1⟧"})
        self.assertEqual(norm('comment_id: 41'), norm('comment_id: 43'))
        self.assertEqual(norm('"comment_id": "41"'), '"comment_id": "⟦NUM_1⟧"')
        # What the card is doing stays in the key.
        self.assertNotEqual(norm(json.dumps({"comment_id": 41, "task_status": "running"})),
                            norm(json.dumps({"comment_id": 41, "task_status": "done"})))

    def test_comment_id_lookalikes_stay_literal(self):
        for text in ('"comment_count": 41', '"comments": 41', 'last_comment_id: 41', 'xcomment_id=41',
                     'comment 41'):
            self.assertNotIn("⟦NUM", norm(text), text)
        out = normalizer.Normalizer(NOW, False).walk({"last_comment_id": 41, "comment_count": 41, "comment_id": "c-41"})
        self.assertEqual(out, {"comment_count": 41, "comment_id": "c-41", "last_comment_id": 41})

    def test_heartbeat_events_are_left_out_of_the_key(self):
        def card(events):
            return norm(json.dumps({"task": {"id": "t_11111111", "status": "running"}, "events": events}))
        claimed = {"kind": "claimed", "payload": None}
        beat = {"kind": "heartbeat", "payload": None}
        self.assertEqual(card([claimed]), card([claimed, beat, beat]))
        self.assertNotEqual(card([claimed]), card([claimed, {"kind": "completed", "payload": None}]))

    def test_queued_events_are_left_out_of_the_key(self):
        def card(events):
            return norm(json.dumps({"task": {"id": "t_11111111", "status": "running"}, "events": events}))
        claimed = {"kind": "claimed", "payload": None, "created_at": 1793700000}
        queued = {"kind": "queued", "created_at": 1793700100, "run_id": None, "payload": {
            "note": "Queued: the system is busy. Your request will start when a worker frees up.",
            "running": 4, "limit": 5, "background_running": 0}}
        self.assertEqual(card([claimed]), card([claimed, queued]))
        self.assertNotEqual(card([claimed]), card([claimed, {"kind": "reclaimed", "payload": None}]))

    def test_a_dropped_events_unrestorable_values_still_count_against_an_answer(self):
        walker = normalizer.Normalizer(NOW, False)
        walker.walk({"events": [{"kind": "queued", "created_at": 1793700100, "payload": {"note": "busy since 2026-11-05"}},
                                {"kind": "heartbeat", "payload": {"note": "pod up 5m ago"}}]})
        self.assertTrue(walker.mapping.answer_repeats_bare_number("waited since 1793700100"))
        self.assertTrue(walker.mapping.answer_repeats_age("logs --since 5m"))
        self.assertTrue(walker.mapping.answer_repeats_date("busy since 2026-11-05"))
        # A throwaway walk numbers nothing: the next placeholder is still the first.
        self.assertEqual(walker.mapping.counts, {})

    def test_a_queued_events_counts_count_against_an_answer_about_the_queue(self):
        walker = normalizer.Normalizer(NOW, False)
        walker.walk({"events": [{"kind": "queued", "payload": {
            "note": "Queued: the system is busy.", "running": 4, "limit": 5, "ahead": 6, "background_running": False}}]})
        mapping = walker.mapping
        for answer in ("It waited behind 6 other tasks.", "The card was queued with 4 running.", "running: 4 of limit=5",
                       "6 tasks ahead of it"):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.answer_repeats_bare_number(answer))
        # The same small numbers anywhere else are not the queue's.
        for answer in ("replicas: 4", "All 5 clusters are healthy.", "pool-6 has 6 nodes", "1 minor version"):
            with self.subTest(answer=answer):
                self.assertFalse(mapping.answer_repeats_bare_number(answer))
        # A boolean is no count.
        self.assertFalse(mapping.answer_repeats_bare_number("background_running: 0 in the queue"))

    def test_expires_is_a_time_key(self):
        self.assertEqual(norm('"expires": 1793759016'), norm('"expires": 1793759100'))
        self.assertIn("⟦TIME_", norm('"expires": 1793759016'))

    def test_state_stays_literal(self):
        text = "restartCount: 4\nreplicas: 3\nversion 1.30.5-gke.1014001\nzone us-central1-a\nscore 0.82"
        self.assertEqual(norm(text), text)


class PodAnswerTest(unittest.TestCase):
    """An answer naming a pod the request never held is refused, whatever placeholders its parts have."""

    def test_an_answer_pairing_a_bound_suffix_with_another_hash_is_refused(self):
        mapping = normalizer.normalize_request(request("pods web-7d4b9c8f6d-x2k9p and web-5c65f5fdf7-q8rtz"), NOW).mapping
        for answer in ("restart web-8b9f7c6d5d-x2k9p", "restart web-7d4b9c8f6d-q8rtz"):
            self.assertTrue(mapping.has_identifier(mapping.apply_to_answer(answer)), answer)
        self.assertFalse(mapping.has_identifier(mapping.apply_to_answer("restart web-5c65f5fdf7-q8rtz")))


    def test_a_label_naming_a_hash_the_key_kept_literal_is_saved(self):
        mapping = normalizer.normalize_request(request("ReplicaSet web-7d4b9c8f6d stalled", "web-7d4b9c8f6d-x2k9p"), NOW).mapping
        stored = mapping.apply_to_answer("kubectl get pods -l pod-template-hash=7d4b9c8f6d")
        self.assertEqual(stored, "kubectl get pods -l pod-template-hash=7d4b9c8f6d")
        self.assertFalse(mapping.has_identifier(stored))
        self.assertFalse(mapping.identifier_left_literal(stored))
        self.assertTrue(mapping.has_identifier(mapping.apply_to_answer("kubectl get pods -l pod-template-hash=8b9f7c6d5d")))

    def test_a_pods_suffix_is_swapped_only_after_its_hash(self):
        # A 5-digit suffix is also a port; bare, it stays as written and is put back nowhere.
        recorded = normalizer.normalize_request(request("pod web-7d4b9c8f6d-52478 crashed"), NOW).mapping
        stored = recorded.apply_to_answer("restart web-7d4b9c8f6d-52478; it listens on port 52478")
        self.assertEqual(stored, "restart web-⟦PODHASH_1⟧-⟦POD_1⟧; it listens on port 52478")
        self.assertFalse(recorded.identifier_left_literal(stored))
        self.assertFalse(recorded.has_identifier(stored))
        current = normalizer.normalize_request(request("pod web-5c65f5fdf7-x2k9p crashed"), NOW).mapping
        self.assertEqual(current.restore(stored), ("restart web-5c65f5fdf7-x2k9p; it listens on port 52478", []))


    def test_a_pod_in_a_log_path_is_refused_when_its_hash_stayed_literal(self):
        # Only the suffix is bound; no pattern reads these shapes, so the guard looks for the pair itself.
        mapping = normalizer.normalize_request(request("ReplicaSet web-7d4b9c8f6d stalled",
                                                       "pod web-7d4b9c8f6d-52478 crashing"), NOW).mapping
        for answer in ("tail /var/log/containers/web-7d4b9c8f6d-52478_shop_app-0a1b.log",
                       "ls /var/log/pods/shop_web-7d4b9c8f6d-52478_1234abcd/"):
            stored = mapping.apply_to_answer(answer)
            self.assertEqual(stored, answer)
            self.assertTrue(mapping.identifier_left_literal(stored), answer)
        self.assertFalse(mapping.identifier_left_literal(mapping.apply_to_answer("it listens on port 52478")))

    def test_a_bound_suffix_after_another_hash_counts_as_left_literal(self):
        mapping = normalizer.normalize_request(request("pod web-7d4b9c8f6d-x2k9p"), NOW).mapping
        self.assertTrue(mapping.identifier_left_literal("restart web-8b9f7c6d5d-x2k9p"))

class MappingCopyTest(unittest.TestCase):
    def test_a_copy_holds_each_field_by_name_in_containers_of_its_own(self):
        original = normalizer.Mapping()
        for number, f in enumerate(dataclasses.fields(original)):
            value = getattr(original, f.name)
            # A distinct value per field, so a copy that moved one field's value into another fails.
            if isinstance(value, dict):
                setattr(original, f.name, {f.name: str(number)})
            elif isinstance(value, (set, list)):
                setattr(original, f.name, type(value)([f.name]))
            elif isinstance(value, bool):
                setattr(original, f.name, not value)
        copied = original.copy()
        for f in dataclasses.fields(original):
            self.assertEqual(getattr(copied, f.name), getattr(original, f.name), f.name)
            if isinstance(getattr(original, f.name), (dict, set, list)):
                self.assertIsNot(getattr(copied, f.name), getattr(original, f.name), f.name)


class TemplateHashTest(unittest.TestCase):
    """A pod's template hash keys as its ReplicaSet's and label's, apart from its 5 random characters."""

    DESCRIBE = ("Name: web-{pod}-x2k9p\nLabels: app=web\n        pod-template-hash={label}\n"
                "Controlled By: ReplicaSet/web-{rs}\n")

    def describe(self, pod, label=None, rs=None):
        return self.DESCRIBE.format(pod=pod, label=label or pod, rs=rs or pod)

    def test_a_pod_from_another_replicaset_than_its_label_and_controller_keys_apart(self):
        self.assertNotEqual(fp(request(self.describe("7d4b9c8f6d"))),
                            fp(request(self.describe("5c65f5fdf7", label="7d4b9c8f6d", rs="7d4b9c8f6d"))))

    def test_replicas_from_one_replicaset_key_apart_from_replicas_from_two(self):
        one = "web-7d4b9c8f6d-x2k9p   Running\nweb-7d4b9c8f6d-q8rtz   Running\n"
        two = "web-7d4b9c8f6d-x2k9p   Running\nweb-5c65f5fdf7-q8rtz   Running\n"
        self.assertNotEqual(fp(request(one)), fp(request(two)))
        rollout = "NewReplicaSet: web-7d4b9c8f6d (2/2 replicas created)\n"
        self.assertNotEqual(fp(request(rollout + one)), fp(request(rollout + two)))

    def test_one_rollout_keys_alike_across_runs_whatever_its_hash(self):
        self.assertEqual(fp(request(self.describe("7d4b9c8f6d"))), fp(request(self.describe("5c65f5fdf7"))))
        labels = json.dumps({"metadata": {"labels": {"pod-template-hash": "7d4b9c8f6d"},
                                          "ownerReferences": [{"kind": "ReplicaSet", "name": "web-7d4b9c8f6d"}]}})
        self.assertEqual(normalizer.normalize_request(request(labels), NOW).messages[0]["content"],
                         json.dumps({"metadata": {"labels": {"pod-template-hash": "⟦PODHASH_1⟧"}, "ownerReferences": [
                             {"kind": "ReplicaSet", "name": "web-⟦PODHASH_1⟧"}]}}, ensure_ascii=False))
        self.assertEqual(fp(request(labels)), fp(request(labels.replace("7d4b9c8f6d", "5c65f5fdf7"))))
        self.assertEqual(norm("pod web-7d4b9c8f6d-x2k9p, then web-7d4b9c8f6d-q8rtz, of rs/web-7d4b9c8f6d"),
                         "pod web-⟦PODHASH_1⟧-⟦POD_1⟧, then web-⟦PODHASH_1⟧-⟦POD_2⟧, of rs/web-⟦PODHASH_1⟧")

    def test_restore_puts_back_this_runs_pod_and_replicaset(self):
        recorded = normalizer.normalize_request(request(self.describe("7d4b9c8f6d")), NOW).mapping
        stored = recorded.apply_to_answer("web-7d4b9c8f6d-x2k9p (ReplicaSet web-7d4b9c8f6d, pod-template-hash=7d4b9c8f6d)")
        self.assertEqual(stored, "web-⟦PODHASH_1⟧-⟦POD_1⟧ (ReplicaSet web-⟦PODHASH_1⟧, pod-template-hash=⟦PODHASH_1⟧)")
        self.assertFalse(recorded.identifier_left_literal(stored))
        current = normalizer.normalize_request(request(self.describe("5c65f5fdf7").replace("x2k9p", "jz8qt")), NOW)
        self.assertEqual(current.mapping.restore(stored),
                         ("web-5c65f5fdf7-jz8qt (ReplicaSet web-5c65f5fdf7, pod-template-hash=5c65f5fdf7)", []))
        # A hash the answer writes in no shape the swap reads is left literal, so the answer is not saved.
        self.assertTrue(recorded.identifier_left_literal(recorded.apply_to_answer("hash 7d4b9c8f6dz or x7d4b9c8f6d")))

    def test_a_replicaset_named_before_any_pod_of_it_keeps_its_pods_hash_literal(self):
        # Bound in the pod name only, the earlier literal would stop saying whether the pod is that ReplicaSet's.
        a = request("ReplicaSet/web-7d4b9c8f6d is stalled", "web-7d4b9c8f6d-x2k9p   CrashLoopBackOff")
        b = request("ReplicaSet/web-7d4b9c8f6d is stalled", "web-5c65f5fdf7-x2k9p   CrashLoopBackOff")
        self.assertEqual([m["content"] for m in normalizer.normalize_request(a, NOW).messages],
                         ["ReplicaSet/web-7d4b9c8f6d is stalled", "web-7d4b9c8f6d-⟦POD_1⟧   CrashLoopBackOff"])
        self.assertNotEqual(fp(a), fp(b))
        recorded = normalizer.normalize_request(a, NOW).mapping
        stored = recorded.apply_to_answer("Pod web-7d4b9c8f6d-x2k9p belongs to ReplicaSet web-7d4b9c8f6d.")
        self.assertEqual(stored, "Pod web-7d4b9c8f6d-⟦POD_1⟧ belongs to ReplicaSet web-7d4b9c8f6d.")
        self.assertFalse(recorded.identifier_left_literal(stored))
        self.assertFalse(recorded.has_identifier(stored))
        again = normalizer.normalize_request(request("ReplicaSet/web-7d4b9c8f6d is stalled",
                                                     "web-7d4b9c8f6d-jz8qt   CrashLoopBackOff"), NOW).mapping
        self.assertEqual(again.restore(stored), ("Pod web-7d4b9c8f6d-jz8qt belongs to ReplicaSet web-7d4b9c8f6d.", []))

    def test_every_earlier_place_a_replicaset_can_be_named_keeps_pods_apart(self):
        later = "web-{h}-x2k9p   Running"
        owner = json.dumps({"ownerReferences": [{"kind": "ReplicaSet", "name": "web-7d4b9c8f6d"}]})
        for first in (owner, "NewReplicaSet: web-7d4b9c8f6d (1/1 replicas created)", "rs web-7d4b9c8f6d"):
            self.assertNotEqual(fp(request(first, later.format(h="7d4b9c8f6d"))),
                                fp(request(first, later.format(h="5c65f5fdf7"))), first)
        # The model's own words before the tool listing, in its content or beside the call that lists the pods.
        def convo(h, same_message):
            call = {"id": "call_1", "type": "function",
                    "function": {"name": "terminal", "arguments": json.dumps({"command": "kubectl get pod web-%s-x2k9p" % h})}}
            said = {"role": "assistant", "content": "ReplicaSet web-7d4b9c8f6d looks stuck", "tool_calls": [call]}
            messages = [said] if same_message else [said, {"role": "tool", "tool_call_id": "call_1", "content": later.format(h=h)}]
            return {"model": "m", "messages": messages}
        for same in (True, False):
            self.assertNotEqual(fp(convo("7d4b9c8f6d", same)), fp(convo("5c65f5fdf7", same)))

    def test_every_literal_path_of_the_walk_keeps_a_later_pods_hash_literal(self):
        # Each way the walk can keep an earlier ReplicaSet name as written: a JSON key, a re-padded
        # table, a table a rule took a line break from, an escaped or shortened name, a JSON number.
        pods = "web-{h}-x2k9p   CrashLoopBackOff"
        earlier = {
            "json key": json.dumps({"replicasets": {"web-7d4b9c8f6d": {"ready": 0, "status": "stalled"}}}),
            "re-padded table": "NAME             DESIRED   CURRENT   READY   AGE\nweb-7d4b9c8f6d   1         1         0       40d",
            "table left as written": "NAME        NOTE\nweb-1       Thursday, November\n05, 2026    web-7d4b9c8f6d",
            "escaped dash": "RS web\\u002d7d4b9c8f6d stalled",
            "shortened": "RS web-7d4b9c8\u2026 stalled",
        }
        self.assertTrue(norm(earlier["re-padded table"]).startswith(normalizer.TABLE_MARKER))
        self.assertTrue(normalizer.table_regions(earlier["table left as written"]))
        self.assertNotIn(normalizer.TABLE_MARKER, norm(earlier["table left as written"]))
        for name, first in earlier.items():
            self.assertNotEqual(fp(request(first, pods.format(h="7d4b9c8f6d"))),
                                fp(request(first, pods.format(h="5c65f5fdf7"))), name)
        number = json.dumps({"replicas": 24567898})
        self.assertNotEqual(fp(request(number, "pod-template-hash=24567898")),
                            fp(request(number, "pod-template-hash=98765422")))

    def test_an_earlier_run_counts_from_six_characters(self):
        # HASH_ALPHABET_RUN_MIN: `7d4b9` (5) is too short to keep the pod's hash literal, `7d4b9c` (6) is not.
        pod = "pod web-7d4b9c8f6d-x2k9p"
        self.assertEqual(normalizer.normalize_request(request("RS web-7d4b9\u2026", pod), NOW).messages[1]["content"],
                         "pod web-⟦PODHASH_1⟧-⟦POD_1⟧")
        self.assertEqual(normalizer.normalize_request(request("RS web-7d4b9c\u2026", pod), NOW).messages[1]["content"],
                         "pod web-7d4b9c8f6d-⟦POD_1⟧")

    def test_a_json_key_names_the_replicaset_its_own_pods_sit_under(self):
        def tree(h):
            return json.dumps({"web-7d4b9c8f6d": {"pods": ["web-%s-x2k9p" % h]}})
        self.assertNotEqual(fp(request(tree("7d4b9c8f6d"))), fp(request(tree("5c65f5fdf7"))))

    def test_a_pods_table_before_the_replicasets_table_binds_both(self):
        def tables(h):
            return ["NAME               READY   STATUS\nweb-%s-x2k9p   1/1     Running" % h,
                    "NAME             DESIRED   CURRENT   READY   AGE\nweb-%s   1         1         1       40d" % h]
        replicasets = normalizer.normalize_request(request(*tables("7d4b9c8f6d")), NOW).messages[1]["content"]
        self.assertTrue(replicasets.startswith(normalizer.TABLE_MARKER))
        self.assertIn("\nweb-⟦PODHASH_1⟧   1", replicasets)
        self.assertEqual(fp(request(*tables("7d4b9c8f6d"))), fp(request(*tables("5c65f5fdf7"))))

    def test_a_label_named_first_binds_and_keys_its_pods_with_it(self):
        first = "Selector: app=web,pod-template-hash={h}"
        self.assertNotEqual(fp(request(first.format(h="7d4b9c8f6d"), "web-7d4b9c8f6d-x2k9p")),
                            fp(request(first.format(h="7d4b9c8f6d"), "web-5c65f5fdf7-x2k9p")))
        self.assertEqual(fp(request(first.format(h="7d4b9c8f6d"), "web-7d4b9c8f6d-x2k9p")),
                         fp(request(first.format(h="5c65f5fdf7"), "web-5c65f5fdf7-x2k9p")))

    def test_a_hash_only_dropped_text_names_does_not_count(self):
        # The recent-work digest is dropped from the key, so a pod it names binds nothing, in the
        # whole request as in answer_after, which walks the next answer without the history's text.
        card = "card t_11111111\n\n## Recent work by @w\n- t_22222222 fixed web-7d4b9c8f6d-q8rtz\n"
        body = {"model": "m", "messages": [{"role": "tool", "tool_call_id": "c", "content": card},
                                           {"role": "assistant", "content": "ReplicaSet web-7d4b9c8f6d owns it"}]}
        full = normalizer.normalize_request(body, NOW)
        self.assertEqual(full.messages[1]["content"], "ReplicaSet web-7d4b9c8f6d owns it")
        before = normalizer.normalize_request(dict(body, messages=body["messages"][:1]), NOW)
        self.assertEqual(normalizer.answer_after(before, body["messages"][1]), normalizer.answer_identity(full.messages[1]))

    def test_answer_after_keeps_a_hash_the_history_left_literal(self):
        body = {"model": "m", "messages": [{"role": "user", "content": "ReplicaSet/web-7d4b9c8f6d is stalled"},
                                           {"role": "assistant", "content": "Its pod web-7d4b9c8f6d-x2k9p crashes"}]}
        full = normalizer.normalize_request(body, NOW)
        self.assertEqual(full.messages[1]["content"], "Its pod web-7d4b9c8f6d-⟦POD_1⟧ crashes")
        before = normalizer.normalize_request(dict(body, messages=body["messages"][:1]), NOW)
        self.assertEqual(normalizer.answer_after(before, body["messages"][1]), normalizer.answer_identity(full.messages[1]))

    def test_a_job_pods_scheduled_minute_stays_with_its_suffix(self):
        self.assertEqual(norm("pod backup-29945678-x2k9p of job backup-29945678; wrote 29945678 bytes"),
                         "pod backup-⟦POD_1⟧ of job backup-29945678; wrote 29945678 bytes")

    def test_near_misses_stay_literal(self):
        self.assertEqual(norm("pod web-7d4b9c8f6d-x2k9p; x7d4b9c8f6d 7d4b9c8f6dz 7d4b9c8f6d-grp pod-template-hash=7d4b9c8f6dzz"),
                         "pod web-⟦PODHASH_1⟧-⟦POD_1⟧; x7d4b9c8f6d 7d4b9c8f6dz 7d4b9c8f6d-grp pod-template-hash=7d4b9c8f6dzz")
        self.assertEqual(norm("ReplicaSet/web-7d4b9c8f6d alone"), "ReplicaSet/web-7d4b9c8f6d alone")
        mapping = normalizer.normalize_request(request("pod web-7d4b9c8f6d-x2k9p"), NOW).mapping
        self.assertEqual(mapping.apply_to_answer("x7d4b9c8f6d-x2k9p and node-x2k9p"), "x7d4b9c8f6d-x2k9p and node-x2k9p")


class AgeTest(unittest.TestCase):
    def test_age_column(self):
        table = (
            "NAME                   READY   STATUS    RESTARTS   AGE\n"
            "web-7d4b9c8f6d-x2k9p   1/1     Running   0          3d2h\n"
            "api-7d4b9c8f6d-q8rtz   1/1     Running   0          5m\n"
        )
        out = norm(table)
        self.assertIn("⟦AGEdh_1⟧", out)
        self.assertIn("⟦AGEms5_1⟧", out)
        self.assertNotIn("3d2h", out)

    def test_age_keeps_its_unit(self):
        self.assertNotEqual(fp(request("age: 5m")), fp(request("age: 5d")))
        self.assertEqual(fp(request("age: 5m")), fp(request("age: 7m")))

    def test_last_seen_column(self):
        table = "LAST SEEN   TYPE      REASON\n12m         Warning   BackOff\n"
        self.assertEqual(norm(table), "⟦⟧ LAST SEEN   TYPE      REASON\n⟦AGEm_1⟧    Warning   BackOff\n")

    def test_describe_events_age_column(self):
        table = (
            "  Type     Reason   Age                From     Message\n"
            "  ----     ------   ----               ----     -------\n"
            "  Warning  BackOff  2m (x5 over 10m)   kubelet  Back-off\n"
        )
        self.assertIn("⟦AGEms_1⟧ (x5 over ⟦AGEm_1⟧)", norm(table))

    def test_age_and_last_seen_fields(self):
        self.assertEqual(norm('age: 5m, "lastSeen": "3h"'), 'age: ⟦AGEms5_1⟧, "lastSeen": "⟦AGEhm_1⟧"')
        out = normalizer.Normalizer(NOW, False).walk({"age": "2d", "lastSeen": "45s"})
        self.assertEqual(out, {"age": "⟦AGEdh_1⟧", "lastSeen": "⟦AGEs_1⟧"})

    def test_ago(self):
        self.assertEqual(norm("restarted 3 (5m ago); done 2 hours ago"), "restarted 3 (⟦AGEms5_1⟧ ago); done ⟦AGEmWh_1⟧ ago")

    def test_crossing_one_of_kubectls_format_steps_keys_apart(self):
        events = "  Type     Reason   Age   From     Message\n  Warning  BackOff  {}  kubelet  Back-off\n"
        self.assertNotEqual(fp(request(events.format("4m50s"))), fp(request(events.format("52m"))))
        pods = "NAME                   READY   STATUS    RESTARTS   AGE\nweb-7d4b9c8f6d-x2k9p   0/1     Pending   0          {}\n"
        self.assertNotEqual(fp(request(pods.format("4m"))), fp(request(pods.format("78m"))))

    def test_a_backoff_past_the_kubelets_cap_keys_apart(self):
        events = "  Type     Reason   Age   From     Message\n  Warning  BackOff  {}  kubelet  Back-off\n"
        for still, stopped in (("3m", "7m"), ("4m50s", "9m")):
            with self.subTest(still=still, stopped=stopped):
                self.assertNotEqual(fp(request(events.format(still))), fp(request(events.format(stopped))))

    def test_ages_inside_one_step_key_alike(self):
        for ages in (("2m", "3m", "4m59s"), ("5m", "5m30s", "9m59s"), ("52m", "78m", "179m"), ("3h", "3h15m", "7h59m"), ("40d", "77d")):
            with self.subTest(ages=ages):
                self.assertEqual(len({fp(request(f"age: {age}")) for age in ages}), 1)

    def test_each_step_edge(self):
        # Under and at each edge of k8s.io/apimachinery HumanDuration's formats.
        edges = (("119s", "2m"), ("4m59s", "5m"), ("9m59s", "10m"), ("179m", "3h"), ("7h59m", "8h"), ("47h", "2d"), ("7d23h", "8d"),
                 ("729d", "2y"), ("7y364d", "8y"))
        names = ["s", "ms", "ms5", "m", "hm", "h", "dh", "d", "yd", "y"]
        for i, (under, at) in enumerate(edges):
            with self.subTest(under=under, at=at):
                self.assertEqual(norm(f"age: {under}"), f"age: ⟦AGE{names[i]}_1⟧")
                self.assertEqual(norm(f"age: {at}"), f"age: ⟦AGE{names[i + 1]}_1⟧")
                self.assertNotEqual(fp(request(f"age: {under}")), fp(request(f"age: {at}")))

    def test_a_compact_age_another_tool_writes_lands_where_kubectls_would(self):
        self.assertEqual(fp(request("restarted 120m ago")), fp(request("restarted 2h ago")))

    def test_ages_in_words_in_different_units_key_apart(self):
        pairs = (("10 minutes", "2 hours"), ("52 minutes", "2 hours"), ("90 seconds", "1 minute"),
                 ("3 days", "1 week"), ("2 weeks", "1 year"), ("23 hours", "1 day"))
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(fp(request(f"done {a} ago")), fp(request(f"done {b} ago")))

    def test_ages_in_words_in_one_unit_and_step_key_alike(self):
        self.assertEqual(fp(request("done 3 minutes ago")), fp(request("done 4 minutes ago")))
        self.assertNotEqual(fp(request("done 3 minutes ago")), fp(request("done 7 minutes ago")))

    def test_cpu_quantity_stays_literal(self):
        top = "NAME                   CPU(cores)   MEMORY(bytes)\nweb-7d4b9c8f6d-x2k9p   120m         64Mi\n"
        self.assertIn("120m         64Mi", norm(top))
        self.assertEqual(norm("resources:\n  requests:\n    cpu: 120m\n    memory: 5m"), "resources:\n  requests:\n    cpu: 120m\n    memory: 5m")

    def test_bare_duration_outside_an_age_context_stays_literal(self):
        self.assertEqual(norm("timeout 5m, retry every 30s"), "timeout 5m, retry every 30s")

    def test_cpu_differs_in_the_key(self):
        self.assertNotEqual(fp(request("cpu: 120m")), fp(request("cpu: 250m")))


class AttemptHeadingAgeTest(unittest.TestCase):
    HEADING = "## Prior attempts on this task\n### Attempt 1 — completed (cluster-seeded-b, 2026-11-03 11:58, {age})\nnot on seeded-b"

    def card(self, age):
        return request(json.dumps({"worker_context": self.HEADING.format(age=age)}))

    def test_a_card_polled_sooner_or_later_keys_alike(self):
        self.assertEqual(fp(self.card("just now")), fp(self.card("1m ago")))
        self.assertEqual(fp(self.card("1m ago")), fp(self.card("2h ago")))
        self.assertEqual(norm(self.HEADING.format(age="just now")).splitlines()[1],
                         "### Attempt 1 — completed (cluster-seeded-b, ⟦TIME_past_within_hour⟧, ⟦ATTEMPTAGE⟧)")

    def test_escaped_line_breaks(self):
        escaped = r"x\n### Attempt 2 — blocked ((unknown), 2026-11-03 11:58, {})\nwhich cluster?"
        self.assertEqual(norm(escaped.format("just now")), norm(escaped.format("3m ago")))

    def test_escaped_heading_last_in_a_raw_json_string(self):
        # A tool result that is not a parseable document holds the card view escaped,
        # its last line ending at the string's closing quote.
        raw = r'{{"worker_context": "x\n### Attempt 1 — completed (p, 2026-11-03 11:58, {})"'
        self.assertEqual(norm(raw.format("just now")), norm(raw.format("3m ago")))
        self.assertIn("⟦ATTEMPTAGE⟧", norm(raw.format("just now")))

    def test_what_the_heading_says_otherwise_stays_distinct(self):
        self.assertNotEqual(fp(self.card("just now")), fp(request(json.dumps(
            {"worker_context": self.HEADING.format(age="just now").replace("completed", "blocked")}))))
        self.assertNotEqual(fp(self.card("just now")), fp(request(json.dumps(
            {"worker_context": self.HEADING.format(age="just now").replace("11:58", "02:58")}))))

    def test_an_answer_repeating_the_age_is_not_saved_and_the_token_never_restores(self):
        for age, value in (("just now", "just now"), ("4m ago", "4m")):
            mapping = normalizer.normalize_request(self.card(age), NOW).mapping
            self.assertTrue(mapping.answer_repeats_age(f"attempt 1 finished {age}"), age)
            self.assertIn(value, mapping.ages)
            _, missing = mapping.restore("finished ⟦ATTEMPTAGE⟧")
            self.assertEqual(missing, ["⟦ATTEMPTAGE⟧"])

    def test_near_misses_stay_literal(self):
        for text in ("I checked just now", "### Attempt 1 — completed (p, 2026-11-03 11:58, just now) and more",
                     "- t_11111111 — x (2026-11-03 11:58, just now)",
                     "comment from worker `p` at 2026-11-03 11:58, just now:",
                     "### Attempt 1 — completed (p, 2026-11-03 11:58, 5s ago)", "### t_11111111 (completed just now)",
                     "### Attempt 1 — completed (p, 11:58, 2m ago)"):
            self.assertNotIn("ATTEMPTAGE", norm(text), text)


class AgeColumnTest(unittest.TestCase):
    def test_a_line_below_the_header_that_is_not_a_row_keeps_its_text(self):
        # The AGE cell spans columns 60-67; on the JSON line below the table that
        # is the uid's `-83d`, which once read as an age of 83 days.
        header = "NAME".ljust(60) + "AGE     IP"
        row = "web-7d4b9c8f6d-x2k9p".ljust(60) + "5m".ljust(8) + "10.1.2.3"
        line = '{"name":"' + "x" * 28 + '","uid":"6f79db96-15b3-4308-83df-7c4f203b6015","phase":"Pending"}'
        out = norm("\n".join((header, row, line)))
        self.assertIn('"uid":"⟦UID_1⟧"', out)
        self.assertRegex(out, r"⟦AGEms5_\d+⟧")


class TablePaddingTest(unittest.TestCase):
    HEADER = "NAME                                READY   STATUS    RESTARTS   AGE   IP{ip_pad}NODE                                      NOMINATED NODE   READINESS GATES"
    ROW = "checkout-gateway-568bd768b4-{pod}   1/1     Running   {restarts}{restart_pad}37d   {ip}   gke-seeded-a-default-pool-6ce9d765-4dbf   <none>           <none>"

    def wide(self, ip, pod="g7vgx", restarts="0"):
        width = max(len("IP"), len(ip)) + 3
        restart_width = max(len("RESTARTS"), len(restarts)) + 3
        header = self.HEADER.replace("RESTARTS   ", "RESTARTS".ljust(restart_width)).format(ip_pad=" " * (width - len("IP")))
        row = self.ROW.format(pod=pod, ip=ip, restarts=restarts, restart_pad=" " * (restart_width - len(restarts)))
        return header + "\n" + row

    def test_ips_of_different_lengths_key_alike(self):
        self.assertEqual(norm(self.wide("10.4.4.17")), norm(self.wide("10.4.13.170")))

    def test_a_special_ip_cell_stays_literal_and_the_table_re_pads(self):
        table = "NAME    IP            BIND\nweb-1   {}   0.0.0.0\nweb-2   127.0.0.1     0.0.0.0\n"
        self.assertEqual(
            norm(table.format("10.4.13.170")),
            "⟦⟧ NAME    IP          BIND\nweb-1   ⟦IP_1⟧      0.0.0.0\nweb-2   127.0.0.1   0.0.0.0\n",
        )

    def test_columns_are_padded_to_the_normalized_cells(self):
        self.assertEqual(
            norm("NAME    IP            NODE\nweb-1   10.4.13.170   n1\n"),
            "⟦⟧ NAME    IP       NODE\nweb-1   ⟦IP_1⟧   n1\n",
        )

    def test_cell_text_stays_distinct(self):
        self.assertNotEqual(norm(self.wide("10.4.4.17", restarts="0")), norm(self.wide("10.4.4.17", restarts="1")))
        self.assertNotEqual(norm(self.wide("10.4.4.17", pod="g7vgx")), norm(self.wide("10.4.4.17", pod="hbwvd")).replace("POD_1", "POD_2"))

    def test_restarts_with_a_space_inside_realign(self):
        self.assertEqual(norm(self.wide("10.4.4.17", restarts="5 (2m ago)")), norm(self.wide("10.4.13.170", restarts="5 (4m ago)")))

    def test_a_blank_cell_leaves_the_table_as_written(self):
        # Which column is blank is the information: re-splitting on gaps would shift cells left.
        table = "NAME    EXTERNAL-IP   PORT\nsvc-a                 80\nsvc-b   10.4.13.170   443"
        self.assertEqual(norm(table), "NAME    EXTERNAL-IP   PORT\nsvc-a                 80\nsvc-b   ⟦IP_1⟧   443")

    def test_a_blank_cell_beside_a_spaced_message_leaves_the_table_as_written(self):
        # Split on gaps, this row has three cells too, with `Back-off` moved under STATUS.
        table = "NAME    STATUS    MESSAGE\nweb-1             Back-off  restarting 10.4.13.170"
        self.assertEqual(norm(table), "NAME    STATUS    MESSAGE\nweb-1             Back-off  restarting ⟦IP_1⟧")

    def test_a_row_off_the_header_columns_leaves_the_table_as_written(self):
        table = "NAME   STATUS   IP\nweb  1 Running   10.4.13.170"
        self.assertEqual(norm(table), "NAME   STATUS   IP\nweb  1 Running   ⟦IP_1⟧")

    def test_a_line_after_the_table_that_is_not_a_row_leaves_it_as_written(self):
        table = "NAME   IP\nweb    10.4.13.170\nerror: something went wrong"
        self.assertEqual(norm(table), "NAME   IP\nweb    ⟦IP_1⟧\nerror: something went wrong")

    def test_describe_events_keep_their_indent_and_message(self):
        table = (
            "  Type     Reason   Age   From     Message\n"
            "  ----     ------   ----  ----     -------\n"
            "  Warning  BackOff  12m   kubelet  Back-off  restarting 10.4.13.170"
        )
        self.assertEqual(
            norm(table),
            "⟦⟧   Type      Reason    Age        From      Message\n"
            "  ----      ------    ----       ----      -------\n"
            "  Warning   BackOff   ⟦AGEm_1⟧   kubelet   Back-off  restarting ⟦IP_1⟧",
        )

    def test_an_all_caps_row_is_read_against_the_header_above(self):
        # Read as a header of its own, `X` would key alike whether its 2 sat under A or B.
        under_b = norm("NAME   A   B\nX          2\ny          2")
        under_a = norm("NAME   A   B\nX      2\ny      2")
        self.assertNotEqual(under_b, under_a)
        self.assertEqual(under_b, "NAME   A   B\nX          2\ny          2")

    def test_an_all_caps_letter_row_is_read_against_the_header_above(self):
        self.assertNotEqual(norm("NAME   A   B\nX          Z\ny          w"), norm("NAME   A   B\nX      Z\ny      w"))
        out = norm("NAME    IP            NODE\nWEB-A   NONE          N-B\nweb-2   10.4.13.170   n2")
        self.assertEqual(out, "⟦⟧ NAME    IP       NODE\nWEB-A   NONE     N-B\nweb-2   ⟦IP_1⟧   n2")

    def test_a_numeric_line_is_not_a_header(self):
        self.assertNotEqual(norm("TOTAL      5\nweb        2"), norm("TOTAL   5\nweb     2"))

    def test_a_header_shaped_row_under_an_unread_header_is_not_a_header(self):
        # `cpu` keeps the first line from reading as a header; `XY` is its row, not a new header.
        self.assertNotEqual(norm("Name   cpu   mem\nXY           Z\npq           r"), norm("Name   cpu   mem\nXY     Z\npq     r"))

    def test_a_header_under_a_line_without_gaps_is_read(self):
        out = norm('  resourceVersion: ""\nNAME    IP            NODE\nweb-1   10.4.13.170   n1')
        self.assertEqual(out, '  resourceVersion: ""\n⟦⟧ NAME    IP       NODE\nweb-1   ⟦IP_1⟧   n1')

    def test_a_header_alone_stays(self):
        self.assertEqual(norm("NAME      STATUS"), "NAME      STATUS")

    def test_a_gap_inside_a_cell_leaves_the_table_as_written(self):
        # Split on gaps, `a  b` would be NAME `a`, STATUS `b`, keying like a real `a`, `b` row.
        table = "NAME     STATUS    MESSAGE\na  b     Running   Back-off"
        self.assertEqual(norm(table), table)

    def test_a_cell_running_into_the_next_leaves_the_table_as_written(self):
        # `web-1 x` runs into STATUS with one space; split on gaps it shifts Back-off under STATUS.
        table = "NAME   STATUS   MESSAGE\nweb-1 xRunning  Back-off  restarting"
        self.assertEqual(norm(table), table)

    def test_a_cell_of_other_whitespace_leaves_the_table_as_written(self):
        # A lone `\r` read as a cell, then stripped, once wrote the name into STATUS too.
        self.assertNotEqual(norm("NAME   STATUS\nweb-1  \r"), norm("NAME   STATUS\nweb-1  web-1"))
        self.assertEqual(norm("NAME   STATUS\nweb-1  \r"), "NAME   STATUS\nweb-1  \r")
        self.assertEqual(norm("NAME   A   B\nweb-1  \r  \t"), "NAME   A   B\nweb-1  \r  \t")
        self.assertEqual(norm("NAME   STATUS\nweb\t1  Running"), "NAME   STATUS\nweb\t1  Running")

    def test_a_date_in_the_last_cell_re_pads_however_it_is_spaced(self):
        header = "  Type     Reason   Age   From     Message\n"
        row = "  Warning  BackOff  2m    kubelet  Back-off since {}"
        one, two = norm(header + row.format("Oct  9 10:42")), norm(header + row.format("Oct 19 10:42"))
        self.assertEqual(one, two)
        self.assertTrue(one.startswith(normalizer.TABLE_MARKER))

    def test_no_rule_reads_across_two_cells(self):
        # `5m` and `ago` sit in different columns, so `5m` is no age here.
        self.assertEqual(norm("NAME   WHEN   NOTE\nweb    5m     ago"), "⟦⟧ NAME   WHEN   NOTE\nweb    5m     ago")

    def test_a_line_break_a_rule_takes_leaves_the_table_as_written(self):
        out = norm("November\n05, 2026\n\nNAME   IP\nweb    10.4.13.170")
        self.assertEqual(out, "⟦TIME_future_days⟧\n\nNAME   IP\nweb    ⟦IP_1⟧")

    def test_text_holding_the_cell_mark_leaves_the_table_as_written(self):
        table = "NAME    IP            NODE\nweb\x001   10.4.13.170   n1"
        self.assertEqual(norm(table), "NAME    IP            NODE\nweb\x001   ⟦IP_1⟧   n1")

    def test_text_holding_the_marker_never_keys_like_a_re_padded_table(self):
        self.assertNotEqual(norm("⟦⟧ NAME   A\nx      y"), norm("NAME  A\nx     y"))
        self.assertTrue(norm("⟦⟧ NAME   A\nx      y").startswith(normalizer.TABLE_MARKER_BRACKETS * 2))

    def test_an_attempt_heading_is_not_read_across_two_cells(self):
        first, second = "### Attempt 1 — x", "y, 2026-12-03 07:38, just now)"
        out = norm("NAME".ljust(len(first) + 3) + "B\n" + first + "   " + second)
        self.assertIn("just now)", out)

    def test_an_ls_parent_entry_in_a_table_keeps_its_fixed_token(self):
        out = norm("MODE         REST\ndrwxr-xr-x   2 root root 4096 Nov  2 10:42 ..")
        self.assertEqual(out, "⟦⟧ MODE         REST\ndrwxr-xr-x   2 root root 4096 ⟦TIME_ls_parent⟧ ..")

    def test_a_header_a_rule_shortened_leaves_the_table_as_written(self):
        # No rule changes an all-caps header today; the check keeps a future one from splitting it wrong.
        regions = [(0, 2, [0, 7])]
        text = "NAME A\nweb" + normalizer.CELL_START_MARK + " x"
        self.assertEqual(normalizer.realign_tables(text, regions), "NAME A\nweb  x")

    def test_a_table_left_as_written_never_keys_like_a_re_padded_one(self):
        # `b` has A blank and B `2   3`, so it stays as written; renamed, it reads
        # like `a` re-padded (A `2`, B `3`) but for the marker.
        a = "NAME         A   B\n10.4.1.170   2   3\nabcdefghij   x   y"
        b = "NAME         A   B\n10.4.1.170       2   3\nabcdefghij   x   y"
        self.assertNotEqual(norm(a), norm(b))
        self.assertTrue(norm(a).startswith(normalizer.TABLE_MARKER))
        self.assertFalse(norm(b).startswith(normalizer.TABLE_MARKER))

    def test_the_marker_is_no_placeholder(self):
        self.assertEqual(normalizer.PLACEHOLDER_RE.findall(normalizer.TABLE_MARKER), [])

    def test_text_before_the_header_indent_leaves_the_table_as_written(self):
        table = "  TYPE     REASON\nabWarning  BackOff"
        self.assertEqual(norm(table), table)

    def test_an_answer_quoting_a_table_keys_alike_once_served(self):
        # A served answer keeps the recording's spacing with this run's IP, so its
        # columns no longer line up; re-padding only the recording would split them.
        def table(ip):
            width = max(len(ip), len("IP")) + 3
            return "NAME    " + "IP".ljust(width) + "NODE\nweb-1   " + ip.ljust(width) + "n1"

        def body(ip, answer):
            b = request("show pods", table(ip), answer, "next")
            b["messages"][1]["role"] = "tool"
            b["messages"][2]["role"] = "assistant"
            return b

        recorded = "Here is the pod:\n" + table("10.4.1.5")
        served = recorded.replace("10.4.1.5", "10.4.13.170")
        self.assertEqual(fp(body("10.4.1.5", recorded)), fp(body("10.4.13.170", served)))

    def test_whitespace_outside_tables_stays(self):
        text = "a  b    c\nnot  A  TABLE"
        self.assertEqual(norm(text), text)


class TimeOccurrenceTest(unittest.TestCase):
    def test_only_timestamps_outside_assistant_messages_take_a_position(self):
        # A slot blanks an answer's words, so a timestamp counted there could
        # shift every later position between two requests that share a slot key.
        n = normalizer.normalize_request({"model": "m", "messages": [
            {"role": "assistant", "content": "as of 2026-11-03T11:00:00Z"},
            {"role": "tool", "tool_call_id": "c", "content": "created 2026-11-03T11:30:00Z"},
        ]}, NOW)
        self.assertEqual(n.mapping.time_occurrences, ["2026-11-03T11:30:00Z"])
        self.assertEqual(n.mapping.apply_to_answer("created 2026-11-03T11:30:00Z"), "created ⟦TIMEVAL_1⟧")


class TimeOccurrenceInJsonTest(unittest.TestCase):
    def test_asking_whether_a_value_holds_a_time_notes_no_timestamp(self):
        # The walk asks of each JSON value whether it holds a time of day
        # (Normalizer.timed) before walking it; only the walk notes the text.
        n = normalizer.normalize_request({"model": "m", "messages": [
            {"role": "tool", "tool_call_id": "c",
             "content": '{"created": "2026-11-03T11:30:00Z", "name": "web", "updated": "2026-11-03T11:40:00Z"}'},
        ]}, NOW)
        self.assertEqual(n.mapping.time_occurrences, ["2026-11-03T11:30:00Z", "2026-11-03T11:40:00Z"])


class StderrOrderTest(unittest.TestCase):
    def test_a_warning_before_or_after_the_output_gives_one_key(self):
        warning = "WARNING: --filter : operator evaluation is changing for consistency across Google APIs."
        body = '{\n  "quotas": [{"limit": 16.0, "metric": "NVIDIA_A100_GPUS"}]\n}'
        after = json.dumps({"exit_code": 0, "output": body + "\n" + warning})
        before = json.dumps({"exit_code": 0, "output": warning + "\n" + body + "\n"})
        self.assertEqual(norm(after), norm(before))

    def test_a_wrapped_warning_moves_with_its_continuation_lines(self):
        warning = "WARNING: Accessing a Kubernetes Engine cluster requires the kubernetes commandline\n    tool [kubectl]."
        body = '[{"name": "alpha", "status": "RUNNING"}]'
        self.assertEqual(norm(warning + "\n" + body + "\n"), norm(body + "\n" + warning))
        self.assertEqual(norm(warning + "\n" + body), body + "\n" + warning)

    def test_the_order_of_a_warning_and_plain_output_still_counts(self):
        # In either direction: only a JSON document between warnings is reordered.
        self.assertNotEqual(norm("WARNING: disk pressure\nPod evicted"), norm("Pod evicted\nWARNING: disk pressure"))
        self.assertNotEqual(norm("Pod evicted\nWARNING: disk pressure"), norm("WARNING: disk pressure\nPod evicted"))
        self.assertEqual(norm("WARNING: disk pressure\nPod evicted"), "WARNING: disk pressure\nPod evicted")
        body = '{"ok": true}'
        self.assertNotEqual(norm("WARNING: a\nnote\n" + body), norm(body + "\nWARNING: a\nnote"),
                            "an unindented line is output, not a warning's continuation")

    def test_the_rest_of_the_output_still_counts(self):
        warning = "WARNING: something"
        self.assertNotEqual(norm(warning + "\nlimit: 16"), norm(warning + "\nlimit: 64"))
        self.assertEqual(norm(warning), warning)


class GcloudProgressLineTest(unittest.TestCase):
    PROGRESS = "Fetching server config for us-central1-a"
    CLUSTER = '{\n  "currentMasterVersion": "1.35.8-gke.1975000"\n}'
    CONFIG = '{\n  "channels": [{"channel": "STABLE", "defaultVersion": "1.35.8-gke.1796000"}]\n}'

    def test_the_progress_line_between_or_after_the_documents_gives_one_key(self):
        between = self.CLUSTER + "\n" + self.PROGRESS + "\n" + self.CONFIG
        after = self.CLUSTER + "\n" + self.CONFIG + "\n" + self.PROGRESS
        before = self.PROGRESS + "\n" + self.CLUSTER + "\n" + self.CONFIG + "\n"
        self.assertEqual(norm(between), norm(after))
        self.assertEqual(norm(before), norm(after))
        self.assertEqual(norm(json.dumps({"exit_code": 0, "output": between})),
                         norm(json.dumps({"exit_code": 0, "output": after})))

    def test_the_location_and_the_documents_still_count(self):
        after = self.CLUSTER + "\n" + self.CONFIG + "\n" + self.PROGRESS
        self.assertNotEqual(norm(after), norm(after.replace("us-central1-a", "us-east1-b")))
        self.assertNotEqual(norm(self.CLUSTER + "\n" + self.PROGRESS + "\n" + self.CONFIG),
                            norm(self.CONFIG + "\n" + self.PROGRESS + "\n" + self.CLUSTER))

    def test_any_other_line_keeps_the_order(self):
        error = "ERROR: (gcloud.container.get-server-config) PERMISSION_DENIED"
        for other in (error, "Pod evicted", "42"):
            between = self.CLUSTER + "\n" + self.PROGRESS + "\n" + other
            after = self.CLUSTER + "\n" + other + "\n" + self.PROGRESS
            self.assertNotEqual(norm(between), norm(after), other)
            self.assertEqual(norm(between), between)

    def test_a_near_miss_line_is_not_moved(self):
        for line in ("Fetching server config for us-central1-a.", "Fetching server config for US-CENTRAL1",
                     "Fetching cluster endpoint and auth data.", "  Fetching server config for us-central1-a"):
            self.assertNotEqual(norm(self.CLUSTER + "\n" + line + "\n" + self.CONFIG),
                                norm(self.CLUSTER + "\n" + self.CONFIG + "\n" + line), line)


def skill_result(references, scripts, **extra):
    """A skill_view result as Hermes writes one (tools/skills_tool.py), with its linked files in the order given."""
    result = {"success": True, "name": "fleet-audit", "tags": ["audit", "fleet"], "related_skills": ["submit-suggestion"],
              "content": "---\nname: fleet-audit\n---\n# fleet-audit", "path": "fleet-audit/SKILL.md",
              "linked_files": {"references": references, "scripts": scripts}}
    result.update(extra)
    return json.dumps(result)


def tool_conversation(tool_name, content, call_id="call_1__thought__QUJD"):
    """A request whose last message is `content`, returned by a call to `tool_name`."""
    call = {"id": call_id, "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps({"name": "fleet-audit"})}}
    return {"model": "m", "messages": [
        {"role": "user", "content": "audit the fleet"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]}


def file_search(files, total=None, call_id="call_1__thought__QUJD", **arguments):
    """A search_files call with `arguments` (target="files" unless given) and Hermes' result listing `files`."""
    arguments = dict({"path": "/opt/data/scratch/repo", "pattern": "*"}, **arguments)
    arguments.setdefault("target", "files")
    call = {"id": call_id, "type": "function",
            "function": {"name": "search_files", "arguments": json.dumps(arguments)}}
    content = json.dumps({"total_count": len(files) if total is None else total, "files": files}, ensure_ascii=False)
    return {"model": "m", "messages": [
        {"role": "user", "content": "open a pull request"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]}


REPO_FILES = ["/opt/data/scratch/repo/README.md", "/opt/data/scratch/repo/knowledge/relay-no-pdb.md",
              "/opt/data/scratch/repo/clusters/seeded-a/order-ledger.yaml"]


class FileSearchOrderTest(unittest.TestCase):
    def test_a_discovery_listing_in_another_order_keys_the_same(self):
        self.assertEqual(fp(file_search(REPO_FILES)), fp(file_search(REPO_FILES[::-1])))
        self.assertEqual(fp(file_search(REPO_FILES, order="discovery")),
                         fp(file_search(REPO_FILES[::-1], order="discovery")))

    def test_a_notice_hermes_appended_keeps_the_listing_sorted(self):
        def with_notice(files, notice="\n\n[Iteration budget: 3 of 90 iterations left.]"):
            body = file_search(files)
            body["messages"][-1]["content"] += notice
            return body
        self.assertEqual(fp(with_notice(REPO_FILES)), fp(with_notice(REPO_FILES[::-1])))
        self.assertEqual(fp(with_notice(sorted(REPO_FILES))), fp(with_notice(REPO_FILES[::-1])))
        self.assertNotEqual(fp(with_notice(REPO_FILES)), fp(with_notice(REPO_FILES, "\n\nanother notice")))
        self.assertNotEqual(fp(with_notice(REPO_FILES)), fp(with_notice(REPO_FILES[:2])))

    def test_the_find_alias_is_a_file_search(self):
        # Hermes maps target "find" to "files" before searching.
        self.assertEqual(fp(file_search(REPO_FILES, target="find")), fp(file_search(REPO_FILES[::-1], target="find")))
        self.assertNotEqual(fp(file_search(REPO_FILES, target="grep", output_mode="files_only")),
                            fp(file_search(REPO_FILES[::-1], target="grep", output_mode="files_only")))

    def test_a_different_set_of_files_keys_differently(self):
        self.assertNotEqual(fp(file_search(REPO_FILES)), fp(file_search(REPO_FILES[:2])))
        other = REPO_FILES[:2] + ["/opt/data/scratch/repo/clusters/seeded-a/checkout-gateway.yaml"]
        self.assertNotEqual(fp(file_search(REPO_FILES)), fp(file_search(other)))

    def test_a_modified_order_listing_keeps_its_order(self):
        # Newest-first carries meaning: which file changed last.
        self.assertNotEqual(fp(file_search(REPO_FILES, order="modified")),
                            fp(file_search(REPO_FILES[::-1], order="modified")))

    def test_a_truncated_or_paged_listing_keeps_its_order(self):
        # Fewer files than total_count is a walk-order subset (the limit, or a later page).
        self.assertNotEqual(fp(file_search(REPO_FILES, total=51)), fp(file_search(REPO_FILES[::-1], total=51)))

        def truncated(files):
            body = file_search(files)
            body["messages"][-1]["content"] = json.dumps({
                "total_count": 51, "files": files, "truncated": True, "total_count_is_lower_bound": True,
                "_hint": "Results truncated. Use offset=50 to see more."})
            return body
        self.assertNotEqual(fp(truncated(REPO_FILES)), fp(truncated(REPO_FILES[::-1])))

        def timed_out(files):
            # A walk the timeout cut short lists every file it found, but not every file.
            body = file_search(files)
            body["messages"][-1]["content"] = json.dumps({
                "total_count": len(files), "files": files, "truncated": True, "total_count_is_lower_bound": True,
                "limit_reason": "search_timeout"})
            return body
        self.assertNotEqual(fp(timed_out(REPO_FILES)), fp(timed_out(REPO_FILES[::-1])))

    def test_a_content_search_keeps_its_order(self):
        self.assertNotEqual(fp(file_search(REPO_FILES, target="content", output_mode="files_only")),
                            fp(file_search(REPO_FILES[::-1], target="content", output_mode="files_only")))

    def test_a_result_answering_no_file_search_call_keeps_its_order(self):
        def answering_other(files):
            body = file_search(files)
            body["messages"][-1]["tool_call_id"] = "call_2"
            return body
        self.assertNotEqual(fp(answering_other(REPO_FILES)), fp(answering_other(REPO_FILES[::-1])))

    def test_an_answer_naming_a_listed_file_is_served_with_the_same_file(self):
        # Placeholders number by first appearance in the sorted listing, so the
        # restored path is the file the recorded answer named, in either walk order.
        listing = REPO_FILES + ["/opt/data/scratch/t_3c176184/findings.json", "/opt/data/scratch/t_9a02e1f7/findings.json"]
        recorded = normalizer.normalize_request(file_search(listing), NOW).mapping
        replayed = normalizer.normalize_request(file_search(listing[::-1]), NOW).mapping
        stored = recorded.apply_to_answer("read /opt/data/scratch/t_9a02e1f7/findings.json")
        self.assertEqual(replayed.restore(stored), ("read /opt/data/scratch/t_9a02e1f7/findings.json", []))


class SkillViewListingTest(unittest.TestCase):
    def test_a_notice_hermes_appended_keeps_the_listing_sorted(self):
        # Hermes appends its iteration-budget warning to the last tool message:
        # the content is then JSON followed by text, and the listing still keys alike.
        notice = "\n\n[Iteration budget: 3 of 90 iterations left.]"
        recorded = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/a.py"]) + notice
        replayed = skill_result(["references/finish.md", "references/ledger.md"], ["scripts/a.py"]) + notice
        self.assertEqual(fp(tool_conversation("skill_view", recorded)), fp(tool_conversation("skill_view", replayed)))
        other = skill_result(["references/finish.md", "references/ledger.md"], ["scripts/a.py"]) + "\n\nanother notice"
        self.assertNotEqual(fp(tool_conversation("skill_view", recorded)), fp(tool_conversation("skill_view", other)))

    def test_linked_files_in_another_order_key_the_same(self):
        recorded = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/b.py", "scripts/a.py"])
        replayed = skill_result(["references/finish.md", "references/ledger.md"], ["scripts/a.py", "scripts/b.py"])
        self.assertEqual(fp(tool_conversation("skill_view", recorded)), fp(tool_conversation("skill_view", replayed)))

    def test_available_files_in_another_order_key_the_same(self):
        def missing(files):
            return json.dumps({"success": False, "error": "File 'x.md' not found in skill 'fleet-audit'.",
                               "available_files": {"references": files}})
        self.assertEqual(fp(tool_conversation("skill_view", missing(["references/b.md", "references/a.md"]))),
                         fp(tool_conversation("skill_view", missing(["references/a.md", "references/b.md"]))))

    def test_a_different_set_of_files_keys_differently(self):
        one = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/a.py"])
        other = skill_result(["references/ledger.md", "references/clean-run.md"], ["scripts/a.py"])
        self.assertNotEqual(fp(tool_conversation("skill_view", one)), fp(tool_conversation("skill_view", other)))
        moved = skill_result(["references/ledger.md"], ["scripts/a.py", "references/finish.md"])
        self.assertNotEqual(fp(tool_conversation("skill_view", one)), fp(tool_conversation("skill_view", moved)),
                            "a file in another group is another listing")

    def test_another_tools_listing_keeps_its_order(self):
        recorded = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/b.py", "scripts/a.py"])
        replayed = skill_result(["references/finish.md", "references/ledger.md"], ["scripts/a.py", "scripts/b.py"])
        self.assertNotEqual(fp(tool_conversation("read_file", recorded)), fp(tool_conversation("read_file", replayed)))

    def test_a_result_answering_no_skill_view_call_keeps_its_order(self):
        # The call is matched by id: a tool message naming another call is not read as skill_view's.
        recorded = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/a.py"])
        replayed = skill_result(["references/finish.md", "references/ledger.md"], ["scripts/a.py"])

        def answering_other(content):
            body = tool_conversation("skill_view", content)
            body["messages"][-1] = dict(body["messages"][-1], tool_call_id="call_2")
            return body
        self.assertNotEqual(fp(answering_other(recorded)), fp(answering_other(replayed)))

    def test_the_results_other_fields_are_unchanged(self):
        content = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/b.py", "scripts/a.py"])
        walked = normalizer.normalize_request(tool_conversation("skill_view", content), NOW).messages[-1]
        expected = json.loads(content)
        expected["linked_files"] = {"references": ["references/finish.md", "references/ledger.md"],
                                    "scripts": ["scripts/a.py", "scripts/b.py"]}
        self.assertEqual(json.loads(walked["content"]), expected)
        self.assertEqual(json.loads(walked["content"])["tags"], ["audit", "fleet"], "tags keep their order")
        flipped = skill_result(["references/ledger.md", "references/finish.md"], ["scripts/b.py", "scripts/a.py"],
                               tags=["fleet", "audit"])
        self.assertNotEqual(fp(tool_conversation("skill_view", content)), fp(tool_conversation("skill_view", flipped)))

    def test_a_result_already_in_order_keeps_its_text(self):
        content = skill_result(["references/a.md"], ["scripts/a.py"])
        message = {"role": "tool", "tool_call_id": "call_1", "content": content}
        walker = normalizer.Normalizer(NOW, keep_ips=False)
        walker.skill_view_calls.add("call_1")
        self.assertIs(walker.skill_listings_sorted(message), message)
        self.assertEqual(normalizer.sorted_skill_listings("<persisted-output>"), "<persisted-output>")


class AnswerSlotTest(unittest.TestCase):
    CONTEXT = normalizer.KeyContext("c", "i")

    @staticmethod
    def convo(said, shown, task="t_aaaaaaaa"):
        return normalizer.normalize_request({"model": "m", "messages": [
            {"role": "user", "content": f"work kanban task {task}"},
            {"role": "assistant", "content": said},
            {"role": "user", "content": shown},
        ]}, NOW)

    def test_the_slot_key_ignores_which_answer_and_keeps_what_followed(self):
        a, a_slots = normalizer.answer_slots(self.convo("Yes please.", "ticket Tea"), self.CONTEXT)
        b, b_slots = normalizer.answer_slots(self.convo("Yes.", "ticket Tea", task="t_bbbbbbbb"), self.CONTEXT)
        c, _ = normalizer.answer_slots(self.convo("Yes.", "ticket Latte"), self.CONTEXT)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(a_slots[0][0], b_slots[0][0], "both answers fill the same context")
        self.assertNotEqual(a_slots[0][1], b_slots[0][1])

    @staticmethod
    def acted(name, arguments, said, call_id):
        return normalizer.normalize_request({"model": "m", "messages": [
            {"role": "user", "content": "work kanban task t_aaaaaaaa"},
            {"role": "assistant", "content": said, "tool_calls": [{"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments)}}]},
            {"role": "tool", "tool_call_id": call_id, "content": '{"ok": true}'},
        ]}, NOW)

    def test_the_slot_key_keeps_the_tool_calls_and_blanks_only_the_words(self):
        get = {"command": "kubectl get pods"}
        base, _ = normalizer.answer_slots(self.acted("terminal", get, "Looking.", "call_1__thought__QUJD"), self.CONTEXT)
        worded, slots = normalizer.answer_slots(
            self.acted("terminal", get, "Let me look.", "call_8__thought__WFla"), self.CONTEXT)
        self.assertEqual(base, worded, "other words, another call id and thought signature: the same slot")
        for name, arguments in (("kanban_complete", get), ("terminal", {"command": "kubectl delete pods --all"})):
            other, _ = normalizer.answer_slots(self.acted(name, arguments, "Looking.", "call_1__thought__QUJD"), self.CONTEXT)
            self.assertNotEqual(base, other, (name, arguments))
        self.assertNotEqual(slots[0][1], normalizer.answer_slots(
            self.acted("terminal", get, "Looking.", "call_1"), self.CONTEXT)[1][0][1], "the words name the answer")

    def test_a_read_only_tool_keeps_its_name_and_blanks_its_arguments(self):
        show, _ = normalizer.answer_slots(self.acted("kanban_show", {}, "", "call_1"), self.CONTEXT)
        own, slots = normalizer.answer_slots(self.acted("kanban_show", {"task_id": "t_aaaaaaaa"}, "", "call_2"), self.CONTEXT)
        self.assertEqual(show, own)
        other, _ = normalizer.answer_slots(self.acted("kanban_list", {}, "", "call_1"), self.CONTEXT)
        self.assertNotEqual(show, other, "the name stays in the key")
        self.assertNotEqual(slots[0][1], normalizer.answer_slots(
            self.acted("kanban_show", {}, "", "call_1"), self.CONTEXT)[1][0][1], "the arguments still name the answer")

    def test_an_answer_noted_at_record_time_is_the_one_a_later_slot_holds(self):
        asked = {"model": "m", "messages": [{"role": "user", "content": "work kanban task t_aaaaaaaa"}]}
        # As the proxy assembled it from the stream, and as the client sends it back.
        streamed = {"role": "assistant", "content": "", "tool_calls": [{"index": 0, "id": "call_1__thought__QUJD",
                    "type": "function", "function": {"name": "kubectl", "arguments": '{"pod": "web-7d4b9c8f6d-x2k9p"}'}}]}
        returned = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1__thought__QUJD",
                    "type": "function", "function": {"name": "kubectl", "arguments": '{"pod": "web-7d4b9c8f6d-x2k9p"}'}}]}
        later = dict(asked, messages=asked["messages"] + [returned, {"role": "tool", "tool_call_id": "call_1__thought__QUJD",
                                                                     "content": "ok"}])
        context, _ = normalizer.answer_slots(normalizer.normalize_request(asked, NOW), self.CONTEXT)
        _, slots = normalizer.answer_slots(normalizer.normalize_request(later, NOW), self.CONTEXT)
        self.assertEqual(slots, [(context, normalizer.answer_in_context(asked, streamed, NOW))])

    def test_placeholders_outside_answers(self):
        n = self.convo("I'll look at web-7d4b9c8f6d-x2k9p", "ticket for web-5f6c7d8b9c-m8n7q")
        self.assertEqual(normalizer.placeholders_outside_answers(n), {"⟦TASK_1⟧", "⟦PODHASH_2⟧", "⟦POD_2⟧"})


class LongDateTest(unittest.TestCase):
    """The date Hermes writes into every system prompt, with no time of day."""

    PROMPT = "Conversation started: {} (UTC, UTC+00:00)\nModel: model-default"

    @staticmethod
    def at(year, month, day, hour=12):
        return calendar.timegm(datetime(year, month, day, hour, 0, 0).timetuple())

    def norm_at(self, text, now):
        return normalizer.Normalizer(now, keep_ips=False).text(text)

    def test_a_run_on_the_next_day_gets_the_same_key(self):
        # The nightly recorded on Wednesday; the presubmit replays on Thursday.
        recorded = self.norm_at(self.PROMPT.format("Wednesday, November 04, 2026"), self.at(2026, 11, 4, 23))
        replayed = self.norm_at(self.PROMPT.format("Thursday, November 05, 2026"), self.at(2026, 11, 5, 0))
        self.assertEqual(recorded, replayed)
        self.assertEqual(recorded, "Conversation started: ⟦TIME_today⟧ (UTC, UTC+00:00)\nModel: model-default")

    def test_how_many_days_and_which_way(self):
        now = self.at(2026, 11, 5)
        cases = {
            "November 04, 2026": "⟦TIME_past_day⟧",
            "October 20, 2026": "⟦TIME_past_days⟧",
            "March 01, 2026": "⟦TIME_past_months⟧",
            "January 05, 2020": "⟦TIME_past_years⟧",
            "November 06, 2026": "⟦TIME_future_day⟧",
            "December 25, 2026": "⟦TIME_future_months⟧",
            # The month and year edges match the timestamp buckets' (30 and 365 days).
            "December 05, 2026": "⟦TIME_future_months⟧",
            "November 05, 2027": "⟦TIME_future_years⟧",
            "December 04, 2026": "⟦TIME_future_days⟧",
        }
        for date, token in cases.items():
            self.assertEqual(self.norm_at("renew by " + date, now), "renew by " + token, date)

    def test_the_offset_after_it_picks_the_day(self):
        # 00:20 UTC on the 5th is still the 4th in New York.
        now = calendar.timegm(datetime(2026, 11, 5, 0, 20).timetuple())
        text = "Thursday, November 05, 2026 (America/New_York, UTC-05:00)"
        self.assertEqual(self.norm_at(text, now), "⟦TIME_future_day⟧ (America/New_York, UTC-05:00)")
        self.assertEqual(self.norm_at("Thursday, November 05, 2026 (UTC, UTC+00:00)", now),
                         "⟦TIME_today⟧ (UTC, UTC+00:00)")

    def test_what_is_not_a_date_stays(self):
        now = self.at(2026, 11, 5)
        for text in ("February 30, 2026", "May 2026", "November 5th", "Mayday, November 05, 2026x"):
            self.assertNotIn("⟦TIME", self.norm_at(text, now), text)

    def test_an_answer_naming_the_date_is_not_saved(self):
        # Replayed on Thursday, Wednesday's answer would write Wednesday's notes.
        body = {"messages": [{"role": "system", "content": self.PROMPT.format("Wednesday, November 04, 2026")}]}
        mapping = normalizer.normalize_request(body, self.at(2026, 11, 4)).mapping
        for answer in ('{"path": "memory/2026-11-04.md"}', "## Findings for November 04, 2026",
                       "as of November 4, 2026", "started Wednesday, November 04, 2026",
                       "notes_2026-11-04.md", "2026-11-04_standup.md", "plan_2026-11-04",
                       "## Findings for November 04", "updated Nov 4", "today is Wednesday",
                       # Spellings no list of strings caught: any date shape counts.
                       "report_20261104.md", "backup-20261104.tar", "notes-nov-04.md", "nov04", "11/04/2026",
                       "11-04-2026", "04.11.2026", "2026/11/04", "november 4", "wednesday", "Nov. 4",
                       "4 November 2026", "November 4th", "the 4th of Nov"):
            self.assertTrue(mapping.answer_repeats_date(answer), answer)
            self.assertFalse(mapping.answer_repeats_bare_number(answer), "a date is not a number: " + answer)
        for answer in ("memory/2026-11-05.md", "November 14, 2026", "2026-11-04T10:00:00Z",
                       "Nov 40", "Wednesdays", "renew before November 04, 2027", "11/05/2026", "v2026.11"):
            self.assertFalse(mapping.answer_repeats_date(answer), answer)

    def test_a_tool_output_date_counts_only_as_itself(self):
        # An old file in `ls -la` must not make "every Monday" unsaveable for
        # the rest of the conversation: only the request's own day counts
        # without a year or by weekday.
        body = {"messages": [
            {"role": "system", "content": self.PROMPT.format("Wednesday, November 04, 2026")},
            {"role": "tool", "content": "-rw-r--r-- 1 root root 1234 Nov  3  2025 passwd\nDate:   2026-10-15"}]}
        mapping = normalizer.normalize_request(body, self.at(2026, 11, 4)).mapping
        for answer in ("runs every Monday", "the Thursday run", "due November 3", "Oct 15"):
            self.assertFalse(mapping.answer_repeats_date(answer), answer)
        for answer in ("passwd changed 2025-11-03", "commit from 2026-10-15", "November 3, 2025"):
            self.assertTrue(mapping.answer_repeats_date(answer), answer)

    def test_hermes_zone_names_before_the_offset(self):
        now = calendar.timegm(datetime(2026, 11, 5, 3, 0).timetuple())
        text = "Thursday, November 05, 2026 (America/New_York, EST, UTC-05:00)"
        self.assertEqual(self.norm_at(text, now), "⟦TIME_future_day⟧ (America/New_York, EST, UTC-05:00)")

    def test_an_unrelated_bracket_is_not_read_as_the_zone(self):
        now = self.at(2026, 11, 5, 23)
        text = "November 05, 2026 (window, ends UTC+14:00)"
        self.assertEqual(self.norm_at(text, now), "⟦TIME_today⟧ (window, ends UTC+14:00)")

    def test_date_only_iso_and_ls_dates_count_days_too(self):
        # Before, both flipped bucket around midnight (within the hour, then hours).
        self.assertEqual(self.norm_at("notAfter 2026-11-05", self.at(2026, 11, 5, 0)),
                         self.norm_at("notAfter 2026-11-06", self.at(2026, 11, 6, 13)))
        self.assertEqual(self.norm_at("notAfter 2026-11-05", self.at(2026, 11, 5, 0)), "notAfter ⟦TIME_today⟧")
        self.assertEqual(self.norm_at("-rw-r--r-- 1 root root 12 Nov  3  2026 a", self.at(2026, 11, 5)),
                         "-rw-r--r-- 1 root root 12 ⟦TIME_past_days⟧ a")
        # The day itself: hours ago by the hour buckets, today by days.
        self.assertEqual(self.norm_at("-rw-r--r-- 1 root root 12 Nov  5  2026 a", self.at(2026, 11, 5)),
                         "-rw-r--r-- 1 root root 12 ⟦TIME_today⟧ a")

    def test_a_year_ls_date_with_a_time_keeps_two_moments_apart(self):
        # Day counting would give both `⟦TIME_today⟧ 10:42:01`: one key for two moments a day apart.
        self.assertNotEqual(fp(request("Built Nov  5 2026 10:42:01"), now=self.at(2026, 11, 5)),
                            fp(request("Built Nov  6 2026 10:42:01"), now=self.at(2026, 11, 6)))

    def test_a_real_ls_l_listing_still_counts_days(self):
        # ls prints a year, and no time, for a file older than about six months;
        # the time on the line above does not reach it.
        listing = ("-rw-r--r-- 1 root root  4096 Nov  4 10:42 new.conf\n"
                   "-rw-r--r-- 1 root root 12288 Apr 12  2026 old.conf\n")
        self.assertEqual(self.norm_at(listing, self.at(2026, 11, 5)),
                         "-rw-r--r-- 1 root root  4096 ⟦TIME_past_days⟧ new.conf\n"
                         "-rw-r--r-- 1 root root 12288 ⟦TIME_past_months⟧ old.conf\n")
        # With a timed line below as well, at realistic widths.
        listing += "-rw-r--r-- 1 root root   220 Nov  3 09:15 b\n"
        self.assertIn("⟦TIME_past_months⟧ old.conf", self.norm_at(listing, self.at(2026, 11, 5)))

    def assert_moments_apart(self, on_5th, on_6th):
        """The same text a day later, each read on its own day, must not share a key."""
        self.assertNotEqual(fp(request(on_5th), now=self.at(2026, 11, 5)),
                            fp(request(on_6th), now=self.at(2026, 11, 6)), on_5th)

    def test_a_time_in_a_sibling_json_field_keeps_two_moments_apart(self):
        for on_5th, on_6th in (({"date": "2026-11-05", "time": "10:42:01"}, {"date": "2026-11-06", "time": "10:42:01"}),
                               ({"built": "Nov  5 2026", "at": "10:42:01"}, {"built": "Nov  6 2026", "at": "10:42:01"}),
                               (["2026-11-05", "10:42:01"], ["2026-11-06", "10:42:01"])):
            with self.subTest(on_5th):
                self.assert_moments_apart(json.dumps(on_5th), json.dumps(on_6th))

    def test_a_time_a_json_level_away_keeps_two_moments_apart(self):
        for on_5th, on_6th in (
                # In a nested object beside the date.
                ({"date": "2026-11-05", "run": {"at": "10:42"}}, {"date": "2026-11-06", "run": {"at": "10:42"}}),
                # Beside the object the date is in.
                ({"when": {"date": "2026-11-05"}, "time": "10:42"}, {"when": {"date": "2026-11-06"}, "time": "10:42"}),
                # Beside a string that holds a JSON document with the date.
                ({"dates": json.dumps(["2026-11-05"]), "time": "10:42"},
                 {"dates": json.dumps(["2026-11-06"]), "time": "10:42"}),
                # In a string beside the date that holds a JSON document.
                ({"date": "2026-11-05", "run": json.dumps({"at": "10:42"})},
                 {"date": "2026-11-06", "run": json.dumps({"at": "10:42"})}),
                # Read as the walk reads it, parsed: the raw text has no `10:42`.
                ({"date": "2026-11-05", "run": '{"at": "\\u0031\\u0030:42"}'},
                 {"date": "2026-11-06", "run": '{"at": "\\u0031\\u0030:42"}'})):
            with self.subTest(on_5th):
                self.assert_moments_apart(json.dumps(on_5th), json.dumps(on_6th))

    def test_a_time_after_an_escaped_line_break_inside_a_json_string_is_read(self):
        # Double-escaped: once parsed, the string still holds a two-character `\n`.
        for on_5th, on_6th in (
                # Beside the date in its own string.
                ({"stdout": "Built 2026-11-05\\n10:42:01 ok"}, {"stdout": "Built 2026-11-06\\n10:42:01 ok"}),
                # In a sibling string.
                ({"date": "2026-11-05", "log": "ok\\n10:42 done"}, {"date": "2026-11-06", "log": "ok\\n10:42 done"})):
            with self.subTest(on_5th):
                self.assert_moments_apart(json.dumps(on_5th), json.dumps(on_6th))

    def test_a_time_in_an_object_key_keeps_two_moments_apart(self):
        for on_5th, on_6th in (
                ({"date": "2026-11-05", "slots": {"10:42": "booked"}}, {"date": "2026-11-06", "slots": {"10:42": "booked"}}),
                # The date's own key.
                ({"10:42": "2026-11-05"}, {"10:42": "2026-11-06"})):
            with self.subTest(on_5th):
                self.assert_moments_apart(json.dumps(on_5th), json.dumps(on_6th))

    def test_what_the_key_drops_does_not_decide_a_date(self):
        def card(events):
            return {"task": {"id": "t_11111111", "due": "2026-11-05"}, "events": events}
        claimed = {"kind": "claimed", "payload": None}
        beat = {"kind": "heartbeat", "payload": {"note": "retrying at 10:42"}}
        self.assertEqual(fp(request(json.dumps(card([claimed]))), now=self.at(2026, 11, 5)),
                         fp(request(json.dumps(card([claimed, beat]))), now=self.at(2026, 11, 5)))
        # Opaque values become placeholders, so a time-like run in one is no time.
        signed = {"due": "2026-11-05", "signature": "c2lnbmF0dXJl 10:42 PM", "tool_call_id": "call_1__thought__10:42",
                  "provider_specific_fields": {"at": "10:42"}}
        self.assertEqual(json.loads(self.norm_at(json.dumps(signed), self.at(2026, 11, 5)))["due"], "⟦TIME_today⟧")
        calls = {"due": "2026-11-05", "tool_calls": [{"id": "call_1__thought__10:42", "type": "function"}]}
        self.assertEqual(normalizer.Normalizer(self.at(2026, 11, 5), False).walk(calls)["due"], "⟦TIME_today⟧")
        # The recent-work digest is stripped from the key.
        digest = {"due": "2026-11-05", "body": "## Recent work by @bot\n- t_22222222 at 10:42\n\nrest"}
        self.assertEqual(json.loads(self.norm_at(json.dumps(digest), self.at(2026, 11, 5)))["due"], "⟦TIME_today⟧")

    def test_a_line_of_dates_is_scanned_for_times_once(self):
        # Each date asks about the same line; scanning it once per date made a
        # long single-line text cost dates x length.
        text = " ".join(["2026-11-05"] * 200)
        with mock.patch.object(normalizer.TimeIndex, "of", wraps=normalizer.TimeIndex.of) as scan:
            out = self.norm_at(text, self.at(2026, 11, 5))
        self.assertEqual(out, " ".join(["⟦TIME_today⟧"] * 200))
        self.assertEqual(scan.call_count, 1)

    def test_a_json_date_with_no_time_beside_it_still_counts_days(self):
        self.assertEqual(self.norm_at(json.dumps({"date": "2026-11-05", "status": "ok"}), self.at(2026, 11, 5)),
                         json.dumps({"date": "⟦TIME_today⟧", "status": "ok"}, ensure_ascii=False))
        doc = {"when": {"date": "2026-11-05"}, "runs": [{"status": "ok", "log": json.dumps({"n": 3})}]}
        out = self.norm_at(json.dumps(doc), self.at(2026, 11, 5))
        self.assertEqual(json.loads(out)["when"]["date"], "⟦TIME_today⟧")
        # A bucketed timestamp beside it carries no extra moment.
        out = self.norm_at(json.dumps({"date": "2026-11-05", "updated": "2026-11-05 10:42:00Z"}), self.at(2026, 11, 5))
        self.assertEqual(json.loads(out), {"date": "⟦TIME_today⟧", "updated": "⟦TIME_past_hours⟧"})

    def test_a_bucketed_timestamp_does_not_keep_a_date_as_written(self):
        # Its bucket keeps the hour, so the date beside it day-counts on both days.
        cases = {
            "seen 2026-11-05 10:42:00Z, due 2026-11-06": "seen ⟦TIME_past_hours⟧, due ⟦TIME_future_day⟧",
            "Nov  5 10:42:01 host logrotate[412]: rotated app.log to app-2026-11-05.log":
                "⟦TIME_past_hours⟧:01 host logrotate[412]: rotated app.log to app-⟦TIME_today⟧.log",
            "2026-11-05T10:42:00.123+05:30, due 2026-11-06": "⟦TIME_past_hours⟧, due ⟦TIME_future_day⟧",
            "Tue, 05 Nov 2026 10:42:01 +0000 then 2026-11-06": "⟦TIME_past_hours⟧ then ⟦TIME_future_day⟧",
            "notAfter=Nov  5 10:42:01 2026 GMT, renew 2026-11-06": "notAfter=⟦TIME_past_hours⟧, renew ⟦TIME_future_day⟧",
        }
        for text, normalized in cases.items():
            with self.subTest(text):
                self.assertEqual(self.norm_at(text, self.at(2026, 11, 5)), normalized)
                on_6th = text.replace("2026-11-06", "2026-11-07").replace("11-05", "11-06").replace("Nov  5", "Nov  6") \
                    .replace("05 Nov", "06 Nov").replace("Tue,", "Wed,")
                self.assertEqual(self.norm_at(on_6th, self.at(2026, 11, 6)), normalized)

    def test_a_timestamp_no_rule_buckets_still_keeps_the_date(self):
        # February 30th is not a timestamp the ISO rule buckets, so its time is read.
        self.assertEqual(self.norm_at("2026-02-30 10:42 then 2026-11-06", self.at(2026, 11, 5)),
                         "2026-02-30 10:42 then 2026-11-06")

    def test_a_port_is_not_a_time_of_day(self):
        self.assertEqual(self.norm_at("listening on 80:8080 since 2026-11-05", self.at(2026, 11, 5)),
                         "listening on 80:8080 since ⟦TIME_today⟧")

    def test_a_time_just_before_the_window_is_read_with_what_precedes_it(self):
        # February 30th is no timestamp a rule buckets, so its `T10:42` stays in
        # the text. The second date starts at 46, so its window starts at
        # `10:42`: read from there alone, the `T` before it is lost and `10:42`
        # looks like a time of day.
        text = "seen 2026-02-30T10:42:00Z, next check due on: 2026-11-06"
        self.assertEqual(text.index("2026-11-06") - normalizer.TIME_NEAR_DATE_CHARS, text.index("10:42"))
        self.assertEqual(self.norm_at(text, self.at(2026, 11, 5)),
                         "seen 2026-02-30T10:42:00Z, next check due on: ⟦TIME_future_day⟧")

    def test_a_time_on_the_line_or_past_the_window_edge_keeps_two_moments_apart(self):
        for on_5th in ("2026-11-05 | provisioning-cluster-request-never-creates | 10:42:01",
                       # On the next line, starting inside TIME_NEAR_DATE_CHARS and ending outside it.
                       "2026-11-05\n" + "x" * 25 + " 10:42:01",
                       # On the line before, starting outside the window and ending inside it.
                       "10:42:01" + " " * 24 + "\n2026-11-05",
                       # A `-` before the time.
                       "2026-11-05-10:42", "Nov  5 2026-10:42",
                       # A JSON-escaped line break before the time, in text that is not JSON.
                       "2026-11-05\\n10:42", '{"stdout": "Built 2026-11-05\\n10:42:01 ok"'):
            with self.subTest(on_5th):
                self.assert_moments_apart(on_5th, on_5th.replace("11-05", "11-06").replace("Nov  5", "Nov  6"))

    def test_a_time_on_the_next_line_still_keeps_the_date(self):
        self.assertEqual(self.norm_at("Date: 2026-11-05\nTime: 10:42", self.at(2026, 11, 5)), "Date: 2026-11-05\nTime: 10:42")

    def test_a_date_with_a_time_of_day_is_left_alone(self):
        now = self.at(2026, 11, 5)
        for text in ("November 05, 2026 at 10:42:01", "Thursday, November 05, 2026 10:42 AM",
                     "November 05, 2026, 9:30 PM", "November 05, 2026 - 10:42", "November 05, 2026 at 10 PM",
                     "November 05, 2026 (10:42)", "November 05, 2026 10h42", "10:42 on November 05, 2026",
                     "10pm, November 05, 2026",
                     # A word between the date and the time.
                     "November 05, 2026 (Thursday) 10:42", "November 05, 2026 at around 10:42",
                     "November 05, 2026 at approximately 3 PM", "10:42 UTC on November 05, 2026",
                     "November 05, 2026 UTC 10:42",
                     # A date-only ISO value with a time beside it that the ISO rule doesn't join.
                     "2026-11-05 at 10:42", "2026-11-05, 10:42:00"):
            self.assertEqual(self.norm_at(text, now), text)
        # An `ls -l`-shaped date with a year and a time beside it.
        for text in ("Built Nov  5 2026 10:42:01", "Built Nov  5  2026 10:42", "10:42 Nov  5  2026"):
            self.assertEqual(self.norm_at(text, now), text)
        # Hermes's zone suffix is not a time of day.
        self.assertEqual(self.norm_at("November 05, 2026 (UTC, UTC+00:00)", now), "⟦TIME_today⟧ (UTC, UTC+00:00)")
        self.assertEqual(self.norm_at("Conversation started: Thursday, November 05, 2026 (America/New_York, EST, UTC-05:00)",
                                      self.at(2026, 11, 5, 3)),
                         "Conversation started: ⟦TIME_future_day⟧ (America/New_York, EST, UTC-05:00)")


class TimeTest(unittest.TestCase):
    def test_iso_buckets(self):
        self.assertEqual(norm("2026-11-03T11:58:00Z"), "⟦TIME_past_within_hour⟧")
        self.assertEqual(norm("2026-11-03T06:00:00+00:00"), "⟦TIME_past_hours⟧")
        self.assertEqual(norm("2026-10-20 08:00"), "⟦TIME_past_days⟧")
        self.assertEqual(norm("2026-11-03T12:00:10.123Z"), "⟦TIME_future_within_hour⟧")
        self.assertEqual(norm("2027-06-01T00:00:00Z"), "⟦TIME_future_months⟧")

    def test_expired_and_valid_certificates_do_not_match(self):
        expired = request("notAfter: 2026-10-01T00:00:00Z")
        valid = request("notAfter: 2027-10-01T00:00:00Z")
        self.assertNotEqual(fp(expired), fp(valid))

    def test_same_distance_matches_across_runs(self):
        self.assertEqual(
            fp(request("created 2026-11-03T11:50:00Z")),
            fp(request("created 2026-11-04T11:50:00Z"), now=NOW + normalizer.SECONDS_PER_DAY),
        )

    def test_epoch_under_a_time_key(self):
        out = normalizer.Normalizer(NOW, False).walk(
            {"created_at": 1793440000, "ts": "1793440000123", "updatedAt": int(NOW) + 3 * 3600, "timestamp": 1793440000.5}
        )
        self.assertEqual(
            out,
            {"created_at": "⟦TIME_past_days⟧", "timestamp": "⟦TIME_past_days⟧", "ts": "⟦TIME_past_days⟧",
             "updatedAt": "⟦TIME_future_hours⟧"},
        )
        self.assertEqual(norm("created_at: 1793440000, \"ts\": 1793440000123"), "created_at: ⟦TIME_past_days⟧, \"ts\": ⟦TIME_past_days⟧")

    def test_epoch_under_a_camel_case_time_key(self):
        out = normalizer.Normalizer(NOW, False).walk(
            {"startTime": 1793440000, "creationTimestamp": "1793440000", "expiryDate": int(NOW) + 3 * 3600}
        )
        self.assertEqual(
            out,
            {"creationTimestamp": "⟦TIME_past_days⟧", "expiryDate": "⟦TIME_future_hours⟧", "startTime": "⟦TIME_past_days⟧"},
        )
        self.assertEqual(norm("startTime: 1793440000"), "startTime: ⟦TIME_past_days⟧")
        # Not a camelCase time key: the word itself, capitalised.
        self.assertEqual(normalizer.Normalizer(NOW, False).walk({"Uptime": 1793440000}), {"Uptime": 1793440000})

    def test_free_text_epoch_shaped_number_stays_literal(self):
        self.assertEqual(norm("memory: 1717986918 bytes"), "memory: 1717986918 bytes")
        self.assertEqual(norm("at 1793440000"), "at 1793440000")
        out = normalizer.Normalizer(NOW, False).walk({"size": 1717986918, "count": "1793440000"})
        self.assertEqual(out, {"count": "1793440000", "size": 1717986918})

    def test_epoch_under_a_time_key_cannot_be_put_back_in_an_answer(self):
        normalized = normalizer.normalize_request(request(json.dumps({"created_at": 1793440000})), NOW)
        self.assertTrue(normalized.mapping.answer_repeats_bare_number("sleep until 1793440000"))

    def test_ls_l_dates(self):
        self.assertEqual(norm("-rw-r--r-- 1 root root 12 Nov  3 11:40 a.txt"), "-rw-r--r-- 1 root root 12 ⟦TIME_past_within_hour⟧ a.txt")
        self.assertEqual(norm("drwxr-xr-x 2 root root 4096 Jan 15  2025 old"), "drwxr-xr-x 2 root root 4096 ⟦TIME_past_years⟧ old")

    def test_ls_parent_entry_time_keys_alike_however_old(self):
        listing = "total 28\ndrwxr-xr-x  2 agent agent 4096 Nov  3 11:40 .\ndrwxr-xr-x 15 agent agent 4096 Nov  3 {} ..\n" \
                  "-rw-------  1 agent agent  708 Nov  3 11:40 kubeconfig.yaml"
        self.assertEqual(fp(request(listing.format("11:30"))), fp(request(listing.format("06:00"))))
        self.assertEqual(norm(listing.format("06:00")).split("\n")[2], "drwxr-xr-x 15 agent agent 4096 ⟦TIME_ls_parent⟧ ..")

    def test_ls_lah_parent_entry_time_keys_alike(self):
        line = "drwxr-xr-x 15 agent agent 4.0K Nov  3 {} .."
        self.assertEqual(norm(line.format("06:00")), norm(line.format("11:30")))

    def test_ls_parent_entry_time_is_put_back_from_this_request(self):
        n = normalizer.normalize_request(request("drwxr-xr-x 15 agent agent 4096 Nov  3 06:00 .."), NOW)
        token = n.mapping.apply_to_answer("parent changed Nov  3 06:00")
        self.assertEqual(token, "parent changed ⟦TIMEVAL_1⟧")
        self.assertEqual(n.mapping.restore(token), ("parent changed Nov  3 06:00", []))

    def test_other_ls_entries_keep_their_bucket(self):
        for line in ("drwxr-xr-x  2 agent agent 4096 Nov  3 06:00 .",
                     "drwxr-xr-x  2 agent agent 4096 Nov  3 06:00 ..old",
                     "drwxr-xr-x  2 agent agent 4096 Nov  3 06:00 .. extra",
                     "-rw-r--r--  1 agent agent 4096 Nov  3 06:00 ..",
                     "see ls: Nov  3 06:00 .."):
            self.assertIn("⟦TIME_past_hours⟧", norm(line), line)

    def test_rfc1123_and_openssl_dates(self):
        self.assertEqual(norm("Tue, 03 Nov 2026 10:00:00 +0000"), "⟦TIME_past_hours⟧")
        self.assertEqual(norm("notAfter=Nov  2 04:13:22 2028 GMT"), "notAfter=⟦TIME_future_years⟧")


class IpTest(unittest.TestCase):
    def test_ips_are_mapped_without_a_cidr(self):
        self.assertEqual(norm("pod ip 10.4.0.12, node 10.128.0.5"), "pod ip ⟦IP_1⟧, node ⟦IP_2⟧")

    def test_ips_stay_literal_when_the_request_has_a_cidr(self):
        body = request("pod ip 10.4.0.12", "subnet 10.4.0.0/16")
        normalized = normalizer.normalize_request(body, NOW)
        self.assertIn("10.4.0.12", normalized.messages[0]["content"])
        self.assertIn("10.4.0.0/16", normalized.messages[1]["content"])
        self.assertNotEqual(fp(body), fp(request("pod ip 10.9.0.12", "subnet 10.4.0.0/16")))

    def test_version_string_is_not_an_ip(self):
        self.assertEqual(norm("1.2.3.4.5 and 999.1.1.1"), "1.2.3.4.5 and 999.1.1.1")

    def test_special_purpose_ips_stay_literal_without_a_cidr(self):
        self.assertEqual(
            norm("probe 127.0.0.1 and 127.0.1.1, bind 0.0.0.0, metadata 169.254.169.254, "
                 "dns 169.254.20.10, broadcast 255.255.255.255, pod 10.4.0.12"),
            "probe 127.0.0.1 and 127.0.1.1, bind 0.0.0.0, metadata 169.254.169.254, "
            "dns 169.254.20.10, broadcast 255.255.255.255, pod ⟦IP_1⟧",
        )

    def test_loopback_and_any_address_key_apart(self):
        failed = "Startup probe failed: Failed to connect to {} port 8642"
        self.assertNotEqual(fp(request(failed.format("127.0.0.1"))), fp(request(failed.format("0.0.0.0"))))

    def test_metadata_server_and_a_pod_ip_key_apart(self):
        egress = "NetworkPolicy allows egress to {}"
        self.assertNotEqual(fp(request(egress.format("169.254.169.254"))), fp(request(egress.format("10.4.0.12"))))

    def test_ordinary_ips_beside_a_special_one_key_alike_across_runs(self):
        line = "pod {} on node {}, probe 127.0.0.1:8080"
        self.assertEqual(fp(request(line.format("10.4.0.12", "10.128.0.5"))),
                         fp(request(line.format("10.92.3.7", "10.128.0.81"))))

    def test_a_leading_zero_ip_is_still_mapped(self):
        self.assertEqual(norm("pod 010.4.0.12"), "pod ⟦IP_1⟧")

    def test_a_served_answer_keeps_a_special_ip_and_restores_a_pod_ip(self):
        body = request("pod 10.4.0.12 listens on 0.0.0.0:8080")
        mapping = normalizer.normalize_request(body, NOW).mapping
        stored = mapping.apply_to_answer("10.4.0.12 binds 0.0.0.0, not 127.0.0.1")
        self.assertEqual(stored, "⟦IP_1⟧ binds 0.0.0.0, not 127.0.0.1")
        self.assertFalse(mapping.identifier_left_literal(stored))


class OpaqueTest(unittest.TestCase):
    SIGNED_ID = "call_t_3c176184_10.4.0.12__thought__AbC123+/="

    def body(self, call_id, signature):
        return {
            "model": "model-default",
            "messages": [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "kanban_show", "arguments": '{"task_id": "t_3c176184"}'},
                            "provider_specific_fields": {"thought_signature": signature},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call_id, "content": "ok"},
            ],
        }

    def test_opaque_values_are_never_edited_inside(self):
        normalized = normalizer.normalize_request(self.body(self.SIGNED_ID, "sig-t_3c176184"), NOW)
        call = normalized.messages[0]["tool_calls"][0]
        self.assertEqual(call["id"], "⟦OPAQUE_1⟧")
        self.assertEqual(normalized.messages[1]["tool_call_id"], "⟦OPAQUE_1⟧")
        self.assertEqual(call["provider_specific_fields"], "⟦OPAQUE_2⟧")
        self.assertEqual(normalized.mapping.to_placeholder["OPAQUE" + normalizer.MAPPING_KEY_SEPARATOR + self.SIGNED_ID],
                         "⟦OPAQUE_1⟧")
        # Classes never reach inside an opaque value.
        self.assertNotIn("⟦TASK", json.dumps(call["id"]))
        self.assertEqual(json.loads(call["function"]["arguments"]), {"task_id": "⟦TASK_1⟧"})

    def test_normalizing_does_not_modify_the_request(self):
        body = self.body(self.SIGNED_ID, "sig")
        before = json.dumps(body, sort_keys=True)
        normalizer.normalize_request(body, NOW)
        self.assertEqual(json.dumps(body, sort_keys=True), before)

    def test_signature_fields_are_opaque(self):
        out = normalizer.Normalizer(NOW, False).walk({"thinking_blocks": [{"signature": "t_3c176184", "thinking": "t_3c176184"}]})
        self.assertEqual(out, {"thinking_blocks": [{"signature": "⟦OPAQUE_1⟧", "thinking": "⟦TASK_1⟧"}]})

    def test_a_meaningful_string_id_is_not_hidden(self):
        def tool_result(content):
            body = self.body(self.SIGNED_ID, "s")
            body["messages"][-1]["content"] = content
            return fp(body)
        self.assertNotEqual(
            tool_result(json.dumps({"items": [{"id": "cluster-a", "status": "RUNNING"}]})),
            tool_result(json.dumps({"items": [{"id": "cluster-b", "status": "RUNNING"}]})),
        )

    def test_a_kanban_card_id_field_still_maps_as_a_task(self):
        normalized = normalizer.normalize_request(
            {"messages": [{"role": "tool", "content": json.dumps({"task": {"id": "t_3c176184"}})}]}, NOW
        )
        self.assertIn("⟦TASK_1⟧", json.dumps(normalized.messages, ensure_ascii=False))

    def test_claude_tool_use_ids_match(self):
        self.assertEqual(fp(self.body("toolu_01AbCdEf", "s")), fp(self.body("toolu_01ZyXwVu", "s")))
        normalized = normalizer.normalize_request(self.body("toolu_01AbCdEf", "s"), NOW)
        self.assertEqual(normalized.messages[0]["tool_calls"][0]["id"], "⟦OPAQUE_1⟧")
        self.assertEqual(normalized.messages[1]["tool_call_id"], "⟦OPAQUE_1⟧")

    def test_an_id_outside_tool_calls_is_not_opaque(self):
        out = normalizer.Normalizer(NOW, False).walk({"items": [{"id": "call web-7d4b9c8f6d-x2k9p"}]})
        self.assertEqual(out, {"items": [{"id": "call web-⟦PODHASH_1⟧-⟦POD_1⟧"}]})

    def test_runs_differing_only_in_call_ids_match(self):
        self.assertEqual(fp(self.body("call_aaa__thought__x", "s1")), fp(self.body("call_bbb__thought__y", "s2")))


class RecentWorkTest(unittest.TestCase):
    CARD = "# Card t_3c176184\nbody\n\n## Recent work by @platform\n- t_11111111 — {title} (2026-11-02 10:00, 18h ago): done\n- t_22222222 — y: ok\n\n## Comment thread\nnone"
    # The same view with no digest, as Hermes renders it when the assignee has no other runs.
    BARE_CARD = "# Card t_3c176184\nbody\n\n## Comment thread\nnone"

    def test_block_is_dropped_from_the_key(self):
        a = request(self.CARD.format(title="audit"))
        b = request(self.CARD.format(title="something else entirely"))
        self.assertEqual(fp(a), fp(b))
        self.assertIn("body\n\n## Comment thread", normalizer.normalize_request(a, NOW).messages[0]["content"])

    def test_a_view_with_the_digest_keys_as_the_view_without_it(self):
        self.assertEqual(fp(request(self.CARD.format(title="audit"))), fp(request(self.BARE_CARD)))
        # Hermes puts it last in a worker's context: the blank line before it goes too.
        self.assertEqual(norm("flat text.\n\n## Recent work by @cluster-a\n- t_11111111 — a: b"), "flat text.")
        self.assertEqual(norm("flat text.\n\n## Recent work by @cluster-a\n- t_11111111 — a: b\n"), "flat text.\n")

    def test_what_is_around_the_digest_still_counts(self):
        self.assertNotEqual(fp(request(self.CARD.format(title="audit"))),
                            fp(request(self.BARE_CARD.replace("body", "other body"))))
        self.assertNotEqual(norm("a\n\n## Recent work by @x\n- t_11111111 — y\nnot an item"), norm("a"))

    def test_block_inside_json_escaped_text(self):
        raw = '{"output": "x\\n## Recent work by @platform\\n- t_11111111 — a: b\\n\\nrest"'  # truncated JSON
        self.assertEqual(norm(raw), '{"output": "x\\nrest"')
        raw = '{"output": "x\\n\\n## Recent work by @platform\\n- t_11111111 — a: b\\n\\nrest"'
        self.assertEqual(norm(raw), '{"output": "x\\n\\nrest"')


def runtime_environment(kernel, cwd="/opt/data/kanban/workspaces/t_defda7c5"):
    """The end of a Hermes system prompt on the ssh backend, as recorded on Nov 18 (agent/prompt_builder.py `_format_backend_probe`)."""
    return ("Conversation started: Wednesday, November 18, 2026 (UTC, UTC+00:00)\nModel: model-default\n\n"
            "# Hermes runtime environment\n\nTerminal backend: ssh. Your `terminal` tools all operate inside this ssh "
            "environment. Only the following backend state matters:\n"
            f"  OS: Linux {kernel}\n  User: agent\n  Home: /home/agent\n  Working directory: {cwd}\n\n"
            "<!-- End Hermes runtime environment -->")


def system_request(system, *users):
    return {"model": "model-default", "messages": [{"role": "system", "content": system}]
            + [{"role": "user", "content": u} for u in users]}


class RuntimeKernelTest(unittest.TestCase):
    # Two nodes of the same pool on the Nov 18 recording night.
    KERNELS = ("6.12.105+", "6.12.110+")

    def test_the_system_prompts_kernel_does_not_change_the_key(self):
        a, b = (system_request(runtime_environment(k), "work the card") for k in self.KERNELS)
        self.assertEqual(fp(a), fp(b))
        walked = [normalizer.normalize_request(r, NOW).messages[0]["content"] for r in (a, b)]
        self.assertEqual(walked[0], walked[1])
        self.assertIn("  OS: Linux ⟦KERNEL⟧\n  User: agent\n", walked[0])

    def test_a_system_prompt_as_text_parts(self):
        a, b = (system_request([{"type": "text", "text": runtime_environment(k)}]) for k in self.KERNELS)
        self.assertEqual(fp(a), fp(b))

    def test_the_rest_of_the_block_still_counts(self):
        self.assertNotEqual(fp(system_request(runtime_environment(self.KERNELS[0]))),
                            fp(system_request(runtime_environment(self.KERNELS[0], cwd="/home/agent"))))
        self.assertNotEqual(fp(system_request(runtime_environment(self.KERNELS[0]))),
                            fp(system_request(runtime_environment(self.KERNELS[0]).replace("Linux", "Darwin"))))

    def test_prose_quoting_the_heading_before_the_block_is_left_alone(self):
        quoted = "Notes: # Hermes runtime environment\n  OS: Linux 5.15.0-1\nmore notes\n\n"
        walked = normalizer.normalize_request(system_request(quoted + runtime_environment(self.KERNELS[0])), NOW)
        content = walked.messages[0]["content"]
        self.assertIn("  OS: Linux 5.15.0-1\n", content)
        self.assertIn("  OS: Linux ⟦KERNEL⟧\n  User: agent\n", content)

    def test_a_kernel_anywhere_else_stays_literal(self):
        # What the agent reads about a node it is debugging: `uname -r`, a KERNEL-VERSION column, a pasted block.
        for kernel in self.KERNELS:
            elsewhere = (f"  OS: Linux {kernel}",
                         f"Kernel Version:             {kernel}",
                         runtime_environment(kernel))
            for text in elsewhere:
                with self.subTest(kernel=kernel, text=text[:30]):
                    walked = normalizer.normalize_request(system_request("system", text), NOW).messages[1]["content"]
                    self.assertIn(kernel, walked)
                    conversation = tool_conversation("terminal", text)
                    self.assertIn(kernel, normalizer.normalize_request(conversation, NOW).messages[-1]["content"])
            # Outside the block, a system prompt's line keeps its kernel too.
            self.assertIn(kernel, normalizer.normalize_request(system_request(f"  OS: Linux {kernel}"), NOW).messages[0]["content"])
        self.assertNotEqual(fp(system_request("s", "uname -r: 6.12.105+")), fp(system_request("s", "uname -r: 6.12.110+")))


class EvalPoolProjectTest(unittest.TestCase):
    def test_the_project_is_an_identifier_wherever_the_pool_writes_it(self):
        cases = (
            ("project kube-agents-evals-31", "project ⟦EVALPROJECT_1⟧"),
            ("cluster-kube-agents-evals-31-seeded-a-us-central1-a", "cluster-⟦EVALPROJECT_1⟧-seeded-a-us-central1-a"),
            ("gke_kube-agents-evals-31_us-central1-a_seeded-a", "gke_⟦EVALPROJECT_1⟧_us-central1-a_seeded-a"),
            ("gke-agentic/kube-agents-evals-31-infra", "gke-agentic/⟦EVALPROJECT_1⟧-infra"),
            ("sa@kube-agents-evals-31.iam.gserviceaccount.com", "sa@⟦EVALPROJECT_1⟧.iam.gserviceaccount.com"),
            # The first pool project has no number.
            ("--project=kube-agents-evals,", "--project=⟦EVALPROJECT_1⟧,"),
            ("gke-agentic/kube-agents-evals-infra", "gke-agentic/⟦EVALPROJECT_1⟧-infra"),
            ("cluster-kube-agents-evals-seeded-a", "cluster-⟦EVALPROJECT_1⟧-seeded-a"),
            ("kube-agents-evals-us-central1.kubeagents-system", "⟦EVALPROJECT_1⟧-us-central1.kubeagents-system"),
        )
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), want)

    def test_runs_in_different_pool_projects_match(self):
        def body(project):
            return request(f"You are cluster-{project}-seeded-a-us-central1-a, project {project}",
                           json.dumps({"output": f"gcloud container clusters list --project={project}"}))
        self.assertEqual(fp(body("kube-agents-evals-31")), fp(body("kube-agents-evals-29")))
        self.assertEqual(fp(body("kube-agents-evals-31")), fp(body("kube-agents-evals")))

    def test_a_percent_escaped_project_in_a_url(self):
        self.assertEqual(norm("project_id%3D%22kube-agents-evals-22%22"), "project_id%3D%22⟦EVALPROJECT_1⟧%22")
        self.assertEqual(norm("gitlab.com%2Fgke-agentic%2Fkube-agents-evals-22-infra"),
                         "gitlab.com%2Fgke-agentic%2F⟦EVALPROJECT_1⟧-infra")
        self.assertEqual(norm("x%2Fkube-agents-evals-large-gitops"), "x%2Fkube-agents-evals-large-gitops")

    def test_two_projects_in_one_request_stay_apart(self):
        self.assertEqual(norm("kube-agents-evals-3 and kube-agents-evals-31"), "⟦EVALPROJECT_1⟧ and ⟦EVALPROJECT_2⟧")

    def test_names_that_are_no_pool_project_stay_literal(self):
        for raw in ("gke-agentic/kube-agents-evals-large-gitops",
                    "kube-agents-evals-project", "gs://kube-agents-evals-nightly-logs/", "kube-agents-evals-ledger-reader",
                    "kube-agents-evals-31x", "xkube-agents-evals-31", "kube-agents-evalsx", "kube-agents-evals-2b"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)


class EvalMinterAppTest(unittest.TestCase):
    """The pool's repositories are spread over copies of the token-minter App,
    so the name the agent writes as follows from the project a run leased."""

    def test_the_app_name_is_one_identifier_with_or_without_its_number(self):
        for raw in ("kube-agents-evals-token-minter", "kube-agents-evals-token-minter-2", "kube-agents-evals-token-minter-12"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(f"opened by {raw}[bot]"), "opened by ⟦EVALMINTER_1⟧[bot]")
                self.assertEqual(norm(f"https://github.com/apps/{raw}"), "https://github.com/apps/⟦EVALMINTER_1⟧")
                self.assertEqual(norm(f"apps%2F{raw}"), "apps%2F⟦EVALMINTER_1⟧")

    def test_runs_on_projects_of_different_apps_match(self):
        def body(project, app):
            return request(f"You are cluster-{project}-seeded-a-us-central1-a, project {project}",
                           json.dumps({"output": f"pull request 12 in gke-agentic/{project}-infra opened by {app}[bot]"}))
        first = fp(body("kube-agents-evals-4", "kube-agents-evals-token-minter"))
        self.assertEqual(first, fp(body("kube-agents-evals-37", "kube-agents-evals-token-minter-4")))
        self.assertEqual(first, fp(body("kube-agents-evals-12", "kube-agents-evals-token-minter-2")))

    def test_names_that_only_start_like_the_app_stay_literal(self):
        for raw in ("kube-agents-evals-token-minter-2b", "kube-agents-evals-token-minterx", "xkube-agents-evals-token-minter",
                    "kube-agents-evals-token-minter-key", "kube-agents-evals-ledger-reader-2"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)


class RecentWorkGuardTest(unittest.TestCase):
    CARD = "card t_bbbbbbbb\n\n## Recent work by @platform\n- t_deadbeef — synced the repo at 0ffe0cb (2026-11-02 10:00, 18m ago): done"

    def test_a_commit_only_the_digest_names_counts_against_an_answer(self):
        walker = normalizer.Normalizer(NOW, False)
        walker.text(self.CARD)
        self.assertTrue(walker.mapping.has_identifier("git checkout 0ffe0cb"))
        self.assertFalse(walker.mapping.has_identifier("git checkout 0ffe0cc"))
        # Digits alone are a number, not a commit.
        walker.text("x\n\n## Recent work by @platform\n- t_deadbeef — wrote 1234567 rows")
        self.assertFalse(walker.mapping.has_identifier("wrote 1234567 rows"))

    def test_a_digest_commit_at_another_length_counts_against_an_answer(self):
        # The answer may shorten the digest's full SHA, or lengthen its short one.
        full = "0ffe0cbd6b463ad4c3d2e1f0a9b8c7d6e5f4a3b2"
        walker = normalizer.Normalizer(NOW, False)
        walker.text(f"x\n\n## Recent work by @platform\n- t_deadbeef — synced the repo at {full}: done")
        self.assertTrue(walker.mapping.has_identifier("git checkout 0ffe0cb"))
        self.assertFalse(walker.mapping.has_identifier("git checkout 0ffe0cc"))
        walker = normalizer.Normalizer(NOW, False)
        walker.text(self.CARD)
        self.assertTrue(walker.mapping.has_identifier(f"git checkout {full}"))

    def test_a_digest_commit_in_an_identifier_shape_counts_as_bare_hex(self):
        # The throwaway normalizer binds these, so the hex never reaches the run scan.
        sha = "3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b"
        for written in (f"acme/fleet@{sha}", f"https://github.com/acme/fleet/commit/{sha}"):
            with self.subTest(written=written):
                walker = normalizer.Normalizer(NOW, False)
                walker.text(f"x\n\n## Recent work by @platform\n- t_deadbeef — merged {written}: done")
                self.assertTrue(walker.mapping.has_identifier(f"reset to {sha}"))
                self.assertTrue(walker.mapping.has_identifier(f"reset to {sha[:7]}"))
                self.assertFalse(walker.mapping.has_identifier("reset to 4f1e4140"))

    def test_the_digests_unrestorable_values_count_against_an_answer(self):
        walker = normalizer.Normalizer(NOW, False)
        walker.text(self.CARD)
        self.assertTrue(walker.mapping.answer_repeats_age("logs --since 18m"))
        self.assertEqual(walker.mapping.counts, {"TASK": 1})


def alert_policy_list(policy, condition, build):
    """`gcloud monitoring policies list --format=json` for the monitoring fixture's one policy, as the shell tool returns it."""
    name = f"projects/p/alertPolicies/{policy}"
    output = json.dumps([{"conditions": [{"displayName": "container restarts above 1000 in 5 minutes",
                                          "name": f"{name}/conditions/{condition}"}],
                          "displayName": "ka-bench orbital-checkout restart storm", "enabled": False, "name": name,
                          "userLabels": {"build-id": build, "managed-by": "kube-agents-bench", "pull-number": "none"}}])
    return json.dumps({"output": output, "exit_code": 0, "error": None})


class AlertPolicyIdTest(unittest.TestCase):
    RECORDED = ("5333960352572112863", "5333960352572112752", "2128278152512802816")
    REPLAYED = ("17567385348260345594", "17567385348260345117", "2128368746601910272")

    def test_runs_differing_only_in_the_policy_condition_and_build_ids_key_alike(self):
        self.assertEqual(fp(request(alert_policy_list(*self.RECORDED))), fp(request(alert_policy_list(*self.REPLAYED))))

    def test_each_id_alone_keys_alike(self):
        recorded, replayed = self.RECORDED, self.REPLAYED
        for i in range(len(recorded)):
            mixed = list(recorded)
            mixed[i] = replayed[i]
            self.assertEqual(norm(alert_policy_list(*recorded)), norm(alert_policy_list(*mixed)), i)

    def test_distinct_policies_stay_distinct(self):
        self.assertEqual(norm("alertPolicies/5333960352572112863 alertPolicies/14435810805200395101 "
                              "alertPolicies/5333960352572112863"),
                         "alertPolicies/⟦ALERTPOLICY_1⟧ alertPolicies/⟦ALERTPOLICY_2⟧ alertPolicies/⟦ALERTPOLICY_1⟧")
        self.assertEqual(norm("alertPolicies/5333960352572112863/conditions/5333960352572112752"),
                         "alertPolicies/⟦ALERTPOLICY_1⟧/conditions/⟦ALERTCOND_1⟧")

    def test_the_build_id_label_is_a_keyed_number(self):
        self.assertEqual(json.loads(norm(json.dumps({"labels": {"build-id": "2128278152512802816"}}))),
                         {"labels": {"build-id": "⟦NUM_1⟧"}})
        # The fixture's local default is not a number and stays.
        self.assertEqual(json.loads(norm(json.dumps({"labels": {"build-id": "local"}}))), {"labels": {"build-id": "local"}})

    def test_an_answer_naming_the_policy_is_served_with_this_runs(self):
        recorded = normalizer.normalize_request(request(alert_policy_list(*self.RECORDED)), NOW).mapping
        replayed = normalizer.normalize_request(request(alert_policy_list(*self.REPLAYED)), NOW).mapping
        answer = (f"gcloud monitoring policies describe projects/p/alertPolicies/{self.RECORDED[0]}; "
                  f"policy {self.RECORDED[0]} condition {self.RECORDED[1]}")
        stored = recorded.apply_to_answer(answer)
        self.assertEqual(stored, "gcloud monitoring policies describe projects/p/alertPolicies/⟦ALERTPOLICY_1⟧; "
                                 "policy ⟦ALERTPOLICY_1⟧ condition ⟦ALERTCOND_1⟧")
        self.assertFalse(recorded.identifier_left_literal(stored))
        self.assertEqual(replayed.restore(stored),
                         (f"gcloud monitoring policies describe projects/p/alertPolicies/{self.REPLAYED[0]}; "
                          f"policy {self.REPLAYED[0]} condition {self.REPLAYED[1]}", []))

    def test_an_answer_linking_the_policy_in_the_console_is_saved_with_this_runs(self):
        recorded = normalizer.normalize_request(request(alert_policy_list(*self.RECORDED)), NOW).mapping
        replayed = normalizer.normalize_request(request(alert_policy_list(*self.REPLAYED)), NOW).mapping
        url = "https://console.cloud.google.com/monitoring/alerting/policies/{}?project=p"
        stored = recorded.apply_to_answer(f"[Cloud Monitoring]({url.format(self.RECORDED[0])})")
        self.assertEqual(stored, f"[Cloud Monitoring]({url.format('⟦ALERTPOLICY_1⟧')})")
        self.assertFalse(recorded.identifier_left_literal(stored))
        self.assertEqual(replayed.restore(stored), (f"[Cloud Monitoring]({url.format(self.REPLAYED[0])})", []))

    def test_the_console_url_and_the_resource_name_share_a_placeholder(self):
        self.assertEqual(norm("alertPolicies/5333960352572112863 "
                              "console.cloud.google.com/monitoring/alerting/policies/5333960352572112863?project=p"),
                         "alertPolicies/⟦ALERTPOLICY_1⟧ "
                         "console.cloud.google.com/monitoring/alerting/policies/⟦ALERTPOLICY_1⟧?project=p")

    def test_console_urls_differing_only_in_the_policy_id_key_alike(self):
        url = "see https://console.cloud.google.com/monitoring/alerting/policies/{}?project=p"
        self.assertEqual(fp(request(url.format(self.RECORDED[0]))), fp(request(url.format(self.REPLAYED[0]))))

    def test_other_policies_urls_stay_literal(self):
        for text in ("https://console.cloud.google.com/iam-admin/orgpolicies/policies/5333960352572112863",
                     "https://console.cloud.google.com/net-security/securitypolicies/policies/5333960352572112863",
                     "organizations/123/policies/5333960352572112863",
                     "https://console.cloud.google.com/monitoring/alerting/policies/123?project=p"):
            self.assertEqual(norm(text), text)

    def test_an_answer_repeating_the_build_id_is_not_saved(self):
        recorded = normalizer.normalize_request(request(alert_policy_list(*self.RECORDED)), NOW).mapping
        self.assertTrue(recorded.answer_repeats_bare_number(f"label build-id={self.RECORDED[2]}"))

    def test_near_miss_shapes_stay_literal(self):
        for text in ("alertPolicies/123", "projects/p/alertPolicies/", "alertPolicies/ `` ALERT_POLICY_ID ``",
                     "policy 5333960352572112863", "notificationChannels/5333960352572112863",
                     "alertPolicies/533396035257211286312"):
            self.assertEqual(norm(text), text)
        self.assertEqual(json.loads(norm(json.dumps({"build": "2128278152512802816"}))), {"build": "2128278152512802816"})


class RunNameTest(unittest.TestCase):
    def test_a_repository_commit(self):
        self.assertEqual(norm("searched gke-agentic/kube-agents-evals-31-infra@c99b1ab (whole tree)"),
                         "searched gke-agentic/⟦EVALPROJECT_1⟧-infra@⟦COMMIT_1⟧ (whole tree)")
        self.assertEqual(norm('["acme/fleet@3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b"]'), '["acme/fleet@⟦COMMIT_1⟧"]')
        self.assertEqual(norm("acme/infra@0ffe0cb"), norm("acme/infra@4f1e414"))

    def test_a_commit_in_a_forge_url(self):
        sha = "0045315ed5ba4ce8f1091c2dcbc7626fde7f2aaa"
        self.assertEqual(norm(f"https://github.com/gke-agentic/x/blob/{sha}/README.md"),
                         "https://github.com/gke-agentic/x/blob/⟦COMMIT_1⟧/README.md")
        self.assertEqual(norm(f"x/tree/{sha} and x/commit/{sha[:7]}"), "x/tree/⟦COMMIT_1⟧ and x/commit/⟦COMMIT_2⟧")
        self.assertEqual(norm("x/blob/main/README.md and x/blob/v1.2.3/a"), "x/blob/main/README.md and x/blob/v1.2.3/a")

    def test_what_is_not_a_repository_commit_stays(self):
        for raw in ("user@deadbee1.example", "acme/infra@v1.2.3", "acme/infra@abc12", "img@sha256:0ffe0cbd6b463ad4",
                    "acme/infra@0ffe0cbz", "commit 0ffe0cb"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)

    def test_the_declared_intent_clone_directory(self):
        self.assertEqual(norm("--into /opt/data/scratch/declared-intent-a2_elobt --lease x"),
                         "--into /opt/data/scratch/declared-intent-⟦TMPNAME_1⟧ --lease x")
        self.assertEqual(norm("declared-intent-j77z8q6q/"), norm("declared-intent-fnrk82en/"))
        for raw in ("declared-intent-no-finding", "compliance-declared-intent-no-finding", "declared-intent-test",
                    "declared-intent-abcdefghi", "xdeclared-intent-a2_elobt"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)

    def test_a_node_name_that_holds_the_pool_project(self):
        self.assertEqual(norm("drained gke-kube-agents-evals-31-default-pool-abcdef12-x1y2"),
                         "drained gke-⟦EVALPROJECT_1⟧-default-pool-⟦NODE_1⟧")
        self.assertEqual(norm("gke-kube-agents-evals-31-default-pool-abcdef12-x1y2 gke-seeded-a-pool-1-12345678-wxyz"),
                         "gke-⟦EVALPROJECT_1⟧-default-pool-⟦NODE_1⟧ gke-seeded-a-pool-1-⟦NODE_2⟧")
        self.assertTrue(normalizer.Mapping().has_identifier("gke-⟦EVALPROJECT_1⟧-default-pool-abcdef12-x1y2"))

    def test_gke_instance_group_and_pod_range_hashes_key_alike_across_installs(self):
        url = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instanceGroupManagers/"
        a = f'"{url}gke-seeded-a-default-pool-5477da07-grp", "podRange": "gke-seeded-a-pods-98e91f16"'
        b = f'"{url}gke-seeded-a-default-pool-6ce9d765-grp", "podRange": "gke-seeded-a-pods-a82bf1d1"'
        self.assertEqual(norm(a), norm(b))
        self.assertEqual(norm(a), f'"{url}gke-seeded-a-default-pool-⟦MIG_1⟧-grp", "podRange": "gke-seeded-a-pods-⟦PODRANGE_1⟧"')
        self.assertEqual(norm("gk3-platform-agent-host-pool-1-b75c81cc-grp"), "gk3-platform-agent-host-pool-1-⟦MIG_1⟧-grp")

    def test_each_instance_group_keeps_its_own_placeholder_and_its_pool(self):
        two = norm("gke-c-default-pool-5477da07-grp gke-c-idle-pool-fbf17745-grp gke-c-default-pool-5477da07-grp")
        self.assertEqual(two, "gke-c-default-pool-⟦MIG_1⟧-grp gke-c-idle-pool-⟦MIG_2⟧-grp gke-c-default-pool-⟦MIG_1⟧-grp")
        # One group or two in a pool stays visible.
        self.assertNotEqual(norm("gke-c-p-5477da07-grp gke-c-p-5477da07-grp"), norm("gke-c-p-5477da07-grp gke-c-p-fbf17745-grp"))

    def test_autopilot_node_and_auto_provisioned_pool_names(self):
        self.assertEqual(norm("gk3-platform-agent-host-nap-ecqiyonn-78409909-vhhm"),
                         "gk3-platform-agent-host-nap-⟦NAP_1⟧-⟦NODE_1⟧")
        self.assertEqual(norm("gk3-platform-agent-host-pool-1-b75c81cc-nl2v"), "gk3-platform-agent-host-pool-1-⟦NODE_1⟧")
        self.assertEqual(norm("gk3-h-nap-clb9504h-20c9515c-grp"), "gk3-h-nap-⟦NAP_1⟧-⟦MIG_1⟧-grp")
        self.assertEqual(norm("cloud.google.com/gke-nodepool=nap-ecqiyonn, nap-clb9504h, nap-ecqiyonn"),
                         "cloud.google.com/gke-nodepool=nap-⟦NAP_1⟧, nap-⟦NAP_2⟧, nap-⟦NAP_1⟧")
        self.assertEqual(norm("pool nap-ecqiyonn"), norm("pool nap-4pu76yto"))

    def test_gke_hash_near_misses_stay_literal(self):
        for raw in ("gke-c-p1-grp", "gke-prod-zero-grp", "gke-gpu-canary-pods", "gke-c-pool-5477da07-grp-a", "gke-c-pool-5477da07-grpxy",
                    "gke-c-pods-98e91f16x", "gke-c-pods-98e91f1", "xgke-c-pool-5477da07-grp", "gk4-c-pool-5477da07-grp",
                    "ac11-nap-location-any", "hermes-snap-71f7ba11963f", "nap-abcdefg", "nap-abcdefghi", "snap-abcdefgh",
                    "nap-abcdefgh-other", "gk4-c-pool-1-b75c81cc-nl2v"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)
        # A pool named `pods` keeps its node and group shapes.
        self.assertEqual(norm("gke-c-pods-5477da07-abcd gke-c-pods-5477da07-grp"),
                         "gke-c-pods-⟦NODE_1⟧ gke-c-pods-⟦MIG_1⟧-grp")

    def test_a_tempfile_name_or_operation_after_a_dash_or_underscore_in_an_answer(self):
        # No pattern finds these shapes in the answer; the whole-token swap does,
        # because a suffix class may follow `-` or `_` (SUFFIX_CLASSES).
        op = "1793806478493-11b21f18-4eef-47ea-8ce1-fbd3c40047b3"
        mapping = normalizer.normalize_request(
            request(f"cloned into /opt/data/scratch/declared-intent-j77z8q6q; newest operation-{op}"), NOW).mapping
        self.assertEqual(mapping.apply_to_answer("mv clone-j77z8q6q old_" + op),
                         "mv clone-⟦TMPNAME_1⟧ old_⟦GKEOP_1⟧")

    def test_a_gke_operation_id(self):
        op = "operation-1793806478493-11b21f18-4eef-47ea-8ce1-fbd3c40047b3"
        self.assertEqual(norm(f"newest operation {op} (UPGRADE_NODES)"), "newest operation operation-⟦GKEOP_1⟧ (UPGRADE_NODES)")
        self.assertEqual(norm(op), norm("operation-1792900340178-5482a62f-d7e3-4c54-bb09-236983a9dfb7"))
        # The operation's type and status are state and stay.
        self.assertNotEqual(norm(f"{op} (UPGRADE_NODES, DONE)"), norm(f"{op} (UPGRADE_NODES, RUNNING)"))
        self.assertEqual(norm("operation-999999999999-9f9999"), "operation-999999999999-9f9999")


RECORDED_SHA = "dba2f1ee5b9aa5f835116e58aa154f233199537b"
REPLAYED_SHA = "0045315ed5ba4ce8f1091c2dcbc7626fde7f2aaa"
CONTEXT_SHA = "3f2a9c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b"


def runbook_result(*shas, before="LAST SEEN   TYPE   REASON\n4m36s   Normal   NotTriggerScaleUp\n"):
    """A terminal result holding runbook_lookup.py's JSON after other output, one searched repo per sha."""
    lookup = {"status": "no_match", "query": "web FailedScheduling", "matches": [],
              "searched_repos": [{"repo": f"acme/repo-{i}", "role": "managed", "ref": None, "sha": sha,
                                  "runbooks_scanned": 0} for i, sha in enumerate(shas)]}
    return json.dumps({"output": before + json.dumps(lookup, indent=2), "exit_code": 0, "error": None})


class RunbookShaTest(unittest.TestCase):
    def test_runs_differing_only_in_the_gitops_head_key_alike(self):
        self.assertEqual(fp(tool_conversation("terminal", runbook_result(RECORDED_SHA))),
                         fp(tool_conversation("terminal", runbook_result(REPLAYED_SHA))))
        # The lookup's JSON alone (parsed and walked by key), and with its quotes escaped once more.
        self.assertEqual(norm(json.dumps({"sha": RECORDED_SHA})), norm(json.dumps({"sha": REPLAYED_SHA})))
        self.assertEqual(norm(json.dumps(f'x "sha": "{RECORDED_SHA}"')[1:-1]), 'x \\"sha\\": \\"⟦COMMIT_1⟧\\"')

    def test_different_shas_in_one_request_stay_distinct(self):
        normalized = json.loads(norm(runbook_result(RECORDED_SHA, CONTEXT_SHA, RECORDED_SHA)))
        repos = json.loads(normalized["output"].split("\n", 2)[2])["searched_repos"]
        self.assertEqual([r["sha"] for r in repos], ["⟦COMMIT_1⟧", "⟦COMMIT_2⟧", "⟦COMMIT_1⟧"])
        self.assertNotEqual(fp(tool_conversation("terminal", runbook_result(RECORDED_SHA, CONTEXT_SHA))),
                            fp(tool_conversation("terminal", runbook_result(RECORDED_SHA, RECORDED_SHA))))

    def test_an_answer_naming_the_sha_is_served_with_this_runs(self):
        recorded = normalizer.normalize_request(tool_conversation("terminal", runbook_result(RECORDED_SHA)), NOW).mapping
        replayed = normalizer.normalize_request(tool_conversation("terminal", runbook_result(REPLAYED_SHA)), NOW).mapping
        stored = recorded.apply_to_answer(f"git -C repo checkout {RECORDED_SHA}")
        self.assertEqual(stored, "git -C repo checkout ⟦COMMIT_1⟧")
        self.assertEqual(replayed.restore(stored), (f"git -C repo checkout {REPLAYED_SHA}", []))

    def spent_branch_request(self, revision, sha, prose):
        """submit_suggestion naming the spent revision, then the branch's head as a `sha`, in prose or a JSON document."""
        spent = f"'fix' was the source of a closed proposal. That proposal's last revision, {revision}, is not in 'main'."
        head = json.dumps({"branch": "fix", "sha": sha})
        if prose:
            return tool_conversation("terminal", json.dumps({"output": spent + "\n" + head, "exit_code": 0}))
        body = tool_conversation("terminal", head)
        body["messages"][0]["content"] = spent
        return body

    def test_a_head_still_at_the_spent_revision_keys_apart_from_a_moved_one(self):
        # The spent revision is a commit too: a head it abbreviates is the same
        # commit, a head it does not is another, and the two must never key alike.
        for prose in (True, False):
            with self.subTest(prose=prose):
                unchanged = fp(self.spent_branch_request(RECORDED_SHA[:12], RECORDED_SHA, prose))
                moved = fp(self.spent_branch_request(REPLAYED_SHA[:12], CONTEXT_SHA, prose))
                self.assertNotEqual(unchanged, moved)
                # A moved head keys alike across runs: neither run's head relates to its revision.
                self.assertEqual(moved, fp(self.spent_branch_request(RECORDED_SHA[:12], CONTEXT_SHA, prose)))

    def test_a_head_left_literal_beside_its_abbreviation_is_never_served_stale(self):
        normalized = normalizer.normalize_request(self.spent_branch_request(RECORDED_SHA[:12], RECORDED_SHA, False), NOW)
        self.assertIn(RECORDED_SHA, json.dumps(normalized.messages))
        stored = normalized.mapping.apply_to_answer(f"git checkout {RECORDED_SHA}")
        self.assertTrue(normalized.mapping.identifier_left_literal(stored))

    def test_other_values_under_a_sha_key_stay(self):
        for doc in ({"sha": RECORDED_SHA[:12]}, {"sha": ""}, {"sha": RECORDED_SHA.upper()}, {"sha": "main"},
                    {"sha": RECORDED_SHA + "\n"},
                    {"blob_sha": RECORDED_SHA}, {"sha256": RECORDED_SHA}):
            with self.subTest(doc=doc):
                self.assertEqual(json.loads(norm(json.dumps(doc))), doc)
                text = "x " + json.dumps(doc)
                self.assertEqual(norm(text), text)


RECORDED_CONTAINER = "29d5bd42f6e09137d935dcf8a4f1f29c61249c6c8a667cfcd0c70d9f1cc23bfb"
REPLAYED_CONTAINER = "2ee878a0" + "1" * 56
OTHER_CONTAINER = "894ec2d09c9c771a4e06e6e24b4224f54068da76112161333cafd6d2294595df"


def pod_status(current, previous):
    """A crashlooping container's status as `kubectl get pod -o yaml` gives it."""
    return (f"    - containerID: containerd://{current}\n      restartCount: 3\n      lastState:\n"
            f"        terminated:\n          containerID: containerd://{previous}\n          exitCode: 137\n")


class ContainerIdTest(unittest.TestCase):
    def test_runs_differing_only_in_container_ids_key_alike(self):
        self.assertEqual(fp(request(pod_status(RECORDED_CONTAINER, OTHER_CONTAINER))),
                         fp(request(pod_status(REPLAYED_CONTAINER, "f" * 64))))
        for scheme in ("containerd", "docker", "cri-o"):
            with self.subTest(scheme=scheme):
                self.assertEqual(norm(f"{scheme}://{RECORDED_CONTAINER}"), f"{scheme}://⟦CONTAINER_1⟧")
        self.assertEqual(norm(json.dumps({"containerID": f"containerd://{RECORDED_CONTAINER}"})),
                         '{"containerID": "containerd://⟦CONTAINER_1⟧"}')

    def test_the_same_container_and_a_new_one_key_apart(self):
        # Two reads naming the same container and naming two are different findings.
        self.assertIn("containerd://⟦CONTAINER_1⟧", norm(pod_status(RECORDED_CONTAINER, RECORDED_CONTAINER)))
        self.assertNotIn("⟦CONTAINER_2⟧", norm(pod_status(RECORDED_CONTAINER, RECORDED_CONTAINER)))
        self.assertNotEqual(fp(request(pod_status(RECORDED_CONTAINER, RECORDED_CONTAINER))),
                            fp(request(pod_status(RECORDED_CONTAINER, OTHER_CONTAINER))))

    def test_an_answer_naming_the_container_is_served_with_this_runs(self):
        recorded = normalizer.normalize_request(request(pod_status(RECORDED_CONTAINER, OTHER_CONTAINER)), NOW).mapping
        replayed = normalizer.normalize_request(request(pod_status(REPLAYED_CONTAINER, "f" * 64)), NOW).mapping
        stored = recorded.apply_to_answer(f"| `lastState.containerID` | `containerd://{OTHER_CONTAINER}` |")
        self.assertEqual(stored, "| `lastState.containerID` | `containerd://⟦CONTAINER_2⟧` |")
        self.assertEqual(replayed.restore(stored), (f"| `lastState.containerID` | `containerd://{'f' * 64}` |", []))
        self.assertFalse(recorded.identifier_left_literal(stored))

    def test_an_answer_abbreviating_the_container_is_never_served_stale(self):
        mapping = normalizer.normalize_request(request(pod_status(RECORDED_CONTAINER, OTHER_CONTAINER)), NOW).mapping
        stored = mapping.apply_to_answer(f"container {RECORDED_CONTAINER[:12]} was OOMKilled")
        self.assertTrue(mapping.identifier_left_literal(stored))

    def test_other_hex_after_a_scheme_stays(self):
        for text in ("containerRuntimeVersion: containerd://1.7.34",
                     f"image: busybox@sha256:{RECORDED_CONTAINER}",
                     f"imageID: docker://sha256:{RECORDED_CONTAINER}",
                     f"containerd://{RECORDED_CONTAINER[:63]}",
                     f"containerd://{RECORDED_CONTAINER}0",
                     f"containerd://{RECORDED_CONTAINER.upper()}",
                     f"xcontainerd://{RECORDED_CONTAINER}",
                     "containerd://old"):
            with self.subTest(text=text):
                self.assertNotIn("CONTAINER", norm(text))


def clone_result(revision):
    """`vcs.py clone` of the install's GitOps repository, its JSON in a terminal result as the agent reads it."""
    clone = {"repo": "gke-agentic/kube-agents-evals-3-infra", "branch": "main", "baseBranch": None,
             "revision": revision, "path": "/opt/data/scratch/vcs/main"}
    return json.dumps({"output": json.dumps(clone, indent=2), "exit_code": 0, "error": None})


class RevisionShaTest(unittest.TestCase):
    def test_runs_differing_only_in_the_cloned_head_key_alike(self):
        self.assertEqual(fp(tool_conversation("terminal", clone_result(RECORDED_SHA))),
                         fp(tool_conversation("terminal", clone_result(REPLAYED_SHA))))
        self.assertEqual(norm(json.dumps({"revision": RECORDED_SHA})), norm(json.dumps({"revision": REPLAYED_SHA})))
        self.assertEqual(norm(json.dumps(f'x "revision": "{RECORDED_SHA}"')[1:-1]),
                         'x \\"revision\\": \\"⟦COMMIT_1⟧\\"')

    def test_a_revision_and_a_sha_of_one_commit_share_a_placeholder(self):
        same = json.loads(norm(json.dumps({"revision": RECORDED_SHA, "sha": RECORDED_SHA})))
        self.assertEqual(same, {"revision": "⟦COMMIT_1⟧", "sha": "⟦COMMIT_1⟧"})
        other = json.loads(norm(json.dumps({"revision": RECORDED_SHA, "sha": CONTEXT_SHA})))
        self.assertNotEqual(other["revision"], other["sha"])

    def test_an_answer_naming_the_revision_is_served_with_this_runs(self):
        recorded = normalizer.normalize_request(tool_conversation("terminal", clone_result(RECORDED_SHA)), NOW).mapping
        replayed = normalizer.normalize_request(tool_conversation("terminal", clone_result(REPLAYED_SHA)), NOW).mapping
        stored = recorded.apply_to_answer(f"python3 vcs.py show {RECORDED_SHA}:README.md")
        self.assertEqual(stored, "python3 vcs.py show ⟦COMMIT_1⟧:README.md")
        self.assertEqual(replayed.restore(stored), (f"python3 vcs.py show {REPLAYED_SHA}:README.md", []))

    def spent_branch_view(self, revision, tip):
        """submit_suggestion naming the spent revision, then `remote-branch view` reporting the branch's tip."""
        spent = f"'fix' was the source of a closed proposal. That proposal's last revision, {revision}, is not in 'main'."
        view = json.dumps({"branch": {"name": "fix", "exists": True, "revision": tip}})
        return tool_conversation("terminal", json.dumps({"output": spent + "\n" + view, "exit_code": 0}))

    def test_a_tip_still_at_the_spent_revision_keys_apart_from_a_moved_one(self):
        unchanged = fp(self.spent_branch_view(RECORDED_SHA[:12], RECORDED_SHA))
        moved = fp(self.spent_branch_view(REPLAYED_SHA[:12], CONTEXT_SHA))
        self.assertNotEqual(unchanged, moved)
        self.assertEqual(moved, fp(self.spent_branch_view(RECORDED_SHA[:12], CONTEXT_SHA)))
        normalized = normalizer.normalize_request(self.spent_branch_view(RECORDED_SHA[:12], RECORDED_SHA), NOW)
        self.assertIn(RECORDED_SHA, json.dumps(normalized.messages))
        stored = normalized.mapping.apply_to_answer(f"python3 vcs.py remote-branch delete fix --revision {RECORDED_SHA}")
        self.assertTrue(normalized.mapping.identifier_left_literal(stored))

    def test_other_values_under_a_revision_key_stay(self):
        for doc in ({"revision": 3}, {"revision": "3"}, {"revision": RECORDED_SHA[:12]}, {"revision": None},
                    {"revision": RECORDED_SHA.upper()}, {"revision": "asm-managed-rapid"},
                    {"revision": RECORDED_SHA + "\n"}, {"sourceRevision": RECORDED_SHA},
                    {"deployment.kubernetes.io/revision": "1"}):
            with self.subTest(doc=doc):
                self.assertEqual(json.loads(norm(json.dumps(doc))), doc)
                text = "x " + json.dumps(doc)
                self.assertEqual(norm(text), text)


SHORT_COMMIT = "c4d5e6f"
SAME_COMMIT = "c4d5e6f7a8b9"
OTHER_COMMIT = "0a1b2c3d4e5f"
SLOT_CONTEXT = normalizer.KeyContext("c", "i")


def deploy_line(repo_commit, url_commit):
    """A deploy log naming a commit as `owner/repo@<sha>` and in a forge URL."""
    return f"deployed acme/app@{repo_commit} (https://github.com/acme/app/commit/{url_commit})"


def content(body):
    """The first message's text as the whole request normalizes it."""
    return normalizer.normalize_request(body, NOW).messages[0]["content"]


def slot_key(body):
    return normalizer.answer_slots(normalizer.normalize_request(body, NOW), SLOT_CONTEXT)[0]


def said_then_shown(said, shown):
    """The agent's words, then a tool result: answer_slots blanks the words."""
    call = {"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": '{"command": "git log"}'}}
    return {"model": "m", "messages": [
        {"role": "user", "content": "check the deploy"},
        {"role": "assistant", "content": said, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call_1", "content": shown},
    ]}


class CommitPrefixTest(unittest.TestCase):
    """A commit and a shorter or longer form of it in one request key apart from two different commits."""

    def assertKeysApart(self, same, other):
        self.assertNotEqual(fp(same), fp(other))
        self.assertNotEqual(slot_key(same), slot_key(other))

    def test_a_short_and_a_full_form_of_one_commit_key_apart_from_two_commits(self):
        self.assertKeysApart(request(deploy_line(SHORT_COMMIT, SAME_COMMIT)), request(deploy_line(SHORT_COMMIT, OTHER_COMMIT)))
        # Decided over the whole request: both forms stay literal.
        self.assertEqual(content(request(deploy_line(SHORT_COMMIT, SAME_COMMIT))), deploy_line(SHORT_COMMIT, SAME_COMMIT))

    def test_a_log_line_and_a_json_field_of_one_commit_key_apart_from_two_commits(self):
        doc = json.dumps({"declared_intent_searched": [f"acme/fleet@{RECORDED_SHA}"]})
        self.assertKeysApart(request(f"audit acme/fleet@{RECORDED_SHA[:7]}\n" + doc),
                             request(f"audit acme/fleet@{REPLAYED_SHA[:7]}\n" + doc))

    def test_a_spent_revision_this_run_made_keys_apart_from_another(self):
        made = f"[fix {RECORDED_SHA[:7]}] update values"
        spent = "That proposal's last revision, {}, is not in 'main'."
        self.assertKeysApart(request(made, spent.format(RECORDED_SHA[:12])), request(made, spent.format(REPLAYED_SHA[:12])))

    def test_a_short_form_in_text_the_key_drops_still_counts(self):
        card = f"card t_bbbbbbbb\n\n## Recent work by @platform\n- t_deadbeef — pushed {SHORT_COMMIT} (2026-11-02 10:00, 18m ago): done"
        self.assertKeysApart(request(card, f"branch at acme/app@{SAME_COMMIT}"), request(card, f"branch at acme/app@{OTHER_COMMIT}"))

    def test_a_short_form_in_the_agents_words_still_counts(self):
        said = f"I pushed {SHORT_COMMIT}; checking the branch."
        self.assertKeysApart(said_then_shown(said, f"branch at acme/app@{SAME_COMMIT}"),
                             said_then_shown(said, f"branch at acme/app@{OTHER_COMMIT}"))

    def test_an_answer_naming_a_commit_kept_literal_is_not_saved(self):
        mapping = normalizer.normalize_request(request(deploy_line(SHORT_COMMIT, SAME_COMMIT)), NOW).mapping
        for answer in (f"git checkout {SHORT_COMMIT}", f"git checkout {SAME_COMMIT}", f"git checkout {SAME_COMMIT}00"):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.identifier_left_literal(mapping.apply_to_answer(answer)))
        self.assertFalse(mapping.identifier_left_literal(mapping.apply_to_answer("the deploy matches")))

    def test_a_digest_commit_kept_literal_counts_against_an_answer(self):
        # Digits only, so the digest's run scan skips it; the related pair keeps it literal, not bound.
        request_body = request("x\n\n## Recent work by @platform\n- t_deadbeef — pushed 1234567 to acme/app@12345678: done")
        mapping = normalizer.normalize_request(request_body, NOW).mapping
        self.assertTrue(mapping.has_identifier("git checkout 12345678"))

    def test_a_commit_kept_literal_after_an_escape_in_tool_call_arguments_is_not_saved(self):
        # Arguments no swap changed are saved as written, so the commit follows an escape's letter or hex.
        kept = normalizer.normalize_request(request(deploy_line(SHORT_COMMIT, SAME_COMMIT)), NOW).mapping
        digest = normalizer.normalize_request(request(
            "x\n\n## Recent work by @platform\n- t_deadbeef — pushed 1234567 to acme/app@12345678: done"), NOW).mapping
        cases = [(kept.identifier_left_literal, kept, SHORT_COMMIT), (kept.identifier_left_literal, kept, SAME_COMMIT),
                 (digest.has_identifier, digest, "12345678")]
        for check, mapping, commit in cases:
            for escape in ("\n", "\t", "\r", "—", "\b", "\f", "\\n"):
                arguments = json.dumps({"path": "pin", "content": f"rev:{escape}{commit}\n"})
                with self.subTest(commit=commit, arguments=arguments):
                    stored = mapping.apply_to_answer(arguments)
                    self.assertEqual(stored, arguments)
                    self.assertTrue(check(stored))
        self.assertFalse(kept.identifier_left_literal(json.dumps({"content": "rev:\n0a1b2c3\n"})))
        self.assertFalse(digest.has_identifier(json.dumps({"content": "rev:\n0a1b2c3\n"})))

    def test_a_short_form_glued_to_a_json_escape_still_counts(self):
        # Escaped, `—` is `\u2014` and its hex digits would run into the id; nested once more, the backslashes double.
        for log in ("pushed \u2014c4d5e6f", "pushed \fc4d5e6f", "pushed \bc4d5e6f"):
            for inner in (json.dumps({"log": log}), json.dumps(json.dumps({"log": log}))):
                with self.subTest(inner=inner):
                    self.assertKeysApart(request(inner, f"branch acme/app@{SAME_COMMIT}"),
                                         request(inner, f"branch acme/app@{OTHER_COMMIT}"))

    def test_a_long_run_of_hex_is_read_in_linear_time(self):
        # Only a run of COMMIT_MAX_HEX or fewer digits can be the shorter form; longer prefixes are never sliced.
        long_run = "a" * 300_000
        started = time.monotonic()
        related = normalizer.shas_with_related_hex(f"{long_run} {long_run[:12]}")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(related, {long_run, long_run[:12]})

    def test_a_copied_mapping_keeps_the_commits_kept_literal(self):
        normalized = normalizer.normalize_request(request(deploy_line(SHORT_COMMIT, SAME_COMMIT)), NOW)
        for mapping in (normalized.mapping.copy(), normalized.history_mapping):
            with self.subTest(mapping=mapping is normalized.history_mapping):
                self.assertTrue(mapping.identifier_left_literal(f"git checkout {SHORT_COMMIT}"))

    def test_unrelated_commits_still_bind_and_restore(self):
        recorded = request(deploy_line(SHORT_COMMIT, OTHER_COMMIT))
        replayed = request(deploy_line("1111aaa", "2222bbbb3333"))
        self.assertEqual(fp(recorded), fp(replayed))
        self.assertEqual(content(recorded),
                         "deployed acme/app@⟦COMMIT_1⟧ (https://github.com/acme/app/commit/⟦COMMIT_2⟧)")
        stored = normalizer.normalize_request(recorded, NOW).mapping.apply_to_answer(f"git checkout {OTHER_COMMIT}")
        self.assertEqual(normalizer.normalize_request(replayed, NOW).mapping.restore(stored), ("git checkout 2222bbbb3333", []))

    def test_near_misses_do_not_keep_a_commit_literal(self):
        # Six hex is shorter than any commit form; a run that only shares a middle is not a prefix.
        for beside in (SAME_COMMIT[:6], SAME_COMMIT[1:8], SAME_COMMIT[:6] + "0"):
            with self.subTest(beside=beside):
                self.assertEqual(content(request(f"{beside} acme/app@{SAME_COMMIT}")), f"{beside} acme/app@⟦COMMIT_1⟧")
        # The same commit at the same length shares its placeholder.
        self.assertEqual(content(request(deploy_line(SAME_COMMIT, SAME_COMMIT))),
                         "deployed acme/app@⟦COMMIT_1⟧ (https://github.com/acme/app/commit/⟦COMMIT_1⟧)")


def not_found(path="/opt/data/AGENTS.md", similar=None, error=None):
    """A read_file result for a missing file as Hermes writes one (tools/file_operations.py), `similar_files` left out when empty."""
    result = {"content": "", "total_lines": 0, "file_size": 0, "truncated": False, "is_binary": False,
              "is_image": False, "error": error or f"File not found: {path}"}
    if similar:
        result["similar_files"] = similar
    return json.dumps(result)


def read_file_conversation(content, tool_name="read_file", call_id="call_1__thought__QUJD", answered=None):
    """A request whose last message is `content`, returned by a call to `tool_name` (answering `answered`, else that call)."""
    call = {"id": call_id, "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps({"path": "/opt/data/AGENTS.md"})}}
    return {"model": "m", "messages": [
        {"role": "user", "content": "look at the inventory"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": answered or call_id, "content": content},
    ]}


class SimilarFilesTest(unittest.TestCase):
    WITH_INVENTORY = ["/opt/data/INVENTORY.md", "/opt/data/INVENTORY.raw.md", "/opt/data/SETTINGS.md"]
    WITHOUT_INVENTORY = ["/opt/data/INVENTORY.raw.md", "/opt/data/SETTINGS.md"]

    def test_a_not_found_result_keys_alike_whatever_files_it_lists(self):
        # Whether INVENTORY.md exists yet is another agent's timing; Hermes leaves the key out when nothing is like it.
        keys = {fp(read_file_conversation(not_found(similar=similar)))
                for similar in (self.WITH_INVENTORY, self.WITHOUT_INVENTORY, None)}
        self.assertEqual(len(keys), 1)

    def test_the_rest_of_the_result_still_counts(self):
        self.assertNotEqual(fp(read_file_conversation(not_found(similar=self.WITH_INVENTORY))),
                            fp(read_file_conversation(not_found("/opt/data/SOUL.md", similar=self.WITH_INVENTORY))))
        walked = normalizer.normalize_request(read_file_conversation(not_found(similar=self.WITH_INVENTORY)), NOW)
        self.assertEqual(json.loads(walked.messages[-1]["content"]), json.loads(not_found()))

    def test_a_notice_hermes_appended_keeps_the_list_dropped(self):
        notice = "\n\n[Tool loop warning: same_tool_failure_warning; count=3; read_file has failed 3 times this turn.]"
        keys = {fp(read_file_conversation(not_found(similar=similar) + notice))
                for similar in (self.WITH_INVENTORY, self.WITHOUT_INVENTORY, None)}
        self.assertEqual(len(keys), 1)
        self.assertNotEqual(fp(read_file_conversation(not_found(similar=self.WITH_INVENTORY) + notice)),
                            fp(read_file_conversation(not_found(similar=self.WITH_INVENTORY) + "\n\nanother notice")))

    def test_a_successful_read_is_untouched(self):
        content = json.dumps({"content": "1|# Inventory", "total_lines": 1, "file_size": 12, "truncated": False,
                              "is_binary": False, "is_image": False})
        self.assertEqual(normalizer.without_similar_files(content), (content, []))
        self.assertIs(normalizer.without_similar_files(content)[0], content)

    def test_an_error_other_than_not_found_keeps_its_list(self):
        def denied(similar):
            return not_found(similar=similar, error="Permission denied: /opt/data/AGENTS.md")
        self.assertNotEqual(fp(read_file_conversation(denied(self.WITH_INVENTORY))),
                            fp(read_file_conversation(denied(self.WITHOUT_INVENTORY))))

    def test_another_tools_result_keeps_its_list(self):
        self.assertNotEqual(fp(read_file_conversation(not_found(similar=self.WITH_INVENTORY), tool_name="terminal")),
                            fp(read_file_conversation(not_found(similar=self.WITHOUT_INVENTORY), tool_name="terminal")))

    def test_a_result_answering_no_read_file_call_keeps_its_list(self):
        # The call is matched by id: a tool message naming another call is not read as read_file's.
        self.assertNotEqual(fp(read_file_conversation(not_found(similar=self.WITH_INVENTORY), answered="call_2")),
                            fp(read_file_conversation(not_found(similar=self.WITHOUT_INVENTORY), answered="call_2")))

    def test_a_result_with_nothing_to_drop_keeps_its_text(self):
        content = not_found()
        message = {"role": "tool", "tool_call_id": "call_1", "content": content}
        walker = normalizer.Normalizer(NOW, keep_ips=False)
        walker.read_file_calls.add("call_1")
        self.assertIs(walker.similar_files_dropped(message), message)
        self.assertEqual(walker.mapping.dropped_files, set())
        self.assertEqual(normalizer.without_similar_files("<persisted-output>"), ("<persisted-output>", []))

    def test_a_dropped_file_counts_against_an_answer_by_its_name(self):
        mapping = normalizer.normalize_request(read_file_conversation(not_found(similar=self.WITH_INVENTORY)), NOW).mapping
        # A tool call's arguments are a JSON string: a name starting a line follows an escaped `\n`.
        escaped = json.dumps({"content": "Files:\nINVENTORY.md lists the fleet\n\tSETTINGS.md\r\nINVENTORY.raw.md"})
        for answer in ('{"path": "/opt/data/INVENTORY.md"}', "cd /opt/data && cat INVENTORY.md", "SETTINGS.md.",
                       escaped, json.dumps({"content": "x\nINVENTORY.md"}), json.dumps({"content": "x\tSETTINGS.md"}),
                       json.dumps({"content": "x\rSETTINGS.md"})):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.answer_names_dropped_file(answer))
        self.assertEqual(mapping.dropped_files, {"INVENTORY.md", "INVENTORY.raw.md", "SETTINGS.md"})
        for answer in ('{"path": "/opt/data/AGENTS.md"}', "OLD_INVENTORY.md", "INVENTORY.mdx", "an inventory",
                       "cp INVENTORY.md.bak /tmp"):
            with self.subTest(answer=answer):
                self.assertFalse(mapping.answer_names_dropped_file(answer))
        # A name with no extension is not the start of a longer file name.
        bare = normalizer.normalize_request(read_file_conversation(not_found(similar=["/opt/data/config"])), NOW).mapping
        self.assertTrue(bare.answer_names_dropped_file("cat config."))
        self.assertFalse(bare.answer_names_dropped_file("cat config.yaml"))
        self.assertEqual(normalizer.normalize_request(
            read_file_conversation(not_found(similar=self.WITH_INVENTORY), tool_name="terminal"), NOW).mapping.dropped_files,
            set(), "nothing is dropped from another tool's result, so nothing counts")

    def test_a_dropped_name_holding_a_bound_identifier_counts_as_written(self):
        # Normalized, the name would read `⟦EVALPROJECT_1⟧-notes.md`; the answer is read as written.
        body = read_file_conversation(not_found(similar=["/opt/data/kube-agents-evals-22-notes.md"]))
        body["messages"][0]["content"] = "look at the inventory for kube-agents-evals-22"
        mapping = normalizer.normalize_request(body, NOW).mapping
        self.assertTrue(mapping.answer_names_dropped_file('{"path": "/opt/data/kube-agents-evals-22-notes.md"}'))
        self.assertFalse(mapping.answer_names_dropped_file('{"path": "/opt/data/kube-agents-evals-21-notes.md"}'))


def created(queued=None, running=5, limit=5, task_id="t_d07508c5"):
    """The front door's kanban_create result as Hermes returns it: kanban_priority's queue fields when `queued` is True.

    `queued` False writes a bare `"queued": false`, which queue_fields never does, to show it reads as no wait.
    """
    result = {"ok": True, "task_id": task_id, "status": "ready", "workspace_kind": "scratch", "workspace_path": None,
              "project_id": None, "subscribed": True}
    if queued is not None:
        result["queued"] = queued
    if queued:
        result["queue"] = {"running": running, "limit": limit}
    return json.dumps(result)


def create_conversation(content, tool_name="kanban_create", call_id="call_1__thought__Y3Jl", answered=None):
    """A front-door request whose last message is `content`, returned by a call to `tool_name`."""
    call = {"id": call_id, "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps({"title": "triage seeded-a", "assignee": "platform"})}}
    return {"model": "m", "messages": [
        {"role": "user", "content": "triage seeded-a"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": answered or call_id, "content": content},
    ]}


class KanbanCreateQueueTest(unittest.TestCase):
    NOTICE = "\n\n[Tool loop warning: same_tool_failure_warning; count=3; kanban_create has failed 3 times this turn.]"

    def mapping(self, content, **kwargs):
        return normalizer.normalize_request(create_conversation(content, **kwargs), NOW).mapping

    def test_a_create_result_keys_alike_queued_or_not(self):
        keys = {fp(create_conversation(created(queued))) for queued in (True, False, None)}
        keys.add(fp(create_conversation(created(True, running=4))))
        self.assertEqual(len(keys), 1)

    def test_the_rest_of_the_result_still_counts(self):
        self.assertNotEqual(fp(create_conversation(created(True))),
                            fp(create_conversation(created(True).replace('"ready"', '"todo"'))))
        walked = normalizer.normalize_request(create_conversation(created(True)), NOW)
        self.assertNotIn("queue", walked.messages[-1]["content"])

    def test_a_notice_hermes_appended_keeps_the_fields_dropped(self):
        keys = {fp(create_conversation(created(queued) + self.NOTICE)) for queued in (True, None)}
        self.assertEqual(len(keys), 1)
        self.assertNotEqual(fp(create_conversation(created(True) + self.NOTICE)),
                            fp(create_conversation(created(True) + "\n\nanother notice")))
        self.assertTrue(self.mapping(created(True) + self.NOTICE).create_queued)

    def test_a_later_create_with_a_free_slot_leaves_the_earlier_wait_on_record(self):
        # The first card waited, the second didn't: an answer about the first card's wait must still not be saved.
        first = {"id": "call_1", "type": "function",
                 "function": {"name": "kanban_create", "arguments": json.dumps({"title": "triage seeded-a"})}}
        second = {"id": "call_2", "type": "function",
                  "function": {"name": "kanban_create", "arguments": json.dumps({"title": "triage seeded-b"})}}
        body = {"model": "m", "messages": [
            {"role": "user", "content": "triage seeded-a and seeded-b"},
            {"role": "assistant", "content": "", "tool_calls": [first]},
            {"role": "tool", "tool_call_id": "call_1", "content": created(True)},
            {"role": "assistant", "content": "", "tool_calls": [second]},
            {"role": "tool", "tool_call_id": "call_2", "content": created(None, task_id="t_e18619d6")},
        ]}
        mapping = normalizer.normalize_request(body, NOW).mapping
        self.assertTrue(mapping.create_queued)
        self.assertTrue(mapping.answer_talks_about_dropped_queue("seeded-a is queued and starts when a worker frees up."))

    def test_another_tools_result_keeps_its_fields(self):
        self.assertNotEqual(fp(create_conversation(created(True), tool_name="kanban_show")),
                            fp(create_conversation(created(None), tool_name="kanban_show")))
        self.assertFalse(self.mapping(created(True), tool_name="kanban_show").create_queued)

    def test_a_result_answering_no_create_call_keeps_its_fields(self):
        # The call is matched by id: a tool message naming another call is not read as kanban_create's.
        self.assertNotEqual(fp(create_conversation(created(True), answered="call_2")),
                            fp(create_conversation(created(None), answered="call_2")))
        mapping = self.mapping(created(True), answered="call_2")
        self.assertFalse(mapping.create_queued)
        self.assertEqual(mapping.dropped_counts, set())

    def test_a_result_that_is_no_create_result_keeps_its_fields(self):
        other = {"ok": True, "task_id": "t_d07508c5", "queued": True, "queue": {"running": 5, "limit": 5}}
        self.assertNotEqual(fp(create_conversation(json.dumps(other))),
                            fp(create_conversation(json.dumps({"ok": True, "task_id": "t_d07508c5"}))))
        self.assertEqual(normalizer.without_queue_fields(json.dumps(other)), (json.dumps(other), False, None))
        self.assertFalse(self.mapping(json.dumps(other)).create_queued)

    def test_a_result_with_nothing_to_drop_keeps_its_text(self):
        content = created(None)
        self.assertIs(normalizer.without_queue_fields(content)[0], content)
        self.assertEqual(normalizer.without_queue_fields("<persisted-output>"), ("<persisted-output>", False, None))
        mapping = self.mapping(content)
        self.assertFalse(mapping.create_queued)
        self.assertEqual(mapping.dropped_counts, set())

    def test_only_a_queued_result_marks_the_request(self):
        self.assertTrue(self.mapping(created(True)).create_queued)
        self.assertFalse(self.mapping(created(False)).create_queued)
        self.assertFalse(self.mapping(created(None)).create_queued)
        # A queue block without `queued: true` is not what queue_fields writes; it is read as a wait.
        for odd in ({"queue": {"running": 5, "limit": 5}}, {"queued": False, "queue": {"running": 5, "limit": 5}},
                    {"queued": "yes"}):
            with self.subTest(odd=odd):
                self.assertTrue(normalizer.without_queue_fields(json.dumps(dict(odd, task_id="t_1", subscribed=True)))[1])

    def test_the_dropped_counts_count_against_an_answer(self):
        mapping = self.mapping(created(True, running=4, limit=5))
        self.assertEqual(mapping.dropped_counts, {"4", "5"})
        self.assertEqual(mapping.dropped_count_keys, {"running", "limit"})
        for answer in ("queued behind 4 running", "running: 4", "limit 5"):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.answer_repeats_bare_number(answer))
        self.assertFalse(mapping.answer_repeats_bare_number("Checking all 5 clusters."))
        self.assertFalse(self.mapping(created(None)).answer_repeats_bare_number("queued behind 4 running"))

    def test_an_answer_talking_about_the_queue_counts_only_after_a_queued_create(self):
        talks = ("It's queued and will start when a worker frees up.", "waiting for a slot (5 of 5 in use)",
                 "queued behind 5 running", "The board is full right now.", "It is waiting for a worker.")
        quiet = ("I'm checking all 3 clusters.", "Checking seeded-a now.", "[silent]")
        queued, unqueued, absent = self.mapping(created(True)), self.mapping(created(False)), self.mapping(created(None))
        for answer in talks:
            with self.subTest(answer=answer):
                self.assertTrue(queued.answer_talks_about_dropped_queue(answer))
                self.assertFalse(unqueued.answer_talks_about_dropped_queue(answer))
                self.assertFalse(absent.answer_talks_about_dropped_queue(answer))
        for answer in quiet:
            with self.subTest(answer=answer):
                self.assertFalse(queued.answer_talks_about_dropped_queue(answer))

    def test_the_mark_survives_a_copy(self):
        self.assertTrue(self.mapping(created(True)).copy().create_queued)
        self.assertTrue(normalizer.normalize_request(create_conversation(created(True)), NOW).history_mapping.create_queued)


def spent_notice(number, revision, outcome="The repository no longer holds the branch, so the name is free."):
    """submit_suggestion prepare's output after it found a spent proposal on the branch (`clear_spent_branch`)."""
    return json.dumps({"output": (
        "[2026-11-12 02:08:09] [SRE-AUTH] 'platform-agent/fix-payments-api' was the source of "
        f"https://github.com/gke-agentic/kube-agents-evals-22-infra/pull/{number}, which is closed. That proposal's "
        f"last revision, {revision}, is not in 'main', so it was squash-merged or closed rather than merged whole. "
        f"{outcome}\n" + json.dumps({"branch": "platform-agent/fix-payments-api", "base": "main", "proposal": ""})),
        "exit_code": 0, "error": None})


class SpentProposalTest(unittest.TestCase):
    def test_an_earlier_runs_proposal_keys_alike(self):
        self.assertEqual(norm(spent_notice(1399, "3ef98c4e29cf")), norm(spent_notice(1398, "141a5bb53467")))
        output = json.loads(norm(spent_notice(1399, "3ef98c4e29cf")))["output"]
        self.assertIn("/⟦EVALPROJECT_1⟧-infra/pull/⟦PULL_1⟧, which is closed. That proposal's last revision, ⟦COMMIT_1⟧,",
                      output)

    def test_the_deleted_or_held_branch_revision(self):
        deleted = "Deleted the spent branch at {}; the name is free."
        self.assertEqual(norm(spent_notice(1385, "2d5fee9a5002", deleted.format("2d5fee9a5002"))),
                         norm(spent_notice(1387, "4ce9be6a80ee", deleted.format("4ce9be6a80ee"))))
        self.assertEqual(norm("The repository held the branch at 2d5fee9a5002, and deleting it did not complete"),
                         "The repository held the branch at ⟦COMMIT_1⟧, and deleting it did not complete")
        self.assertEqual(norm("The repository still holds the branch at 2d5fee9a5002, so"),
                         "The repository still holds the branch at ⟦COMMIT_1⟧, so")

    def test_a_gitlab_proposal(self):
        def gitlab(number):
            return spent_notice(number, "3ef98c4e29cf").replace(
                f"github.com/gke-agentic/kube-agents-evals-22-infra/pull/{number}",
                f"gitlab.com/grp/sub/kube-agents-evals-22-infra/-/merge_requests/{number}")
        self.assertIn("/-/merge_requests/⟦PULL_1⟧, which is closed", json.loads(norm(gitlab(12)))["output"])
        self.assertEqual(norm(gitlab(12)), norm(gitlab(31)))
        self.assertEqual(normalizer.normalize_request(request(gitlab(12)), NOW).mapping.proposal_numbers, {"12"})
        self.assertEqual(norm("https://gitlab.com/grp/x/-/merge_requests/12"), "https://gitlab.com/grp/x/-/merge_requests/12")

    def test_a_proposal_number_only_a_recent_work_digest_holds_counts_against_an_answer(self):
        # The digest is dropped from the key; its unrestorable values still count (merge_unrestorable).
        card = ("card t_bbbbbbbb\n\n## Recent work by @platform\n- t_deadbeef — 'platform-agent/b' was the source of "
                "https://github.com/gke-agentic/x/pull/1399, which is closed.")
        walker = normalizer.Normalizer(NOW, False)
        walker.text(card)
        self.assertTrue(walker.mapping.answer_repeats_bare_number("vcs.py proposal view 1399"))
        self.assertFalse(walker.mapping.answer_repeats_bare_number("vcs.py proposal view 1400"))
        self.assertEqual(walker.mapping.counts, {"TASK": 1}, "nothing in the digest is keyed")

    def test_the_proposals_state_still_counts(self):
        self.assertNotEqual(norm(spent_notice(1399, "3ef98c4e29cf")),
                            norm(spent_notice(1399, "3ef98c4e29cf").replace("which is closed", "which is merged")))

    def test_numbers_and_hex_outside_the_notice_stay(self):
        for raw in ("https://github.com/gke-agentic/x/pull/1399", "merge PR #1399", "number: 1399",
                    "revision 3ef98c4e29cf", "busybox@sha256:3ef98c4e29cf0a1b", "last revision, 1.35.8, is",
                    "was the source of https://github.com/gke-agentic/x/pull/1399 (closed)"):
            with self.subTest(raw=raw):
                self.assertEqual(norm(raw), raw)
        # In the same request: the notice's number is bound, the same number elsewhere stays literal.
        mixed = normalizer.Normalizer(NOW, False)
        mixed.text(spent_notice(1399, "3ef98c4e29cf"))
        self.assertEqual(mixed.text("see https://github.com/gke-agentic/x/pull/1399"),
                         "see https://github.com/gke-agentic/x/pull/1399")

    def test_an_answer_holding_the_number_is_not_saved_and_it_is_never_put_back(self):
        mapping = normalizer.normalize_request(request(spent_notice(175, "3ef98c4e29cf")), NOW).mapping
        for answer in ("vcs.py proposal view 175 --repo x", "closed [PR #175](https://github.com/x/y/pull/175)",
                       "175 MiB"):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.answer_repeats_bare_number(answer))
                self.assertEqual(mapping.apply_to_answer(answer), answer, "a proposal number is never swapped in")
        for answer in ("1750m CPU", "PR #176", "2175 restarts"):
            with self.subTest(answer=answer):
                self.assertFalse(mapping.answer_repeats_bare_number(answer))
        self.assertEqual(mapping.proposal_numbers, {"175"})

    def test_the_revision_is_served_with_this_runs_and_a_shortened_one_is_not_saved(self):
        recorded = normalizer.normalize_request(request(spent_notice(1399, "3ef98c4e29cf")), NOW).mapping
        replayed = normalizer.normalize_request(request(spent_notice(1398, "141a5bb53467")), NOW).mapping
        stored = recorded.apply_to_answer("git show 3ef98c4e29cf")
        self.assertEqual(stored, "git show ⟦COMMIT_1⟧")
        self.assertEqual(replayed.restore(stored), ("git show 141a5bb53467", []))
        self.assertTrue(recorded.identifier_left_literal(recorded.apply_to_answer("git show 3ef98c4")))
        self.assertFalse(recorded.answer_repeats_bare_number("git show 3ef98c4e29cf"))


FLEET_REPO = "gke-agentic/kube-agents-evals-9-infra"


def audit_start(*probes, listings=2, after='{"issue": null, "mode": "content"}', repo=FLEET_REPO):
    """audit_report.py `start` output: the label listings, then one read per ledger the report store names."""
    lines = [f"[2026-12-03 02:56:49] [FLEET-AUDIT] forge issue-list {repo}"] * listings
    lines += [f"[2026-12-03 02:56:5{i}] [FLEET-AUDIT] forge issue-view {repo} #{n}" for i, n in enumerate(probes)]
    return json.dumps({"output": "\n".join(lines + [after]), "exit_code": 0, "error": None})


class LedgerProbeTest(unittest.TestCase):
    def test_the_probed_ledgers_key_alike_whatever_their_numbers_and_count(self):
        self.assertEqual(norm(audit_start(2181, 2178)), norm(audit_start(2190)))
        self.assertEqual(norm(audit_start(2181, 2178)), norm(audit_start()))
        self.assertNotIn("issue-view", json.loads(norm(audit_start(2181)))["output"])

    def test_what_the_probes_found_still_counts(self):
        found = audit_start(2181, after="[2026-12-03 02:56:51] [FLEET-AUDIT] WARNING: the label listing for "
                            "audit:compliance-audit left out #2181\n" + '{"issue": 2181}')
        self.assertNotEqual(norm(found), norm(audit_start(2181)))
        self.assertNotEqual(norm(found), norm(found.replace("2181", "2190")))
        unread = audit_start(2181, after=f"[2026-12-03 02:56:51] [FLEET-AUDIT] FAILED: forge issue-view {FLEET_REPO} "
                             "[unavailable]: refused\n" + '{"issue": null}')
        self.assertNotEqual(norm(unread), norm(audit_start(2181)))

    def test_other_issue_view_lines_stay(self):
        for raw in (f"[2026-12-03 02:56:49] [FLEET-AUDIT] forge issue-create {FLEET_REPO}\n"
                    f"[2026-12-03 02:56:50] [FLEET-AUDIT] forge issue-view {FLEET_REPO} #2181",
                    f"[FLEET-AUDIT] forge issue-list {FLEET_REPO}\n[FLEET-AUDIT] forge issue-view other/repo #2181",
                    f"forge issue-list {FLEET_REPO}\nforge issue-view {FLEET_REPO} #2181",
                    f"[FLEET-AUDIT] forge issue-list {FLEET_REPO}\n[FLEET-AUDIT] forge issue-view {FLEET_REPO} #2181 extra",
                    f"[FLEET-AUDIT] forge issue-list {FLEET_REPO} --state closed\n"
                    f"[FLEET-AUDIT] forge issue-view {FLEET_REPO} #2181"):
            with self.subTest(raw=raw):
                self.assertIn("#2181", norm(raw))
        mixed = norm(f"[FLEET-AUDIT] forge issue-list {FLEET_REPO}\n[FLEET-AUDIT] forge issue-view {FLEET_REPO} #2181\n"
                     f"[FLEET-AUDIT] forge label-ensure {FLEET_REPO}\n[FLEET-AUDIT] forge issue-view {FLEET_REPO} #2178")
        self.assertNotIn("#2181", mixed)
        self.assertIn("#2178", mixed, "only the run straight after the listing goes")

    def test_an_answer_naming_a_dropped_ledger_is_not_saved(self):
        mapping = normalizer.normalize_request(request(audit_start(2181, 2178)), NOW).mapping
        self.assertEqual(mapping.dropped_ledger_numbers, {"2181", "2178"})
        for answer in ("the store named #2181", "vcs.py issue view 2178", "https://github.com/x/y/issues/2181"):
            with self.subTest(answer=answer):
                self.assertTrue(mapping.answer_repeats_bare_number(answer))
                self.assertEqual(mapping.apply_to_answer(answer), answer, "a ledger number is never swapped in")
        for answer in ("#21810", "12181 bytes", "no open ledger"):
            with self.subTest(answer=answer):
                self.assertFalse(mapping.answer_repeats_bare_number(answer))

    def test_a_number_the_rest_of_the_output_keys_stays_allowed(self):
        found = audit_start(2181, 2178, after="[FLEET-AUDIT] WARNING: the label listing left out #2178\n"
                            '{"issue": 2178}')
        mapping = normalizer.normalize_request(request(found), NOW).mapping
        self.assertEqual(mapping.dropped_ledger_numbers, {"2181"})
        self.assertFalse(mapping.answer_repeats_bare_number("updated ledger #2178"))
        bytes_only = normalizer.normalize_request(request(audit_start(2181, after='{"bundleBytes": 2181}')), NOW).mapping
        self.assertEqual(bytes_only.dropped_ledger_numbers, {"2181"}, "only a ledger-shaped mention keys the number")


def preflight_and_stamp(stamp):
    """`gitops_preflight.py --list && date -u +%Y%m%d%H%M%S`'s terminal result: the stamp a branch name gets."""
    return json.dumps({"output": f"MANAGED: gke-agentic/x-infra\nCONTEXT: none\n{stamp}", "exit_code": 0, "error": None})


def stamp_at(when):
    return datetime.fromtimestamp(when, timezone.utc).strftime("%Y%m%d%H%M%S")


class CompactStampTest(unittest.TestCase):
    RECORDED = stamp_at(NOW - 30)
    LATER = NOW + 3 * 86400
    REPLAYED = stamp_at(LATER - 20 * 60)

    def test_this_runs_stamp_keys_alike_on_another_day(self):
        self.assertEqual(fp(request(preflight_and_stamp(self.RECORDED))),
                         fp(request(preflight_and_stamp(self.REPLAYED)), now=self.LATER))
        self.assertIn("CONTEXT: none\\n⟦STAMP_1⟧", norm(preflight_and_stamp(self.RECORDED)))

    def test_after_an_escaped_newline_and_before_a_full_stop(self):
        self.assertEqual(norm("CONTEXT: none\\n%s\\\"}" % self.RECORDED), "CONTEXT: none\\n⟦STAMP_1⟧\\\"}")
        self.assertEqual(norm("on branch platform-agent/eval-spent-%s." % self.RECORDED),
                         "on branch platform-agent/eval-spent-⟦STAMP_1⟧.")

    def test_equal_stamps_share_a_placeholder_and_distinct_ones_stay_distinct(self):
        other = stamp_at(NOW - 90)
        self.assertEqual(norm(f"eval-spent-{self.RECORDED} eval-spent-{self.RECORDED} eval-spent-{other}"),
                         "eval-spent-⟦STAMP_1⟧ eval-spent-⟦STAMP_1⟧ eval-spent-⟦STAMP_2⟧")
        self.assertNotEqual(fp(request(f"{self.RECORDED} {self.RECORDED}")), fp(request(f"{self.RECORDED} {other}")))

    def test_the_answer_is_served_with_this_runs_stamp(self):
        recorded = normalizer.normalize_request(request(preflight_and_stamp(self.RECORDED)), NOW).mapping
        replayed = normalizer.normalize_request(request(preflight_and_stamp(self.REPLAYED)), self.LATER).mapping
        call = json.dumps({"command": f"vcs.py clone --branch platform-agent/eval-spent-{self.RECORDED}"})
        stored = recorded.apply_to_answer(call)
        self.assertIn("eval-spent-⟦STAMP_1⟧", stored)
        self.assertFalse(recorded.identifier_left_literal(stored))
        self.assertFalse(recorded.has_identifier(stored))
        self.assertEqual(replayed.restore(stored),
                         (json.dumps({"command": f"vcs.py clone --branch platform-agent/eval-spent-{self.REPLAYED}"}), []))

    def test_the_served_answer_keys_alike_in_the_next_requests_history(self):
        def body(stamp):
            return {"model": "m", "messages": [{"role": "user", "content": preflight_and_stamp(stamp)},
                                               {"role": "assistant", "content": f"Using eval-spent-{stamp}"}]}
        self.assertEqual(fp(body(self.RECORDED)), fp(body(self.REPLAYED), now=self.LATER))

    def test_an_answer_shortening_or_inventing_a_stamp_is_not_saved(self):
        mapping = normalizer.normalize_request(request(preflight_and_stamp(self.RECORDED)), NOW).mapping
        self.assertTrue(mapping.identifier_left_literal(mapping.apply_to_answer("eval-spent-" + self.RECORDED[:12])))
        self.assertTrue(mapping.has_identifier(mapping.apply_to_answer("eval-spent-" + stamp_at(NOW - 5))))
        # The placeholder hides the stamp's day, so restating it in another shape is not saved either.
        self.assertTrue(mapping.answer_repeats_date(mapping.apply_to_answer("created 2026-11-03")))
        self.assertTrue(mapping.answer_repeats_date("findings for November 3"))
        self.assertFalse(mapping.answer_repeats_date("created 2026-11-04"))

    def test_clock_drift_allowance_after_the_request(self):
        self.assertIn("⟦STAMP_1⟧", norm(stamp_at(NOW + 5)))
        self.assertEqual(norm(stamp_at(NOW + 15)), stamp_at(NOW + 15))

    def test_stamps_outside_the_hour_before_the_request_stay(self):
        old = stamp_at(NOW - 61 * 60)
        for raw in (old, stamp_at(NOW + 5 * 60), "20261131115500", "20261103245500", "2026110311550",
                    "202611031155001", "v" + self.RECORDED, self.RECORDED + "Z", self.RECORDED + ".500+0200",
                    self.RECORDED + "-0500", "abc%sdef" % self.RECORDED, "1." + self.RECORDED,
                    "20261103_115500_791a68", ":" + self.RECORDED, self.RECORDED + ":00", "+" + self.RECORDED,
                    self.RECORDED + "+0200"):
            with self.subTest(raw=raw):
                self.assertNotIn("STAMP", norm(raw))
        # An old stamp the key kept literal may be repeated by an answer: the key holds it.
        mapping = normalizer.normalize_request(request(f"migration {old}"), NOW).mapping
        self.assertFalse(mapping.has_identifier(mapping.apply_to_answer(f"rolled back {old}")))
        self.assertNotEqual(fp(request(f"migration {old}")), fp(request(f"migration {stamp_at(NOW - 62 * 60)}")))


class NestedJsonTest(unittest.TestCase):
    def test_tool_result_json_is_normalized_inside(self):
        content = json.dumps({"output": "pod web-7d4b9c8f6d-x2k9p age: 5m", "exit_code": 0, "pid": 4821})
        self.assertEqual(
            json.loads(norm(content)), {"exit_code": 0, "output": "pod web-⟦PODHASH_1⟧-⟦POD_1⟧ age: ⟦AGEms5_1⟧", "pid": "⟦NUM_1⟧"}
        )


class FingerprintTest(unittest.TestCase):
    def test_runs_differing_only_in_identifiers_match(self):
        a = request("work kanban task t_11111111 on pod web-7d4b9c8f6d-x2k9p")
        b = request("work kanban task t_22222222 on pod web-5f6c7d8b9c-q8rtz")
        self.assertEqual(fp(a), fp(b))

    def test_delivery_and_caller_fields_are_dropped(self):
        a = request("hi")
        b = request("hi", stream=True, user="someone", metadata={"x": 1})
        self.assertEqual(fp(a), fp(b))

    def test_settings_are_in_the_key(self):
        base = fp(request("hi"))
        for extra in ({"temperature": 0.5}, {"max_tokens": 10}, {"tool_choice": "none"}, {"reasoning_effort": "low"},
                      {"tools": [{"type": "function", "function": {"name": "x"}}]}):
            self.assertNotEqual(fp(request("hi", **extra)), base, extra)
        self.assertNotEqual(fp(request("hi", model="other")), base)

    def test_litellm_setup_and_normalizer_version_are_in_the_key(self):
        body = request("hi")
        base = fp(body)
        self.assertNotEqual(fp(body, context=normalizer.KeyContext("other", "litellm:1")), base)
        self.assertNotEqual(fp(body, context=normalizer.KeyContext("sum", "litellm:2")), base)
        self.assertNotEqual(fp(body, context=normalizer.KeyContext("sum", "litellm:1", "v2")), base)

    def test_normalizer_version_is_a_hash_of_the_source(self):
        import hashlib
        from pathlib import Path

        source = Path(normalizer.__file__).read_bytes()
        self.assertEqual(
            normalizer.NORMALIZER_VERSION,
            hashlib.sha256(source).hexdigest()[: normalizer.NORMALIZER_VERSION_HEX_CHARS],
        )

    def test_message_hashes_of_a_shared_prefix_are_equal(self):
        short = normalizer.normalize_request(request("task t_11111111", "pod web-7d4b9c8f6d-x2k9p"), NOW)
        long = normalizer.normalize_request(
            request("task t_22222222", "pod web-5f6c7d8b9c-q8rtz", "t_33333333 and t_22222222"), NOW
        )
        self.assertEqual(short.message_hashes, long.message_hashes[:2])

    def test_lone_surrogate_hashes(self):
        self.assertEqual(len(fp(request("half an emoji \ud83d"))), 64)

    def test_a_tool_result_change_changes_the_key(self):
        self.assertNotEqual(fp(request("READY 0/1 CrashLoopBackOff")), fp(request("READY 1/1 Running")))


class AnswerMappingTest(unittest.TestCase):
    def test_answer_swaps_whole_tokens_but_never_bare_numbers(self):
        normalized = normalizer.normalize_request(request("task t_11111111 pid 9921"), NOW)
        mapping = normalized.mapping
        self.assertEqual(mapping.apply_to_answer("kanban_show(t_11111111) row 9921"), "kanban_show(⟦TASK_1⟧) row 9921")
        self.assertEqual(mapping.apply_to_answer("xt_11111111"), "xt_11111111")
        self.assertTrue(mapping.answer_repeats_bare_number("kill 9921"))
        self.assertFalse(mapping.answer_repeats_bare_number("kill 99210"))

    def test_answer_swaps_a_pod_or_node_tail_after_its_dash(self):
        mapping = normalizer.normalize_request(
            request("pod web-7d4b9c8f6d-x2k9p on gke-seeded-a-default-pool-1a2b3c4d-wxyz"), NOW).mapping
        self.assertEqual(mapping.apply_to_answer("describe web-7d4b9c8f6d-x2k9p"), "describe web-⟦PODHASH_1⟧-⟦POD_1⟧")
        self.assertEqual(mapping.apply_to_answer("drain gke-seeded-a-default-pool-1a2b3c4d-wxyz"),
                         "drain gke-seeded-a-default-pool-⟦NODE_1⟧")
        self.assertEqual(mapping.apply_to_answer("x7d4b9c8f6d-x2k9p"), "x7d4b9c8f6d-x2k9p")

    def test_answer_names_and_restores_this_installs_gke_hashes(self):
        recorded = normalizer.normalize_request(request(
            "gke-seeded-a-idle-pool-fbf17745-grp gke-seeded-a-pods-98e91f16 gk3-h-nap-ecqiyonn-78409909-vhhm"), NOW).mapping
        answer = recorded.apply_to_answer(
            "resize gke-seeded-a-idle-pool-fbf17745-grp in gke-seeded-a-pods-98e91f16; drain gk3-h-nap-ecqiyonn-78409909-vhhm")
        self.assertEqual(answer, "resize gke-seeded-a-idle-pool-⟦MIG_1⟧-grp in gke-seeded-a-pods-⟦PODRANGE_1⟧; "
                                 "drain gk3-h-nap-⟦NAP_1⟧-⟦NODE_1⟧")
        self.assertFalse(recorded.identifier_left_literal(answer))
        # No pattern finds a group's hash without `-grp`; the whole-token swap does after its dash (SUFFIX_CLASSES).
        self.assertEqual(recorded.apply_to_answer("template gke-seeded-a-idle-pool-fbf17745"),
                         "template gke-seeded-a-idle-pool-⟦MIG_1⟧")
        self.assertEqual(recorded.apply_to_answer("range pods-98e91f16, label pool_ecqiyonn"),
                         "range pods-⟦PODRANGE_1⟧, label pool_⟦NAP_1⟧")
        # A bare hash the answer repeats still counts as left literal.
        self.assertTrue(recorded.identifier_left_literal("group fbf17745"))
        current = normalizer.normalize_request(request(
            "gke-seeded-a-idle-pool-67582b84-grp gke-seeded-a-pods-a82bf1d1 gk3-h-nap-clb9504h-20c9515c-bcwb"), NOW).mapping
        restored, missing = current.restore(answer)
        self.assertEqual(restored, "resize gke-seeded-a-idle-pool-67582b84-grp in gke-seeded-a-pods-a82bf1d1; "
                                   "drain gk3-h-nap-clb9504h-20c9515c-bcwb")
        self.assertEqual(missing, [])

    def test_answer_swaps_and_restores_a_kubelet_pod_namespace_form(self):
        recorded = normalizer.normalize_request(request("pod web-7d4b9c8f6d-x2k9p is crashlooping"), NOW).mapping
        stored = recorded.apply_to_answer("Back-off in pod web-7d4b9c8f6d-x2k9p_shop(x)")
        self.assertEqual(stored, "Back-off in pod web-⟦PODHASH_1⟧-⟦POD_1⟧_shop(x)")
        self.assertFalse(recorded.identifier_left_literal(stored))
        replay = normalizer.normalize_request(request("pod web-5c65f5fdf7-jz8qt is crashlooping"), NOW).mapping
        self.assertEqual(replay.restore(stored), ("Back-off in pod web-5c65f5fdf7-jz8qt_shop(x)", []))

    def test_restore_puts_this_requests_values_back(self):
        mapping = normalizer.normalize_request(request("task t_11111111 pod web-7d4b9c8f6d-x2k9p age: 5m"), NOW).mapping
        self.assertEqual(mapping.to_value["⟦TASK_1⟧"], "t_11111111")
        restored, missing = mapping.restore("kanban_show(⟦TASK_1⟧) on web-⟦PODHASH_1⟧-⟦POD_1⟧")
        self.assertEqual(restored, "kanban_show(t_11111111) on web-7d4b9c8f6d-x2k9p")
        self.assertEqual(missing, [])
        # An age is never put back: this run's would be another reading of the clock.
        _, missing = mapping.restore("⟦AGEm_1⟧ old")
        self.assertEqual(missing, ["⟦AGEm_1⟧"])
        _, missing = mapping.restore("and ⟦TASK_2⟧")
        self.assertEqual(missing, ["⟦TASK_2⟧"])

    def test_an_age_is_never_swapped_into_an_answer_and_repeating_one_counts(self):
        mapping = normalizer.normalize_request(request("pod web-7d4b9c8f6d-x2k9p AGE: 5m"), NOW).mapping
        self.assertEqual(mapping.apply_to_answer("kubectl logs --since 5m"), "kubectl logs --since 5m")
        self.assertTrue(mapping.answer_repeats_age("kubectl logs --since 5m"))
        for answer in ("cpu 25m", "requests 5mi", "x5m"):
            self.assertFalse(mapping.answer_repeats_age(answer), answer)

    def test_repeated_number_uses_token_boundaries(self):
        mapping = normalizer.normalize_request(request("resourceVersion: 4821"), NOW).mapping
        for answer in ("upgrade to 4821.31", "use model-4821-pro", "pool node-pool-4821", "api v4821", "--offset=-4821"):
            self.assertFalse(mapping.answer_repeats_bare_number(answer), answer)
        for answer in ("kill 4821", "resourceVersion is 4821."):
            self.assertTrue(mapping.answer_repeats_bare_number(answer), answer)

    def test_short_keyed_numbers_never_mark_an_answer(self):
        # generation: 1 stays literal, so an answer full of 1s is still storable.
        mapping = normalizer.normalize_request(request("generation: 1\nobservedGeneration: 1\nreplicas: 3"), NOW).mapping
        for answer in ("kubectl get deploy -o yaml 2>&1", "revision 1", "2/2 ready", "kill 1", "replicas 3"):
            self.assertFalse(mapping.answer_repeats_bare_number(answer), answer)
        for answer in ("generation=1", "observedGeneration: 1", "the generation is 1"):
            self.assertTrue(mapping.answer_repeats_bare_number(answer), answer)


    def test_an_answer_repeating_a_comment_id_is_refused(self):
        # A row id is never swapped into an answer, so one repeating it is not
        # stored: replayed, it would name the recording's comment.
        tool = {"role": "tool", "tool_call_id": "call_1",
                "content": json.dumps({"ok": True, "task_id": "t_11111111", "comment_id": 41})}
        mapping = normalizer.normalize_request({"model": "m", "messages": [tool]}, NOW).mapping
        self.assertEqual(mapping.apply_to_answer("posted comment 41"), "posted comment 41")
        for answer in ("posted comment 41 on the card", "comment #41", '{"comment_id": 41}', "comment_id is 41",
                       "Comment 41 has been posted", "Comment #41:", "COMMENT 41"):
            self.assertTrue(mapping.answer_repeats_bare_number(answer), answer)
        for answer in ("41 pods are pending", "comments 41", "port 41", "comment_id 410", "commented 41 times"):
            self.assertFalse(mapping.answer_repeats_bare_number(answer), answer)

    def test_the_word_comment_counts_only_against_a_comment_id(self):
        # "comment" is an ordinary word: an answer putting another key's swapped
        # number after it (a generation, a row id) is still stored.
        tool = {"role": "tool", "tool_call_id": "call_1",
                "content": json.dumps({"metadata": {"generation": 2, "id": 7}, "status": {"observedGeneration": 2}})}
        mapping = normalizer.normalize_request({"model": "m", "messages": [tool]}, NOW).mapping
        for answer in ("I left a comment: 2 pods are pending", "Here is the comment:\n\n2. Root cause",
                       "comment (7)", "kubectl annotate deploy/web comment=2"):
            self.assertFalse(mapping.answer_repeats_bare_number(answer), answer)
        self.assertTrue(mapping.answer_repeats_bare_number("generation: 2"))
        # The same word does count once a comment id was swapped, in text as in JSON.
        text = {"role": "tool", "tool_call_id": "call_2", "content": "posted, comment_id: 2"}
        mapping = normalizer.normalize_request({"model": "m", "messages": [text]}, NOW).mapping
        self.assertTrue(mapping.answer_repeats_bare_number("I left a comment: 2 pods are pending"))

class HistorySwapTest(unittest.TestCase):
    """An answer comes back in the next request's history keyed as apply_to_answer stored it."""

    OP_RECORDED = "1793806478493-11b21f18-4eef-47ea-8ce1-fbd3c40047b3"
    OP_REPLAYED = "1792900340178-5482a62f-d7e3-4c54-bb09-236983a9dfb7"

    @staticmethod
    def turn(shown, said):
        return {"model": "m", "messages": [{"role": "user", "content": "go"},
                                           {"role": "tool", "tool_call_id": "call_1", "content": shown},
                                           {"role": "assistant", "content": said}]}

    def assert_keys_alike(self, shown, said, recorded, replayed, expected):
        a = normalizer.normalize_request(self.turn(shown.format(*recorded), said.format(*recorded)), NOW)
        b = normalizer.normalize_request(self.turn(shown.format(*replayed), said.format(*replayed)), NOW)
        self.assertEqual(a.messages[2]["content"], expected)
        self.assertEqual(a.messages, b.messages)
        self.assertEqual(fp(self.turn(shown.format(*recorded), said.format(*recorded))),
                         fp(self.turn(shown.format(*replayed), said.format(*replayed))))
        # The history keys the answer as record mode stored it.
        asked = dict(self.turn(shown.format(*recorded), ""), messages=self.turn(shown.format(*recorded), "")["messages"][:2])
        self.assertEqual(normalizer.normalize_request(asked, NOW).mapping.apply_to_answer(said.format(*recorded)), expected)

    def test_a_bare_commit_in_history_keys_the_same_across_runs(self):
        self.assert_keys_alike("cloned acme/app@{}", "git -C app checkout {}", ("c99b1ab",), ("4f1e414",),
                               "git -C app checkout ⟦COMMIT_1⟧")

    def test_a_commit_equal_to_a_bound_uuids_segment_never_splits_it(self):
        # apply_to_answer's order: the bound uuid is looked up before the
        # bare-commit swap, so the commit equal to its first segment stays inside it.
        self.assert_keys_alike("cloned acme/app@{0} uid {1}", "uid {1}",
                               ("11b21f18", "11b21f18-4eef-47ea-8ce1-fbd3c40047b3"),
                               ("5482a62f", "5482a62f-d7e3-4c54-bb09-236983a9dfb7"),
                               "uid ⟦UID_1⟧")

    def test_a_bound_suffix_token_outside_its_pattern_keys_the_same(self):
        self.assert_keys_alike("cloned into /opt/data/scratch/declared-intent-{}; newest operation-{}",
                               "mv clone-{} old_{}", ("j77z8q6q", self.OP_RECORDED), ("a2_elobt", self.OP_REPLAYED),
                               "mv clone-⟦TMPNAME_1⟧ old_⟦GKEOP_1⟧")

    def test_the_answer_slot_check_agrees(self):
        asked = {"model": "m", "messages": self.turn("cloned acme/app@{}", "")["messages"][:2]}
        identities = set()
        for sha in ("c99b1ab", "4f1e414"):
            body = json.loads(json.dumps(asked).replace("{}", sha))
            identities.add(normalizer.answer_in_context(body, {"role": "assistant", "content": f"checkout {sha}"}, NOW))
        self.assertEqual(len(identities), 1)

    def test_lookalikes_stay_literal(self):
        full = "c99b1ab1fee80c1d2e3f40516273849a5b6c7d8e"
        for shown, said in (
            # Another commit, a longer and a shorter run, a run inside a word, and too short to be a commit.
            ("cloned acme/app@c99b1ab", "checkout c99b1ac c99b1ab0 xc99b1ab c99b1a deadbeef1"),
            # An abbreviation of a bound commit: no exact run, as apply_to_answer reads it.
            (f"cloned acme/app@{full}", "checkout c99b1ab"),
            # A bound tail inside a longer word.
            ("cloned into declared-intent-j77z8q6q", "rm xj77z8q6q j77z8q6qx"),
        ):
            with self.subTest(said=said):
                n = normalizer.normalize_request(self.turn(shown, said), NOW)
                self.assertEqual(n.messages[2]["content"], said)
        # Only an assistant message, and only with values bound before it.
        n = normalizer.normalize_request({"model": "m", "messages": [
            {"role": "assistant", "content": "checkout c99b1ab"},
            {"role": "tool", "tool_call_id": "call_1", "content": "cloned acme/app@c99b1ab; at c99b1ab"},
        ]}, NOW)
        self.assertEqual(n.messages[0]["content"], "checkout c99b1ab")
        self.assertEqual(n.messages[1]["content"], "cloned acme/app@⟦COMMIT_1⟧; at c99b1ab")

    def test_a_request_without_such_a_repeat_keys_as_before(self):
        n = normalizer.normalize_request({"model": "m", "messages": [
            {"role": "user", "content": "work t_11111111 on web-7d4b9c8f6d-x2k9p"},
            {"role": "tool", "tool_call_id": "call_1", "content": "cloned acme/app@c99b1ab pid 4821 at 10.1.2.3"},
            {"role": "assistant", "content": "web-7d4b9c8f6d-x2k9p restarted 5m ago, pid 4822, see acme/app@c99b1ab",
             "tool_calls": [{"id": "call_2", "type": "function", "function": {
                 "name": "terminal", "arguments": json.dumps({"command": "kubectl get pod web-5f6c7d8b9c-m8n7q"})}}]},
        ]}, NOW)
        self.assertEqual(n.messages[2], {
            "content": "web-⟦PODHASH_1⟧-⟦POD_1⟧ restarted ⟦AGEms5_1⟧ ago, pid ⟦NUM_2⟧, see acme/app@⟦COMMIT_1⟧", "role": "assistant",
            "tool_calls": [{"function": {"arguments": json.dumps({"command": "kubectl get pod web-⟦PODHASH_2⟧-⟦POD_2⟧"}, ensure_ascii=False),
                                         "name": "terminal"}, "id": "⟦OPAQUE_2⟧", "type": "function"}]})
        self.assertEqual(n.mapping.counts, {"TASK": 1, "PODHASH": 2, "POD": 2, "COMMIT": 1, "NUM": 2, "OPAQUE": 2, "IP": 1, "AGEms5": 1})


if __name__ == "__main__":
    unittest.main()
