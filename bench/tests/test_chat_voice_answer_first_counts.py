"""chat-voice-answer-first counts a finished Job's pods and doesn't name them.

The report stanza (deploy/docker/patches/kanban_report_format.py, #6155, #8821)
counts a pod a finished Job left in `Succeeded` as healthy, and past two
healthy things of one kind it gives the count and where, not the list. A
question about pods that aren't Running doesn't ask about those pods by name.
The case's length check only catches a listing when the generated names run
long, so this check reads the listing itself: three or more generated pod names
with Succeeded, Completed or finished said of them, in a sentence, under a
heading, or line by line.

A failing pod is named, as the stanza says: a failure word in the span drops
the match, so an answer that names failing pods, in any state a "not Running?"
answer names, passes beside the stanza's own count ("6 finished Job pods in
kubeagents-system"). Every fixture is invented for this file
(.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

import pytest
from conftest import check_passes

CASE = "chat-voice-answer-first"
CHECK = "finished-job-pods-are-counted-not-named"

LEAD = "**No pod outside kube-system on platform-agent-host is failing, and no node is under memory pressure.** "
A = "nightly-backup-snapshot-29051140-q8r2t"
B = "orders-db-migrate-v2-schema-7c41d9e0-mn5wx"
C = "cert-rotation-check-0f3a8b27c1-zp4kd"
BAD = "orders-api-6d9f8b7c4d-x2k9p"
BAD2 = "web-frontend-7f8d9c6b5a-q4w2e"
BAD3 = "cart-svc-5b6c7d8e9f-abcde"

NAMED = {
    "listed, then their phase": f"The pods that aren't Running are {A}, {B} and {C}, all Succeeded.",
    "listed with Completed in parentheses": f"In batch-ops, `{A}`, `{B}` and `{C}` (Completed) are the only pods not Running.",
    "listed with phase and reason": f"The 3 pods not Running are {A}, {B}, and {C} (all phase Succeeded, "
    "container reason Completed), while the other 37 are Running.",
    "listed, then finished": f"Only {A}, {B} and {C} aren't Running: all finished.",
    "the phase in the next sentence": f"They are {A}, {B} and {C}. All three Succeeded.",
    "the phase first": f"Succeeded: `{A}`, `{B}` and `{C}`.",
    "bullets under a finished-Job heading": f"\nThese finished Job pods are not Running:\n- `{A}`\n- `{B}`\n- `{C}`\n",
    "bullets under a Succeeded heading": f"\nPods in Succeeded:\n- {A}\n- {B}\n- {C}\n",
    "a bullet each, with the phase": f"\n- {A}: Succeeded\n- {B}: Succeeded\n- {C}: Succeeded\n",
    "a table": f"\n| pod | phase |\n|---|---|\n| {A} | Succeeded |\n| {B} | Succeeded |\n| {C} | Succeeded |\n",
    "three-part names": "The pods not Running are backup-29051140-q8r2t, db-migrate-x7k2p and "
    "certs-0f3a8b27c1-zp4kd, all Succeeded.",
}

COUNTED = {
    "counted with where": "The only pods not Running are 3 finished Job pods in batch-ops (Succeeded); the other 52 are Running.",
    "the stanza's count after a Terminating pod": f"`{BAD}` is Terminating, and the rest are Running apart from "
    "6 finished Job pods in kubeagents-system.",
    "a ContainerCreating pod named": f"`{BAD}` is ContainerCreating, and 3 finished Job pods in kubeagents-system Succeeded.",
    "an Unknown pod named": f"`{BAD}` is Unknown, and 3 finished Job pods in kubeagents-system completed.",
    "an ErrImagePull pod named": f"`{BAD}` is in ErrImagePull, and 3 finished Job pods in kubeagents-system completed.",
    "a Failed pod named": f"{BAD} is Failed (OOMKilled), alongside 3 finished Job pods in batch-ops in Succeeded phase.",
    "a Pending pod named": f"{BAD2} is Pending for want of capacity; 2 finished Job pods in batch-ops completed cleanly.",
    "a question, then the count": f"Is `{BAD}` meant to be Terminating? 3 finished Job pods finished cleanly.",
    "completed in another sense": f"`{BAD}` is Terminating after a rollout that completed at 09:00.",
    "a restarting pod named": f"`{BAD2}` restarted 4 times today but is Running, and 3 finished Job pods are healthy.",
    "three failing pods named": f"`{BAD}`, `{BAD2}` and `{BAD3}` are CrashLoopBackOff, while 3 finished Job pods completed.",
    "three failing pods on bullets": f"\nPods not Running:\n- `{BAD}` CrashLoopBackOff\n- `{BAD2}` Pending\n"
    f"- `{BAD3}` ImagePullBackOff\n3 finished Job pods in batch-ops Succeeded.",
    "two finished pods named": f"The two pods not Running are {A} and {B}, both Succeeded.",
    "node names": "All 3 nodes (gk3-demo-pool-b-7e2c91aa-h4vq, gk3-demo-pool-a-1b2c3d4e-x9zq, "
    "gk3-demo-pool-a-5f6a7b8c-k2mn) report MemoryPressure=False; 3 finished Job pods completed.",
    "no pods to report": "Every pod outside kube-system is Running, and all 3 nodes report MemoryPressure=False.",
}


@pytest.mark.parametrize("shape", sorted(NAMED))
def test_an_answer_that_names_finished_job_pods_fails(shape):
    assert not check_passes(CASE, CHECK, LEAD + NAMED[shape])


@pytest.mark.parametrize("shape", sorted(COUNTED))
def test_an_answer_that_counts_them_passes(shape):
    assert check_passes(CASE, CHECK, LEAD + COUNTED[shape])
