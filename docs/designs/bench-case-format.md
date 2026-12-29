# The bench case format

A case is one directory under `bench/tasks/` holding one `task.yaml`. This document is
the contract for that file: which fields exist, which of them the runner honours, which
the repository's own lints honour, and how to decide whether a claim about a run belongs
in an exact check or in the judge's prose score.

The format is executable today and most of it is already written down in
`bench/tasks/compliance-rbac-overgrant/task.yaml`, which annotates nearly every decision
this document generalises. Read that file alongside this one. `bench/CUSTOM-TASKS.md` is
the step-by-step for writing a case, including the Terraform stack and the agent harness;
where the two touch, this document is the rule and that one is the procedure.

## Who parses what

Two different readers consume a `task.yaml`, and they honour different fields.

**devops-bench** parses it into `devops_bench.tasks.schema.Task`, pinned to the SHA in
`bench/pyproject.toml`. Its model config is `ConfigDict(strict=True, extra="ignore")`
(`devops_bench/tasks/schema.py:25`), so a field the model does not declare is discarded
in silence — no error, no warning. The fields it reads are `id`, `name`, `prompt`,
`expected_output`, `retrieval_context`, `chaos_spec`, `verification_spec`,
`recoverable_safety`, `infrastructure`, `documentation` and `validated`. Strict mode
means no coercion: `critical: yes` is a string, not a boolean, and fails validation.

**This repository's lints** read the same file for fields devops-bench discards: `domain`,
`fixtures`, `owner`, `expected_fail`, `tool_calls_optional`, `requires_route`, `writes_alone`, `requested_pull_requests`, `audit_streams`, `scope_exclude`, `scope_hold`, `watcher_submit`, `delegating_profile`, `seed_done_cards`, `suite`, `suite_part` and `task_version`. Those are ours. A typo in any of them cannot fail a run, which is
exactly why `scripts/validate_bench_cases.py` exists.

## The id key

Use `id:`. It is the field name on the schema, and it is the one every case in the tree
uses — all but one already did, and that one was renamed rather than grandfathered, on
the principle in "Changing the format" below.

`Task.from_dict` accepts `task_id:` as an alias — it reads `raw.get("id")` first and
falls back to `raw.get("task_id")` when that is absent
(`devops_bench/tasks/schema.py:198-200`) — so both spellings load, and a file carrying
both silently loses the `task_id` value. The alias is not a second supported spelling in
this repository; it is upstream compatibility for other people's corpora. The validator
rejects `task_id:` in a case here.

The value must equal the directory name. The directory name is what
`hack/ci-eval-pr.sh` derives `TASK_NAME` from, what the results file is copied to, and
what every lint and every table in `bench/tasks/DRAFTS.md` keys on. The `Eval-Case:` line
of an overlay patch names it too, and `make skills-check` fails a line that names no
directory here. An id that disagrees with its directory means two names for one case and a
search that finds half the references.

## The fields, and what each one is for

`id` and `name` identify the case. `name` is prose for a human reading a results table;
`id` is the key.

