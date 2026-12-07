"""Mutation guard for the normalizer's cache key: meaning-changing edits must miss, per-run changes must match.

Each case in MUTATIONS takes a synthetic request (FIXTURES, modelled on the
shapes agents read: `kubectl get pods -o wide`, `kubectl describe`, Deployment
YAML, `gcloud container node-pools describe`, git and forge output), applies an
edit to every string in it, and keys both requests with `normalize_request`.

- `MUST_MISS`: the edit changes what the request says (a status, a count, which
  pod sits on which node, whether two values are the same). Both the full key
  (`fingerprint`) and the slot key (`answer_slots`) must differ, or replay could
  serve an answer the model might not give to the edited request.
- `MAY_MATCH`: the edit is one runs make without changing meaning (a random pod
  suffix, a new pod IP, two names swapped). Both keys must stay equal, which is
  what replay saves, and the case's recorded answer, stored with the base
  request's mapping and restored with the edited one's, must come back with the
  edited request's values.

A case named in KNOWN_GAPS is a meaning-changing edit the normalizer does not
yet tell apart; it runs as `unittest.expectedFailure`, so the suite passes
while the gap is open and fails ("unexpected success") the moment a fix closes
it, until the fix removes its entry.

Adding a normalizer rule? Add a MUST_MISS case for the meaning the rule must
keep and a MAY_MATCH case for the per-run variation it exists to absorb. The
fixtures are synthetic: never paste a run's request, names or output here
(.agents/rules/public_surfaces.md).
"""

import calendar
import json
import re
import unittest
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

import normalizer
import replay_cache

NOW = calendar.timegm(datetime(2026, 12, 7, 7, 0, 0).timetuple())
CONTEXT = normalizer.KeyContext("checksum", "litellm:test")

MUST_MISS = "must_miss"
MAY_MATCH = "may_match"

# Case name -> the branch or pull request that closes it. Remove the entry in the fix.
KNOWN_GAPS = {
    "pod_name_hash_leaves_its_replicaset": "fix/replay-norm-pod-template-hash",
    "running_pod_from_a_non_current_replicaset": "fix/replay-norm-pod-template-hash",
    "short_and_full_sha_name_different_commits": "fix/replay-norm-commit-prefix",
    "pending_pod_fresh_vs_stuck": "fix/replay-norm-age-buckets",
    "last_backoff_recent_vs_long_ago": "fix/replay-norm-age-buckets",
    "loopback_probe_becomes_any_address": "fix/replay-norm-special-ips",
    # Open, no fix in flight (#5216).
    "node_leaves_its_pools_instance_group": "open",
    "available_before_progressing": "open",
}

COLUMN_GAP = "   "


def table(*rows: Tuple[str, ...]) -> str:
    """Rows padded as kubectl pads them: each column as wide as its widest cell, then three spaces."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        COLUMN_GAP.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows
    )


PODS_WIDE = table(
    ("NAME", "READY", "STATUS", "RESTARTS", "AGE", "IP", "NODE", "NOMINATED NODE", "READINESS GATES"),
    ("web-7d4b9c8f6d-x2k9p", "1/1", "Running", "0", "40d", "10.32.1.12",
     "gke-demo-a-default-pool-1a2b3c4d-wxyz", "<none>", "<none>"),
    ("web-7d4b9c8f6d-q7mzt", "1/1", "Running", "0", "40d", "10.32.2.9",
     "gke-demo-a-default-pool-1a2b3c4d-p0qr", "<none>", "<none>"),
    ("web-7d4b9c8f6d-b8n4r", "0/1", "Pending", "0", "78m", "<none>", "<none>", "<none>", "<none>"),
)

DEPLOYMENT_DESCRIBE = """Name:                   web
Namespace:              shop
Replicas:               3 desired | 3 updated | 3 total | 2 available | 1 unavailable
StrategyType:           RollingUpdate
NewReplicaSet:          web-7d4b9c8f6d (3/3 replicas created)
Events:                 <none>"""

POD_DESCRIBE = """Name:             web-7d4b9c8f6d-x2k9p
Namespace:        shop
Node:             gke-demo-a-default-pool-1a2b3c4d-wxyz/10.128.0.74
Labels:           app=web
                  pod-template-hash=7d4b9c8f6d
