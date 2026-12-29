# The eval transport under `spec.mode: next`

> **STATUS — design of record; built, the one transport CI grades over.** The gateway has the
> inject adapter and the bench harness selects it with `AGENT_TRANSPORT=inject`; the operator
> renders the door only under its eval flag; every install runs the A2A stack, so the presubmit
> scripts build the bridge image, hand the operator the bridge's settings and run every matrix
> through the door (The inject door on every lane). Stage 2's operator wiring is rendered and
> its eval-install half is not started.
> The measurement that motivates the document is on
> gke-labs/kube-agents#1661; the presubmit run it cites is build `2100310325382352896`. The A2A
> owner answered the first draft's questions on 2026-09-17 and reviewed the draft the same day;
> the answers and the review's points are folded in below as decisions, dated where each lands.

**Scope:** how a bench case reaches the agent when the install runs the next stack, in two
stages, which transport each stage uses, and what each stage proves.
**Owns:** the transport principle, the stage boundaries, the list of what each stage proves, and
what the harness does with the A2A owner's decisions.
The harness itself is `bench/kube_agents_bench/harness.py`; the wire contract is
[`spec-a2a-payloads.md`](spec-a2a-payloads.md); the gateway, and the home of the inject adapter's
design text, is [`spec-chatops-gateway.md`](spec-chatops-gateway.md); the bus deployment is
[`spec-nats-deployment.md`](spec-nats-deployment.md); delegation as a bus task is
[`spec-subagent-profiles.md`](spec-subagent-profiles.md); the switch is
[`spec-mode-switch.md`](spec-mode-switch.md); the verdict a case's result feeds is
[`testing-strategy.md`](testing-strategy.md) §4.2.

## The principle

An eval is a customer's message, sent the way a customer sends it, graded on what the customer
gets back. Three things follow:

- **The entry point is the product's front door.** A case starts by sending a message where a
  customer sends one. Today that is Google Chat: a MESSAGE event on the Pub/Sub topic, pulled
  through the credential proxy's relay into the agent. Under `next` it is still Google Chat, and
  the message travels Pub/Sub, relay, A2A gateway, bus, executor. The harness should not know
  which, so that when the plumbing behind the door changes, the same case keeps running and
  starts grading the new plumbing.
- **The reply graded is what lands in front of the customer.** The answer in the Chat thread, the
  pull request opened, the cluster state observed. A verifier should not depend on anything the
  customer would never see.
- **The install under test is a customer's install.** Chat enabled, the mode set the way a
  customer sets it, no pod-level shortcuts.

### How today's transport fails all three

The `kubeagents` harness reaches the agent over `kubectl port-forward` to the `platform-agent`
Service and `POST /v1/responses` with the API key the presubmit reads out of
`platform-agent-secrets`. That door is not a customer's: no shipped surface calls the Responses
endpoint from outside the cluster. It is also identical in both modes, because the mode switch
renders the bus beside the agent and leaves the agent's HTTP server as it was.

The reply it grades is the Responses payload. When the agent delegates by filing a kanban card,
the harness reads the outstanding cards' statuses off the agent's kanban store with `kubectl exec`
every `AGENT_DELEGATION_POLL_INTERVAL` seconds (30 by default), and re-prompts the same
conversation with an instruction to call `kanban_show` only once a card reads done, archived,
blocked, failed or cancelled (or when the store cannot be read or does not know a card), until
every card has settled or
`AGENT_DELEGATION_TIMEOUT` elapses (1800 s by default, 2700 s in the presubmit, 3000 s for its
six full-audit units). The delivered card results are appended to the answer, and the worker's
report and terminal commands are read back with `kubectl exec` from
`/opt/data/kanban/attachments/<id>/` and `/opt/data/kanban/logs/<id>.log` in the agent pod, then
deleted. So are the board rows of the card and of every card its worker, or theirs, filed, since
Hermes shows the assignee's recent completed runs on every card and would hand the next repetition
this one's summary. A worker's card counts only when Hermes recorded the run as its creator, so a
card a worker's create handed back by an existing idempotency key stays, files included. Likewise
a card the front door's create returned that was created before the run started, by the agent pod's
clock read before the agent is invoked, is not this run's and stays, files included; this holds on
both waits below. When the clock or the board cannot be read, such a card is taken like the run's
own. A card keeps its rows while it runs, or while a card in the fan-out it made or belongs to can still run,
other than a follow-up linked to its creator. What a purge keeps, or all of it when the board step
fails, is written down in the agent pod, and every later purge retries it, the next repetition's
before its agent is invoked included, each purge under its own start time, so a card an earlier purge owes goes even when a later
run's create returned it; anything owed for over a day is given up. When that retry, before the agent is invoked, leaves
cards on the board or fails, the repetition is marked `KUBE_AGENTS_NOT_INDEPENDENT` on its errors
([#4658](https://github.com/gke-labs/kube-agents/issues/4658)): their summaries could reach its
role-history digest. The scorer sets a marked repetition aside as `infra` under a reason that leads
with the marker, and the dashboard counts it as its own kind, apart from quota-storm repetitions. A card still running when the wait ran out is archived
first, which stops its worker, and so are the cards its worker fanned out. A
customer sees the card result relayed to their thread; they never see the files, the
store reads, or the collecting turn, which is a model call the customer never made.

The consequence, measured: the presubmit matrix ran under `mode: next` with the A2A gateway in
`ErrImagePull`, the auth callout in `ImagePullBackOff` and the provisioning Job in `Error`, and
the job went GREEN (build `2100310325382352896`: the admitted-case pass rate inside the margin, no case
collapsed, every failing repetition a phrase miss the same cases carry under `today`). The gate
cannot red on a broken next stack until a case sends through it. The same measurement found
nothing that passed under `today` and failed reproducibly under `next`, which is the other half
of the finding: the mode does not change what the cases see, because the cases never look.

## Stage 1: the gateway's inject adapter

The gateway is in the path, and the presubmit's transport holds no bus credential (decided
2026-09-17). The
direct-bus transport the first draft of this document proposed proves the bus, the callout, the
streams and the executor, but it leaves out the gateway's routing, its session registry and the
relay back, and it hands a second process the one credential that may publish on `.in`. Stage 1
is therefore the next-stack analogue of the door the harness uses today: an **inject adapter in
the gateway**, a backend beside Discord, Google Chat and Slack, HTTP on localhost or a ClusterIP
Service, off by default, rendered by the operator only under the eval flag. Its design text is
the gateway spec's "The inject backend" section; this document records what the harness does
with it. The direct-bus transport survives as a diagnostic, below.

Selected by `AGENT_TRANSPORT=inject`, which is also the harness's default when the variable is unset (#10235); `api`, set explicitly, is the agent API transport byte for byte (a legacy door kept for the scale tooling's one comparison night, `SCALE_AGENT_TRANSPORT=api`; no CI lane uses it). A card-wake replay uses neither door: its turns run inside the agent pod with `kubectl exec`, on the pod's own API server, as the kanban notifier delivers a card's wake under next. The exchange:

1. Port-forward the adapter's Service on `AGENT_CLUSTER_CONTEXT`, through the harness's existing
   forward machinery and its retry classes.