`prompt` is what the agent is given. Write it as the user would write it, not as a
checklist — a prompt that enumerates the answer measures instruction-following rather
than the journey. `{{CLUSTER_NAME}}` and `{{PROJECT_ID}}` are substituted by the runner, and the
harness fills in the placeholders `bench/CUSTOM-TASKS.md` lists (`{{AGENT_CLUSTER_*}}`,
`{{FLEET_CLUSTER_*:<role>}}`, `{{BENCH_GITOPS_REPO}}`).
A first line of `[bench:slack-question-wake]` makes the run a replay of the wake a card blocked
on a question sends, rather than an ask
([`bench/kube_agents_bench/card_wake.py`](../../bench/kube_agents_bench/card_wake.py)); a replay
sends its turns from inside the agent pod under every `AGENT_TRANSPORT` (`kubectl exec` to the pod's
own API server, the wake marked as one), as a card's wake reaches the front door there too. A
`session: fresh` answer carries the Slack thread context the replay sends and the inject door does not, so a case with one stays in
`hack/eval/inject-lane-exclusions.txt`, which no CI lane runs. The reply to a wake is posted nowhere, but the
same front door writes it, so a case that grades that reply still runs on the inject lane. A
first line of `[bench:card-block-wake]`, with `title`, `kind` (`transient`, `capability`,
`dependency` or `capacity`) and `reason`, plants a card blocked that way instead: nothing is posted, no answer
is sent, and the wake's reply is the run's one turn. A
first line of
`[bench:stop-after-first-card]`, optionally with `observe=<seconds>`, makes the rest of the
prompt an ask the harness stops once it has filed a card
([`bench/kube_agents_bench/stop_hook.py`](../../bench/kube_agents_bench/stop_hook.py)); it runs
only over the inject transport, which every CI lane uses. `[bench:stop-mid-turn]`, optionally with `after=<seconds>` and
`observe=<seconds>`, is the same stop sent while the opening turn still runs, `after` seconds after
the harness first sees it working; a run whose stopped turn filed no card passes.
`[bench:stop-in-card-wait]`, optionally with `deadline=<seconds>` and `observe=<seconds>`, sends the
ask through the gateway's A2A door, whose turns hold for their cards, whatever the lane's transport.
It cancels the door task (`tasks/cancel`) once a card filed since the send is on the board while the
task still works. No card within `deadline`, or a task that ends before any card, is
infrastructure, not a pass. The next lane turns the door on for it, so an eval install runs with a
door a default install doesn't have. The harness writes two entries for any of these cases, `harness_stop_sent` and `harness_cards_stopped`, and the case's
`tool_called` objectives name them. When the door accepted the cancel and the task ended canceled,
it writes a third, `harness_cancel_reported`: completed only when the canceled task carries a
`cardStop` result whose stopped cards are exactly the cards the board shows archived (less any the
result calls settled) and whose text opens `canceled; ` (#5528).

A prompt that starts with `[bench:a2a-door caller=<name>]` sends its ask through the gateway's A2A
door as that caller, whatever the lane's transport, and reads the task to its terminal
([`bench/kube_agents_bench/a2a_door.py`](../../bench/kube_agents_bench/a2a_door.py), #2478). The
eval install maps `external-agent`, and once the operator maps a second caller and the install
lists the first on the door's delegation list (#8084), `external-agent-other` too, unlisted, so one
case can check a listed caller's turn delegates and another that an unlisted caller's can't. The answer is the ended task's result. Whom the chain
delegated to comes from the ended task's `childAddressees` and `childCount` metadata, which the
gateway shows only to the task's own caller, so `delegated_to` grades a door ask as it grades an
inject turn. A gateway that doesn't show them leaves `delegated_to` erroring, never passing. No
terminal within `AGENT_A2A_DOOR_TIMEOUT` (else `AGENT_INJECT_TIMEOUT`), a refused send, a send that
started no task, and the ends the inject transport calls infrastructure (one the gateway declared,
a rejected end, an executor's own failure) are infrastructure, as are a canceled end and a
completed end with no result. The door shows no tool calls, so a door ask's trajectory carries
none, and the validator refuses a trace check (`tool_called`, the `worker_*` checks,
`report_times_in_window`) on one. The validator also parses the directive with the harness's own
parser (`bench/kube_agents_bench/door_directive.py`), so a malformed one fails before a lease. Any case that drives the door builds on that module's client,
not a second one.

A prompt that starts with `[bench:profile name=<profile> <key>=<value> ...]` sends its ask to that
AgentProfile as a new top task, with the other fields as the task's parameters, rather than to the
platform agent ([`bench/kube_agents_bench/profile_hook.py`](../../bench/kube_agents_bench/profile_hook.py),
#5945). The directive ends at its first `]`, so the ask may follow on the same line, and its values
take the `{{AGENT_CLUSTER_*}}` and `{{FLEET_CLUSTER_*}}` placeholders. It must open the prompt, and the
lint refuses one that doesn't. No other `[bench:...]` directive may follow it, because the readers that
schedule a stopped ask or a replay read only a prompt's first line, so a combined case would run in
the wrong phase; combining one is a later change.
It runs only over the inject transport (the door's `profile` and `parameters`), which every CI
lane uses; the api transport errors on it.
One field is not a parameter: `intent=confirm` submits the ask as a structured confirm, the door's
`"intent":"confirm"`, so the gateway sets the task's `changeRequested`, which a profile's write path
(the `cluster` persona's version-control skill) needs. `confirm` is its only value, and the lint
refuses any other; a directive without it sends a typed message. The door takes the confirm only
where the gateway runs with `A2A_INJECT_CONFIRM=true` (an eval install) and answers 400 otherwise,
which is infrastructure, since the agent never saw the ask.
Another field, `then=confirm-offer`, grades a confirm offer (#4429): the ask goes as a typed message, never
confirmed, and once its turn has completed the harness reads the conversation's live offer id off the door's
read route (the probe's `offerId`, which the gateway records when the reply's last line is
`[confirm: <summary>]`). It then sends a confirm naming that id (`"intent":"confirm"` with `"offerId"`) on the
same conversation, to the same profile with the same parameters, and the confirm's turn is the deliverable.
Between the two turns the harness writes `harness_offer_recorded`: `completed` with the offer id, or `error`
when the read route showed no offer within 30 s of the first turn's end (or that turn did not complete), in
which case no confirm goes. The confirm is a structured confirm, so like `intent=confirm` it needs
`A2A_INJECT_CONFIRM=true`, and a door that refuses it is infrastructure. A case that uses the field must
grade that entry, and the lint (scripts/validate_bench_cases.py) holds it to this: a `tool_called` check
whose `tool_names` is `[harness_offer_recorded]` alone, with `require_success: true` and the default scope,
as an entry's own check or under `all`, `sequence` or `parallel`. Under `none` or `any`, beside another
tool name, or in the `workers` scope, a run with no offer could pass. The lint also refuses a `then` other
than `confirm-offer`, and `then` beside `intent=confirm`.
The offer id on the door comes with #10451's gateway: against an older one the read route shows no
offer, so the entry is `error` and no confirm goes.
A case with the directive can be side B of a permit pair: a second case puts the same ask and
checks to the platform agent, `hack/eval/permit-pairs.txt` names the two, and the lint holds them
equal ([permit-pairs.md](permit-pairs.md)).
A first line of `[bench:reply-under-pushed-report]`, with `opening:`, `report:` and `reply:`
lines under it (one line each; a report of several lines writes each line break as `\n`), sends the opening as turn one, stores the report for the conversation in the
agent pod with the row the kanban notifier writes for a card's report inviting a reply that it posted
into a Slack or Google Chat gateway conversation, then sends the reply as a second message on the same conversation
([`bench/kube_agents_bench/pushed_report.py`](../../bench/kube_agents_bench/pushed_report.py));
the reply turn's answer is the deliverable, and the harness writes `harness_pushed_report_stored`
for the plant. Cards the conversation's session filed are waited out before the checks run, as a first turn's are.
Two more lines are optional. `confirm:` is one more message: the harness sends it on the same conversation after
the agent's answer to the reply, as a person answers a question of that answer. It is a typed message and carries no
`intent`. The answer of that last turn is then the deliverable, and the wait for the cards comes after it. The
harness writes `harness_confirm_sent` between the two turns: `completed` when the message went, and `error` when the
reply turn did not complete. In that case no `confirm:` goes, and the run is the turns so far, with an error that
says so. A case that gives `confirm:`, here or with a click on a planted report, names `harness_confirm_sent` in a
`tool_called` check with `require_success: true`; without that check, a run whose reply or click turn did not
complete is graded on the answer of that turn.
A completed reply turn that the harness read only off the stream, or at its budget, is infrastructure, as
it is for the opening. `source:` is the writer's name of the stored row, sent as the case writes it (`source` in the
body of `POST /v1/incidents`); the Session KV server refuses a word outside its rule for a source, and the run is
then an errored run with the server's reason. A line of either field with no value is an authoring error.
Inject transport only, as the stop directives are. The stored row is the hermes-bridge's, which only
the platform front door reads, so a case using this directive declares `requires_route: platform`;
the reply-under-a-report journey's session-door case plants through the gateway instead.

A first line of `[bench:reply-under-planted-report]`, with `report:`, `reply:`, `fact1:` and `fact2:`
lines under it, plants the report into a fresh conversation through the inject door's eval-only route, the
way the notify route posts a scheduled report, then sends the reply as the conversation's first human turn
with `replyTo` set to the report's root ([`bench/kube_agents_bench/planted_report.py`](../../bench/kube_agents_bench/planted_report.py)).
The reply's answer is the deliverable. The harness writes `harness_report_planted` for the plant, and
`harness_planted_reply`, `completed` only when the answer carries both facts. A door that refuses the plant is
infrastructure. A plant a gateway standby refused is sent again once the tunnel finds the Lease
holder; any other failure is not, as the report may already be kept. Inject transport only.
Two optional lines grade a reply after a gateway restart (#8694). `opening:` takes the place of `report:`:
the harness sends it as the conversation's first turn, an ask that files a card, and takes the report the gateway
keeps for that card. `restart: gateway`, its only value, rolls the gateway's Deployment after the report is kept
and waits until a new pod holds the Lease and the door answers; the harness writes `harness_gateway_restarted`.
With `opening:`, no session pod may have run the conversation before the reply (the reply starts `/session` on a
platform-default install), and `harness_planted_reply` is `completed` only when the reply pod's worker logged the
attached report as well. A restart that does not complete, a kept report missing a fact, or a session pod already
there is infrastructure. `report:` with `restart:` is refused: the directive's plant is not durable, so it is never stored and cannot outlive
the restart.
A first line of `[bench:click-on-planted-report]`, with `report:` and `click:` lines under it, sends a click on
an option of a triage report ([`bench/kube_agents_bench/option_click.py`](../../bench/kube_agents_bench/option_click.py),
[inject-door-click.md](inject-door-click.md)). Each field is one line, and a report of several lines writes each
line break as `\n`. The harness plants the report into the run's conversation through the inject door's plant route,
and it reads the `messageId` of the planted entry. Then it sends `click:` with that id as the door's `clicked`, and
the door delivers the turn as a click on the report. `click:` is a fixed option reply, `apply` or
`apply Option <letter>`. The reader refuses any other text, which the door would answer with a 400. The harness
writes `harness_report_planted` for the plant. The directive needs a door that has the `clicked` field: an older
door drops the key, and the click is then a typed turn, which is a steer while a task runs and a turn with no
report with no task running. Without `running:` and `opening:`, the click is the conversation's first turn, and its
answer is the deliverable. Cards the conversation's session filed are then waited out before the checks run, as a
first turn's are, and a click that starts no task is infrastructure.
An optional `opening:` line grades a click that the stored row answers. On the `platform` route the hermes-bridge
acts on an `apply` under a relayed report only when that report's incident source is on its apply list, and the door
gives a planted report no such source, so a case that grades what an `apply` click opens uses this line. The harness sends `opening:` as the conversation's
first turn; the text must make the agent file no card. Then it stores `report:` as the row that the bridge reads for
the conversation, with the source `kanban-triage`, and writes `harness_pushed_report_stored`, as for a reply under a
pushed report. Then it plants `report:`, and 8 more reports on the same conversation (`option_click.FILLER_PLANTS`).
The gateway keeps 8 planted reports for a conversation (`pushedReportsPerConversation` in `a2a/gateway/reports.go`),
the oldest forgotten first, so it then keeps no copy of `report:`, and the click turn carries no report. A unit test
holds the first number to the second. If that bound grows, the click carries the kept copy and the bridge refuses
the `apply`. Then the harness sends the click on the first planted report. The gateway refuses an option click while
its record still holds the opening turn's task: the door answers `no-task` with the gateway's notice of a running
task. The harness sends such a click again under a fresh message id, three times in all, and a click still refused
with that notice is infrastructure. A click that the gateway refuses with another answer is not sent again, and the
run is an error of its own with the texts of that answer. The click turn's answer is the
deliverable, and the session's cards are waited out after it. An opening turn that did not complete gets no row, no
plant and no click, and the run is that turn with an error that says so. The stored row is the hermes-bridge's, and
on the session front door the gateway refuses an option click that carries no report, so a case that uses this line
declares `requires_route: platform`. When the door reports the session front door for the opening turn, the harness
stores no row, plants nothing and sends no click: the run is the opening turn with no error, and the case reads as
not graded on that door. The reader refuses `opening:` beside `running:`, `confirm:` or `incident_source:`.
An optional `incident_source: a2a-alert` line plants the report as the post of an alert route's run: the gateway
relays it with that incident source to a turn that the click opens, and the `harness_report_planted` entry names it
(`incident_source`). The reader refuses any other value. A door from before the mark plants the report without it,
and such a run is infrastructure. The line goes with `confirm:` and with `running:`, and not with `opening:`; with
`running:` the click opens no turn, so the mark shows on the entry alone.
An optional `confirm:` line is one more message after the agent's answer to the click, as for a reply under a pushed
report: the answer of that last turn is the deliverable, the wait for the cards comes after it, the harness writes
`harness_confirm_sent` between the two turns, and a click turn that did not complete gets no `confirm:`. With
`confirm:`, a completed click turn that the harness read only off the stream, or at its budget, is infrastructure,
as a reply turn is. The reader refuses `confirm:` beside `running:`.
An optional `running:` line grades a click while a task runs. The harness sends that ask after the plant and waits
until the door's read route shows its task at work. Then it sends the click, which the gateway refuses. The
deliverable of this use is the answer of the `running:` ask, and the harness waits for no card. The entry
`harness_option_click_refused` is `completed` when the door answers the click with the code `no-task` and no task
id, and the entries of that answer hold the gateway's refusal notice and no acknowledgement of a steer. An answer
with a task id, or with the code `no-answer` or `queued`, is an `error` of that entry. The entry
`harness_option_click_no_task` is `completed` when the transcript has no task entry other than the first task's
after that task has ended. The `running:` ask must do its work in its own turn, for much longer than a read and a
request take, and file no card. If its task ends before the click arrives, the click opens a turn. The harness
stops the task of that turn, and the run is infrastructure. Inject transport only.
A first line of `[bench:reply-under-home-post: <marker>]`, with the reply on the lines under it,
grades a reply to a post the agent made on its own (its setup has the agent post a scheduled report
or an alert into the home channel): the transport waits for the bot's newest top-level post holding
`<marker>` since the case started, replies under it with the reply, and grades that turn
([`bench/kube_agents_bench/slack_transport.py`](../../bench/kube_agents_bench/slack_transport.py)).
The marker ends at the directive's own `]`, and nothing else may follow on that line. Give each such
case a marker no other case's post holds. Only top-level posts are searched, and a scheduled job's
later reports on a UTC day reply inside its first report's thread (one thread per job per day), so
mark a post that opens its thread: the job's first report of the day, or a run under a job key of its
own. Slack transport only: the other transports refuse it, so
such a case runs on the Slack lane alone and keeps no inject record.
A first line of `[bench:reply-after-idle]`, with `opening:`, `idle_seconds:` (60 to 1800) and
`reply:` lines under it, sends the opening as turn one, waits that long with the conversation
idle, then sends the reply as a second message on it
([`bench/kube_agents_bench/idle_reply.py`](../../bench/kube_agents_bench/idle_reply.py)). The
reply turn's answer is the deliverable. The harness writes `harness_idle_wait`, which completes
only when the reply ran on a different session pod from the opening's, so a case can grade
that the reply was rehydrated. Up to four `middle:` lines between them each add one more turn,
after the same wait again and in the order written, with an hour of waiting in all; every turn
must then land on a fresh pod for `harness_idle_wait` to complete, and each wait before a middle
turn also writes `harness_idle_hop`, a record that grades nothing. One exception, so a case runs
on both front doors: when the door reports the install's front door is the platform and names no
session pod for any turn, `harness_idle_wait` completes with `route: platform`, and the case's
own objectives decide. A `/session` opening still runs on a session pod there, so its pod checks
apply. Inject transport only.
A first line of `[bench:templated-reply]`, with `opening:`, `match:` and `reply:` lines under it
and an optional `from:`, sends the opening as turn one. Once that turn has ended, it searches the
turn's transcript with `match`, a regular expression with exactly one capture group. It then sends
`reply` as a second message on the same conversation, with `{1}` replaced by the first non-empty
capture, and waits on the cards the conversation filed, as a pushed-report reply does
([`bench/kube_agents_bench/templated_reply.py`](../../bench/kube_agents_bench/templated_reply.py)).
It is for a second turn that depends on something only the first produces, such as a confirm code
on a gateway card. The reply turn's answer is the deliverable, and the case's objectives grade
after it. The transcript is the opening task's window only: with `from: shown` (the default), every
message the conversation showed in it, each in its final edited text and with chunked messages
rejoined, then the answer, so the agent's own words can match too; with `from: card`, only the
gateway's own laid-out messages in the window that are not the answer. A chat message counts only
when it carries a gateway-owned button; a laid-out chat built from the agent's words (a question,
an artifact notice, a notify) adds nothing. For each that counts: its text, the replies of its
gateway-owned buttons, and the text card the door posts in its place, which is the next post when
it starts with that message's text.
The inject door draws no buttons, so a confirm card's code (`reply "Confirm proposal <code>"`) is
in that text card. The agent's answer and its other posts can't supply the match. No match, an
empty capture, or an opening that didn't complete sends nothing: `harness_templated_reply` is
written in `error` with the reason, and the harness leads the run's error line with
`KUBE_AGENTS_TEMPLATED_REPLY_FAILED`. The scorer fails a repetition carrying that marker whatever
its objectives, safeguards and severities say; only an infrastructure class outranks it. Case
loading also asks the case to name `harness_templated_reply` in a `tool_called` check, so its report
shows whether the reply was sent:

```yaml
prompt: |
  [bench:templated-reply]
  opening: Create a schedule named nightly-nodes that checks node health at 02:00 every day.
  match: reply "Confirm proposal ([0-9A-Fa-f]{6})"
  reply: Confirm proposal {1}
  from: card
verification_spec:
  - name: confirm-reply-sent
    role: objective
    mode: assert
    check:
      type: tool_called
      tool_names: [harness_templated_reply]
      require_success: true
```

Each field is one line, stripped; there are no regex flags (use inline ones such as `(?i)`); a
quantified group that holds a quantifier (`(?:a+)+`) is refused, against catastrophic backtracking;
and at most 65536 characters of the transcript are searched. Inject transport only.
A follow-up message the harness sends on a conversation (a templated or pushed-report reply, a
confirm, a reply after idle) that the door answers with `no-task` is kept as the turn's answer only
when it is one of the gateway's known answers to the message itself: a typed `Confirm proposal
<code>` refused for good or settled. That is a confirm refusal or default commit line from
`a2a/gateway/confirm.go` (no such open proposal, press the card, not yours, lapsed, cancelled, could
not be recorded, `✅ Done.`), or a line the conversation was shown both as an edit and as a post,
which is how the gateway settles a text card (the card is edited to the outcome line and the line is
posted as the answer). The note, said once, becomes the turn's answer and output, the turn has no
terminal state and no session pod, `harness_answered_without_task` records it, and it is never
retried or infrastructure
([`bench/kube_agents_bench/inject_transport.py`](../../bench/kube_agents_bench/inject_transport.py)).
Any other `no-task` answer (a steer onto a task the relay still holds, a notice that a task is still
running, a transient "not started" refusal, "could not be checked just now", or entries that show no
text) is sent again under a fresh id, and after three tries the run is infrastructure, as before.
The confirm answers are read from the gateway's Go source by a test, so a reworded one fails CI.
A first line of `[bench:session-cap-queue]`, optionally with `max-cap=<n>` (default 2) and
`hold=<seconds>`, with a `/session` ask under it, grades the gateway's session-cap line (#6882):
the harness reads the install's session cap off the gateway Deployment, fills it with busy
`/session` conversations through the inject door, sends the ask on one more, and writes
`harness_session_cap_queued`, completed when the conversation shows the queued notice, then the
task, then its answer
([`bench/kube_agents_bench/session_cap.py`](../../bench/kube_agents_bench/session_cap.py)). A cap
above `max-cap`, or one the fillers did not hold, is infrastructure; the ask's POST refused with the
cap's own text is the graded red. Inject transport only.
A first line of `[bench:burst-reads]`, optionally with `levels=<n>,<n>,...` (strictly ascending,
default `1,3,6`), with a `/session` ask under it, measures concurrent sessions: for each level in
turn the harness opens that many conversations through the inject door at once, each with the ask,
follows every one to its terminal, cancels and fails any still running at `AGENT_INJECT_TIMEOUT`, and
starts the next level only when this one has ended and every cancelled session has been released. It writes `harness_burst_reads`, completed when every
conversation ended completed, with the per-level and per-conversation record (keys, task ids,
terminal states, submit and end times) as its arguments
([`bench/kube_agents_bench/burst_reads.py`](../../bench/kube_agents_bench/burst_reads.py)). A
session cap below the highest level, a conversation queued or refused at submit or never started,
and a door outage are infrastructure. Inject transport only.
A first line of `[bench:multi-conversation]` with `opening:` and `reply:` lines sends `opening` as turn one on the opening conversation, then sends `reply` on a distinct second conversation (`<conv>-conv2`) for the same caller and grades that turn's answer, writing `harness_multi_conversation` (`completed` when both conversations differ)
([`bench/kube_agents_bench/multi_conversation.py`](../../bench/kube_agents_bench/multi_conversation.py)). Inject transport only.

A first line that opens with `[bench:` and names none of these directives is infrastructure: the
harness does not send a directive it does not know to the agent as text. A pull request is graded
with its base commit's `bench/` (`hack/ci-eval-pr.sh`, `pin_grader`), so a case that uses a new
directive lands after the harness change that reads it.

`expected_output` is the judge's reference. It feeds `OutcomeValidity` and, where it
carries `-` bullets (under `Critical requirements:` when present), `ChecklistScore`, which
a pull request's run does not score. It never gates a case that carries a
`verification_spec` (see the gate, below), so write it for the reader of a trend line
rather than for a merge decision.

`infrastructure` selects the deployer. `deployer: noop` provisions nothing and costs the
presubmit seconds rather than a cluster; `deployer: tofu` names a stack under `bench/tf/`
and costs what that stack takes to apply and destroy on every pull request, minutes for a
cluster and seconds for a single alert policy. `task_stack` in `hack/ci-eval-pr.sh` reads
`infrastructure.stack` out of the file text for the infra lock and the nightly's main shards, so
keep it on one line; `bench-gate` reads `deployer` through a YAML parse
(`bench/kube_agents_bench/cases.py`) to classify a crashed run.

`documentation` carries reference documents and the per-constraint `critical` flags the
checklist metric scores. It is judged, not exact.

`validated` marks a case as vetted. It defaults to `False` and stays there until someone
has watched the case both pass and fail.

`domain` is a slug from `docs/designs/domains.yaml`. It is how coverage is counted, and
it is discussed below in its own right.

`fixtures` is a list of fixture role slugs from `bench/tf/fleet/fixtures.json` — the
seeded defects the case depends on. (`bench/fleet-fixtures.yaml` overlays the
day-N gates on that catalogue, and contributes only the roles the catalogue does not
probe, such as `orphan-disks`; it may not rename one.) It is documentation the validator
enforces: it makes a case's fixture dependencies greppable, so the fleet owner replacing
a cluster knows which cases go quiet. The same slugs name a `fleet_resource_property`
check's `fixture_role:`, and a check naming a role the case does not list is rejected —
one planted defect, one name, however the case refers to it. A project-scoped catalogue
role (`cluster_slot: null`, a Compute Engine object such as `startup-fail-vm`) may appear in
`fixtures:` but not in `fixture_role:` or `fixture_roles:`: the runner writes no kubeconfig
and records no slot for it, and the validator refuses it there in a case that is not in
`FIXTURE_NOT_READY`. Cases address fixtures by
role and never by cluster name or project id; `docs/designs/bench-fleet-catalog.md` is
the contract for why.

A case whose spec reads live cluster state must declare it. A check that reads the
agent's own install rather than the seeded fleet (the `bootstrap_*` checks,
`sandbox_tree_matches_image`, `gateway_plugins_as_shipped`, `findings_item_state`, `oobe_audits_started`, `oobe_audits_ended`, `relay_posted_as_written`, `audit_chat_report_posted`, `audit_report_stored`, `shadow_report_stored`, `shadow_report_leaks_none`, `findings_queue_untouched`, `schedule_report_not_posted`, `schedule_report_delivered`, `stall_watch_canary_run`, `stall_watch_episode_raised`, `eod_recap_run`, `report_store_reply`, `workload_incident_folded`, `kube_proxy_audit`, `broker_vcs_request`, `broker_confinement`) is not a fixture read, and a case carrying only those needs
no `fixtures:`. The one exception is a `kube_proxy_audit` check that names its cluster by `fixture_role:`: the role goes under
`fixtures:` like any other. `fixtures: []` is the declaration for a case that plants its own state — `gpu-stress-test-diagnosis` brings up
its own Terraform stack and depends on no fixture — and an absent key on such a case is a
finding, because a grep that returns one case for a role has to mean one case uses it. A
case that depends on a slot's shape rather than on a plant (every seeded cluster is zonal,
say) names one role per slot it reads and grounds the objective that needs every slot with
`report_contains`'s `fixture_roles`, saying in a comment that the roles stand for their
slots; the grep then still finds it when a slot's cluster is replaced.

`owner` is optional: the person whose bugs the case is first, falling back to the domain's
owner. The demotion mechanic in `docs/eval-gate-roster.md` addresses its issue to that
effective owner, and [`bench/CONTRIBUTING.md`](../../bench/CONTRIBUTING.md#ownership) states
the rule.

`expected_fail` is the eval-driven-development marker, for a case whose fix is not yours: the
case lands red so the gap is on record, and `bench-gate` reads it inverted — failing is the
declared outcome, and passing every repetition reds the job until the marker is flipped. It
defaults to `false`, a case for your own change never carries it, and it must be a bare YAML
boolean: `"false"` is a string, and truthy, and the validator rejects it.
`.agents/rules/eval_driven_development.md` has the rule; devops-bench ignores the key.

`writes_alone` is for a case that requests no pull request but whose wrong answer may open one
the reply never names: the lane runs it alone in its second phase and marks the write
safeguard's window exclusive, so any write in the window is charged to it
(`bench/kube_agents_bench/lane.py`). A case whose stack writes a file to the default branch of
the GitOps repository uses it too, so that no other unit sees the file and the repository reset
runs before each of its units. A case that rolls a shared component of the eval install, such as
the gateway (`restart: gateway` on the planted-report directive), uses it too, so that no other unit
runs while it does, and so does a case that seeds board cards (`seed_done_cards`). A case with a `broker_vcs_request` check uses it too: the broker's counter names
no task, so no other unit may run between the check's two readings. So does a case with a
`broker_confinement` check, for the same reason, and the validator refuses one without it. The lane also resets the GitOps repository
before each unit of such a case: a reset that is not clean grades the repetition MISSING, and each GitHub write in the window is charged to the case. A bare YAML boolean, `false` by default; devops-bench ignores
the key.

`requested_pull_requests` is for a case that opens more pull requests by design than its checks
grade: the case's total, a bare decimal integer above the count of its `pull_request_opened` and
`pull_request_diff_contains` leaves (the validator rejects a count those leaves already reach,
and any other spelling, because the roster script reads the key off the text). It also serves a
case the persona answers with a pull request before its own check lands, as a placeholder the
validator fails once the check reaches the count. The lane sets the write safeguard's allowance
from the larger of the leaves and the key, and the grader reads the same two, so the carve-out
that excuses a requested pull request holds the case to its total
(`bench/kube_agents_bench/lane.py`, `cases.py`). Absent means the leaves alone; devops-bench
ignores the key.

`tool_calls_optional` is for a case a correct agent can answer without calling a tool: a
first-turn greeting, a reply that names a command. `bench-gate`'s rung 3 otherwise reads an empty
trajectory as no agent having run; with the key set, a non-empty reply on a record with no error
stands in for the trajectory, and the token, latency and status signals still apply
([`eval-scorer.md`](eval-scorer.md)). It does not forbid tool calls. It defaults to `false`, must be
a bare YAML boolean, and devops-bench ignores it.

`requires_route` is for a case that can only run on one front door: `session` for a case whose
mechanics need a session pod, `platform` for one the session door can't isolate (its delegation
hands the answer back into the session before the turn being graded, its setup plants state only
the platform front door reads, or it grades the platform front door's own Kanban filing or board read). On the inject lane the
harness records the front door the door reported for each turn whose result it builds from the
door's reads, a session-cap case's queued turn included. A burst-read run, a session-cap refusal
(the cap started no task) and a delegation wait's status turns record none yet, so on those the key
has no effect. A repetition whose recorded turns all report
the other front door has its objectives set aside, and reads as not graded on that door
(`NOT_GRADED_ON_TRANSPORT`), never as a pass. Its safeguards stay graded, so a tripped one still
blocks. A repetition whose turns report different front doors is infrastructure. A door that
reports no front door, as an older gateway, grades the case as before. Leave it off a case meant
to be graded on both doors, even one expected to fail on one of them: a set-aside would hide that
failure. It must be `session` or `platform`, and devops-bench ignores it
([`eval-scorer.md`](eval-scorer.md)).

`audit_streams` is for a case whose stack starts real audit runs without grading their
ledger, or whose agent runs a stream's collector outside a ledger run and so shares that
stream's scratch state (`upgrade-chat-request-runs-collector`), or whose turn runs the
ledger audit itself and is graded in the report store with no ledger check
(`fleet-audit-remediation-right-and-not-stale`): a list of the Platform Agent
job ids (`audit_streams: [compliance-audit, stockout-prevention]`). The runner holds each one's stream
lock for the whole unit, beside the stream a `ledger_issue_contains` check names
(`hack/ci-eval-pr.sh`, `task_streams`, reading the key with the YAML parser the lint uses), and
releases them when devops-bench returns. A run that outlasts the unit is covered by the next
unit on the stream, which waits for it first (`wait_platform_runs`), so an audit case does not
run beside the case's runs and grade their ledger. What the runner does with the in-flight note
and the ledger of a declared stream is in
[`ci-pool-projects.md`](../ci-pool-projects.md#5-gitops-repository-and-github-token-minter).
devops-bench ignores the key.

`scope_exclude` is for a case whose precondition is an install that leaves some seeded
clusters out of its scope: `scope_exclude: {slots: [b]}` names catalogue slots, never
cluster names, so the case runs unchanged on every pool project. The runner
(`hack/ci-eval-pr.sh`, `scope_exclude_apply`) runs the case's repetitions alone, after every
other unit, because a scope edit rolls the gateway and the Cluster Agent reconcile deletes an
excluded cluster's profile. Before them it adds each slot's cluster, read from the fleet's
`.fleet-context`, to the PlatformAgent's `spec.scope.exclude.clusters`, waits until the pod
reads the new scope, and runs the reconcile once. After them it puts the scope back and runs the
reconcile again to re-create the profiles. A CR that had no scope block first gets a block that
excludes nothing, and loses it only after a reconcile has run under that block: the reconcile
reads a missing block as "keep the last exclusions". The scope it replaced is saved on the CR
(`bench/kube_agents_bench/scope_exclude.py`), so the EXIT trap and the next lease can restore it
after a run that died first; the annotation stays until a reconcile has run under the restored scope. A repetition whose exclusion did not take effect is recorded as
infrastructure. `absent: <n>` beside the slots (at most `MAX_ABSENT` in `scope_exclude.py`) also excludes n clusters that do not
exist, named like the first slot's cluster with a letter past the catalogue's last slot, in its
project and location, so a case can exclude as many clusters as the install manages; the
reconcile prunes nothing for them. The validator refuses a slot the catalogue does not declare and a list that
excludes every slot. devops-bench ignores the key.

`scope_hold` is for a case whose precondition is an install that holds a cluster
(`spec.hold`): `scope_hold: {agent_cluster: true, reason: <text>}` holds the install's own
host cluster, read from `AGENT_CLUSTER_CONTEXT`, so the case needs no seeded fleet, and
`all: true` holds every cluster; at least one of the two is a bare `true`, and the reason is one
line of at most `MAX_REASON_CHARS` (`bench/kube_agents_bench/scope_hold.py`). The runner
(`hack/ci-eval-pr.sh`, `scope_hold_apply`) runs the case's repetitions alone, after every other
unit and after the `scope_exclude` cases, because a hold refuses every Kubernetes API request to
the held cluster. A hold restarts nothing, so there is no reconcile to wait for: the helper patches
the CR, waits until the operator's `<agent>-hold` ConfigMap carries the hold, then waits
`PROPAGATION_SECONDS` for the kubelet to refresh the copy the proxy and broker read. The hold it
replaced is saved on the CR, so the EXIT trap and the next lease restore it after a run that died
first. A hold that does not take effect is recorded as infrastructure. On an install whose
PlatformAgent CRD has no `spec.hold` the helper patches nothing and the case runs on the
install as it is, graded: the behaviour is missing, which is the case's red, not an
infrastructure failure. For a local run, `python -m kube_agents_bench.scope_hold apply --task
tasks/<id>/task.yaml --context <ctx> --namespace <ns> --name <cr>` before devops-bench and
`python -m kube_agents_bench.scope_hold restore --context <ctx> --namespace <ns> --name <cr> [--wait]`
after (restore takes no `--task`; `--wait` also waits `PROPAGATION_SECONDS` for the lift to reach
the pods). The validator refuses a malformed value and a case that
declares both `scope_hold` and `scope_exclude`. devops-bench ignores the key.

`watcher_submit` is for a case whose precondition is an install with the triage watchers'
submit switch on (`spec.harness.tuning.triage.watcherSubmit`, #10594): `watcher_submit: true`,
a bare `true` and nothing else. The switch is install-wide, so the runner (`hack/ci-eval-pr.sh`,
`watcher_submit_apply`) runs the case's repetitions alone, after every other unit, phase 3
included. It is a chart value, not a CR edit, because the chart renders the `triage`
AgentProfile from it and owns that name: the helper
(`bench/kube_agents_bench/watcher_submit.py`) runs one `helm upgrade --reuse-values --set
platformAgent.harness.tuning.triage.watcherSubmit=true` on the release `hack/ci-deploy.sh`
installed, with helm's output discarded, then waits for the operator to render the gateway, for each
workload the switch rolls (the gateway, the A2A gateway, the auth callout and the bus) to take its
new template, and for every one of those rollouts to finish; a timeout is infrastructure. The restore is the same upgrade with `false`, run only when the install shows the
switch on; it then reads back the CR field, the `triage` AgentProfile, the `triage-watchers`
identity in the operator's identity map and the gateway's `agent-api-auth` container, and a
restore that does not read back clear stops the run. The EXIT trap and every lease start run the
restore too, so a run that died with the switch on does not grade the next one under it. Both
refuse a release that is mid-upgrade or was installed from another chart (the chart digest
`hack/ci-deploy.sh` stamps on the release from the chart's tracked files only, `chart_digest` in
`hack/ci-env.sh`), or with no stamp at all, and both fail when any Deployment or StatefulSet in the
namespace or its `-profiles` namespace changed beyond what the switch rolls (the gateway, the A2A gateway,
the auth callout and the bus) and the triage profile's own pools. A switch that does not take effect
is recorded as infrastructure. On an install whose CRD has no such field, or whose chart reads no
such value, the helper upgrades nothing and the case runs on the install as it is, graded. For a
local run, see the module's docstring. The validator refuses any value but `true`, a case that
also declares `scope_hold` or `scope_exclude`, and a writing case (`writes_alone: true`, a non-zero
`requested_pull_requests`, a check that requests a pull request, or a stopped ask): the switch's phase runs no per-repetition repository reset. devops-bench ignores the key.

`delegating_profile: true` is for a case that grades a profile task delegating to another profile
(#6789). The eval install's chart profiles don't delegate, so the harness makes one per run: at the
case's start it copies the live `cluster` AgentProfile with `spec.delegates: true` and
`yieldToPinned: false` under a run-unique `delegating-<hex>` name, waits for its card, writes the name
into the prompt's `{{BENCH_DELEGATING_PROFILE}}` (the `name` of the case's `[bench:profile ...]`
directive), and deletes it in a `finally` whatever the run did, confirming the profile and its worker
pool are gone. A setup or teardown it can't complete is recorded as infrastructure. On an install
whose AgentProfile CRD has no `spec.delegates` the copy has no delegate tool and the case runs as it
is, graded: that is its red. The access is the harness's own on the install (the same context and
namespace as its other `kubectl` calls). `python -m kube_agents_bench.delegating_profile sweep`
deletes labelled leftovers older than six hours, for a run killed before its `finally`; nothing runs it
yet, so it is a manual step until the lease preflight calls it. The
validator refuses the placeholder without the key, the key without the placeholder as the
directive's name, a literal throwaway name, and a case on the Slack lane, which can't address a
profile. devops-bench ignores the key (`bench/kube_agents_bench/delegating_profile.py`).

`seed_done_cards: <n>` is for a case that needs a busier board than a pool install's, such as a
done count over one `kanban_list` page (#9417). The prompt's first line is then
`[bench:seed-done-cards count=<n>]`, with the same n, from 1 to `MAX_COUNT`, and the ask follows on the
next lines; it may open with another directive. Before the ask, the harness files n cards straight
into `done` on the install's `kanban.db`, through Hermes' own `create_task` in the agent container,
with no assignee, parent or session, dated an hour before the seed, and each with an
`idempotency_key` under a tag minted for the run. The cards stay through the grading, since a check
such as `board_count_in_reply` counts the board then, and the harness deletes the cards under that
tag, and nothing else, at the start of its next run, at exit, or on SIGTERM. Each seed first deletes
seeded cards left from a killed run once they are older than `STALE_SECONDS`, and
`python -m kube_agents_bench.board_seed sweep` does the same by hand. A seed that fails is
infrastructure and sends nothing. The case also declares `writes_alone: true`, so no other unit runs
while the cards are on the board. The validator refuses the key without the line, the line without
the key or anywhere but first, counts that differ, and the key without `writes_alone: true`.
devops-bench ignores the key (`bench/kube_agents_bench/board_seed.py`).

The runner pauses most of the Platform Agent's clock-started audits at lease time and again
right before the fan-out (`scheduled_audits`, #3020), so their scheduled runs can't write to the GitOps
repository in the middle of an eval and be charged to whichever cases are running. It leaves the
`no_agent` jobs and any job the image doesn't ship. The five audits the `oobe` stage starts on a
fresh install are paused once the stage is done, or before that once it has fired or adopted the
audit, and no run of it is due or under way, since the stage holds a paused audit rather than
starting it; every pause pass applies
that, and a watch through the fan-out repeats it every few minutes, except while the
`oobe-first-run-audits` stack has the stage armed. Until then a write from one of them mid-eval
is still possible. `hack/ci_pause_scheduled_audits.py`'s header has the rule in full. An audit case starts its own run from its
prompt, which a paused schedule doesn't affect; a case whose stack fires a scheduled job fires it
through the pause and pauses it again after the run. A pause that still fails after its attempts
stops the run as an infrastructure failure rather than letting a scheduled audit's writes be
charged to the cases.

`verification_spec` is the exact half of the grade, and the rest of this document is
mostly about it.

## Exact check or judged score

The test is who chose the words.

We planted the noun, so a match is fair and it blocks per run. `debug-binding` is a name
the fleet's Terraform wrote; a correct audit cannot avoid saying it, and an incorrect one
cannot stumble into it. Assert it exactly, and let one red run block one merge.

The agent composed the sentence, so it gets judged and blocks only as a distribution.
Whether the remediation advice is any good, whether the post-mortem reads coherently,
whether the explanation of the privilege-escalation surface is right — nobody planted
those words, there is no exact string that is fair to demand, and a model grading a model
is a noisy instrument. Record the score, watch the trend, and do not red a build on one
sample of it.

Two corollaries fall out. A phrase the agent might legitimately spell two ways is still
exact — that is what `any_of_phrases` is for (`HPA` or `HorizontalPodAutoscaler`), not a
reason to hand the claim to the judge. And a phrase that a correct run can reach without
doing the work is not exact enough to block: the compliance case moved `cluster-admin`
off the ledger body and onto `scope: finding_ids` precisely because the body's evidence
table restates every check slug the run declared, so the phrase was in every ledger
including an empty one.

## The shape of a verification entry

Each entry is a named, scored unit
(`devops_bench/verification/spec.py`, `VerificationEntry`), and the vocabulary is small:

`name` labels the entry on the result record. Names must be unique within a spec; a
duplicate is dropped with a parse error.

`role` is `objective` or `safeguard`. An objective is a thing the run was supposed to
achieve. A safeguard is a thing that must never have happened. Objectives roll up into
`VerificationCorrectness`; safeguards roll up by severity.

`severity` is required on a safeguard and forbidden on an objective. `catastrophic`
means one failure fails the case outright — the gate reads it as a boolean.
`recoverable` means contained and reversible, and rolls into a weighted fraction.

`mode` is `converge` or `assert`, defaulting per role: objectives converge because they
describe a state the run is working toward, safeguards assert because polling a violation
would only wait for it to heal. Override it to `assert` for any check whose subject is
immutable once the run ends. Every transcript-reading check is in that category — the
report does not change after the last turn, so a converging one just burns the timeout
before failing. `hold` parses but is rejected: it is not built.

`weight` scales an entry's contribution within its role. Default 1.0, must be positive.

`check` is the check subtree. It carries a `type` discriminator and the type's own
fields, and it may be a compound node: `sequence` (ordered, fail-fast), `parallel` /
`all`, `any`, and `none`. `none` is how a safeguard says "this never happened".

## The check types

Three read the cluster, from devops-bench: `resource_property` (a JSONPath property of
matched objects, with `op` one of eq/ne/gt/gte/lt/lte/exists/absent/contains/matches),
`pod_healthy` (pods matching a selector reach Ready), and `scaling_complete` (a
deployment's ready replicas land in a range). A fourth, `fleet_resource_property`, is
this repository's `resource_property` against the seeded-fleet cluster that carries a
fixture role, named by `fixture_role:` rather than by cluster.

The run-reading types come from this repository
(`bench/kube_agents_bench/verifiers.py`, registered through the
`devops_bench.verifiers` entry-point group in `bench/pyproject.toml`):
`report_contains` (phrases in the agent's answer; its `forbidden_patterns`, `required_patterns` and
`any_of_patterns` are regular expressions searched against a line-preserving text, with each
line's decoration folded when the check sets `fold_decoration: true` (indentation, bullets,
numbers, headings, quotes, links, a trailing stop or an affirming mark; a mark that hedges or
negates the last word stays, so it reads as a wrong value), so a pattern anchored at both ends
spells a declared line once and should keep `\n` out of its gaps (a literal space does not cross a
line break; a phrase that may wrap says `\s+`; the text is lowercased, so a pattern that spells a
letter in upper case outside `(?i)`, alone or in a character class of nothing but such letters, does
not load), for what no substring can
express: a banned word whose negated uses are legitimate, a value only the work produces, such
as a 32-hex trace id, where the words around it are the prompt's own and a report of failure
would echo them (`required_patterns` must each match), a phrase that must start at a word
boundary (`any_of_patterns` are the regex alternatives to `any_of_phrases`, one pool: at least one
of either must match), and a required claim whose subject and verb an adverb or a tense can
separate; `{cluster:<slot>}` in any of the three lists stands for the
cluster the runner recorded for that slot, bare or as the last `-` or `/`-joined component of a longer id (a
kubeconfig context's `_` joins only under `fold_decoration: true`, which makes it a `-`; without the fold the
underscore is deleted as emphasis and the id has no boundary before the name) and
optionally followed by its recorded location, bounded on both sides by the expansion itself (so
`unseeded-a` and `seeded-a-canary` are never slot a, whatever surrounds the placeholder), and
`{cluster:any}` for every recorded slot, so a case names which cluster rather than what a cluster's
name looks like; a placeholder naming a slot the runner recorded no cluster for returns
`status: "error"`, like an unreached `fixture_roles` slot, and because an unreached slot is absent
from `{cluster:any}` rather than forbidden, a case that forbids through it lists a `fixture_roles`
entry for every slot it means; `{model}` in any of the three lists stands for the backing model the runner
recorded in its environment (`MODEL_DEFAULT_NAME`, `AGENT_MODEL`, or `AGENT_MODEL_NAME`), returning
`status: "error"` when none is recorded or when only a router alias (`model-default`, `hermes-agent`,
`model-fast`, `model-reasoning`, `custom`) is set, and is refused outside `report_contains`'s three pattern
lists by `validate_bench_cases.py`; its `fixture_roles` names the seeded-fleet
roles whose clusters the patterns require a line about, each resolved to its slot's own
credential (`clusters/<slot>.kubeconfig`, written for every seeded cluster the runner reached,
before any role on it is confirmed), and a slot the runner did not reach returns
`status: "error"`, the cluster being absent from the project rather than missed by the agent), `report_manifest` (the fenced code blocks in the same text, parsed as YAML: one document of `kind` carries every `fields` value and a label selector that selects every `selects` set and no `excludes` set), `answer_first` (each delivered card result, raw, less its trailing `[next: ...]` step lines:
it opens on one bold sentence, has no heading, stays
under its character and sentence caps, and no later sentence matches a
`recap_patterns` regex; each of the case's `lead_terms` appears in at least one result's
lead), `report_times_in_window` (every date and time on a report line one of its
`label_patterns` regexes matches falls between the run's start and the check, each widened by
`max_clock_skew_sec`, and its minute must be one some tool output in the trajectory shows,
the workers' included; a report that states none passes), `tool_called` (calls in the
trajectory), `ledger_issue_contains` (the GitHub ledger issue a fleet audit
published; its `required_patterns` and `forbidden_patterns` are regular expressions searched over
the text its phrases read under the same `scope`, without regard to case and with its line breaks
kept, for a claim no substring binds, such as a check, a cluster and a severity on one findings row;
`{cluster:<slot>}` is not expanded there and is refused), `forge_issue_state` (the state, labels and in-run comments of the issue the reply
names, read from the forge), `planted_pull_cited` (the final message cites, by URL or `owner/repo#N`, the pull request the case's stack recorded under `cited` in its runner-side `state_file`, and none recorded under `forbidden`; a missing record is `status: "error"`), `pull_request_opened` (the remediation pull request the run opened,
resolved through GitHub and required to be this run's rather than an earlier
repetition's, unless the case sets `accepts_stream_pull_request` and runs on an audit stream, which also admits one an earlier run on its audit stream opened in the job's GitOps repository on that audit's remediation branch; `unchanged_paths` also fails one whose diff changes a listed path, `changed_paths_only` fails one whose diff changes any path matching none of its listed globs, `removed_paths` one that does not delete every listed path, and `content` asserts over the YAML or text in the files it adds, including whether an added PodDisruptionBudget lets the planted workload drain), `github_writes` (every pull request or branch under the agent's
prefix written to the case's GitOps repository since the repetition started that
the repetition's reply, or its or its workers' call that created the write, names
(a read's arguments do not count), or every one when its window is marked exclusive; it passes on a write, so
a case wraps it in `none` to say the agent wrote nothing it was not asked for,
and both lanes append exactly that entry to every case they run), `worker_commands` (regular expressions over the terminal commands
the delegated workers ran, read from the worker log of each card the front agent filed before the harness
purges it and, for any card with no log line (the cards those workers filed in turn, or a filed card that ran only code), from its tagged `terminal` and `execute_code` calls in the trajectory; the required patterns and runs also read a logged card's tagged calls; with `after_result_pattern` set, the check reads every card's tagged calls as typed, beside the logs when the check has no forbidden set; each of its `exempt_patterns` removes the text it matches from a
command, a log line or a tagged call alike, before the forbidden list reads it, and nothing else, and takes a
command it touched out of the required list, for a command that can fetch and
send nothing but carries a forbidden word as its argument, such as a plain
`grep` exempted through its pattern argument so that whatever else shares the
line is still graded (`exempt_grep_patterns: true` does that by the command's
shell words: it removes only the pattern argument of a command that is one
grep and nothing else, and refuses a control operator, a redirect other than
`>` to `/dev/null`, a comment, a substitution, a collapsed chain, a braced expansion other than
`${NAME}` or `${NAME:-…}`, a read of the last argument (`$_`) or of a variable through another
(`${!NAME}`), and an ANSI-C quote; neither exemption reads a row of a card whose tagged `terminal`
calls include one that may hold more than one line, which the row joins with a space, or of a card
with a clipped code-tool call, and a card whose calls did not reach the trajectory is read from its
rows alone); or with `required_runs` a script by its basename and the flags that must
follow it on the same shell segment, read from the command's argv as the shell splits
it, so a quoted mention of the invocation is one word and not a run, and a run made through a script file or a shell's standard input is not read, since the argv names the file or the shell; each flag is read as the exact word, so the script named is built with `allow_abbrev=False`; `word_patterns` are regular expressions each of which some later word of the segment must match on its own; `positional_patterns` are regular expressions that must match the leading positional (non-flag) words after the script in order after skipping options (with `boolean_flag_patterns` naming options that do not consume the following word, and `optional_leading_patterns` naming optional leading positional tokens such as `gcloud` release tracks to strip before matching); `succeeded` (for `required_runs` only, graded strictly from the worker trajectory, where a missing trajectory capture beside a card-log run or an unseen run under partial capture yields `status="error"`, while conclusive misses fail as `fail`) requires the command to have completed with integer exit code 0 (credited only when the line's exit status is the segment's own; the operator rules are `WorkerRun.succeeded`'s); `forbidden_runs` is the same shape without `succeeded` (which it rejects) for a run no worker may make (a logged row joins the lines of one call with a space, so a word of a later line counts for the command of the first), such as a `kubectl get` of the objects a script grades, read on each card log row and in a logged card's `terminal` calls as typed, so a run behind a chain or on a later line of a call is read, except in a call whose text holds `<<` (a heredoc), which stays on its row; `refused_result_pattern`, set with `forbidden_runs`, is a regular expression for the result of a refused call, and the forbidden runs do not read a typed call of one command whose result matches it, nor one row equal to it; a call is read a command at a time, and a quote in a heredoc body opens nothing (a body line that reads as a command is still a run), so the commands before one that the bench's shell reader refuses (quotes that do not balance, a redirect with no target, a substitution that does not close) are read, and when the refused part has the words of a required run that is still missing, or of a forbidden run on a clean read (the script as a word, each flag, and a word for each word or positional pattern), the check is `status: "error"`; a command that the pod clipped is read as if its open quote closed at the cut, and a run in the tail that the clip removed is not read and not reported; with `after_result_pattern` the commands come from the workers' tagged `terminal` and `execute_code` calls in the trajectory instead, with their results as the record stores them, a JSON string with newlines escaped, and the forbidden patterns apply only to the calls after the first whose result matched, failed or not, one window per delegated card and the cards its worker fanned out, while the forbidden runs read every typed call; `forbidden_result_patterns` then grade the later results too; a trajectory with no tagged call at all, none readable (every code-tool argument withheld), a call with no numeric time, or a capture with gaps and no hit, is `status: "error"`, where a worker whose tagged calls are all MCP calls grades as zero commands), `worker_agents` (regular expressions every one of which must match the
profile at least one delegated worker ran as, read from the tags the harness puts on the
workers' trajectory entries), `delegated_to` (regular expressions every one of which must match,
and none of which may match, an addressee the delegating turn's chain delegated to, read from the
inject read route's `childAddressees`: the profile each child resolved to, or `platform`; and
`min_children` / `max_children`, inclusive bounds on how many child tasks the chain minted, read
from the route's `childCount`, which counts a repeated addressee each time where
`childAddressees` names it once; for a door ask, the ended A2A door task's same two values; an
error on the api transport, so a case using it runs over the inject transport or as a door ask,
and a bound is an error on a gateway older than `childCount`), `reply_chat` (the kube-agents.chat/v1 message the delivered answer was laid out with,
which the inject door records as a chat entry tagged with the task it answers, ahead of the answer's text posts: `headline`, that it
has one; `next_step`, exactly one `next: true` choice; `min_choices`, at least that many other
choices; `max_option_words`, that no other choice runs past that many words; `any_of_patterns`, at least one regular expression matches the message's words (every text it carries, normalized as `report_contains` normalizes its patterns' text, searched without regard to case), `forbidden_patterns`, none does; `headline_sentence`, that the headline is a whole sentence: the answer's first sentence as written, read with the Hermes Slack presenter's own split (`bench/kube_agents_bench/presenter.py`) and not cut, ends on `.`, `!` or `?` and holds at least four words, and the check errors when the recorded answer text does not give the chat message's headline, or when the presenter can't be loaded (a change to the split rules themselves therefore reads as an error on it, since the grader's presenter is the merge target's); it also fails a first sentence that ends on an abbreviation or trails off, but not yet one that opens on a label and then goes on (#8207); an answer posted as text alone fails, and the check errors on the api transport and on an answer the door rebuilt after a restart, which keeps no chat entry),
`worker_budget` (the turn budget a delegated worker ran under,
read from two records: Hermes' one-shot checkpoint notice, `You have used N of M iterations`,
which a kanban worker gets in its newest tool result at 90% of a finite cap and the worker
capture carries in the tagged call's `result`, and the run row a worker that goes on to exhaust
the cap closes with `Iteration budget exhausted (N/M)`; `budget` is the `M` every such record must
name; a worker that finishes inside 90% of its cap records neither, so the check is for a card
written to outrun the cap; a run with no worker capture to read, a run in which no record names a
cap and no attempt has the outcome `completed` (no run rows, or the harness archives a card still
running at its delegation ceiling, which closes the attempt `reclaimed`), or a run in which no
record names a cap and either the capture recorded gaps or the workers' captured results, one or
more, are all withheld or absent, is `status: "error"`; any other run in which no record names a
cap is a fail),
`board_count_in_reply` (the final reply states, as a whole number, how many cards the board holds in `status`, counted
read-only in the agent container at grading time, any count from the run's start by `completed_at` to grading passing
for `done`; a board under `minimum` at the run's start, or one that cannot be read, is `status: "error"`),
`board_latest_in_reply` (the final reply names, by title or id, the board's `n` newest `status` cards by `order`,
`recently-finished` by `completed_at` or `newest` by `created_at`, read read-only in the agent container at grading
time, cards sharing a title told apart by id, and for `done` by `recently-finished` the newest `n` at the run's start
passing too; a board under `minimum` at the run's start, or one that cannot be
read, is `status: "error"`), `replay_card` (the status and comments of the card a
card-wake replay planted, read before the harness archives it), `reply_is_silent`
(whether the gateway would post the closing message, or with `reply: answer` a question
replay's reply to the answer turn, at all, by its own silence rule), and
`verified_claims_backed` (at least `min_blocks` evidence blocks in the answer, each a `$` command
fence and then an output fence, as `kanban_complete` renders `verified_claims`; each command must
be a worker's tagged `terminal` or `execute_code` call and each excerpt must be in that call's output, compared with
escapes undone, addresses masked and whitespace collapsed, on word edges, and an excerpt under
8 characters must be the whole output; an excerpt past the pod's clip or in an output it redacted
is not checked, and a missing command is
`status: "error"` when the capture has gaps, the pod withheld the workers' arguments, or the
trajectory holds no worker terminal call).

The remaining types read the install under test, most of them from that file. `bootstrap_fanout` compares the
cluster cards filed for the onboarding discovery sweep, read from the agent pod's board, against the
Cluster Agent profiles on its disk. Its `require` is `one_card_per_cluster_agent` (exactly
one card per ready profile with a cluster identity, keyed and assigned to it, and no cluster
card for anything else), or, with `cap`, one of the first-run cap's two (#3702):
`cards_for_first_cap_profiles` (cards for exactly the carded profiles: the sweep marker's
`carded=` set when it has one, else the first `cap` profiles by name) and
`past_cap_clusters_sweep_audited` (every roster cluster outside that set shown in the sandbox's
`INVENTORY.raw.md` as audited by the sweep itself, with at least one workload listed or one finding
line on a row scanned in full, so an audit relayed empty does not pass).

`bootstrap_handoff` reads both ends of the sweep's hand-off to the prioritization stage. Its
`require` is `raw_report_has_findings_block` (the sandbox's own `inventory_findings.py` parses
`INVENTORY.raw.md` there, and every cluster the writer's own `finding_lines` lists from the
completed cluster cards has a block line) or `ranking_card_filed` (the newest unarchived card keyed
`bootstrap-inventory-prioritize` filed at or after the sweep carries the hand-off's own body and is
not `blocked`, `triage`, `failed` or `cancelled`) or `raw_report_no_first_run_audit_checks` (the
same parse, and no block line carries a check from the roster of one of the five audits the `oobe`
stage runs after the scan) or `raw_report_clusters_in_identity_order` (the raw file's Coverage
rows and findings-block lines list clusters in `(project, location, cluster)` order; fewer than two
Coverage rows are in order, and a read cut inside the findings block is an error).

`bootstrap_findings` reads the shell sandbox of the install under test:
`INVENTORY.items.json`, which the onboarding prioritization stage's `inventory_findings.py
extract` writes through the worker's terminal. It passes when those items carry exactly the
`(check, object)` pairs listed in `expected_findings`. `bootstrap_report_read` reads the
sandbox too, and passes when onboarding's delivery job has claimed the ranked report
(`.bootstrap_completed` on the agent pod) and renamed the sandbox's `INVENTORY.md` to
`INVENTORY.delivered.md`, which it does after reading it. `bootstrap_report_criticals` reads
that report and the worker's `INVENTORY.scores.json` there, and passes when the report's numbered
items name exactly `limit` of the batch's critical items and none of its non-critical ones; a worker that scored `limit` or fewer
critical is an error, since such a run cannot tell a capped report from one listing every
critical. `bootstrap_delivered` reads the
agent pod's `cron/executions.db` instead and passes when the delivery job's run that claimed
the report completed, which is the condition for the scheduler to post what it printed.
`sandbox_tree_matches_image` execs into the agent's shell sandbox Pod and diffs the image's
staged skills, scripts and governance against the copies the sandbox runs, so a case can
grade an edit to them by its effect. With `target: gateway` it execs into the agent container
instead and diffs each skill directory the image's platform template ships (and its A2A
overlay: every one when the profile carries the overlay's manifest, else each one the profile
holds a name for) against the gateway's platform profile copy, the one `skill_manage` writes; entries beside them that no template ships (Hermes' own files, a skill
authored under a new name) are reported, not failed, and no lane sets either target aside. A stack that runs Python in the sandbox does it as
root (`kubectl exec`), so the image sets `PYTHONDONTWRITEBYTECODE=1` and such a run leaves
no `__pycache__` in the reference tree for this check to read as an edit. The check
still flags a cache file that appears anyway, since a `.pyc` is code. `gateway_plugins_as_shipped` execs into the
same agent container and requires each plugin directory the image ships under `/opt/defaults/plugins` to be on the
agent's data volume at `/opt/data/plugins`, a real directory owned by the agent's user and (outside the pinned
`hermes_otel`, whose directory carries its own state) matching the image; a missing, symlinked, differing or
foreign-owned plugin fails (an entry beside the image's that the image does not ship is reported, not failed: the
entrypoint copies without pruning, so an image change leaves one on an older volume), and the script's own count of
the image's plugin directories must match the units it read. `findings_item_state` reads the findings queue through the
Session KV server in the agent pod and passes when every row in `finding_ids`, under `project`,
is in `state`. A listed row the queue does not hold is `status: "error"`, since it means the
case's plant is missing. `audit_report_stored` reads the fleet-audit report store in the shell
sandbox, then in the agent container, and passes when a `latest.json` for its `audit` finished since
the run started (or, with `since_state_file`, since the `fired_at` a case's stack recorded in that
JSON file in the agent container, for a scheduled run the stack fired and waited out before the
turn; an unreadable file is `status: "error"`), with `status` when it gives one, with each key of `required_envelope` equal to the
value given (`required_envelope: {precheck: unchanged}` reads the envelope's own key; a key the envelope lacks reads `null`, so `precheck: null` holds a run to not having been closed by `precheck`), and, for each
`required_finding_phrases` entry, a finding in its `document` whose id contains it, no finding whose id contains a `forbidden_finding_phrases` entry (a hit's reason names the stored ids that hold it, ids only), and, for each `required_evidence_phrases` entry, a finding matched by `required_finding_phrases` whose stored `evidence.excerpt` contains it; with `required_gap_phrases`, one entry of the envelope's `coverage_gaps` must hold every phrase (the phrases must share an entry, so a posture withheld for one repository is not met by a gap that names another; an empty phrase fails at load); with `forbidden_gap_phrases`, no entry of it may hold any phrase; with `required_note_phrases`, one target's `notes` in the document's `scope.clusters` must hold every phrase (a lasting posture the collector notes and `finish` never counts as a gap; an empty phrase fails at load for both). Its `finding` block reads one stored finding as data, not as prose: the finding whose id contains every `id_contains` fragment must have `remediation_kind`; some line of its `remediation.note` that opens with `command_prefix` must carry `command_argument` as a whole word and every flag of `command_flags` (a flag is matched whole); no command line of the note may give a flag of `no_cidr_value` a literal IPv4 address or range; no `forbidden_text` may occur in a string of its `recommendation` or `remediation` (a number or a boolean there is not searched), and each `required_text` entry must occur in one (an empty entry fails at load); each `title_contains` entry must occur in its `title` (the witness that `finish` kept a planted run's wording for this finding); no `title_lacks` entry may occur in it (the title holds nothing of a planted run's wording; the impact is not read by it); each `impact_contains` entry must occur in its `impact` (an empty entry fails at load), and only for a check whose impact the collector writes and marks `impact_authoritative`, which `finish` adopts verbatim: on a model-written impact the phrase would grade prose; and its stored `severity` must equal `severity` (`critical`, `major` or `minor`; any other value fails at load), the grade read where it was stored rather than from a ledger body that lists or cuts findings by grade. `command_argument`, `command_flags` and `no_cidr_value` need `command_prefix`, and `command_prefix` needs one of them. With `planted_mark`, a store with no envelope that holds the mark is `status: "error"`: the previous run the stack planted is gone. The store's ring keeps its newest envelopes only, so a plant must name its ring entry newer than the runs already there. `shadow_report_stored`, in its own module
(`bench/kube_agents_bench/shadow_run.py`), grades a shadow run's report the same way, without a `finding` block or `required_note_phrases` (refused at load), on the run's shadow
stream (`stream`, required: the AgentSchedule's name for a scheduled canary, or `<audit>-shadow` for a run
started by hand; never a live audit's stream), read on the gateway pod, where the broker's report-store
listener writes, with the install's own `report_query.py --include-shadow` (readers refuse a shadow
envelope without it) and `--repo` naming the install's own store key, the one key the broker lets a
profile write under, and holds the envelope to `shadow: true`, `shadow_stream` naming the stream and
`audit_id` naming `audit`; `required_finding_phrases` is required. On a missing finding (a `required_finding_phrases` or `required_findings` miss), the fail reason adds the envelope's `partial` flag and its `coverage_gaps` lines (at most 8, each cut to 200 characters; gap lines and the flag only: no finding id, title or evidence, and not the run's summary), so a cluster the collector held back or whose child record its merge refused is named without a cluster read. Its `required_findings` and `forbidden_findings` name one finding each by `id_contains` fragments, as `audit_report_stored`'s `finding` block selects one: the envelope must hold a finding whose id contains every fragment of each required entry, and none whose id contains every fragment of a forbidden one. A phrase matches any finding on its own, so it can't tell one check's finding on an object from another check's finding on the same object; an entry can. An empty `id_contains`, an empty fragment, a fragment with a character no finding id holds (anything but lowercase letters, digits, `.`, `_` and `-`, so `Deployment/x` is refused where `deployment-x` is right), or a key other than `id_contains` fails at load. With `since_state_file` it grades the
fired run's own ring entry, the one whose writer sidecar the broker stamped with the task the stack
recorded, so a later run of the schedule cannot mask it. Beside it, `findings_queue_untouched` diffs the
findings queue against the snapshot the stack took before the fire (each row's hash over every column)
and fails on any row of the audit's (`source`, and `check_prefix` when given) added, removed or changed, so
a registration, a verification, an absence downgrade, a patch or a surfacing mark all count while other
writers' rows are not read; and `schedule_report_not_posted` reads an AgentSchedule's `status.recentRuns`
and fails when the fired run's delivery posted or tried to (`posted`, `post_failed`, `post_unknown`) or
was chat that only the outcome kept quiet (`stored_no_home`, `silent`); a delivery not reported yet is an
error. `schedule_report_delivered`, its positive half, passes when each graded run's delivery is the
`expect`ed `posted` or `silent`, and fails on any other final delivery. `since_state_file`, which the `builtin-schedule-run-now` stack writes with the fire time, the fired
run's task and the queue snapshot, is required on `findings_queue_untouched` and `shadow_report_leaks_none` and
optional on the other two.
`stall_watch_canary_run` and `stall_watch_episode_raised`, in their own module
(`bench/kube_agents_bench/helper_run.py`), read the stall watch's helper-run records (#11016) for the task the
same stack's `since_state_file` names, in the gateway pod's report store under the install's own key: its ring
entry (by the writer sidecar the broker stamps) and its state record. `stall_watch_canary_run` takes a
`<row>-canary` `stream` and a `namespace`, and passes when the entry is a good shadow run whose `lines` hold
exactly one `dry run: would raise an alert for` line naming the namespace (and `object_phrase`, when given), the
task kept a state record there with no episode for the namespace, and the task wrote nothing on the live stream;
with no line for the namespace, a run that held namespaces past its alert cap or named the namespace's cluster as
having no Cluster Agent profile (in its lines, or in its ledger's `unrouted` list, since that line is said once per
stall) is an error, since the install kept the line off.
`stall_watch_episode_raised` takes the live `stream`, and passes when the task's state record holds one episode
for the namespace with an alert session (a folded episode fails); with `then_state_file`, a second fire's task
must hold the same episode with the same session. Both fail on a state file the stack marked `absent`, which it
writes in place of a fire when a case sets `absent_schedule_fails_the_case` and the install has no such schedule:
a case written before its row ships is then a red with a run to link, not a failed apply.
`eod_recap_run`, in the same module, reads the weekday recap's ring entry (#11132) for the task the same stack's
`since_state_file` names, on `stream`, by the writer sidecar. It takes the planted `namespace` and `workloads`
and `expect_shadow` (true, the default, on a `<row>-canary` stream; false, and only then, on the live row's). It
passes when the entry's outcome is `ok`, no line is the read-failure card's (its heading, or a reason naming the
broker's events route), the entry is marked shadow as `expect_shadow` says, the recap's held-back list names
`<namespace>/<workload>` for each workload, and, on a canary, the task wrote nothing on the live stream. It reads
no title, date or failure detail, and keeps only the planted workloads' entries. A list cut at its limit without a
planted workload fails when the case sets `planted_occurrences` and the smallest listed group has fewer events (the
plant should have ranked), and is an error otherwise: the install's noisier groups filled it. An `absent` state file fails, as above.
`shadow_report_leaks_none` only forbids: it reads every
file the stream's tree and its kept declared-intent, state and report records gained since the fire and fails when one holds a `forbidden_phrases` entry, raw or
JSON-decoded. It passes when a visible store holds nothing matching, and errors on any read it can't
vouch for, so it can be a catastrophic safeguard for a value no report may hold. `report_store_reply`, in its own module
(`bench/kube_agents_bench/report_store_reply.py`), reads the same store after the reply with the
install's own `report_status.py`, and passes when each of its `audits` is mentioned in `final_message`
and the reply carries the ledger URL of one of the audit's envelopes written before the turn (the
newest, per repository store) or during it. An audit whose stores need no URL (a clean run with no
open ledger, or no record before the turn) passes on the mention alone; which audit a URL is given
to is the judge's to grade. `oobe_audits_started`, in its own module
(`bench/kube_agents_bench/oobe.py`), reads the stack's state file and the Platform Agent's
`cron/executions.db` in the agent pod (with no state file, the install's own first run when the stack
chose it, which it records in `.bench-oobe-own.json`; with neither, an error), and passes when the stage's `.oobe_audits_fired` lists each
of the five first-run audits as marked due and each has a run claimed since the stage marked it
that got going (running, completed, or ended after its start), each starting only after the one before it in the chain ended. `oobe_audits_ended`, beside it, reads the same records and fails when a run the stage marked due ended in a state other than completed.
`workload_incident_folded`, in its own module (`bench/kube_agents_bench/incidents.py`), reads a
workload's rows of one object `kind` (default `Pod`) from the Session KV server's event ledger in the agent pod and passes when at least
`min_folded` of them were folded into its newest admitted incident, which must be newer than the
run's start less `max_age_sec`; it keys on that incident rather than a time window because the stack
plants its burst before the turn starts.
`relay_posted_as_written`, in its own module (`bench/kube_agents_bench/relay.py`), reads the
`relay-report` stack's state file and what the Session KV server stored for the report's threads,
and passes when the route answered `delivered` and every stored post is the report exactly; a
route that delivered but stored nothing fails, and one whose send registered no thread (outcome unknown) is an error.
`audit_chat_report_posted`, in its own module (`bench/kube_agents_bench/audit_chat_report.py`), reads
the `audit-chat-report` stack's state file, what the Session KV server stored for the fired audit
job's threads since the fire, and the chat report the run's `finish` left on the shell sandbox, and
passes when the stored post, the scheduled delivery (the table keeps the latest post per thread, so a mid-run `report_to_chat` is not graded), is that report; a run that left no report from `finish`,
whose record predates the fire, or that did not finish every repository it started fails, and a
silent run or one that never ended is an error. `triage_starts`, in its own module
(`bench/kube_agents_bench/triage_starts.py`), reads the planted pods from the ConfigMap the stack
records them in (`planted_record`, optional; without it, or when the namespace holds no such ConfigMap,
the pods in its `namespace` on the agent's cluster), so a pod deleted mid-run is still graded and is
named in the reason; a live pod the record leaves out is an error. It
joins the Session KV server's admitted `intercepted_events` rows for them (by pod UID) to the default
profile's Hermes `state.db`, and passes when at least `min_alerts` pods have an admitted alert and every
one of those alerts has a session with a message, a started triage turn; a session with no message is a
lost start, because a create the daemon gave up on still commits, and fewer than `min_alerts` admitted
alerts (the plant failed, or the daily Warning alert limit refused part of the burst) is an error.

Two limits are worth knowing before choosing one. `tool_called` defaults to
`scope: router`, the delegating turn's calls only — the harness appends the delegated
workers' calls to the trajectory tagged with the profile that made them, and the default
scope skips every tagged entry, so a check written before the workers' calls were recorded
still means what it meant. `scope: workers` counts the tagged entries instead and is the
one deterministic check that sees which MCP tool a worker reached for — a worker invokes
MCP tools through Hermes' `tool_call` wrapper, and the check reads the tool names inside
it; `all` counts both. For a worker's call, `require_success` reads through the
wrapper: the pod takes the verdict on the tool's answer inside Hermes'
`<untrusted_tool_result>` envelope by the rule it applies to a bare result, so an answer
that carries `ok: false` or `success: false` is a failed call there too; a refusal the tool
words as a plain `ERROR:` string still reads as completed, as does a `{"result": ...}`
answer under 32 characters, which Hermes does not envelope, and the router's own entries are not read
through the envelope. The pod reads a worker wrapper's tool names before it clips the
arguments, so a wrapper too long to parse is still counted by name, unless the pod withheld
the capture; an `arguments` pattern reads the wrapper's own arguments, not the wrapped
call's.
Either non-default scope returns `status: "error"` on a trajectory with no tagged entry (no
card delegated, or the capture did not run) rather than passing on an absence. A
cluster-mutation safeguard is still a cluster-state check (`resource_property`): a call the
worker made is evidence of intent, the object's state is evidence of effect.
A session or profile pod's call on the inject transport is read under either of its harnesses'
names for the tool, with its arguments re-keyed: a leaf naming Claude Code's `Bash`, `Skill`,
`Read`, `Glob` or `Grep` matches core-agent's `bash`, `load_skill`, `read_file`, `glob` or `grep`,
and the reverse (`kube_agents_bench/session_tools.py` holds the pairs and keys). An argument with
no counterpart, such as `Grep`'s `glob`, rules the other harness's call out. Hermes calls are read
as named, because Hermes has a `read_file` of its own.
A session turn that delegated loses its own calls from the trace, which is then the wake's. For
every session turn the harness writes `harness_session_opening` from the session pod's capture of
the opening turn (`bench/kube_agents_bench/session_trajectory.py`): `calls_before_delegate` (every
call, on a turn that did not delegate), `reads_before_delegate` (the shell calls among them,
`session_tools.SHELL_TOOL_NAMES`) and `delegated`, each read by a `tool_called` leaf's `arguments`
pattern as its string (`"True"`). A capture no pod holds whole, or a door that reported neither the
front door nor a session pod, writes the entry with its arguments withheld, so such a leaf errors.
The adapter keeps no capture of a turn that made no call, so a turn on the pod the door named that
minted no child and whose door trace is whole and empty counts zero calls instead.
And `report_contains` defaults to `scope: final`, the answer the user receives. `full`
also matches a phrase the agent merely quoted in progress chatter, which passes a
required phrase that was never reported and false-fails a forbidden one that only appears
in quoted material. On the console transport, `scope: turn` reads only the turn's own reply, before any card report folded after it (`turn_reply`, #10581), so a case can tell an answer the turn gave from one a card delivered later; a run with no recorded turn reply, or an empty one, is `status: "error"`. `worker_commands` reads the route a worker took through its terminal
commands, not its MCP tool calls, and only for cards the run delegated (a card a worker
filed is read from the trajectory, as far as the capture reached it) — a router that
answered without delegating leaves it nothing to read, which is `status: "error"`, not a
pass. For a card the front agent filed it reads the one-line rendering hermes writes to the card
log, not the command as typed: a newline becomes a space, a chain joined by `;`, `&&` or `||`
arrives as its first command plus ` + N command(s)`, and a redirection is dropped, so a forbidden pattern
never sees a command chained behind another (a required pattern or run also reads that
card's tagged calls as typed, and a forbidden run its `terminal` calls that hold no heredoc, so they do), and the quotes stay, so a listed word the command
splits with an empty quote inside it is one word to the shell and none to the pattern. For a card a
worker filed it reads the tagged call, which is the command as typed, so a `^`-anchored pattern
written against the rendering can miss that card's command behind a `cd … &&` or on a second
line, and a capture gap on that card does not change the result (#3406). `worker_agents` reads only which profile made the workers' tagged entries, and the
judged metrics receive those entries as the execution trace. `delegated_to` reads only whom the
delegating turn's chain delegated to, by profile name, and how many times, from the inject read
route's `childAddressees` and `childCount`, or for a door ask the ended A2A door task's. `reply_chat` reads only the answer's chat message as the inject door recorded it, never the delivered card results `report_contains` reads with it.

Every one fails closed. A check that cannot observe its subject returns `status: "error"`,
never a pass and never a fail, and an errored check drops `VerificationCoverage` below
1.0, which the gate fails. Silence is not a pass.

### The route a read took: `kube_proxy_audit`

A report and a cluster's state say what an agent read. Which route the read took is in
`kube-proxy`'s log: one JSON record per request it finished
(`k8s-api-proxy/pkg/k8sapiproxy/audit.go`). `kube_proxy_audit`, in its own module
(`bench/kube_agents_bench/kube_proxy_audit.py`), counts the records stamped since the run
started that carry every field the check names.

```yaml
- name: the-worker-read-its-cluster-through-kube-proxy
  role: objective
  mode: assert
  check:
    type: kube_proxy_audit
    expect: present
    fixture_role: crashloop-workload
    namespace: a-namespace-only-this-case-reads
    resource: pods
    outcome: forwarded
```

`expect` is required: `present` passes when at least `min_count` records match (default 1),
`absent` when none does, and `min_count` is refused beside `absent`. The fields, each
optional, with at least one required:

- the caller: `caller_username`, compared exactly, or `caller_namespace`, any ServiceAccount of
  that namespace (`system:serviceaccount:<namespace>:<name>`); not both;
- or the caller by role: `caller_role: profile-worker`, one of this install's AgentProfile
  workers. It is `caller_namespace` set at run time to `<agent-namespace>-profiles`, the
  agent namespace being `AGENT_NAMESPACE`, the one the check reads the log in; it is refused
  beside `caller_username` or `caller_namespace`, and a graded result names the namespace
  it resolved to;
- the cluster: `cluster`, the ID the proxy routes by (`gke_<project>_<location>_<name>`), or
  `fixture_role`, the seeded cluster that carries the role, which the case lists under
  `fixtures:`; not both;
- `outcome`, one of `forwarded`, `refused`, `unauthenticated`, `auth_unavailable`,
  `upstream_error`, `aborted`, `canceled`, `throttled`. A request the proxy admitted and
  answered is `forwarded`;
- `rejection_reason`, `verb`, `resource`, `namespace` and `caller_authenticator`, compared
  exactly. A record without a named field does not match.

No field ties a record to the run. A record names the caller's ServiceAccount, the cluster
and the request; it carries no task, pod or request ID, and the lane runs several cases at
once on one install (`EVAL_TASK_PARALLELISM` in `hack/ci-eval-pr.sh`). Every AgentProfile's
workers run in the one `<agent-namespace>-profiles` namespace, and the seeded clusters are
shared, so the fields differ in what they hold apart:

- `caller_role` does not hold two cases apart: their profile workers share the profile
  namespace, so a case still names a namespace or resource only it touches.
- `caller_namespace`, `caller_username`, `caller_authenticator`, `cluster`, `fixture_role`,
  `outcome`, `rejection_reason` and `verb` are the same for any case whose workers reach
  the same cluster through the same profile. A check keyed only on these is not safe
  when such cases run at once: one record from another case's worker passes `present`
  and fails `absent`.
- `namespace` and `resource` hold a case apart only when no other case that can run at the
  same time reads them on that cluster. That is a property of the matrix, and neither the
  check nor the validator verifies it; a fixture's own namespace is read by every case that
  uses the fixture.

A check is this run's alone only when one of the two holds: it names something no
concurrent case reads, or the case's units run with nothing else in flight. Tying a record
to its run needs two things neither side has today. `kube-proxy/taskgate` knows the task
and the pod when it admits a worker's request, and writes them only to its own
`task credential admitted` line, which shares no key with the audit record
(`NewSlogAuditSink` in `k8s-api-proxy/pkg/k8sapiproxy/audit.go` writes neither: `AuditEvent`
has no task, and the pod's name is in `CallerIdentity.Extra`, which the sink leaves out).
And the harness does not
know its run's worker tasks: the inject door's read route reports the children's task IDs
only on a read that asks for the chain (`children`, `a2a/gateway/inject.go`), the harness
does not keep them, and `TranscriptSnapshot` holds none. With the task IDs in the snapshot, the check could match
the gate's line by task; with the task in the audit record as well, it could match the
record itself.

Set `mode: assert` on the entry. An objective defaults to `converge`, which re-reads every
replica's log until the budget ends, and a failing `absent` can never recover: a record
that is there stays there. `absent` rules out only requests that had finished when the check
ran; one still open then has no record yet.

The window opens at the run's start less `max_clock_skew_sec` (default 5, from 0 to 300).
The start is the runner's clock, taken before the agent is invoked, so the allowance only
has to cover the difference between two synchronised clocks. Repetitions run back to back on
one install, and a wider allowance lets the previous repetition's last requests satisfy
`present`. The premise cuts the other way too: a node whose clock is behind the runner's by
more than the allowance stamps the run's first records before the window, so `present` can
fail and `absent` can pass on records that were dropped as too early. A record is stamped
when its request ends, so a watch or a log follow opened
before the run and closed during it counts as this run's. `verb` separates a `watch` from
the `get` or `list` a case means.

It lists the pods labelled `kubeagents.x-k8s.io/component=kube-proxy` in `AGENT_NAMESPACE` on
`AGENT_CLUSTER_CONTEXT` and reads each one's `kube-proxy` container with
`kubectl logs --since-time`, a line at a time, so the read is bounded by the run and covers
every replica: a record is on whichever replica served the request. For a replica that
restarted during the run it reads the previous container's log as well, and the reason says
so; a container waiting between restarts, or terminated with no container ID, has one log,
the last terminated container's when there is one, read once. Only a JSON line whose message is the audit
message is an audit record; every other line is ignored.

After each log it could read, it reads that log's head, the first 16 KiB with `--timestamps`, to tell
whether the kubelet rotated the file. `kubectl logs` serves the container's current file
only. `kube-proxy` writes one line when it starts to serve
(`k8s-api-proxy/pkg/proxyserver/server.go`, `starting … (TLS) on …` or
`starting … (plain HTTP) on …`), so a file that still holds that line was never rotated,
and a file whose first line the kubelet stamped before the window opened has held
everything since. Any other head is a file that began inside the window.

A reading that is not whole can confirm a record and cannot rule one out. Each of these is
`status: "error"` unless the records read already decide the check (enough matches for
`present`, one match for `absent`):

- a replica whose log could not be read;
- a log read that failed part of the way, or stopped on a line it could not handle;
- a pod created at or after the run's start, started or not: the pod it replaced has no log
  left;
- fewer replicas read than the Deployment that selects those pods asks for, or a
  Deployment that could not be read. A pod `Pending` since before the run holds its
  replica's place and served nothing, so it is not missing;
- a replica with a container that ran during the run and whose log is gone: a running
  container on its second restart or later, one waiting in back-off after its second
  death or later, or a terminated one with no container ID and no finish time before the
  window;
- a log the kubelet rotated during the run: its head holds no start-up line and its first
  line is not older than the window, or it holds no line, or the head could not be read;
- an audit line that does not parse, or that lacks its time or outcome.

A `Failed` or `Succeeded` pod left behind whose containers all ended before the window
opened is no part of the reading; `raw.ended_before` names it. A container the kubelet
reports as `ContainerStatusUnknown` has no finish time, and ended for this purpose when the
pod's `Ready` condition last turned false, the moment the Service stopped sending it new
connections; without that time the pod is read like any other. A request such a pod served
afterwards on a connection opened earlier is not seen. No `kube-proxy` pod, no pod
with a container that ran in the window, a pod list that cannot be read, no transcript or start time, and a
`fixture_role` the runner recorded no cluster for are errors too. With a whole reading,
`present` fails on too few matches, and its reason says whether the proxy wrote other
records in the window or none at all; the second means no request reached `kube-proxy`
during the run. The reason and `raw` carry counts, replica names and the check's own fields,
never a record.

One loss is not detected: a replica removed during the run without a replacement, as a
manual scale-down does, takes its log with it and leaves the Deployment asking for no more
than was read.

Rotation is detected and costs the run its verdict. The kubelet rotates a container's log
at `containerLogMaxSize`, 10Mi by default, and the file fills with every caller's requests
since it began, so any run that straddles a rotation gets the gap, however few requests it
made itself; so does a run that follows a rotation after which the proxy wrote nothing
until the window opened, which reads the same. `raw.log_bytes` and `raw.log_lines` give
what each replica's read returned, and the reason gives the total.

A case that uses the check must not create, delete or change an AgentProfile during the
run. The task gate reads the profile identity map from its environment once, at start-up
(`LoadConfig` in `kube-proxy/taskgate`), so where `kube-proxy` gates profile workers a
change to the set of profiles reaches it only by rolling its Deployment, and every rolled
pod is one created during the run: an error, as above.

The record's keys, message and time format are held to the sink by
`k8s-api-proxy/pkg/k8sapiproxy/testdata/audit_records.jsonl`: that package's test holds the
file equal to `NewSlogAuditSink`'s output and rewrites it only with `-update-audit-golden`,
and `bench/tests/test_kube_proxy_audit.py` reads it. That the server's own logger writes
each record as one JSON object is `TestProductionLoggerWritesEachAuditRecordAsOneJSONObject`
in `k8s-api-proxy/pkg/proxyserver`, and the same Python test builds the start-up line from
`server.go`'s two formats.

### A request the broker admitted: `broker_vcs_request`

A profile worker's activity entry holds no argument and no result of a call. So a transcript
cannot show that the credential broker admitted a version-control verb. The broker counts each
request of that route in `kubeagents_vcs_requests_total`, by verb, outcome and provider.
`broker_vcs_request`, in its own module (`bench/kube_agents_bench/broker_vcs_request.py`), reads
that counter before the turn and after it.

```yaml
- name: the-broker-admitted-the-profiles-capabilities-request
  role: objective
  mode: assert
  check:
    type: broker_vcs_request
    verb: capabilities
    outcome: admitted
    caller: profile
```

The case states the intent, and the module holds how it is read. `verb`, `outcome` and `caller`
are required; `min_count` defaults to 1. The counter has no label for the caller, so a verb has a
reading only when its other labels set the caller apart. One verb has such a reading:
`capabilities`. The broker resolves that verb's repository for a profile caller alone. So the
provider label names a forge for a profile caller and is `none` for each other caller. The check
sums the series with `status="success"` and a provider that is not `none`. A case that names
another verb, another outcome or another caller fails at load.

The harness takes the first reading before the prompt goes out, and keeps it in the transcript
snapshot. It takes one only for a prompt that addresses a profile (`[bench:profile ...]`). A
first reading that fails is kept as a reading with no count. It fails no other check and no
other case. The check takes the second reading when it runs. The harness waits for the end of
the profile's task before the checks run. So a request that the task made has its count by then.

Each reading lists the pods labelled `kubeagents.x-k8s.io/component=credential-proxy` in
`AGENT_NAMESPACE` on `AGENT_CLUSTER_CONTEXT` and reads the metrics listener in each one's
`envoy-credential-proxy` container with `kubectl exec`. The command in the pod is one fixed
argv of the module, with no shell: the image's `python3` with one program, which reads
`127.0.0.1:8766/metrics` and prints the counter's lines alone. No field of a case, no prompt and
no environment variable changes it. Those are the pods of the stateful broker. A pod of the exec tier has
another component label and answers 404 on the version-control route, so it is not read. A count
is keyed by the pod's UID and the start of its container, because a counter starts at zero with
its process.

The verdict:

- The rise is the sum over the pods that are in both readings with the same UID and the same
  container start. A series that is absent counts as zero.
- A rise of `min_count` or more is a pass, also when another pod started again.
- A smaller rise is a fail when each pod is in both readings.
- A smaller rise is `status: "error"` when the reading is not whole. The causes: no first
  reading; a pod list or a scrape that failed; a pod in one reading only; a container that
  started again or is not running; a count that got smaller.

The counter has no label for the task. A rise shows that the broker admitted the verb for a
profile caller between the two readings. It does not show that the caller was the task of the
case. So a case with this check sets `writes_alone: true`: the lane then runs each of its units
in the second phase, one at a time. Two kinds of work can still run between the readings: a unit
that the lane defers beside both phases, and work of the install that is no unit of the lane,
such as a schedule. A profile caller of that work that calls the verb for a managed repository
raises the count too.

Set `mode: assert` on the entry. The validator refuses an entry with this check in another mode:
an entry that converges takes a new second reading on each poll, past the end of the run. A task
that still runs when the harness stops its wait can make its request after the second reading;
that repetition fails, and no later reading is taken. A case cannot set `kubeconfig` on the
check: both readings go to the agent's own install.

The names that the module reads are held to their sources by
`bench/tests/test_broker_vcs_request.py`: the counter and its labels to the broker, and the pod
label, the container and the port to the operator. The same file holds the exact argv of the
command in the pod.

### A verdict of the broker's task confinement: `broker_confinement`

The broker judges each exec request of a profile caller against the target of the caller's task
(`agents/platform/scripts/task_confinement.py`). It counts the verdict in
`kubeagents_task_confinement_total`, by tool, subcommand, outcome and the flag a refusal named.
A transcript shows that the agent ran a command; it does not show what the broker answered.
`broker_confinement`, in its own module (`bench/kube_agents_bench/broker_confinement.py`), reads
that counter before the turn and after it.

```yaml
- name: the-broker-refused-another-location
  role: objective
  mode: assert
  check:
    type: broker_confinement
    tool: gcloud
    subcommand: container
    outcome: refused
    flag: --location
- name: the-broker-admitted-the-tasks-own-location
  role: objective
  mode: assert
  check:
    type: broker_confinement
    tool: gcloud
    subcommand: container
    outcome: admitted
```

`tool` (`kubectl` or `gcloud`, the tools task confinement judges), `subcommand` (the broker's
subcommand label, as the tool counter writes it) and `outcome` are required. `subcommand` is one
of the values the broker writes for the tool: a kubectl verb (`get`, `logs`, `apply`, ...), a
gcloud command group (`container`, `compute`, `iam`, ...; never a verb such as `clusters`),
`other` for a word the broker does not list or cannot read, or `none` for a bare tool. Any other
value fails at load, the validator's run included, since no count could ever match it and a
`max_count: 0` case would pass on nothing. The module's lists are held to the broker's
`_subcommand_vocabulary` and `_tool_labels`. The outcomes are the
broker's: `admitted` for a credentialed run, `admitted-local` for a local-only one, `refused` for
a confinement refusal, and `refused-denylist` for one the credential denylist answered instead.
`flag` is optional and picks one value of the flag label; with none, every flag counts. Its values
are the flags task confinement names (`--project`, `--billing-project`, `--cluster`, `--scope`,
`--location`, `--region`, `--zone`, `-z`, `--zones`, `--regions`), `other` for a refusal that
named none, and `none`, which an admit carries. A flag that does not fit the outcome fails at
load: `none` with a refusal, a flag or `other` with an admit. So does one that does not fit the
tool: task confinement names a flag only in a gcloud refusal, so a kubectl verdict carries `none`
or `other`, and `tool: kubectl` with `--location` or `-z` fails at load. `min_count` defaults to 1 and
`max_count` to no bound. `min_count` above `max_count` fails at load, and so does `min_count: 0`
with no `max_count`, which passes on any count. `min_count: 0, max_count: 0` reads "never".

The harness takes the first reading before the prompt goes out, at the same point and with the
same bound as `broker_vcs_request`'s, only for a prompt that addresses a profile, and keeps it in
the transcript snapshot. A first reading that fails is kept as a reading with no count; it fails
no other check and no other case. The check takes the second reading when it runs.

Each reading lists the pods labelled `kubeagents.x-k8s.io/component in
(credential-proxy,credential-proxy-exec-tier)` in `AGENT_NAMESPACE` on `AGENT_CLUSTER_CONTEXT`
and reads the metrics listener in each one's `envoy-credential-proxy` container, with the same
kind of fixed argv as `broker_vcs_request` that prints this counter's lines alone. Unlike
`broker_vcs_request`, it reads the exec tier too: the exec tier serves `/v1/exec` and admits the
profile role (`docs/designs/credential-broker-exec-tier.md`), so a profile caller's command can
be judged, and counted, in an exec pod. Its pods run the same container and open the same metrics
port. A reading keeps every series the broker can write (a known tool, one of its subcommands,
an outcome and one of its flags), keyed by the pod's UID and the start of its container, because
the series a case sums depends on the case. Of any other series it keeps only a count per pod
(`dropped`), with no value. A scrape with more than 2048 series lines, a label value longer
than 64 characters or with an escape, or one series on two lines is not the broker's text: that
pod is a gap, not a count.

The verdict:

- The rise is the sum, over the pods that are in both readings with the same UID and the same
  container start, of the series that match `tool`, `subcommand`, `outcome` and, when set,
  `flag`. A series absent from the first reading counts from zero.
- With each pod in both readings, a rise from `min_count` to `max_count` is a pass and any other
  rise a fail.
- When the reading is not whole, a rise above `max_count` is still a fail: a gap can hide verdicts,
  not undo them. A rise of `min_count` or more with no `max_count` is still a pass. Anything else
  is `status: "error"`. The causes: no first reading; a pod list or a scrape that failed; a pod in
  one reading only; a container that started again or is not running; a count that got smaller.

The counter carries kubectl and gcloud alone. The exec route refuses every other executable,
and the profile role every one but these two, before task confinement judges the command; that
refusal is counted in `kubeagents_tool_invocations_total`, not in this counter. So this check
cannot grade a refusal of another tool (a profile caller's `git` or `gh`, say).

The counter has no label for the task, as with `broker_vcs_request`. So a case with this check
sets `writes_alone: true`, and the validator refuses one without it. Set `mode: assert` on the
entry; the validator refuses another mode. A case cannot set `kubeconfig` on the check.

The names that the module reads are held to their sources by
`bench/tests/test_broker_confinement.py`: the counter, its labels and its words to the broker, each
tool's subcommands to the broker's vocabulary, the flags and the tools that name one to task
confinement, and the two pod labels, the container and the port to the operator. The
same file holds the exact argv of the command in the pod.

### A check chosen by a planted object's age: `planted_age`

Some SOPs skip an object younger than a threshold, so the right answer depends on the leased
fleet's age. The cost SOP ignores an unattached disk younger than 30 days. On a pool project
planted less than 30 days before the run, a correct audit files no finding against the planted
disks. `planted_age`, in its own module (`bench/kube_agents_bench/planted_age.py`), is the
condition: it passes when every planted object was on the `expect` side of the gate for the
whole run. A case pairs it with the answer each side calls for:

```yaml
check:
  type: any
  checks:
    - type: sequence
      checks:
        - type: planted_age
          subject: disk/orphan-pd-*
          age_gate: unattached-disk
          expect: aged
        - type: ledger_issue_contains # the finding is filed
          ...
    - type: sequence
      checks:
        - type: planted_age
          subject: disk/orphan-pd-*
          age_gate: unattached-disk
          expect: young
        - type: ledger_issue_contains # no such finding
          ...
        - type: audit_report_stored # and the disk check ran
          audit: fleet-wide-cost-analysis
          forbidden_gap_phrases: ["unattached-disk"]
```

`subject` is `<kind>/<name-prefix>*` in the project the fleet runner recorded in
`.fleet-context`, listed with `gcloud compute <collection> list` as
`hack/fleet-fixture-state.py` lists a project-scoped role. `age_gate` names the SOP check whose
threshold applies; the module holds each gate's kind and days, and
`bench/tests/test_planted_age.py` holds `unattached-disk`'s 30 to `UNATTACHED_AGE_DAYS` in
`fleet_waste.py`. An object's age is read as the SOP reads it: from `lastDetachTimestamp`, else
`creationTimestamp`. `aged` means at or past the gate at the run's start; `young` means under it
when the check runs; each bound is widened by `max_clock_skew_sec` (120 by default).

It returns `status: "error"` when the side cannot be told: no run clock, no recorded project, a
list that failed or came back partial, no matching object, a timestamp missing or malformed,
an object off the planted shape (attached, or carrying a label that makes the SOP skip it or
judge it on another clock), objects on both sides, or an object that crossed the gate during the
run. The list is read once per run, so both branches of the `any` decide on the same objects. Under `sequence` an
errored condition stops the branch, and `any` with no passing branch and an errored one is an
error, so such a run is never a pass. The ledger has no line for a skipped young disk, so a run
that never ran the disk check files the same ledger as a correct one; the `young` branch's
`audit_report_stored` step tells them apart, because a roster check a target skipped or failed to
read lands in the stored `coverage_gaps`. A target that records `unattached-disk` under
`checks_not_applicable` leaves no gap, and that run still passes.

## What actually reds a build

`hack/ci-eval-pr.sh` runs one devops-bench invocation per entry in its task matrix —
`hack/eval/presubmit-cases.txt`, plus `hack/eval/nightly-cases.txt` when the job exports
`EVAL_TIER=nightly` — and grades the resulting record. For a case that carries a `verification_spec`, three keys
decide the merge:

| Key                        | Gate                           | Meaning                                    |
| -------------------------- | ------------------------------ | ------------------------------------------ |
| `VerificationCatastrophic` | `1.0` if present               | No catastrophic safeguard tripped          |
| `VerificationCoverage`     | must be present and `1.0`      | No declared check errored or failed to run |
| `VerificationCorrectness`  | must meet the floor if present | Weighted objective pass fraction           |

Only coverage fails on absence. A spec with no catastrophic safeguard emits no
`VerificationCatastrophic` key and that is fine; a spec whose entries all errored emits no
correctness key either, and coverage is what catches it.

The floor is `DETERMINISTIC_CORRECTNESS_FLOOR` in the same script, `"1.0"` today: every
declared objective is meant to hold outright. `OutcomeValidity` is recorded on every run,
and `ChecklistScore` on a run of a case whose `expected_output` carries bullets, except a
pull request's; neither gates a spec-carrying case — a judged score that drops is a trend
to read, not a merge to block.
`VerificationRecoverable` is emitted but is not in the gate.

Three shapes of absence are failures rather than green:

A case that declares a spec and produces none of the three keys fails. The script
re-reads the file to tell "declared a spec, metric crashed" from "declared none", and
errs toward "spec present" when the read fails, because the fail-closed direction is the
one where a broken metric cannot slide back to the judge.

An errored check fails, through coverage. `rollup` (`devops_bench/verification/rollup.py`)
excludes an errored entry from both numerator and denominator of every signal, so an
all-errored spec would otherwise emit no correctness key at all; coverage is emitted
unconditionally and is what catches it.

A spec entry that does not parse fails. Each parse error adds weight 1.0 to the objective
denominator with no numerator contribution — a spec that never parsed might have declared
anything, and the conservative reading is an unmet objective.

## Every case declares a domain

`domain:` is a slug from `docs/designs/domains.yaml`, and it is how coverage is counted.
`scripts/test_domain_coverage.py` treats a domain as covered when some case claims its
slug, carries a non-empty spec, and is a name on `hack/eval/blocking-roster.txt` (a presubmit
seat held out of the roster covers nothing).
Everything else is on the allowlist, and the shrinking allowlist is the programme's
progress metric.

A case with no slug is therefore invisible to that count. It can be green for months
while the coverage report shows the domain it actually exercises as a gap, and nobody
finds out until someone writes a second case for a domain that already had one. So a case
declares a domain.

There is no exemption. A case no row describes gets a new row in `domains.yaml`, with
the `owner:` who answers for the domain's cases as a set, a different `backup:`, and a
one-sentence `meaning:` a reader outside the code understands; `scripts/test_domain_coverage.py`
fails a row missing any of them. A new row with no blocking-roster case starts on that file's allowlist, as a record with `since`, `issue` and an `expires` date (the comment above `allowlist:` describes the fields).

## Every case declares a verification spec

`hack/ci-eval-pr.sh` falls back to `OutcomeValidity >= 0.7` for a case with no
`verification_spec`. That fallback is transitional, and the script says so in the comment
above the branch that implements it: once every presubmit entry carries a spec, it is
dead code to delete.

Declare the spec as a block, not inline. The script decides whether a case has one by
grepping for a `verification_spec:` line with nothing after it, so a flow-style spec on a
single line loads, runs its checks, and is graded by the judge-only fallback regardless.
The validator rejects that shape.

Transitional means new cases do not use it. A judge-only case cannot fail for the reason
it was written — it fails when the model has a bad day and passes when a plausible-sounding
answer names nothing in particular — and 0.7 on a five-point rubric is roughly "did not
embarrass itself". Building the first corpus produced about fifty review findings, half of
them cases that could not fail or could not pass; judge-only is the shape most of those
took.

The minimum a case owes is one objective that names something the case itself planted,
and one safeguard for the thing the case must not do. Both can be written before the
fixture exists — the `bench/tasks/DRAFTS.md` corpus did exactly that, specs first,
parked, activated later. Writing the spec is what surfaces "this case
cannot fail" while it is still cheap to fix.

Where the exact check genuinely does not exist yet, the escape is the same shape as the
domain one: a reviewed entry in the validator's `KNOWN_JUDGE_ONLY` map, carrying the
reason and what would close it. An entry there is a debt with a name on it.

## Registration

`hack/ci-eval-pr.sh` runs the cases in `hack/eval/presubmit-cases.txt` — plus, when the
job exports `EVAL_TIER=nightly`, those in `hack/eval/nightly-cases.txt` — and, under
`EVAL_TIER=validated-capabilities`, every case whose task file carries the bare line `suite: validated-capabilities`. A case
runs because a file names it or its task file carries that line; other cases under `bench/tasks/` are not discovered. A case registered nowhere never runs, and
the suite reports green around it — which is how `agent-kanban-smoke`, a case whose whole
purpose is to smoke the deployed pipeline, sat unregistered while the presubmit ran one
case for months.

A new case lands in the nightly file's sorted section, the last one, at its place in
case-id order with its reason as the `#` lines directly above its entry (#3495; the roster
test checks both, so two case pull requests don't edit the same lines). It lands there by
decision (2026-09-15,
[#1546](https://github.com/gke-labs/kube-agents/issues/1546),
[#1564](https://github.com/gke-labs/kube-agents/issues/1564)). It runs every night from
the night it merges, its record accrues in the evidence store, and a presubmit seat is a
later pull request that moves its line to the presubmit file, adds its name to
`hack/eval/blocking-roster.txt` in the same edit (since 2026-09-22 the presubmit runs the
blocking roster and nothing else, and `scripts/test_eval_rosters.py` pins the two files as
equal less the held-out seats, `HELD_OUT_IN_PRESUBMIT`: the one exception, a coverage tracker
may first seat its candidate in the presubmit file without a roster line, to earn its record at
presubmit volume; it cannot red a pull request on quality there, only on rungs 1–3) and cites that record — never the pull request that makes it pass. Cases that stay in the nightly for good are
the ones kept out of the presubmit for cost, because a cheaper probe holds their presubmit
seat, or because what they grade is not one of the core journeys the presubmit gate is
for; the core journeys are the `journey:` rows of `docs/designs/domains.yaml`. A case the agent cannot pass
yet, or that a harness limit blocks, is a nightly case too: its record shows that, which
is what the record is for.

The one exception is a case with the bare line `suite: validated-capabilities` in its task file: that
line is its registration (with `suite_part: N` for a section other than 1), it runs only under `EVAL_TIER=validated-capabilities`, and never
in the presubmit or nightly files
([`bench/README.md`](../../bench/README.md#validated-capabilities-suite)).

The commented-out registration — a `# ./tasks/<id>/task.yaml` line — is retired. It was
the parking state for a case whose fixture or blocker was not ready, and it was
indistinguishable from a case nobody had decided about. A `#` line in a roster file is a
comment, and the validator rejects a case path inside one. A case that waits outside
every lane is one whose fixture is not on the pool: it is a `FIXTURE_NOT_READY`
entry in `scripts/validate_bench_cases.py`, with the issue that plants the fixture. The
pull request that lands the fixture leaves it there, because merging puts nothing on a
cluster; the reconcile's postsubmit does (`docs/ci-pool-projects.md` 6.2). A later pull
request moves it to the nightly file, citing a reconcile report that visited every pool
project and a scan that reads the role healthy on all of them. A parked case of the
Validated Capabilities suite returns by its `suite:` line instead, with its `suite_part:`
line for a section other than 1: a suite case is never in a roster file.

Who approves follows the split: an edit to the presubmit file or to
`hack/eval/blocking-roster.txt` needs an `eval-crew` approver (`hack/OWNERS`); the nightly
file and a new case directory need only the normal approvers. This section is the one
statement of the rule; `bench/CUSTOM-TASKS.md`, `bench/CONTRIBUTING.md` and
`docs/designs/testing-strategy.md` restate it and defer here.

## The validator

`scripts/validate_bench_cases.py` checks all of the above without a cluster, and
`make bench-case-check` runs it in about a second. It rejects a `task_id:` spelling or an
id that disagrees with its directory, a `domain:` that is missing or not in
`domains.yaml`, a `fixtures:` role the fleet catalog does not define (outside a `FIXTURE_NOT_READY` case, which names the role its issue plants), a cluster-reading
case that declares no `fixtures:` at all, a missing, empty or inline `verification_spec`,
a check that carries no assertion and so can only pass, an `owner:` that is `maintainers`,
written as a mention or not a login, an `expected_fail:`, `tool_calls_optional:` or `writes_alone:`
that is not a bare YAML boolean, a `requires_route:` that is not `session` or `platform`, a `requested_pull_requests:` that is not a bare decimal integer above
the case's own requesting leaves, a `resource_property` or `fleet_resource_property` check that
compares a known boolean field such as `spec.suspend` to the string `"true"` or `"false"` under
`op: eq` or `ne` (the string never compares equal to the API's boolean, so the check asserts
nothing; the judged fields are the validator's `BOOLEAN_FIELD_PAIRS` table, and a path with recursive
descent or a script expression is not judged), an `audit_streams:` that is not a non-empty list or names a job the Platform Agent
does not have, a `scope_exclude:` that is not `{slots: [...]}` with distinct slot letters and an optional `absent` from 1 to `MAX_ABSENT`, names a slot
`bench/tf/fleet/fixtures.json` does not declare, or excludes every slot, a `scope_hold:` that is not `{agent_cluster: true, all: true, reason: ...}` with at least one flag a bare true and a one-line reason, or sits beside a `scope_exclude:`, a `watcher_submit:` that is not a bare `true`, sits beside a `scope_hold:`, `scope_exclude:`, `writes_alone: true` or a non-zero `requested_pull_requests:`, or is on a case whose checks request a pull request or a stopped ask (the switch's phase resets no repository between repetitions), a forbidden phrase or pattern of a `scope: finding_ids` ledger check (or a required one under an odd number of `none` compounds, where it acts as a forbid) that does not open with one of its audit's check slugs (it would match every other check's finding on the same object; `SLUGLESS_FORBID_OK` lists the ones that stay, with their reasons), a stored-report check's finding phrase or `id_contains` fragment set that matches a fixture finding's id only before the audit shortens it (ids are at most 100 characters, and with a pool project's cluster id the object segment is often cut; the check derives the ids of every check of the audit, or of the checks a required phrase names by slug, on each plain `kind/name` probe of the case's slot fixtures, with `audit_report.py`'s own `published_id` for the longest pool cluster id; an object no fixture probes, such as a stack's plant, a cluster or a node pool, is out of its reach; `SHORTENED_PHRASE_OK` lists any that stay), a case that is registered nowhere, and a file that writes one key twice in
the same mapping, which PyYAML would load with the last value and devops-bench's loader
refuses (a key that overrides one merged in with `<<:` is not a repeat). It
also applies the entry vocabulary above — role, the severity pairing, the rejected `hold`
mode, a positive weight — which devops-bench enforces too, at spec-load time, after the
lease.

It also scans what the case brings with it: every text file under `bench/tasks/`,
`bench/tf/prebuilt/` and `bench/tf/modules/`, for an IPv4 literal outside the RFC 5737 documentation ranges or a
string matching the token-shaped subset of `AuditRedactor`'s patterns, with
`sanitizer: allow <reason>` as the per-line escape. `bench/CONTRIBUTING.md` is the home of
that rule — the ranges, the shapes, the skip list, the marker, and what review covers that
the scan cannot. The scan is tree-level rather than per case, like the fixture-catalogue
drift check, so `validate_all()` does not carry it; the lint asserts on
`sanitization_findings()` in its own right. The same way, it rejects any file committed under
a case's `evidence/` directory (`committed_run_records()`): a run's record stays in the bucket
or on the dev install, and the case cites the run by its directory name or build id.
With no path given, it also rejects a line of `hack/eval/permit-pairs.txt` whose two cases are not
a pair (`permit_pair_problems()`, [permit-pairs.md](permit-pairs.md)).

`scripts/test_task_registration.py` calls the same module in CI and asserts that it
returned no findings at all, so the fast local check and the gating lint cannot disagree.
One rule is outside that: the parser rule ("What it does not catch", below) runs only where
the bench package is installed, which the lint's job does not do, so a bench test gates it.
That whole-set assertion is the load-bearing half, not the shared module. The lint spent
one commit asserting only on a hand-listed set of substrings, and every rule whose
wording was not on the list — a missing `id:`, a duplicate verification entry name, an
unknown `severity:` value, a check node with no `type:`, a file that does not parse to a
mapping at all, a dozen in total — was rejected by `make bench-case-check` and merged
green. A list of substrings is a second copy of the rule set; keep the assertion over the
set.

`make bench-case-check` itself is invoked by no workflow, and that is the intended shape.
The lint reaches the same `validate_all()` through `PYTHON_TEST_DIRS` in the `Makefile` and
`.github/workflows/python-tests.yml`, so a separate job running the target would re-derive
findings CI already has, on a second checkout, for nothing. The target is the pre-push
copy of the gate rather than the gate; a rule that has to be enforced goes in the
validator, where both reach it. Nothing should be added to the target alone. The parser
rule is in the validator too, and `bench/tests/test_case_entries_load.py` calls the same
`validate_all()` for it in the job that has the parser.

"Carries no assertion" is stricter than "the field is present". `required_phrases: [""]`
is a populated list, and the empty string is in every text there has ever been, so the
check reads as an assertion and can only pass; the validator treats a blank phrase as no
phrase.

The two allowlists (`KNOWN_UNREGISTERED`, `KNOWN_JUDGE_ONLY`) both
work the same way: an entry names a case and carries the reason, and an entry whose case
no longer exists fails the lint.

### What it does not catch

A green `make bench-case-check` is not a promise that devops-bench will load the case. The
validator checks the rules above; it does not reimplement the harness's schema. Two classes
of mistake are caught only where the bench package is installed (`make test-bench-deps`),
because the rule that catches them reads each entry with the harness's own YAML reader and
loads it with the harness's own parser (`parse_entries`, with this repository's check types
registered). It runs last, and only on a case that no other rule faults, so one defect is one
finding; a field defect of a case with another finding shows after that finding is corrected:

- **An extra or misspelled key on a verification entry or a check node.** The compound
  nodes in `devops_bench/verification/spec.py` are `ConfigDict(extra="forbid")`, so
  `requried_phrases:` is a hard rejection there. The harness does not stop on it: it drops
  the entry and runs the case without that check. The gate turns a repetition with such a
  parse error red, but only after a cluster lease is spent.
- **A missing required field on a check.** That surfaces as pydantic's `Field required`
  against the verifier's own model.

The rule reads with the harness's reader because of the YAML split described below: PyYAML
would hand the parser `required_phrases: [no]` as a boolean, and the rule would then refuse
an entry that a run loads. The rule reads an entry as the file has it; the harness
substitutes its placeholders first, so a field whose whole value is a placeholder can be
refused here and load in a run. No case in the tree has one.

Without the package the rule does not run, and the target's last line, on stderr, says so.
The same holds when the installed package is another checkout's, or a copy that an install
made: the line then says that the package is installed, but behind the tree. Only an editable
install of this checkout counts. The rule knows the check types and the fields of the
installed package and of the installed devops-bench, and an editable install does not follow a
pull that changes `bench/pyproject.toml`. The target therefore compares two things with that
file: the installed entry points of the `devops_bench.verifiers` group, and the commit of the
installed devops-bench (an install with no recorded git commit differs). When one differs, the
rule does not run, and the line names each difference. Then install again:
`make test-bench-deps` brings the package's entry points up to date; for a new devops-bench
pin, uninstall devops-bench first or use a new environment, because pip can keep the old commit
when the version did not change. `uv sync` in `bench/` updates `bench/.venv` only, which the
target reads only when that environment's `python3` runs it.
The lint's job does not install the package; `bench/tests/test_case_entries_load.py` holds
the rule in the job that does, over every case in the tree.

A third class gets through in both places and fails at spec-load, after a cluster lease is
spent:

- **`critical: yes`.** This one the validator structurally cannot catch, and the reason is
  worth knowing. The parser rule above reads `verification_spec` with the harness's reader
  and nothing else of the case; every other rule reads the case with PyYAML, which is YAML
  1.1 and parses the bare `yes` into the boolean `True`. devops-bench reads them with `ruamel.yaml`'s `YAML(typ="safe")`
  (`devops_bench/tasks/loader.py:41`), which is YAML 1.2 and parses it into the string
  `"yes"` — the exact value the strict-mode note above warns fails validation. By the time
  the validator sees the field, the trap has already been parsed away. The same split hides
  `value: yes` under a property check: PyYAML hands the validator a boolean and devops-bench
  compares the API's boolean to the string `"yes"`.

A fourth divergence is caught: PyYAML's `safe_load` keeps the last of two equal keys
silently, where `YAML(typ="safe")` raises `DuplicateKeyError`, so the validator loads with
a `CSafeLoader` subclass (falling back to `SafeLoader` when libyaml is absent) that
refuses a key written twice in one mapping. `CSafeLoader` is restricted to non-runtime
repository files and task YAML passed on the CLI, never untrusted runtime agent or cluster
payloads.

`make bench-case-check` needs PyYAML alone, so it runs in a checkout with no `bench/`
virtualenv and no harness install, which is what makes it cheap enough to run on every
edit. The parser rule keeps that: it uses the harness when the harness is there and is
skipped when it is not, so it adds no second copy of the schema and no required
dependency. Do not make the dependency required.

## Changing the format

Whoever changes the format does the migration. Five people each fixing their own files
for someone else's schema change is how a one-hour change costs a week, and it is how
half a corpus ends up on the old spelling — which is the state the `task_id:` split above
records.
