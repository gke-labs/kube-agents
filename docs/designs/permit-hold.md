# The permit hold: no permit credential minted while the task-end feed may be in a gap

**Status:** implemented here, stacked on [#10497](https://github.com/gke-labs/kube-agents/pull/10497)
(the task credential ends and their heartbeat). It lands before
[#10511](https://github.com/gke-labs/kube-agents/pull/10511), which makes the broker enforce the task check.

## What it's for

Since #10497, the broker's revocation process keeps a set of task credential ends, fed by the dispatcher on `credential.task.end`, along with the dispatcher's heartbeat. After a gap in that feed (no heartbeat for longer than the stale bound, a new term, or a disconnect), the revocation process refuses every task credential issued before the gap's mark, for that credential's life. #10511 makes the broker call that check for credentials that carry a write permit.

Without a hold, a permit credential minted just before or during a gap is refused for life, even though nothing revoked it. The hold stops the dispatcher minting one while the revocation process might be in a gap caused by a silence in the dispatcher's heartbeat, or just after one.

The hold covers silences in the dispatcher's heartbeat only. It doesn't cover gaps on the broker's side: see [Gaps the hold can't see](#gaps-the-hold-cant-see).

## Where the gap is measured, on each side

- **Revocation process:** between heartbeat _arrivals_, on its own clock. A silence longer than `lib.SessionTurnEndHeartbeatStale` (3 × 5s = 15s) is a gap. On the next heartbeat it sets its mark at that arrival and refuses any iat before mark + `taskcred.Skew` (30s).
- **Dispatcher:** between heartbeat _send times_, taken before each publish (`noteBeat`), on the monotonic clock. A silence longer than `permitSilenceBound` = stale − margin = 10s is taken as a gap. The hold is anchored at the time the server _confirms_ the publish, on the dispatcher's wall clock, since it's compared with iat.

Each arrival lags its send by a delay that varies. Silences measured between sends against the bound less the margin match the revocation process's gaps as long as the send-to-arrival delays of two consecutive heartbeats differ by less than the margin (5s).

The mark is at the arrival, on the broker's clock, and the hold ends at the confirm plus Skew plus the margin, on the dispatcher's. So the hold clears the mark as long as each heartbeat arrives within (margin − 1s for iat's whole seconds − the broker's clock offset ahead of the dispatcher's) of its confirm. An arrival before the confirm is fine.

## The margin and its bounds

`permitHoldMargin` = 5s. The hold is enough while both of these are true:

- **Each heartbeat arrives within 4s of its confirm, less the broker's clock offset ahead.** The margin's 5s, less 1s for iat's whole seconds, leaves 4s, shared between the heartbeat's arrival after the confirm and the broker's clock running ahead of the dispatcher's. A heartbeat that arrives by its confirm leaves the broker's clock up to 4s ahead. Each second it arrives after the confirm takes a second off that. A broker clock behind the dispatcher's costs nothing.
- **Send-to-arrival delays of consecutive heartbeats differ by less than 5s,** for the silence measure.

The property test keeps its jitter inside both, and checks the hold there.

## What it costs

A permit task waits from the dispatcher's start until Skew + margin = 35s after its first confirmed heartbeat. It waits again after any silence over 10s between sends, which is one missed 5s tick plus a slow one, and while that silence lasts. So **one missed tick costs permit tasks about 35s** of waiting. Tasks without a permit never wait. Held tasks show as `waiting` with reason `permit-hold`. A task held after admission is logged at Warn. At admission, held tasks are logged at Warn at most once a minute while no heartbeat has been confirmed for a minute since start. A durable whose waiting submissions are all permit-held past the stall bound gets the health line's stalled Warn.

## Where it's checked

- **At admission:** a permit task is not offered while held. It's requeued and shown waiting.
- **Just before the offer to a started Job** (`offerTo`): no offer is sent, the Job is kept, and the task is requeued.
- **At the mint** (`taskCredentials`), where the credential's iat is set, after the pod accepted: a gap can start between admission and the mint. The mint is abandoned. One-shot pods exit, so the Job can't be reused. The dispatcher deletes it (with a 10s bound, detached from the request's context) and requeues the task for a fresh Job.
- **Held-mint Job replacement:**
  - `KubeJobs.Launch` never adopts a Job that is being deleted.
  - If the delete failed, the dispatcher keeps that Job's UID. The task's next Launch deletes that Job again, whatever its pod's phase, and requeues the task. Its pod may still be exiting, and adopted, it would be read as failed once it succeeds. The record is cleared once that Job is gone, and is lost on a restart.
- A Job that finished cleanly without the task ever being confirmed (after a restart, say) is replaced rather than adopted, at most 3 times in a row for one task. The count starts again when the dispatcher deletes the task's Job (each held mint does, as does the task's end) and after a restart, but not on Launch's own replacements. So it isn't a cap over the task's life.
  - A Job that failed still fails the task, as before.

## Tests (the hold PR)

- A gap that starts after admission and before the mint holds the mint.
- Each path: held before the offer (Job kept), held after accept (Job deleted and the task requeued), and the race (a terminating Job is never adopted).
- A failed delete followed by a cleanly finished Job is replaced, at most 3 times in a row; a failed Job still fails the task.
- A failed delete while the held Job's pod is still running or terminating: the next pass deletes that Job and requeues the task, which completes on a new Job and never fails no-worker.
- A property test that drives the dispatcher's `noteBeat`/`permitHeld` and the real `sessionrevoke.Set` with random send times, confirm times, arrivals (the confirm plus a delay) and a broker clock offset, all inside the bound above. Whenever the set takes a gap and would refuse a credential, the dispatcher was holding.

## Order

The hold PR lands after #10497 (it needs the heartbeat) and before #10511 (which makes the broker enforce the check). It's stacked on #10497, because the hold reads the heartbeat #10497 adds. It can't be cut from main alone.

## Past the bound

Past either condition, the revocation process can set a mark the hold doesn't clear:

- a heartbeat arrives more than 4s, less the broker's clock offset ahead, after its confirm;
- the broker's clock runs more than 4s ahead of the dispatcher's, less the heartbeat's arrival after its confirm;
- two consecutive heartbeats' send-to-arrival delays differ by 5s or more, so the revocation process takes a silence as a gap while the dispatcher doesn't.

A permit credential minted then has an iat before the mark plus Skew. The revocation process refuses that credential for its life: the broker refuses the task's writes with it, and the task fails or retries. It fails closed. Nothing is passed that should be refused. The cost is that task's writes, and the refusal shows in the broker's log.

## Gaps the hold can't see

The hold reads the dispatcher's own heartbeat. Some gaps move the revocation process's mark while that heartbeat never goes silent:

- a NATS or broker reconnect;
- a broker restart;
- a slow-consumer drop on the broker's subscription.

The hold doesn't cover these. For about 30s after one (until the mark plus Skew), every permit credential the dispatcher mints is refused for its life, as is any minted before it. That fails closed: the task's writes are refused, and it retries at its next slot. [#10870](https://github.com/gke-labs/kube-agents/issues/10870) tracks closing this before the broker enforces the check ([#10511](https://github.com/gke-labs/kube-agents/pull/10511)).