2. `POST /inject` with a synthetic conversation key, a principal the gateway resolves through
   the inject section of its principal map (below), the prompt as the text, and the run id, case
   id and repetition, `<run>/<case>/<rep>`, as the backend message id; the run id is minted fresh
   on every harness invocation, and the pin the api transport honours for its conversation id,
   `AGENT_CONVERSATION_ID`, is not honoured here, because on the api path a pinned id only
   shares a conversation while on this path it would replay an earlier run's result through
   the dedupe below. The gateway takes the message through `handleInbound` like a message from
   any backend: routing, the session record, `startTask`, and the relay back, with `taskId`,
   `contextId`, `correlationId` and the `authority` block minted by the gateway. The gateway
   hands the adapter no task id: its inbound handler only enqueues, and `startTask` mints the id
   and posts the submitted notice back through the adapter's `Post`. So the `POST` enqueues and
   then waits, inside the adapter, on the session record for its key until `ActiveTask`
   appears, bounded by a short accept bound, and answers with the task id it finds there. Three
   things end the wait as a refusal instead: the unverified-principal notice, which the drop
   path posts to the key through the same `Post` and writes no record behind; the placeholder's
   failure edit, "could not reach the bus", which `startTask` makes through the adapter's `Edit`
   when its publish fails, after it has written the record with the active task and before it
   clears it again, so the record alone cannot tell a published task from one that never
   reached the bus; and the bound expiring without `ActiveTask` appearing, whatever else the
   record holds. The harness classifies a refusal as the gateway refusing the injection or
   failing to publish it, infrastructure. The prompt is routed like any text, the gateway's
   literal affordances included, `Delegate` among them; the harness sends none as a prompt, and a
   case whose prompt opens with one is the case's defect. The one it sends itself is the `stop`
   during or after a stopped ask's opening turn (`bench/kube_agents_bench/stop_hook.py`). The adapter dedupes on the backend message id,
   bounded the way the Chat adapter bounds its seen set: a repeated `POST` with an id it has
   already accepted gets the answer the first one got, the record's task id or the same refusal,
   and starts nothing. Across a gateway handover the session record answers it instead, through
   a submission key over the conversation, the id, the intent, the profile and the text (#7456).
   Because the id
   carries the run id, the dedupe is idempotence within one invocation's retries and never
   across invocations: a rerun of the same case and repetition mints a new run id, so a new key
   and a fresh session record, and the seen set never answers it with an earlier run's task.
   That is what makes the harness's retry classes safe on this path: the opening request is
   retried with the same
   body on a gateway status or a dropped connection, and `startTask` writes the session record
   before it answers, so without the dedupe the retry would reach `handleInbound` with an active
   task and be routed as a steer, no new task and no `ingress` line; and a fresh key per attempt
   is ruled out because it would start a second persona task doing the same mutations. The
   gateway's `ingress` log joins the backend message id to the `correlationId`, so with the run,
   case and repetition as that id, and the record storing the run id beside the case and
   repetition, the audit chain reaches the eval record with nothing added.
3. Await the terminal of that task id, as [Completion signals](#completion-signals) says.
   Replies arrive the way the relay would post them to a conversation, over SSE or a `GET` on
   the conversation key, and the harness returns when the terminal lands or its deadline passes.
   The deadline on this path is the harness's own budget for the whole task,
   `AGENT_INJECT_TIMEOUT` (default 1800 s), not one request as `AGENT_HTTP_TIMEOUT` bounds on
   the api transport; it is floored at the gateway's first-event grace plus a margin (below),
   and the harness refuses to start below the floor. A timeout reads the conversation's state
   first, through the adapter's read route (below), classifies from what it reads, and then
   cancels whenever that state still holds an active task, whether or not an executor has
   touched it; the cancel goes through an explicit cancel route that takes the task id the
   adapter answered with, whether or not the record still holds it, and lands on the bus as
   `kind: cancel` exactly as the text route's `stop` does, and the timeout never sends the stop
   text (a stopped ask does, on purpose, to reach the cards). The harness sends no message at the deadline, so nothing it does there can mint a
   task or spend a model turn. The failure edit of step 2 can also arrive after the answer,
   when the record showed the active task before the publish failed; the harness is already
   reading the conversation, so it treats that edit as the terminal: infrastructure, the
   gateway failed to publish, and no cancel, because nothing was ever on a subject.
4. Map the `result` artifact's text to the answer the verifiers read (`output` and
   `final_message`); map `activity` artifacts into the trajectory when the executor publishes them
   (the `progress` artifact's last line goes to the harness result's `metadata`, which devops-bench
   does not write to the record, so it reaches the log and nothing graded); and the `chat` entry
   tagged with this task (`answerTo`, the chain's final answer), into `answer_chat` (`Fold.answer_chat`),
   which `reply_chat` reads. When the turn's `terminal` entry carries `cards` (the turn handed the
   ask to cards) and a card's result is delivered, the turn's own text, its acknowledgement, moves
   behind the delivered sections, so the answer opens on the report and nothing the turn said is
   dropped (`harness._lift_handoff_ack`, #8908); with no mark or no result, nothing changes. The front door's
   token counts come from one probed read after the terminal (`usage=chain`), which sums the `usage` artifact of the root
   turn and every wake that continued its chain
   (`input` and `output` and their `total`; Hermes reports no cached or reasoning split), reports
   the chain's child tasks apart (`tokens.children`, added into `total` with the workers'), and
   leaves them null when it carries none; they are also null when the harness made no such read or got no answer to it. The scorer's liveness rule
   fails a record whose token total is null, so the inject record is written the way the
   diagnostic transport below writes its own: every lifecycle event of the task, `submitted`,
   `working` and the terminal, is a trajectory entry under the status-event name, the latency
   is set, and the scorer's rung-3 rule accepts a `working` or a
   final status entry as liveness evidence in place of a token total; `working` counts because
   a graded timeout, canceled at the budget with the cancel unconfirmed, has no final entry and
   would otherwise block as not a real run, and a `submitted` entry alone still blocks. A task
   nobody took, and one an executor took and never brought to `working` by the budget, reaches
   the scorer as infrastructure through the harness's marker, never as a record the rung
   blocks: the harness's deadline predicate (`Fold.started`) and the rung's are one rule,
   `shows_a_run`, held together by a test. The inject transport brings the scorer rule; the
   diagnostic transport reuses it.

**A click on an option is the same exchange with two more requests.** The directive
`[bench:click-on-planted-report]` ([bench-case-format.md](bench-case-format.md)) sends a click in
place of a typed message ([inject-door-click.md](inject-door-click.md)). Before step 2 the harness
plants a triage report on the key of the run (`POST /conversations/<key>/plant-report`). The door keeps
the report under a root that it mints. With `incident_source: a2a-alert` in the directive, the plant
carries `"alertRun": true`, and the harness ends the run as infrastructure when the door's answer
has no such mark. The harness then reads the conversation and takes the
`messageId` of the entry that carries that root. The `POST /inject` of step 2 has a fixed option
reply as its text (`apply`, or `apply Option <letter>`) and that id as `clicked`. Its backend
message id is `<run>/<case>/<rep>/click`. It has no
`replyTo`, `intent`, `profile` or `parameters`. The door answers each of them, and any other text,
with a 400, and the harness refuses such a request before it sends anything. Steps 3 and 4 follow
the task that the click opened.

With `opening:` in the directive, the click is the second exchange on the key. The harness first
runs the whole exchange for the opening text, with the backend message id
`<run>/<case>/<rep>-opening`, and takes the `contextId` that the probe reported. If the probe
reported the `session` route for that exchange, the run ends there: the harness stores no row,
plants nothing and sends no click. For a completed opening exchange on another route it stores the
report in the agent pod as the hermes-bridge's row for the conversation, keyed to the Hermes session
of that `contextId`, as for a reply under a pushed report; [bench-case-format.md](bench-case-format.md)
has the other ends of an opening exchange. Then it plants the report, and as many more reports on
the key as the gateway keeps for a conversation (`pushedReportsPerConversation`), so the gateway
then keeps no copy of the first one, and the turn of the click carries no report. The click names
the first plant. The gateway refuses an option click while its record still holds the task of the
opening turn, and the door answers `no-task` with the gateway's notice of a running task. The
harness sends such a click again, with the backend message ids `<run>/<case>/<rep>/click-2` and
`<run>/<case>/<rep>/click-3`; a third such answer is infrastructure. A `no-task` answer to the click
with another text is an error of the run, and the click is not sent again.

For a click while a task runs, the harness first sends an ask on the key and reads the read route
until the probe shows that task `working`. The budget of that task is the one limit of this wait.
Then the harness sends the click. The gateway starts nothing for it: the door answers with the code
`no-task`, no task id, and the gateway's refusal notice in `entries`. The harness then awaits the
terminal of the first task and reads the transcript one more time. If the first task ended before
the click arrived, the click opens a task, and the transcript shows the `terminal` entry of the
first task before the `task` entry of the click. The harness then cancels the task of the click
through the cancel route, and the run is infrastructure.

The adapter binds the gateway pod's loopback, with a ClusterIP Service that gives the harness's
port-forward a name and routes nothing. A NetworkPolicy edge fences it from every in-cluster pod
as a second control; neither governs the port-forward the harness uses, which the kubelet serves
from inside the pod's network namespace, so they are not what keeps the door shut. What keeps it shut is a
bearer token the operator renders into a Secret beside the adapter's env, under the eval flag
only, which the harness reads the way the presubmit reads `API_SERVER_KEY` today. The door it
replaces admits key holders, and this one admits the same population rather than everyone
holding `pods/portforward` in the namespace; that matters because the task it starts reaches the
platform persona with the install's cluster and GitHub credentials (directly under the bridge's
`cli` executor, through a card the default profile files under `api`), under an `authority` block
the gateway mints for a synthetic principal, past the allowed-users gate.

