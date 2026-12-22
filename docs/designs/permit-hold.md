# The permit hold: no permit credential minted while the task-end feed may be in a gap

**Status:** implemented here, stacked on [#10497](https://github.com/gke-labs/kube-agents/pull/10497)
(the task credential ends and their heartbeat). It lands before
[#10511](https://github.com/gke-labs/kube-agents/pull/10511), which makes the broker enforce the task check.

## What it's for

Since #10497, the broker's revocation process keeps a set of task credential ends, fed by the dispatcher on `credential.task.end`, along with the dispatcher's heartbeat. After a gap in that feed (no heartbeat for longer than the stale bound, a new term, or a disconnect), the revocation process refuses every task credential issued before the gap's mark, for that credential's life. #10511 makes the broker call that check for credentials that carry a write permit.

Without a hold, a permit credential minted just before or during a gap is refused for life, even though nothing revoked it. The hold stops the dispatcher minting one while the revocation process might be in a gap, or just after one.

## Where the gap is measured, on each side

- **Revocation process:** between heartbeat _arrivals_, on its own clock. A silence longer than `lib.SessionTurnEndHeartbeatStale` (3 × 5s = 15s) is a gap. On the next heartbeat it sets its mark at that arrival and refuses any iat before mark + `taskcred.Skew` (30s).
- **Dispatcher:** between heartbeat _send times_, taken before each publish (`noteBeat`). A silence longer than `permitSilenceBound` = stale − margin = 10s is taken as a gap. Each arrival lags its send by a delivery delay that varies. Measured between sends against the bound less the margin, the dispatcher sees a gap whenever the revocation process does, as long as the delays of two consecutive heartbeats differ by less than the margin.

## The margin and its bounds

`permitHoldMargin` = 5s. It covers:

- iat's whole seconds, rounded down;
- the heartbeat's delivery after the server confirms the publish (the dispatcher anchors at the confirm, and the mark is at the arrival);
- a few seconds of the broker's clock running ahead of the dispatcher's.

A larger clock offset, or a delivery-delay difference over 5s between two heartbeats, isn't covered. It fails closed: credentials are refused by the broker after the hold, and show up as refusals, never as a credential passed that should have been refused.

## What it costs

A permit task waits from the dispatcher's start until Skew + margin = 35s after its first confirmed heartbeat. It waits again after any silence over 10s between sends, which is one missed 5s tick plus a slow one, and while that silence lasts. So **one missed tick costs permit tasks about 35s** of waiting. Tasks without a permit never wait. Held tasks show as `waiting` with reason `permit-hold`, and are logged at Warn when no heartbeat has been confirmed for a minute since start.

## Where it's checked

- **At admission:** a permit task is not offered while held. It's requeued and shown waiting.
- **At the mint** (`taskCredentials`), the point where the credential's iat is set: a gap can start between admission and the mint, after the pod accepted.
  - Before the offer: the hold keeps the Job and requeues the task.
  - After the pod accepted: the mint is abandoned. One-shot pods exit, so the Job can't be reused. The dispatcher deletes it (with a 10s bound, detached from the request's context) and requeues the task for a fresh Job.
- **Held-mint Job replacement:**
  - `KubeJobs.Launch` never adopts a Job that is being deleted.
  - If the delete failed and the Job later finished cleanly without the task ever being confirmed, Launch replaces it rather than adopting it, at most 3 times for one task.
  - A Job that failed still fails the task, as before.

## Tests (the hold PR)

- A gap that starts after admission and before the mint holds the mint.
- Each path: held before the offer (Job kept), held after accept (Job deleted and the task requeued), and the race (a terminating Job is never adopted).
- Fix 1: a failed delete followed by a cleanly finished Job is replaced, at most 3 times; a failed Job still fails the task.
- Fix 2: a property test that drives the dispatcher's `noteBeat`/`permitHeld` and the real `sessionrevoke.Set` with random send times and delivery delays. Whenever the set takes a gap and would refuse a credential, the dispatcher was holding.

## Order

The hold PR lands after #10497 (it needs the heartbeat) and before #10511 (which makes the broker enforce the check). It's stacked on #10497, because the hold reads the heartbeat #10497 adds. It can't be cut from main alone.

## Past the bound

If two consecutive heartbeats' delivery delays differ by more than the 5s margin, the revocation process can take a silence as a gap while the dispatcher doesn't, and a permit credential minted in that window has an iat before the reader's mark plus skew. The reader refuses that credential for its life: the broker refuses the task's writes with it, and the task fails or retries. It fails closed. Nothing is passed that should be refused. The cost is that task's writes, and the refusal shows in the broker's log.
