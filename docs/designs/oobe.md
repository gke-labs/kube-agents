# Out-of-Box Experience: the `oobe` Job

A new install shows its first inventory report soon after someone messages it, then nothing more
until the scheduled audits run: 06:20 UTC the next morning for security, the next Monday for cost.
This design adds `oobe`, one no-model cron job on the Planning Agent's roster that owns everything
an install does once, on first boot. Its first stage starts the fleet audits as soon as the
inventory scan finishes, so an operator sees cost, security, reliability and capacity findings
within about two hours of install. It also runs the inventory scan and the report delivery that two bootstrap jobs ran before,
so first-run work lives in one place.

> **Status:** §4, the first-run audits, and §5, the fold of the bootstrap jobs, are implemented. §8 is
> the build order; its step 3 is what remains.

## 1. Why

The operator who ran the installer wants to know, on day one, whether kube-agents is worth
keeping; the first-run audit request, [#1866 "First-Run Quick Value Audit"](https://github.com/gke-labs/kube-agents/issues/1866), calls it
the "wow moment that justifies the installation". What they get today:

| When                     | What happens                                                                                                 | Source                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| Install                  | Pods come up; a first boot can take over fifteen minutes                                                     | INSTALL.md "What to Expect After Installation"        |
| First message to the bot | Greeting; the inventory scan has been running since boot                                                     | `agents/chat/defaults/onboarding/scan_in_progress.md` |
| Scan finishes            | Ranked report posted into the thread of the first message; a day on with no message, filed as a ledger issue | `bootstrap_delivery.py`                               |
| Next 06:20 UTC           | First scheduled audit (compliance); first remediation pull requests                                          | `agents/platform/cron/jobs.json`                      |
| Next Monday 07:50 UTC    | First cost audit                                                                                             | same                                                  |

The gap between the report and the first audit is up to a day, and up to a week for cost. The
only way to close it today is to know to start an audit by hand inside the pod
(`agents/platform/AGENTS.md`, "Run the `<x>` cron job now"). Before `oobe`, the inventory report
covered most of what the compliance and reliability audits check (`inventory-findings-queue.md`
§10), but cost and capacity waited for the schedule, and no pull request opened until the first
audit. With `oobe` running the audits, the scan leaves their workload checks to them (`cluster_inventory_audit_sop.md`, Step 5).

## 2. What `oobe` is

One `no_agent` job in `agents/chat/defaults/cron/jobs.json`, ticking every minute, running
`agents/chat/scripts/oobe.py`. Each stage is gated by a marker on the Chat Agent's volume, does its
work once, and then the job removes itself. It lives on the Planning Agent's roster, not the
Platform Agent's, for the reason `bootstrap_scan_gate.py` gives: the onboarding markers are in the
Chat Agent's home, and a job on another profile would gate itself on a different directory.

| Stage                                                                         | Done when                                    | Marker                                                     | Built in          |
| ----------------------------------------------------------------------------- | -------------------------------------------- | ---------------------------------------------------------- | ----------------- |
| Delivery: post the report to the first chat                                   | Report claimed                               | `.bootstrap_completed` (kept)                              | Step 2 (§5)       |
| Inventory scan: file the sweep, hand off, file the ranking card               | Ranking card filed                           | `.bootstrap_scan_filed`, `.bootstrap_handoff_filed` (kept) | Step 2 (§5)       |
| First-run audits                                                              | All audits started, or skipped with a reason | `.oobe_audits_fired` (new)                                 | Step 1 (§4)       |
| Lost summaries: re-send a first-run audit's report that found no home channel | No re-send pending (its window bounds it)    | `.oobe_summaries_resent.json` (tries)                      | After step 2 (§7) |

Stages this job takes over keep their `.bootstrap_*` markers, so an install upgraded mid-onboarding
carries on from where it was. One whose `oobe` an earlier image already removed carries on through
the old jobs, which the sync leaves enabled while no `oobe` job exists. New stages use `.oobe_*`. The `bootstrap_onboarding` plugin keeps the
first message: it greets, links the delivery to that chat, and holds delivery until the greeting turn
ends (`.bootstrap_greeting_pending.<turn>`, dropped by delivery itself after `GREETING_WAIT_SECONDS`),
so the report follows the greeting.

Order within a tick: delivery, then the scan, then the audits, then the lost summaries (§5 says why delivery is first). The
audits wait for the scan rather than
starting at boot for two reasons. The report is the operator's first result and should not compete
for the model quota with four audits at once: on an API-key install, three workers running
together have been enough to hit per-minute 429s. And the report should land before the audit
summaries, which assume a fleet the operator has already seen.

## 3. Onboarding before the fold, for reference

§5 moved this flow into `oobe`'s scan and delivery stages; the scripts and markers are the same.

`bootstrap-inventory-scan` (`bootstrap_scan_gate.py`) files the sweep card to `platform`, which
lists the fleet, and records it in `.bootstrap_scan_filed`. On the same job's ticks the hand-off
(`bootstrap_handoff.py`) files one card per Cluster Agent up to the first-run cap
(`.first_run_cluster_cards`, default 6; the sweep audits the rest) and, once those settle or its
deadline of an hour plus five minutes per cluster, carded or left to the sweep, passes
(`deadline`), files the ranking card, key
`bootstrap-inventory-prioritize`, recorded in `.bootstrap_handoff_filed`. It files one ranking card
per sweep, and Hermes retries that card in place; a re-run by hand uses a suffixed key
(`bootstrap_onboarding/README.md`). When no cluster was audited the hand-off writes the
report itself and files no ranking card. The ranking worker writes `/opt/data/INVENTORY.md`, on the
sandbox's volume when the shell sandbox is on. `bootstrap-inventory-delivery`
(`bootstrap_delivery.py`) posts it once a human has spoken (`.user_aligned`, or `.user_aligned_conversation`
for a conversation the gateway recorded) and claims
`.bootstrap_completed` by an exclusive link; a run `RETIRE_AFTER_SECONDS` (about 16 minutes)
later removes both jobs. When nobody has spoken a day after the sweep was filed
(`UNSPOKEN_FILE_AFTER_SECONDS`), the report is filed as a dated ledger issue instead, in the GitOps
repository when it is on GitHub or else in the install's one managed GitHub repository (so a
GitOps repository on another forge still files into that one; several GitHub repositories with no
GitOps role, or none on GitHub, files nothing; `ONBOARDING_LEDGER_REPO` names one outright), with one line linking it sent to the platform whose home posts route through
the gateway (kept by the gateway for its digest when no home channel is set), and the same claim is taken; a week after the sweep
(`UNDELIVERED_RETIRE_SECONDS`, the plugin's own priming limit) an undelivered report, whatever kept it
from filing, has its findings registered, is claimed without a post, and the scheduled audits stand
in for it. In between, a refused create releases the claim and is retried on the conversation path's
waits, five tries in all; no repository, several, an unreadable mount or a body longer than an issue
may be is recorded in the path's own attempts file and waits for the retire. A report retired that way leaves its items unmarked in the findings queue, so the nudge
announces them later: nobody saw them.

Whichever way it ended, the report is readable on demand afterwards. The `platform_control` tool
`get_first_run_report` (`agents/platform/scripts/platform_mcp_server.py`) reads the ranked report
(`INVENTORY.delivered.md`, else a pending `INVENTORY.md`) or the sweep's complete findings
(`INVENTORY.raw.md`) from where onboarding left them, and the markers on the agent pod, and names
the state: `delivered` with the path that took it (`origin`, the chat the onboarding job was linked
to, or `conversation`, the conversation recorded under the gateway: both the chat the first person
wrote in), `filed` with the issue's repository, number, link and time, `retired`,
`pending` (written, not yet delivered) or `absent` (no report yet). The `first-run-report` skill is
the route a chat question takes ("what did onboarding find?", "show me the full inventory", "was
the first-run report delivered, and where did it go?"), and its red line is the tool: no terminal
read of the files, no new sweep. The file names, markers and claim tags have one home for
delivery, the scan gate and the on-demand read, `agents/platform/scripts/first_run_report.py`;
the onboarding plugin, `board_snapshot.py` and `findings_nudge.py` keep their own copies, pinned
equal by tests.

## 4. First-run audits

### 4.1 Trigger

The stage fires when the scan has settled. The hand-off records the ranking card it filed for this
sweep in `.bootstrap_handoff_filed`; when that card is `done`, `failed`, `cancelled` or `archived`
(the statuses the hand-off itself counts as settled, less `blocked` and `triage`), the stage fires.
When the record says no cluster was audited (`task_id=none`), the hand-off has written the report
itself and the stage fires at once. Only the recorded card counts: a card under the ranking key that
the hand-off did not file is one it archives as stale, so before the hand-off has recorded anything
the stage waits for the fallback. A card a person may still unblock waits for the fallback too,
but a `blocked` card whose `block_kind` is `capacity`, kanban admission's refusal, counts as settled:
the install could not take it, and waiting gains nothing unless a person retries it. One retried
after the audits start runs beside them, as it would after the fallback. The
scan marker is read with the hand-off's own reader (`read_scan_marker`), which refuses a marker with
no readable `task_id` as the hand-off does, and the sweep and its cluster cards with its own board
read (`read_board`); a board that cannot be read, or that does not have the sweep, is waited on.
Neither costs a call into the sandbox.

Two things the trigger must not be:

- **Delivery** (`.bootstrap_completed`). It waits for a human message for a day (then files the
  report as an issue, §3), so an install nobody talks to would audit a day late at best.
- **The report file.** `INVENTORY.md` and `INVENTORY.raw.md` are on the sandbox's volume when the
  sandbox is on, the default. A gate that tests for them on the Chat Agent's volume never fires,
  and testing across the sandbox every minute costs an ssh call per tick.

**Fallback.** If the scan has not settled by the hand-off's deadline for this sweep plus
`RANKING_ALLOWANCE_SECONDS` (30 minutes), counted from `.bootstrap_scan_filed`, fire anyway: 90
minutes for a sweep with no cluster cards, longer by five minutes a card the hand-off counts (an
archived one is set aside, as `bootstrap_handoff.deadline` does). A stuck sweep, a blocked
ranking card or one never filed must not hold the audits back forever, and a shorter wait would
start them beside a large fleet's ranking card. A tick that cannot read the board waits for the
next rather than taking the shortest fallback, and a board that never reads is ended by the
not-new rule below.

**Not a new install.** If, before the stage has started anything, it finds a sweep filed more than
`NEW_INSTALL_SECONDS` (24 hours) earlier, it records a skip and starts nothing; the audits run on
their schedules. Usually the install onboarded before this job existed but never reached delivery,
so the entrypoint's `--assume-retired` entry (§5) could not tell it apart from a new one; it may
also be a new install whose start checks failed all day, which the stage cannot tell apart. The
reason it records says what it knows: the scan had settled (`SKIP_NOT_NEW`) or had not
(`SKIP_UNSETTLED`). A scan marker the hand-off refuses is given up on a day after it was written
(`SKIP_NO_SWEEP`).

### 4.2 Which audits

The four audits [#1866](https://github.com/gke-labs/kube-agents/issues/1866) names, in the order it
chains them (cost, security, reliability, capacity), then the upgrade retrospective, by their job
ids in `agents/platform/cron/jobs.json`:

| Order | Job id                     | Audit                            | Normal schedule (UTC) |
| ----- | -------------------------- | -------------------------------- | --------------------- |
| 1     | `fleet-wide-cost-analysis` | Fleet waste                      | Mondays 07:50         |
| 2     | `compliance-audit`         | Security and RBAC posture        | Daily 06:20           |
| 3     | `obtainability-audit`      | Workload reliability             | Daily 06:50           |
| 4     | `stockout-prevention`      | Stockout prevention and capacity | Daily 09:20           |
| 5     | `upgrade-retrospective`    | Upgrade retrospective            | Sundays 18:00         |

The upgrade retrospective is chained after the four, so they keep #1866's order and the review of
every cluster's last upgrade follows the audits whose findings it cites; its first run is the
baseline of every cluster the install manages ([`upgrade-retrospective.md`](upgrade-retrospective.md)).
The other five governance jobs keep their schedules.

### 4.3 Firing

The audits run as a chain, back to back: the next is marked due only once the previous one's run
has ended, whatever its outcome. The shipped schedule staggers the audits for the same reason
(`autonomous-watchdogs.md`: "Stagger start minutes so two audits never contend for the same
session"). Four started in the same minute put a fresh CI install's gateway pod under memory
pressure for the best part of an hour and broke the cluster reads of a case running beside them.
For the same reason the chain waits while any of the five has a run going, whatever started it,
before the first mark and between marks; a mark that finds its audit already running counts that
run as its own, and one the store skipped for any other reason counts as not claimed.
A mark the scheduler has not claimed after `START_LIMIT_SECONDS` (10 minutes) is made again, as a
failed attempt, unless the scheduler claims it late first, in which case that run is the audit's.
A run still going after `RUN_LIMIT_SECONDS` (two hours; single audit runs on CI have reached
46 minutes), or a row a gateway restart left at running, stops holding the chain. The stage is done once the last audit's run has started.

An audit with a run completed since the sweep was filed, a scheduled one that went while the scan
settled, is recorded in `fired` and `adopted` and not marked: the install already has that run, and
marking it would start a second.

For each other audit in turn, `oobe.py` calls Hermes' `cron.jobs.trigger_job(<id>)` in a subprocess of the
gateway's own interpreter with `HERMES_HOME=<agent home>/profiles/platform`, which is where
`cron.jobs` finds the Platform Agent's store. That sets the job's `next_run_at` to now; the next
`profile-cron-tick` runs it within a minute through the schedule's own path, with its prompt,
skills and `deliver: chat`, and the per-job lock keeps a run already in flight from starting twice.

Two routes that look the same are traps. `hermes cron run` runs the whole job synchronously in the
calling process (`hermes_cli/cron.py`, `_job_action` forces it), so a per-minute script would hold
a model run open, outside the tick's environment, until it times out. `cronjob(action='run')` does
the same on some runtimes (`agents/platform/AGENTS.md`).

`.oobe_audits_fired` records each id, and when it was marked, before the mark is made, and the
mark awaiting its run. A failed mark is retried on the next tick, and only that one: marking an
audit due again after it has run starts a second full run. A mark the store took before the
trigger reported failing keeps its time, so a run of it that turns up is adopted, not marked again.

`trigger_job` also sets the job's `enabled` back to true and clears a pause, so an
audit an operator has disabled or paused, or one missing from the Platform Agent's roster, is
recorded as held and not started. A start that fails is tried five times in all; after that the
audit is left to its schedule, so the stage finishes and the job leaves. A tick that cannot read
the Platform Agent's run ledger or roster marks nothing and spends no attempt: a failed read is not
"nothing running", and a mark made on one can start an audit beside a live run. A ledger or roster
that stays unreadable therefore keeps the job ticking without effect until it can be read.

### 4.4 No GitOps repository

`oobe.py` reads no repository list: it starts the five audits on every install. An audit on an
install with no GitOps repository runs without a forge: it keeps its findings in the report store
and, when the run changed something, posts a chat summary, with no ledger issue and no pull request
(the `fleet-audit` skill's "No forge configured"). The installer's "GitOps repository connection skipped" line says the same.

A `managed_repos` value the audits cannot use (one that does not parse, or names a forge type the
image does not serve), or one that cannot be read at all, is not checked here either. Each audit's
`start` refuses it and says why, as on a scheduled run, and the chain moves on to the next audit:
the stage does not wait for a list it no longer reads.

### 4.5 What the operator sees

Each audit's usual output, expected within about two hours of install and not yet measured: a ledger issue in the GitOps
repository, a one-line summary in the home channel when one is set, and remediation pull requests
for the findings that auto-promote, at most five per audit run (`audit_report.py`,
`AUTO_PROMOTION_CAP`): critical findings whose fix is a manifest, and major ones on the checks the
collector vouches for (`MAJOR_SWEEP_CHECKS`). Each audit's SOP lists its own in §5. A scheduled run with nothing new is silent
(same section), so the morning after brings no second burst. The five run one after another
(§4.3), so the last, the retrospective, starts once the first four have ended (§9, chain length);
each takes 9–15 minutes on its own, most of it inside the SOP
([#985 "Fleet audit SOPs cost 9–15 min per run"](https://github.com/gke-labs/kube-agents/issues/985)).

## 5. Folding in the bootstrap jobs

The second step moves the scan and delivery into `oobe` as stages. Delivery runs first in each
tick: the scheduler snapshots a job's `deliver`/`origin` when the run starts, so the report must be
claimed within seconds of that, as the old delivery job's was. Behind the scan and the audits stage
(whose trigger subprocess can take 30 s), a chat linked in between would be missed.

- **Code.** `bootstrap_scan_gate.py` and `bootstrap_delivery.py` stay as modules `oobe.py` calls;
  their markers and claim logic do not change.
- **The old entries.** Both stay in `jobs.json` with `enabled: false`. `cron_jobs_sync.py` lets the
  image win `enabled`, before the scheduler starts, so an upgraded install has them off from its
  first minute. Dropping the ids comes in a later change, once every live install has booted with
  the disabled form; the sync never prunes.
- **The chat link.** The plugin links `oobe` to the first chat instead of
  `bootstrap-inventory-delivery`. An install upgraded after its first message has the link on the
  old job only, and the plugin will not run again, so `cron_jobs_sync.py` copies `deliver` and
  `origin` from the old delivery job to `oobe` on any boot where `oobe` has no `origin` of its own.
  Without that, the report goes out with `deliver: local` and reaches nobody. The plugin binds
  every delivery job present, the old one included, so a rollback to an image from before the fold
  finds the link where that image looks for it. For a conversation the gateway recorded the link is not a job origin:
  the plugin records the conversation in `onboarding_conversation.json`, the jobs stay
  `deliver: local`, and delivery posts into that conversation through the gateway itself.
- **An install with no `oobe`.** An image from before the fold removed `oobe` as soon as its
  audits stage was done, without waiting for a human, so an install can arrive mid-onboarding with
  `oobe` gone. While no `oobe` job exists, the sync leaves the two old jobs enabled, and they
  finish onboarding as they did.
- **Scan output stays out of chat.** Once linked, anything `oobe` prints is posted to the operator,
  and a failed run is posted with its stderr. The scan and audits stages write to
  `logs/oobe.log` in the Chat Agent's home, their subprocesses included (fd 1 and fd 2 redirected
  for the stage), so a failed delivery posts only delivery's own error; an exception in either is
  caught so it neither posts nor blocks delivery. The plugin triggers only the first job it binds,
  because `trigger_job` also enables a job and the old delivery entry ships disabled.
- **Removal.** `RETIRE_AFTER_SECONDS` (about 16 minutes) after the report is claimed
  (`.bootstrap_completed`), and, when the report goes to a recorded conversation, only once its post recorded an outcome
  (`.bootstrap_conversation_done`), the delivery stage removes the two disabled entries (`bootstrap_delivery._retire_jobs`). Once the first-run
  audits stage is also done and no lost summary can still be re-sent (`bootstrap_delivery.pending_resends`:
  a first-run audit whose summary found no home channel, inside its `RESEND_WINDOW_SECONDS`), `oobe` removes itself.
  On an install nobody speaks to, the report is claimed when it is filed as a ledger issue (a day
  after the sweep) or retired (a week after it), and the same removal follows.
- **Finished installs.** Already in step 1: the entrypoint passes `oobe` in `--assume-retired`
  when `.bootstrap_completed` exists, beside the two bootstrap ids, so an install that onboarded
  before the job existed never gets it.

The fold has no behaviour of its own to show: the operator sees the same messages at the same
times. It rides with the audits stage, whose eval case covers both.

## 6. Failure modes

| Situation              | What the operator sees                                                                                                                                                                                                                                                                                                                                                             | Recovery                                                                                              |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Audits running         | Nothing in chat until each posts its summary; `hermes cron list` in the platform profile shows them                                                                                                                                                                                                                                                                                | None needed                                                                                           |
| Marking an audit fails | Nothing; `oobe` logs and retries the missing ids each minute, five tries per audit                                                                                                                                                                                                                                                                                                 | Automatic                                                                                             |
| An audit run fails     | The audit's own failure path; `chat-delivery-watch` opens a GitHub issue when reports stop reaching chat                                                                                                                                                                                                                                                                           | As today                                                                                              |
| No GitOps repository   | Reports stay in the report store, the first report included when nobody has spoken and no managed GitHub repository can hold it; a run that changed something posts a summary saying no GitOps repository is connected. A week after the sweep the retire renames that first report to `INVENTORY.delivered.md` where it was read, as a delivery does                              | None, or for ledger issues, re-run the installer with `--gitops-org` and `--gitops-repo` (INSTALL.md) |
| No home channel        | Ledger issues and PRs in the repository; the first report names each unposted audit, and a first-run audit's summary is posted once a channel is projected (§7); when nobody has spoken for a day the first report is itself a ledger issue (GitHub only), linked by one line the gateway keeps for its digest (sent only where a platform's home posts route through the gateway) | Set one (`/sethome`)                                                                                  |
| Sweep stuck            | Audits start at the fallback                                                                                                                                                                                                                                                                                                                                                       | As today for the report                                                                               |
| Ranking card blocked   | Audits start at the fallback, unless someone unblocks the card first; a card refused for capacity lets them start at once                                                                                                                                                                                                                                                          | As today for the report                                                                               |

## 7. Not in this design

- **A combined, prioritized first summary.** Each audit posts its own. How many findings surface,
  and when, follows the pacing [#2451 "pace surfaced findings to the first-24-hour spec"](https://github.com/gke-labs/kube-agents/issues/2451)
  sets out (two criticals in the first report, at most two a day).
- **[#1866](https://github.com/gke-labs/kube-agents/issues/1866)'s 30, 45 and 60 minute targets for cost, security and reliability findings.** The
  chain starts at scan completion in #1866's order, so each audit lands as soon as the ones before
  it end; nothing holds a finding back to meet a target.
- **Reaching an install with no home channel, beyond the first-run chain.** Audit summaries go to
  the home channel only. An audit that finishes before anyone opens the chat posts nothing; the
  onboarding report, sent on the first message or filed as an issue a day on (§3), names every shipped fleet audit that ran since the
  sweep was filed and whose summary was not posted, whether the stage started it, held it, gave up on
  it or skipped the chain, with a request that fetches those reports (`bootstrap_delivery._lost_audits`).
  The lost-summaries stage (`bootstrap_delivery.resend_lost_summaries`) posts a first-run audit's
  report after all once the operator projects a Slack or Google Chat home channel into the pod, by asking the chat
  relay to post it as a scheduled delivery would, while the run's claim is under
  `RESEND_WINDOW_SECONDS` (the relay posts a record older than two hours as a "did not finish" notice).
  An audit outside the chain and a first mention later than that keep the
  request sentence.
- **An install self-check.** Not asked for by any issue.

## 8. Build order and evaluation

1. **First-run audits stage**, with `oobe` running beside the two bootstrap jobs, and the
   entrypoint entry that keeps it off finished installs. This covers the
   part of [#1866](https://github.com/gke-labs/kube-agents/issues/1866) that removes the wait; §7 lists what it leaves.
2. **The fold** (§5): the scan and delivery run as `oobe` stages, delivery first in each tick
   (the scheduler snapshots the destination when a run starts, so delivery must claim the report
   within seconds of that), and the old entries ship disabled. The bench stacks for the
   onboarding cases drive `oobe`.
3. **Later:** drop the disabled ids; T+0 delivery to the home channel.

Eval case `oobe-first-run-audits` (domain `fleet-audits`; on the blocking roster, in
`hack/eval/presubmit-cases.txt`, off the infra lock). In the presubmit it is deferred: the runner
launches it once the install's own first-run stage is done, outside the fan-out's lanes
(`deferred_case_rep_seconds` in `hack/ci-eval-pr.sh`); in the base nightly, beside the onboarding
cases that share its state lock, it runs in the first phase. The stack (`bench/tf/prebuilt/oobe-first-run-audits`) first waits for the
install's own first-run stage to finish, so it never cuts across a fresh install's real scan. On an
eval lease that first run is the install's own and recent (the stage's record less than a day old),
and the case grades it: the stack arms nothing, and every repetition reads the one chain the install
ran. On a long-lived install whose first run was long ago it re-arms the stage instead: it first
resumes any of the five audits an eval run paused once the install's own stage was past them (the
stage skips a paused audit), then files an archived stand-in sweep card and an archived ranking card after it, points `.bootstrap_scan_filed`
at the sweep and the hand-off's `.bootstrap_handoff_filed` at the ranking card, clears
`.oobe_audits_fired`, and puts back the `oobe` job when the image ships one;
the teardown restores the markers and the job as it found them.
The stack then waits, up to an hour, for the stage to finish its chain, so the verifier's two-minute window opens after the last audit has started. The verifier reads the Platform Agent's cron run records and
passes when the stage's `.oobe_audits_fired` lists all five audits as marked due and each has a run claimed since the stage marked it that got going (running, completed, or ended after its start) (a skipped row is passed over), so a scheduled run that falls in the window does not count, and each started only after the one before it in the chain ended. An audit the stage recorded as adopted (a run completed since the sweep) counts as had, and stays out of that order; at least one audit must be the stage's own. A second objective (`oobe_audits_ended`) reads the same records and fails when a run the stage marked due ended in a state other than completed, because that audit filed no report; a run still going is not graded. That is stricter than the stage: a mark that lands on a scheduled run it did not see start, a race the runner's wait for running audits makes rare, reads as no run. Red: on
an image without the job, no audit runs. Green, from the verifier on a dev install: four, in three repetitions, before the retrospective joined the stage; the five-audit stage's green is the case's nightly record, not this document's. The case's runs are
real audit runs only when it re-arms the stage, and it declares no streams. Every unit on an audit stream first waits, up to two hours, while the install
has a run of that audit claimed, running or marked due, a stage under way is to mark it next, or a
stage this case armed and could not disarm has still to run it (`wait_platform_runs` in
`hack/ci-eval-pr.sh`). That keeps the nightly's audit cases from running beside a run the fresh CI
install started itself. A stand-in armed on a long-lived install starts five real runs with no
stream lock held, so run it there alone; the stage itself holds a repetition's first mark until the
previous one's audit has ended. A fresh install's chain is waited on only once it has started, and only for the audit
it marks next, which costs a case at most about two audit runs (the one before it, then its own): an audit the chain reaches later, after the case's run holds the
stream's in-flight note, has its `start` refused, and only between two repositories of a run can
the install's run take the stream and leave the case's run partial. Waiting out the whole chain
would hold every audit case on those streams for most of an hour on every CI run. The start with no
repository is unit-tested, and the case covers it only when run by hand against an install with no
forge: the shared install has a repository, and removing it mid-run would break concurrent cases.

## 9. Open questions

- **Chain length.** Each audit took one to eight minutes on a four-cluster install with
  the install's default model, so with the retrospective fifth the stage is done, the four audits ended
  and the fifth started, within about forty minutes of the scan there. On the 2026-11-10 presubmits a
  fresh install's chain ended 52-115 minutes after the fan-out, inside the eval stack's `own_wait`. On a large fleet the last audit may land an hour or more after the scan.
- **Output volume.** How many pull requests and chat lines a first run produces on a real fleet. If
  it reads as noise, day one narrows to fewer audits. The inventory report no longer duplicates any
  of the four (#2386), so the choice is about volume, not overlap.
- **CI installs.** A fresh CI install runs the chain during an eval run, beside the audit cases
  that start the same audits on demand. The first smoke run with all four started together showed
  the cost; the chain keeps it to one audit at a time, as on a scheduled morning.