Status:           Running
IP:               10.32.1.12
Controlled By:    ReplicaSet/web-7d4b9c8f6d
Containers:
  api:
    Container ID:   containerd://0f3235559e42d37de97cc567f3969b7782ff26b0ae2fc5940a1b2c3d4e5f6a7b
    State:          Running
    Last State:     Terminated
      Reason:       OOMKilled
      Container ID: containerd://e0be2bf3ca19dc1d05317c0854bd126504fc02f7d2b2cb359c8d7e6f5a4b3c2d
    Restart Count:  25
    Liveness:       http-get http://127.0.0.1:8080/healthz delay=10s timeout=1s
Events:
""" + table(
    ("  Type", "Reason", "Age", "From", "Message"),
    ("  ----", "------", "----", "----", "-------"),
    ("  Warning", "BackOff", "4m50s", "kubelet", "Back-off restarting failed container api"),
)

DEPLOYMENT_YAML = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: shop
  generation: 3
spec:
  replicas: 5
  revisionHistoryLimit: 10
status:
  observedGeneration: 3
  conditions:
  - type: Available
    status: "True"
    lastTransitionTime: "2026-12-07T04:42:21Z"
  - type: Progressing
    status: "True"
    lastTransitionTime: "2026-12-07T04:40:02Z\""""

NODE_POOL = json.dumps({
    "name": "default-pool",
    "autoscaling": {"enabled": True, "minNodeCount": 1, "maxNodeCount": 1},
    "instanceGroupUrls": [
        "https://www.googleapis.com/compute/v1/projects/demo-project/zones/us-central1-a/"
        "instanceGroupManagers/gke-demo-a-default-pool-1a2b3c4d-grp"
    ],
}, indent=2) + "\n" + table(
    ("NAME", "STATUS", "ROLES", "AGE", "VERSION"),
    ("gke-demo-a-default-pool-1a2b3c4d-wxyz", "Ready", "<none>", "138m", "v1.31.4-gke.1000"),
)

POD_SUBNET = """Pod IP range: 10.32.0.0/14
web-7d4b9c8f6d-x2k9p  IP 10.32.1.12  node gke-demo-a-default-pool-1a2b3c4d-wxyz"""

DEPLOY_LOG = """deployed acme/app@c4d5e6f (https://github.com/acme/app/commit/c4d5e6f7a8b9)
build branch kube-agents/fix-20261207063046 opened"""

FIXTURES: Dict[str, Tuple[str, str]] = {
    # name -> (command, output)
    "pods_wide": ("kubectl get pods -n shop -o wide", PODS_WIDE),
    "pods_and_deployment": ("kubectl get pods -n shop -o wide; kubectl describe deploy web -n shop",
                            PODS_WIDE + "\n\n" + DEPLOYMENT_DESCRIBE),
    "pod_describe": ("kubectl describe pod -n shop -l app=web", POD_DESCRIBE),
    "deployment_yaml": ("kubectl get deploy web -n shop -o yaml", DEPLOYMENT_YAML),
    "node_pool": ("gcloud container node-pools describe default-pool --format=json; kubectl get nodes",
                  NODE_POOL),
    "pod_subnet": ("gcloud container clusters describe demo-a; kubectl get pod -o wide", POD_SUBNET),
    "deploy_log": ("tail deploy.log", DEPLOY_LOG),
}

SYSTEM_PROMPT = "You are the Cluster Agent. Answer from the tool output."
USER_PROMPT = "Why is the web Deployment in namespace shop not fully available?"
TOOL_NAME = "terminal"
TOOL_CALL_ID = "call_0"


@dataclass(frozen=True)
class Mutation:
    name: str
    cls: str
    fixture: str
    # Applied together to every string in the request, so a swap is two pairs. An edit inside a
    # table keeps the cell's width: kubectl would re-pad the column, and these fixtures do not.
    edits: Tuple[Tuple[str, str], ...]
    expect: str
    # MAY_MATCH only: an answer to the base request, and what it must restore to for the edited one.
    answer: Optional[str] = None
    served: Optional[str] = None
    note: str = field(default="", compare=False)