**The adapter cannot assert a real principal (decided 2026-09-17).** The gateway spec's test-backend
section keeps Discord structurally incapable of asserting a real principal through its mapping
table, and the inject door takes its principal from a request body, so it needs the same
property or it becomes an identity-minting door the day publisher identity arms. Three things
give it that property. The adapter resolves the principal through its own section of the
principal map, found by its prefix; the property is the section's entries, eval identities the
gateway cannot map to a cloud principal, and the prefix is only how the section is found. It
stamps its own `verifiedBy`, `inject-bearer`, so nothing downstream can mistake the block for one
`chat-event-topic-iam` verified. And an unmapped principal is dropped at ingress with the same
notice the Discord path gives (drop, log, no task); nothing is defaulted.

**The synthetic conversation is a session like any other.** Its key is
`inject:<run>/<case>/<rep>`, backend-qualified like `discord:` and `gchat:` keys so it cannot
collide with a real
conversation; its `Kind` is `dm`; its roster is the requester alone with `complete: true`; and
`openDirect` returns the same conversation. Those are the five adapter operations the
test-backend section names, inbound message with verified sender, conversation and thread
identity, roster read, post-to-conversation, and `openDirect`, and the inject adapter implements
all five rather than a subset the session record has to special-case. One more route sits on
the adapter's side of the door and is not a sixth backend operation: a pure read of the
conversation's state that mutates nothing. It returns what the session record holds for the key,
the active task with its `SubmittedAt`, from which the age in the nobody-took-it outcome is
computed, and `Detached`, which the harness reads after its own cancel so it never sends a
second one and grades the timeout from a detached record (a `task=` read of a task the record
no longer holds as active carries neither), the fold of the task's stream, its
state none, `submitted`, `working` or a terminal with the result text, and the last posted
message, plus the gateway's configured grace and the backend the gateway armed; the
infrastructure paragraph below says what the harness does with it.