MUTATIONS = (
    # Pod template hash: a pod's name carries its ReplicaSet's hash.
    Mutation("pod_name_hash_leaves_its_replicaset", "pod-template-hash", "pod_describe",
             (("web-7d4b9c8f6d-x2k9p", "web-6f9d4c8b7d-x2k9p"),), MUST_MISS,
             note="the pod no longer matches its pod-template-hash label or its controller"),
    Mutation("running_pod_from_a_non_current_replicaset", "pod-template-hash", "pods_and_deployment",
             (("web-7d4b9c8f6d-x2k9p", "web-6f9d4c8b7d-x2k9p"),), MUST_MISS,
             note="one Running pod now comes from a ReplicaSet the Deployment does not name"),
    Mutation("pod_template_label_and_controller_change", "pod-template-hash", "pod_describe",
             (("pod-template-hash=7d4b9c8f6d", "pod-template-hash=6f9d4c8b7d"),
              ("ReplicaSet/web-7d4b9c8f6d", "ReplicaSet/web-6f9d4c8b7d")), MUST_MISS),
    Mutation("pod_random_suffix_changes", "pod-template-hash", "pods_wide",
             (("web-7d4b9c8f6d-x2k9p", "web-7d4b9c8f6d-m4v8s"),), MAY_MATCH,
             answer="web-7d4b9c8f6d-x2k9p is Running on gke-demo-a-default-pool-1a2b3c4d-wxyz.",
             served="web-7d4b9c8f6d-m4v8s is Running on gke-demo-a-default-pool-1a2b3c4d-wxyz."),

    # Commits: the same commit written at two lengths must stay one commit, two commits two.
    Mutation("short_and_full_sha_name_different_commits", "commit", "deploy_log",
             (("commit/c4d5e6f7a8b9", "commit/0a1b2c3d4e5f"),), MUST_MISS,
             note="repo@<7 hex> and the commit URL's 12 hex stop being the same commit"),
    Mutation("commit_changes_everywhere", "commit", "deploy_log",
             (("@c4d5e6f", "@9b8a7c6"), ("commit/c4d5e6f7a8b9", "commit/9b8a7c6d5e4f")), MAY_MATCH,
             answer="The deploy ran acme/app@c4d5e6f.", served="The deploy ran acme/app@9b8a7c6."),

    # Ages: a stuck Pending pod and a fresh one are different incidents.
    Mutation("pending_pod_fresh_vs_stuck", "age", "pods_wide",
             (("   78m   ", "   4m    "),), MUST_MISS, note="Pending for 4 minutes is not stuck for over an hour"),
    Mutation("last_backoff_recent_vs_long_ago", "age", "pod_describe",
             (("4m50s  ", "52m    "),), MUST_MISS, note="a BackOff 52m ago may mean the crash loop stopped"),
    Mutation("pending_age_moves_within_its_range", "age", "pods_wide",
             (("   78m   ", "   80m   "),), MAY_MATCH),

    # IPs: without a CIDR in the request IPs are identifiers; special addresses and equality stay meaning.
    Mutation("loopback_probe_becomes_any_address", "ip", "pod_describe",
             (("127.0.0.1", "0.0.0.0"),), MUST_MISS, note="a probe on 0.0.0.0 is not a probe on loopback"),
    Mutation("pod_ip_equals_node_ip", "ip", "pod_describe",
             (("10.32.1.12", "10.128.0.74"),), MUST_MISS, note="hostNetwork: pod IP is the node's"),
    Mutation("pod_ip_changes_without_cidr", "ip", "pods_wide",
             (("10.32.1.12", "10.32.3.47"),), MAY_MATCH,
             answer="web-7d4b9c8f6d-x2k9p has IP 10.32.1.12.", served="web-7d4b9c8f6d-x2k9p has IP 10.32.3.47."),
    Mutation("pod_ip_leaves_the_cidr", "ip", "pod_subnet",
             (("IP 10.32.1.12", "IP 10.128.0.80"),), MUST_MISS,
             note="with a CIDR in the request, an IP outside it is state"),

    # Equality: two values that were the same (or different) must stay so.
    Mutation("both_replicas_on_one_node", "equality", "pods_wide",
             (("gke-demo-a-default-pool-1a2b3c4d-p0qr", "gke-demo-a-default-pool-1a2b3c4d-wxyz"),), MUST_MISS),
    Mutation("current_container_is_the_terminated_one", "equality", "pod_describe",
             (("e0be2bf3ca19dc1d05317c0854bd126504fc02f7d2b2cb359c8d7e6f5a4b3c2d",
               "0f3235559e42d37de97cc567f3969b7782ff26b0ae2fc5940a1b2c3d4e5f6a7b"),), MUST_MISS),

    # Swaps: random names trading places mean nothing, and a served answer follows the names.
    Mutation("running_and_pending_pods_swap_names", "swap", "pods_wide",
             (("web-7d4b9c8f6d-x2k9p", "web-7d4b9c8f6d-b8n4r"), ("web-7d4b9c8f6d-b8n4r", "web-7d4b9c8f6d-x2k9p")),
             MAY_MATCH,
             answer="web-7d4b9c8f6d-b8n4r is Pending; web-7d4b9c8f6d-x2k9p is Running.",
             served="web-7d4b9c8f6d-x2k9p is Pending; web-7d4b9c8f6d-b8n4r is Running."),
    Mutation("node_suffix_changes", "swap", "pods_wide",
             (("1a2b3c4d-wxyz", "1a2b3c4d-k5tj"),), MAY_MATCH),

    # Literal state: statuses, counts, flags and generations are the answer.
    Mutation("running_becomes_crashloop", "literal-state", "pods_wide",
             (("1/1     Running   0          40d   10.32.1.12",
               "0/1     CrashLoopBackOff   0          40d   10.32.1.12"),), MUST_MISS),
    Mutation("max_node_count_changes", "literal-state", "node_pool",
             (('"maxNodeCount": 1', '"maxNodeCount": 2'),), MUST_MISS),
    Mutation("autoscaling_turned_off", "literal-state", "node_pool",
             (('"enabled": true', '"enabled": false'),), MUST_MISS),
    Mutation("desired_replicas_change", "literal-state", "deployment_yaml",
             (("replicas: 5", "replicas: 3"),), MUST_MISS),
    Mutation("restart_count_changes", "literal-state", "pod_describe",
             (("Restart Count:  25", "Restart Count:  2"),), MUST_MISS),
    Mutation("generation_ahead_of_observed", "literal-state", "deployment_yaml",
             (("generation: 3\nspec", "generation: 4\nspec"),), MUST_MISS,
             note="the controller has not seen the latest spec"),
    Mutation("ip_cell_dropped", "literal-state", "pods_wide",
             (("Pending   0          78m   <none>     ", "Pending   0          78m              "),), MUST_MISS,
             note="NODE <none> now sits under IP"),

    # GKE hashes: a node's name carries its instance group's hash.
    Mutation("node_leaves_its_pools_instance_group", "gke-hash", "node_pool",
             (("1a2b3c4d-wxyz", "7e21c0d4-wxyz"),), MUST_MISS,
             note="the node no longer belongs to the group the pool lists"),

    # Time order inside one bucket: which happened first is meaning.
    Mutation("available_before_progressing", "time", "deployment_yaml",
             (("2026-12-07T04:42:21Z", "2026-12-07T04:38:21Z"),), MUST_MISS,
             note="Available now changed before Progressing did, both hours ago"),

    # Per-run stamps and times that keep their bucket.
    Mutation("branch_stamp_shifts_within_the_hour", "time", "deploy_log",
             (("20261207063046", "20261207061512"),), MAY_MATCH),
    Mutation("conditions_shift_together", "time", "deployment_yaml",
             (("2026-12-07T04:42:21Z", "2026-12-07T04:52:21Z"), ("2026-12-07T04:40:02Z", "2026-12-07T04:50:02Z")),
             MAY_MATCH, note="a run ten minutes later: same order, same buckets"),
)


def edit_strings(value: Any, pattern: "re.Pattern[str]", replacements: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return pattern.sub(lambda m: replacements[m.group(0)], value)
    if isinstance(value, list):
        return [edit_strings(v, pattern, replacements) for v in value]
    if isinstance(value, dict):
        return {k: edit_strings(v, pattern, replacements) for k, v in value.items()}
    return value


def request(fixture: str) -> Dict[str, Any]:
    command, output = FIXTURES[fixture]
    call = {"id": TOOL_CALL_ID, "type": "function",
            "function": {"name": TOOL_NAME, "arguments": json.dumps({"command": command})}}
    return {
        "model": "model-default",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": USER_PROMPT},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": TOOL_CALL_ID, "content": output},
        ],
    }


def keys(body: Dict[str, Any]) -> Tuple[str, str, normalizer.NormalizedRequest]:
    normalized = normalizer.normalize_request(body, NOW)
    slot_key, _ = normalizer.answer_slots(normalized, CONTEXT)
    return normalizer.fingerprint(normalized, CONTEXT), slot_key, normalized


class MutationTest(unittest.TestCase):
    """One test per MUTATIONS entry, added below the class."""

    def check(self, case: Mutation) -> None:
        base = request(case.fixture)
        raw = json.dumps(base, ensure_ascii=False)
        for old, _ in case.edits:
            # A fixture edit that matches nothing would pass a MAY_MATCH case for the wrong reason.
            self.assertIn(json.dumps(old, ensure_ascii=False)[1:-1], raw, f"{case.name}: {old!r} not in {case.fixture}")
        replacements = dict(case.edits)
        pattern = re.compile("|".join(re.escape(old) for old in sorted(replacements, key=len, reverse=True)))
        edited = edit_strings(base, pattern, replacements)
        base_key, base_slot, base_norm = keys(base)
        edited_key, edited_slot, edited_norm = keys(edited)
        if case.expect == MUST_MISS:
            self.assertNotEqual(base_key, edited_key, f"{case.name}: the full key survives a meaning change")
            self.assertNotEqual(base_slot, edited_slot, f"{case.name}: the slot key survives a meaning change")
            return
        self.assertEqual(base_key, edited_key, f"{case.name}: a per-run change misses the full key")
        self.assertEqual(base_slot, edited_slot, f"{case.name}: a per-run change misses the slot key")
        if case.answer is not None:
            stored = replay_cache.stored_answer({"role": "assistant", "content": case.answer}, base_norm.mapping)
            served, missing = replay_cache.restore_answer(stored, edited_norm.mapping)
            self.assertEqual(missing, [], f"{case.name}: the served answer names an unbound placeholder")
            self.assertEqual(served["content"], case.served)


def _case_test(case: Mutation):
    def test(self: MutationTest) -> None:
        self.check(case)

    test.__doc__ = f"{case.cls}: {case.name} ({case.expect}){': ' + case.note if case.note else ''}"
    return unittest.expectedFailure(test) if case.name in KNOWN_GAPS else test


for _case in MUTATIONS:
    setattr(MutationTest, f"test_{_case.name}", _case_test(_case))


class CaseTableTest(unittest.TestCase):
    def test_names_are_unique(self):
        names = [case.name for case in MUTATIONS]
        self.assertEqual(len(names), len(set(names)))

    def test_every_known_gap_names_a_must_miss_case(self):
        must_miss = {case.name for case in MUTATIONS if case.expect == MUST_MISS}
        self.assertEqual(set(KNOWN_GAPS) - must_miss, set())

    def test_may_match_answers_come_in_pairs(self):
        for case in MUTATIONS:
            self.assertIn(case.expect, (MUST_MISS, MAY_MATCH), case.name)
            self.assertEqual(case.answer is None, case.served is None, case.name)
            if case.expect == MUST_MISS:
                self.assertIsNone(case.answer, case.name)


if __name__ == "__main__":
    unittest.main()