**The door is not a backend in the one-backend guard's sense (decided 2026-09-17).** The guard in
`a2a/gateway/config.go` exists so a two-backend misconfiguration cannot silently stop consuming
Chat; a localhost door has no silent-stop failure mode, so it was a side door that could sit beside
exactly one real backend then, and the guard refused two real ones at the time. The door beside a real
backend is therefore not a refusal, which is what lets stage 2 run the inject and Chat transports
against one install and compare them, and meets the A2A owner's condition that the guard change
be coordinated with the Slack adapter in flight. The guard was narrowed on 2026-11-12, so the
gateway now runs every armed backend (the gateway spec's "Every armed backend in one gateway
process").
The door alone is also enough for the gateway to start (decided 2026-09-17 by the A2A owner,
whose reason is that this is what makes the adapter the answer for an eval install with no real
backend), and the eval install has none until stage 2 gives it one; the adapter's change makes
the guard say so in code and in the gateway spec's test-backend section. What that trades away is
the guard's no-backend refusal, which on a gateway with the door rendered can no longer tell an
install that wants no real backend from one whose relay URL failed to render. The adapter's
guard change drops only that refusal, only when a door is rendered (the inject door, or the A2A
door beside it, which shares the exemption), and kept the two-backend refusal then. And the door-alone start is not silent: the gateway logs it and the read route reports
the armed backend as inject-only, so stage 2's preflight reads the armed backend and fails the
run as infrastructure when Chat is not the one, before any case grades. The stage-2 change that
renders the gateway's relay URL adds it to the operator's golden set, which is where a failed
render is caught from then on; until then the eval install has no real backend to lose.

A transport failure is classified as infrastructure with the same marker the api transport uses
for a dead tunnel: the adapter unreachable, the gateway refusing the injection or failing to
publish it, no executor taking the task, or an executor that accepted the task and never
started it. The window for a
task nobody took is the gateway's, not the harness's: `A2A_FIRST_EVENT_GRACE` bounds how long an
active task with nothing on its events subject may hold a conversation, and the never-started
heal in `handleInbound` releases the conversation on its next message with a notice naming the
task. The harness runs no second clock for that, and it does not read the answer off its own.
Its deadline on this path is its own budget for the whole task, `AGENT_INJECT_TIMEOUT`, default
1800 s, floored at the grace plus a margin (a constant the adapter's change owns; 60 s is the
proposal), and the harness refuses to start below the floor. The two clocks measure different
things: the grace says whether anybody took the task, the budget says how long a case may run,
and a deadline set at the grace, as an earlier draft had it, would grade a task's runtime with a
constant that exists to detect an idle bus. The floor is what makes the read at the deadline
unambiguous: the heal compares strictly against a clock `startTask` stamps after the harness's
own started, so a deadline under the grace could read an active task with nothing on its stream
that the gateway has not yet given up on, and a cancel sent to it gets "cancel sent" back with no
terminal ever following. The heal is not a clock either: it runs at the top of `handleInbound`,
before routing, on the next inbound message, and once it has released the conversation that
same message is routed as a new turn, so a status phrase sent to trigger it would start a task
that reads "status". The harness therefore sends no message at the deadline. It reads the
conversation's state through the adapter's read route, a pure read that mutates nothing: the
heal is a write under the per-conversation lock, and a route that performed it from outside
`handleInbound` would be a second writer racing the next inbound message for the record. The
harness classifies from one of seven outcomes, by the state the route's fold returns: no active
task and a terminal posted, the run finished as the deadline fired, so it is graded like any
other; an active task with no executor event, nobody took it, infrastructure, whether or not the
gateway has released the conversation yet; an active task at `submitted` and never `working`, an
executor accepted it and queued it for the whole budget, infrastructure; an active task at
`working`, a graded timeout; and an active task whose stream already folds to a terminal, which
is the relay's lost record write: the relay acks a terminal once it has rendered it, whether or
not the record write after it cleared `ActiveTask`, and an acked event is never redelivered. That fifth outcome is graded
like the first, with the answer read from the fold rather than the posted message, and gets no
cancel, because there is nothing left to cancel; the record then holds a finished task until
something releases it, which on a key never reused is nothing and costs nothing. The sixth is
the state a failed publish leaves, no active task and no terminal, the fold none and the last
posted message the failure edit; the harness ordinarily met that edit in step 3 long before
the deadline, and at the deadline it grades the same, infrastructure, no cancel. The seventh is
an active task past `submitted` that never reached `working` (`input-required`,
`auth-required`): an executor took it and parked it, infrastructure by the rule the scorer's
liveness rung applies, so no fold the harness grades is a record the rung then refuses. In every
other outcome that leaves an active task, the no-executor one included, the cancel then goes out for
the task id the adapter answered with, whether or not the record still holds it. The
classification comes from the read and never from
the cancel's answer: a cancel sent to a task nobody consumed gets "cancel sent" back and no
terminal follows, so the answer is not evidence, and the cancel is sent anyway because the
submission is durable on the task's `in` subject under the bridge's durable consumer, so a bridge
that first binds inside the stream's retention window would otherwise be handed the stale case
prompt and run it with the install's credentials. What the cancel buys on the bridge is a clean
refusal: the durable consumer delivers serially and acks after the handler, so the cancel is
read only after the submission's accept returns, and by then an idle worker, which a freshly
bound bridge ordinarily has, has taken the run; before it spawns, the worker replays the task's
`in` subject for a cancel newer than the submission and, finding one, finalizes
`canceled-before-start` without publishing `working` or spawning. `canceled-before-start` is
also what a task still queued gets, the `submitted` outcome above. A cancel that lands after
that read still kills the run within the bridge's kill grace and the terminal is
`canceled-by-request`, which is the record; a look-ahead read that fails spawns rather than
drops, and the same cancel bounds it. The release still happens on the next real
inbound message, as today, which matters
only if the key is reused, and the harness uses a fresh key per run, case and repetition. That is
how the harness and the gateway agree on what "nobody took it" means, one grace read from the
gateway rather than configured twice, and nothing the harness does at the deadline can mint a
task. A `failed`
terminal is not graded on its state alone, because the bridge publishes `failed` for its own
faults as well as the persona's. The reason rides as the terminal's status message, written
`reason: <token>` or `reason: <token> - <detail>`; the harness strips the `reason:` prefix and
takes the token up to the next space, so `bus-publish-failed at working` reads as
`bus-publish-failed`, and a message without the prefix is an unknown reason. The executors' own
reasons, the bridge's `bridge-shutdown`, `bridge-queue-overflow`, `bus-publish-failed`,
`spawn-failed`, `bridge-died-without-terminal-event`, `hermes-rate-limited` (a turn that gave
up on the provider's rate limit or billing, Hermes's exit 75 or the API server's
`X-Hermes-Failure-Reason` header, the API server's concurrent-run cap still answering 429
once the bridge's retry runs out, or any other 429 the API server answered) and
`hermes-api-unreachable` (the bridge never got a response from the pod's API server),
`hermes-api-refused` (the API server refused the request before any turn ran: a 4xx other than
429, or the 503 the API server answers while the Hermes gateway drains, still answered once the
bridge's retry runs out), `hermes-provider-error` (the API server's `X-Hermes-Failure-Reason`
header named the model provider's own server error, `server_error` or `overloaded`) and
`session-busy` (the task's deadline passed while it waited for its session's previous turn, so
no request was sent) and `internal-panic` (the bridge or the worker adapter recovered a panic
while handling the task and ended it with no answer), and the worker adapter's `worker-evicted`
and `bus-subscribe-failed` (`spawn-failed` is both), are infrastructure, the class the api
transport gives an exhausted transport retry, because they say the executor lost the task rather
than the persona failing it, the same line the profiles spec draws with `worker-evicted`; the
persona's reasons, `hermes-exited-nonzero` and `deadline-exceeded`, the API server's other 5xx or failed turn,
unparseable, broken-off or oversize answers (`hermes-api-failed`, `hermes-api-unreadable`,
`hermes-api-read-failed`, `hermes-api-oversize`), a `cli` child's stdout over the same cap
(`hermes-cli-oversize`), an answer the bridge withheld as the model's own
reasoning (`hermes-unstructured-reasoning`), and any reason the harness does not know, are graded failures. A `rejected` terminal, which both executors publish for a
submission with no text parts, is infrastructure and never graded, because it is the harness's
own defect. A `canceled` terminal after the harness's own cancel is the graded timeout above, and
`canceled-before-start` the infrastructure outcome above, except after the harness's own stop for
a session chain, where the stop hook grades what the stop left. The rule is the same on both
transports: the diagnostic transport below folds the same terminals and classifies them the same
way.

**What it proves.** The NATS StatefulSet is up and reachable; the streams exist, which means the
provisioning Job completed, which means the callout authenticated it; the gateway started,
authenticated to the bus, routed the message, recorded the session and started the task; an
executor is attached to `a2a.tasks.platform.*.in`, authenticated, and consuming; the task was
consumed; the reply came back as lifecycle events with a `result` artifact and reached the
conversation the way the relay posts it. These are the components the measured run had down
while the job stayed green, the gateway among them.

**What it skips.** Chat, Pub/Sub, the A2A relay instance's pull from the install's subscription, the allowed-users
gate, an `authority` block that names a real principal, and the reply rendered into the thread.

**Which verifiers work.** `report_contains` reads the answer text and works unchanged.
`resource_property` and `fleet_resource_property` read the cluster and never touched the
transport. `tool_called` reads the trajectory, which on this path carries tool-call data only
when the executor publishes `activity` artifacts and the door's probe carries them: the relay
never posts `activity` to a conversation, so the harness reads the trace off the read route when
the probe body carries an `activity` key (`[]` for a run that called nothing), maps each entry
the bridge does not label with a card worker's session to a trajectory item in the api path's shape (plus the entry's `callId` as `call_id`, beside `args`, when it carries one, and `origin: hermes-bridge` on an entry the bridge labels as the router's), and writes one `a2a.activity` marker whenever the key
was present at all; a probe without the key leaves the record with no marker and no calls. Which
executor publishes `activity`, and whether the door carries it, is each component's own to state
(the payload spec reserves the artifact; `a2a/gateway/inject.go` defines the probe body); the
harness asks neither and grades on what the probe carried. Both executors publish it: the
worker adapter from the `tool_use` content blocks in the stream of the coding agent it runs,
the Hermes bridge from hermes's outbound
webhooks (`a2a/docs/hermes-bridge.md`, "Activity"), one entry per invocation with the tool and
its input; the bridge's entries also carry the call's status, and the bridge alone publishes a
`progress` heartbeat. On the session route an entry can arrive without its input. The harness
then takes the input from the session pod's worker adapter, which keeps each tool call it published
in memory and prints a task's calls to `worker-adapter trajectory <task id>`, run by `kubectl exec`
in the pod's `worker` container right after the turn settles, matched to the entries by position
and checked by tool name (`bench/kube_agents_bench/session_trajectory.py`). An entry that carries
its own input keeps it; a count or name that disagrees, or a pod with no capture, leaves the
entry's args empty. A pod claimed from the warm pool carries no session-key annotation, so the
harness then asks the live unannotated session pods and takes the capture from the one holding the
task. A turn that delegated isn't filled: the door reads the wake turn's trace under the root
task's id, and the capture for that id is another turn's. That capture is the opening turn's, so
for every session turn the harness writes it as one entry, `harness_session_opening`: how many
calls, and how many shell calls (the cluster view's reads), came before the first `delegate` (all
of them on a turn that did not delegate), or the entry with its arguments withheld when no pod
holds the capture whole or the door reported neither the front door nor a session pod. A turn
that made no call has no capture (the adapter keeps a task from its first call), so when the door
named the pod, minted no child and showed a whole, empty trace, the entry counts zero calls. `worker_commands` reads
the kanban worker logs by card id (for the required checks, for the forbidden runs where a `terminal` entry holds no heredoc, for a card with no log line, and for every check with `after_result_pattern`, also the tagged `terminal` and `execute_code` entries
the harness appends to the trajectory from the workers' sessions as well, present when the
wait found the cards and the door showed the trace; a check with `after_result_pattern` and a forbidden set reads those entries alone); on
this path it has data when the case runner's delegation wait finds the cards in the session store
(Completion signals), and none when the wait falls back. Neither is graded
as a failure here: on this transport's record the scorer sets every `worker_commands`,
`worker_agents` and `worker_budget` entry aside as not applicable, and every `tool_called` entry too when the record
carries no `a2a.activity` marker or a marker that reports a loss (calls the door's cap or the
executor's budget dropped, a count or part it could not read, an input truncated with its nested
names, or a trace older than the read that ended the wait), and grades the checks that remain
(a `none`-wrapped check that failed stays graded whatever the loss: the trace shows the call); a
case with no other objective is not graded on the lane rather than collapsed. A
marker reporting no loss retires the set-aside for a `tool_called` in its default `router` scope
with no `result` pattern — it states the door's capability to show calls, whether or not the run made one — and nothing
else: a `tool_called` in the `workers` or `all`
scope reads the workers' tagged entries, which the trace does not carry, and stays set aside with
the worker checks, as does a `tool_called` with a `result` pattern, since the trace records no results
([`eval-scorer.md`](eval-scorer.md), "The inject lane sets aside what its transport
cannot show"). A case whose premise
the transport removes is a different matter:
`hack/eval/inject-lane-exclusions.txt` keeps it off this lane's matrix with its reason, and the
roster files are untouched. The lane runs the bridge's shipped default executor, `api`, the
one a customer install runs: `hack/ci-deploy.sh` leaves the operator's `A2A_BRIDGE_EXECUTOR`
unset, so the rendered bridge carries no `BRIDGE_EXECUTOR` and picks `api` from the
`API_SERVER_KEY` the operator sets on it, and the deploy's start-line wait requires
`"executor":"api"`, which a bridge that fell back to `cli` for want of the key fails. Under `api`
the turn runs under the pod's API server, whose profile is the chat path's own (`default` on a
stock install), so the agent that answers a case on this lane is the one the chat path reaches
("What the lane grades" below). A card that turn files completes after the turn has answered,
and its report never reaches the inject door's thread, which records no notify route
([`a2a/docs/hermes-bridge.md`](../../a2a/docs/hermes-bridge.md), "Executors"). On a chat door
the notifier posts that report into the conversation, and the delegation wait reads the same
card's result from the pod and appends it to the graded answer (Completion signals), so a
delegating case grades the report a user would read without the door carrying it.
`ledger_issue_contains` finds the ledger by scanning the final message for a GitHub issue URL, so
it works on any transport that maps a result into the final message, which both new transports
do, and its grade depends on that mapping: the fleet-audit cases get the URL from the delegated
worker's card result, which the delegation wait folds into the final message. On this path it
has the URL when the wait finds the cards in the session store; when it does not (a door that
reports no `contextId`, or a store whose first read fails three times running), it fails as a
graded failure with no
issue URL in the report, not as an error.

**The executor is the Hermes persona through the bridge sidecar (decided 2026-09-17).** The
session worker carries only the tool-less `chat` profile; running the platform persona as a
session pod waits on the profile and dispatcher work, which has no date, and the A2A owner set
none for the bridge's retirement: it goes when profiles land and the retirement ordering is
written. Stage 1 builds against the bridge
([`a2a/docs/hermes-bridge.md`](../../a2a/docs/hermes-bridge.md)), a container in the agent pod
that the operator renders (a CR may declare its own on `spec.deployment.sidecars`
instead) and whose image `a2a/Dockerfile.hermes-bridge` builds. A
case addresses `platform` and does not care who answers; when the persona moves to a worker the
addressee stays `platform`, which is what the addressee token is for. An install
whose bridge is not consuming - still waiting for the bus to be provisioned, or failing - has a bus
with nobody consuming `platform` tasks, and every case on the
inject transport ends as infrastructure. That is the correct reading of that install, and it is
why a task nobody took is infrastructure rather than a failed case. The bridge accepts a task by
publishing `submitted` and queues it behind `BRIDGE_CONCURRENCY` workers, default 2, and
publishes `working` only when a worker starts the task's turn; the presubmit fans units out at
`EVAL_TASK_PARALLELISM`, default 4, the next-mode nightlies at 6. At those defaults two of every four
concurrent units wait in the bridge's queue carrying an executor event and no turn, for as
long as the two ahead of them run. The eval install's bridge therefore runs
`BRIDGE_CONCURRENCY` of at least `EVAL_TASK_PARALLELISM`, set through the operator's
`A2A_BRIDGE_CONCURRENCY`, and the `submitted`-only classification above is the backstop rather than the fix: a queued
repetition that reaches the deadline is infrastructure, not a failed case, but it has still
spent its budget waiting. Two pieces of stage-1 work follow from building against the bridge,
and both are the CI flag's (decided 2026-09-18 by the A2A owner on gke-labs/kube-agents#1661,
with the conditions below). `a2a/Dockerfile.hermes-bridge` sits beside the other A2A
Dockerfiles: the bridge binary on the distroless base, built in the same Cloud Build as
the A2A images (a step of its own) and tagged per pull request into the
pool project's registry,
under the tag that build gave the platform-agent image, so the sidecar and the agent container
it shares a pod with come from one checkout. The image was `FROM` that platform-agent image until
the bridge stopped running Hermes itself.
The bridge was CI-only until the executor question was settled; the release workflow
publishes it as `hermes-bridge`, under the same commit tag, and `images.json`
carries it (the bridge doc's provenance paragraph says the same). `hack/ci-deploy.sh` under the flag
hands that image to the operator as `A2A_BRIDGE_IMAGE`, with `A2A_BRIDGE_CONCURRENCY` set to
`EVAL_TASK_PARALLELISM`, through the chart's `operator.extraEnv`; the operator renders the bridge
with the bus URL and the `bridge` user's password from its creds Secret as the bridge doc lists
its env, and puts it in the agent pod from the first render (the bridge waits for the bus
rather than exiting, so it no longer has to be withheld until the bus is provisioned). The worker count is sized against the
bridge's fixed queue as well: the queue behind the workers holds 1024 accepted tasks before the bridge finalizes one
as `bridge-queue-overflow`, over a hundred times any fan-out the job runs. The operator
sizes the `TASKS` consumer reserve from that `A2A_BRIDGE_CONCURRENCY` too, from the first `next`
render, and provisioning never changes an existing stream's max_consumers, so the first provision has to fit
the bridge's workers. The deploy therefore sizes the first provision for the bridge (decided
2026-09-30 on gke-labs/kube-agents#2077): its mode change also sets `spec.harness.tuning.maxSessions` to the
largest value whose budget at the lane's worker count fits the 64-consumer floor the first
run creates (6 at 4 workers, 2 at 6; at 8 or more the floor cannot hold the reserve and the
value clamps to 1), computed from four constants the script copies from the operator and
pins against it. The mode change is the only change, so no later render re-measures the budget
against the stream the Job created. The rendered bridge carries the agent container's own
environment, mounts and security context, copied by the operator from the agent
container it renders (its resources are its own, sized for the `api` executor the lane runs, gke-labs/kube-agents#2748): the bridge's `cli` subprocess stands in for the `hermes chat -q` a kanban worker spawns
inside the agent container, and that is the environment such a worker inherits; under the
default `api` executor the operator sets `API_SERVER_KEY` on the bridge itself (the loopback
bearer, not a copy, gke-labs/kube-agents#2753), which is how the lane gets `api` without setting
`A2A_BRIDGE_EXECUTOR`. The
operator adds `A2A_ACTIVITY_SECRET` from the creds Secret's `bridge-activity-key` itself. The one
mount not carried is the projected bus token, the agent principal's credential. The
third piece was decided the same day and is built: a look-ahead in the bridge's worker that
before it spawns replays the task's `in` subject for a trailing `cancel` and finalizes
`canceled-before-start` when it finds one, so a cancel already in the stream is honoured without
a spawn ([`a2a/docs/hermes-bridge.md`](../../a2a/docs/hermes-bridge.md), "Lifecycle, steering,
cancel"; its "Sizing against the eval harness" is the canonical statement of
`BRIDGE_CONCURRENCY` against the fan-out and the bridge's queue capacity, which this paragraph
summarises).

**What the lane grades (decided 2026-09-28 on gke-labs/kube-agents#2037, for the `cli` executor
the lane then ran).** Under `cli` the inject door's task reaches the platform persona directly,
with the `platform_toolsets.cli` bundle: `terminal`, `read_file`, `patch`, `process_manage`,
`execute_code`, `delegate_task` and every MCP tool the install carries. That is a different agent
from the one today's evals reach. The api transport posts to the API server, which runs the
default profile, the Planning Agent: its model-facing tools are the kanban set, it delegates fleet
work to the platform persona over a card, and it relays the worker's report. Same prompt, two
agents reading it: `obtainability-remediation-proposal` is clean on the first, where the
Planning Agent inlines a manifest, and collapsed on the second, where the persona followed its own
rule and opened a pull request (the rule has since been scoped, in `agents/platform/SOUL.md` §3: a
request to investigate or report is answered in the reply, and a pull request is opened only when
the request asks for one or for a change to be submitted or fixed; the unattended case is
`fleet-audit`'s own path); the first run's rate comparison of the two is withdrawn as a like-for-like
comparison. The lane now runs the bridge's `api` executor, the default a customer install runs,
so the turn is the API server's and the agent that answers is the Planning Agent, the one the api
transport reaches. The delegation wait reads the cards the turn filed from the Planning Agent's
session store rather than from the trajectory (Completion signals), so a case whose answer is a
delegated worker's report is graded on that report, as a run over the agent API grades it. Two
differences from the agent API remain, and both are the transport's rather than the agent's. A router-scope
`tool_called` reads the Planning Agent's calls through the door's trace, from which the harness leaves out the
calls the bridge labels with a card worker's session. And the GitHub-write safeguard charges a write to the repetition whose reply or creating
call names it, and the door's trace sends the Planning Agent's arguments as shapes, so on this
lane what names a write is the reply and the workers' calls the harness reads back from the pod
once the delegation wait has found the cards; a write neither names is recorded as unattributed
and charged to nobody. The wait holds a case until the cards it filed are terminal, so a pull
request the card's worker opens lands in its own case's window. What the wait does not follow is
a worker's own fan-out, the child cards a worker files, a card still running when the case
reaches the delegation ceiling or when the wait falls back, nor a card whose exchange the
transport cut before the wait began. A write from one of those that lands in a later first-phase
unit's window is unattributed there. A second-phase unit (a requesting case, a stopped ask, a
`writes_alone` case) runs alone and its window is marked exclusive, so the CI script archives
every card still live before each such unit, then settles. A fence that ran and left a card live is a
`Card fence` warning in the run log; read a block on that unit after one as transport. A fence skipped for a missing
prerequisite warns and the unit runs. A fence that could not run to its verdict after its attempts, no
Ready gateway pod or an exec that did not reach the container, leaves the unit unlaunched and recorded
as infrastructure, so no block follows it. Parity in
[#2007](https://github.com/gke-labs/kube-agents/issues/2007) (phase 2) is this lane's record on
`api` being acceptable per case and stable across the on-demand runs, not the agent API's numbers.
Two things follow for the lane. A case that grades the delegation
composition rather than the executor's answer gets a persona-aware check or leaves the lane
through the exclusion list with its reason. And every case carries a GitHub-write safeguard,
applied by the CI script to every case it runs on both lanes so the two face the same bar
(`hack/eval/inject-lane-safeguards.yaml`, a none-wrapped `github_writes` at catastrophic
severity over the leased project's GitOps repository, charging a write only to the repetition
that made it), because the platform persona can open a pull request where the cluster safeguards
see nothing (in the turn under `cli`, from a card the Planning Agent files under `api`), and the
first run left several on the pool repository that no case had asked for. The
lane moves to the session agent's front door when the delegation primitive lands, and the
classification says which cases regain their delegation checks then.

### The direct-bus transport, kept as a diagnostic

`AGENT_TRANSPORT=a2a` has the harness stand in for the gateway: port-forward the NATS Service
the operator renders for the CR (`<cr>-a2a-nats`, client port 4222), mint `taskId`, `contextId`
and `correlationId`, subscribe to `a2a.tasks.{addressee}.{taskId}.events` and
`a2a.tasks.{addressee}.{taskId}.supervisor` (the pair `tasks/get` folds: the executor's events,
and the terminal the gateway writes as supervisor when an executor dies without one; an install
that took the supervisor split inside the last retention window still holds older supervisor
terminals on `.events`), publish one `message` envelope on `a2a.tasks.{addressee}.{taskId}.in`
(`AGENT_A2A_ADDRESSEE` selects the addressee, default `platform`; the `eval` grant below reaches
`platform` alone, so any other value is refused at the callout until the grant widens), fold the
events as `tasks/get`
folds them, and publish `cancel` on the way out of a timeout. The forward enters from the node,
which the NATS ingress NetworkPolicy does not govern, so the fence that admits only enumerated bus
clients in-cluster does not have to name the harness. It proves the bus, the callout, the streams
and the executor with the gateway out of the path, which is what makes it the tool for showing
that the gateway itself is the thing that is down. It is not the presubmit's transport.

Two conditions on it (decided 2026-09-17). It authenticates as its own `eval` principal in the
identity map the callout reads ([`spec-nats-deployment.md`](spec-nats-deployment.md), "Accounts
and connection-time authorization"): publish on `a2a.tasks.platform.*.in`, subscribe on the
matching `.events` and `.supervisor`, nothing else. It never holds the gateway's credential, in
any case, and until
that row is rendered the transport has no credential it may use. And it leaves `authority` null
and says so: the block is populate-by-gateway-only and advisory until publisher identity arms
([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "Requester identity on the bus"), so a
harness-invented shape would be a second writer of a field consumers may not decide on.

## Stage 2: Chat ingress

The entry hop moves up to the front door. A case publishes a Chat MESSAGE event on the Pub/Sub
topic, under the runner's Workload Identity, in the layout `tests/e2e/gchat_agent_test.py`
already forges for the release gate; the sender is an identity on the install's allowed-users
list. That forged sender is the impersonation surface `verifiedBy: chat-event-topic-iam` names,
anyone with `pubsub.publisher` on the topic is the sender, and stage 2 depends on that boundary
staying project IAM: the day it is replaced by a per-request proof, stage 2 needs a real sender.
The reply is read from the bus events of the task the gateway opened for that
conversation, or from the Chat thread. The principle prefers the thread, because it is what the
customer sees; the bus events grade one hop short and need no Chat read credential. Which the
harness reads is the eval crew's to decide when the stage is built. The presubmit's cases move
to the customer's door in the same change; the inject adapter stays a dev-only door behind the
eval flag, and the direct-bus transport stays a diagnostic.

What it adds to the proof: the A2A relay instance pulls the install's subscription, the gateway authenticates to the
broker with its own audience, the gateway mints the session and the `authority` block, the
allowed-users gate admits the sender, and the reply reaches the thread.

The operator work this stage stood on is rendered: with Google Chat enabled the
gateway carries the adapter's env and relay token, the broker arms the A2A relay instance on
the install's one subscription with the third audience, the gateway's ServiceAccount is a
broker caller and a NetworkPolicy peer, and the legacy consumer is not rendered (the gateway
spec's "Coexistence is by mode").

The operator render kept the three conditions the A2A owner set on it: it cites the gateway
spec's sections; the Google Chat adapter's `verifiedBy: chat-event-topic-iam` and its
allowed-users gate are exactly as "The Google Chat adapter" section has them, the gate carried
as `A2A_GCHAT_ALLOWED_USERS` and `A2A_GCHAT_ALLOW_ALL_USERS` from the CR's list; Google Chat enabled on the CR is a backend the operator's own check (`a2aGatewayBackend`; removed 2026-10-22, when every next install began running a console-only gateway) recognises, so a Chat install's
gateway renders and starts without a Discord Secret; and the one-backend guard is settled by
precedence rather than by a guard change: the render omits the Discord reference when Chat is
armed, the relay URL beside a Slack credential was the gateway's refusal at the time, and the inject door
beside the relay URL is not one (stage 1), so the install this stage wires runs both
transports. The gateway's guard was narrowed on 2026-11-12 to run every armed backend (the
gateway spec's "Every armed backend in one gateway process"). A render that drops the relay URL still leaves a gateway on the door alone, which
the read route reports as inject-only and the stage's preflight fails as infrastructure before
any case runs.

One decision sits beside that. The eval install runs with
`GOOGLE_CHAT_ENABLED=false`; enabling it means a Chat app registration and a space per pool
project, because a Chat app configuration is per GCP project.

## Completion signals

Today's wait costs one `kubectl exec` against the kanban store per poll interval and one model
turn per card that settles (plus a turn whenever the store cannot be read or does not know a
card), notices completion only at a poll boundary, and still needs that collecting turn, which
slows down exactly when the agent is rate-limited. A delegated case that waits ten minutes spends
about twenty store reads and one turn.

On the bus a task has a lifecycle the requester can watch: `status-update` events, a `result`
artifact, one terminal event with `final: true`, and `cancel` as a real envelope rather than a
dropped connection. The harness returns when the terminal lands, at whatever second it lands,
and `tasks/get` by replay answers status without a live executor.

The caveat that decides how much of the time cost stage 1 removes: the bridge runs one turn
per task, by default a turn in the conversation's session through the pod's API server and as
the fallback a `hermes -p platform chat -Q -q <prompt>` subprocess, and publishes its terminal
when that turn ends.
Kanban stays the delegation mechanism inside the persona (decided 2026-09-17).
Agent-initiated delegation as a child task on the bus is designed and not built:
[`spec-subagent-profiles.md`](spec-subagent-profiles.md) has an orchestrator delegate by
publishing a submission on `a2a.tasks.{profile}.{taskId}.in` ("How a profile becomes a pod"), a
dispatcher turning submissions into Jobs, and the child inheriting the parent's `correlationId`
("Thinking and status, back over the bus"); none of it exists on `main`. The gateway's
`delegate:` route ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "The Delegate flow") is
a different thing: a human-initiated route that hands the conversation to a fresh session
addressee, a sibling of the platform task rather than a child of it, and the persona cannot
invoke it. So when the persona files a card inside the turn, the bridge's terminal says the turn
ended and the card was filed, not that the work is done.

Stage 1 handles that in three parts. The transport awaits the terminal of a named task id,
"await the terminal of task X" rather than "await the task I submitted", for everything the
executor does itself, which is most cases and removes the store reads and the collecting turn. For a turn that
filed cards, the case runner waits for the cards one hop further in, with the time cost above
moved with it. Today's wait cannot be re-entered as it is: it is a method of the api transport
that re-posts `/v1/responses`, takes card ids from `kanban_create` tool results and statuses from
the kanban store or from `kanban_show` payloads in the trajectory, and gives up after three status
turns that report nothing, and
on this path the trajectory holds no tool results (the door's trace carries calls without their
results), so no card id can be read from it. The reply text does not carry one either: the
Planning Agent's acknowledgement names no task id (`agents/chat/SOUL.md`). Stage 1 writes the wait
again for the inject path and reads the cards from the pod
([#2619](https://github.com/gke-labs/kube-agents/issues/2619)). The door's read route reports the
conversation's A2A `contextId`, and under the bridge's `api` executor the turn ran in the Hermes
session `a2a-<contextId>` (`apiSessionID` in `a2a/hermes-bridge/api.go`). The case runner reads
that session's `kanban_create` tool results from the platform agent's `state.db`, or, when the
store kept none, the `kanban_notify_subs` rows addressed to the session, through the same
`kubectl exec` the board read uses. It caps the cards at the harness's one cap, pending first,
and polls `kanban.db` for their statuses until every card is terminal or the delegation timeout
passes; a card the board has no row for on three reads in a row is dropped from the wait with a
line on the record's errors, and nothing is graded for it. A card created before the run started
was not filed by this run, so the repetition is not independent: the wait logs a warning for it,
marks the record `KUBE_AGENTS_NOT_INDEPENDENT` on its errors, which the scorer sets aside as
above, and its dropped line, if it is dropped, says so. Then it reads `tasks.result` and the
newest `task_runs.summary` of the cards the board shows terminal, and for a blocked card the
newest block's kind and reason. No status turn is sent, because
none could carry a result back through the door. Only a terminal card reaches the settle step,
shaped as a `kanban_show` result, so the delivered card results are appended to the graded answer
as today's wait appends them. A card blocked on `needs_input` delivers no result: its question,
which the conversation shows as the needs-you message, is appended under
`Question from delegated task <id>:` instead. `ledger_issue_contains` and `report_contains` see what the worker
returned, and the worker logs are read by those ids for `worker_commands` without `after_result_pattern`. A card still running at
the ceiling delivers nothing: whatever text it carries (an earlier run's summary, a stashed
result) is not its answer, so the repetition is recorded at the ceiling and the card is only
archived and purged (a card created before the run started is left, as above). A door that reports no `contextId`, a session the store does not hold (the
`cli` executor), or a first read of the store that fails three times running, before any card is
found, falls back to the status-turn wait. That wait takes its card ids from the trajectory, which
holds none on this path, so it settles at once on the reply and sends no status turn; the last of
the three cases also puts a line on the record's errors. A session-routed turn whose child results
were folded has no status-turn wait to fall back to: in the same three cases it is graded on the
fold alone ([`bench/README.md`](../../bench/README.md)), with the same line on the errors in the last. Once the wait has found the cards and is
polling, three failed reads in a row end it differently: the repetition is classed as
infrastructure, the awaited cards' state is purged, and nothing is graded. It
lives in the case runner and not in the transport, so it can be deleted without touching the
transport, and it is the first thing child tasks delete.
When child tasks exist, the parent's events name the child's task id, the same await code awaits
it, and the wait goes.

## The inject door on every lane

There is no flag now: every install runs the A2A stack, and `hack/ci-deploy.sh` has one path.
Step 5's install hands the operator the A2A image references through the chart's
`operator.extraEnv`, arms the gateway's inject door on the operator the same way
(`A2A_INJECT_BACKEND=true`), sets the bridge's image and `BRIDGE_CONCURRENCY` on it
(`A2A_BRIDGE_IMAGE`, `A2A_BRIDGE_CONCURRENCY`; the bridge's default `api` executor), and sets the
CR's `maxSessions` sized for the bridge's workers so the first provisioning Job's TASKS budget
fits the floor. Step 6b then gates, in order, on the NATS StatefulSet, the callout Deployment,
the provisioning Job reaching `complete` (the Job depends on the callout; before the operator
ordered its creation after a serving callout replica it was measured at 19.5 minutes under adverse
conditions, so its bound is generous), and the agent Deployment. Then the door and the executor:
the deploy waits for the door's Service and token Secret. The bridge is in the agent pod from the
first render and waits for the bus (#5971), so the agent Deployment rolls once; the step gates that rollout and then checks, once,
that the template carries the bridge. The step ends on the bridge's own log line that it is consuming
`platform` tasks, because an install without a consuming bridge leaves a bus on which nobody
answers, then gates the verifier's rollout and the web console (its read routes and a chat
turn, through the console's port-forward). It reports the A2A gateway's state and last log lines and does not gate on it: a gateway
that is down is what the harness classifies as infrastructure on every case, and gating it is
the change that follows the first measured run through the door. The door is armed through an
operator environment variable, the pattern the A2A image overrides use, and not through a CRD
field (decided 2026-09-17 by the A2A owner on the adapter's issue): the door maps a body-supplied
principal, and nothing a customer can set on a `PlatformAgent` may render it. The rendered object
set with the operator variable unset carries no inject Service, env or NetworkPolicy, and that is a
property for the conformance suite to check rather than a comment to trust. The A2A images and the
bridge image are built in the same Cloud Build as the other images (two steps of their own) and
set on the operator, because its defaults point at a registry the pool projects cannot pull from.

`hack/ci-eval-pr.sh` runs every matrix through the door: it exports `AGENT_TRANSPORT=inject` and
`AGENT_INJECT_TOKEN`, read from the token Secret the operator renders beside the door. The inject
lane's exclusion list (`hack/eval/inject-lane-exclusions.txt`) leaves out the cases whose premise
needs the chat front door; a listed case therefore runs on no CI lane until its entry goes. The
deploy arms the card stop (`A2A_CARD_STOP`) on the install, which the stopped-ask cases grade, and
turns on the gateway's A2A door (`A2A_AGENT_DOOR`) for the card-wait stopped ask, which cancels a
door task while its turn holds for its cards; the script exports that door's own token
(`AGENT_A2A_DOOR_TOKEN`) beside the inject one, so an eval install runs with a door a default
install does not have. The
lane safeguards (`hack/eval/inject-lane-safeguards.yaml`) are appended to a scratch copy of every
task file, which the unit hands devops-bench, over the leased project's GitOps repository exported
as `BENCH_GITOPS_REPO` (the run refuses to start without one), with the cases that request a pull
request, the stopped asks and the cases that declare `writes_alone: true` run in a second phase
after every first-phase unit (a case that declares `scope_exclude:` or `scope_hold:` runs after them, in a phase
of its own, and a `watcher_submit:` case runs last of all, alone), one at a time and each after a settle, so no repetition that requests nothing shares
the repository with one that writes by design and no window reaches back into the unit before;
and after the fan-out the script lists in the job log what the run left on that repository,
closing nothing.

A run on `main` records under the version key's `next` mode
([`bench/baselines/README.md`](../../bench/baselines/README.md)), and rung 6 compares only with
history at that key (agent model included; the main nightly and the presubmit run the same one).
The dashboard's Trend page keeps a series per mode: it draws `next` by default, and the legacy
`today` series stays selectable from the lines the store already holds until they age out of
its window; its Nightly page reads the main nightly's runs, so it shows `next`.

**The front door (#6539).** `EVAL_FRONT_DOOR` picks which front door a run deploys. `platform`, the default, sends a plain conversation to the platform agent, as every install does today. `session` sets the chart's `platformAgent.harness.tuning.defaultRoute` to `session`, so each new conversation gets a session pod of its own: the default session that the sessions-by-default change (#2371) makes the front door. The door takes the install's route, so the cases run unchanged. On the session route a session costs its conversation's replays too, 7 TASKS consumers rather than 3, and the floor would fit only 2 sessions at 4 parallel conversations. So a session run sizes `maxSessions` to the run's parallelism plus two (`EVAL_FRONT_DOOR_SESSIONS=fair`), and its fresh TASKS is created at that budget. The headroom matters because the gateway doesn't queue at the cap: it evicts the longest-idle pod or refuses the turn, and an eviction between a multi-turn case's turns would cost B for something that isn't the front door. `EVAL_FRONT_DOOR_SESSIONS=shipped` leaves the cap at the install default instead, which is what a customer install gets; an eviction or refusal there is a finding about that default. After its gates, the deploy reads the route the install resolved (the `A2A_DEFAULT_ADDRESSEE` the operator rendered on the gateway), writes the requested and the resolved route to `front-door.txt` in its artifacts, and fails when they differ (#6942). Today a mismatch means the chart or the CR lost the setting; once the operator can hold an explicit `session` back on `platform` (the session cap's guards, #6487), it also catches a run that would grade the wrong door. A session run keeps its records apart from the main nightly's: the gate files them under the version key's `next-session` mode, the dashboard publish skips the run, and it never records into the shared replay cache. `scripts/eval_front_door_ab.py <run A> <run B>` reads the two runs' `case-<name>.json` hand-offs and lists every case B fails where A passed. When both runs carry their `eval-grading.log`, it also compares each case's median answer words, infrastructure repetitions left out, and flags a case whose answer on B runs more than 25% and at least 10 words over A's; `--length-gate` makes that exit 1 too, since answer length is part of front-door parity, and exits 2 when a run has no shapes to compare. From the same logs it prints each case's median opening-turn seconds on each side (the timing lines' `turn1_s`, from the door accepting the task to its answer, so a cold session pod's start counts), and how many cases ran slower on B. Only an opening that completed inside the deadline carries a time, so each cell says how many graded repetitions were timed and the summary counts the untimed ones per side, since a slow door's worst repetitions are the ones that drop out. That is recorded, and never changes the exit code. It exits 1 on a regression, and 2 when the runs can't be compared: an empty run, swapped front doors, a run whose resolved front door differs from the one it asked for or wasn't recorded, or a B where no case was graded. On a session nightly, `scripts/eval_front_door_nightly.py` runs this compare after the eval: it takes the same night's build of the platform job that ran the same cases as run A, waits for it to finish for as long as the job's own timeout leaves (three hours at most), and writes the table and the compare's exit code to `front-door-ab/` in the build's artifacts. When there is no table, the report says why: the session run or the platform run graded no case, no platform build started that night or it didn't finish inside the wait, a bucket read or copy failed, or the compare refused the two runs. It records only: its exit status never changes the job's.

**The permit pairs (#6539).** That issue's other comparison, today's platform agent against a
profile on the same ask, is the same script's `--pairs` mode: two cases, which can run on one
install. [permit-pairs.md](permit-pairs.md) has the form.

**History.** While `spec.mode: today` existed, `EVAL_MODE_NEXT=1` on a Prow job chose this path:
the deploy installed `today`, proved it, then flipped the install to `next` through the chart's
`platformAgent.mode` and gated the stack; the eval script exported the inject transport under the
same flag, and an api-lane exclusion list (`hack/eval/api-lane-exclusions.txt`) kept the cases only
the door can carry off the lanes that graded over the agent API. A second lane,
`pull-kube-agents-smoke-test-today` (`EVAL_ROLLBACK_LANE=1`), proved the rollback path with
`hack/rollback-roundtrip.sh` (`next` to `today` and back, the JetStream PVC and the bus creds
Secret keeping their UIDs) and graded the rolled-back install over the agent API, gating nothing;
a report-only round trip after the verdict ran the same script on `main`. The mode, the flag,
the lane, the round trip and the api-lane list retired together; a Prow job that still exports
`EVAL_MODE_NEXT=1` is ignored.

## Open questions

Marked open on purpose; this document does not pick. The first draft's two questions for the A2A
owner, which executor answers `platform` and whether delegation becomes a child task on the bus,
were answered on 2026-09-17 and are recorded above as decisions, as was how the eval flag
reaches the operator (The inject door on every lane). Whether the bridge image build lands in this repository, and
the bridge look-ahead with it, was the A2A owner's and was answered on 2026-09-18 on
gke-labs/kube-agents#1661: both yes, the build `FROM` the same run's platform-agent image and
the look-ahead a read rather than a consume; the executor paragraph in stage 1 records it. The
build was CI-only and outside `images.json` at first; with the executor settled (the bridge
graduates) the release workflow publishes it and the inventory carries it. What
remains is the eval crew's:

- **Which reply stage 2 grades,** the bus events of the task the gateway opened or the Chat
  thread. The principle prefers the thread; the bus events grade one hop short and need no Chat
  read credential. The eval crew decides when the stage is built.
