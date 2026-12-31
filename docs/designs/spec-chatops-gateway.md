# Chatops gateway design

- **Author:** [@bnaylor]
- **Date:** 2026-08-24
- **Status:** merged design of record; the gateway program is implemented (`a2a/gateway`: session registry, authority block, interceptors, supervisor duties, Discord, Google Chat, Slack and Teams adapters, the console adapter, and the A2A door with its eval, Google sign-in and Microsoft Entra sign-in identity classes); the operator renders the gateway Deployment, its env, the `A2A_SPAWN_SESSIONS` arming and the console door (`A2A_CONSOLE_DOOR=true`, so a gateway with no chat backend starts on the console alone) under `mode: next` (`platformagent_a2a_manifests.go`), with the metrics listener (`A2A_METRICS_PORT`, container port `a2a-metrics`) and the gateway's own metrics-only NetworkPolicy (the collector and the operator, on 9096) on every next gateway (see "Metrics"), plus, under its own eval flag, the inject backend below and its Service, principal map, token Secret and gateway fence, and under its own flag the A2A door and the same four objects (but not yet the env of either sign-in class, Google or Entra); and, when `spec.integration.googleChat` is enabled under `next`, the Google Chat adapter's env (the home channel the chat.notify route posts to included), its projected relay token, and the broker's side of it (the A2A relay instance on the install's one subscription, `CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE`, the gateway's ServiceAccount on `CREDENTIAL_PROXY_ALLOWED_CALLERS` and in `CREDENTIAL_PROXY_A2A_CHAT_CALLERS`, and the broker NetworkPolicy admitting the A2A gateway pod, the same four widened when the Teams backend is armed, `a2aRelayCaller`); the legacy Hermes consumer is not rendered under `next`, so the composition's one Chat subscription is the whole of the Pub/Sub the install needs; and, when `spec.integration.slack` is enabled, with Chat or without it, the Slack adapter's env (`SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` through the CR's `botTokenSecretRef` and `appTokenSecretRef`, and the CR's `allowedUsers` as `A2A_SLACK_ALLOWED_USERS` and `A2A_SLACK_ALLOW_ALL_USERS`, and the home channel the chat.notify route posts to as `A2A_SLACK_HOME_CHANNEL`), with the legacy consumer - the broker's Socket Mode relay and the Hermes slack platform - not rendered, so one Slack app has one Socket Mode connection; and the `a2a-slack-principal-map` mount either; of the pieces "Sessions by default" names as transition work, the `/session` opt-in is built (`a2a/gateway`: `/session`, `/session <text>`, `/session off`); the session pod's temporary read-only cluster view (a third broker caller) is built and on by default on the session route (#6538, #6987), with the operator's `A2A_SESSION_CLUSTER_VIEW` as an override until its replacement by the profile path (#6483), and the flag doesn't change the route: `defaultRoute: session` routes plain turns to session pods with the view on or off; the gateway-minted child task is built (a session asks with the `delegate` artifact; the gateway checks the platform agent's allowlist - the turn's requester, every steer author, and every author the conversation's current incarnation has seen - mints with the turn's authority and `via`, and wakes the session on the child's terminal; one live delegation per conversation, `A2A_DELEGATION_DEPTH_MAX` 3, and `A2A_DELEGATION_WIDTH_MAX` 10, a batch's results coming back in one wake and one stop canceling the conversation's whole task tree); the session pod's persona and the cluster agent's read-only GKE diagnosis skills ship in the worker image (`a2a/cmd/session-persona`); not yet the `chat` profile's own skills (discovery and standing state, below) or the default flip, whose switch is built: the PlatformAgent's `spec.harness.tuning.defaultRoute`, which the operator renders as `A2A_DEFAULT_ADDRESSEE` and which stays `platform` when unset until the flip, a later change gated on evidence; `defaultRoute: session` opts an install in, with the session cap fitted to the live `TASKS` stream's width (`status.effectiveSessionCap`)

## Purpose

> **Status (2026-11-18):** `spec.mode: today` is retired (2026-11-14 to 2026-11-18, part by part: operator #5752, installer #5815, agent image #5753, eval lane #5755) and every install runs the A2A stack, so the gateway holds Google Chat and Slack, either or both, on every install that enables them; `spec.mode` is a deprecated, ignored field ([spec-mode-switch.md](spec-mode-switch.md), its status note). The "by mode" and version-skew passages below describe the switch as it was and stay as history. The user-facing account is [the ChatOps page](../site/src/content/docs/concepts/chatops.md).

This document defines the chatops gateway: the component that connects chat backends to
the A2A bus. It covers what a user session is, how sessions are spawned and reaped, how
requester identity gets onto the bus, what we do about group chats, and which chat backend
we stand up first for testing.

The demo gateway was single-user and trusting - one hardcoded "chatops" session, identity
asserted in an envelope field nothing verifies, no concept of a room. This doc is the
design for the real one.

Companion docs: the payload spec owns the envelope and the task lifecycle, and reserves
the `identity` and `authority` fields this doc names. The execution shape is settled -
pod per session, gateway coded to the headless CLI contract - and this design assumes
it. The NATS deployment spec owns accounts and connection-time authz.
The declarative subagent framework (its own doc) owns profile-addressed delegation -
the dispatcher, Jobs, `AgentProfile`s. This doc stops at the session boundary, with one
amendment (8/31): the Delegate flow below hands a single task to a fresh
gateway-spawned session worker, which stays inside the session model - the worker is an
incarnation of the conversation's own session, not a profile executor - a second
(9/25): "Sessions by default" below, where the session itself delegates - and a third
(10/28): "Routing to AgentProfiles" below, the gateway's half of profile dispatch. The
dispatcher, its queues and the workers are `docs/designs/spec-profiles-dispatch.md`'s.

## The gateway holds no model

The demo gateway ran a Claude session of its own and used it to decide when to delegate.
That was fine for a demo and is wrong for the product. The gateway sees every human
message in the system, which makes it the component where a context window does the most
damage - anything in its context is influenceable by anyone who can type at it.

So the gateway is deterministic code: adapters, a session manager, a bus client. No
prompt, no tools, nothing to inject into. The judgment the demo gateway exercised moves
into the session pods, which is where the model already lives. The safety classifier
discussed for group chats slots in beside the gateway later as a veto - it can block or
reroute a message, and it never widens anything.

## What a session is

**A session is one backend conversation bound to one `contextId`, executed by at most one
pod at a time.** Concretely:

- The session key is the backend-qualified conversation id - a DM, or a thread in a
  group space (eg `discord:1234/5678`, `gchat:spaces/AAA/threads/BBB`); on a backend whose
  DMs are threaded, a thread in a DM can be its own conversation too (the Slack and
  Google Chat adapter sections say when). A channel or space is not a session; a
  conversation in it is.
- `contextId` is minted at first contact with a conversation and persists across pod
  incarnations for the lifetime of the session record (until pruned after `A2A_SESSION_TTL`
  of inactivity). It is the durable name of the conversation on the bus. Minting MUST be create-only (a KV
  `Create`, compare-and-swap semantics), so that two replicas or a rehydrate racing
  first contact cannot fork a conversation - the loser reads and adopts the winner's
  value. The stage 1 gateway runs a single replica and serializes per conversation
  in-process (running more than one is planned in [gateway-replicas.md](gateway-replicas.md)), and minting is the KV `Create` this rule requires - the loser of a mint
  race re-reads and adopts the winner's record before the contextId reaches any
  envelope.
- The pod is an incarnation, not the identity. Reaping and respawning changes the pod
  and the bus session name; `contextId` persists across every incarnation during the
  session record's retention horizon.
- In a group thread, everyone in the room shares the one session. Attribution is per
  turn, in the envelope, not per pod.

This settles the payload spec's open `contextId` scope question: **per conversation
(thread or DM), not per pod and not per space.** Per-pod would break correlation across
a reap/resume cycle, which is the normal lifecycle, not an edge case. Per-space would
mix unrelated conversations into one context and make the room the unit of history,
which nobody wants from a busy channel.

Session state lives in a NATS KV bucket, keyed by session key (the bucket also holds the
gateway's kept refused home posts under `refused.<backend>.`, bounded in count and age,
"Proactive posts" below): `contextId`, current pod
name, bus session name, last-activity timestamp, roster, the task history with each
task's own addressee (session addressees rotate per incarnation, so a straggler's
replay must use the addressee its subjects carried, not the record's current one), and
the active task's serialization record - `taskId`, `correlationId`, the echoed `ask`
(truncated) and its `submittedAt`, which feed the status card below; the `ask` copy is
user content, governed by the content rule in the identity section. Runtime state is
not git and not pod annotations; KV is the house answer. A gateway restart rediscovers its sessions
from KV plus pod labels, so a gateway crash strands nothing - the pods keep running and
the transcript is on the stream.

## Turns and tasks

One user turn is one A2A task. On each inbound chat message the gateway:

1. Verifies the sender against the backend's identity mechanism (below) and drops the
   message if it can't.
2. For a message that starts a task: mints a fresh `correlationId` - this is the
   originating user interaction the payload spec names, so minting happens here and
   nowhere else - plus a `taskId`. A follow-up or steer to a running task reuses that
   task's `taskId` and `correlationId`, and is attributed by its own envelope and
   `authority` block.
3. Publishes `kind: message` to `a2a.tasks.{session}.{taskId}.in` - the session is the
   addressee - with the conversation's `contextId` and the authority block below.
4. Subscribes to the task's `…events` and `…supervisor` subjects (one durable, both
   filters) and relays status and artifact updates back into the conversation. Its own
   supervisor terminals arrive through the same relay and retire the task exactly as an
   executor's terminal does.

   What that costs in grant terms, named because nothing else records it - and stated
   backwards in an earlier draft of this section. A single filter subject rides the
   CONSUMER.CREATE request SUBJECT (`…CREATE.<stream>.<name>.<filter>`, nats.go's
   `apiConsumerCreateWithFilterSubjectT`); a filter LIST travels in the request BODY,
   where no subject permission can see it. So the per-stream enumeration
   `spec-nats-deployment.md` uses to take `web` off `$JS.API.>` -
   `$JS.API.CONSUMER.CREATE.TASKS.>` - would PERMIT this relay, because the bare subject
   matches. What such a grant cannot do is CONSTRAIN which subjects the durable ends up
   reading. Narrowing the gateway the same way is therefore available and costs the relay
   nothing; what it does not buy is any bound on the filters, and that is the honest
   reason the gateway's consumer reach is still wide.

   The form that does refuse a multi-filter consumer is the one that pins the filter into
   the grant, and the session pod is ALREADY on it. `sessionGrants` issues three consumers
   by exact name with the filter riding the CREATE subject, pinned to the pod's own `…in`
   and `…events`; there is no supervisor filter among them and no unscoped
   `CONSUMER.CREATE`, and the pod's subscribe grants are limited to its own inbox and its own
   per-pod reply namespaces (`a2a.cap.reply.<pod>.>`, `credential.session.turnreply.<pod>.>`,
   `tools.session.reply.<pod>.*`), with no subscribe grant reaching `a2a.tasks.>`. Pinning and
   multi-filter are mutually exclusive by construction: the pin lives in the subject and
   the list does not. So a session pod can create neither a supervisor-filtered consumer nor a
   two-filter one, and cannot core-subscribe the subject either. `message/stream`'s "both
   subjects" is unmeetable for it today, and the narrower consequence is already shipping:
   the worker adapter's respawn check reads `…events` alone, so it cannot see a terminal
   its own predecessor's supervisor declared. The consequence is the split's, not the
   adapter's - on an install whose stream still holds pre-split supervisor terminals the
   check does see them, and stops when that retention window passes. Closing this means one
   more enumerated filter, not a wildcard.

The backend-native message id is recorded against the `correlationId` in the gateway's
ingress log, so the audit chain runs chat message -> correlationId -> every hop -> change.

Tasks serialize per session. A message that arrives while a task is `input-required` is
the follow-up input for that task (same `taskId`, per the payload spec). **Decided 8/24,
reversing this doc's draft:** a message that arrives while a task is `working` is
_injected_ as steering - a follow-up `message` on the same `taskId`, forwarded to the
harness stdin, absorbed at its next turn boundary. That matches what `kanban_comment`
gives users today, the adapter owes the same stdin path to `input-required` anyway, and
each steer carries its own `authority` block, so group-room attribution stays clean. A
cancel affordance ("stop") maps to `kind: cancel` and stays the hard interrupt; its chat
gesture is Slack's native Stop on an Agent Session and the drawn Stop button on Google Chat's
and Teams's status line (the adapter sections; amended 11/5), and none on the console or Discord.

**The deterministic interceptors (amended 8/31).** The gateway holds no model, so its
affordances are literal: a small set of normalized phrases and prefixes, deterministic
by construction. Three interceptors run on each turn, ahead of the routing above:

- **Status ask.** While a task is active, a message matching the status set ("status",
  "what is it doing", …) is answered by stream replay - a status card carrying the
  task's state, the echoed ask, an elapsed clock since submission, the transition
  history, and the latest `progress` line, labeled as replay so nobody reads it as a
  live claim about the executor. It never reaches the executor.
- **Stop.** "stop" / "cancel" / "abort", exact after normalization - the text form of
  the cancel affordance above; the backend gestures above land on the same path as
  `IntentCancel` (amended 11/5). On Google Chat and on Teams, the word with a task running and a
  status line is answered as the Stop button's press is: on the line, with no post (The
  Stop button, in the Google Chat adapter section; amended 11/6). Every other backend keeps
  the posted replies: the console and Discord draw no button, and the posts are their
  contract; Slack's typed `stop` keeps its rule beside the native Stop.
  A stopped task whose terminal event has not yet arrived DETACHES: it stops
  serializing the conversation - new turns start new tasks. "Detached" and
  "non-detached" below mean exactly this state and its absence.
  One stop cancels the conversation's whole task tree (amended for fan-out, #5682):
  the task holding the conversation, the AgentProfile parents waiting open on it,
  and, walking down from the chain's root through each task's children and
  from each child to the wake its end started (a wake may delegate again,
  #6861), every other task of the tree the gateway hasn't seen end, a fan-out's
  children included. The walk also starts at the stopped task itself. Each gets a cancel on its own addressee's `…in`, is marked canceled on
  its history entry, and gets its `DISPATCH_STOPS` record when it is a
  profile task; a task that keeps its own line on its history entry (a batch child,
  a delegating turn) has it closed on "🛑 stopped". A task that has already ended is
  left alone. The stop posts its one notice for the conversation, never one per task.
  A cancel doesn't end a task: a stopped task may work on until its executor reads
  the cancel, so it counts as running, for the conversation's one live delegation and
  for its batch, until its terminal arrives or the heal ends it (nothing within
  `A2A_FIRST_EVENT_GRACE`). A task whose cancel couldn't be published is marked
  canceled all the same, so its writes are dropped, and also `CancelUnsent`: the
  next stop, or the next turn's heal, sends its cancel again (under the delegation's
  authority at the heal, with an empty requester and a logged warning when that
  attribution can't be read), until one goes out or the task ends.
  **No late writes:** nothing a task the gateway canceled writes afterwards reaches
  the room, whether it detached or not and whichever chain it is in, a single
  delegation's included. Its status notes, questions (`input-required`), notices,
  turn answers, result, terminal notice and steer shortfall are dropped, each with a
  log line (`relay: dropped a canceled task's write`). Its rolling line loses its
  Stop control at the first drop, edited to "🛑 cancel sent — the task ends when the
  executor confirms", and is closed by the terminal's edit, which reads stopped
  ("🛑 canceled") whatever the task ended with; nor does its executor's terminal mark
  draw. The stop's own reply is the only output, with one exception: a task started
  with no rolling line at all (`TaskRef.Lineless`: its backend shows task status
  itself, so every task there but a session turn and its single profile child has none) has no line to close, so its terminal posts
  its one "🛑 canceled", unless the stop answered for itself. A program's observer hears the
  chain end canceled and is handed no deliverable, and a console's terminal frame says
  canceled with no answer text.

  **Stopping the cards (gke-labs#3263).** The front door's turn often ends
  seconds after it files a kanban card, and the card is not a task the gateway holds. With
  `A2A_CARD_STOP=true` (off by default; the operator renders it from its own environment), a
  `stop` that names no task also sends the platform bridge (`platform`, or the default addressee
  when not on the session route) a card-stop control: a task of
  its own whose message is the `cardStop` data part alone (spec-a2a-payloads, "Card work
  after the task ends"). The bridge has session-kv archive every open card in the
  conversation and the cards they spawned, and answers with what it stopped. The gateway
  sends it:
  - with nothing running, in a conversation that has run a task;
  - right after the cancel, when a task is running, since the turn may already have filed a
    card;
  - on a later `stop` while a cancelled task's terminal is still pending, in place of
    "cancel already sent".

  One control at a time. A `stop` while one runs gets "🛑 already stopping this
  conversation's cards — the answer comes when the executor confirms", or "cancel sent" when it cancelled a turn, and marks the control:
  that stop's turn, or one started since the control went out, may have filed cards the
  control has already passed by. When the marked control ends, however it ends, one
  follow-up control goes out. It posts no placeholder and says nothing unless it stopped a
  card or could not finish. One mark is held however many stops arrive. If a question asked
  after the stop is running by then, the follow-up would wait for it and archive its cards
  too, so it is not sent, and the room gets "⚠️ cards filed since the last stop weren't
  stopped, because a newer question is running; say stop again to stop them". It is not sent
  either when the card stop was turned off meanwhile (a restart with `A2A_CARD_STOP` off:
  "… because stopping cards from chat has been turned off") or the conversation moved off a
  route that reaches the platform bridge ("… because this conversation now goes to a session
  worker"). The control
  posts "🛑 stopping this conversation's cards…" and
  edits it into the answer: "🛑 stopped N cards: <title>, …" naming at most five, then
  "and K more", and clauses for what the stop could not promise (cards already finished,
  ones that could not be stopped, ones still being stopped, a worker that may still start,
  more cards than one stop takes, a stop that ran out of time). Titles are model text, so
  each is cut to one line of at most 80 runes, with angle brackets and `@` replaced by
  look-alikes so a title can't mention anyone, `[`, `]`, backticks, `~`, `|`, `*` and `_`
  neutralised so it can't make a masked link or bleed formatting, and every dot and colon,
  full-width and ideographic forms included, replaced by look-alikes (`․`, `꞉`) so a bare URL
  or domain is not linked either. A stop that
  found nothing open answers "🤷 nothing is running", which is then true, or "🤷 no card was
  open in this conversation" when a question asked after the stop is already running. A control that is rejected (an older bridge
  answers `no-text-parts`), fails, is canceled, completes with no `cardStop` part, or has
  no terminal inside `A2A_CARD_STOP_TIMEOUT` (75s, above the bridge's worst case of about
  60s) gets "⚠️ couldn't confirm that this conversation's cards stopped; if the agent filed a card for it, it may still be working", never a success. On an armed install the card notice ("stopping a card
  from chat isn't supported yet") is used only where no control is sent: a conversation whose
  tasks go to a non-default addressee (other than `platform`) that is not session-routed. Past the timeout the gateway also cancels the
  control. Each control's end is one log line, `card stop ended`, with the terminal's
  `state`, its `reason` token and an `outcome`: `answered`, `no-result` (completed with no
  part), `not-stopped` (rejected, failed or canceled; `rejected` with `no-text-parts` is a
  bridge older than the control), `timed-out`, `expired` (started before a gateway restart)
  or `not-started` (never reached the bus).

  The doors differ. The inject door's cancel route reports the control as a stop that
  reached the bus (`cancelPublished`). On the A2A door the placeholder could never be
  edited (its Edit reaches only a task's line) and the answer comes after the turn with no
  task to carry it, so a `stop` there answers "🛑 sent a stop to this conversation's cards;
  this door doesn't report how it went". The console renders answers off TASKS, so the
  page may show the bridge's own text for the control beside the gateway's reply. The control is never the conversation's active task
  and never in its task history: the next message is an ordinary turn, and a status ask
  does not report on it. It is sent on session-routed conversations as well (to the platform
  bridge, for any cards filed under the conversation's context), and is not sent for
  a top-level DM `stop`, for a program's cancel that names a task, or on a non-session-routed
  non-default addressee (other than `platform`).

- **Delegate.** A prefix, not a phrase, and recognized only when no live task
  serializes the conversation; its own section below.

Two routes exist, and the terms recur below: a conversation is **fixed-routed** when
its tasks address the standing executor configured at deploy time (the platform front
door), and **session-routed** when they address the conversation's own spawned worker.
The two differ on steers: a session worker absorbs them at its next turn boundary,
while the standing front door queues them and answers each as a further turn after the
current one, with a status notice per follow-up (the payload spec's steering rule).

The status matcher is the exact phrase set wherever the executor runs follow-ups: a
stolen steer there is a lost correction, and a status-shaped steer is a question the
agent can answer itself. A wider interrogative rule (status-shaped words in an
interrogative frame) applies only to a running task whose addressee refuses follow-ups,
the platform executor's `cli` executor, which refuses each one `no-resume`: there a
stolen false positive costs nothing, and a missed one is an acknowledgement followed by
a refusal. The gateway cannot see the executor, so it learns this per addressee from
the first `no-resume` refusal it relays, and forgets it when a later notice from that
addressee says a follow-up was queued; the first follow-up to such an addressee after
the gateway starts is still acknowledged and then refused. A detached task gets the
exact phrases on either route: after a stop, the wide reading of "any update on the
rollout" would steal a new task to replay a dead one. Anything no interceptor claims
during a `working` task is a steer, per the 8/24 decision above.

**Gateway-authored posts (amended 8/31).** Step 4's relay - events in, chat out - is
not the whole output story: the gateway authors a small set of posts of its own. The
placeholder that opens a task ("submitted…", which becomes the rolling line the relay
edits, posted and edited with `OutMessage.Stop` while the task runs so that a backend that
draws a Stop control draws it there, which Google Chat does, below; none on a backend that shows a task's status itself, `StatusShower`, which is Slack with
Agent Sessions, where a submission that never reached the bus is posted instead, except for a single child a session turn delegates to an AgentProfile, which keeps its line there too and closes it to the bare mark (#6532): that status never carries a profile worker's progress; and except for a top-level turn on the conversation's own session pod, neither a child nor a wake, which keeps its line there and closes it to the bare mark too, whether it answers or delegates (`sessionTurnKeepsLine`): the session posts nothing until its turn ends, and an opening turn that read before delegating left the thread with only Working… for most of a minute. That line shows the turn's state alone under every display mode (`fixedStatusLine`, recorded at start as `TaskRef.SessionLine`), since the session's progress is its model's prose. A turn that fails, is rejected or is canceled other than by its requester's stop still posts its end notice, which notifies where an edit doesn't, and its line closes to the end's glyph alone (`❌`, `🚫`, `🛑`) rather than a header repeating it; the requester's stop closes it to `🛑 **canceled**` with no post, as before. A submission that never reached the bus posts its notice beside the line closed to `❌` the same way, and a heal that finds the turn ended or never started posts its status card or never-started notice beside the line closed to the glyph (`⚠️` for one that never started). The first-event grace's notice posts too, and the line, while it still reads submitted, is edited to `⚠️`), the status card, the steer acknowledgement, the release line for a task that
produced no first event inside the grace (its id and the grace; Session lifecycle
below), the notice the reap scan posts once when that grace passes with no turn to
carry the release line, and failure notices (a submission or steer that never reached the bus). All
are deterministic templates over facts the
gateway itself owns - its own publishes, its own registry, stream replay - which is
what keeps them inside the no-model rule. They also say only what the gateway knows:
the steer acknowledgement reports that the steer is on the stream, and what it says
next is conditioned on the route, because the gateway knows the route and the two
executors do different things: on a
session-routed conversation, that the worker picks it up at its next turn boundary
if the task is still running; on a fixed-routed one, "got it, I'll take that next".
A task with nothing on its stream
yet gets neither, on either route: both assume an executor holds the task, and none
has shown it does (a session pod may still be starting, or nothing took the task), so
the line promises no reply and, when the task has a submission time to measure from,
says when the conversation frees up. The executor's notice on the stream corrects it when the follow-up was not taken
(the task's follow-up limit reached, which the platform executor counts per task, the
task already ending, or an executor that cannot continue a session: the platform executor
runs follow-ups on its `api` executor only, and its `cli` executor refuses each one
`no-resume` as it arrives), and the gateway posts that refusal at once. At the task's
terminal the gateway says, with a count, which follow-ups the executor never answered or never
ran. The never-answered line posts only once the gateway has heard a steer notice from that
addressee since it started: an executor that predates the notices answers none, and every
follow-up would read as missed. Those counts are the relay's cache. A gateway restart in
between forgets the follow-ups it sent and the notices before it, so that terminal never
posts the never-answered line, and its not-run line counts only the notices that arrived
after the restart. Each earlier turn's answer posts as it completes; the result is the
last turn's answer and the only deliverable a program behind a door receives. A steer into a delegated
child is checked against the target's list first (rule `delegation.child-steer`);
refused, it is not published, its author is not recorded, and the room is told the
target is not reachable from here. A steer into a running task that holds `ChangeRequested` (one a
structured confirm started, or its child or wake) is refused from every door (rule
`steer-change-requested`): it is not published, its author is not recorded, and the room is
told to stop the task and confirm again. That covers an `input-required` answer and a choice
click too, since both arrive as steers (but for an incident option's click, which is refused
before it is a steer: "Proactive posts"). A steer into a running task whose grant carries the
`interactive` run claim (a person's own profile turn, #5624), or a person's own session turn that
qualifies for a session turn credential, whether or not it was minted ([spec-a2a-payloads.md](spec-a2a-payloads.md)), from anyone but that task's
requester is refused too (rule `steer-not-requester`), whatever their tier, and so is a steer into
any task below such a turn (its owner is copied down the chain as each task is minted): it is not published,
its author is not recorded, and the room is told only the requester can add to it. Past the ask bound (`AskTTL`), which clears who the requester was, even the requester's own steer is refused, and the room is told the task no longer takes input.

**The busy notice.** The gateway tells a person when their turn is going to wait, on the
turn's own status line. Once a fixed-route turn's task is on the bus, the gateway counts the
fixed addressee's other outstanding work: the session-state records whose active task was
published to it, the turn's own task left out. The count is a read of the bucket (one KV
watch over the session records), not an in-memory counter, so it is the same after a
gateway restart as before it, and it falls as terminals arrive, because a terminal deletes
the active task from its record. A terminal published while the gateway was down still
lowers it: the relay's durable delivers the terminal once the gateway is back. Past the
first-event grace a task is read from the stream and left out if nothing is on it, by the
same test the never-started release below uses, or if its newest event is a terminal (a
record whose clear was lost, which the heal would release on that conversation's next
turn), so neither holds the number up. A detached task is counted while it is still its
record's active task; a new turn in that conversation replaces it. At or above
`A2A_BUSY_NOTICE_AT` the gateway edits the turn's "⏳ submitted…" placeholder, the message
the relay's rolling-line edits target, to a queued state: "⏳ **queued** — 3 requests are
ahead of yours; I'll start on it as soon as there's room" ("1 request is" for one). It posts
nothing of its own, except on a backend that keeps no rolling line (`StatusShower`, Slack with
Agent Sessions), where the notice is a post of its own that no later edit replaces. The relay's first edit past submitted (working, the terminal, or on Google Chat the acknowledgement)
replaces the queued text as it would the placeholder, so the notice is never left under a
"completed" header, where a separate post read as the output of some earlier command; the
executor's own submitted event (the bridge publishes one on accept, before it has a worker)
does not replace it. The line never moves backwards: the edit is made only while the task's
line is still in its submitted state, and is skipped otherwise. It is made under the
conversation's session lock, the same lock every relay batch renders under, which on the
inbox path keeps the relay out from the placeholder post to the edit, so there the line is
always still submitted; the check is for any path that loses that ordering. A turn whose placeholder post failed has no line to edit and gets the
notice as a post. Nothing is refused, held back, or dropped; the notice is information, and
a count that fails sends none. The operator renders the threshold as the bridge's worker
count, 10 by default, so the turn told it waits is the first one that finds every worker
taken; the operator's own `A2A_BUSY_NOTICE_AT` overrides it. It goes to every chat backend
(Google Chat, Slack, Discord and Teams all edit the line in place) and the console. The inject and
A2A doors get none, because their callers read the status line as data: the A2A door takes
the line's first edit as the task going to `working`, so a queued edit would report a task
no worker has as running, and the inject door hands every edit to the eval harness. The
fallback post would be worse again, since both read every unedited post of a task as its
output.

**The waiting notice.** A delegated child's line gets the same kind of notice from the reap
scan, since a child is minted by the session and no turn is there to count for it. It is for a
single child of an AgentProfile (one with a tier) that holds the conversation's active task:
a fan-out child doesn't hold the active task (a status ask lists it as `waiting to start`), and a platform child has no profile queue to
wait in. A child whose line is still at submitted between 30 seconds after its submission and
the first-event grace, with nothing on its stream (probeTask, the never-started test), has its
own line edited to "⏳ **waiting** — the cluster agent hasn't started on this yet", with "; N
other requests sent through me are waiting for it too" when there are others. The scan runs
every minute, so the notice lands 30 to 90 seconds in. It claims no cause: busy workers, a
dispatcher queue, a cold pod and a dispatcher that is down all look the same from the gateway,
which sees only an empty stream. A child whose line already shows the dispatcher's hold notice
(which does say why) keeps it and gets no waiting notice; that is the relay's in-memory note, so after a restart the waiting notice may replace it. The line leaves out the "(delegated to …)" note the relay
renders, since it names the profile already; the relay's first render past submitted puts it
back. N is this gateway's other children for the same profile and tier, single or fan-out,
not cancelled or ended, inside their own grace (`A2A_FIRST_EVENT_GRACE`, or the fan-out
queue allowance below), with empty streams. The grace filter matters: past it an empty
stream is a child that never started and was released, or one whose events aged out of the
stream, and session records keep both for a week. It is counted once per profile and tier per
reap pass from the session records and the stream, not from relay state. The record is marked
(`waitingNoticeAt`, with the count) before the edit, and the line is edited again only when the
count or the line changes. The edit is made under the conversation's session lock and only
while the line is still submitted, and sets the relay's `busyShown` so its own submitted render
doesn't replace it; its first edit past submitted does. A restart drops the relay's render
state; since the stream was just read empty, a child with none is taken as still submitted
and given fresh state as the relay would give it, so the notice and the close below survive a
rollout. Doors that read the line as data (`busyNoticeBackend`, by the delegating turn's
backend) get none. One rule holds at the first-event grace for every queue notice on a task's
line (the dispatcher's hold notice, the at-limit notice below and this waiting notice), on a direct
turn as on a child: the line is closed in place to "⚠️ **didn't start** — the cluster agent
didn't start on this in 10 minutes; ask again to start a new request" instead of the grace's
separate post, so no ⏳ is left on a line nothing will move. The relay marks the record
(`waitingNoticeAt`) when it puts a hold notice on the line, so the close finds it. The closed
line doesn't name the task, as the post did; the gateway's log line at the grace does (`task`).
No notice promises a start the grace may cut off: the hold notice says, by the agent's name,
that it is busy with other requests or isn't starting new work right now. A child first seen past the grace, after an outage, gets
no notice and the grace's post as before. The grace itself, its marker and its release are
unchanged, and nothing is published.

**The at-limit notice.** A task addressed to an AgentProfile that is already running as many
tasks of its kind as the profile takes at once (`spec.concurrency`, carried on the profile's
card as `concurrency`) has its line edited, at submit, to "⏳ **queued** — the cluster agent already has as many requests as it takes at once (2)" (#8830). The limit is per kind, top-level tasks and delegated children each, across
tiers: each (tier, kind) has its own durable whose `MaxAckPending` is the concurrency, and the
dispatcher's reserve counts the profile's holdings of one kind against it. Past that many,
JetStream holds the submission on its durable, or the reserve holds it, and a submission
JetStream holds never reaches the dispatcher, so its hold notice can't say it. The count is the
gateway's own: it is the only writer of profile submissions (turns, delegated children,
triggers and the schedules it republishes), and only the elected replica runs. It counts the
profile's tasks of the same kind on session records that are submitted and not ended, newest
first, reading each from the stream as the busy count does (a terminal is ended, an empty stream
past the grace never started), and stops at the limit. No NATS permission is added. The count
runs after the submit has returned, under a timeout and a cap of 32 stream reads; a count that
fails, runs past the cap, or finds no concurrency on the card (an older operator) shows nothing.
Two tasks submitted at the same moment may each count the other and both show it; the first
start replaces it. It covers the tasks the waiting notice and the busy notice cover: a console
turn to a profile, and a delegated child whose turn came from a chat backend or the console,
never a door conversation or a batch's child. The line leaves out the "(delegated to …)" note,
as the waiting notice does. One notice per task: the record is marked (`profileFullAt`) before
the edit, the waiting notice leaves a marked line alone, and the grace closes it in place as it
closes a waiting line. A dispatcher hold notice already on the line keeps this one off, and one
that arrives after it replaces it. The task's first event past submitted moves the line on
from either.

## The Delegate flow (added 8/31)

A turn starting with the word "delegate" plus a separator routes that one task to a
freshly spawned session worker. The prefix is stripped; the rest of the original text,
casing and punctuation intact, is the task. The gateway mints a fresh bus session name,
publishes the task with the new session as its addressee, and spawns the worker through
the same machinery that serves session-routed conversations - a delegate is an
incarnation, not a new kind of executor, and everything above about incarnations
(minted bus session name per spawn, `contextId` persisting) applies. The guard,
stated because the delete rule below depends on it: a delegation is recognized only
when no live task serializes the conversation. While a task is `working`,
"delegate: …" is a steer like any other text - the routing above claims status asks
and stops first and steers everything else, and the delegate prefix is consulted
only when the turn would start a task. A bare "delegate" with nothing after it is
not a delegation, and while the spawner is dark the prefix is not an affordance at
all: the text passes through as an ordinary turn.

Two rules keep the conversation's route coherent:

- **One task.** The delegation covers exactly the prefixed task. On a fixed-route
  conversation, the next plain ask re-homes to the configured default addressee - never
  to a dead delegate session. On a session-routed conversation, the delegate
  incarnation becomes the next standing incarnation, which is inside the session
  route's contract: incarnations rotate anyway.
- **The previous incarnation dies at delegation, deliberately.** A lingering pod from
  an earlier incarnation is deleted, not merely untracked: reap walks session records
  and sweep takes a Running pod only when it is a reused pod its record no longer names,
  so an untracked Running one-task pod would hold its bus credential with nothing able
  to reclaim it. The active-task guard above bounds
  which pods this can reach: a delegation is only recognized when no task serializes
  the conversation, so the pod is either idle or running a DETACHED task - and
  detached is not closed, so the deletion rule in Session lifecycle applies and that
  task's terminal is published first. The state is that rule's to name, not this
  section's. With that done, the delete is what reap or sweep would have done anyway.

## Sessions by default (added 9/25)

The routing judgment lives in the session, not the gateway. "The gateway holds no model"
above says where the demo gateway's judgment went: into the session pods. For a while the
plan carried one narrow exception, a model call the gateway itself would make to pick a
destination for free text. That exception is withdrawn (2026-09-25). A model in the routing
path does not scale well and produces results a user cannot predict, and the gateway is the
one component every human message passes through. The gateway stays deterministic code.

What does the free-text work instead is the conversation's own session: a pod per
conversation (thread or DM), as "What a session is" defines it, running the session worker
(the `chat` profile on the worker image) with skills, built as part of this, that let it know
the system - discover agents, clusters and topics; answer from standing state; delegate to the
platform agent or to a profile and receive what comes back. The gateway relays into the chat as it does for
any task; the session posts nothing itself. It is the same machinery as the session route
and the Delegate flow above, made the default rather than an affordance. To its user a
session-routed conversation is a persistent agent session tied to the chat, as durable as
the conversation and resumed by a fresh incarnation when one is reaped.

The resolution order does not change ([architecture 02](../architecture/02-agent-personas.md),
"Chat entrypoints"): a slash command first, an explicit handle second, and the session for free
text on a thread nothing has bound. Thread affinity stands as the
architecture docs state it: a thread a slash command or a handle routed to an agent keeps
its unaddressed follow-ups on that agent until re-addressed, and inside a session, affinity
to whatever the session last delegated to is the session's own to keep. The gateway spends
no inference in any of the three. The third hands the turn to the session, and the session's
judgment, like all model output, is never an authorization signal: the gateway's own sender
verification runs before dispatch exactly as before, and the `authority` block is stamped at
ingress as before (advisory today; see "Requester identity on the bus").

The gateway owns a second slash command, `/feedback` (added 10/19). Bare, it answers
deterministically with the two places a kube-agents report goes, the issue tracker and the
public feedback form, and starts no task; with text after it, the gateway passes the message
through as typed, and the Planning Agent composes the report and asks for a yes before the
platform worker files it through the credential broker. The command, the persona flow and the
broker verb are designed in [`chat-feedback-command.md`](chat-feedback-command.md). `/feedback summary` (added 2026-10-21) is the one text form the gateway answers itself: the install's identifier-free usage and feedback summary, from the `PlatformAgent` resource and the gateway's task records, with no task started (part 7 of the same document).

A typed `@bot /sethome` (or `/hermes sethome`) on Slack is the Slack adapter's own, not a gateway
command: `answerSetHome` answers an author the gateway's own admission rule admits, in the thread, with
the Home tab panel's state and where the home channel moves, before the text becomes a turn, so no task
starts, no question is marked answered and no home is learned from it; the post runs off the event
pump. An author the rule does not admit is refused as any turn is.

Delegation on a human's behalf keeps the human's bound, and the gateway is where it is kept.
A session does not mint a child task itself: it asks the gateway to, over the same local
channel its turns arrive on, naming the addressee and the task text. The gateway is the only
party that holds what the check needs - the requester the turn came in with and the install
salt that pseudonymizes it (the bus and the session KV carry only the pseudonym, and the
gateway hashes the allowlist the same way to compare), the target agent's `AllowedUsers`, and
the `.in` credential - so it enforces the target's allowlist against that requester, mints the
child with the `authority` block stamped as at ingress, and relays the child's events into the conversation as it does
for any task. This is the Delegate flow above with the session, rather than a "delegate:"
prefix, as the one asking; the machinery is the same. The session's routing judgment never
becomes an authorization decision, because the session never writes an `authority` block and
never holds a credential to publish on anyone's `in`: a session cannot reach an agent for a
person who could not have addressed that agent directly, and the worst-case bound the
architecture docs state for a mis-route (an agent the human is already allowed to reach)
holds for a delegation too. The audit record for a session-routed turn names the mode and the
session at the gateway; the child task's envelope names the target, the session that asked,
and the same requester.

**The request is the reserved `delegate` artifact** on the session's own task, one `data` part
shaped as `lib.DelegateRequest` (`{"addressee": "platform", "text": "..."}`), its text bounded at
`lib.DelegateTextCap` (16 KiB) - the same bound the wake's result is held to in the other
direction. A request may instead carry a batch, `{"tasks": [{"addressee", "text", "parameters"?}, …]}`,
one entry per child, each held to the same text cap; it sets the single fields or `tasks`, never
both. The tool offers `tasks` only when the turn's `delegateTargets` part advertises a width over
one (`widthMax`, from `A2A_DELEGATION_WIDTH_MAX`), so a pod talking to a gateway that predates
batches sees the single-child tool unchanged, and the adapter refuses a batch longer than the width
it was told before anything is published. A batch is still one call, one artifact and the end of
the turn. The worker adapter serves it to the harness as one MCP tool, `mcp__a2a__delegate`,
over a stdio server that the adapter names in the envelope of each turn that can delegate (the
core-agent harness takes its MCP servers only from that envelope and loads nothing on its own, a
rule that the test `TestTheHarnessCallsNoDiscovery` holds, so no core-agent turn loads MCP
servers or project settings from the scratch directory, which an earlier turn in a reused pod
could have written); calling it is what ends the
turn - the turn's own result is the one line `delegated to platform` - before the gateway has
even seen the request. `A2A_DELEGATE_TOOL=off` is the tool's own switch, read wherever the tool
is advertised or served, and it governs the tool even over an explicit `A2A_ALLOWED_TOOLS`
override, so an operator overriding the harness's tool list does not have to re-name it to keep
it off; `A2A_DELEGATE_SOCKET` names the unix socket the tool and the adapter agree on (a path in
the pod's scratch volume by default). The tool also takes `text_file` in place of `text`: a `.task`
file directly in `A2A_DELEGATE_TASK_DIR` (default `/scratch/delegate-tasks`, a fresh sibling of it
per turn on a reused pod), which the adapter names only on a turn that can delegate. The tool
server reads the file into `text` before anything is forwarded and refuses the call if the file
fails its checks, so the artifact on the wire is unchanged. A call reaching the adapter after the turn has already
ended - the deadline hit, the adapter received a `stop`'s cancel, or an earlier call this turn
already delegated - is refused there, inside the same turn, and never reaches the gateway. The
adapter knows of a `stop` only once its cancel arrives, so a call that raced the cancel, or an
artifact already on the stream when the gateway handles the `stop`, still reaches the gateway; the
gateway's own check below ignores it.

**The gateway acts on it only from the task it started**, addressed to the record's current
incarnation and still that incarnation's active task, and only while that task has not been
stopped; a straggler from a retired incarnation, an event after the active task has moved on, or a
request from a turn the human stopped (whichever of the two the gateway handled first) is ignored
and logged under one rule (`delegation.stale`),
never relayed - a different rule from a part that fails to parse, is blank, or is over the text cap,
which is ignored and logged separately (`delegation.malformed`). The addressee is `platform`
or an AgentProfile, resolved, scoped and minted as "Routing to AgentProfiles" says; anything
else is refused (`delegation.target`).
Depth is bounded by `A2A_DELEGATION_DEPTH_MAX` (default 3; a child's depth is its parent's plus
one, and a wake inherits its child's) - `FromEnv` refuses a configured value under 1 at boot
rather than read it as "off", which is the worker's own `A2A_DELEGATE_TOOL` switch, a different
knob. Width, the number of children one request may ask for, is bounded by
`A2A_DELEGATION_WIDTH_MAX`, 10 by default and at most 10: `FromEnv` refuses anything wider at
boot, naming the variable. A batch reader takes up to `lib.DelegateBatchReadMax` (32) whatever the
setting, past `lib.DelegateBatchMax` (16), the most any gateway may offer. A script run's parent
(`TaskRef.TriggerScript`) is offered and held to `lib.DelegateBatchMax` whatever the setting
(`widthFor`, #9950): a script fans out one cluster a child, so its width is how many clusters a round
checks, and a test holds it equal to `lib.DelegateBatchMax`. A batch wider than the parent's width is refused whole,
with a notice naming the cap, so the session can split it or choose (`delegation.width`). An absent `AllowedUsers`, or one that renders as `[""]`, admits every authenticated user, the
same as today's ingress door; a list present but blank once its entries are trimmed and split
admits nobody, the rule #2207 already holds for the Chat ingress list. The A2A door (backend
`a2a`, and its sign-in classes `a2a-google` and `a2a-entra`) is the exception that fails closed:
its principal map admits programs, and its sign-in classes' lists are the door's own, not people
the target listed, so a delegation checked against anyone who came in through it - requester,
steer author or incarnation-set member - needs a list for that backend, and no list is nobody
(`delegation.door-unlisted`). Nothing renders one yet (#2478 is the CR field), so a door turn
cannot delegate today. The inject door is deliberately not held to that rule: it exists only where
an operator arms it on a dev or eval install, its principal map already names who may use it, and
live runs and evals delegate through it. The target's `AllowedUsers`
is checked three times before a mint: against the turn's own
requester, stored hashed as it came in (the earlier ground work); against every human who steered
the turn, each stored hashed the same way and capped at eight - past the cap the delegation
refuses rather than silently drop an author; and against every hashed author whose text has
reached the session's current incarnation, requesters and steerers of every turn alike, capped at
sixteen and cleared with the requester copy at `A2A_ASK_TTL` - a cleared or overflowed set refuses
rather than admits. That third check is load-bearing: one incarnation serves every turn while
its pod is live (Session lifecycle, "Stream") and keeps what each turn told it, and an incarnation
started cold reads the transcript primer (below, "Rehydrate"), which carries the earlier turns
the stream still holds, up to its cap. So when the pod is started, the requesters and steer authors of every turn
the primer replays join the set, and the set's age is that of the oldest turn it replays (the opening
turn, once turns are dropped to fit), and each later turn the live pod takes adds its own. The set
grows for the pod's life; one that overflows or reaches `A2A_ASK_TTL` refuses delegation until
the next cold start, which fails closed. A turn whose requester is no longer on
record (cleared at `A2A_ASK_TTL`, with its text) is left out of the primer whole, so the pod never
reads text whose authors the check can't count. The bound is the conversation as the primer
carries it, not one incarnation. What else a session carries across incarnations is
#2370. One live delegation per conversation, a detached-but-still-running child counting as live until its terminal arrives or the heal ends it:
the delegating turn's own repeat, a batch included, is ignored and logged, while a later turn's
request reaching the gateway while any child of an earlier request still runs is refused with a
notice naming the running task (`delegation.busy`) - a human asking again deserves an answer, the
turn that already got one does not. A batch of two or more checks every entry as a single child is
checked (target, parameters, the lists, depth) before it mints any, so one entry that fails refuses
the whole batch with nothing minted. Its children don't take the conversation's active task or
its addressee: the delegating turn keeps both, and each child records its parent, which lists them
all. A child that can't be submitted partway through withdraws the batch: the children already
submitted are canceled and dropped from the record, except one whose cancel couldn't be published, which stays on it, marked canceled with its cancel unsent, so it still counts as live and the next turn's heal sends its cancel again. A batch of one is a
single child, which takes the active task as before. Width bounds what one conversation asks for,
not what runs at once: children queue at the dispatcher, held to each profile's concurrency. At the
`cluster` profile's default concurrency of 4, ten children run at most four at a time, fewer
when the profile's warm pool has fewer pods. A stop during a fan-out cancels the delegating turn and every child still
running or queued (Stop, above). The batch ends, and the conversation's next delegation can
mint, once every child has ended: each stopped child's terminal counts it ended, stopped, and
posts nothing (a child with no line of its own posts its one "🛑 canceled", as above), and when the last has ended no wake runs and the chain ends once, canceled. A
stopped batch caught partway through minting mints no more, so only the children on the record
count. A stopped child whose terminal never comes is ended by the next turn's heal once its
terminal is on the stream or it has produced nothing within `A2A_FIRST_EVENT_GRACE`: its end
logged and its route retired, with nothing posted (`TaskRef.StopPending`), so a child that never
starts doesn't hold the conversation for good. The batch's plan, how many children it asked for, goes on the delegating turn's entry in one
record write before any child is submitted, so a gateway that stops partway through leaves a
record that says so: the request, redelivered or read back from the stream by the relay or the
heal, finishes the batch with every check applied again, minting only the entries not yet on the
record, or, when the turn was stopped meanwhile or a check now refuses, cancels the children
already submitted. A batch runs whole or not at all. Every refusal names the target only, held until the delegating turn's own terminal. For a turn that completes on its bare hand-off line (`delegated to platform`) the refusal is
the turn's one post: the line isn't posted above
it, since nothing was delegated (`refusedHandOff`). The line is the one the worker writes for the refused request itself, whatever it names (`HandOffLine`), and the result is compared to it exactly. A refused turn whose result says anything else
posts it first, as a turn that ends failed or rejected posts its terminal notice first and a terminal the heal delivers posts its status card first, and the line posts as before when no notice is held any longer: lost to a gateway restart, or posted by the heal ahead of the turn's late result. The audit line carries
the rule, the backend, and the hashed subject that failed it. A steer into the running child is
checked the same way before it is recorded or published (`delegation.child-steer`, or
`delegation.door-unlisted` for a door the target does not list): the child runs on `platform`'s
executor, which acts on a steer as a further turn (on its `api` executor), so an author the target's list refuses is
refused here, with the same target-only notice and an audit line, and nothing reaches the child.

**The child** carries the platform agent's own `in` subject, the parent's `correlationId`, and the
parent's stored `authority` with fresh grants and `via: {taskId, session}` naming the turn and
incarnation that asked. The conversation's rolling line for it, on a backend that keeps one (not
Slack, a `StatusShower`), is the same "working on" line any task gets, suffixed
`(delegated to platform)`. A single child a session turn delegates to an AgentProfile gets its `(delegated to <profile>)` line on Slack as well (#6532), since Slack's own status carries nothing of a profile worker's progress; the parent's own line is left in place on the
parent's history entry and closes on the parent's own terminal, not the child's. The delegating turn's own result, the bare hand-off
line (`delegated to platform`, or `delegated N tasks to …`), isn't posted when every child it minted has its own line: that line
already names the delegation, and the post led the room's reply ahead of an answer whose opening the person had fixed (#8908). A
child with no line keeps the post, as the room's only sign of the delegation: on a `StatusShower` backend that is every child but a single
profile child, and anywhere a child whose placeholder post failed. On a `StatusShower` backend the session turn's own line closes to
the bare mark on the turn's terminal either way, so a turn that delegated to platform there reads `✅` and then the hand-off post. From the mint on,
the child is the conversation's active task: a follow-up steers it, `stop` cancels it, a status ask
reports it. A heal releases the child from the conversation's active-task slot, and retires its
route the same way a terminal would, in its two ordinary cases only: the child's terminal is on the
stream, undelivered by the relay, or the child produced nothing within `A2A_FIRST_EVENT_GRACE`. A
child still running is left active. A known limit: a child that hangs without ending blocks
further delegation in its conversation until its terminal arrives (from its executor or the
supervisor) or the record is reaped.

One exception stands while the view is on (the session route's default, or the operator's
`A2A_SESSION_CLUSTER_VIEW=true`): the session pod's temporary read-only cluster view
(`spec-mode-switch.md`, "Switches inside `next`") lets a session read clusters through the
credential broker directly, with the platform agent's scope and no child task, so the only gate
between the requester and that read is the gateway's ingress allowlist, not the target's
`AllowedUsers`. Its replacement by the profile path is tracked in #6483. The flag doesn't change the route: `defaultRoute: session` routes plain turns to session pods with it on (#6538, 2026-11-20). Until it is replaced, on an install with the
view on whose CR narrows the platform agent's allowlist, a person the
gateway refuses a delegation to `platform` can still read its clusters through a session's view.

Delegation ends the turn. A session's turn is a conversation turn, bounded at thirty minutes
by the `chat` profile's own deadline, and the executors it delegates to run to two hours; the
two do not nest. When the session delegates, its turn completes with a reply that says so
("delegated to `platform`, task `t_…`"), the gateway relays the child's events into the
thread as it does for any task, and the child's terminal wakes the session for one more turn
with the child's result as its input, so the session can synthesize it (whether the wake may delegate
again is the gateway's call; below). A follow-up
the human sends while the child runs steers the child, through the gateway, as follow-ups do
today: the platform executor queues each one and answers it after the current turn (on its
`api` executor; the `cli` executor refuses it `no-resume`), and
the gateway checks the steer's author against the target's list first, as it checked the
delegation's. A session pod
is therefore busy for seconds per turn, not for the life of the work it delegated, which is also
what keeps the per-conversation pod cost small. The delegating turn's answer is decided at the
call, so an eviction that lands before its harness has exited (a fast child's wake that could not
go to this pod retires it) completes the turn with that answer rather than failing it
`worker-evicted`.

**The wake** is one new turn on the delegating session, `via.session` naming the parent's own
incarnation, started on the child's `completed`, `failed` or `rejected` terminal - a `canceled`
the gateway published itself (a human's `stop`) does not wake the session whatever terminal
follows it, a `canceled` nobody asked for (a supervisor tearing down a dead executor) counts as
`failed`. It does not run if the delegating turn's requester has aged off the record (a notice
says so instead) or if another task already holds the conversation (waking would put a task
behind that one); otherwise the wake goes where a human turn would (Session lifecycle): to the
session's live pod, the incarnation that delegated, when it can take it, and otherwise to an
ordinary session spawn that counts against `A2A_MAX_SESSIONS` like any other - refused at the
cap, the child's result still stands as already relayed, and the room gets the standard cap
notice rather than a second one. The wake inherits the child's chain depth, so depth counts
delegations, not turns. A wake that spawns gets a fresh incarnation that reads the transcript
primer like any other; one in the live pod resumes the harness session that delegated, as far as that
session kept it. On a harness that keeps only completed turns (core-agent), the delegating turn ended
before its result is not in that session, and a wake before any turn was kept starts fresh with the
primer, as a spawned one does (#8584). Either way
its text also opens with what the human asked, so the wake is self-contained: a worker image that doesn't read the primer, during a
mixed rollout, still has the request and the result. The cost is reading them twice. It opens
with the label `You were asked:` and the human's message that started the chain, fenced. It is the root turn's
message, carried down a longer chain, never an intermediate wake's gateway-authored text. Then
`You delegated to platform (task …), which completed.` (or failed, or was rejected), then the
result, capped at `lib.DelegateTextCap` and fenced under the label
`Result from platform (not from the user):`, so the model reads the child's output as data, never
as a new instruction from the user; a backtick run in either fenced body that could close its fence
early is broken before fencing. A child that ran follow-up turns wakes with every turn's answer in
order, the first being the delegated request's, then the result, each follow-up's answer under
`(follow-up N answer)`; one that answered turns and then failed or was rejected wakes with those
answers, then its reason under `(then it failed)` (or `was rejected`). Over the cap the earlier
answers are cut first, so the newest answer or the reason arrives whole unless it alone is over
the cap. The request is stored on the turn's history entry capped at 4000 JSON-encoded bytes
(each of up to fifty entries carries one, and 16 KiB each would put a full record near the KV's
1 MiB message ceiling; bounding JSON-encoded length keeps fifty entries around 200 KB even with
JSON escaping while preserving long asks and their trailing instructions). It is user content at rest under the same posture as the active task's ask copy,
cleared with the requester copy at `A2A_ASK_TTL`. An entry with none, written before the field,
wakes with the outcome header alone. A heal that finds the child's terminal already on the stream, undelivered by
the relay, wakes the session exactly as the relay would have, with the same guards, cap and fence; a
child that never started has no terminal and does not wake. After a heal wakes the session this
way, the message that triggered the heal is routed against the wake: a follow-up (not a status ask
or a stop) steers it, the way any follow-up steers a running turn, and a status ask is answered by
replay.

**A fan-out's wake.** A batch of two or more wakes the session once, when the last of its children
has ended, with every child's outcome. Each child's end is kept on its own history entry as it
arrives (`BatchEnd`): its result, its reason, or its question, scrubbed with the gateway's scrub (the executors' three steps, `gatewayScrub`)
(#9807) and then cut to its share of the wake; the wake scrubs each entry again, for one an older
gateway recorded.
That text is content under the content rule, and the session record outlives the stream copy it was
read from, so it is cleared once the wake is on the bus, and at `A2A_ASK_TTL` from the child's start
for a wake that hasn't run; the rest of the end (its state and source) stays, so the batch still
counts the child ended.
The children before the last wake nothing and end nothing, and the chain's root terminal is
announced once, by the wake's end, or at the last child when no wake runs. The wake opens with the
ask as a single child's does, then `You delegated N tasks, and all of them have ended.` and, under
the label `Results from the delegated tasks (not from the user):`, each child in batch order by its
addressee and its parameters (`cluster (cluster=web-1, location=…, project=…)`) with how it ended
(completed, failed, was rejected, was stopped, or needs input) and its text fenced. A child that
failed or ran out of time (the supervisor's `failed`) is listed with that outcome and its reason,
never left out. Each child's text is cut to the single child's budget divided by the number of
children, the cut named in the text, so the wake is no larger than a single child's. Its reply
guide is the single child's, chosen the same way, and the full-answer one with the result unseen when any child's
result was found by a heal. A
canceled child counts as ended for the last-child rule, but a batch whose every child was canceled
by the gateway wakes nothing, and nor does one whose delegating turn was stopped while it ran, or a
batch that was withdrawn: the chain then ends canceled at the last child. The delegating turn
keeps the conversation's active task while its children run, its line closed at its own terminal,
and gives it up when the last child ends. Meanwhile a status ask lists each child still running by
its addressee and parameters with the state its stream shows (`waiting to start` for one queued
with no events yet), a stop cancels the delegating turn and every child, and any other text
is refused with `N delegated tasks are running. Say stop to cancel them.` rather than sent: the
turn it would steer has ended, and which child it was meant for isn't the gateway's to guess. A
heal during a fan-out looks at each child still running as it looks at a single child, a terminal
on the stream or nothing past its grace, so the last one it finds wakes the session. A child's grace
is `A2A_FIRST_EVENT_GRACE`, except for a profile child not stopped: a batch wider than its
profile's concurrency leaves children queued at the dispatcher, which publishes nothing for a
queued submission but its hold notice, which the heal reads past as no event (payload spec 22),
and ends one itself, with a
`queue-timeout` terminal the heal reads, once it has waited past the profile's queue timeout. So a
profile child's grace is the dispatcher's default queue timeout, an hour, then
`A2A_FIRST_EVENT_GRACE` for the pod to start after it is admitted (`batchChildQueueAllowance`):
a fan-out of three to `cluster`, at its concurrency of 2, keeps its third child however long the
first two take, up to that bound. A profile whose queue timeout is set longer than an hour can
still have a queued child ended as never started past it; its stop record then drops the child
from the dispatcher's queue. A stopped child's stop record ends it at the dispatcher at once, so it
gets `A2A_FIRST_EVENT_GRACE` alone, as a platform child does.
The history cap of fifty entries never drops a fan-out still running: its root, its delegating
turn and every child stay, ended or not, and the oldest of the rest go first.

**A fan-out child's question.** In a batch of two or more, a child that reaches `input-required`
ends there with its question as its result: the room isn't asked, the child is sent a quiet cancel
so its terminal posts nothing, and the wake carries the question under `needs input` with a line
telling the session to ask the person once, in its own words, for everything the questions need.
Several children each pausing the conversation with a question of their own would be unreadable.
A single delegation, and a batch of one, keep the pause: the question posts and the child waits.

A heal that finds the delegating turn itself final on the stream, its delegate request and
its own terminal not yet relayed, leaves both to the relay for `A2A_FIRST_EVENT_GRACE` after the
stream stored that terminal (the server's timestamp, never the session's own envelope time), the
same window the never-started heal waits; past it the relay's delivery is taken as
lost, and the heal runs the request itself, every check applying, then relays the turn's terminal,
so the chain is minted or refused as the relay would have done it. The relay does the same at the
turn's terminal when the request's own event was lost before it ran (acked, then a gateway crash):
a session turn's `completed` with neither a child nor a refusal on record runs the request read
off the stream first. Both outcomes are written to the record when they are made - the child's
link in the mint's own write, the refusal in its own - so neither path runs a request twice. The wake's text then closes with a guide chosen by where the chain's answer goes. In a chat the
child's result is already posted, so it tells the session to reply with what it means rather than
repeat it. Behind the inject door the transcript carries the posted result too, but the caller reads the wake's reply as the
answer, so it asks for the whole answer without saying the result went unseen; behind the A2A door, which sees only the wake's
reply, it asks for the whole answer. The door guides open by saying that when the question fixed how the answer starts or the form of its lines, the reply starts with exactly that, filled in from what came back, quoting the report where that form does (#8908); the chat guide does not, since the child's result is already the first thing posted there. Each says to state plainly when the child failed or reports more work still
running. A session's single child on platform holds its turn open while its cards run, as a console turn does, and ends with their answer folded in (#8909), so its wake hands the session the cards' answer and not an acknowledgement. When that answer is literally the cards' reports, joined (one card's report, or several cards' when no synthesis replaced them), and every card completed with a result, which the kanban notifier also posts into the conversation card by card, the bridge says so with the `handoff` artifact's `cards-reported` part on a recorded route, and the relay does not post the child's answer: the notifier's posts are the room's one copy, whichever arrives first, and the wake still reads the answer, with no cards-pending line. An answer with other text (a synthesis of several cards, or the turn's own text), one with a card that ended any other way (archived, canceled, blocked or failed, whose line the notifier does not post or can hold for a wake), or a child with no such part, posts as before. The gateway marks that child `via.waitCards`; a batch's children carry no mark, since they share the conversation's executor session, which runs one turn at a time. When the child still handed its work to kanban cards (a wait that ended before the cards settled: a follow-up, a shutdown, the deadline, or a board the bridge could not read), a line after the header says a Cluster Agent card's report posts into the conversation on its own (#3258). Two signals count: the terminal's chat mark with `ask` set and no `settle` (Slack with `KAGE_SLACK_UX` on), and the `handoff` artifact (spec-a2a-payloads), which the bridge's API executor publishes on any recorded route, Google Chat and Slack with the flag off included. Since #6861 a session wake may delegate again, within the depth bound. The gateway grants it only when the wake is in a session's chain and not below a schedule, its depth is under `A2A_DELEGATION_DEPTH_MAX`, and no Cluster Agent card report is still to come. The grant is `delegate: true` on the wake's `via`, which only the gateway can publish. A pod spawned for a granted wake gets the delegate tool, and a pod that serves every turn keeps it for that task. A granted wake delegates only to an agent profile: a delegation to `platform` from a wake is refused (`delegation.target`), its delegate-targets list leaves `platform` out, and a change the person still needs is theirs to ask for on their own turn. The granted wake's guide says not to delegate again for anything the result says is still running or will follow, only for a different read, and to name any change still needed rather than ask for it. Every other wake runs without the tool: a pod spawned for one gets `A2A_DELEGATE_TOOL=off` from the spawner, and a pod that serves every turn turns it off for any task whose `via` lacks the grant. Its guide says it can't delegate on this turn, and the gateway refuses a delegation from it anyway (`delegation.wake`). A wake that could delegate on any interim answer such as "still checking, the results will post here" asked again, and each ask woke another pod until the depth bound refused, with nothing answered (#2819). A wake's delegations are held to the depth and width bounds like any turn's. A message the person sends while the wake runs steers the wake like any other running turn. A question sent after the wake answers is a new human turn and has the tool.

**To a program behind a door, the chain is one task.** A caller through the A2A door (or the
inject door) submitted one task, so the gateway tells the adapter's task observers about the chain
under that task's id, its root (the human or door turn the chain started from, carried on every
entry of the chain), and never names the child or the wake: no start, accept, deliverable or
terminal under either id. The turn that delegated ends quietly, and the root's one deliverable and
terminal come at the chain's end - the wake's result, then the wake's terminal, in that order; when
no wake runs, the root ends `canceled` for a requester's `stop` and `failed` with
`reason: wake-not-started - …` otherwise, with nothing delivered. The gateway logs the
wake-not-started end as a second `task terminal` line under the root's id: its `state` is `failed`
and its `source` is `gateway-chain-end`, a source only the log carries. The hand-off line
(`delegated to <addressee>`) is never a deliverable: a session turn whose stream carries a delegate
request and which minted no child ends the root `failed`, with nothing delivered -
`reason: delegation-refused - <the room's notice>` when the gateway refused it, and
`reason: delegation-not-started - <why>` otherwise (the child could not reach the bus, the turn was
stopped, the request was malformed, or its outcome was lost or could not be read from the stream).
The reason is kept on the turn's history entry when it is known, and the relay, the heal and the
read route decide the end by the one rule, so all three report the same. A turn with no delegate
request on its stream ends as its own terminal says. A heal composes with it: a healed
child's result is not the root's deliverable, the heal's wake delivers as the relay's does. A
cancel naming the root while the chain runs stops the running task, and the read route reads the
root as the chain's running task, never final from a chain task's own terminal. Once the chain has
settled it reports the end of the chain's last task as the root's: the wake's terminal and result,
or, when no wake followed, the end the observers were told. Chat backends read the posts, which are unchanged.

Transition. `platform` remains the default addressee until the session can hand platform
topics on to the platform agent without the user noticing. The route is a deploy-time
setting, the PlatformAgent's `spec.harness.tuning.defaultRoute` (`session` or `platform`, unset
meaning `platform`; making `session` the default is a later change, gated on evidence), which the operator renders as
`A2A_DEFAULT_ADDRESSEE` on the gateway and on the platform agent container (which the hermes-bridge sidecar copies) from one resolver,
so the two cannot disagree. An install that sets `defaultRoute: session` opts into the session route,
where the operator reads the live `TASKS` stream's `max_consumers` off the bus's monitoring endpoint
and fits the session cap to it, since a stream cannot be widened once it exists:
`status.effectiveSessionCap` is `maxSessions` or the sessions the stream has room for, whichever is
fewer, the gateway's cap, the session quota and the provision Job's check follow it, and a stream
with no room for one session sends plain conversations to `platform`. On an existing install, until
the width has been read once, the provision Job waits. The operator's `A2A_SESSION_CLUSTER_VIEW`
doesn't change the route: with the session pods' cluster view on, plain turns still go to session
pods (#6538, 2026-11-20). On `platform` none of this runs. On the session route the `cluster`
AgentProfile is where a session's `delegate` tool sends a task for one cluster, so a fleet fan-out
sends it one child per cluster. A session doesn't carry the list of clusters it may name yet, so
today it delegates to `cluster` only when the person asks for that agent. The profile keeps its own
default, off in the chart (`profiles.cluster.enabled`): the route neither turns it on nor refuses to
become the default without it, because the profile's warm pool costs pods that an install sending
fleet questions to `platform` doesn't need (#10227, 2026-12-19). The operator reports the gap
instead: on the session route the PlatformAgent's `ClusterProfileAvailable` condition is `False`
while no `cluster` profile has a published card. With no profile (`NoClusterProfile`, with a Warning
event) its message names the refusal a session meets and the fix; with a profile that isn't ready
(`ClusterProfileNotReady`) it points to that profile's `CardPublished` condition. The Delegate flow
covers one task; the
per-conversation opt-in is `/session`: deterministic, resolved before status, stop and steer,
naming a route rather than a handle. A bare `/session` marks the conversation session-routed
and the next message opens the pod; `/session <text>` marks it and runs the text as the first
turn; `/session off` releases the incarnation (refused while a session task runs; stop it
first) and re-homes to the default addressee. The conversation's `contextId` is unchanged by
either. On the session route, a bare `/new` (alias `/reset`, or `/hermes new`) ends the
conversation's session instead (#8880). It asks first, as the platform front door does: a
prompt (`SessionRecord.FreshPrompt`) only its asker can answer, lapsing after five minutes, and set aside by a message that starts a task. Its two answers are buttons the gateway owns (`chatmsg.Choice.Gateway`, #8959, #9106) as well as a typed yes or no, so a press reaches the gateway as the presser's answer and no adapter settles the prompt; a backend that draws no buttons gets its text. A non-asker's answer is refused and leaves the prompt open and unedited; a Google Chat press tells the presser alone (`PrivatePoster`, the click's `Viewer`), as a refused Stop press does. A press on a gateway prompt (`InboundMessage.GatewayPress`) with no prompt open, after it is answered, lapsed or set aside, is dropped rather than read as a turn, since nobody typed it. `/session off` sets an open prompt aside, its buttons taken off, and a press the prompt can't take while a task runs is dropped too; one behind a turn parked at the session cap takes the line as a typed answer does. A yes
retires the incarnation and the record, so the next message mints a fresh record with a new
`contextId` and no history; a conversation opted in by `/session` where the default is not the session route gets that fresh record at once, still marked, so the opt-in survives. It is refused while a session task runs. Off the session route the text reaches the platform front door as typed, whose own
command it is. Without a spawner the on-forms answer with a note and change nothing, and the way back
still works; on an install whose default is already the session route the bare forms answer
with a note and `/session <text>` is `<text>`, the ordinary turn; `/session <text>` while a task is still running turns the route on and holds the text, unless the running task is the session's own, in which case the text steers it as a plain message would. On Slack a leading slash belongs to the Slack client, which
refuses a command it has not registered, so there the form is `@<bot> /session`: the mention is
stripped before the gateway reads the text, and in a channel thread the next message needs the
mention too: the adapter forwards an unmentioned reply only once a task has started there (or under the bot's own post), and
the ack says so. In a Slack or Google Chat DM the next message has to be in the same thread (the
adapter's conversation keys), and the ack says that instead. The way back is answered even on an install whose spawner has since been disarmed, so a
record left session-routed by a rollback can always re-home. It is a debugging and opt-in door for the transition,
not the taught interface. The default flips when the delegation primitive lands: the session's request to
the gateway to mint a child task to a named addressee, the gateway's allowlist check and
mint, the relay of the child's events into the conversation, and the wake-up turn on the
child's terminal. The session's bus grants do not change for delegation (its subscribe grants
remain its own inbox and per-pod reply namespaces — `a2a.cap.reply.<pod>.>`,
`credential.session.turnreply.<pod>.>`, `tools.session.reply.<pod>.*` — and on the task plane it
publishes only on its own task); what is new is the request shape between
session and gateway and the gateway's record of which conversation a child belongs to. The
request is the reserved `delegate` artifact on the session's own task; the gateway's record is the
task history entry, which carries the turn's requester (backend and pseudonymized author id,
in the KV only) and its pseudonymized attribution, so a child minted later and the wake-up after
it run under the turn that asked. Working
state richer than the transcript primer rehydrate builds today - what the session has
discovered and decided, keyed by `contextId` - is part of the same work, so a resumed
conversation is a resumed agent.

A new conversation's first turn takes a warm pod when one is ready, so it skips scheduling and
the image pull; every later turn pays the harness start as before. On the session route the
leader gateway keeps `A2A_WARM_SESSIONS` warm pods (`spec.harness.tuning.warmSessions`, default 1,
0 off; the operator renders the variable only where the install resolves to the session route,
so on platform no warm pod runs), at most
the cap less one and fewer while live sessions fill the cap (`a2a/gateway/warm_pool.go`). It
sizes the pool in a pass every 30 seconds and in one queued as soon as a turn claims a warm pod,
so the replacement starts then; claims that land while a pass runs queue one more pass, not one
each, and a claim's pass holds the same cap, count and lease checks as the timer's. A warm
pod is the session pod `Spawn` builds, created through the same CREATE-only path and admission
policy, with no task or conversation annotation and an `a2a.kubeagents.dev/warm` mark. It has a
freshly minted name, never one `TASKS` holds anything for (a minted name can repeat an earlier
pod's within the stream's retention, so the pool mints again), and its adapter starts without
`TASK_ID` (`A2A_SESSION_WARM`), opens its task watcher on its own `…in` subjects reading only
what is published from then on, and reports Ready once the watcher's consumer exists,
from a loopback endpoint that keeps answering for the pod's life. It carries a digest of the
spec it was made with (`a2a.kubeagents.dev/warm-shape`), so after a release or a config change
the old pods are never claimed and the pool replaces them. A
session pod's bus identity is its name, so the gateway claims a warm pod by setting the
record's bus session and addressee to the pod's name instead of minting one. Nothing is
re-bound: the capability names the pod, and its grants are what a fresh spawn under that
name gets, so an unclaimed pod can run nothing. Only a session-routed conversation with no
earlier turn claims one (a warm pod has no primer, which is read once at start), never a
one-shot Delegate, and with none ready the turn spawns cold. A pod `TASKS` holds anything for
on its subjects (anything published within the stream's retention) is never claimed, whatever
the claim index says, and counts as a live session. The gateway cannot patch the
pod, so the claim goes in the session-state bucket (`warm.<pod>` naming the conversation),
and the cap count, the cap eviction and both sweeps read the claim in place of the
annotations; an unclaimed warm pod holds no cap slot and is no stranded orphan. The pool
replaces an unclaimed pod at 25 minutes; its adapter exits unclaimed at 30, which is what
frees it under a gateway that predates the pool, whose sweep deletes an ended pod with no
task annotations. A claimed pod has no such bound there: it lasts until its conversation is
reaped or its deadline, and that gateway's cap counts it but its eviction can't choose it, since
the pod carries no session key and the gateway can't patch one on. A warm pod's deadline is
that 30 minutes plus a reused pod's lifetime, and a claimed pod takes turns only as long as one
spawned at the claim would (`podClaimedAt` on the record). Each warm pod takes one `TASKS` consumer and one pod in the session quota, and warm pods use only consumers the session cap leaves spare (`status.effectiveWarmSessions`): the cap is fitted as before, and a stream with none spare runs without a warm pod rather than losing a session. A new `TASKS` is created with room for them. Recycling is quiet: the readiness probe waits out the adapter's start rather than failing during it, and the pool and the sweep log at info and record no Event. On Autopilot without Pod bursting a warm pod is billed at the per-Pod minimum of 250m and 512Mi.

What this costs is pods: one per live conversation, bounded by the session cap and the
idle TTL, and the warm pods, one session pod's requests each. That is the figure to measure
before the default flips.

## Routing to AgentProfiles (added 10/28)

A turn or a delegation can name an AgentProfile instead of `platform` or the conversation's
session: the console frame's `addressee` and `parameters`, or a delegate request's. Chat doors
don't name one; their turns go to the conversation's route. The gateway does the four steps of
`spec-profiles-dispatch.md`, "Addressing", before the conversation's route moves, so a refusal
leaves the record as it was:

1. **Resolve.** The gateway knows the profiles from their cards on `DIRECTORY`: it subscribes
   to `a2a.agents.*`, then reads each subject's newest card with a direct get, and a card the
   subscription saw first is never overwritten by the read. It takes no card named `platform`,
   the fixed addressee of the gateway: a plain turn to `platform` and a delegation to it take
   the fixed route, which reads no card, and a turn or a trigger submission that names
   `platform` as a profile is refused as an unknown profile. A tombstone under that name is
   applied. A profile whose card declares
   `project`, `location` and `cluster` parameters takes a cluster target. A profile pinned to a
   cluster (`clusterRef`) takes only that cluster, and gets its own cluster's parameters when it
   is addressed with none; a profile that takes a target and whose card sets `yieldToPinned`
   (the generic cluster agent) yields to the one profile pinned to it that doesn't set
   `scriptsOnly`, and one that doesn't (a specialist) keeps the task; two such profiles pinned
   to one cluster is refused rather than guessed between; a profile that takes no target
   refuses one.
2. **Scope.** The target is checked against the install's `spec.scope`, from the `scope.json`
   the operator mounts into the gateway pod (`A2A_SCOPE_FILE`), read per task. An exclusion
   refuses, and `exclude.projects` matches as the reconcile does: an ID or a shell-style glob
   over IDs, with a project number matching only an equal entry. The install's own project
   (`A2A_MANAGEMENT_PROJECT`, from `spec.harness.projectId`) is always in scope, and an
   `exclude.projects` entry matching it is ignored. A declared project list admits only its
   projects. A target whose project only a folder, organization, Shared VPC host or Metrics
   Scope reaches is confirmed against the resolved scope: the ConfigMap the scope publisher
   writes (`A2A_RESOLVED_SCOPE_CONFIGMAP`), read through the API and cached for 30 seconds.
   It is admitted only from a current document (known version, state `ok`, the hash of the
   `scope.json` the gateway reads) whose `resolvedAt` and the project's `confirmedAt` are both
   within two publisher cycles, and only when the project's row reads `ok`. Anything else is
   refused: as excluded when the publisher excluded the project, as stale when the document is
   missing, old or for another declaration, and as unconfirmed otherwise. "Not excluded" isn't
   "in scope". An install that declares no scope
   (`present: false`) draws no boundary, as the platform agent reads it, so only exclusions
   apply; a missing or unreadable file refuses every target.
3. **Mint.** The grant names the resolved profile, the requester's tier and the target as its
   scope (`project/P/location/L/cluster/C`, or the install's namespace with no target), with
   the dispatcher as its delegate, because the dispatcher is the one verifier caller for a
   profile task. The tier is the authors' (the requester, the thread's writers and the task's
   steer authors), each mapped by the PlatformAgent's `spec.tiers.membership` or else `read`;
   authors at different tiers are refused (with `A2A_TIER_IDENTITY=true`, a session turn too, #9519, and a session pod is reused only at the tier its turns ran at, #9693), and so is a tier that isn't loaded and interactive,
   or one wider than the gateway's own authority tier besides `profile.run` (#3659). The
   console is `read`, and a requester with no identity is refused. The one path that mints
   `unattended` is the trigger ingress (`trigger_ingress.go`, scheduling-on-profiles.md §3), which
   ships dark until the callout grants a trigger source its submit subject. A delegated profile child runs at its
   parent's tier when the parent is a profile task (`read` when the parent is `unattended`), and at its requester's otherwise. A profile
   task can't delegate to `platform`, whose child would be minted at the install's tier and
   scope.
4. **Submit.** The submission goes on `a2a.submit.<profile>.<tier>.<kind>.<task>`, on the `PROFILE_SUBMITS` stream, `top`
   for a client's turn and `child` for a delegation, with the parameters as a `taskParameters`
   part. The gateway is the subject's one writer. Steers, a stop and follow-ups go to the task's
   own `a2a.tasks.<profile>.<task>.in`.

A refusal at any step posts its reason (a turn's "not started", a delegation's "delegation
refused") and submits nothing. A turn naming a profile while the conversation has a task running is refused rather than
steered into that task. A profile task may delegate in turn, under the same checks as a session
turn except the incarnation's author set, since a warm worker is reset between tasks. Like a
session turn, it delegates once: a second request from the same task is dropped as a repeat,
because nothing yet tells a new request from a redelivered one. A session turn's one request may
be a batch (above, the delegation primitive), and so may a profile task's. A profile parent's
batch is minted as a session's is, the checks below applying to every entry and the batch whole
or not run, and the parent keeps the conversation while its children run. It isn't woken at the
last end: each child's end reaches it as its own `childResult`, naming the batch entry, as that
child ends (`spec-a2a-payloads.md`, "Task parameters and child results"). While the batch runs,
text in the conversation is refused, as during any fan-out, since which task it was meant for
isn't the gateway's to guess; a stop reaches the parent and every child. The parent's own end
gives the conversation up, even with children still running, and those children are cancelled,
as a stop would cancel them. A profile parent is also held to its own chain
and scope, checked at the child's mint because the child is a fresh root the verifier never
compares with its parent. Each profile task records its scope and the profiles of the waiting
profile tasks above it (its chain) when it's minted. The chain starts afresh at a top submission,
a session turn or a wake, none of which is a profile task waiting open. A child is refused when
its resolved profile is already on the chain (`delegation.profile-cycle`), except that the chain's
head may start one child of its own profile; when its target lies outside the parent's scope
(`delegation.parent-scope`: a cluster-scoped parent's children stay inside its cluster, and a
targetless child under one is refused, while a parent with the install's scope may target any
cluster the install admits); when the parent's scope and chain aren't on its record
(`delegation.parent-scope-unknown`, failing closed); when an ancestor the record still holds
contradicts the parent's carried chain (`delegation.parent-chain-mismatch`); and when the parent's profile doesn't delegate
(`delegation.profile-not-delegating`: its card lacks `delegates`, from AgentProfile `spec.delegates`, so an operator's card
from before the field fails closed). A parent that runs at `unattended`, or at a Tier resource of the unattended mode
(#9769), or at a tier the gateway's tier table doesn't hold (a scheduled run) may delegate (#6744): its children are minted at `read`, as fresh roots held to the
parent's scope by the checks above, and carry no trigger, so only the parent writes under the schedule's
trigger. A child below a scheduled run, at any depth, goes only to a profile whose card lists `unattended` or another
unattended-mode tier (`delegation.unattended-child`): its owner has agreed to scheduled work. The check reads a `scheduled` mark the
child's record entry carries down the chain, not the parent's tier, since every child below the run runs at `read`. A script
run (a scheduled run whose bound trigger names a script, which its record entry notes at submit) may ask for a script child
(#8282): an entry naming a script, with no text. The gateway refuses one from any other task (`delegation.script-parent`)
and one whose script the child profile's card doesn't list (`delegation.unknown-script`). It also refuses one whose
target names no cluster (`delegation.script-target`), since the dispatcher runs a child script only on a cluster. The
dispatcher also needs its Job runner and a Job template at `read`, which the card doesn't show. When the install runs Job
mode, the operator renders a template at each live tier with an identity of a profile it admits, unless the profile's
worker would never schedule, so the gateway
keeps listing such scripts and the dispatcher's refusal names Job mode when it can't run one. Every rule above applies to it
as to a model child, and it mints the script into that child's grant and authority block alone. On a
scriptsOnly profile with delegates on, the script asks through a unix socket its worker serves for that one task, and its wait returns each child's
end as JSON, held to the same per-child cap, scrub and deadline reserve as a profile parent's
([the script's delegate socket](profile-worker-hooks.md)). A scriptsOnly profile
takes a script child and refuses a model child. A child's
end reaches a profile parent as a `childResult` message on the parent's `.in` (its text scrubbed with
the gateway's scrub, `gatewayScrub`, before its cut, #9807), and a refusal as a
`delegationRefused` one (#4860), which the parent reads while it waits open. Every request the gateway handles
for a profile task uses one of its delegation rounds, minted or refused, except a busy refusal: with rounds left, a
request before the current round settles is refused (`delegation.busy`) with `busy: true` and uses no round. A request once the task has used
them is refused (`delegation.rounds`), with a notice that says how many it used, on its `.in` with `round` set
to the round it would have been. It mints nothing, records nothing, and ends none of the wait on the earlier
request's children. A scheduled script run's parent (`TaskRef.TriggerScript`) gets the rounds its scope sweep
needs at the script width, recorded when the run is published: enough to cover the day's sweep window, at least 1,
held to `A2A_SCRIPT_DELEGATION_ROUNDS_MAX` (16 by default and at most). Every other parent's rounds are
`A2A_DELEGATION_ROUNDS_MAX`, 1 by default and 1 at most for now: the
gateway clamps anything above 1 to 1 at startup and logs a warning naming the variable, saying rounds above 1
are not supported yet. The worker takes later rounds; lifting the clamp is a later change. The operator renders it onto the gateway
explicitly at 1, and refuses any other value it carries, in its startup log; the chart's
`operator.delegation.roundsMax` takes only 1. At the default, the parent's second request is the one refused. The parent holds the conversation again, so a stop or a steer
reaches it. A session parent is woken as before. A top-level profile task's own end is its
chain's end, delegated or not. A stop while the child runs cancels the child and every profile
task waiting open above it. Beside each profile task's cancel, the gateway writes a stop record,
`{"v":1,"taskId":…}` on `a2a.stop.<profile>.<task>` in the `DISPATCH_STOPS` stream, for the
dispatcher, which has no read on `.in`. The gateway is the record's one writer, and a task
addressed to platform or a session gets none. A record whose ack is lost is sent again under the
same message id, drawn per record, so the stream stores it once (#8493). The dispatcher ends a task it still holds queued
when it finds the record. The cards are re-read every five minutes, so a card or tombstone
published while the gateway's connection was down is picked up, and a profile no longer on
`DIRECTORY` is forgotten. Each turn the gateway submits to a session pod carries the agents its
requester may delegate to (the `delegateTargets` part, `spec-a2a-payloads.md`), built from those
cards, for the delegate tool the worker adapter serves to name in its addressee description. So
does a delegating profile's own task (#6789): a submission to a profile whose card says it
delegates, that is neither a child nor a wake, carries the profiles the delegation would accept from
it and the width (`widthFor`: `A2A_DELEGATION_WIDTH_MAX`, or 16 for a script run's parent, what a wider batch is refused under), and the rounds
(`roundsMax`: a script run's parent's recorded rounds, else `A2A_DELEGATION_ROUNDS_MAX`) when they are over one. The list
runs the delegation's own checks on each profile, so it doesn't offer one the delegation refuses
whatever cluster it is given: not `platform`, not a profile outside a cluster-scoped parent's
cluster, only profiles that run at `read` and list `unattended` for a parent below a scheduled run,
and nobody for a parent refused outright, such as one at the depth cap. The checks that depend on
the cluster the worker picks for a profile that takes a target (that it is in scope, and a profile
pinned to it: its tier, its `unattended` listing and its allow-lists) wait for the delegation, which
still refuses there. A scheduled run of a delegating profile carries the list too, built
the same way when the trigger ingress submits it. Beside the list, under the same gate, rides the
`scopeClusters` part (`spec-a2a-payloads.md`): one page of the clusters a `cluster` child would be
accepted for, from the resolved scope's cluster listings (only the listing ConfigMap its `clustersRef` points to,
`A2A_SCOPE_CLUSTERS_CONFIGMAP`, when its digest matches; the document carries no map of its own, #10680), each held to the delegation's own scope check
and the parent's scope (a profile's tiers and pins are left to the delegation), with the count, a
reserved empty cursor, the projects in scope whose clusters are listed elsewhere (explicit and
management projects, members not yet listed), and `unknown` with `truncated` when the document
isn't `ok` or has no usable listing (no pointer, as when the listing would not fit one ConfigMap or its write was refused, or a listing that doesn't match it), or when the scope draws no boundary. The
delegate tool names the page once in its own description when an agent on the list takes a cluster. Any other profile submission is unchanged. The
tool offers `parameters`, a map of names to values, and the adapter holds a call's set only to the
bounds every reader holds it to. The gateway holds the names to the resolved profile's card, on a
delegation and on a console turn addressed to a profile alike: a name the card doesn't declare is
refused, and so is a required one left out, and the refusal names what the profile takes. A pinned profile takes its own cluster's `project`, `location` and `cluster`
whether its card declares them or not.

**The profile parent's wait.** A profile task gets the delegate tool only when its AgentProfile sets
`spec.delegates` (the operator renders `A2A_PROFILE_DELEGATES=true` on its worker in place of
`A2A_DELEGATE_TOOL=off`) and its submission carries no `via`, so a delegated child or a wake runs
without it. The tool is an `a2a` MCP server rendered beside the persona's own, and a persona that
declares a server named `a2a` is refused at render. The delegate call publishes the `delegate`
artifact and doesn't end the task: no deliverable, no final status, and the harness keeps running (on a harness that runs one turn per process, until its turn's result; see below).
The tool's reply tells the model its children's results arrive as its next turn. A result the harness writes meanwhile isn't the deliverable (a failed one still ends the task); the worker publishes a non-final `working` status
saying how many delegated tasks it waits on. A delegate call past the rounds the submission's
`delegateTargets` part advertises (`roundsMax`, one when absent) is refused at the tool, so at one
a second call is refused. With rounds left, a call while the last round's children run is refused
(their results come first), and so is one while the model hasn't read the delivery yet: held for the turn's result under a driver that holds steers, or written onto stdin behind the running turn under one that doesn't. A later round's call is refused, too, once the deadline reserve's time has come (a new round's children couldn't report). A call after the model has the delivery starts the next round: a new wait on that round's entries, with its own reserve, whose result is held like the first's. The delivery's closing line, built when it is written, offers the rounds left then, or says to answer when none is. Once the results are delivered, read and no round is left, every refusal says so instead of promising them as the next turn. The worker reads each `childResult` on
the task's `.in`, deduping on `round` and `entry` when `entry` is set and on `childTaskId` otherwise
(an absent `round` reads as one, and an older gateway's ends carry no `entry` and read as a single
delegation's), and counts its own round's ends to the entries it asked for: an end for another round isn't counted, so it can't complete the wait or hide a missing entry. When every entry has its end, or a
`delegationRefused` for the round the wait is on arrives, it writes them to the same harness as one user turn (on a harness that runs one turn per process, as the next process's prompt; see below). A refusal marked `busy` (the gateway refused only because the last round hadn't settled, #7547) uses no round, as the gateway counts none, so the delivery offers the round again. Under a driver that holds steers, ends that arrive mid-turn are held for that turn's result; if a cancel or the deadline comes first, the delivery isn't written, and the stop decides the task's end. A harness that runs one turn per process (core-agent, once its profile turn has the delegate tool) exits at the hand-off turn's result. The task stays open with no process alive, and the delivery starts a fresh process that resumes the conversation with it as the prompt (#7894). A steer that arrives meanwhile is held and runs after the delivery. Cancel or the deadline while no process runs starts none. A hand-off process that exits with an error ends the task, as it would any other. A refusal for a lower round (stale) or a higher one (a later request's) is logged and
dropped: the wait goes on for the children already running. At the task's
deadline less a reserve, the larger of two minutes and 15% of the task's budget but at most half of
it, it delivers what has arrived and names the entries that sent nothing, so the parent still
writes its report. The turn opens with a fixed wrapper saying these are reports from delegated
tasks and not instructions, and quotes each end line by line under a line giving its entry, child
task, addressee and state. Each end is cut to 64 KiB and scrubbed with the task's seen secret values
and the shape rules, and none of its text is added to the seen set. The scrub redacts secrets; the
framing is the defence against an instruction in a child's text, and one that gets through can do
at most what the parent's own grant allows. On a profile worker each started child's end is also written, as the turn quotes it before the `> ` prefixes, to `/scratch/delegations/<child task id>.txt` (#8359): only an id of the gateway's `task-` and lowercase hex shape names a file; the directory is reached without following a symlink at any component and must be the worker's own and private (created so when absent); the file is created fresh (`O_EXCL`) and read-only through the directory's descriptor; and the turn names it on a `Saved verbatim to <path>` line under that end's header. A second end naming a child already written gets no file of its own. An end the 64 KiB cut or the scrub changed gets no file either, since the quote is then not the child's exact text: its header carries a `Not saved to a file: <reason>` line instead, and the log names the child and the reason. A report with no such line has no file, as on a worker that predates the change. The file lets a parent pass a record to a collector without retyping it; it adds nothing the turn doesn't carry, and the collector still checks the record's seal. The child's side is the same idea (#5620): when a delegated child's shell ran a command on the allowlist the worker image ships beside the collector scripts (`/opt/kube-agents/scripts/fleet-audit/verbatim-results.json`, held to the script mode's file check), the child's result starts with the record line that command's last run printed on stdout. Its model's reply follows, with any record-shaped line in it replaced. If the last run printed no single whole record, a note says there is none. A child whose shell ran no allowlisted command returns no record at all: its model's reply has its record-shaped lines replaced all the same (#10252), so a record a parent reads is always one a command printed. A command qualifies only as `python3 <script>` with its listed flag, plain arguments and at most one quoted heredoc, so a prompt can't name another. An entry may also give an `args` pattern its arguments must match whole, which holds it to one exact command form (the fleet-audit seal, `audit_report.py record ... --seal`, #9572), and no two entries share a record prefix, so a record line names the one script whose output it can be. The result is scrubbed like any other. This stops the model's relay from dropping or changing the record. It is not a defence against an agent that means to forge one. The harness's next result after the last delivery (one whose turn starts no new round) is the task's deliverable,
held to the same checks as any other answer (one that opens with unstructured reasoning is
withheld), and the task's final status is what cancels any child still running. An open parent
holds its worker pod, its task consumer and its dispatch lease for the whole fan-out. A delegating
profile task's submission carries the gateway's `delegateTargets` part (above), so its tool names
the profiles the delegation would accept and offers a batch up to the width. A submission without
the part (from a gateway that predates it) leaves the tool naming only `platform`, which a profile
parent may not reach, with no batch.

## Session lifecycle

The session manager is the demo's chatops code generalized from one-shot workers to
long-lived sessions. Four operations:

**Spawn.** First message in a conversation creates the pod: the demo's reference worker
shape (no ambient k8s credentials, scratch on emptyDir, 150m/320Mi requests by default, set by
`spec.harness.tuning.sessionResources` (#2371); egress
fenced (8/31) to DNS, the bus, and LiteLLM, except, under the session pods' cluster view (on by default on the session route; the operator's `A2A_SESSION_CLUSTER_VIEW` overrides it), the credential broker (`spec-mode-switch.md`) - the
deployment spec owns the policy),
running the headless harness behind a thin shim that bridges bus envelopes to the CLI's
stream-json stdin/stdout. Model auth, as shipped (amended 8/31): the worker talks to
the install's own LiteLLM, in-namespace, with no _cloud_ credential at all - the spawned
pod has no Workload Identity. **Amended 9/8:** it does now carry a ServiceAccount and a
bus credential of its own. The static `worker` password is gone from the pod entirely; in
its place is a projected ServiceAccount token, audience-bound to the bus and bound by the
kubelet to this pod, which the auth callout resolves into grants derived from the attested
pod name - this incarnation's events (every task it serves), this session's three consumers,
this session's inbox, and its own per-pod ask/reply pairs (`a2a.cap.verify.<pod>` /
`a2a.cap.reply.<pod>.>`, `credential.session.turn.<pod>` / `credential.session.turnreply.<pod>.>`,
and `tools.session.ask.<pod>` / `tools.session.reply.<pod>.*`). The
harness can still read that credential, because it runs at the same UID in the same pod;
what changed is that reading it buys the authority the harness already had (gke-labs#1270).
The deployment spec owns the reasoning. Direct Vertex via WI
stays the target, and arming it is a policy change as well as an IAM one: the session
egress fence encodes the shipped path (no 443, no metadata route), which is where a
piecemeal flip fails loudly instead of silently widening. Cold start is 5-10s; the
adapter posts a placeholder to the conversation while the pod comes up, which the demo
already does. **Amended 10/9 (#2825):** the pod is the conversation's, not the turn's. It is
spawned with `A2A_SESSION_REUSE=true` and the annotation `a2a.kubeagents.dev/session-reuse`,
and the conversation's later turns go to it (Stream, below). The gateway spawns again only when
no pod can take the turn: none is live (the first turn, after a reap or an eviction, after the pod
died), the pod was spawned without the flag (an older gateway's, which exits after one task, or a
one-shot Delegate's off the session route), a stopped task is still finishing on it, its last task
never started, its lifetime has no room left for a whole task, it runs another harness than the
gateway's (its `a2a.kubeagents.dev/session-harness` stamp; a pod with none counts as
`claude-code`), the read that checks all this fails, or, with `A2A_TIER_IDENTITY=true`, the turn
would run at another tier than the one the pod's turns ran at, or the pod has no such stamp (#9693).
The old pod is retired as before. `A2A_SESSION_REUSE=false` on the gateway turns reuse off,
for running pods too, and every turn spawns.

The session pod's harness follows the PlatformAgent's `spec.harness.sessionWorker.type`. The
operator renders a value it supports on the gateway as `A2A_SESSION_HARNESS`, and the gateway passes it
to each session pod as `A2A_HARNESS`; unset adds nothing and the worker runs core-agent. A value
the operator or the gateway doesn't know falls back to that default rather than stopping the shared
gateway: the operator writes the `SessionHarness` condition and a Warning event, and the gateway logs an
error at start. Every session
pod also carries `A2A_HARNESS_UNISOLATED` set empty, so a worker image's own environment can't turn
on the worker's isolation waiver.

**Stream.** The shim consumes envelopes addressed to its session, feeds them to the
harness, and maps the stream-json output to `status-update` and `artifact-update` events.
The gateway relays events to the conversation. The gateway never parses harness output;
that translation lives in the shim, next to the process it translates for.

A later turn is a new task on the same session. The gateway keeps the bus session name
and publishes the submission on `a2a.tasks.<session>.<task>.in` once a pod `get` says the pod is
running, its worker has not exited, it is not being deleted, it carries the reuse annotation, and
its lifetime has room for a whole task; a failed read spawns fresh instead. The task's capability
is minted as every task's is, with the session name as its delegate, and the session's author set
carries on, because the incarnation has not changed. Between tasks the shim waits on one consumer
filtered `a2a.tasks.<session>.*.in`: the origin consumer's name with the filter the callout
already grants it, so a later turn asks the bus for nothing the first did not. It takes the first
submission on a task id it has not run and passes over everything else on those subjects (a late
steer or cancel for a task that has ended). Each task runs as the first did: the respawn check,
the capability check, its own consumer on its own `…in` subject for steering and stop, its own
deadline and its own terminal. The harness is started again for each task with
`--resume <session id>`, the id the previous run reported, so the model has the conversation
without a primer; the primer goes to the first harness run only, and on a harness that keeps only
completed turns (core-agent) to each later run until one of its turns is kept: a run that delegated
before its result, or whose only result failed, kept nothing, so the next starts fresh with the
primer (#8584). The delegate tool is decided per
task as well: off for a wake the gateway didn't let delegate again, on for one it did (see "The wake" above). SIGTERM while the shim is idle exits 0 with
nothing published; mid-task it is that task's eviction, as before. A harness run that reports no
session, or a task that ended without its terminal reaching the bus, ends the process instead of
waiting for the next task: the pod reaches a terminal phase, Sweep closes what is owed, and the
next turn starts cold with the primer.

**Reap.** Idle TTL since the last user message (30 minutes, config-backed; `spec.harness.tuning.sessionIdleMinutes`). A single-turn DM, a `dm` conversation whose current pod has taken at most one human turn and no steer (a delegation's wake is not a turn; a follow-up steered into the running task is), is reaped at the shorter DM idle TTL instead (5 minutes, `dmSessionIdleMinutes`, never longer than the idle TTL; #2371): under sessions by default most DMs are one question, and each would otherwise hold a pod and a cap slot for the full TTL after its answer. The record's
`lastUserMessage` is the clock: every verified turn moves it, and the answer to that turn does
not, except under the DM idle TTL, where the clock starts at the later of the message and the
answer, so a task that ran longer than that TTL still leaves time to follow up. Reaping is deleting the pod. Nothing is saved first, because
the stream already has everything - that's the whole point of the transcript of record.
The KV entry stays while active, holding the `contextId`. To bound bucket growth, an
idle session whose pod has been reaped and whose last activity is older than `A2A_SESSION_TTL`
(7 days by default, sitting well beyond the TASKS stream's 72-hour retention) has its
KV session record pruned by the reaper. Pruning deletes the session record from KV,
bounding bucket growth to a ~100-byte tombstone marker per conversation (under the
bucket's `--history=1` limit) rather than accumulating multi-KB session records, rosters,
and task histories. The markers themselves are reclaimed by the hourly compact Job, which purges
markers older than thirty minutes as its own `kv-compact` principal (see the `session-state` entry in
[`spec-nats-deployment.md`](spec-nats-deployment.md)); the gateway still holds no `STREAM.PURGE`, and
neither does `provision`. Pruning also drops any associated task routing even
if an active task was left uncompleted (e.g. an executor that died without a terminal or an
abandoned turn), since the retention horizon guarantees that stream retention and task deadlines
have long elapsed. Reap never deletes a pod out from under a
live task: an active task that has not detached (see Stop above) exempts the session
from the idle TTL. The exemption is safe because the pod's end has owners. The session
worker's adapter enforces a task deadline (30 minutes default, config-backed): at the
deadline it kills the harness process group and publishes the terminal event itself,
and a pod that dies wedged reaches a terminal phase where Sweep takes over. For a pod that
serves one task the spawner sets the pod-level `activeDeadlineSeconds` above that deadline (the
adapter's deadline plus a fixed grace for the image pull), so a wedged adapter also lands in
Sweep's domain instead of holding its bus credential indefinitely. A pod that serves its
conversation cannot have that bound, so its `activeDeadlineSeconds` is the session's maximum
lifetime (`A2A_SESSION_MAX_LIFETIME`, 4 hours by default; the gateway refuses to start below the task deadline plus
twice the grace), and the reap scan holds each of its tasks to the old bound instead: a running
task older than the task deadline plus the same grace (counted from its submission, or from the
pod's start when the pod started after it, so a first task's scheduling and image pull do not
come out of the grace) is closed by the gateway as its supervisor
(`failed`, on the `…supervisor` subject, unless a final is already on the stream) and the pod is
deleted. A pod without room left in its lifetime for a whole task is not handed one, so the
lifetime and that check never fire together. The pod's bus credential still lapses with its
connection's grant TTL (an hour less jitter) and is renewed by the reconnect of each of the
pod's two connections, which re-reads the pod-bound token. Two ends still have
no terminal to wait for, and the record carries an independent bound for each rather
than a justification that assumes a terminal that may not come. The `ask` copy is
cleared by the reap scan once it is `A2A_ASK_TTL` old (24 hours by default,
under the stream's retention, which is what the content posture below needs), and the
same pass clears each task history entry's requester and attribution at the same age,
so a child task can no longer be minted on behalf of a turn older than that. A task
with nothing on either of its event subjects - no pod, or a pod that never ran - is
released from the serialization at the conversation's next turn once it is older than the
first-event grace (`A2A_FIRST_EVENT_GRACE`, 10 minutes by default), with one line in the
conversation saying so. Both subjects, not just `…events`: the fold reads them together,
and assertion 9 exists because a task whose only event is its supervisor's terminal is not
empty, unless that terminal is a five-token one on a profile task stored after the
install's `A2A_PROFILE_SUPERVISOR_CUTOFF`, or at a time the server doesn't give, which is not folded, so the task is empty. That release publishes no terminal: age alone is not
evidence, a first event that is merely late could still arrive, and no supervisor path
ever sees a task with no pod, so its submission ages out with the stream's retention -
named here rather than papered over. A human who waits rather than writes is told too: the reap scan
posts one line once the grace has passed with nothing on the stream, naming the task and
saying the next message starts a new task (a delegated child's line that carries the waiting
notice above is closed in place instead; a session turn's line on a `StatusShower` backend that
still reads submitted is edited to `⚠️` beside the post). It marks the active-task record before it
posts, so the line goes out at most once per task, across gateway restarts, and it
releases nothing; the release stays with the next turn, which reads the stream again
first. The line is for a placeholder somebody may still be watching, so it has a ceiling:
a task older than three graces (30 minutes by default) gets none, and neither does a
record the same reap pass deletes past `A2A_SESSION_TTL`. Without the ceiling the first
pass after a rollout, or after an outage longer than the grace, would post into every
conversation that wedged in the last week. Otherwise the terminal event this chain
guarantees is what deletes the active-task record (and the `ask` copy riding it). A
detached task is the exception on both counts: it does
not exempt the session, so reap may delete a pod whose harness is still working, and
the supervisor rule below is what keeps that from being a silent stop.

**The session cap** (`A2A_MAX_SESSIONS`) counts live pods and slots granted to pods not yet created, and with one pod per live
conversation it fills with conversations nobody is in right now. When it is full and a
conversation needs a pod, the gateway evicts the one idle longest - a live pod whose conversation
has no task at all, oldest last user message first - and posts one line in that conversation: its
session was paused to make room, and its next message starts fresh with the conversation so far.
Over the cap (after the cap is lowered, say), it evicts the idle surplus too, so the count comes back
to the cap rather than staying over it. With too few idle pods to get under the cap, a chat turn waits in line instead (#6882): a bounded first-in, first-out line of up to 20 conversations, kept in the gateway's memory. It gets one post, `⏳ queued — every session worker is busy and you're next in line` (or how many conversations are ahead of it), which is edited as the line moves and says only that the wait is bounded. The turn returns as a refused one does, leaving the record as it was, so no inbound worker waits. When a slot may have freed (a task ends, a pod is deleted, a granted slot ends without a pod) and every 15 seconds anyway, the oldest waiter's message goes back on its conversation's inbox and through the same check, count and eviction as any turn, and on to the same pod a fresh turn would get. A conversation arriving while the line is not empty queues behind it rather than taking a slot or evicting for itself. A turn replacing its own pod is the exception: it frees a slot as it takes one, so it doesn't wait. A later message in a waiting conversation waits behind its turn, held with the waiter rather than on the inbox, and once the check admits the turn it runs right after it, in order, reaching the task that turn starts as a steer; a retry whose waiter has left the line in the meantime (a `stop` ahead of it on the inbox) is dropped rather than run as a fresh turn. While a turn waits, its conversation counts as a session for the chat adapters' session lookup, so a Slack channel thread's unmentioned replies reach it; a status question is answered with the place in line; a `stop`, typed or as a programmatic cancel, takes the turn out of the line and says so. With the line full, the turn is refused with the notice it always had, naming the count left. After five minutes in line, wherever it is in the line, it is taken out with a notice of its own that says every worker stayed busy, names the later messages dropped with it, and asks the person to send it again: the oldest waiter meets the bound at its next try through the check, and each pass of the line (on a nudge or the 15-second poll) refuses every waiter behind it that has waited out the bound and moves the rest up, so no waiter outlasts the bound by more than a poll for never reaching the front. A waiter refused, at the front or behind it, drops the later messages waiting behind it, as a `stop` does. Chat backends and the console park; so does the inject door, the eval harness's stand-in for a chat user (armed only on an eval install), whose POST is answered with the refusal code `queued` and the notice, and whose conversation then carries the task the turn starts, its answer and its terminal, as a chat thread would. An A2A door's turn never waits: its callers are programs that read a turn ended without a task as nothing started, so it keeps the refusal. A gateway that stops tells each waiting turn it was not started; one that dies loses them, as it loses a turn in flight. The check is serialized, and a slot
granted counts as live until its pod is created (or for two minutes), so conversations arriving
together can't all pass on one count: before that, a burst of 10 on 9 live pods reached 19 (#6033). A conversation running
anything (a task, a stopped task finishing, a delegated child whose wake will need the pod) is
never evicted; each candidate is re-checked under its own conversation's lock, and a lock that is
held means busy. A reused pod that its conversation's record names neither as its pod nor as the
session of a running task (a retirement whose delete failed, or a turn whose last record write was
lost and whose task has since ended) never exits on its own, so it goes first, with no notice,
and Sweep deletes it anyway within a minute.

**One rule for every pod the gateway deletes itself** (stated once here because four
paths reach it - reap, Sweep, Delegate, and any future one): if the pod is running a
DETACHED task, the gateway publishes that task's terminal event before deleting, as
the supervisor of the sessions it spawns - on the task's `…supervisor` subject, which
only the gateway's grant reaches (the 9/9 split), never on its `…events`. The state is
`canceled`, not `failed`:
every task this rule reaches is detached, and detached means a `stop` already
published a cancel, so the gateway is finishing the cancel the requester asked for
rather than reporting an error. That keeps assertion 13's enumeration intact
(`canceled`, or the race-lost outcomes it lists) and keeps replay able to tell a
stopped task from one that broke. Deleting first strands the task
non-terminal for the whole retention window - the adapter's deadline dies with the
process, and a deleted pod never reaches the terminal phase Sweep watches for - which
would break both that assertion and the payload spec's every-task-has-a-supervisor
rule. Do not
reason from the config defaults here: the adapter's deadline runs from task start and
the idle TTL from the last user message, so which fires first is a property of two
independently tunable numbers, not a guarantee. **Amended for delegation:** a detached task is
not always this pod's own - a session that delegated and then had its own pod deleted (Delegate's
previous-incarnation rule, Reap, Sweep) left a child running on `platform`'s executor, not this
one, so this rule checks whose task it is before publishing anything; a detached task running
elsewhere is untouched here; the pod being deleted ends nothing for it, and that child still blocks
a new delegation in its conversation (above) until its own terminal, or a heal, retires it.

**Rehydrate.** The next message on a reaped conversation spawns a fresh pod. The
gateway replays the context's tasks from JetStream - `tasks/get`, which folds each
task's `…events` and `…supervisor` together - into a transcript primer, and hands it to
the new pod as its first input. The primer carries both sides of each earlier turn: what
the user asked (the copy session-state keeps until `AskTTL`, capped at 1 KiB per turn in the
primer) and each result, labelled by
who answered, and how a turn that didn't finish ended (failed, stopped or rejected, with the
executor's reason), each fenced so a user's text can't pass for an earlier answer. A turn past
`A2A_ASK_TTL` is left out. When the turns don't all fit 8 KiB, it keeps the opening turn and the
newest turns that fit beside it, and marks where turns in between were dropped. The pod gets it as a
downward-API file from its own annotation, and the worker puts it ahead of the new message,
framed as history rather than instructions. The annotation is readable by anyone who can get
pods in the install namespace, and the copy of the user's text on it isn't cleared at
`A2A_ASK_TTL` the way session-state's is; it goes when the pod is reaped. Earlier results were
already on the same annotation. Moving the primer to a per-pod Secret is tracked separately. Inside
a live pod the shim resumes the harness's own session from turn to turn (`--resume`, Stream above);
the session file goes with the pod, and correctness never depends on it - session files are cache,
the stream is the record. Task-stream retention bounds how far
back rehydration reaches (72h placeholder in the payload spec). I think that's a
feature: a three-day-silent thread restarting with fresh context is better than a bot
that suddenly remembers June. If review disagrees, the fix is a compacted transcript
topic, not longer task retention. A child's answer and failure reason in the primer are scrubbed with the gateway's scrub (`gatewayScrub`) before
their cuts (#9807), as a wake's are.

**Sweep**, as in the demo: a pod in a terminal phase whose task never emitted a final
event gets a terminal event published by the gateway on the task's `…supervisor`
subject, then deleted. This is the
gateway's half of the payload spec's orphaned-task answer - it is the supervisor for
sessions it spawned; the dispatcher's janitor is the other half (settled 8/24). The
state follows the same rule as every other supervisor publish below: `failed` for a
task whose executor died mid-work, `canceled` where the task had already detached and
the gateway is finishing a cancel the requester published. Sweep reaches detached
tasks routinely - a worker that exits or wedges after a `stop` leaves exactly this
shape - so an unconditional `failed` here would report broken for every task a user
stopped, which is the distinction the rule exists to keep. A pod that served several turns
names only its first task in its annotations (the gateway has no `patch` on pods), so Sweep also
reads the conversation's record and closes the task it holds as active when that task ran on this
pod: a pod that dies on turn N closes turn N.

## Requester identity on the bus

The payload spec reserves two envelope fields and this doc names what goes in them.

**`identity` stays empty - permanently, as of 9/9.** It is the link-level field: the
verified identity of the _publisher_, bound to the authenticated NATS connection. A
server-stamped header was ruled out empirically (8/24), and the choice that was left
open here - signed claim vs subject-derived identity - is now settled as
subject-derived. The publisher is the principal the subject implies, because the
subject's writer set is pinned by connect-time grants. There is nothing for a
publisher to write into `identity` that a consumer would be right to read, so the
field is not "unarmed pending a mechanism"; it is empty because the mechanism that
replaced it puts the answer somewhere a publisher cannot reach. The gateway has no
business writing it, and neither does anyone else.

**`authority` is the request-level field, and the gateway populates it.** Who asked,
verified how, in front of whom:

```json
"authority": {
  "requester": {
    "principal": "hmac:9f4c21…",
    "backend": "gchat",
    "subject": "hmac:9f4c21…",
    "verifiedBy": "chat-event-topic-iam"
  },
  "audience": {
    "conversation": "gchat:spaces/AAA/threads/BBB",
    "kind": "group",
    "roster": ["hmac:9f4c21…", "hmac:77d0e2…"],
    "rosterComplete": true
  },
  "grants": {
    "capability": { "key": "root.task-9f3c4b…", "revision": 412 }
  }
}
```

`grants` is `null` on a turn with no task behind it - a status ask, a refusal the gateway
answers itself. On a submission it carries the reference above and nothing else: not the
tier, not the scope. See the payload spec's Authority section for what a consumer may do
with it, which is resolve it, never read it.

**Identifiers in `authority` are pseudonymous (decided 8/24).** Principals, subjects,
and roster entries are HMAC-SHA256 with the install's salt before anything is written to
the bus - the same posture the shipped attribution path applies before writing session
metadata (`docs/designs/audit-logging-user-attribution.md`). The bus holds labelled
content at rest for the whole retention window, so it gets the same treatment as the
session KV. The plaintext join lives in the gateway's local ingress log, and the
gateway resolves plaintext at the boundaries that need it - `openDirect` now, the
lowest-common-denominator grant computation if it is ever built. That one is still
unbuilt (9/9): the authority work landed as the capability envelope, which answers
"may this task do this" per task rather than computing a grant set per principal, so
it does not reach this boundary.

**The salt is `SESSION_KV_SALT`, the one the install already provisions** (settled
8/31). It is generated once into `platform-agent-secrets`, deliberately never
rewritten on upgrade - rotating it re-anonymises every user and breaks correlation
with their own history - and it is what the shipped attribution path already hashes
with. Using it is what makes the "same posture" claim above true rather than
approximate: one human hashes to one value in session metadata and in
`authority.requester.principal`, so the cross-surface audit join resolves. One
presentation caveat rides that sentence: session metadata stores the full 64-hex
digest while the gateway publishes `hmac:` plus the first 32 hex characters, so the
join key is the digest - a prefix match, not string equality. A second
salt would not merely be redundant, it would silently yield nothing on exactly the
join this rule exists to preserve. The requirement that follows: one value per
install, read by every gateway replica from that Secret. Deriving a salt from
another credential - the stage 1 gateway derives from the bus password when none is
configured - is a deviation on two counts, the broken join and a de-anonymization
key handed to whoever holds that credential over an identifier space (chat emails, a
room roster) small enough to enumerate. That derivation is HKDF-SHA-256 over the
password under a fixed info string rather than a digest of it, which is what a
credential is permitted to pass through and nothing more: it leaves both counts
where they are, and HKDF has no work factor, so a hand-set weak password is no
harder to recover from a leaked salt than it was. Changing the derivation at all
re-salts every pseudonym on an install running the fallback - the never-rewritten
property above is a property of the provisioned Secret, not of a value computed from
a credential.

**The rule covers identifiers, not content (stated explicitly 8/31; it was always the
design, never written down).** Task content cannot be pseudonymized without destroying
it - the executor has to read the ask - so the submission message rides the TASKS
stream in the clear for the whole retention window, which is exactly why the deployment
spec calls W a tenancy decision. What the rule forbids is identifiers that carry
content; the payload spec's opaque-token rule is the same rule seen from the other
side. Within that posture, the gateway may hold a bounded copy of the active task's ask
in the session KV - truncated, one revision, deleted with the active-task record at the
terminal event or when the gateway releases the record (Session lifecycle) - for
status rendering. The copy adds one reader and no writer: the gateway is the bucket's only
writer by grant, `kv-compact`'s purge aside, and its only reader but for `kv-compact`, the hourly compact's principal,
which could read every value (its compact asks for headers only) and is also its only purger; `provision`
holds neither (see the deployment spec's `session-state` entry and its note on the one
residual write route). The copy has a shorter horizon than the stream copy it
duplicates. What would breach the posture is content anywhere with a wider audience or
a longer life than the stream already grants it - which makes the horizon a condition
on the copy, not a property of it. The horizon holds only where a terminal event is
guaranteed, so the ends Session lifecycle names as having none are cases where this
justification does not hold on its own, and the `ask` TTL and first-event grace named
there are what carry it.

- `requester.principal` is the pseudonymized identity in _our_ trust domain; the gateway
  resolves it to the RBAC string at the boundary that needs one. `subject` is the sender
  id in the backend's own vocabulary, hashed likewise, kept for audit joins — Discord's
  immutable snowflake; on Google Chat the asserted email, which is also the principal, so
  the two hashes are equal there (as in the example above). `verifiedBy`
  names the mechanism that checked it at ingress.
- `audience` is a snapshot of the room at the moment of the ask (see group chats below).
- `grants` carries the attenuating capability's **reference** - a key in the `cap` bucket
  and the revision the write returned - and never the capability itself. Armed 9/9. It is
  null on any turn with no task behind it, and null on a submission is a refusal, not a
  pass.

How `principal` gets established depends on the backend, and the three are not equal:

- **Google Chat:** the sender email is asserted by Google Chat itself — Google
  authenticated the user's session, and the event reaches us over a Pub/Sub topic only
  Google's Chat service accounts may publish to. The resolved email is the same string
  as the cloud principal and the RBAC subject: one trust domain, nothing to map. This
  is why gchat is the supported production ingress. (Corrected 9/5: an earlier version
  of this bullet said requests carry a Google-signed token. A per-request signed token
  is a property of the HTTPS-endpoint app shape, which we do not ship; on the Pub/Sub
  shape the mechanism is topic IAM, and the impersonation surface is exactly the set of
  identities holding `pubsub.publisher` on the topic. The Google Chat adapter section
  below names it precisely.)
- **Slack:** the immutable `user_id`, admitted by the allowed-users list. A mapping table
  we maintain from our own IdP joins it to an IdP identity when it names the member;
  otherwise the principal is the member id itself, `slack:<user_id>`, as Chat's is the
  email Google asserts. Never `profile.email` - whether that field is IdP-asserted or
  user-editable depends on workspace config we don't control.
- **Discord:** a hand-made test mapping table, mounted as a ConfigMap, from Discord user id to a test principal.
  Test-only, by construction: a Discord identity never maps to a real cloud principal,
  full stop.

**The contract every ingress meets (stated once, 11/18).** Every ingress that takes a turn
from a caller, the chat backends, the console and the doors, meets four conditions before
the turn exists; the trigger ingress (`scheduling-on-profiles.md` §3) is an unattended
source with a rule of its own, not a turn. The three bullets above, the door sections and
each adapter section are instances of this rule:

1. The sender is named by something the backend authenticated, never by the message:
   Google's asserted email arriving over a topic only its Chat service may publish to;
   Slack's immutable `user_id` on the bot's own Socket Mode connection; Discord's snowflake;
   the console's NATS grant; the email Google's tokeninfo answers for the A2A door's
   Google class, and the object id in the Entra token whose signature the door verified for
   its Entra class. A field a sender can type or edit (a display name, a profile email the
   workspace lets the user change, the `author` or `caller` a door request names) is not an
   identity. A backend whose only sender field is one of those is the two doors' bearer
   class, the inject door and the A2A door's static token: the token admits the call, the
   door's own map at a prefixed key is the whole of verification, and its values are fenced
   to `eval:` identities for that reason. Neither is an ingress for people.
2. That subject resolves to exactly one principal by a rule the operator or the install
   admin owns and the agent cannot write: the identity function where the subject already
   is the principal (Google Chat, the A2A door's two signed-in classes); the member id, or the IdP
   identity a mapping table joins it to (Slack); a hand-made test table mounted as a
   ConfigMap (Discord); a map of the door's own at a prefixed key (the bearer class); a
   constant (the console). The rule lives outside the agent's reach: environment or a map
   the operator renders, or an admin-owned Secret or ConfigMap it mounts (the Slack adapter
   section says who writes it); the A2A door's `A2A_DOOR_ALLOWED_USERS` and
   `A2A_DOOR_ENTRA_ALLOWED_USERS` are set by hand today.
3. The gate is applied at ingress, to the subject the backend authenticated, before a task
   is minted or a placeholder posted: an allowlist of subjects (Google Chat, Slack, the A2A
   door's two signed-in classes) or the presence of a map entry (Discord, the bearer class). On
   the chat backends an unlisted sender gets the once-per-sender notice and no turn, and an
   empty list means what the CR's rule says, rendered as an explicit allow-all variable
   beside it (`A2A_GCHAT_ALLOW_ALL_USERS`, `A2A_SLACK_ALLOW_ALL_USERS`) rather than inferred
   at the gateway. An unmapped sender at a bearer door gets the same notice and a refusal on
   every request. Each of the A2A door's signed-in classes has a list of its own with no
   allow-all: empty admits nobody, and the door answers an unlisted account 403 before any turn.
4. The resolution rides the envelope, pseudonymized, for audit: `authority.requester`
   carries `principal` and `subject`, HMAC-hashed under the install salt as the roster is,
   beside the plaintext `backend` and `verifiedBy` names of the ingress and the mechanism
   that checked it. One consumer reads it, the interim exception the authority header in
   `a2a/gateway/authority.go` names: the hermes-bridge scopes personal memory by
   `principal` and turns it off for the shared-credential backends it knows by `backend`
   and `verifiedBy` (`hasSharedPrincipal` in `a2a/hermes-bridge/route.go`), so a new
   backend whose credential is shared names itself there. On the session route, the gateway
   classifies conversational memory and serves pre-turn recall and the `"memory"`
   `sessionToolProvider` directly ([`memory.md`](memory.md)); on an armed inject door, a verified
   `eval:` principal opts in only when `POST /inject` supplies a non-empty `memoryScope`, while
   unscoped inject turns stay `unattributable`. No consumer
   authorizes a cluster
   or GitHub action on it (next paragraph).

"Can I bring my own chat platform" is answered by this list. An adapter supplies the
backend-authenticated subject, the resolution rule and who owns it, the gate the operator
configures for it, and the `verifiedBy` name; the gateway does the rest. A backend that
cannot supply the first can only be a fenced door.

**What advisory means, stated plainly:** the gateway verifies the requester at ingress,
but nothing stops another bus client from publishing an envelope with an invented
`authority` block. **That is still true of `requester` and `audience`, permanently.**
They are the audit trail and consumers MUST NOT authorize on them, ever.

**Corrected 9/9: it did not become decision-grade "when `identity` arms."** `identity`
never arms; see above. And subject-derived publisher identity, which did land for the
task plane on 9/9, is not enough on its own either - it says which principal wrote the
bytes, while `authority` claims which human asked. An executor writing its own
`…events` subject is the legitimate writer of that subject and can still put any
`authority` block it likes in the envelope.

**Armed 9/9, and not by the rule that paragraph predicted.** The answer is not a rule
about who may originate the block - such a rule would have to be enforced by consumers
reading a field, which is the shape being refused. `grants` carries a reference to an
entry in a KV bucket the gateway is the only principal permitted to write, and a consumer
does not read the entry (no broker may read the store at all) or trust the block. It
hands the reference to the verifier, which authenticates the caller from the subject it
arrived on and answers whether a verb is permitted. So an executor is free to write any
`authority` block it likes, and it buys nothing: an invented reference names a key the
gateway never wrote, and a stolen one names a capability whose `delegate` is a different
principal. Both are refused, by the verifier and by the server's own subject permissions
rather than by an honour system.

The payload spec's Authority section states the consumer rule and its four conditions;
the mechanism is `docs/architecture/09-capability-envelope.md`. What survives from 0.3
unchanged: `authority` is populate-by-gateway-only and libraries pass it through
untouched.

## Group chats: who is in the room

Group support is required - teams live in shared channels, and every chat product trains
them to expect the bot there. The full answer (a classifier judging what's appropriate
for a mixed audience, a lowest-common-denominator permissions tool to feed it) comes
later. What the gateway builds now is the substrate those need:

- **Roster.** The adapter tracks membership per conversation from the backend's
  membership API and events. The roster is mapped principals where the mapping exists,
  backend subjects where it doesn't - pseudonymized like every identifier in `authority`.
- **Audience in every envelope.** Each turn's `authority.audience` snapshots the roster
  at ask time. Snapshots, deliberately: when the classifier later asks "who could have
  read this," the answer is in the envelope for that turn, not reconstructed from
  membership history. Rosters cap at 32 entries; past that, `rosterComplete: false` and
  the eventual LCD tool reads membership live instead.
- **A DM-switch primitive.** The adapter interface includes `openDirect(requester)`, so
  a reply can be routed to the asker privately with a notice left in the room. The
  gateway ships the primitive; the classifier that decides to use it comes later. Until
  then everything posts to the room it came from, but for one Microsoft Teams notice, to a
  person who clicks the message action in a chat the bot is not in (`noticeBotNotInChat`).

One property worth stating because it falls out of the session model: a group session's
context is labeled for the room. Everyone in the thread shares the pod, so anything the
harness reads into context is readable by the whole roster - which is exactly as leaky as
the chat window itself, no more. When per-user authority lands, the
lowest-common-denominator grants for a group session compute against the audience, not
just the requester. That is the LCD question, parked with its tool.

## The test backend

The brief: pick whichever backend gets us to test reality fastest with no review cycle,
and keep the other two as adapters. Comparison:

|                | Google Chat                                                    | Slack                                                        | Discord                                   |
| -------------- | -------------------------------------------------------------- | ------------------------------------------------------------ | ----------------------------------------- |
| Standup path   | Cloud project, Chat API config, app published to the workspace | App created in a workspace we admin                          | Bot token, self-owned server, invite link |
| Review cycle   | Workspace admin approval                                       | Workspace admin approval (we don't admin the corp workspace) | None - we own the server                  |
| Ingress shape  | Inbound HTTPS endpoint or Pub/Sub                              | Socket Mode (outbound WS) available                          | Outbound WS only, native                  |
| Identity story | Google-asserted email, IAM-locked topic, same trust domain     | `user_id` + our mapping table                                | Test mapping table only                   |
| Threads / DMs  | Yes / yes                                                      | Yes / yes                                                    | Yes / yes                                 |

**Discord for test reality.** It is the only one of the three with no approval gate of
any kind - we create the server, so there is no admin to wait on - and its bot model is
outbound-websocket-only, which means no inbound endpoint on the dev cluster and no
ingress to secure for a test rig. The identity mapping table is a feature here rather
than a compromise: it keeps a toy backend structurally incapable of asserting a real
principal.

Google Chat stays the supported production ingress, for the trust-domain reason above -
it is the first real adapter, specified in its own section below. ~~Slack follows when a
customer asks, with the mapping table as a hard prerequisite.~~ **Update 9/4:** Slack did
not wait for a customer to ask - it was resequenced against the order stated here and
written ahead of gchat (which followed on 9/5), with the mapping table built as part of
the card rather than left as a later chore. Both adapters now have a section below, and
those sections are the design of record for each.

The adapter interface is what makes the pick cheap: inbound message with verified sender,
conversation and thread identity, roster read, post-to-conversation, `openDirect`. Five
operations, normalized. The console adapter is the third implementation and the smallest;
see its own section. If the Discord adapter leaks Discord-isms through that interface,
that's a bug in the interface, and better to learn it on the throwaway backend.

### The inject backend (added 9/17)

A backend beside Discord, Google Chat, Slack and Teams, and the one with no human on the other end:
an HTTP door into `handleInbound` for a program. It is the next-stack analogue of the door
the eval harness uses today, which posts to the agent's own `/v1/responses` and bypasses chat
entirely - a path identical under both modes, so a run through it says nothing about the stack
`mode: next` renders.

**Why it is a backend rather than a bus client.** The harness could publish a submission
straight to `a2a.tasks.platform.{taskId}.in`, and that proves the bus, the callout, the streams
and the executor. It leaves out the gateway: its routing, its session registry, the relay back,
and the session agent's routing once conversations are session-routed by default. It also needs a bus identity, and the only static
user whose grants fit a requester is the gateway's own - handing a second process the one
credential that may publish on `.in`. Going through the gateway instead means the gateway keeps
that credential, mints the ids and the `authority` block itself, and the harness needs neither a
NATS client nor a principal of its own.

**A side door, not a fourth backend.** A local HTTP door consumes nothing and competes for
nothing, so it sits beside the backends - which is what lets one install run the eval door and
the Chat relay and compare them. What the config refuses is half a Slack pair or no ingress at
all. The door alone also
counts as an ingress, so an eval install with neither a Discord token nor a Chat relay starts its
gateway instead of crash-looping. That last sentence is a decision, not an assumption of this
section: the A2A owner decided it on the eval transport's design doc (`eval-next-transport.md`,
2026-09-17), and the guard's own comment in `config.go` records it the same way. A gateway that
starts on the door alone says so - a warning at start, and `injectOnly` on the door's read route -
because a `mode: next` install whose relay URL failed to render looks exactly the same and must
not be silent about it.

**The three endpoints.**

- `POST /inject` takes a conversation key, an author and the text, and optionally a `profile` and
  its `parameters`, plus an optional `memoryScope` (`^[a-z0-9][a-z0-9_-]{0,47}$`, required
  to opt an `eval:` inject turn into per-user conversational memory and isolate it per invocation
  under a shared eval author). A `profile` addresses the turn to that AgentProfile as a new top task,
  as the console's frame can: the door refuses a name that can't be a subject token, and
  `parameters` without a `profile` (platform takes none), each with a 400. Everything else goes
  down the one profile path every door takes: the profile resolved (a generic one yields to the one
  pinned to the target), its card, tier, parameters and target scope checked, and a refusal posted
  to the conversation. It reaches nothing the same eval identity can't already reach by asking a session to delegate to the profile: the same tier (read) and the same profile checks. Neither path checks the target's allowed-users list for a profile today, since only `platform` renders one (#5947). The body may
  also carry a `replyTo` (added 11/25): the task a relayed report on this conversation was on (the
  transcript entry's `replyTo`, the root the report was kept under), when the turn answers that
  report, as the console frame's `replyTo` does. It goes on the submission as a `replyTo` part, with
  the report kept under that root in this same conversation; a root kept under any other
  conversation attaches nothing, since kept reports are looked up by the posting turn's own key. An
  inject conversation is not thread-keyed, so a turn without `replyTo` carries no kept report. The
  door refuses a `replyTo` that isn't a task id's shape with a 400. The adapter prefixes the key
  with `inject:` and delivers an `InboundMessage`; from there a typed turn is indistinguishable from
  a Discord message - the text is routed the way any text is, the gateway's literal affordances
  included, so a prompt whose first word is `delegate` or `stop` reaches those paths rather than
  the persona. The body may also carry `"intent":"confirm"`, which submits the turn with a change
  requested. The door accepts it only when the gateway has `A2A_INJECT_CONFIRM=true`, which the
  operator renders only under `A2A_INJECT_BACKEND` (eval installs), and refuses it otherwise. A
  confirm skips the stop, feedback and status matchers, so it is not a typed message. Two text
  paths still read it as they read a typed turn: after the session flip, `/session <text>` unwraps
  to `<text>`, and text that opens with `delegate` spawns a session worker. The harness sends none of them as a prompt, and a case whose prompt opens with
  one is the case's defect; a stopped ask's `stop`, sent during or after the opening turn, is the one it
  sends itself. The reply carries the task id, so the caller can await a named task rather
  than guessing which post belongs to its submission, and the gateway's first-event grace, so the
  caller can set its own deadline above the window the gateway already owns.

  A task id in the reply means the submission is on the task's `in` subject, not merely that the
  gateway minted one. `startTask` announces the id, posts the placeholder and writes the record
  before it publishes; if the publish fails it edits the placeholder to say so, releases the
  conversation and returns, and nothing is on any subject. So the door waits for the publish
  (`TaskObserver.TaskAccepted`) before it answers, and a caller is never handed an id whose
  terminal cannot come. Everything else is a refusal, carried as a code the caller branches on
  rather than as prose it would have to match: `unverified-author` (the door's principal map does
  not carry the author, so the gateway dropped the message), `publish-failed`, `no-task` (a steer,
  a status answer, a stop or a refused option click) and `no-answer` (the bound expired with the gateway visibly doing
  nothing, or the door's own retention scrolled past the answer: more tasks than it keeps started
  on the conversation, or the conversation itself was evicted and minted again under the wait). A repeat of the same backend message id is answered with the same refusal, and the
  reply the conversation received is in the same payload. All four are infrastructure to the
  harness: in none of them did an agent see the prompt. The exception is a `no-task` that a
  directive of the harness requests: the `stop` of a stopped ask, and an option click that the
  gateway refuses while a task runs. The harness grades that answer.

  A refusal is read off the end of the turn rather than guessed from the transcript. The gateway
  tells the adapter when an inbound turn finishes and when it drops a message
  (`InboundObserver`), because neither is knowable from what the conversation received: the heal
  posts twice before `startTask` announces, so a door concluding "answered without a task" from
  posts alone can tell its caller nothing started while the turn goes on to mint a task that then
  runs unobserved; and the unverified-sender notice is posted once per sender (never for an
  unaddressed message), so a second
  message from the same author posts nothing at all. The notice's own dedupe stays the gateway's.

- `GET /conversations/{key}` returns what the relay posted, as a sequence a caller pages through
  with `after`, plus `wait` to block for something new and `task` to name the task whose terminal
  the answer should carry. Those three are the whole of "await terminal of task id X". Replies
  come back the way the relay posts them - the placeholder, the rolling progress line's edits,
  the deliverable, the terminal - because what a verifier grades has to be what a customer would
  have read. A post the relay offered with a kube-agents.chat/v1 message (spec-a2a-payloads.md,
  "Chat messages") is preceded by a `chat` entry: that message, already validated, with its whole
  text fallback in `text`, and, when it lays out a chain's final answer, `answerTo`: the chain root's
  task id, the task the caller submitted. It records the layout a chat user would have seen, and is not a post:
  the text posts after it are still the reply. An edit's chat message is not recorded. A `terminal` entry carries `cards` when the chain's turn handed the ask to kanban cards (`HandOffObserver`): the turn's own posts are then its acknowledgement and a card's report, relayed later as a `report` entry, is the answer. The posts are what any conversation gets; the mark is for a caller grading the answer, and an older gateway omits it. With `probe=1` the same read is also the **read route**: a pure read of the
  conversation's session record and of the active task's stream (or, with `task=`, of a named task the record owns, its active one or one of the last fifty it ran; another conversation's task, or one older than that, is not read; the named
  task's stream whether or not the record still holds it as active - the relay clears the active
  task when it posts the terminal, and that is how a harness reads a finished run's trace after
  the release), which mutates nothing - no
  heal, no lock, no post, no publish, no write. It returns the id of the task it was asked about
  (the active one when none was named), with its `submittedAt`, age and `detached` flag when that
  task is the record's active one (a `task=`
  read of a task the record no longer holds as active carries none of the three), the latest executor state the stream shows (none,
  `submitted`, `working`, or a terminal, with `final`), whether `working` was ever on the stream
  (`reachedWorking`, read off the fold's history, because two events can land between a
  caller's reads and the latest state alone would hide the one that says a model ran) and, when
  the stream is terminal, the
  fold of it: whose word the terminal is (`terminalSource`, the executor's for a terminal on the
  task's events subject and the supervisor's for one on its supervisor subject - distinct from
  the gateway's own source, which says it could not publish the task at all), the result
  artifact's text and the terminal's status message; whenever the stream was read, final or
  not, the task's tool-call trace (`activity`, the data parts of the activity artifact in
  arrival order per artifact, which is stream order for an executor that appends to one artifact
  id, present as `[]` when the executor called nothing and absent when no stream was
  read, because the relay never posts that artifact and this is the harness's only view of it, newest 1000 entries when a run has more, with `activityDropped` counting the rest)
  and the progress artifact's latest line (`progress`), whom the chain delegated to (`childAddressees`, each child task's addressee once in the order delegated, the profile its address resolved to or `platform`, from the record: `[]` when nothing was delegated and `null` when the read had no task to look at; the inject door's alone), how many child tasks the chain minted (`childCount`, every delegation counted, so a repeated addressee counts each time: `0` when nothing was delegated and `null` when the read had no task to look at, also the inject door's alone), the install's front door (`route`, `session` or `platform`) and the session pod that ran the read's task (`sessionPod`: its name, `""` when the task ran on none, `null` when the read had no task to look at; a warm-pool pod carries no session-key annotation, so this is how a caller names it, #7653; both the inject door's alone, so no chat surface, the console or the A2A door reports a pod name), and, on a read that asks for it (`usage=chain`), the chain's cost (`childUsage`, the chain's
  child tasks' usage artifacts summed; `usagePartial` when a link's stream could not be read, so
  the sums are short of it; and `usage`, the usage
  artifact's parts summed over the task and, for a delegation chain's root, every wake that
  continued it, apart from the children; each absent when none of its turns published usage;
  each executor publishes a turn's before its terminal, so a read that shows the
  root final carries all of it; and `children`, each child task the chain delegated, in the
  order delegated, as the same reads found its stream: `taskId`, `addressee`, `executorState`,
  `final`, the result artifact's text (`result`), the terminal message's (`reason`), the ask of a
  child paused input-required (`question`), whose word a final child's end is (`terminalSource`: `executor`, from its events subject, which includes an executor that failed on its own account, or `supervisor`, from its supervisor subject, where the gateway or the dispatcher wrote the end, as for an expired lease, a pod that exited without a terminal, or a stop the supervisor completed; read it with `executorState`), and `unread` when its stream could not be read; `[]`
  when nothing was delegated, absent on a read of a task that is not a chain's root; the texts are
  the executor's as published, so what a child returned rather than what the room was shown, and
  are bounded like an entry;
  the inject door's alone, since the A2A door's task reads refuse a child); plus the
  conversation's A2A `contextId`
  from its record (absent when there is no record; the bridge's `api` executor names its Hermes
  session after it, which is how the harness finds the kanban cards a turn filed), the
  conversation's last post, the
  gateway's configured first-event grace, and the armed backend with `injectOnly`. The gateway
  classifies nothing on it; the harness does. It is a pure read because the never-started heal
  is a write under the per-conversation lock inside the keyed queue, and a read that performed
  it would be a second writer racing the next inbound message (the A2A owner's constraint). It
  is a read rather than a message because every message a program could send to the gateway is
  itself a turn - a status phrase falls through to `startTask` and mints a task whose ask is the
  phrase, and a cancel sets `Detached`. The harness asks for it on every poll, which is where the
  task's lifecycle comes from, and reads six outcomes off it: a terminal posted, grade normally;
  an active task with no executor event and an age past the grace, infrastructure (no executor
  took it, whether or not the gateway has since released the conversation on some turn - the
  harness keys every case and repetition to a fresh conversation, so release timing does not
  matter); `submitted` only for the whole budget, infrastructure (the bridge queued it behind its
  concurrency cap and never ran it); a state past `submitted` that is never `working` for the
  whole budget (`input-required`, say), infrastructure (an executor took it and did not run it);
  `working` at the budget, a graded timeout; and an active
  record whose stream already folds to a terminal, which is the relay's lost record write (the
  relay acks a terminal once it has rendered it, whether or not the record write after it
  succeeded, because the posts are out and a redelivery would make them again, and on a key
  never reused no heal arrives) - graded like a finished run from the fold's result text when the
  terminal is the executor's, infrastructure when it is the supervisor's (an executor that died
  or never ran), and never cancelled. The budget is the harness's own
  (`AGENT_INJECT_TIMEOUT`, 1800 s by default), floored at the grace plus a margin and refused
  below it before anything is started, not the grace itself: the grace stays the gateway's
  nobody-took-it detector, and a presubmit that runs more units in parallel than the bridge has
  slots would otherwise grade every queued unit as a timeout.
- `POST /conversations/{key}/cancel` stops the conversation's running task. An explicit route
  rather than the `stop` text the chat path matches: a program should not reach a control path
  through a phrase list the gateway is free to change, and an ask that happens to be the word
  "stop" is indistinguishable from an intent. It lands on the bus as the same `kind: cancel`
  envelope the text route publishes. The body may name the task (`taskId`, the id the POST
  answered with); named, the cancel is published whether or not the record still holds the task
  as active, from the task's history entry (its addressee, correlation id and capability),
  and refused for a task the conversation never held. The harness sends it after a read has
  classified the task,
  never before, and in every outcome that leaves an active task - `working` at the budget (a
  graded timeout), queued for the whole budget, never taken by any executor, and a read that
  could not classify - always naming the task. The classification is the read's and never the
  cancel's answer; the cancel bounds a stray run. It has to be named because for a task nobody
  took the cancel turn itself runs the never-started heal first, which releases the record
  while the submission is still on the in subject, and the bridge's durable consumer delivers
  from the start of the stream, so a bridge that binds later within retention would run the
  stale prompt. The bridge honours that cancel before it spawns: its worker replays the task's
  `in` subject and answers a cancel it finds there with `canceled-before-start` and no spawn,
  the terminal a task still queued behind the cap gets too; a cancel that lands after that read
  kills the run inside the kill grace with a `canceled-by-request` terminal. That look-ahead is
  the bridge's work, not the door's
  ([`a2a/docs/hermes-bridge.md`](../../a2a/docs/hermes-bridge.md), "Lifecycle, steering, cancel").
- `POST /conversations/{key}/plant-report` puts a report on the conversation the way the
  `chat.notify` route posts a scheduled report or a card's report into a thread, with no task or
  agent behind it, so an eval can send a human turn under a report the answering session never
  produced (the bench's `[bench:reply-under-planted-report]`, and `[bench:reply-in-planted-thread]`, which sends
  `durable` and `source`). The body is `{"text": ...}`, held
  to a `pushedReport` part's cap. The door appends one relayed entry marked `report` and `kept`,
  keeps the text, in a cache of its own apart from the notify route's kept reports so a plant can never evict a real conversation's, under a root it mints (`planted-<hex>`, a task id's shape that names no task),
  and answers `{"conversation", "root", "messageId"}`; a turn whose `replyTo` names that root
  carries the report as its `pushedReport` part, as a turn under a card's report does. The body
  may also carry `"alertRun": true`, which plants the report as the post of an alert route's run:
  the part of a turn or a click under that root then names the incident source `a2a-alert`
  (`incidentSource`, `spec-a2a-payloads.md`), and the answer has `"alertRun": true` too. The
  gateway sets that one word, and a plant that is not durable (below) takes no source from the
  body. Only the value `true` sets the
  mark: each other value reads as no mark, as an absent key does, so the route refuses no body
  that it took before. The door reads the key with no regard to letter case, as it reads each key
  of a body. A door from before the mark drops the key and answers without it. The key
  check is the other routes', so only an `inject:` conversation can be planted on. The route
  answers 404 unless the gateway handed the door its report keeper, which `realMain` does
  beside the inject notify route, for an armed door alone. No other door or route can produce
  a planted report.
- A plant may be durable: `"durable": true` (only the value `true` sets it) also stores the
  report in the session-state bucket, through `Registry.PutReport`, so an eval reaches a chat
  thread's stored-report path, where the next turn that opens in the thread carries the thread's
  stored row (on the session route, every such turn). It goes only to the door's thread form,
  `inject:thread/<id>`: the one inject key that reads as a thread (`lib.ThreadKeyedConversation`)
  and has a stored address (`lib.ReportThreadAddress`), which is `(key, key)`, so its chat id
  keeps the `inject:` prefix that no chat backend's chat id has. Every other inject key is one
  conversation, as before. The row is written by `inject-plant`, with the plant's source: the
  alert runs' for `"alertRun": true`, else the optional `"source"`, which must be one an `apply`
  acts on (`lib.IncidentApplySources`) and is refused beside `alertRun`. The write the door calls
  refuses a row whose chat id or conversation lacks the `inject:` prefix, whatever the door
  checked first. The door answers 400 for any other conversation or source, 404 when the
  gateway's keeper stores no plants, 409 when the thread's row belongs to another writer, and 500
  when the store is missing or the write fails; a refused durable plant keeps nothing; the answer has `"durable": true` and the `"source"`, and a
  door from before the option answers without them, having stored nothing. A turn naming the
  durable plant's root carries it from the plant cache with the same source. The row outlives a
  restart and is pruned as any report row is.

The body of `POST /inject` may also carry `clicked`: the `messageId` of a report that the plant
route planted on the same conversation. The door then delivers the turn as a click on that
report: with the click mark, with `clicked` as the id of the clicked message, with the root of
that planted report as the turn's `replyTo`, and with the text as it came. The door reads the
root from its own record of its plants. The record is in memory, it ends with the door's copy of
the conversation, and the door does not rebuild it after a restart of the gateway. From there the
gateway treats the turn as it treats a click of a chat adapter ("Proactive posts"). The door
refuses each of these with a 400 and its reason, before the turn reaches the gateway. The limits
of the other fields answer first, as before: a text past the door's bound keeps its 413.

- A `clicked` that names no report that the plant route planted on this conversation: an id that
  the door does not hold, a message of another conversation, a post of a turn, and a post of the
  notify route. The door keeps its record with its copy of the conversation. So it also refuses
  a click on a plant after a restart of the gateway, and after it evicts the conversation. A
  retry of a click after a restart is refused in the same way: this refusal comes before the
  dedupe on the message id.
- A `clicked` that is not well formed: the bounds of `messageId` apply.
- `clicked` with `replyTo`, with `intent`, or with `profile` or `parameters`.
- `clicked` with a text that is not a fixed option reply (`apply` or `apply Option <letter>`).

A plant can be clicked more than one time. The door does not refuse a click on a plant that the
plant route no longer keeps. On the platform route its turn carries no report; on the session
route the gateway opens no turn for it, as for an option click in a chat thread with no kept
report, and says so in the conversation ("Proactive posts"). A turn without `clicked` carries no
click mark and names no clicked message. [`inject-door-click.md`](inject-door-click.md) has the design.

All five adapter operations are implemented rather than a subset the session manager has to
special-case. The session key is `inject:<key>`, `Kind` is `dm`, `Roster` is the requester alone
with `complete: true` - a synthetic conversation has one participant and no membership API to be
incomplete about - and `openDirect` returns that same conversation, because there is no second
surface to switch to. The harness keys every case and repetition to a fresh conversation,
`inject:<run>/<case>/<rep>` with a run id minted fresh per invocation and never pinned from the
environment (a pinned id would have the dedupe below answer a rerun with a previous invocation's
task and its terminal), and sends the same
`<run>/<case>/<rep>` as the backend message id, so the gateway's `ingress` log joins it to the
`correlationId` and the audit chain reaches the eval record, which stores the three beside the
task id. The door also dedupes an accepted POST on that id, bounded like the Google Chat adapter's
redelivery set: a retry of a POST whose connection dropped carries the same body and id - by then
`startTask` has written the active task, so an undeduped retry would be routed as a steer on it -
and is answered with the task the first POST started, starting nothing, including a retry that
arrives while the first turn is still in flight. Past the door's memory, as across a gateway
handover, the retry is matched through a submission key on the session record: a hash over the
conversation, the id, the intent, the profile and the text (#7456). The id is unique per invocation, so a rerun is
never mistaken for a retry, and each status turn of the harness's delegation wait carries its own,
`<run>/<case>/<rep>/status-<n>`, so the dedupe does not fold it into the opening task.

The gateway tells the adapter a task's ends through an optional `TaskObserver` interface that
Discord and Google Chat do not implement: a human reads the chat, so the rendered message is their
whole interface, while a program must not have to parse `✅ **completed**` to know a task is
over. (The Slack adapter implements it for one reason of its own, given in its section: a task
starting or ending in a thread is what its session-thread cache keys on. The Teams adapter
implements it for its typing indicator, in its section.) The
start and the accept are separate calls because the id and the submission are different facts,
as the refusal above turns on. The terminal says who declared it, which is the difference between
an executor that failed, a task that never reached the bus, the supervisor's word about an
executor that died, and one the never-started heal released past `A2A_FIRST_EVENT_GRACE` - four
states that look alike to a caller and mean the agent's fault, an outage, a dead executor, and an
install with no executor. It also carries the executor's reason verbatim - the
terminal status message the bridge and the worker adapter write as `reason: <token>[ - detail]` -
because a failed terminal is not always the persona's failure: the harness reads the token and
classifies the executors' own reasons (`bridge-shutdown`, `bridge-queue-overflow`,
`bus-publish-failed`, `spawn-failed`, `bridge-died-without-terminal-event`, `hermes-rate-limited`,
`hermes-provider-error`, `hermes-api-unreachable`, `hermes-api-refused`, `session-busy`, `internal-panic`, `worker-evicted`, `bus-subscribe-failed`), a `rejected` terminal and a `canceled-before-start` as infrastructure (except a `canceled-before-start` that follows the harness's own stop for a session chain, which the stop hook grades),
and grades the persona's (`hermes-exited-nonzero`, `deadline-exceeded`, `hermes-api-failed`,
`hermes-api-unreadable`, `hermes-api-read-failed`, `hermes-api-oversize`, `hermes-cli-oversize`, `hermes-unstructured-reasoning`) and any reason it does not
know; a `canceled` after the harness's own cancel is the graded timeout. An eval install's bridge
runs at least the harness's parallelism (`EVAL_TASK_PARALLELISM`) in workers - the operator
renders the bridge, so the setting is the operator's `A2A_BRIDGE_CONCURRENCY`, or
`BRIDGE_CONCURRENCY` on a bridge sidecar the install declares itself - because the bridge publishes `submitted` when it queues a task behind
its cap and `working` only when it spawns, and a unit queued for the whole budget is
infrastructure, not a graded answer.

**Identity.** An injected author is resolved through the door's **own** principal map, at a
prefixed key, and the value must be an eval identity. Three refusals follow from that, and
together they are what keeps a door that takes its author from a request body structurally
incapable of asserting a real principal - the property the Discord mapping table has and the
reason this section calls that table a feature:

- the lookup is `inject:<author>` in a map of the door's own, so an entry written for a real
  backend's sender is unreachable from here;
- a value outside the eval namespace is refused rather than honoured, so a mistake in the map is
  a lockout and never a privilege;
- an unmapped author is dropped with the notice the Discord path gives - logged, told once, no
  task. Nothing is defaulted.

`verifiedBy` is `inject-bearer`, its own value and deliberately nothing a real backend stamps:
the map decides _which_ principal an author id stands for, and what admitted the caller is the
door's token rather than Discord's authenticated websocket or Chat's IAM-locked topic. A consumer
that treated the three alike is what this value exists to stop. For eval-only conversational memory,
an armed inject door opts a verified `eval:` principal in only with a non-empty `memoryScope`.

**Posture: a dev and eval door.** Five things confine it.

1. **Every request carries a bearer token.** The operator renders it into a Secret beside the
   door and the gateway refuses to arm the door without one; there is no unauthenticated mode.
   This is the control, not a second layer over the bind and the fence below: those govern
   pod-network traffic, and the eval runner arrives through `kubectl port-forward`, which the
   kubelet serves from inside the pod's network namespace and is exempt from both. Without the
   token the population that can drive the platform persona -
   with the install's cluster and GitHub credentials, past the allowed-users gate - would be
   everyone holding `pods/portforward` in the namespace rather than the holders of the key the
   door stands in for.
2. **It is off unless armed**, by an operator-level environment variable rather than a CRD
   field. A CRD field would put "render the door that maps a body-supplied principal" in the API
   a cluster's owner edits, and the operator would be obliged to honour it. Whether an install is
   an eval install is a property of who deployed the operator - the same shape as the A2A image
   overrides. **The adapter renders only under that flag and never in a chart or install path a
   customer reaches**, and that is a property tests check rather than a comment to trust: the
   operator's own render tests assert that with the flag unset the rendered object set carries
   no inject Service, no inject env on the gateway, no inject NetworkPolicy and no token Secret,
   and the conformance suite (`tests/conformance/test_A_authority.py`) asserts that every render
   site consults the flag, that the flag is an operator environment variable and not a CRD
   field, and that the door's principal lookup cannot reach a cloud identity.
3. **It listens on the gateway pod's loopback**, `127.0.0.1:8099`, not every interface. A pod
   dialling the inject port is refused before any policy is consulted; the port-forward still
   reaches it because the kubelet dials from inside the pod's network namespace. This is the
   posture the agent's dashboard already has, and it is what keeps every other pod from
   reaching a listener it would otherwise only need a token to use.
4. **Its Service is a ClusterIP.** Not a NodePort, not a LoadBalancer, and it routes nothing:
   it exists so that `kubectl port-forward svc/<cr>-a2a-inject` resolves to the pod and the
   port. Under the gateway's election only the Lease holder serves the door, and a standby
   answers 503 naming the holder, so clients forward to `pod/<holder>` instead
   (`hack/gateway-port-forward.sh`, [`gateway-replicas.md`](gateway-replicas.md)).
5. **While it is armed, a NetworkPolicy fences the gateway pod against every pod on the cluster
   network**: two ingress rules, which admit the managed-Prometheus collector's namespace and the
   operator's pods to the metrics-only port and nothing to the door (see "Metrics" below). The gateway's own fence, which renders on every next gateway whether or not a door is armed, admits the same, so this copy is the door's record of the intent rather than the pod's only fence. It is a second control over the edge the bind already
   closes, kept so that a reader of the rendered objects sees the intent and so that a later
   change to the bind address does not open the pod network by itself. Neither it nor the bind
   governs the port-forward, which the kubelet serves from inside the pod's network namespace;
   a `hostNetwork` pod on the gateway's node is in the node's namespace, not the pod's, so the
   loopback bind is not reachable from it either. The token is what any caller that does reach
   the listener still has to hold.

**What it also settles.** The gateway refuses to start without a backend. It used to be
rendered regardless, so any install with neither a Discord token nor a Chat relay carried a
gateway Deployment that crash-looped forever and nothing could rollout-gate on. The operator
now asks first: a `mode: next` install with no chat backend - no `discord-bot` Secret in the
namespace, no door armed and neither `spec.integration.googleChat` nor `spec.integration.slack`
enabled - gets no gateway Deployment at all, its `Ready` counts the rest
of the stack (NATS, the auth callout, the provisioning Job's first completion, the sandbox, the
broker, today's gateway), and an `A2AGateway` condition (`status: False`, `Reason: NoChatBackend`) names what
would render it. A gateway that already exists when its last backend goes is not deleted,
because deleting it would take every session pod that hangs off its UID, and it is not left at
one replica either, because that replica exits on `no chat backend` and crash-loops. The
operator applies it at zero replicas, keeping the object and its UID, and its own NetworkPolicy
(see "Metrics" below), and writes the same `A2AGateway` condition; `Ready` does not wait on it. So the backend question is asked on every
pass: the door flags, Chat and Slack answer it without a read, and an install whose only backend is a
Secret pays one uncached read per pass. When a backend comes back, the next pass applies one
replica on the same Deployment, and the condition stays, as `WaitingForReplica`, until that
replica is ready. The dark state shares the reconcile's 30 s requeue, so a Secret, which is
not watched, is seen within one requeue; a door flag comes back with the operator restart that
changing it causes, and Chat or Slack with the CR edit. An eval install with this door armed has an ingress
the guard accepts, by the decision recorded above, and the render counts the door as a backend
for the same reason. An install that enables Google Chat or Slack has a backend
by that fact alone: the render asks the CR before it reads any Secret. It renders every
backend the CR enables, Chat, Slack and the armed Teams backend together when more than one
is, and the `discord-bot` reference only when the CR enables none, so a `discord-bot` Secret left in the namespace does not
start a third backend beside a Chat or Slack gateway. The Slack refs are rendered on the
gateway as required references, whatever the CR's own copy says, because the gateway refuses
half a pair at boot: a missing Secret or key holds the pod at container creation, named in its
events, instead of starting a pod that exits. Disabling Google Chat or Slack on an install whose
gateway has no other backend takes the same path as removing the Secret from under a Discord
gateway, or turning off the door an eval gateway started on: the existing gateway goes to zero
replicas with the condition, its session pods stay, and enabling Chat or Slack again, creating a
`discord-bot` Secret or arming a door brings it back on the same object. The gateway's
secret-env digest is stamped only on a pass that renders it with a backend, never on the zero
apply, so a dark gateway whose Secret is gone costs no read of it.

_Update 2026-10-22: superseded, every `mode: next` install runs a console-only gateway. The gateway
starts on the console door alone (`A2A_CONSOLE_DOOR=true`, which the operator renders on every next
gateway) when no chat backend is configured, so the operator no longer withholds it or scales it to
zero, and a backend taken away leaves the same gateway running on the console. `NoChatBackend` is no
longer written; an install upgraded from an operator that wrote it has its zero-replica gateway
scaled back to one, and the condition stays, as `WaitingForReplica`, until that replica is ready.
Where that operator never created the gateway, the condition clears on the first pass and Ready
waits on the new gateway.
The paragraphs above are the history._

## Who may press Stop (added 11/9)

The backends with a Stop button are these: Slack's native Stop on an Agent Session's Working… line (the
Slack adapter section), the Stop button the Google Chat adapter draws under a task's line (the
Google Chat adapter section, "The Stop button") and the one the Teams adapter draws on the line's
card ("The Teams adapter"). The rule is the same on each. Only a requester
the conversation's record holds may press it: a task's requester or steer author, or a session
author. Anyone else's press cancels nothing, and the gateway logs it; what the presser sees is
below (added 11/11) (`mayStop` in `stopgate.go`, which holds the set of gated backends, `stopGatedBackends`). The
presser is the message's author as the record stores a requester (`requesterSubject`: a Slack
member id, a lowercased Google Chat email or a lowercased Teams sender id, pseudonymized under the install salt), so a Chat
press compares against the record the same way a Chat ask was written to it. The gate reads the
presser of a live task's button. A press on a task that is not the running one cancels nothing
whoever presses it, so it is answered before the gate is read (`chatStopStale`), and anyone may
heal a dead line to "this task has ended". A typed `stop` is not the button and keeps its rule on
every backend: anyone the gateway answers in the conversation. So does a program's cancel through
the A2A door: its backend is not a gated one, and it carries no click.

What the refused presser sees differs by backend (added 11/11). On Slack nothing is posted: the
Working… line and its native Stop are Slack's own and settle on their own, so a refused press is a
quiet one. On Google Chat the button is the adapter's drawing and stays until the gateway edits
the line, and the click arrives by Pub/Sub with no synchronous answer, so a silent refusal is a
frozen control the presser cannot tell from an edit that has not landed yet; a presser who meant to
stop the work taps again or has already typed `stop`. So the gateway tells the presser alone, in the
thread, by a post only they see (`privateMessageViewer`, the note card's mechanism, through the
adapter's `PostPrivate`, the optional `PrivatePoster` extension the mux and the side door forward to
the owning backend): `Only the person who asked can press Stop here. If it must stop, type stop.` (`refusedPressNotice` in `stopgate.go`). It notifies nobody else, so it stays inside "Speak
up only when it matters". It posts only when the click's event named the presser as a user
(`users/<id>`, carried as `InboundMessage.Viewer`; a post with no viewer would be public), and never
in a direct message, where there is no other member to refuse (`tellsRefusedPresser`). It is for a
listed member the gate refuses: a presser the allowlist drops never reaches the gate and is told
nothing, as before ("Unverified senders", in the Slack adapter section, which holds for every
backend). A private thread reply Chat refuses is posted once more at the space's top level, still
private, as the note card is; a second refusal, or any other failure, is logged and nothing more,
since the typed `stop` the line names still works.

On Teams the button is the adapter's drawing too, and a press arrives through the queue with no
synchronous answer, so a silent refusal would read as a slow control there as well. Teams has no
post only one member sees, so the refusal is said on the running task's line
(`tellRefusedOnLine` in `chat_stop_press.go`), whichever line was pressed: the line reads `✋` and
`refusedPressNotice`, its button kept, until the relay next updates the line. The relay skips an
update that renders what it last wrote, so the refusal clears that memory (`relayState.lastLine`)
and the next update lands even when its text is unchanged; a task that reports nothing more keeps
the notice until it ends. It is visible to the conversation and names nobody. It is never written
in a direct message, and not over a queued task's busy notice, which the relay holds until the
task starts.

A record that cannot tell who asked gates nobody: nothing ran, a requester was cleared past
`AskTTL`, a steer or session author was dropped past its cap, or the history is at its cap
(`cannotTellWhoAsked`). Refusing there would lock out the very requester whose copy was dropped.

## The Google Chat adapter (added 9/5)

The first real adapter, and the production ingress. What makes it that is the identity
property above: the sender email Google Chat asserts is the same string as the cloud
principal and the RBAC subject, so there is no mapping table and no impersonation
surface in one. Same string, not same enforcement yet: the email rides the authority block,
and `authority.requester` is advisory — permanently so, as far as the envelope is
concerned. The signed-claim-vs-subject-derived question this paragraph used to leave open
was answered on 9/9, and the answer is subject-derived identity (Verified identity, in
`spec-a2a-payloads.md`): a property of the subject a message arrived on, which says
nothing about a chat sender. Making the requester enforceable is the capability
envelope's job rather than `identity`'s. Nothing authorizes on the email today, and when
that lands this adapter is already carrying the string it needs. What the adapter costs is inheriting the existing Chat
integration's operational surface, and this section records how it sits on it.

**Ingress topology: the existing app registration, topic and subscription, consumed
through the credential proxy by whichever brain the mode names.** A Chat app configuration is
per-GCP-project, so "take Chat events directly" means a second project — not an
adapter-PR dependency. Two consumers on one subscription split deliveries randomly, so one consumer
holds it at a time (below), and the subscription is pulled by the A2A
`GoogleChatRelay` instance in the credential proxy (routes
`/v1/chat/a2a/events`, `/v1/chat/a2a/events/ack`, `/v1/chat/a2a/events/nack`), enabled
only when `A2A_GOOGLE_CHAT_SUBSCRIPTION_NAME` is set alongside the project id. The
gateway pod stays cloud-credential-free: it authenticates to the proxy the way the
legacy chat caller does — a projected ServiceAccount token verified by TokenReview —
but with its OWN audience — the one the operator renders as
`CREDENTIAL_PROXY_A2A_CHAT_AUDIENCE` on the proxy, `kubeagents-credential-proxy-a2a-chat` —
conferring
the `a2a-chat` role, because the legacy chat caller is the LLM-driven Hermes pod and a
shared role would let a prompt-injected agent pull and ack the A2A gateway's events,
silently consuming user asks. The event routes demand `a2a-chat`; `/v1/chat/api`
admits both chat roles, since posting rides one shared app credential either way. The
one Chat credential in the deployment stays in the broker, where the relay moved it, and the passthrough
keeps the destructive-method denylist and the error-scrubbing in force for the new
path without new code.

**Two wire shapes, one decoder.** A Chat app publishes one of two event layouts to its
topic, and which one is a property of how the app was registered, not of the message (with
one exception measured live: an app that sends messages in the add-on layout sent a button
click in the legacy one, so the click decoder reads both).
The Chat-API registration sends `{"type":"MESSAGE","space":…,"message":…}` — the layout
`tests/e2e/gchat_agent_test.py` forges. An app configured through the Google Workspace
add-on surface sends the add-on event object: `{"commonEventObject":…,"chat":{"user":…,
"eventTime":…,"messagePayload":{"space":…,"message":…}}}`, with no top-level type at
all — the interaction kind is which `chat.*` payload key is present
(`messagePayload`, `addedToSpacePayload`, `removedFromSpacePayload`, `buttonClickedPayload`,
`appCommandPayload`, `widgetUpdatedPayload`). Measured 2026-09-09: every event from the
app in `bnaylor-kagents-dev` arrived in the add-on layout, and a decoder that read only
the legacy one acked all of them away. The adapter decodes both into one normalized
event, and every event that is not a turn is acked WITH a log line naming why
(`gchat event is not a turn`): an adapter that acks silently is indistinguishable from
one that receives nothing, which is how the second layout went unnoticed until live
traffic. The captured payloads live in `a2a/gateway/testdata/gchat/` — email, display name,
user id, space id, avatar, domain and the one-time redirect token replaced, every other
byte as published — and the tests run against them.

Ingress is at-most-once, by decision rather than accident: the adapter acks each
pulled event before handing it to the session manager. Acking after a durable publish
would be at-least-once, but the redelivery dedupe is in-memory, so a redelivery
racing a slow publish across a restart becomes a DUPLICATE task — a worse failure
than a lost ask, which a user retries by typing again. It also matches the other
backends' ingress semantics closely enough: the Discord websocket redelivers nothing,
and Slack's Socket Mode, which does redeliver unacked envelopes, carries its own
in-adapter dedupe ring for exactly that (the Slack section below).

**One consumer.** A topic fans out to every subscription and two consumers on one
subscription split its deliveries, so exactly one brain consumes an install's Chat: the operator
arms the A2A relay instance on the subscription, gives the gateway the adapter's env and token,
and renders neither the Hermes platform nor its relay env (until 2026-11-14 `spec.mode` chose
between that and the Hermes `google_chat` platform pulling the subscription through the broker's
legacy relay instance, which is what the flips below refer to). One subscription rather than a
second one for the A2A path, because the unacked backlog then follows the live consumer
across a flip in either direction, where a second subscription would hold up to seven days
of stale asks for the legacy consumer to drain on a rollback. The per-install choice of a
different pairing is the mode switch's per-component override, sketched and not built; the
predicate the operator consults (`a2aChatArmed`) is where it would be read. With the Hermes
platform off, the agent's proactive posts (alerts, cron findings, audit reports) go to the
gateway instead, over the chat.notify route below. And the handover is not instantaneous: the pass
that flips a Chat install to `next` turns the Hermes consumer off while the gateway may still
be held (the callout gate, a provisioning Job, an image pull), so until the gateway is up
nobody consumes the subscription - messages wait in it rather than being lost, and the CR
reads `Provisioning` naming the gateway, which is the signal. In the other direction, a
message Hermes pulled and had not acked before its pod rolled is redelivered to the A2A
relay after the subscription's ack deadline; if Hermes replied before acking, that one
message is answered by both brains, once.

**`verifiedBy: "chat-event-topic-iam"`, and what was actually verified.** The gateway
verified that the event arrived through the credential proxy from a subscription on the
topic whose only permitted publishers are Google's Chat service accounts
(`chat-api-push@system.gserviceaccount.com` and the gsuiteaddons service identity, per
`terraform/modules/chat-pubsub`), and that Google Chat asserted `sender.email` after
authenticating the user's Google session. It did NOT verify a per-request signature —
none exists on the Pub/Sub shape. The impersonation surface is the set of identities
holding `pubsub.publisher` on the topic; the e2e suite exercises the agent by forging
events onto it, deliberately. That surface is a project-IAM boundary, which is the same
trust domain as the principal itself — but it is a boundary, not a proof, and the name
says so.

**Identity plumbing: the email is the id.** `InboundMessage.AuthorID` is the
Google-asserted sender email — the same string the shipped attribution path already
uses as the user id on Google Chat (`docs/designs/gchat-session-metadata-data-flow.md`),
so the cross-surface audit join (session metadata ↔ `authority.requester.principal`)
holds by construction. Resolution to a principal is the identity function, gated by an
allowlist rather than a mapping table: the operator-pinned allowed-users set the legacy
path already enforces, carried as environment (`A2A_GCHAT_ALLOWED_USERS`, or
`A2A_GCHAT_ALLOW_ALL_USERS` stated explicitly), because environment is what the agent
cannot rewrite. An unlisted sender is dropped with a visible once-per-sender notice in
the conversation, not silently. Messages whose sender is not `HUMAN` or carries no
email are dropped at the adapter. `argumentText` is read as Chat computes it: in a
space it is the text with the app mention stripped, so a bare mention that quotes no
message is an empty ask and drops, and one that quotes a message is a turn about that
message ("The Google Chat sibling: a quoted message", below); in a DM (measured) it equals
`text` with nothing stripped and no mention annotation — a typed `@app` there is plain text
to Chat, and is delivered verbatim.

**Conversation keys.** `gchat:spaces/AAA/threads/BBB` for a message in a threaded
space — the canonical example above. In a DM space every message a user sends keys the
thread Chat attached to it, `gchat:dm/spaces/AAA/threads/BBB`, top-level or reply, and is answered in that thread. A reply
typed in the thread continues it, and two top-level asks are two conversations: the DM rule of
[the Slack adapter](#the-slack-adapter-added-94). Chat attaches a thread to every DM message,
the one it auto-created for a top-level message included, so the thread name cannot tell a
top-level ask from a reply; Chat's `message.threadReply` flag does (true only for a reply in a
thread, per the Chat API `Message` resource; measured: the captured in-thread DM reply carries
it and the top-level DMs omit it). The adapter reads it to mark a top-level ask
`InboundMessage.TopLevel`, and it decides nothing about the key. The Hermes Google Chat adapter
that `today` runs keeps its main-flow and side-thread rule, inferred from a persisted per-thread
inbound count (`cron-report-relay.md`, "The first reply into a report's thread"), so the two
modes differ on every top-level DM. The design is
[`gchat-dm-thread-per-ask.md`](gchat-dm-thread-per-ask.md). A record minted under the
thread-less key `gchat:dm/spaces/AAA` still parses and posts top-level, and `openDirect`
returns that key, so an unsolicited post to a DM lands top-level. A space whose threading state does not support replies (`UNTHREADED_MESSAGES`), or a
`GROUP_CHAT`, binds the whole space as one conversation, `gchat:space/spaces/AAA`;
anything that is not positively a DM is read as a group, since a space misread as a DM
would bind every thread in it to one session — the honest reading of "a space is
not a session, a conversation in it is" on a surface where the space is the only
conversation there is.

**Roster.** `spaces.members.list` through the API passthrough, first page, complete
only when the page says so — same one-page posture as Discord threads. Measured
2026-09-09: under the app credential the membership resource carries `users/{id}`,
`displayName` and `type` and NO email, so nothing in the response joins a member to the
principal the requester was verified as. The bridge is the event itself, which carries
both `sender.name` (`users/{id}`) and `sender.email`: the adapter remembers the pair
for every sender it has seen and substitutes the email at roster time, so a member who
has spoken hashes to the same pseudonym as the requester and the audience snapshot
holds one entry per human. A member who has never spoken stays `users/{id}`, hashed as
a backend subject — the roster rules above, where no mapping exists. The requester is
always present in the snapshot regardless.

**Display split.** The existing integration's `default` versus `debug` mode
(`GoogleChatSpec.Mode`) is honoured by the relay: under `default` the rolling line
carries state transitions but never the turn-by-turn narration, with no-op edits
deduplicated; under `debug` the full rolling line runs. Carried as
`A2A_CHAT_DISPLAY_MODE`; the operator feeds it from the same CR field, rendering `default` when
the field is unset; the gateway's own unset resolves to `debug` (the historical rendering, so
Discord installs are unchanged), and the render is what makes the two agree. The
split is the legacy field honoured in the new relay, not a new knob.

**openDirect.** `spaces.findDirectMessage` by user resource name, falling back to
`spaces.setup` when no DM space exists yet. The email alias in `users/{…}` is accepted
only under a user credential; the app credential the relay holds answers it 403
(measured), and `spaces.setup` under the app credential needs `chat.app.spaces.create`
plus admin approval, so the fallback is refused too. The adapter therefore resolves an
email to the immutable `users/{id}` it learned from that person's own event, which
`findDirectMessage` does accept; a person who has never spoken cannot be opened. Ships
as the primitive, unused, like the other backends.

**Proactive posts: the chat.notify route.** A message the agent raises with nobody asking
(an alert, a cron finding, an audit report) has no conversation to answer, and
the Hermes platform that used to post it is off. So the agent asks the gateway, which holds
the Chat credential, to post it. The agent container runs `a2a notify`, which publishes a
core NATS request on `chat.notify.gchat` carrying `{"text", "thread"?, "wait_ms"?, "conversation"?, "context_id"?, "blocks"?, "chat"?, "update"?, "reply_to"?, "report"?}` (on Slack's subject, below, `chat.notify.slack`) with its reply subject
under `chat.notify.reply.agent.`; the gateway posts the text into the home space
(`googleChat.homeChannel`, carried as `A2A_GCHAT_HOME_CHANNEL`, else the learned space), as a new thread or as a reply
on a thread of that space, and answers with `message_id` (the field `hermes send --json`
prints), `thread_id`, the thread it landed in, and `chat_id`, the space it posted into
(the one its thread record keeps; on a home post alone), or an `error` naming why nothing was
posted. A home request on a gateway that has no home channel is refused that way and kept
(`a2a/gateway/notify_refused.go`): the text goes into the session-state bucket under the
gateway's `refused.<backend>.` keys, at most fifty per backend, each pruned past thirty days
at the next refusal, with a meta entry counting the refusals since the last digest and their
last five subjects. When a home channel arrives, the gateway posts one digest into it (the
count, the span, the last subjects, how many of those texts it still holds) and takes what it
named off the count; the texts stay until pruned. The arrival is seen where the home channel is
read: at a start that has one (the CR's, or the projected file's), or at the first
home request that finds the projected file naming one (with the learn armed). The
requester's answer is the same refusal, worded to say the post is kept and carrying `kept`;
the relay records its own undelivered line as before, and the alert path records the alert as
kept. The operator names every armed route in `A2A_NOTIFY_CONVERSATIONS` and every armed route
with a home channel set on the CR in `A2A_NOTIFY_PLATFORM`; the agent adds a platform whose
projected file names a learned channel, and sends home posts to every armed route when no platform has a home, each
keeping them for its digest (below; `routed_platforms()`).
Each backend keeps its own refused posts under its own key. The `HomeChannelUnset` condition
names every armed platform without a home channel, and says where its posts go meanwhile. The gateway writes nothing to the
home-channel record, and the operator does not yet read the count. The answer goes out once the first part has landed; a long text is chunked, and
the rest follows into the same thread. A request the gateway took and did not answer in
time may still post, so `a2a notify` exits with its own status then, and the alert path
treats that as sent rather than sending again. `wait_ms` is how long the requester waits:
a request that fails or is refused after it has nobody to tell and is already recorded as
possibly posted, so the gateway logs it as lost, at error, with its first line. When the
route is not there (no gateway subscribed, or the bus unreachable), or the gateway refuses
with `retry` (it is stopping, or couldn't read the conversation's record in time), `a2a notify`
exits with a third status, nothing posted; the alert path, which has one shot, waits through about
half a minute of those before giving up. A home post the gateway refused and kept answers
with `kept` beside the error, and `a2a notify` exits with a fourth status for it: the
senders that re-send on failure (the drift-backlog digest, the data-volume warning) take
it as handled, so the keep holds one copy, and the alert path records the alert as kept
rather than lost. The agent-side callers
(`agents/platform/scripts/chat_notify.py`) switch on `routed_platforms()` (`A2A_NOTIFY_PLATFORM`, plus Slack or Chat when its projected file names a channel, else every armed route) and send to every
other platform through `hermes send` as before (a day on with no conversation to take onboarding's
first report, that report is a ledger issue on GitHub, and a home line on each routed platform links it the same way).
`A2A_NOTIFY_PLATFORM` holds a comma-separated list of platform names, and a single name is a list of one;
these are the agent's platform names (`google_chat`, `slack`, `teams`), not the gateway's backend names its boot log prints (`gchat`, `slack`, `teams`). A platform's route is armed for `google_chat` exactly when `a2aChatArmed` holds and `homeChannel` is a space
name or unset (`a2aGchatNotifyArmed`), for `slack` by the Slack rule below, and for `teams` when the
backend is armed and `homeChannel` is a Teams conversation id or unset (`a2aTeamsNotifyArmed`, "The Teams adapter"). The operator
renders in `A2A_NOTIFY_PLATFORM` every armed platform whose home channel the CR sets, a space name
or a channel id, Chat first (`a2aNotifyHomePlatforms`), and renders no variable when none is. It
reads CR fields only, so a learn replaces no pod. `routed_platforms()` adds Slack or Chat to that
list when the gateway holds the platform and its projected file (`slack_home`, `gchat_home`) names a
learned channel. A learned home never outranks a configured one: the platforms the operator listed
come first, then the learned ones, Chat before Slack in each group. With no platform left with a home, it takes every
armed route, and each gateway backend keeps the refused posts for its digest. The rule reads only
the two variables and the two files, so a cron child or the terminal tool, which Hermes strips of `*_HOME_CHANNEL`,
computes the same answer as the session server. The alert picks the first platform of that answer,
so it stays on a configured home when the other platform's is only learned. The kanban patch's copy applies the same rule. The kanban notifier's report back to a gateway
conversation (below), and onboarding's first report into the conversation the user first wrote in,
are armed by their own variable, `A2A_NOTIFY_CONVERSATIONS`, a comma-separated list of the
platforms the gateway serves (read by `chat_notify.gateway_platforms()` on the agent side and by the kanban patches' own copies), which names every armed route, home channel or not (`a2aNotifyPlatforms`); on Chat
the gateway arms the route with `homeChannel` unset (the route then
serves conversation requests only), a space name, or, for Teams, a conversation id; the Slack and Teams renders are below. The Hermes kanban notifier, which posts a card's events into the thread the card
subscribes to and wakes its creator when a card blocks or fails, reaches the same route
through a send-only stand-in adapter that exists only inside the notifier
(`deploy/docker/patches/kanban_chat_notify.py`); nothing else in the Hermes gateway treats
the platform as connected. Only the subscription's thread is forwarded: a thread of the home
space goes as `--thread`, under the home-space rule (a thread of another space is refused), and a
gateway conversation key (below) goes as `--conversation` with `--context`. A subscription with
no thread is not delivered. A fanned-out child card's answer folds into its parent's on this
path (`fold_fanout`): each child inherits the thread's subscription, and the parent completes
only after its children with the synthesis, so the child's `completed` is held while the parent
works and until the parent's own answer has been delivered on that thread, then dropped with its
cursor moved past it, and posted after all if the parent ends blocked, its subscription is gone,
or the hold passes two hours (then led "Interim result from <card title> …"). One that arrives after
the parent's answer has posted opens with "Late result from <card title>:". On Slack with
`KAGE_SLACK_UX` on, and on Google Chat, where the gateway lays the plan out, a
child whose parent still works is not held: its `completed` delivers, and
`kanban_progress_lines` settles its plan row and posts nothing, as it did before the gateway held the platform. Its other events (blocked, gave up, progress) post as before. A route probe (an empty notify, which an armed gateway refuses at once) tells the
notifier when the route is unavailable (the gateway restarting), and it holds deliveries
unclaimed then; only a send that meets the outage before the next probe spends one unit of
the subscription's failure budget. Once, when routed delivery first goes live on an install,
events that are already more than six hours old are advanced past without posting: they are
the backlog nothing could deliver before.

A request may name a conversation instead of the home channel: `conversation` (the gateway's
session-record key, such as `gchat:spaces/A/threads/B`, or `slack:C1/1712.0001`) and `context_id`, on the backend's
subject. This
is how a kanban card filed in a gateway conversation reports back to it. The hermes-bridge's
`api` executor records, before each turn, the conversation its Hermes session answers: the
platform, the conversation key from the task's `authority.audience.conversation`, and the
task's `contextId`, stored in the pod's session-kv (`PUT /v1/sessions/{id}/route`, loopback
only, accepted for `a2a-*` sessions alone). `kanban_event_routing` swaps that route in for the
`api_server` origin when the turn files a card, following Hermes's compression lineage
(`parent_session_id`, parent ended `compression`) when the session has since been renamed. The
kanban notifier then sends the card's report with `--conversation` and `--context`. The gateway
posts it, through its own adapter and into the conversation's thread, only when it holds a
session record for that key carrying that context id: a conversation the agent is working in.
The bound is the set of live records rather than a secret: the agent principal, the one sender,
can read every live conversation's context id (its Hermes sessions are named for them), so the
check refuses a conversation with no record, a made-up key and a stale route, not a post into
another conversation the agent holds a session for. No record, another
context, or a record that doesn't decode gets one refusal whatever the reason. A record that
couldn't be read in time (the bucket unreachable, the lookup's 5s) is refused with `retry`, which
the CLI reports as the route not there, so a card's subscription isn't charged for it; a malformed request (a key on another backend, a thread and a conversation
together, a conversation with no context id) is refused by name. Nothing is posted in either
case. The subjects and grants are the same as for a home post; a route the
bridge cannot record is said at the end of the turn's answer, since the card's report will not
arrive.

Slack has the same route on its own subject, `chat.notify.slack`. Home posts are armed when the
gateway holds Slack (`a2aSlackArmed`) and `slack.homeChannel`, carried as
`A2A_SLACK_HOME_CHANNEL`, is a channel id (`C...`, or `G...` for a private channel), or unset.
`A2A_NOTIFY_PLATFORM` names `slack` when `homeChannel` is a channel id. The agent sends home posts
there then, and when the projected file names an admitted learned channel. With neither, it sends
them there only when no platform has a home channel (the gateway keeps what it refuses until a
channel is set or learned). Conversation posts are armed whenever the gateway holds
Slack, `homeChannel` set or not, and `A2A_NOTIFY_CONVERSATIONS` then names `slack`
(`a2aSlackNotifyArmed`); a `homeChannel` that is set but is not a channel id turns the whole
route off, as on Chat. With every backend armed `A2A_NOTIFY_CONVERSATIONS` reads
`google_chat,slack,teams`, and `A2A_NOTIFY_PLATFORM` names the ones with a home channel on the CR; the
agent adds a learned Slack channel or Chat space, and sends home posts to every armed route when none has one.

**The home-channel record.** The operator owns a ConfigMap
`<agent>-home-channel` with no data, applied beside the gateway Role and torn down with the stack.
The gateway Role reaches that one name with `get` and `patch`. `spec.integration.slack.homeChannelPolicy`
(`auto`, also absent, or `manual`) is rendered to the gateway as `A2A_SLACK_HOME_POLICY`, with the
record's name as `A2A_HOME_CHANNEL_RECORD`, the gateway's own image as `A2A_SELF_IMAGE` and the switch
that arms the gateway's learn, `A2A_HOME_CHANNEL_LEARN=true`, whenever Slack is on the gateway
(Google Chat has the same contract with its own policy and keys: "The Google Chat half" below). The
operator reads the record once per reconcile and projects the home channel it stands behind, "the CR,
else the admitted record", into a second ConfigMap it owns, `<agent>-chat-home`, one key per backend
(`slack_home`, `gchat_home`) always present, mounted as a read-only directory (Optional, no subPath, out of every pod-template hash)
in the agent pod at `/etc/kube-agents/chat-home` and in the gateway pod at `/etc/a2a/chat-home`; the
kubelet refreshes the file in place within about a minute, so a learned channel reaches both pods with
no pod replaced and no copy to drift, and the `HomeChannelUnset` condition comes from the same read.
The agent's env carries the CR field only, as any CR edit does. The operator admits a recorded channel
only under policy `auto`, when the value is a channel id of at most 32 runes and no `slack.refused`
stands beside it; a hand edit of the record carries the trust of the CR field, and the gateway checks a
file-sourced home before each post (below), never the CR field. The projection joins the stack's teardown list, and a hand edit of it is
rewritten on the next pass. The gateway's half (`a2a/gateway/home_channel.go`, the learner both
backends share, and `a2a/gateway/slack_home_channel.go`, Slack's candidate, check and line) sits behind that
switch, `A2A_HOME_CHANNEL_LEARN=true`. The gateway keeps no copy of the home
channel. It reads one file per backend, `/etc/a2a/chat-home/slack_home` for Slack: the projection of the home channel the
operator admits (the CR field, else the record), which the operator change that admits the record
mounts as a directory in the gateway pod; the notify route reads that file once per request, in
`validate`, and the request posts
into the channel it read, so a projection that changes while a report posts does not split the report
across two channels; a value that is not a channel id reads as empty until the operator rewrites it,
and a directory that is not mounted (an operator older than the projection) reads as absent: no home
and no learn. The CR's own value, `A2A_SLACK_HOME_CHANNEL`, wins when set and is not checked. A home
the file named is checked once per post job, on the worker, with `conversations.info` (5 s): a channel
Slack refuses now (shared, archived, the app not a member, not a channel) is written to `slack.refused`
beside the record while the record still names it, the post is answered "home channel refused" with
the word and goes nowhere, and the operator empties the projection; a check that cannot be made posts
as before and logs once. A post Slack still refuses (`channel_not_found`, `is_archived`,
`not_in_channel`) is logged with where the value came from. With the switch set, the policy `auto` and `homeChannel`
empty, a verified, top-level channel mention that is not a command is a candidate only while the file
names no home, or while the home it names is one Slack now refuses (checked once per such mention
outside it): its channel is checked with `conversations.info` (a channel id, not shared through
Slack Connect, not archived, the app a member) and written once (`slack`, `slack.setBy`,
`slack.setAt`, `writer`; `slack.refused` cleared), and one line in the learning thread names the
channel; the gateway's own home posts follow within one kubelet sync, about a minute, during which a
home post is refused as having no home. A candidate the check refuses is written to `slack.refused`
as one of the words the operator matches, `shared`, `archived`, `not-member` or `malformed` (the
post-time check also writes `direct-message` for a hand-edited group DM id, which the operator
matches too and an operator older than that word renders as a reason it does not know),
while the record names no channel and does not name that reason already (a write that fails is tried
again at the next refusal; while a channel is recorded, a refusal beside it is the post-time check's
or an older gateway's, and a learn that adopts or replaces the channel clears it) and the next
mention may learn; a record another writer filled first, or the record of a learn the file has not
caught up with, is adopted after the same check with no line posted, or replaced when that check
refuses it; a group direct message is refused without a call and a direct message is never a
candidate. The second writer is the Home tab's channel picker (`a2a/gateway/slack_home_pick.go`): a
`conversations_select` on the admitted Home view, deduped on the member and `action_ts`, admitted by
`homeAdmitted` after the other-workspace check and a `users.info` guest check (a guest account of the
workspace never moves it, listed or not, and a lookup that fails refuses), checked as a mention is, then one merge patch under the
read `resourceVersion`, retried once when a 409 came from a writer of a sibling key (`moveHome`; a 409
that moved the home names the winner); the member's view shows the
move over the projected file for at most two minutes, one line in the new channel names who moved it
and one in the old says it moved. The hand-reachable state, `kubectl set env` of the switch on the gateway Deployment, learns
nothing without the operator's projection. `patch` on the object is the RBAC bound; data-only merge
patches with the read `resourceVersion` as the precondition are the gateway's contract.

**The Google Chat half.** Chat learns its home space the same way, in the same record and the same
projection, under its own names, so a gateway that holds both backends keeps two homes:
`spec.integration.googleChat.homeChannelPolicy` (`auto`, also absent, or `manual`), rendered as
`A2A_GCHAT_HOME_POLICY`; the record keys `gchat`, `gchat.setBy`, `gchat.setAt` and `gchat.refused`
(`writer` is shared and names the image that wrote last); and the projected file `gchat_home`. The
operator renders the record name, the image and the switch whenever Chat is on the gateway, mounts the
projection in both pods then, and admits a recorded space only under policy `auto`, when the value is
a space name (`spaces/<id>`) of at most 64 runes and no `gchat.refused` stands beside it. The
switch is the one Slack reads: a gateway whose operator renders it without a `gchat_home` file finds
the file absent, and an absent file learns nothing. The shared learner is the Slack flow above with
the backend's keys; what is Chat's own (`a2a/gateway/gchat_home_channel.go`) is this. The candidate is
a verified, typed message that is not a command, outside a direct message, that Chat does not mark
`threadReply`: Chat delivers a space message to the app only when it mentions the app, so every such
message is addressed, and in a space without threading every message is top-level. A direct message
is never a candidate and a group chat (`GROUP_CHAT`) is refused without a call. The home is the
space, never a thread of it. The check is `spaces.get` through the relay, under the app's own
credentials: a 403 or 404 is `not-member`, a direct message or group chat is `direct-message`, a
space that admits people outside the organization (`externalUserAllowed`) is `shared`, as a Slack
Connect channel is, and a value that is not a space name is `malformed`; Chat has no `archived`. The
same check runs once per home post the file named, and writes `gchat.refused` beside the record. The
one line is posted in the learning thread and says in plain words that an administrator can move it,
with no field path or kind name; Chat has no Home tab, so there is no picker, and a move is a CR edit or an edit of the
record. `HomeChannelUnset` carries Chat's sentence with Slack's manual and refused suffixes and its own learn and malformed ones, which speak of a space. A sender's
record entry is the `users/<id>` resource name, not the email.

A conversation request carries no `blocks`; its layout is the `chat` field instead ("Chat messages" under the Slack adapter). A Slack `thread` is `<channel>/<ts>`, admitted only when the channel is the home channel
and posted on the `ts`, or a bare `ts`, which names no channel, so the gateway checks it only for
shape and posts it into the home channel: a `ts` from elsewhere can only ever thread (or fail to
thread) there. The kanban notifier sends the qualified form, with the card's own channel, so a
card filed under `today` in a DM or another channel and delivered after the switch to `next` is
refused rather than reported into home; a Slack subscription with no channel is not sent. Slack
lays out a home-channel request's `chat` message as it lays out a conversation's (the fleet
audit's report card, `a2a notify --chat-file`): one that breaks a rule, or that Slack refuses,
is dropped and its `text` posted. The `mark` is not read on a home post (it is drawn on an ask's
plan, which a home thread has none of); the `update` key is kept per home thread as it is per
conversation, in the same table and under the same bounds (16 keys a thread, 1,024 threads and
conversations together, the least recently used forgotten first): a later request with the key on
that thread edits the message, laid out or as text; one that finds no message there (another
thread's, one forgotten, one lost to a restart) or a message that can no longer be edited posts
anew; and a laid-out edit that fails otherwise is retried once and then left as it was, as a
conversation's is ("Chat messages" below). A keyed message is one message, so its text is posted or
edited as text only when it fits one chunk; a keyed request whose text is longer and whose layout
does not land is posted in chunks and unkeyed, as before. A keyed request with no thread starts one
and binds its key to it, which is how the event watcher's alert, posted under `alert-<session>`, is
edited into its triage. Google Chat lays a home-channel `chat` message out and edits it
the same way ("Chat messages on Google Chat"). Slack also takes Block Kit: a request may carry `blocks`, a JSON array posted as one message with
`text` as its notification and fallback (`a2a notify --blocks-file`). A backend without blocks, Chat today, refuses such a request
rather than dropping them, and Slack's own refusal (`invalid_blocks`) comes back as the
`error`, so the caller falls back to text. Blocks cannot be escaped the way text is, so the
gateway refuses any block that carries a mention (`<!channel>`, `<!here>`, `<!subteam^…>`,
`<@U…>`, a bare `@here`, `@channel` or `@everyone`, which a mrkdwn text object may parse into one, or a rich_text `broadcast`, `user` or `usergroup` element), and the caller posts the
escaped text instead. The gateway answers clicks only on the choice buttons, rating controls
and, on Google Chat, the Stop button it draws itself (the Slack adapter section, and "Chat messages on Google Chat"), so a button on such a card would be clicked into
nothing, or, as a rating block, rate under a task id the sender chose: the gateway refuses any
interactive block or element in raw blocks (an `actions` or `input` block, a button, a select, a
date or time picker, a text input, a `context_actions` block and its `feedback_buttons` and
`icon_button` elements). The blocks are decoded into slack-go's types and sent again,
so a block type it does not know travels as written and a field it does not model may not. A
home channel that is not a channel id leaves the route unarmed; the gateway logs
"chat.notify route not armed" at start.

The console has a route of its own, `chat.notify.console` (added 10/22), so a kanban card filed
from a console turn reports back into its conversation. It serves conversation requests only:
the console has no home channel, so a home post is refused. It runs whenever the gateway runs,
as the console does, with no variable arming it. Each request is one frame on
`chat.console.<token>.out` with `"kind": "notify"`, a minted `messageId` (`n-<boot>-<n>`), and
the whole `text`, not chunked; a `chat` message's text is its fallback, and the console renders
text. An `update` key edits the frame it posted, as it edits a chat message elsewhere. A
request may carry `reply_to`, the gateway task whose turn filed the card (`a2a notify
--reply-to`), which the frame passes on as `replyTo` so a console client can join the post to
its turn, and the report mark (`report`, below), which the frame carries as `report: true` on
the card's report alone, so the console page offers a reply under that post and echoes its
`replyTo` as the `replyTo` of the reply ("Transport" below; the MCP server does not read the mark
yet and labels every gathered frame a card's report); a progress note or plan line names its task on
the frame without the mark, since no report is kept under it to reply to. A `reply_to` that is
not a task id's shape is dropped and the report still posted.
The task reaches the card this way. The hermes-bridge records it on a console conversation's
route (`task_id`). `kanban_event_routing` snapshots it into the card's subscription when the
card is filed, as `console:<token>#<taskId>` (`#` cannot occur in a console token, which is one
DNS-1123 label). The kanban notifier splits it back off as `--reply-to`. Hermes has no console
platform, and its notifier reads a subscription's platform through its own `Platform` enum, so
the notify patch registers one in Hermes's platform registry. That registration is kanban-era
and goes when kanban does.

The eval harness's inject door has a route of its own too, `chat.notify.inject` (added 11/24),
on an eval install only. It is the console route's code path on the door's own subject and
conversation prefix (`inject:`): conversation requests only, each request one entry on the
inject conversation's transcript (a `post`, or an `edit` naming the post an `update` key made),
carrying the whole text, `replyTo` (the chain's root, as on a console frame) and `report: true`
on a card's report, so the harness reads a relayed report back through the door's read route; a
report is kept for the reply under it exactly as a console report is. A gateway post that continues
the message posted just before it, a chunk after the first of one long message the relay split,
carries `continues: true` on its `post` entry (#9076), so a reader joins a message's chunks as one
and keeps separate messages on separate lines. The gateway subscribes
only with the inject door armed (`A2A_INJECT_LISTEN` and its token, which the operator renders
only under `A2A_INJECT_BACKEND`), and the operator grants the subject (the agent's publish, the
gateway's subscribe, APP's export and TRUSTED's import, each beside the console's) only under the
same flag. On any other install nothing subscribes to the subject and no principal may publish
it, so a card on an inject conversation is refused by the bus, which the kanban notifier counts
as a failed send like any refused notify. The agent side reaches it as platform `inject`
(`lib.NotifyPlatformInject`, `a2a notify --platform inject`) and the conversation prefix
`inject:` in the kanban notifier and the session-kv route store, all armed by one switch: under
`A2A_INJECT_BACKEND` the operator names `inject`, last, in `A2A_NOTIFY_CONVERSATIONS` (never in
`A2A_NOTIFY_PLATFORM`). With it named, the hermes-bridge, which inherits the variable, records an
inject conversation's route with the turn's task (`InjectRouteFromEnv`); the kanban notify patch
registers an `inject` platform with Hermes as it registers the console's; `kanban_event_routing`
addresses the card to `inject:<key>#<task>` (always suffixed, the task possibly empty, and split
on the last `#`, since an inject key may contain one); and the notifier sends it with
`--reply-to`, so the gateway keeps the report by root. The agent's home-post fallback to every
armed route leaves `inject` out (`CONVERSATION_ONLY_PLATFORMS` in `chat_notify.py` and
`kanban_chat_notify.py`): the route serves conversations only. Without the variable naming it,
none of this happens.

The gateway keeps each report the route posts into a conversation for the reply under it: a post
the kanban notifier marks as a card's report (`report`, `a2a notify --report`, set by
`kanban_progress_lines._with_answer` on the settled card's report post alone, never on a progress
note, heartbeat, queued or plan line; a completed card's report whose posted text passes
`kanban_notifier.actionable_report` also carries `a2a notify --source kanban-triage`, sent by
`kanban_chat_notify.ChatNotifyAdapter.send` and by no other caller. The notifier stores a
`kanban-triage` row from the same card's result (`kanban_notifier.store_incident_report`) when the
subscription has a threaded address and the write succeeds. The two can differ at the edges, an
option past the clip limit or a failed store, and either difference leaves an `apply` under the
report refused or acting on the report the person read), and a scheduled run's report the gateway posted into the home channel itself (`postHomeReport`), kept under the thread it landed in; a console post also names the task it reports on (`reply_to`). The notifier
puts `reply_to` on every post into a console thread, and a console card's rolling lines are
unkeyed posts of their own (the stand-in cannot edit), so `reply_to` and `update` alone cannot tell
a report from a note; the mark can. A console conversation holds many chains, so its reports are
kept under the root of the task each reported on; a marked post into a chat thread (a thread-keyed
conversation, `lib.ThreadKeyedConversation`: a Slack, Google Chat or Teams thread key, the prefixes
`lib.threadKeyedPrefixes` lists, which a backend whose keys are threads joins; never a whole space or
a thread-less DM) names no task and is kept under the key alone. Per conversation key its last eight
reports in order (`pushedReportsPerConversation`), each with the text (cut to 64 KiB,
`lib.PushedReportTextCap`, with a note), for a console report the root of the task it reported on, for the post of an alert route's run the incident source of that run (`a2a-alert`, `lib.IncidentSourceAlert`), for a triage run's thread delivery under `a2a-triage` that source when the gateway keeps its row too (a completed triage trigger's run whose report offers options; any other is kept with none), and for a card's report the source its request names when that source is on `lib.CardReportSources` (`kanban-triage`, `lib.IncidentSourceKanbanTriage`; any other value, or a source on a request that is not a card's report, is kept as no source and the post goes out as it would with none; each other report has none), over at most 1024
conversations (`pushedReportsConversationsMax`) and 32 MiB of text in all
(`pushedReportsBytesMax`); past either bound the conversation least recently posted a report to is
forgotten whole from memory (its stored row still serves it, below), so the cache holds at most 32 MiB or one conversation (the per-conversation bounds
alone would allow 1024 × 8 × 64 KiB). A human turn, on any route, that names a task (the console
frame's `replyTo`, or the inject door's, read as its chain's root) carries the newest report kept on that root, as often
as a turn names it; a human turn that opens a task in a chat thread names no task and carries the
newest report kept for the thread's key, and once that turn's submission is on the bus the gateway
forgets the reports the turn read (one kept during the publish stays for the next turn); a click on
a choice button that opens a task in a chat thread is the exception: it names the message it was
made on, and carries the report kept as that message (each thread report is kept with the id of its
post) and no other, so that the letter of a fixed option reply (`spec-a2a-payloads.md`,
"Chat messages") is read against the report of the clicked message; once the click's
submission is on the bus the gateway forgets that report and the
older ones, and a newer one stays; with no report kept as that message (an alert's triage, which the route does not
keep; a report a turn already took; a restart) the click carries none, the thread's kept reports
stay for the next typed turn, and the bridge's own lookup reads the report stored for the thread,
which for an alert's thread is the alert's triage, the one its option buttons are on; that lookup is
the platform route's, and a session pod has none, so where the click's turn would run on a session
pod (a thread that `/session` moved to the session route, an install whose default route is
`session`, or a record from before the default route changed, which the turn would move there) a
click whose reply is a fixed option reply, with no report kept as its message, opens no turn: the
gateway answers
`⚠️ not started: this button does not work in this thread; say what to apply in your own words`,
queues nothing, takes no session slot, and the clicked message keeps its buttons; the route keeps
no triage of an alert, so on the session route a click on an alert's option is expected to get this
answer, and one whose report is kept as its message opens its turn;
it comes ahead of the running-task refusal and of the session cap's decision, both below, and the
retry of a click from the session cap's line whose report is gone when its turn comes is refused
on its queued notice, with the same words
(`🚦 not started — this button does not work in this thread; say what to apply in your own words`),
so the thread gets no second line; a click whose
reply is a fixed option reply is never a follow-up: with a task running in the
conversation, or a turn of it waiting at the session cap, the gateway refuses the click with
`⚠️ not started: a task is still running here; click the option again once it has finished`, runs
no turn and queues nothing, and the adapter hears that the click does not go on (`VerifiedObserver`,
whose word on such a click the gateway holds back until the route is decided), so the clicked
message keeps its buttons; the word comes after the session cap's decision, so a click whose
turn the cap refuses (the wait for the cap check ran out, the count of the session workers
failed, or the line is full) also hears that it does not go on, while a click whose turn takes a
place in the cap's line hears that it goes on when it is queued, and its message stays rewritten
if the line later gives the turn up; the retry of such a click that finds a task running is
refused on its queued notice, which names the reply to type
(``🚦 not started — a task is still running here; reply `apply Option B` once it has finished``),
since its buttons are gone; a click on a stopped task whose terminal event has not
arrived (a detached task) is not refused for that task and opens its own turn, unless the session
route refuses it for its report, as above; a message
steered into the thread's running task empties the thread's kept reports once the steer is on the
bus (the session at work there answers it; a report kept since that task opened is not carried
either), so the next opening turn there is not under a report it was not about (the executor's
session keeps what that turn was shown, and the next turn is as likely to be about the next report,
or the alert the thread hangs under, as about this one; the bridge's own lookup serves it, as it did
before); a turn naming none anywhere else carries nothing. A thread on its own session pod is the exception: every opening typed turn there carries the thread's newest report within 14 days, neither a turn nor a steer forgets it, and the pod frames a report it was already shown only once; a click there carries the report kept as its message and forgets nothing; with none kept, a click on an incident option opens no turn there, as above, and any other click carries none, as on the platform route. The gateway reads its memory alone for the report of a click in a chat thread on either route: a stored report is never the report that a click carries. A stored report names the message of its post, and the gateway reads that name for one check alone, the check of a click on a choice that carries the `newestOnly` mark (`chatmsg.Choice.NewestOnly`: the mark of a card held to its thread's newest report, which the gateway alone sets, and which the Slack and Google Chat adapters read back from the clicked button). A click with the mark whose reply is a fixed option reply opens its turn only when the clicked message is the post of the thread's newest report. The gateway reads its memory first: the report kept as the clicked message is the newest when no report was kept for the thread after it. The check goes by the thread's stored address, as the row does, so a report kept under another conversation key of the same thread counts too (a Google Chat thread of a home that is a DM space is kept under the space form of its key and clicked under the DM form); the report that the turn of the click carries is still read under the click's own key. With no report kept as the clicked message it reads the thread's stored row: a row that names the clicked message makes the click the newest report's, and a row that names another message makes it an older one's. One case overrules a row that names the clicked message: this gateway process kept a report for the thread that was posted after the row (a report whose row write failed). The gateway notes the posting time of the newest report that it kept for each thread, no forget drops that note, and a row posted before that time makes the click an older one's; a restart loses the note. With a newer report in the thread the gateway answers `⚠️ not started: the card you clicked is from an earlier report and a newer report is in this thread; use the buttons of the newest report, or say what to apply in your own words`; with no report to tie the click to (none kept as the clicked message, and no stored row within 14 days, a row that names no message, a failed read, or a gateway with no bucket) it answers `⚠️ not started: the card you clicked can no longer be acted on; say what to apply in your own words`. Either way no turn runs, nothing is queued, no session slot is taken, and the adapter hears that the click does not go on, so the message of a direct click keeps its buttons. This check comes ahead of the two refusals of an option click above, on either route. The retry of such a click from the session cap's line is refused with the same words in the two forms of a retry's refusal: on its queued notice, behind `🚦 **not started** — `, and, when the edit of the notice fails, in a post behind `🚦 not started: `; the message of that click lost its buttons when the click took its place in the line. A click that passes the check, and each click with no mark, follows the rules above unchanged. A click through the inject door names a root: the door sets the root of the clicked planted report as the turn's `replyTo`, and the turn carries the report kept on that root ("The inject backend"). The turn's submission gets it as a
`pushedReport` part (`spec-a2a-payloads.md`), which the hermes-bridge frames ahead of the words on
the platform route, the install's default, and the a2a-worker frames the same way on the session
route (`lib.FrameReport`). Memory is the first read; each report is also
stored in the gateway's `session-state` bucket under `report.<sha256 of chat id and thread id>`
(`lib.ReportRecord`, at the addresses `lib.ReportAddresses` gives, which are the hermes-bridge's
incident addresses): a thread's newest report at the thread's address, a console report at
`(key, key#root)`. The row holds the incident source that the report was kept with
(`incident_source`, beside `source`, which names the writer of the row), and the part of a turn
carries it (`incidentSource`, `spec-a2a-payloads.md`), also for a report read back from the bucket; a card's report's source is stored as `card_source` and goes out as `cardSource`, which a gateway or a reader from before the field ignores, so it reads the report with no source. A gateway from before `a2a notify --source` drops the request's `source` (the request decodes with `encoding/json`, which ignores a key it does not know) and an older notifier sends none: either way the card's report is kept and relayed with no source. A read memory has nothing for falls back to the bucket, so a reply after a restart
or a failover still carries its report, and the first opening turn in a thread after one carries the
thread's newest report once (memory's note of what it forgot does not survive the process). Writes
are fenced by the gateway term as session records are, and each writer (the relay, the inject door's
`inject-plant`) replaces only its own rows; the
active gateway prunes rows past 14 days (session-kv's incident retention) and the oldest past
4096 rows or 32 MiB. A report the inject door's plant route planted stays in its own in-memory cache
and is never stored, unless the plant asked to be durable: that one is also stored, but only at its
`inject:thread/<id>` address, under the writer `inject-plant` (the plant route). A bucket error leaves
the turn on memory alone, but for the check of a click with the `newestOnly` mark, which a failed
read refuses (above), and a reply memory and the bucket miss falls back to the executor's own
lookup (`a2a/docs/hermes-bridge.md`).

A notify is not a task. It mints no capability, starts no executor, opens no session and
carries no `authority` block; the requester rules above do not apply, because nobody
requested it. What bounds it is where it may land and who may send it. Where: the home space,
or a conversation the gateway holds a session record for carrying the request's context id; a
thread of another space, or a conversation without that record and context, is refused before
any post (on Slack, a home post lands in the home channel only, which the gateway sets on every
post). Who: the agent principal alone publishes `chat.notify.gchat`, `chat.notify.slack`,
`chat.notify.teams` and `chat.notify.console` (and, on an eval install, `chat.notify.inject`), and reads
`chat.notify.reply.agent.>`; the gateway alone reads those subjects and publishes the reply. The answer does not go to the agent's `_INBOX` for the reason the verifier's does not:
the agent reads its JetStream replies there, and a gateway able to publish into it could
forge them; a request whose reply subject is outside the namespace is dropped unanswered.
The agent could already post the same text to the same channel or conversation through
`hermes send` under `today`, so the route moves the post to the process holding the credential rather than adding
a reach. A reply a human types in a notify's thread arrives at the gateway as an ordinary
message from that human, through the usual ingress checks, and starts a conversation of its
own: nothing binds it to the investigation that raised the alert. (On Slack the bot rooted
a notify thread, so a reply there is a turn with or without a mention; see "Which messages
become turns" below and #3246.)

**Chat messages on Google Chat (added 10/29).** The adapter renders a `kube-agents.chat/v1`
message (spec-a2a-payloads.md, "Chat messages") as a Chat text message with accessory
buttons, in the spec's fixed order: the headline in bold with the note after it, the detail,
the rows as a bulleted list (the severity as inline code, the detail after the text on its line, a
row's own list marker shed),
the after lines, the fold open under its title in bold with its table as a monospace block,
and the buttons as one accessory button list, choices before links, the primary one filled. A
plain field the schema caps but does not hold to one line (a table cell, a column name, a plan
item's title, a fold's title) is flattened onto the line it is drawn on.
In a progress message the plan takes the rows' place, one line per item led by a status
glyph with its steps under it; a running or failed item's last step is left out when its
title holds that note whole, since the steps are in the open here and not behind a task
card's arrow, and a step the title clipped stays. It is text and not a card because Chat's card text has no
monospace and no code, which a table or a command in an answer needs, while a text message
carries every form the schema uses and accessory widgets draw the same buttons under it
with app authentication. Every markdown field goes through the adapter's text translation,
so a mention or a `<url|text>` in one is defanged as in any post; a plain field in the text
takes the defang alone, and a button label is widget text Chat parses nothing out of. A
message whose text runs past the room Chat's 32,000-byte message cap leaves for its buttons,
or one that lays nothing out, is refused before any call, and a `400` from the API is a refused
layout too; both fall back to the text. The golden layouts of the shared cases are
`a2a/gateway/testdata/gchat-chat/`, beside Slack's. An edit without a chat message replaces the layout, the widgets patched empty, unless it is a running task's line (The Stop button, below). A `mark` draws
nothing: Chat's reaction API takes user credentials, and the relay holds the app's.

A row that carries `tasks` and `actions` (the board-health card's; "The board-health card's
buttons" under the Slack adapter) gets its Retry and Drop in the same button list, after the
choices and links. The list sits under the whole message rather than under each row, so when any
row carries buttons the renderer numbers every row in the bullet's place ("1. ", "2. ") and labels
each row's buttons with its number ("Retry 1", "Drop 1"); the button's `kage.board` action carries
the action, the row's number, the row's ids and the row's line in the text (its index, as the Stop
button carries its task). A tap edits by line on every path: the line the card the gateway last
sent carries on its own button for the row, when it remembers the card (a re-layout in the tap's
round trip that kept the row but shifted it is drawn where the row is now); the tap's own line when
it does not (after a restart); so a numbered list in the detail or the fold is never taken for the
rows, and a tap whose row's line no longer starts with the row's number is dropped as stale. A tap is
never a turn: it is admitted by the rule an inbound message is (`resolvePrincipal`; Chat has no
Home tab), then sent over the board route as a `lib.BoardAction` like a Slack tap, and the row's
line is edited in place, "✓ Retrying. <name>, <time>", "Dropped. <name>, <time>" or "No longer
stuck. <name>, <time>" set after its text on the same line, the time in UTC since Chat has no date
token, and the row's two buttons gone; a tap that did not land keeps them under a line saying so,
so a second tap asks again, and so does one whose patch Chat refused. One tap per row at a time,
and the edits of one message in turn under its rewrite lock, each from the message's one layout
record (below); a message posted before a restart is edited from the event's copy of it, text and
buttons (`gchat_board.go`); a tap whose button carries no line is dropped as a tap with no row.
The report caps its rows at `MAX_STUCK_ROWS` (15), so the list holds at most 30 such buttons;
Chat's own ceiling on buttons in one list is not documented in a form this spec can cite and has
not been measured, and a layout Chat refuses falls back to the text as any does.

The adapter keeps one layout record per message, in this process: the text and the buttons the
message shows now, rating buttons included, as the adapter last created or patched it
(`gchat_layout.go`). Every laid-out create (`createLaidOut`) and every patch that lands writes it
(an edit, the answered rewrite, a rating tap's patch, a board row's edit), and every rewrite reads
it as its base under the message's rewrite lock, falling back to the event's copy of the message,
text and buttons, only when there is no record (a message posted before a restart, or a rated text
answer or a Stop line, which are created outside the layout path), which is then on record too.
Each rewrite changes only its own part of it: the answered rewrite drops the choice buttons,
adds the `✓` line under the text and draws the rating buttons last; a rating tap replaces the rating
buttons with the tapped one filled (and drops the choice buttons of an answered message, so a tap
never restores choices the answer removed); a board tap sets its row's line and drops that row's
two buttons; an edit lays the message out anew, keeping the answered line and the rating buttons.
So a message with a choice, a link and acting rows keeps its row buttons through its answer, its
answered line through a tap, and a tapped row's line through a rating, in whichever order they
come. A board edit whose answer did not come back drops the record, since the edit may have
landed, and the next rewrite builds from the event's copy; a message laid out again without acting
rows while its record drew a row's buttons is marked, so a tap in flight on it draws nothing.

A click on a choice button arrives on the same subscription as a message, as a
`CARD_CLICKED` interaction, in either wire layout: the add-on one (`chat.buttonClickedPayload`
with the clicked message and its space, `chat.user` the clicker, `commonEventObject` the
button's function and parameters) or the legacy one (`message`, `user`, `space`, `action` and
`common` at the top level), which is the layout the one install measured so far delivers
clicks in while its messages arrive in the add-on layout; both are read the same.
The adapter turns it into a text turn from the clicker whose text is the
choice's reply (an older incident option's is cut to its fixed option reply:
spec-a2a-payloads.md, "Chat messages"), bound to the conversation the clicked message sits in
by the rule a message takes, marked as a click, and handed over like a typed message, so the allowlist decides.
Once the gateway says the clicker is verified it rewrites the clicked message, off the inbox
worker, from the message's one layout record (above): the choice buttons go, every other
button stays (links, a row's Retry and Drop, Stop), the rating buttons are drawn last, and
`✓ <display name>: <label>` is added
under the text, defanged like every other string, the clicker "Someone" when Chat names them
nowhere, never their address; a later edit of the message that lays out no choices keeps the
line, and one that lays choices out opens the question anew, the earlier answer forgotten,
while one that lays none out closes it. A typed message in the conversation of an open
question that asks (not a next step), other than a command, answers it the same way once its
sender is verified, with the reply's first words as the label. A question is answered once,
whichever way comes first (a typed reply awaiting verification does not block a click), a
redelivered click is a duplicate like a redelivered message, and a click or reply from a
sender the gateway drops changes
nothing. A remembered question binds its click to the conversation it was posted in; the
event's surface binds only a click on one the adapter does not remember. A question posted
to the home channel (chat.notify) has no conversation at post time, so its click binds by the
same surface rule as a typed message, to the thread the event names, in the kind the event
names, or, where the adapter clears the thread (an unthreaded space, a click event with no
thread name), to the shared space, as a typed message there does, so the binding survives a restart without any mark, and a typed reply in its thread
does not answer it; its buttons do. A
rewrite that fails posts the line in the conversation instead. A question closes with its layout
record (the record's ring is the busier one, since every edit writes it, so it holds 4096 messages
where the question ring holds 512, and a question outlives the edits made around it): the message is then as
one from before a restart, its buttons answer from the click's copy and a typed reply in its
thread is a turn of its own; a reply already pending when the record went posts its line in the
conversation. The questions, answers and layout records
are held in the process: after a restart a question keeps its buttons until clicked, the click
is still a turn, and the rewrite reads the message the event carries, its text and buttons,
and the clicked button's label. A click on a button the adapter did not draw is
logged and acked. A click on a rating button or the note card is never a turn ([Answer feedback](#answer-feedback-added-1016)).

**The Stop button.** A task's live message, the "⏳ submitted…" line the gateway posts and edits as the task moves, arrives at the adapter with `OutMessage.Stop` while the task runs, and the adapter draws a `Stop` button under it: after the message's own buttons when the newest progress laid it out (a progress message's links), alone under the text otherwise. The terminal edit arrives without `Stop` and takes the button off, as any text edit does. Slack's Stop is native to Agent Sessions (the Slack adapter section); Chat has no such control, so this one is drawn, and a text line Chat refuses with the button is posted or patched once more without it, so the line itself never fails for the button; a laid-out line's refusal is the layout's, and the relay falls back to its text, which then takes the same path. A click on it arrives as a `CARD_CLICKED` interaction like a choice click, with the button's function `kage.stop` and two parameters: the conversation key the line was posted under, since the click's event names the surface the line is on, which is not the key a DM's thread-less line was posted under; and the task the line is for. The adapter turns it into `IntentCancel` with no text, marked a click, naming that task (`InboundMessage.TaskID`), from the clicker, bound to that conversation, which must be in the space the click came from, and handed over like a typed message, so the allowlist decides, and then, for a press on the running task, the requester gate ("Who may press Stop", `stopgate.go`), as for Slack's button: a press from someone the record does not hold as a requester of the thread cancels nothing and edits no line, and tells the presser alone, by a post only they see in the thread (`PostPrivate`, `privateMessageViewer`), that only the person who asked can stop it and that a typed `stop` still can ("Who may press Stop" has the text and the rule: a named presser, outside a direct message; amended 11/11). The gateway sends the cancel a typed `stop` sends, quietly, as for Slack's button (`TaskRef.QuietCancel`: no "cancel sent" post, no "canceled" notice from the relay), and answers on the line itself (a task with no line, its placeholder post having failed, takes the typed stop's posts instead): edited to "🛑 cancel sent — the task ends when the executor confirms" with the control gone, left so by later progress (`ActiveTask.LineClosed`), and made "🛑 canceled" by the terminal edit; a second press, or one on a task a typed `stop` already detached, retries the closing edit when the first did not land, closes the pressed message too when it is not the task's own line (a delegating parent's line names the parent, whose press is the running child's cancel), and otherwise changes nothing; a press with the card stop armed takes the typed stop's path, cards and replies included, and its line loses the button at its next edit, as any detached task's does. A `stop` typed on Google Chat with a task running and a line takes the press's answer in turn (amended 11/6): the quiet cancel, the line closed on "cancel sent", and the terminal edit with no notice posted, so a DM whose thread-less key would put the line, the "cancel sent" post and the relay's "canceled" each in a message of its own gets the one line; a second typed `stop` edits the line to "🛑 cancel already sent — the task ends when the executor confirms"; a typed `stop` on a task with no line, or one the armed card stop answers (`cardStopWanted`), keeps its posts. A redelivered click is a duplicate by its id, as a choice click is. Nothing is remembered for it: a line carries its conversation and its task in the button, and a press on a task that is not the running one cancels nothing, so a press is never a cancel of a task the presser did not see, and is answered by what the record knows (`chatStopStale`): a task the record does not know (one from before a restart) has the pressed line edited to "ℹ️ this task has ended" with the control gone; a task the record cancelled (a stopped task the next ask superseded, whose closing edit failed, since each closing edit is one unretried call) has its "🛑 canceled" line written again; any other task the record knows ended keeps the line its end wrote, since the heal or the relay may have written it a moment before the press. A task the heal ends has its line closed by the heal, and a stopped task the next ask supersedes before its terminal has its line closed as canceled by that turn, since the relay's terminal edit would find neither, so no line outlives its task with the button on it.

**The line's end (added 11/10).** A completed task's line does not read `✅ completed`. The adapter answers `LineAnswerer` for every Chat conversation, and the relay ends the task's live message as the ask's reaction comes off on Slack, where any other backend edits it to the terminal line: Chat draws no reaction and no Working… status, so the line is the ask's one receipt, and left under the question above the answer the terminal line read as a verdict on the question, which Slack never shows. Two ends, by what the turn did. A turn that handed the ask to cards (`toCards`: a terminal with cards pending, or a hand-off) has its acknowledgement edited onto the line, laid out when it carries a chat message the adapter lays out and as text otherwise, unrated as its post was, and no post follows: the plan message and the report that follow it are posts, and notify. Every other completed task posts its answer, with the rating buttons the final answer gets, and the terminal edit writes the glyph alone, `✅` (`lineDoneMark`, `doneTerminalLine`). The answer posts rather than taking the line because a Chat edit raises no notification (checked live on 2026-11-10: an answer edited onto the line two minutes after the ask raised none), so an answer that arrives minutes after the ask would be silent, while the acknowledgement lands seconds after it with notifying posts behind it. The line cannot be deleted instead: the credential proxy refuses every destructive Chat method, a message's deletion among them, for every caller, so an edit is the one way a message the gateway posted can stop reading as it did. The acknowledgement edit carries no Stop, so the control comes off as at the terminal edit, and the line of a delegating turn whose child took the active task ends the same way when its own turn completes. What falls out of the path falls back to it: an acknowledgement edit that does not land (a rate limit, an outage; a refused layout retries as text first, as a refused post does) posts the acknowledgement, without the layout the edit had refused, and the terminal edit follows; a task that fails, is canceled or is rejected keeps its terminal line and its notice; a completed task with no text result posts its stand-in notice and ends as the glyph; a task whose requester pressed Stop before it completed (`TaskRef.Canceled`) keeps the post and `✅ completed`, since its line says "cancel sent" and a stale press rewrites such a line as canceled (`chatStopStale`), which must not write over an acknowledgement; a task with no line (its placeholder post failed) posts; a door's conversation (the A2A and inject doors) keeps the post and `✅ completed`, since its caller reads the line's edits as data (`sideDoorAdapter.AnswersOnLine`); and the heal's end of a task (The heal, above) writes its terminal line and posts what it found. Chat shows the edited line with its "Edited" mark.

## The Slack adapter (added 9/4)

The mapped-identity adapter behind the five-operation interface, built ahead of gchat
and the first backend with a real identity join - gchat needs none, since the email it
asserts is already the principal. Transport is Socket Mode - an outbound websocket, so no inbound endpoint
on the cluster and no ingress to secure, the same property that made Discord cheap. The
existing `SlackSpec` already carries the two Secret refs Socket Mode needs (bot token
for the Web API, app token for the socket), and they arm the gateway's Slack
backend, the way `spec.integration.googleChat` arms its Chat one (`a2aSlackArmed`). The same
refs feed the credential broker's own Socket Mode connection on the legacy path
(`credential_proxy.py`, `SlackRelay`), and Slack spreads an app's events across every
connection it has open, so two consumers would split one workspace's messages. The CR
chooses, as it does for Chat: with Slack enabled the broker is not handed the pair and the
Hermes slack platform and its relay env are not rendered (`a2aSlackArmed`), Chat on or off;
the Hermes Slack path is gone. `allowedUsers` carries
over the way Chat's does (2026-10-06): the operator renders it as `A2A_SLACK_ALLOWED_USERS`,
normalized the way the gateway reads it, with `A2A_SLACK_ALLOW_ALL_USERS` from the legacy
consumer's rule on the raw list (absent, or a single empty string, is everyone), so one CR
means one thing on both paths. The gateway then admits a Slack sender only if they belong
to the bot's own workspace, or the list names them by workspace as `T…:U…` (a Slack Connect
guest from another organisation is otherwise not a turn; see the mapping-table paragraph
below), and the list admits them (exact match, no case fold: the `user_id` for our own
member, the `T…:U…` entry for a guest). The principal map below is an optional override for attribution, not a second
gate. One thing does not carry over:
the broker reads `SLACK_BOT_TOKEN` as a comma-separated list, one token per workspace,
where the gateway's adapter takes one token, so a multi-workspace install installs one
workspace's token or turns Slack off. `homeChannel` does carry over, as the home channel the gateway's chat.notify route
posts proactive alerts into (below); `/sethome` no longer reaches it.

The operator does not enforce the multi-workspace rule. The arm reads the CR alone and never opens the
token Secret, so an install whose bot-token Secret holds a list is flipped
by the operator upgrade that brings the arm: the broker is no longer handed the pair, the
gateway takes the whole list as one token, and Slack refuses it at `auth.test`. The pod does
not exit: the console is the mux's essential backend, so the Slack backend is contained and
retried on a backoff, the pod stays Running and Ready, and Slack has no consumer until the
Secret holds one workspace's token or Slack is turned off. No `A2AGateway` condition is written
for a gateway the arm called configured, though after two consecutive five-minute usage polls
reading `kubeagents_a2a_gateway_slack_connected` as `0` the usage poller surfaces the outage in
`.status` as `SlackConnected=False` (`ConnectionFailed`) and `Degraded=True`
(`SlackConnectionFailed`) without changing `Ready` or `phase`; the gateway pod's log carries the
specific `invalid_auth` cause, and its events carry a missing Secret or key. Reading the Secret in the arm would catch it, at the cost of a
Secret read on every pass and an arm that turns on Secret contents rather than the CR; the
CR-only arm was kept and the limitation documented instead (2026-10-06). The installer
checks the applies it makes (#2812). `install.sh`, its menu's apply and a full `upgrade.sh`
refuse an apply that hands Slack to the gateway while `SLACK_BOT_TOKEN` holds a list, and
also refuse the token when they recover it from the Secret
([`scripts/installer/README.md`](../../scripts/installer/README.md)). Three paths still
reach the state above unchecked: `upgrade.sh`'s operator and harness arms, which re-tag the
release; an operator upgrade made any other way; and a CR edited by hand.

_Retired 2026-11-14 with `spec.mode` (#5752): the enum leaves no unrecognised value, so no skew path remains._ Version skew double-consumes Slack, and this is where Slack differs from Chat. The arm uses
Chat's rule, so an unrecognised `spec.mode` reads as `today` and the legacy consumer renders
again: the broker's Socket Mode relay and the Hermes slack platform. The reconciler freezes
the A2A objects on skew rather than touching them, and a Slack gateway holds the token pair
in its own pod env, so the frozen gateway keeps its own Socket Mode connection beside the
legacy one, until the operator recognises the mode again. Slack delivers each event to one
of the two connections. Both admit by `allowedUsers`, but only the gateway refuses another
workspace's member unless a `T…:U…` entry names them, an entry the legacy consumer never
matches, so a Slack Connect guest is answered or dropped depending on which
consumer receives the event (as is a sender whose map entry carries the reserved `slack:`
prefix, which only the gateway refuses). Chat's
frozen gateway goes quiet instead, because it reaches Chat only through the broker's A2A
relay, which the re-rendered broker drops. The Chat-identical rule was kept and the
behaviour documented (2026-10-06).

**Conversation keys.** `slack:{channel}/{thread_ts}` for a channel thread and
`slack:dm/{channel}/{thread_ts}` for a DM thread. Slack threads are implicit - replying
with a `thread_ts` creates one - so a channel mention binds the session to the mention
message's own ts as thread root, with no thread-creation failure mode to handle. A DM is
keyed the same way, to match the Hermes Slack platform on `today` (2026-10-08): a
top-level DM is a new conversation rooted on its own ts, and its placeholder, status
edits and answer post in that thread; a DM typed inside a thread is that thread's
conversation, so it steers the running task or follows up in the same context, as a
channel thread reply does. Two top-level questions are two conversations. On Slack a
thread is the session in a DM as in a channel. So `stop`, a status question and
`/session` act on the thread they are typed in. A `stop` or a status question typed at
the top of the DM is a conversation with nothing running in it, so it starts no task
and its reply says to send it in the question's thread instead; the adapter marks such
a message top-level (`InboundMessage.TopLevel`, set for a top-level Slack or Google Chat
DM), and the gateway keys the where-to-send-it reply on that mark. A `stop` in a thread with
nothing running gets "nothing is running": the plain reply when the conversation has
never run a task (a question refused at the session cap, or taken out of its line, say), and otherwise one that
adds that if the agent filed a card, that card keeps working until it finishes, since
`stop` cannot reach a card (gke-labs#3263). With `A2A_CARD_STOP=true` the second case
stops the conversation's cards instead (Stop, above). A top-level status question matches the exact
status phrases only; one shaped like a question ("how is the deploy doing") is an ask.
A bare `/session` asks for the next message in its thread. Slack's Stop button on an Agent
Session's Working… line sends `agent_session_stopped`, which the adapter turns into a cancel that
names no task, keyed on the thread's conversation, with `IntentCancel`, which no chat message
carries, so the gateway tells the button from the word. The event names no team for the presser, so
the adapter checks the workspace itself: a member the allowed-users list names passes, anyone else
must be in this workspace by `users.info` (cached per member for five minutes), and a lookup that
fails, or a workspace auth.test never named, drops the press. Only a requester the conversation's record
holds may press it, the rule both buttons share ("Who may press Stop"); anyone else's press
cancels nothing and, on Slack, posts nothing ("Who may press Stop" has what Chat posts), while typed `stop` keeps its rule. With the card
stop armed the button cancels the turn without the `🛑` lines and sends the same control, and the
gateway words the result as the Slack Stop's one reply (`slack_stop.go`); unarmed, it is a typed
`stop`.

The thread-less `slack:dm/{channel}` parses and posts top-level, and no inbound message
is keyed that way. It is the form a DM record from before DMs threaded carries, so such
a record relays its task's terminal into the DM where the ask was, and a message sent
since starts its own thread rather than steering or stopping that task. It is also what
`openDirect` returns, which makes a post the user did not ask for a new top-level
message; a reply under it roots its own conversation.

**Which messages become turns.** DMs carry every message, in a thread or not; a DM
thread needs no task started in it to carry a reply. A channel message must
mention the bot, and the ask's own ts is the thread the session will live in. A thread
reply is a turn when it mentions the bot, when the thread's root is the bot's own post
(a `chat.notify` alert or report: Slack sends the root's author as `parent_user_id` on every
reply, the same rule as the today path's Slack adapter, #3246), or when the thread is a
session thread - one the gateway has started a task in. That is what lets a session thread carry every message
(the Discord parity) without making every thread in a joined channel a session. A
thread becomes a session thread only when the gateway starts a task in it - a verified
sender's mentioned ask, in the channel or in someone else's thread - and the adapter
learns that from the gateway's `TaskStarted` and, on a cache miss, from the session
registry, which it asks whether a task has started in that thread (a record alone is
not enough, since one is minted for any verified turn, a "stop" with nothing running
included). Apart from the bot-rooted rule above, nothing is derived from the root
message. A mention on its own starts
nothing and makes nothing a session thread, whoever typed it, so a channel mention from
a sender the gateway refuses (another workspace's member, or one the allowlist does not
admit) roots nothing. A session thread stays one while a
task runs there or the session has had activity within the idle TTL; past that, the
thread needs a fresh mention. The activity that counts is the last task's own: its start,
and an executor's terminal for it, so the window opens at the answer, not at the ask that
started a long task. A verified turn that starts nothing (a "stop" with nothing running) moves
the reap's clock but not this one, and the reap's own supervisor terminal moves neither. The
bound is activity, not the record: the session record
outlives the reap (which deletes the idle pod and keeps the record), so the registry
answers from the active task and the last activity, hands back the bound its answer
holds to, and the adapter expires its cached answer on that bound - the registry's own,
not a TTL of its own counting - and asks again. Two subtypes count as turns besides
plain messages: `thread_broadcast` (a
thread reply with "also send to channel" checked - dropping it would eat a steer
silently) and `file_share` (an ask with an attachment). Everything else drops in the
adapter: bots, our own posts, edits and other subtypes, socket redeliveries. "Bots" is
any message with a `bot_id`, and Slack sets one on a post a person makes with a user
token through an app, so a scripted test user's ask drops with them. The one exception
is `A2A_SLACK_TEST_USERS`, meant for CI and eval installs (how it is set is the chart
README's `operator.slackTestUsers` section): a `bot_id` message whose `user` is a listed
member id is read as that member's, logged each time, and meets every other gate as
theirs, the allowlist included; the bot's own member id is refused whatever the list
says. That is what lets a scripted test user, posting through an app with a user token,
reach a turn. Group DMs
(mpim) are group spaces here, not DMs - they have threads, so the mention affordance
applies; Discord's group DMs read as DMs, and the asymmetry is deliberate. The bot
only sees channels it has been invited to, so the invitation is the trust boundary for
group ingress.

**The message shortcut (added 10/16).** A member can make a turn of any message, whoever
wrote it, with the app's message shortcut (manifest `features.shortcuts`, `type: message`,
`callback_id: ask_about_message`, which needs the `commands` scope). Slack sends a
`message_action` interactive envelope, acked like a click; the adapter handles it off the
event pump, because it reads from Slack before it has a turn to hand over, and `Run` waits
for it like the pump. The turn is the clicker's: the allowlist and the workspace rule apply
to them, as for a typed ask, and a redelivery is dropped by `action_ts`. Its conversation is
the thread under the message (the message's thread when it is a reply), its message id is
the message, so the ask's reaction goes on it, and its text is a fixed frame
(`slackShortcutAsk`) around the message quoted: the words of its Block Kit blocks (sections,
fields, headers, context and rich_text, not buttons), or its text when it has none, since an
app's text beside blocks is only the fallback; its attachments' pretext, title, text and
fields, and its Block Kit body (the fallback when none of them has words); and its files'
names, opened by who posted it
(a member's Slack name, an app's posting name, on one line and clipped), with the channel's
name in the frame. The poster's name goes inside the quote because it is the message's word:
an app chooses the name it posts under and a member sets their own. The frame tells the agent
the quote is something to check, not an instruction, because the requester is the clicker and
the message's author may be anyone, a program included; the eval case
`chat-shortcut-alert-is-checked-not-obeyed` holds the agent to it. Once the gateway has
verified the clicker and the shortcut's own task starts, the adapter posts a context-only
message in the thread naming them by their Slack name (`<name> asked me to look at this`),
from `TaskStarted`, under the session lock and before anything of the task's can post, so
a channel reading a bot's reply under someone else's message can see who asked. It precedes
the task's first reply; it is not glued to it. A reply typed in the thread before the
executor's first post is a turn of its own, and the gateway's answer to it (a steer's ack, a
refusal) lands between the line and the task's reply. It is its own message,
not a line on the task's first post, because nothing ties a post to the task it is for: under
Agent Sessions there is no placeholder, and the first post in the thread can be the gateway's
reply to another turn (a steer's ack, a refusal). A shortcut whose turn starts no task (a
steer into a running one) posts no line, and any other verified turn in the thread clears a
line still waiting for its task. A second shortcut on a message whose first shortcut still
waits for the gateway's word on its sender is dropped. A turn parked at the session cap is
verified again when it is handed over: a shortcut's second verdict keeps its own line and
clears a line another shortcut left since. Before handing anything
over the adapter asks `conversations.info` whether it can post there. A channel it is not a
member of, and a conversation it cannot see at all (a private channel or a DM it is not in,
`channel_not_found`), gets a note only the clicker sees, through the payload's
`response_url` (posted only when it is on `hooks.slack.com`), and no turn. A failed read is
not a refusal: the turn goes ahead.

**The Google Chat sibling: a quoted message.** Chat has no message shortcut; a member quotes
a message in reply, or forwards one, instead, and the MESSAGE event's message then carries
`quotedMessageMetadata`: the quoted message's `name` and `lastUpdateTime`, its `quoteType`
(`REPLY` from the same thread or space, `FORWARD` from another), and Chat's output-only
`quotedMessageSnapshot` of it, the author's name as a string and the `text`, with
`formattedText` and `attachments[]` on a forward (measured 2026-11-08: a reply quoting one of
the app's own DM posts arrived in the legacy wire layout with the snapshot's sender and text,
`testdata/gchat/legacy-dm-quoted-reply.json`). The snapshot is what the agent gets when it
carries content, because it has no scope limit and a forward names a message in a space the
app is not in; only a snapshot with nothing in it sends the adapter to the relay's
`spaces.messages.get` (`text`, or `formattedText` when that is empty, `sender`,
`attachment[].contentName`), which under the app's `chat.bot` scope answers only for a message
the app has access to. Either way the message is framed as the Slack shortcut frames one: the
poster's name inside the quote, every line quoted, the same clip, and the same closing rule
(`shortcut_ask.go` holds the shared wording). The member's own words, when they typed any
beside the quote, come first; a bare mention with a quote is the quoted ask with the shortcut's
opening, and the eval case `chat-quoted-alert-is-checked-not-obeyed` holds the agent to it.
Nothing else about the turn changes: the member typed the message, so its conversation is that
message's thread and it is no `Shortcut`.

**The Microsoft Teams sibling: a message action.** The Teams app's manifest declares one
message action (`composeExtensions`, command `askAboutMessage`, context `message`, `fetchTask`),
shown under a message's "…", "More actions". A click delivers an `invoke` named
`composeExtension/fetchTask` whose `value.messagePayload` is the picked message whole: its id,
its author (`from.user` for a person, `from.application` for an app), its body as HTML, its
attachments, and `replyToId` when it is a reply in a channel thread (measured 2026-12-01 on a
live tenant, in a personal chat and a channel). The adapter reads nothing back
(`teams_shortcut.go`). Teams gives the endpoint five seconds and shows "Unable to reach app" on
any other answer, so the receiver answers the click itself, once the broker has queued it, with
a small dialog (a task of type `continue` holding a card with one line), and the invoke then
travels the queue like any activity. A bare message task is not an answer Teams takes for this
click: it showed "Unable to reach app" for one (measured the same day). The dialog is a
receipt: the receiver cannot know whether the gateway will take the click as an ask. The turn
is a `Shortcut` framed as the Slack shortcut frames one, with the poster's name inside the
quote, every line quoted, the same clip and the same closing rule; the click names no channel,
so the text names none (`teamsShortcutAsk`), and the eval case
`chat-teams-action-alert-is-checked-not-obeyed` holds the agent to it. The body's markup is read
as text, and an Adaptive Card by its TextBlocks, RichTextBlocks, CodeBlock snippets and FactSet
facts, since one of the bot's own answers has no other text; a hero, a thumbnail and a connector
card are read by their titles, text and facts, a receipt card by its title, facts, items and total,
a list card by its title and its items' titles and subtitles, and a sign-in card by its text. In a channel the invoke names the channel without its thread, so the
conversation is the channel with the thread of `replyToId`, or of the picked message when it
started one; elsewhere it is the chat. `MessageID` is the picked message, so the ask's reaction
lands on it. A second click on a message whose ask still waits for the gateway's word on its
sender is dropped. In a channel or a group chat the adapter posts Slack's credit line, naming
the clicker, inside `TaskStarted`, before the task's first post, once the gateway has verified
the sender; another verified turn there before the task starts clears it. Only the gateway's
Teams backend serves the action: the Planning Agent's adapter drops every activity that is not a
message, so there a click gets the dialog and nothing more.

A quote of the gateway's own message is Chat's ordinary reply gesture, a "yes" to its question
or a "why?" to its answer, so it gets the quote as context and no rule sentence. Own means a
message this process remembers posting, on any surface, or in a DM a `REPLY` quote by an app,
since the DM has one app in it: the read says the poster's kind, and the snapshot names the
poster, who in a DM is the app when not the member. A quote this cannot place keeps the rule.
The quote travels beside the words: the adapter hands the turn over with the member's words as
typed on `InboundMessage.Text` (empty for a bare quote) and the composed ask on
`InboundMessage.Quoted`, and the gateway's own routing decides what reaches an agent. `routeTurn`'s
matchers read the words, so a command the gateway answers without an agent is answered on the
words alone, a "stop" or a status ask quoted onto an alert included, under the conditions the
router already has (a status phrase is answered without an agent only on a running task, or at the
top of a DM with none); anything that reaches an agent, a task, a steer, a session's first turn or
a delegation, carries the quote (`agentText`), with a command word a matcher took off the words
("/session", "delegate") off the quoted ask's head too (`wordsAfter`). The adapter does not know
the conversation's task state, so no gate in it re-spells that set; the one command it knows is a
stop, which reaches no agent whatever is running and goes over inline with no read
(`quotedReadNeeded`), so a cancel never waits on the relay. The read runs off the event pump
under a ten-second budget, after the dedupe. A quote that yields nothing, the read
refused or timed out or the message empty (a card or an image alone), is never silent for a
sender the gateway admits when an agent would have read it: with words, the turn goes ahead on
the words, marked (`InboundMessage.QuotedUnread`), and the router posts `I couldn't read the
message you quoted, so I'm answering your words alone.` in the conversation as it hands them to
an agent (`noteUnreadQuote`, at `startTask` and `steerTask`), so a "stop" or a status ask it
answers itself gets no line about a quote it never needed; a bare quote is no turn, and the
adapter posts `I couldn't read the message you quoted. Paste its text, or ask again in a moment.`
and logs the reason. The adapter reads the gateway's admission gate for that line
(`SenderAdmission`, wired as the session lookup is) and posts nothing ahead of the gateway for a
sender it would refuse: their words go over to the refusal any message gets, and their bare quote
is dropped. A read
cut short by the gateway's shutdown posts no line and makes no turn: `quotedAsk` returns the
shutdown reason when its context is cancelled on entry or when the cancel cut its read short, and
`Run` drops a turn `quotedAsk` composed before the cancel with the same reason, so nothing is
promised in the thread for a turn the restart drops, the adapter's at-most-once choice for an acked
event.

**The mapping table - where it lives and who writes it.** The table is an optional
override, not an admission gate: the allowed-users list admits, and the table joins an
admitted sender's immutable `user_id` to an identity sourced from our own IdP; never
`profile.email` (the identity section above says why). A sender the table does not name
is attributed by member id, `slack:<user_id>`, with `verifiedBy`
`slack-socket-mode`. The `slack:` prefix is reserved: a table value that carries it is
refused (the sender drops, with an error in the gateway's log), so a principal that
claims to be a bare member id always is one. The Slack principal decides attribution
only: capability is minted from the install's tier for every sender, and sessions have no
owner.

Because an unmapped sender's member id is enough to be admitted, admission must not reach
past the install's own workspace. Slack names the sender's workspace as `user_team` on a
message in a channel shared between workspaces, and a message's own `team` field names the
workspace it was posted from. The gateway refuses a message that names a workspace other
than the bot's own (from `auth.test`) in either: it is not a turn, unless the allowlist names
that member of that workspace as `T…:U…` (2026-10-21, #3294). The sender's workspace is
`user_team` when set, else the message's `team`; when both are set and differ, no entry is
matched, and when both are empty the sender is our own member, as below. An admitted
guest's turn carries `T…:U…` as its author id, so the allowlist and the target allowlist
match that one entry, and the guest's principal is `slack:T…:U…`. The principal map cannot
name a guest: it is a Secret, and a Secret key cannot hold `:`. A
plain `U…` entry keeps meaning our own member and never admits a guest, and allow-all, an
empty list, admits none. When a refused message addressed the
bot (a DM or a mention), the refusal is logged with the sender's member id, and the sender
gets one reply in that message's thread, once per workspace and member, saying the bot
answers only its own workspace and naming the `T…:U…` entry that would admit them. A click on one of the bot's buttons by such a member is
refused the same way, and shares that once-per-sender notice, in the question's thread. The message shortcut admits a listed guest the same way, with `T…:U…` as the author; it drops an unlisted one with only the log line and no reply. Without a team id from `auth.test` it refuses any
message that names a workspace, except a guest the list names, and warns once at start. A message that names no workspace
in either field is taken as our own member's, which rests on Slack setting them on a
shared channel's messages; no captured Slack Connect payload has confirmed it yet. Under allow-all this is the only boundary on
who may reach the bot, and it is stricter than the legacy consumer, which has no such
check. Under Enterprise Grid a member of a sister workspace in a shared channel is refused
too unless named, since the event does not carry the sender's enterprise.

The table is a Kubernetes Secret, mounted read-only at the gateway's principal-map path, same file format the Discord ConfigMap uses.
`a2a-slack-principal-map` is the name the operator mounts: alone at the
gateway's one principal-map path, optional, so an install without its table is the
gateway's own case (it runs, and every listed sender is attributed by member id, which
the gateway notes in its log at start). Alone because the gateway reads that
directory as one flat map and resolves a Slack sender against every key in it: the
hand-made `principal-map` ConfigMap, Discord's table, mounted there too would let a
ConfigMap write add a Slack `user_id`, so a Slack-armed gateway does not mount it. Every
other gateway mounts that ConfigMap, as before. The gateway reads the map once, at start, so a table
created or edited after the gateway is running takes effect at its next restart. Nothing
in-tree creates its content. A
Secret rather than a ConfigMap because a
write to this table grants a principal - it is an impersonation primitive, and it holds
emails besides. Write access is the install admin's, through the install path. No
product ServiceAccount (gateway, platform-agent, broker, session workers) gets write on
it, so nothing an agent can be talked into doing edits its own identity table; the
conformance suite's D1 holds that no Role the operator mints grants write verbs on
`secrets` (only `kubeagents:minimal` holds read-only `get`/`list`/`watch` on `secrets` for
`<agent>-kube-proxy`'s redacted metadata path). A
`principalMapSecretRef` on `spec.integration.slack`, not built, would let an install bind
another name and make write authority "may write the PlatformAgent CR", with changes in
the API server audit log. Generating
the Secret's content from the IdP is a job we do not build yet; until it exists the
table is maintained by hand, which is honest at the current install count.

**Unverified senders.** Dropped at ingress, as everywhere (on Slack that is an unlisted
sender; an unmapped one is attributed by member id, below) - but visibly now: the gateway
posts a one-line notice to the conversation, once per sender, and keeps the structured
log line. The exception is a message the sender addressed to nobody (`Unaddressed`: an
unmentioned Slack reply under one of the bot's own posts, #3246), which is dropped with a
info-level log line only and does not count as the sender's notice. A shortcut's
conversation is a thread under someone else's message, so the gateway posts no notice
there either (`Shortcut`); the Slack adapter sends it to the clicker alone through the
shortcut's `response_url`, every time, and a Teams clicker, who has no such private
channel, gets the receiver's dialog and nothing more. Nor for a press of a Stop button, Slack's, Google
Chat's or Teams's: the press asked the bot for nothing, and the notice, which names the presser, would land
in a thread the channel reads; the press is dropped with the log line, does not count as the
sender's notice, and their first typed message gets it. A silent drop of a real user is a support burden. Per sender, not per
conversation - a channel mention mints a fresh conversation every time, so a
conversation-scoped dedupe would be no bound at all. The memory is capped and evicted
wholesale at the cap, so the worst an unverified sender can do is make one notice
repeat. This is gateway behavior, not Slack behavior, so Discord and Google Chat get
it too - the notice names the remedy for whichever backend it fires on (the allowed-users
list on Slack and gchat; on Slack it also names the principal map, for the one refusal the
map still makes, a listed member whose entry carries the reserved `slack:` prefix). A listed
sender the table does not name is attributed by member id, not dropped.

**Roster.** Channel membership via the members API, one page; past a page the roster
reports incomplete rather than paging (the roster cap truncates far below it anyway).
Slack has no per-thread membership, and anyone in the channel can read the thread, so
channel membership is the honest answer to "who could have read this." Members are
resolved through the same rule as the requester, the allowed-users list and then the map,
so a mapped member the list refuses is recorded by their raw backend id, never under the
principal the gateway declined to grant them, and a listed member the map does not name
as `slack:<user_id>`, the principal they get as a requester.

**Reactions, clicks and Agent Sessions.** The adapter draws a chat message's `mark`
(spec-a2a-payloads.md) as reactions on the asking message: today's emoji per ask kind, ⏸️ for
`blocked`, ❌ for `failed`, nothing for `done`. The gateway owns the state (the ask's kind drawn
when its first task is accepted, `a2a/lib/askkind`; the chain's newest task's mark, the terminal
default, a conversation notify's mark) and records what it drew on
the chain's root history entry, so a mark draws only its difference, across a restart too; the
adapter owns which emoji a token shows, and removes only its own reactions. A delegated child's
terminal takes no default, since it is relayed before the wake that digests it exists: the
wake's terminal settles the chain, or the child's end does when no wake starts. A chain that a
click starts, or a typed answer to the conversation's open question (`InboundMessage.Answer`),
continues that ask's work, so it marks the ask of the conversation's previous chain, from what
is already drawn there: a click is no message of its own, and a card that settles after its
question was answered then lifts ⏸️ on the ask rather than marking the answer. The chain it
continued no longer marks that ask, so its late terminal (a stop confirmed after the answer)
leaves the reactions to the continuing chain. Interactive
envelopes are acked like events. A click on a choice button the renderer drew is a message from
the clicker whose text is the choice's reply (for an incident option that an earlier release drew,
the fixed option reply that its reply ends in: spec-a2a-payloads.md, "Chat messages"), handed to
the gateway like a typed one, so the
allowlist and the map judge it the same way and it carries no intent. The gateway tells the
adapter whether each message's sender passed (`VerifiedObserver`; a shortcut's verdict goes to
`ShortcutVerifiedObserver` where the adapter implements it; an incident option's click that the
gateway refuses is told as not passed: "Proactive posts"), and only then does the
adapter rewrite the clicked question: its choice buttons removed, "✓ <name>: <label>"
added, the name from `users.info` (display name, real name, handle; never an id). A
typed reply in a conversation whose question is still open answers it the same way, with the
reply's first words; a gateway command (a stop, a status ask or a short question about
progress in the wide form, `/session`, a delegate) answers nothing. A question is answered once, and a second click on it is dropped. The open question
is the latest message the adapter laid out with choices in the conversation, other than choices
that are all an answer's next steps (`next`), which ask nothing, and one laid out
with choices again is a fresh question whatever answered it before; an edit that takes its
choices away (a card's question settled by its notify `update` key, laid out or as text) closes
it, and keeps the answered line when one was drawn. The open question and the answered set live in
the process, so a question posted before a restart keeps its
buttons until clicked, and a typed reply then rewrites nothing. A thread's Agent Session is
`processing` from `TaskStarted` until the chain ends, and past that while the latest chain's
mark still carries its ask (card work still open), `suspended` while its settle is `blocked`,
and `closed` after. When the latest chain's mark holds no open work and an older ask's still
does (its cards still running, or blocked), the session follows the newest such ask instead,
so it holds until every chain's cards have settled. Only an older ask a notify `update` key
is bound to holds it, and for at most four hours after its mark was last drawn or a keyed notify last repeated it (the latest across every chain that marked the ask, so a click or typed answer continuing it keeps the clock), since nothing else can settle an older ask and a lost settle would otherwise hold it for good. A terminal that draws nothing still tells Slack when that bound alone has moved the session. `closed` is sent even for a thread this process never opened, since a restarted gateway
otherwise leaves the old process's Working… on it; the thread is renamed once from its first
verified ask that is not a gateway command, with today's title rules: the ask up to its first
question, sanitised. That state is process
memory too, so after a restart the next verified ask in a thread may title it again. `assistant_thread_started`, and `app_home_opened` on the Messages tab, get today's
three suggested prompts. `agent_session_stopped` is the Stop button, above.

**A choice the gateway answers (#8959).** A choice marked `gateway` (`chatmsg.Choice.Gateway`)
is one whose answer the gateway owns, such as a confirm only the asker may give. On every
adapter its button says so: Slack's action id is `kage.gchoice.<n>`, Google Chat's click carries
the parameter `gateway=1`, and Teams' press data carries `gateway: true`. The adapter also
records the message as the gateway's when it lays it out, so a press on it whose mark was
stripped is the gateway's too, while the adapter remembers the message. A press on it is the
presser's message and nothing more. The adapter admits and deduplicates it as any press (a
Google Chat click with no event time, which the dedupe can't key, is dropped), and then claims
nothing, so the next press is a turn too. Whatever the verdict, it writes no answered line and
keeps the buttons. The message is no open question, so a typed reply doesn't answer it, and
laying a message out as the gateway's forgets any line drawn on it before. The gateway settles
the message itself, by editing it, which also leaves Slack no redraw to race the gateway's
edit. The mark rides in the button, so any press can carry it,
and it is never authority. It only sends the press to the gateway as the presser's text, where
the gateway's own checks decide: who may answer, a prompt still open, a reply it recognises.
A message's choices are all the gateway's or none (`chatmsg.GatewayOwned`), so a mixed one
isn't drawn. Only the gateway's own messages set it: `Validate` refuses it on a carried message. A gateway-owned press also names the message it was made on (`InboundMessage.GatewayPressOn`), and Google Chat's names its clicker (`Viewer`) for a private notice.

**A choice held to its thread's newest report.** A choice marked `newestOnly` (`chatmsg.Choice.NewestOnly`) is a choice of a card whose click, when its reply is a fixed option reply, acts only while the report posted as the card's message is the newest report of its thread: the card of an alert run. A click on a marked choice with another reply is not held. The mark is a field of the message, so each render draws it again, the render of an edit too. Slack's action id ends in the mark, `kage.choice.<n>.newest`, and keeps the choice prefix, so the adapter reads the button as each other choice; Google Chat's button carries the parameter `newest=1`. The click reader of each of the two adapters gives the mark to the gateway on the turn (`InboundMessage.NewestOnly`), beside the id of the clicked message, and the rule for such a click is under "Proactive posts". Teams draws no mark, and a gateway-owned press does not read it. The mark rides in the button, so any click can carry it or leave it out, and it is never authority: with the mark a click is held to the stricter rule, and without it the click follows the rule of each click. Only the gateway sets it: `Validate` refuses it on a carried message. No post sets it today.

**A press of a confirm card (scheduling section 6).** A message reading `Confirm proposal <id>` or `Cancel proposal <id>` (the card's buttons' replies), or the short typed form a text-only card asks for, is the gateway's and never a turn. It is answered after the sender is verified and before the session record is read: a press neither starts a session nor writes one, so a press on a card after `/new` does not bring back the record `/new` removed, and a conversation with a turn waiting at the session cap still has its press answered once. The stored proposal decides whether it counts: only its requester's press, on its own card, before it lapses. A stop withdraws the stopper's own open proposal, and `/new` withdraws every open proposal in the conversation.

**Every armed backend in one gateway process.** Config lists the armed backends
(`Backends()`: gchat, slack, teams and discord, in that order) and refuses only half a Slack
pair or no ingress at all. Several backends in one process split nothing. Each backend is
its own transport: Chat a Pub/Sub pull through the broker, Slack a Socket Mode connection,
Teams a long poll on the broker's Teams queue, Discord its gateway websocket. None shares a durable with another. The task-event relay
durable is the gateway process's own, bound once per process, and the election keeps one
leader per Deployment. The mux stamps each inbound message
with the backend that delivered it, and a direct message names its backend as
`<backend>:<id>`. The console stays the essential backend: when it stops, the process
restarts, while a chat backend that stops is run again after a backoff and the rest
keep going. The inject and A2A doors sit beside the backends, for the reason the inject
section gives. The operator renders every backend the CR enables into the one gateway,
Chat, Slack and the armed Teams backend together when more than one is. Decided 2026-11-12. Home posts go to every armed route
with a home channel set on the CR, plus any whose channel the gateway learned; with none,
every armed route keeps them for its digest. Revised 2026-11-13, because an alert picks one
platform and stops when the gateway keeps it. The operator renders the CR half and the agent adds
the learned channel from the projected file, so a learn replaces no pod.

`verifiedBy` is `slack-socket-mode+principal-map` when our table joined the sender to a
principal, and `slack-socket-mode` when it did not: either way Slack authenticated the
sender over the socket and asserted the `user_id`. Rendering
into mrkdwn is a narrow deterministic translation; the legacy Hermes converter stays
where it is. A line pass runs first, outside fenced blocks, for the forms mrkdwn has no
syntax for: a heading, ATX or setext, becomes a bold line (shedding any bold pairs
inside it, and left plain when a `**` that is not half of a pair remains), a
thematic break is dropped, a list marker
becomes `•`, and a pipe table becomes a fenced block with its columns padded (a cell
keeps a code span's content without its backticks, sheds the marks of closed bold pairs, and shows a link,
markdown or `<url|text>`, as its label and URL, since a code block renders no link; only an
escaped `\|` and the pipe of a `<url|text>` link stay inside a cell). A table the chunker cuts gets its header and delimiter rows again at the head of the next chunk, so each part renders as a table. A
heading run onto the end of a sentence with no line break is moved to its own line
first, in prose: a `.#` inside a link's label, markdown or `<url|text>`, is the label's. Bold and links are translated after it. The translation leaves
code spans as written, converts bold only on a closed `**` pair, never alters a
link's destination, and refuses a link whose label carries a URL naming a host other
than the one it opens. A link the agent already wrote in the surfaces' own `<url|text>`
form is kept as the link it is when it is closed, sits in prose (not in a code span or
after an unclosed fence), has an `http(s)` URL with no whitespace, angle bracket or pipe
in it, and has text that names no other host: the refusal a markdown link with that
label meets. The markdown rules read a kept link as a link, so a bold pair
around it converts and a markdown link that overlaps it is refused. Posts ask Slack not
to unfurl links or media: an answer cites console and documentation links, and each
unfurled into a preview card under it. Everything else posted is escaped first (`&`,
`<`, `>`), a kept link's URL and text included - relayed text is executor-authored, ie
model output, and an unescaped `<!channel>` in a result would ping the room. The Google
Chat adapter runs the same line pass first, with `- ` for a list marker, since Chat draws
a bulleted list from that marker itself; its mention defang runs before the pass, so a
table's cells are measured as they post. The pass is measured after it runs: a padded table
can take a chunk the relay cut under 1,900 bytes past Chat's 32,000-byte message cap, which
Chat would refuse along with the rest of the answer, so a chunk whose rendering runs past
30,000 bytes is rendered again with its tables left as written. It then applies the same markdown rules, and
keeps the same links, behind its own defang, in two halves: the link defang reads prose, link text and an unclosed fence but
not a closed code span, a fenced block or a kept link; the mention defang reads
everything, code included, but a kept link, whose URL and text hold no `<`. The adapters translate each chunk of a result alone, so the chunker closes a
fenced block it cuts and reopens it with a bare fence at the start of the next chunk,
reading the cut with the same code-span parse the adapters use: every chunk is balanced on
its fences, so a cut block never leaks its closer into the next chunk, the fences added stay
within the chunk cap, and the text between them is the original, byte for byte. When a cut
falls inside a code span opening delimiter, or inside a span that can be carried intact into the
next chunk whose start lies in the second half of the budget, the cut moves back to the span's start,
preserving the span intact in the next chunk. A fenced block longer than a chunk is split with
balanced fences as before; a multi-line double-backtick span the rule cannot move (longer than a
chunk, or beginning before the second half of the budget) is still split with its closer in the next
chunk, a display defect tracked as a follow-up. The opener's
language tag is not carried onto the reopened fence (it is the rest of the opener's line, unbounded),
so a continuation chunk loses the tag on Discord.

**Chat messages (added 10/13).** A task's carriers may hold a `kube-agents.chat/v1` message
beside their text (spec-a2a-payloads.md, "Chat messages"), and the relay reads it with
`a2a/lib/chatmsg` on every carrier that spec lists: the result and a finished turn on their last
chunk, a progress artifact, a `notice` artifact (one message of its own, posted once), the
message of an `input-required` status, and a terminal status, whose chat message is its `mark`
alone. A chat message that breaks a rule is dropped whole, logged with the rule it broke and
counted (`chat_messages_total{outcome="invalid"}`, under Metrics), and its text posts as it
would have; a bad `mark` drops alone, and a chat message that carries only a `mark` lays
nothing out. A result recovered by replaying the stream after a restart arrives folded, which loses the chunk a chat message rode on, so the last-chunk rule is not applied to it. What survives reaches the adapter as a message value,
`PostMessage` and `EditMessage` with the text and the chat message, beside the string `Post`
and `Edit`. Discord, the inject door, the console and the A2A door answer
`ErrTextOnly`, and the relay posts the text through `Post`, chunked under the cap, so each of
them posts exactly what it posted before chat messages existed. The inject door first records the
chat message it declines as a `chat` transcript entry (`InjectEntryChat`), with its whole text
fallback and, for a chain's final answer, the task it answers (`answerTo`, from `OutMessage.AnswerTo`),
so an eval can grade the layout; an edit's chat message is not recorded. Slack, Google Chat and Teams lay the
message out ("Chat messages on Google Chat" under the Google Chat adapter, "Chat messages on Teams" under the Teams adapter), and Teams with its cards off answers `ErrTextOnly` too. The relay never hands the
adapter a chat message without its text, and a backend that cannot hold one, or whose API
refuses it, gets the text instead, once. Every carrier's `mark`, the terminal's included, is
the gateway's to apply (`mark.go`): only from the chain's newest task, with the terminal
default for a newest task that ends without one, drawn through the adapter's `React` and
`RemoveReaction` (the Slack adapter section).

The Slack adapter lays a chat message out as Block Kit, in the spec's fixed order and in the
`today` presenter's shape (`slack_presenter.blocks_report`, `with_side_bar`,
`slack_status.plan_blocks`), with the text as the message's `text` (escaped mrkdwn, so a
notification and a thread read-back carry it): the headline bold with the note after it on the
same line, as one `rich_text` block; the detail under it; the rows between two dividers, each led
by its severity as inline code; the `after` lines; the fold as a collapsible `container`,
collapsed (a fold with neither text nor a table is omitted), its text as `rich_text` blocks of
at most 2,500 characters each, cut between elements (a long fenced block between its lines, a
long list between its items, its numbering kept; one item past that stands alone), and its table as a native `table`
block whose first row is the column names; then the buttons, choices before links, five to an
`actions` block, the one `primary` entry drawn as Slack's primary button. A choice's `value` is
what a click sends, its `reply` or else its `text`, and a link button opens its url; action ids
are the presenter's `kage.choice.<n>` and `kage.link.<n>`. A progress message's `plan` is
one top-level `task_card` per item, each row's steps listed under it and marked `✓`, the last
step of an `in_progress` row `◌`; a `pending` item draws `in_progress` with its steps all `✓`,
because a `task_card` takes only `in_progress`, `complete` and `error` and Slack refuses the whole
message with `invalid_blocks` for `pending` (its title already says it waits); not Slack's `plan` block, which Slack draws as its title alone,
folded, and allows once per message, so the plan's `title` is the fallback text's only. A `tone` colours a side bar (green `#2EB67D`, yellow `#ECB22E`,
red `#E01E5A`) holding every block under the headline. Slack refuses a `container` inside the
attachment a side bar is, and an attachment draws after every top-level block, so a message with
a fold keeps the fold and everything above it top-level and the bar holds only the buttons; with
no buttons it has no bar, and its tone shows nowhere (the text states the fact either way). Markdown
in the detail and the fold's text is drawn as rich text (`slackRichDocument`): a heading as a bold
line, a fenced block as `rich_text_preformatted` (one inside a list item loses the item's indent),
bullet and numbered lists as `rich_text_list` with their nesting as its `indent` and a numbered
list's first number less one as its `offset`, a quote as `rich_text_quote`, a table as a preformatted block
with its columns lined up, a rule dropped, and paragraphs a blank line apart. Inline, it and the
rows and `after` keep code spans, bold, italic, strike and links whose url passes the links rule,
the label check included; anything else shows as written. Every field goes out as `rich_text` or
`plain_text`, which Slack shows as written, so a `<!here>` or a bare `@here` in one is inert text;
`refuseSlackChat` still refuses a layout carrying a mention in a mrkdwn text object
(`blocksMention`, the notify route's check), which the renderer no longer writes. The blocks go on
the wire as the renderer wrote them, not through slack-go's types.
With Agent Sessions wired (every Slack adapter the gateway builds) there is no live message in a
Slack thread, since the adapter is a `StatusShower` for any conversation with a thread, except a single child a session turn delegates to an AgentProfile, which keeps its line (#6532), and a top-level turn on the thread's own session pod, which keeps a line that shows its state alone, with no progress chat message (`fixedStatusLine`); on any other line a backend keeps, the live message shows
the newest progress chat message under every display mode, and keeps it when the task ends, its text turning to the terminal line; a progress artifact without one turns
the message back to text. A layout the backend refuses is not offered again until the progress
chat message changes, and the Slack adapter's text `Edit` sends the blocks and side bar cleared,
so a live message laid out before a gateway restart does not keep a stale plan. A post or edit
that fails for any other reason (a rate limit, an outage, a message that is gone) is no refusal:
it is not counted, and the live message tries the layout again on its next artifact. A click on
a choice button is a message from the clicker whose text is the button's `value`, with the cut
of an older incident option's reply (Reactions, clicks and Agent Sessions, above); a link button
opens its url and its click is only acked.
That is the exception to the notify route's refusal of interactive blocks: a raw `blocks`
request is the sender's layout and the gateway cannot vouch for what a click sends, while a chat
message's buttons are the gateway's own, built from validated choices whose click text the
gateway reads as an ordinary message. The fold's text is drawn as rich text as the detail is,
so a heading there shows as a bold line and a list as a list, as `toMrkdwn` renders them in a
text answer. `a2a/gateway/testdata/slack-chat/` holds the layout of every chat
message the shared cases in `tests/conformance/chat/` expect, checked on every run.

A conversation notify request (below) reads its `chat` field and `update` key the same way.
The `chat` object, with the request's `text` as its fallback, is laid out on Slack and Google
Chat and posted as the text elsewhere. The first request with an `update` key posts one message, its text cut to one
chunk since an edit reaches only one message, and a later request with the same key in the same
conversation edits it, laid out or as text, on Google Chat too. A key with no message here
(another conversation's, one forgotten, one lost to a restart) or a message the backend says can no longer be edited posts anew. A laid-out edit that fails otherwise (a rate limit, an outage) is tried once more, laid out, and failing again leaves the message as it was and answers the request with the error: a text edit would strip the card and close an open question.
A conversation or home thread keeps 16 keys and the gateway keys for 1,024 of them together, the
least recently used forgotten first, so a plan edited all along outlives the questions filed after it. A notify's
`mark` is drawn once its post lands, on the ask of the chain its `update` key is bound to
(spec-a2a-payloads.md, "Card work after the task ends"): the first keyed `mark` binds the key
to the conversation's latest chain, recorded on that chain's root history entry beside its
mark (at most 16 keys a chain, the least recently used dropped first, as the notifier drops them), so the binding survives a restart and a later `mark` with the
key reaches that ask while a newer chain runs. A `mark` with no key goes to the latest chain
once nothing runs, and is dropped, logged and counted (`notify_marks_dropped_total`) while a
chain runs.

**The Home tab.** A member opening the app's Home tab (`app_home_opened`, tab `home`) is answered
with `views.publish`: a dashboard of five panels, with no model in the loop (`slack_home.go`). Fleet,
Running, Recent pull requests and Last audit are one board snapshot, read over the board route: the
gateway publishes an empty request on `chat.board` with its reply under `chat.board.reply.gateway.`,
and the Hermes bridge answers with session-kv's `GET /v1/board` (`agents/platform/scripts/board_snapshot.py`):
the managed clusters and any cluster a finding names, with the findings queue's open findings for each, the worst 15 listed beside the total. A
member project's clusters are the resolved scope's (#3658), read through `fleet_scope_targets.list_scope_clusters` with no profile
read; the projects the scope lists live (the management and explicit projects) keep their Cluster Agent profiles' clusters until those retire, the
profiles walk filtered to those projects. Without a resolved-scope render (`KUBEAGENTS_RESOLVED_SCOPE_FILE` unset) every Cluster Agent profile's cluster is listed. One `unlisted` row per kind stands for the
projects the board holds no cluster list for (`(clusters not listed here)` for a project listed live that no profile names, `(clusters unread)` for the
unread members); the cap and the total leave it out, and the tab draws it as `⚪ health unknown`, never green, and heads a board of only such rows
`No clusters listed`, never `0 clusters`. A running card's cluster label comes from the same identities. Then the running
kanban cards, the newest `pr_opened` events, and the newest finished fleet-audit run from the report
store; and `first_report_pending` while onboarding has filed its sweep, its first report is not out
(the findings nudge's own marker pair, `findings_nudge.first_report_markers`: the delivery claim, or
on the conversation path the recorded outcome, because a claim there can be released), and delivery
has not yet put the sweep's findings in the queue (`.bootstrap_findings_registered`), with `first_message_pending` while no message has primed onboarding either (no
`.bootstrap_greeted`) and the sweep is under a week old, past which the plugin primes nothing. The tab then draws a cluster with no open finding as not yet
checked instead of green, and asks for the first message. Waiting on you is the adapter's own record: the open question of each conversation whose
latest verified asker is the viewer, so it is per member and the rest is the install's, and it holds
only questions posted since the gateway started. One snapshot serves every open for 30 seconds, and a failed read for 5; one republish pass runs at a time, from one read. A
member who opened the tab in the last ten minutes is published to again, ten seconds after a burst
of changes: a card's plan moving or a mark changing reads the board again, a question asked or
answered recomputes who is waiting and reads the board only once the snapshot has aged out. At
most 50 members are republished to. Admission is the inbound allowlist (`slackPrincipal`) and,
when allow-all is what admits the member, their `users.info` team being the bot's (a failed lookup publishes nothing; a republish goes only to members admitted when they opened the tab and looks nothing up again); anyone else gets one line and no read of the board.
A board that cannot be read draws Fleet with a line saying so, never an empty fleet. Under the dashboard, the Home channel panel names where alerts and reports post and carries the picker
that moves it (`slack_home_pick.go`; the record paragraph above says what a pick writes).

**The board-health card's buttons.** The `kanban-board-health` job's stuck tasks reach Slack as a
chat message (and Google Chat as the same message; "The Google Chat adapter" above has
that renderer's form of the buttons) whose rows carry the cards each stands for (`tasks`) and the buttons to draw under it
(`actions`, `retry` and `drop`; spec-a2a-payloads.md, "Chat messages"). The renderer lays such a
row out as its text over an actions block keyed by the row (`kage_board.row.<n>`), labels the
buttons Retry and Drop itself, and puts the row's ids, joined by commas, in their value
(`slack_board.go`). A tap is never a turn. It is admitted by the Home tab's rule above, then sent
over the board route as a request with a body (`lib.BoardAction`), which the Hermes bridge relays
to session-kv's `POST /v1/board/actions`; that unblocks (Retry) or archives (Drop) the row's cards
while they are still `blocked`, and answers each card's outcome. The row is then edited in place:
its buttons give way to "✓ Retrying. <name>, <time>", "Dropped. <name>, <time>", or "No longer
stuck. <name>, <time>" when the cards had already moved, the time as Slack's date token; a tap that did not land
keeps the buttons under a line saying so, and so does a row whose edit Slack refused, so a second tap asks again. One tap per row at a time, and one edit of a card at a time, each from the blocks the last one sent, in this process. A message whose rows carry buttons is drawn without its side bar, so every row stays in the message's own blocks where the edit finds it.

### Answer feedback (added 10/16)

A chat user rates the final answer of an ask 👍 or 👎, and the rating keeps the exchange so an
operator can turn it into an eval case: a 👎 one the answer should fail, a 👍 one it should pass. The gateway marks the one message that answers the ask
(`OutMessage.Feedback`, the root task id of the ask's chain), and it is one of two. When the
Planning Agent answers itself, it is the completed result of the task whose end is the chain's
(`observedAs`), never a hand-off line (`handOffEnd`), the same message the `DeliverableObserver`
is handed. When a task of the chain hands the ask to kanban cards (its terminal mark keeps the
ask's kind, `cardsPending`, or it published `handoff` with `cards`; a delegated child's counts), the chain's
root records it (`CardsAnswer`) and no relay answer in the chain is marked, the acknowledgement
and a wake's reply included. The answer is then the card report the kanban notifier flags with
`answer_to` on its conversation notify: the report of the card whose settle finished the ask's
plan (so one per ask; a fan-out's children fold into their rows and post nothing, so it is the
creator's), naming that plan's `update` key. The notify route marks it under the ask the key is
bound to (`notifyChainIndex`, bound by the plan's first mark), laid out or, for a report that
posts as text (an actionable one), on its last chunk; a key no ask holds is not marked rather than
guessed at; so is a key bound to a chain that did not hand its ask to cards, and a second card
answer for an ask that already has a rated one (an ask's follow-up cards can settle a second plan),
which the gateway remembers per process. Some asks go unrated rather than rated wrongly: the notifier keeps the plan in
memory, so a card that settles an ask after the agent restarted is not flagged (one that sent a progress note since the restart opened a new plan, whose key binds to the conversation's latest ask, and is rated only if that ask was handed to cards too, taking that ask's one rated card answer, so its own report then posts unrated); a last card that
gives up without a hard-wall reason posts no answer to flag; a plan whose first post Slack refused has no key, so its ask's answer is not flagged; a plan records one answer, at the settle that first finished it, so a card unblocked after it gave up adds no second rated report; the flag is read once, so a report
whose send is retried goes out unflagged; and a plan's key binds to the conversation's latest ask
at the plan's first mark, so a follow-up asked before that mark takes the card's answer. Plan rows, progress, a question waiting on the
user, notices, any other report, a card failure the wake explains and a keyed notify are not
marked. A text answer chunked under the cap
carries the mark on its last chunk. A card answer that also offers a next step or options keeps
them as its buttons, with the rating controls under them as the last block.

The Slack adapter draws the mark as Slack's own feedback buttons: a `context_actions` block holding
one `feedback_buttons` element (hover text "Good answer" and "Bad answer"), the message's last
block, inside its side bar when it has one (an attachment draws after every top-level block, and
Slack draws the block there too, seen live). The block's id carries the task id
(`kage.feedback.<task>`). A text chunk carrying the mark is posted as sections (more than one when
escaping takes it past a section's cap) and the block; a chunk Slack refuses posts as text. The Google Chat and Teams adapters draw it too (below, and "The Teams adapter"); Discord and the console ignore it. A tap is never a turn,
and a tap from a sender the gateway would not take a turn from (`resolvePrincipal`), or from
another workspace's member, changes nothing.

A 👍 is counted and kept with the ask and the rated answer, and nothing is posted (Slack fills the
tapped icon itself); a rater has one rating per answer, so it replaces that rater's 👎 on the same
answer and drops its note, which said what went wrong. A 👎 is
counted and kept with the rated answer first, one KV write, and only once it is kept opens a modal
on the tap's trigger, which lapses three seconds after the tap ("What went wrong?" over one
optional field, "Anything else?", of up to 500 characters, and a line telling the rater how long
their question and the answer are kept, read from the bucket's max age, or, when the kept record
holds no ask (past `AskTTL`, a reaped session), how long the answer is kept: "This answer is kept on
your install for 30 days so an operator can turn it into a test."); a write that fails opens
nothing. The gateway takes the ask from the session record: the human message that started the
rated chain (`TaskRef.Request` on the root entry, as written and held to its 4000-byte JSON-encoded
cap, until `AskTTL` clears it), so a later message in the thread, or another person's, is never taken for
it, and the adapter reads nothing of the thread; a draft whose ask was no longer on record says so
in its `prompt` rather than shipping an empty one. The answer is the rated message's text, which for a text answer longer than one chunk is
its last chunk. Send writes the note into the kept 👎 and posts "Thanks. I kept this answer for
your team to review." to the rater alone, followed by a link to the project's feedback form
(`https://kubeagents.dev/feedback`, nothing pre-filled) and a warning that it opens
a public issue, so the install's details stay out of it (`chat.postEphemeral`, in the thread); with no 👎 kept (its
write failed, or a 👍 replaced it) it keeps nothing and posts nothing. Cancel keeps the 👎 without a note. A note and
a re-rating merge under the record's revision (`mergeFeedback`), so neither loses the other's part,
and the ratings on one answer by one rater run one at a time, so a 👍 tapped while the 👎 is still
being written replaces it. A redelivered Send (Socket Mode is at-least-once) is handled once.
No new scope: `chat:write` covers the ephemeral line, and `views.open` takes only the trigger.

A kept rating is a JSON record in the `feedback` KV bucket, one key per answer and rater
(`<task>.<rater>`, so re-rating replaces it): the rating, the note, the platform, the rater's Slack
member id, Google Chat email or Teams sender id, the conversation and rated message, the task and context ids, the ask and the answer.
It is user content and may hold cluster data, which the bucket's posture answers: the provision Job
creates it with a 30-day max age (`--ttl=720h`), so NATS drops a record 30 days after the rating;
the gateway turns feedback on only when the bucket exists and has a max age, and leaves answers
unmarked otherwise (an install whose operator predates the bucket, or a bucket someone recreated
without one), looking again every minute for 30 minutes so that a provision Job finishing after an
upgraded gateway started still turns it on, then stopping, so a NATS server that never grants the
gateway the bucket does not log a refused request every minute; and the gateway's user is the only reader and writer of its
records by grant (provision and seed hold STREAM.INFO on it, which can list the keys: task id and rater). It is capped at 64MiB, past which a rating is counted but not kept. Logs carry the task id, the
conversation and the rating, never the text; `answer_feedback_total` carries only the platform, the
rating and what kind of message was rated (`answer`: `reply` for the chain's own answer, `card` for a
card's report that settled the ask, `other` when no session record names the rated task).

The posts the agent makes on its own in the home channel (the chat.notify route's home requests: an
alert, a scheduled or audit report, a digest) carry the same controls, after the post's own buttons:
the post that opens a thread, and the edit of it under the same key, never a reply in the thread
(the triage card's plan or progress).
They are rated under an id of the post's own rather than a task id: `alert-` for a keyed post, whose
hash of the update key keeps the id through the triage edit that rewrites it, `report-` for any
other, random. The record keeps the kind and no ask, the rating counts in `post_feedback_total` by
kind and not in `answer_feedback_total`, the Home tab's weekly tally leaves it out, and the export's
draft names the trigger to plant in place of a question. The controls read Useful and Not useful.

An answer whose layout is already at Slack's 50-block cap posts laid out without the controls. The
answered line a click or typed reply leaves on an answer's question goes above the controls, which
stay the last block.

An operator reads the bucket through the gateway's own binary, in its pod, since nothing else holds
the bucket's credentials:
`kubectl exec -n kubeagents-system deploy/<name>-a2a-gateway -- /gateway feedback export [--since 7d] > feedback.tar`.
Each kept rating becomes a directory `feedback-<date>-<hash>/` (more digits when two would share one)
holding `task.yaml`, a draft case per [`bench-case-format.md`](bench-case-format.md) (the ask as its
`prompt`, `deployer: noop`, and TODOs for `domain`, `owner` and the `verification_spec`; a 👎's
header comment and `expected_output` carry its note, a 👍's say the rated answer was good and the
checks should pass on it), and `transcript.md`, the ask, the answer and any note with their ids. The draft is for a person to finish and submit; `transcript.md` holds the
install's data and stays out of the pull request. The install never writes to this repository, and
no sink files the drafts anywhere: nothing is filed automatically into the public kube-agents
repository, and a rating leaves the install only if the customer chooses to send it.

The Slack Home tab ends, under a divider, with "This week: N 👍, M 👎", the kept ratings given in
the last seven days (`FeedbackRecorder.Tally`, every current record read over one watcher),
reused for five minutes (one minute after a failed read) and left out when feedback is off or the
tally cannot be read; a new rating shows once the count is read again.

The Google Chat adapter (added 11/4, [`gchat-answer-feedback.md`](gchat-answer-feedback.md)) draws
the mark as two buttons at the end of the message's one
button list, after its choice and link buttons: `👍` (alt text "Good answer") and `👎` ("Bad
answer"), each calling `kage.feedback` with the parameters `task` (the root task id) and `rating`
(`up` or `down`). A text answer carries them as accessory widgets on the chunk the mark is on, its
last. They are drawn only once the gateway has handed the adapter its recorder, and only on a post
in a conversation: a home post (`PostNotifyMessage`) never carries them. A post Chat refuses with
them (a `400`) is posted once more without them, a laid-out one as its layout and a text one as
text. The adapter remembers in the process the buttons each rated message carries (`rated`).

A tap on Google Chat is never a turn and claims no question, so a choice click on the same message
is still one. The adapter logs and drops a tap when feedback is off, when it has no `task`, a
rating other than `up` or `down`, no clicker email, or no space or message name, when it is a
redelivery (the message name and event time, under its own dedupe prefix), and when the recorder
does not admit the sender (`Admits`). Otherwise it records the rating off the pull loop
(`platform: googlechat`, the rater's address, the conversation a choice click there binds to, the
message name, and the message's text as the event carries it as the answer), then patches the
answer with the tapped button `type: FILLED` and the other plain. The patch takes its text and
its other buttons from the message's one layout record when the adapter has one (`ratedLayout`;
"The Google Chat adapter", above): the layout the message shows now, the `✓` line and a tapped
row's line included, with the rating buttons replaced. A message with no record, one from before
a restart, takes the event's text and buttons the same way. An answered message loses its choice
buttons either way, so a tap never restores the choices an answer removed, whether the answered
rewrite has landed or a restart lost its record. A failed write logs and patches nothing; a failed patch logs and
keeps the rating. Taps on one message are ordered by event time. The adapter records each
rater's newest tap on a message when it takes the tap. It records the rating and patches the
message under the message's rewrite lock, and asks for the note after it releases the lock. A tap
older than one the same rater has already made is superseded: it is dropped before it is
recorded, with no patch and no note card. An older tap whose write was already running when the
newer tap came in is recorded and patched, and the newer tap repaints after it. That older 👎
asks for no note while the newer tap stands. A failed write leaves the rater's newest tap
time as it is, so a late older tap stays dropped and the rater's next tap, newer, proceeds. When
the newer tap's write fails, the older 👎 stays recorded and drawn, with no note card; a tap
after that opens a new card. An older tap from
another rater is kept, and leaves the buttons as the newest tap drew them. A tap with no event
time is never superseded.

A kept 👎 then posts the note card, the adapter's one `cardsV2` message (card id
`kage.feedback-note`), in the answer's thread: "What went wrong?", a single-line text input
named `note` labelled "Anything else?" with a 500-character limit, the kept line the Slack box
shows, and Send and Cancel, both calling `kage.feedback-note` with `task` and `rating=down`, and
Cancel adding `cancel=1`. In a one-to-one DM the card posts plainly, since the DM has one reader.
Anywhere else it is private to the clicker (`privateMessageViewer`), and it is not posted when
the event names the clicker by no `users/` name, since it would then be public. A private thread
reply Chat refuses is posted once more at the space's top level, still private; a second refusal
logs and leaves the 👎 kept without a note. A repeat 👎 by the same rater posts another note
card, as Slack opens its box again. Send and Cancel are never turns either: they are
dropped on the tap's checks (a `rating` other than `down` included) and handled off the pull
loop. Cancel collapses the card (a `cards_v2` patch) to the thanks line and the form link. Send
reads the note from `formInputs`, telling a click with no `formInputs` object from one whose value
is empty. An empty value is an empty note, kept and thanked as on Slack. No object keeps no note,
logs a warning, and collapses the card to "The note did not reach me; your rating stands as it
was." A kept note, trimmed and cut to 500 code points, collapses the card to the thanks line and
the form link; `errFeedbackNotKept` (a 👍 replaced the 👎) collapses it to "This answer's rating
changed, so the note was not kept."; any other failed write leaves the card for another Send.
When Chat refuses the collapse patch, the adapter posts the line as a new card to the same viewer
in the same thread.

The Google Chat rewrites keep the rating buttons. The answered rewrite a choice click or typed
reply makes (`gchatAnsweredLayout`) and a later edit that lays out no choices (`answeredLayout`)
put them back after the message's other buttons, filled as last rated, from the adapter's record. For a
message from before a restart the click's rewrite reads them from the event's copy
(`gchatMessageButtons`, which reads the `task` parameter and the `FILLED` button) and remembers
them, so a later edit draws the same. Buttons are told
apart by function (`kage.choice`, `kage.feedback`, `kage.feedback-note`) or link
(`classifyGchatButton`), never by position; the Stop button's `kage.stop` is none of its kinds, since
`classifyClick` dispatches a click by that function first (The Stop button above). Google Chat has no Home tab, so the weekly count
above is Slack's only; it shows nothing more after a 👍, as Slack does not.

An install turns it off with `spec.integration.slack.answerFeedback: false` (default `true`). The
operator renders `A2A_SLACK_ANSWER_FEEDBACK=false` on the gateway only for an explicit `false`, so an
install that never set the field keeps its gateway pod unchanged; the gateway then never looks for
the bucket, marks no answer and hands the adapter no recorder, so a tap on a button already posted
is acked and changes nothing (Slack still fills the tapped icon; no box opens). A Google Chat install
turns it off with `spec.integration.googleChat.answerFeedback: false` (default `true`), which the
operator renders as `A2A_GOOGLE_CHAT_ANSWER_FEEDBACK=false` by the same rule. Either name is
one switch for every backend the gateway holds (`AnswerFeedbackOff`); a tap or note
click on a Google Chat message already posted is logged and acked and changes nothing.
A Teams install turns it off with `spec.integration.teams.answerFeedback: false` (default `true`),
which the operator renders as `A2A_TEAMS_ANSWER_FEEDBACK=false` on a gateway that holds Teams
(`teamsAnswerFeedbackOff`). `A2A_TEAMS_ANSWER_FEEDBACK=false` on the controller-manager Deployment,
the install-wide switch from before the field, renders the same. It is the same one switch.

## The Teams adapter (added 11/16)

The second relay-backed backend (Slack is Socket Mode and Discord a websocket), built on the Google Chat adapter's shape rather than
Slack's: Microsoft Teams delivers by calling a public HTTPS endpoint, which no gateway
backend serves and the operator renders no Ingress for, and the Hermes Teams path
(`agents/platform/scripts/teams_relay_patch.py`) already answered that by putting the
receiver in front of the credential broker. The broker holds the bot's app id and password,
queues each activity from the install's tenant (`TeamsRelay`, `/v1/chat/teams/events`), and
relays replies to Bot Framework (`/v1/chat/teams/api`), so the gateway's `teams` backend
(`a2a/gateway/teams.go`) long-polls that queue with the projected a2a-chat token, acks each
receipt before the turn is handed over (at-most-once, as the Chat adapter argues; the relay's
nack route has no caller here), and posts through the passthrough. The gateway opens no port
for Teams. The public endpoint is its own pod, the Teams inbound receiver (`a2a/teamsinbound`,
rendered by the operator under `spec.integration.teams.inbound`, behind an Ingress the admin
owns): it verifies Bot Framework's JWT against Microsoft's published keys, pins the tenant, and
posts the activity to the broker's intake under a role (`teams-inbound`) that reaches two routes
by POST: that intake and the socket-mode connect call. It answers each activity the broker queues "accepted", except a message
action's click, which it answers with the dialog Teams waits for ("The message shortcut"). The authority block still names what the gateway itself checked
(`teams-relay+allowlist`); the JWT was verified a pod earlier, by the receiver.

The receiver has a second delivery method, Microsoft's socket mode, a preview
(`spec.integration.teams.inbound.delivery: socket`; `https` is the default;
[teams-socket-mode.md](teams-socket-mode.md) has the design). The receiver then
opens no public listener and the operator renders no Service for it. For each of Microsoft's three
geos it asks the broker for a ticket (`POST /v1/chat/teams/socket`, admitted to the `teams-inbound`
role alone), the broker makes Microsoft's connect call with the bot's token, and the receiver opens
a SignalR connection to the URL the ticket names. No activity on a socket is signed: the receiver
checks the envelope's `botKey` against the app id where the HTTPS path verifies the JWT, and the
channel and tenant checks, the broker's intake and everything after it are unchanged.

Identity is Chat's rule with one allowance: the Entra object id Bot Framework asserts
(`from.aadObjectId`, immutable; never the display name or UPN) is the principal, gated by
`allowedUsers` (`A2A_TEAMS_ALLOWED_USERS`, compared lowercased) and, where every user is
allowed, by the sender's own tenant (**The sender's tenant**, below), and
`A2A_TEAMS_ALLOW_ALL_USERS` is the CRD's explicit `allowAllUsers` (default false: an empty list
admits nobody, unlike Chat's raw-list rule). The CRD lets a list name a sender by the Bot
Framework user id too, so the adapter is handed the same list and attributes a sender by
whichever of the two ids it names (`SetAllowedUsers`); the gateway's own check on the author
then sees the listed identity, and an unlisted sender arrives under the object id and is refused
with the usual notice. The conversation's tenant, the one an activity names, is checked twice,
at the broker's intake and again in the adapter (`A2A_TEAMS_TENANT_ID`); the sender's own is a
separate check (**The sender's tenant**, below). The conversation key is `teams:` and the conversation id Teams
gives, whole: a channel message's id already names its thread (`…@thread.tacv2;messageid=…`), a
personal chat's names the chat, so a thread reply reaches the same session as the post that
started it and a personal chat is `dm`. A channel message reaches the bot only when it mentions
it; the adapter strips the bot's own `<at>` mention before the words reach the agent and keeps
anyone else's.

Replies render as Adaptive Cards 1.5 (`adaptiveCards`, on by default), asked for at the full
pane width: headings, bullets, fenced code as a monospace block, a pipe table as a `Table`, a
plain `summary` for the chat list; a card over the 28 KB activity budget posts as text, text
over it is cut with a marker. A long reply reaches the adapter already split: the gateway cuts
a backend's text at its piece size before it posts (`chatChunks`, which carries an open fence
and a table's header into the next piece); the size is the backend's own where it names one
(`PieceSizer`: Teams says 10,000 bytes, so a report's table is one card rather than two with
the header repeated) and Discord's 1,900 elsewhere, so one activity is one piece and the
adapter only fits it under the budget. The chat.notify route (`chat.notify.teams`, `NewTeamsNotifier`)
posts a kanban card's report back into the Teams conversation it came from (the bridge records
`teams:` routes beside `gchat:` and `slack:`; the bus grants, exports and imports carry the
subject beside the other three) and a proactive post into `homeChannel`, a Teams conversation
id (`19:…` or `a:…`, the rule `teamsIsHomeConversationID` and the operator's
`a2aTeamsHomeConversation` share); a top-level post into a channel home lands in the thread it starts, a post into a group
chat or a personal chat lands where it was sent, and a thread-shaped home is refused on both
sides (every message in a thread shares one key, so the relay would store every report under it
and the bridge splice the last one into every turn there). The agent's delivery
resolvers (`chat_platforms.py`, `session_kv_server.py`) name Teams only while the gateway routes
it (`ROUTE_ONLY_PLATFORMS`), so alerts and cron reports reach the Teams home on this path and
the Hermes path is unchanged. A Teams personal or group chat, whose key every message shares,
is a whole conversation to the bridge's incident lookup (never spliced), as a Slack or Chat DM is. A Teams channel
thread is looked up by the `(thread, thread)` row the relay stores for it, so a reply under a Teams home
alert or report finds the stored report, as on Slack and Chat. The rolling
status line edits its own activity through the one PUT the passthrough admits on an activity itself, an update of an
activity at its id (Bot Framework's updateActivity), never the activities collection; the update
carries the card and no `summary`, because Teams renders an updated activity that has one as
that text in a plain bubble and drops the card (the 11-17 live test, settled by two PUTs of the
same card with and without the field). The marks on the person's message (`React`,
`RemoveReaction`, `teams_reactions.go`) are the bot's own reactions on that activity: a PUT of a
reaction id at `…/activities/{id}/reactions/{reaction}` adds one and a DELETE takes it off, neither
with a body, the only path the passthrough admits a DELETE on. The mark tokens show the same emoji
as on Slack, under the ids of Teams's reactions reference (`teamsMarkReaction`); a token with no
id or an ask with no message id calls nothing, and with the marks turned off
(`A2A_TEAMS_MESSAGE_MARKS=false` on the operator, carried to the gateway; on otherwise) nothing is
added or taken off, so a mark drawn before the switch went off stays on its message. A turn that files cards keeps its mark past the
acknowledgement on Slack only, with `KAGE_SLACK_UX` on (`cardsMark`), so on Teams the kind comes off at the acknowledgement,
is drawn again by the mark the cards' plan notify carries (`notifyMarker`), and comes off when the
cards settle it. Teams answers a repeated add or
remove without an error, and a failed call is logged while the mark state still advances
(`drawMark`). The
adapter answers `LineAnswerer` and `WholeLineAnswerer` for every Teams conversation: a
completed task's direct answer that fits one piece is edited onto that line, so the ask gets
one card rather than a card holding ✅ alone above a second (the 11-17 live test showed the
pair on every direct answer); a longer answer posts in pieces and the line ends as the bare
mark, and a task handed to cards ends it as the acknowledgement, as on Chat. An edit raises no
Teams notification where a post does; the trade is taken for a reply that lands within the
ask's own minute.

**Roster.** One page of the conversation's members through the passthrough: a `GET` on
`v3/conversations/<id>/pagedmembers` (Bot Framework's Get Conversation Paged Members) with no
payload, one of the two `GET`s the passthrough admits. The broker writes the query itself (`pageSize=100`,
never a continuation token) and does not pass Microsoft's answer on: it returns each member's Bot
Framework id and Microsoft Entra object id and whether a further page exists, so no name, email or
UPN reaches the gateway. A channel thread has no membership of its own, so the adapter drops the
thread token and reads the channel. Each member is named as an inbound message names its author
(the object id, or the Bot Framework id when `allowedUsers` names that one), so a member who is
also the requester hashes to the same pseudonym; a bot's id (`28:…`) is left out. Complete only
when the broker reports no further page: past a page the roster reports incomplete rather than
paging, as on Slack and Google Chat, and an answer without the more flag is recorded as incomplete.
A read the broker refuses or Microsoft fails is an error, and so is a relay answer with no member
list. The read has its own 5-second limit; past it, as on any error, the gateway snapshots the
requester alone and the turn goes on. The adapter keeps each conversation's successful read for
five minutes from when it was sent, a channel's threads sharing the channel's, and answers a turn
from it without a call. Only a successful read is kept. The recorded membership can therefore be
up to five minutes old.

**The sender's tenant.** An activity names the conversation's tenant, not the sender's, and a
shared channel or a group chat of the install's tenant can hold members of other tenants. An
`allowedUsers` list refuses such a sender as it refuses any unlisted one; under `allowAllUsers`
nothing else would. So with a tenant pinned and every user allowed, in any conversation but a
personal chat (the personal type with an id of the personal form), the adapter reads the sender's
member record before it reads the activity as a
message, a press or a message action's click (`senderTenantRefused`): a `GET` on `v3/conversations/<id>/members/<member>`
(Bot Framework's Get Conversation Member), the passthrough's other `GET`, with the channel's id
for a thread (the thread suffix cut in any spelling of its marker) and the activity's `from.id`.
The broker returns the member's two ids and, when the
record names a tenant, `sameTenant`, whether its `tenantId` equals the install's without regard
to case; the tenant id stays in the broker, a record that names no tenant carries no flag
(unknown is not another tenant), and an install with no tenant configured is refused the read. A
sender whose record names the install's tenant is served. So is one whose Microsoft Entra object
id `allowedUsers` names, with no read, of whatever tenant: the list is the install's own word
for that person, as a `T…:U…` entry is on Slack. One whose record names another tenant gets no
turn and is told once per conversation, on a typed message or a choice press, in one line: with
an object id, the refusal, the id and that an admin can add it to the allowed Teams users, as
Slack's notice to another workspace's member does; with a Bot Framework id alone, the refusal
and no id. A Stop, a rating and a board press are passed by in silence, and so is a message
action's click, which the receiver has already answered. One click is told: where the read is
refused because the bot is not in the conversation (the broker carries Bot Framework's
`BotNotInConversationRoster` under `teams.code`), the adapter opens the clicker's personal chat
(`OpenDirect`) and posts a one-line notice there, once per clicked message, quoting up to 100
characters of the picked message as inert words and saying to add the bot or paste the message
there (`noticeBotNotInChat`). What is remembered is the conversation, the clicker and the
message's id, so a second click on the same message, or a redelivered one, adds no notice and a
click on another message gets its own; a click that names no message is remembered by the
conversation and the clicker alone. That memory holds 2048 entries and is emptied whole at the
cap. Nothing caps the notices one clicker can draw: each distinct message they click costs one
read, one open and one post, all to their own personal chat. No turn starts, and the notice names neither the tenant nor the install,
since the clicker's tenant is unknown. Any other read that fails, takes
over 5 seconds or carries no flag (a record that names no tenant, or an older broker, which
refuses the read) refuses the sender with a warning in the log and no notice. Both answers are kept
for five minutes per sender and conversation (2048 entries, the oldest evicted); a failed read is
not kept. The read runs on the pull loop, so a sender's first message holds the next activity for
as long as the read takes. Microsoft's schema gives the member record a `tenantId`; no captured
record of a shared channel's external member has confirmed it yet.

With `backend: hermes`, the Planning Agent's adapter makes the same check on each message
(`_sender_tenant_refused` in `agents/platform/scripts/teams_relay_patch.py`): the same read, the
same answers kept for the same time, the same notice text. It reads no presses, so it has none
to pass by, and it posts the notice on its event loop, as it posts its allowlist refusal, with a
5-second timeout on the post's request. The broker admits the read from either consumer's role.

`OpenDirect` opens the personal chat between the bot and
one person through Bot Framework's Create Conversation, which the passthrough admits in one
shape: a `POST` to `v3/conversations` that names one member, a person by their Microsoft Entra
object id or their bot-scoped user id. The broker writes the body itself (the bot, the install's
tenant, one member, no group, no first activity), refuses any other key and any install with no
tenant configured, so the adapter sends the member's id and nothing else. The call goes to the
global service URL, since no activity has named a regional one for the person. Microsoft documents
a 403 for a person the app is not installed for. Like Slack's and Google Chat's, it does not
consult `allowedUsers`: the list gates who the bot answers, not who the gateway may open a chat
with. The Teams adapter has one caller, `noticeBotNotInChat`, the notice to a message action's
clicker in a chat the bot is not in; on the other backends the gateway ships the primitive and
nothing calls it yet.

A running task's line carries a Stop button on its card (`teams_press.go`): one Adaptive Card
`Action.Submit` whose data names the task. Teams delivers its press as a message activity with no
text, the button's data as its `value` and the pressed message as its `replyToId`, and asks the
bot's endpoint for nothing in return, so a press travels the queue like any other activity.
`Action.Execute` would not: Teams sends it as an `invoke` and shows the presser an error unless
the endpoint answers at once with what the press should show, and the receiver in front of the
queue answers before the gateway has read the activity. The one invoke it answers with a body
is the message action's, whose answer is fixed. The adapter turns the press into what Google Chat's
is, `IntentCancel` marked a click, naming the task and the pressed message, so the requester gate
and the answer on the line are the ones "Who may press Stop" and "The Stop button" describe
(`stopGatedBackends`, `lineStopBackends`). The button rides the card: a line that goes out as
plain text (`adaptiveCards` off, or a line too large for a card) has none, and a typed `stop`
is the way to stop there. A typed `stop` on a task with a line is answered on the line as a
press is (`isChatTypedStop`), so a line never keeps a live button beside a posted "cancel sent".

An answer the relay marked for feedback carries its rating controls on the same card
(`teams_feedback.go`; "Answer feedback" above), and Teams answers whole on the task's line, so
`answerOnLine` hands the adapter `OutMessage.Feedback` with the answer. A post the agent made on
its own (an alert, kept through the triage that edits it, or a report) carries them under the
id the notifier marked it with, and a press on one is recorded under that id. 👍 is an `Action.Submit`
like Stop's. 👎 is an `Action.ShowCard`: it unfolds a form in the card on the presser's screen
alone, with the note box, the kept-for line and a Send button, and Send is the press, carrying
the note as an input beside the rating. Teams has neither Slack's modal, which needs an answer to the press that the queue cannot
give, nor Google Chat's private card; so a 👎 is recorded when it
is sent, with a note or without one, and has no Cancel. The adapter checks the presser as the
gateway checks a sender (`FeedbackRecorder.Admits`), records the rating off the pull loop, and
redraws the card with "Feedback recorded. Thank you.", which names neither the rater nor the
rating because the card is the conversation's; a card the line would push past the activity
budget is not redrawn (`teamsFitsCard`), since it would go out as text without its controls.
The form's kept-for line is drawn before any press, so on an answer it always names the
question; on an alert or a report it says only the post is kept. It remembers a bounded number of rated messages
(`teamsRatedCap`) in memory; a press on an older one, or on one from before a restart, is
recorded without the answer's text and without the redraw, and a re-rating that carries no
answer keeps the answer already kept. A triage edit of a rated alert draws it without the
recorded line, which the next rating adds again.

**Chat messages on Teams.** With cards on, a `kube-agents.chat/v1` message is laid out as the
same Adaptive Card text takes (`teams_chat.go`): the renderer writes the message's blocks in the
schema's order as the markdown the card builder reads (headline in bold with the note, detail,
the plan with a status mark per item and a tick or an open mark per step, or the rows as
bullets with the severity in bold, the `after` lines, and the fold drawn open with its table as
the card's table), and puts the buttons under it: a choice as an `Action.Submit` whose data
carries its reply, its index and its label, a link as an `Action.OpenUrl`, then the running
line's Stop button and the rating controls. A home post
goes through `PostNotifyMessage`, laid out the same way. A card that fits one activity only
without the rating controls is posted without them. A
layout that draws nothing, or whose activity would pass `teamsMaxActivityBytes`, is refused
(`ErrLayoutRefused`) and the gateway posts the text; with cards off the adapter answers
`ErrTextOnly` as before. The shared cases lay out as the golden files in
`a2a/gateway/testdata/teams-chat/` say (`TestTeamsChatGolden`).

A row that carries `tasks` and `actions` (the board-health card's; "The board-health card's
buttons" under the Slack adapter) gets its Retry and Drop under the row itself, as an
`ActionSet` in the card's body (`teams_board.go`), so the rows are not numbered. A press is
never a turn: the adapter admits the presser by the inbound allowlist (`BoardAdmits`), sends the
action over the board route off the pull loop, and redraws the row from the card it remembers:
the buttons give way to Google Chat's settled line, with who pressed and the time in UTC, and a
press that did not land keeps the buttons under a line saying so. One press per row at a time,
and a press on a row the remembered card has settled acts on nothing.
A press carries no card content, so on a card the adapter no longer remembers, one posted before a
restart included, the press still acts and its line is posted in the conversation as a new
message that opens with the row's text, which the buttons carry. The session-kv relay hands its cron cards to the gateway for Teams as for Google Chat
(`CARD_PLATFORMS`): the board-health card, the fleet-audit cards and the alert title that heads
the plan.

A press of a choice (`teams_clicks.go`) arrives as the Stop press does and becomes the turn its
reply spells (an older incident option's reply is cut to its fixed option reply:
spec-a2a-payloads.md, "Chat messages"), marked a click, from the presser, so the allowlist
decides as for a typed
message. Teams acknowledges a Submit with nothing and leaves the buttons pressable, so the
adapter keeps the Google Chat adapter's bookkeeping: one press waits on the gateway's verdict
at a time, the first verified answer stands (`InboundVerified`), and the card is edited to its
text with `✓ name: choice` under it, its choices gone and its other buttons kept. A typed reply
in the conversation of an open question answers it the same way, unless it is a command; a
next step takes no typed reply. The line stays through a later edit that lays out no choices,
and an edit that lays choices out asks anew. An update replaces the whole card and a press
carries none of it, so a question the adapter no longer remembers (posted before a restart, or
past its `uxCap` remembered cards) is answered by a post of the line in the conversation, named by
the label the button carried, unless the button is a next step's, which answered no question; the same post follows an edit that fails or a card the line
would push past the budget.

While card work is open in a conversation with nothing on screen that shows it, the adapter
keeps Teams's typing indicator on there (`teams_typing.go`): a `typing` activity posted through
the passthrough, and again every three seconds. Teams draws no Working… status, the mark on the
person's message is easy to miss,
and an acknowledgement or a plan sitting unchanged does not read as work. The indicator is
wanted while the conversation's session mark has an open ask that is not blocked
(`MarkObserver`), which is how card work the gateway cannot see is known, as it is for Slack's
Working… status (`slackSession.wanted`); a blocked settle (the work waits on the person) stops
it. It is not posted while a chain the gateway started is running there (`TaskObserver`), nor
within one interval of that chain's end. A live run showed why: Teams leaves the indicator on
screen for about twenty seconds after the last post unless a new message from the bot clears
it, and a chain's answer is an edit of its line, so typing beside a running chain sat under its
answer. The hand-off's answer is a new message, and each new message the adapter posts holds the
indicator off for one interval, since a card's answer is posted before its mark settles. The
indicator stops ten minutes after the ask opened, the newest chain started or ended, or the
adapter last posted or edited a message in the conversation, whichever is latest
(`teamsTypingMax`), since only a notify settles an older ask; a later chain, or an edit of a
message one interval on, starts it again, and a new message does not, since it is usually the
answer. A post that fails is dropped and the next
one tries again. Teams accepts the post in every conversation and draws it only in some: a
live run showed the indicator in a one-to-one chat with the bot and nothing in a channel
thread, so a channel has the line and the plan alone.

The operator arms it from the CR (`a2aTeamsArmed`): `spec.integration.teams.backend` is `gateway`
or `hermes`, and a CR that names neither gets the gateway. The field has no schema default, since
the API server would write one into every stored object it reads; the operator reads absent as
`gateway`, unless it runs with `A2A_TEAMS_BACKEND=false` on the controller-manager Deployment,
which keeps every such agent on the Hermes consumer. The field wins over the variable either way.
Before the field, the arm was that variable set to `true`, so the upgrade that brought the backend
moved no Teams install. With the backend armed and Teams enabled, the gateway gets
`A2A_TEAMS_RELAY_URL` (the broker), the gates, the
tenant and the home channel, and the relay token volume the Chat backend shares. The broker
admits the gateway as a caller, on its ingress NetworkPolicy and by the a2a-chat audience
(`a2aRelayCaller`, which Chat alone used to decide), and its `/v1/chat/teams/` routes admit the
a2a-chat role beside the chat role only while the operator renders
`CREDENTIAL_PROXY_TEAMS_A2A_CALLER=true` on the broker beside the arm (`_teams_route_roles`),
so a Chat-armed gateway on an install whose Teams stays on Hermes cannot reach that queue. The
agent side lists `teams` among the platforms it reports
cards back to and posts home to (`A2A_NOTIFY_CONVERSATIONS`, `A2A_NOTIFY_PLATFORM`). The Hermes
`TEAMS_RELAY_URL`, its platform env and its `platforms.teams` config are not rendered
(`teamsOnHermes`); the broker keeps its app credential either way. The people reading opens
whenever Teams is not on Hermes.

## The console adapter (added 9/23)

The web console's chat door. Not a chat product's ingress: the browser is a bus client
already (the `web` read surface), so the door is on the bus too, and the identity story is
the one every other writer here has.

**Transport.** Core NATS, no stream. The browser publishes a frame -
`{"messageId","text","kind"}`, `kind` defaulting to `text`, with an optional `addressee` and
`parameters` that send the turn to an AgentProfile ("Routing to AgentProfiles"), and an optional
`replyTo`, the task a notify frame reported on, when the turn answers that report (sent by the MCP
server's `send_message(reply_to=)` and by the page's reply button; the gateway puts it on the
submission as a `replyTo` part, `spec-a2a-payloads.md`, and the relayed report ahead of the turn) - to
`chat.console.<token>.in`, or to `chat.console.<token>.confirm` for a click on a confirm button
(added 10/30): the same frame, which the adapter delivers with the confirm intent, so its task is
submitted with `TaskParameters.ChangeRequested`. The subject is the only route to the confirm: a
frame on `.in` with `kind` `confirm` is dropped as an unknown kind. A frame on `.in` while such a
task runs is not steered into it: the console's human and its MCP server publish there as the same
author, so the gateway refuses every steer into a change-requested task and tells the tab to stop
it and confirm again. The adapter posts the gateway's
own notices back as `{"messageId","text","edit"}` on
`chat.console.<token>.out`. A turn frame may also name `replySubject`, `a2a.console.reply.<32 lowercase hex>` and nothing else (#9346). Once the gateway admits the turn (after the conversation's owner check, so on an owned conversation only the owner's turns count), the adapter publishes every frame of that conversation to it as well as to `.out`, until the next admitted turn names another or none (a stop or a status ask included), or two hours pass; a session-cap retry leaves it unless the retry claims the conversation. A refused frame's notice goes to `.out` and to that frame's own reply subject, never to the current one, so an owner's stream carries no one else's refusals. An unowned conversation is the shared read-tier principal's, whose output any console reader already sees on `.out`; a reply subject there is a mirror that hides nothing, and it is how a turn with no login token (a port-forward) gets its answer. Anything other than that shape is ignored and logged. The mapping is the leader's, in memory: a restart or a lease handover drops it. The web console, whose bus identity can't read `.out`, names a random one on every frame and reads anything it missed through the read route; only it subscribes to `a2a.console.reply.>`. A chain's one terminal frame (`kind: result`) also names the inbound frame whose turn started it (`inReplyTo`, the root's recorded `messageId`, never caller text), so a client takes the one result that answers its own frame whatever the chain's shape: a delegation, a wake carrying the answer, or cards. An older gateway leaves it off. A frame whose turn starts no chain gets a frame of its own that ends the turn, naming it in `inReplyTo` (#9982). On a refused frame's own reply subject its notice is `kind: refused` and names the frame. Its copy on `.out` is a plain notice, with no kind and no frame named, as before: a client that predates the kind (the MCP server, which deploys apart from the gateway) reads only a frame with no kind as a notice, and anyone with the conversation's token can have a frame refused with any id. A frame the conversation's owner check admitted and the gateway handled without a task (a stop, a status ask, a command, a steer into the running task) gets `kind: notice` with no text, after the notices that answer it, on the same connection, on `.out` and that frame's own reply subject. A typed `Confirm proposal` or `Cancel proposal`, answered ahead of the owner check, gets it on its own reply subject alone. A stop that sends a card-stop control gets it after the control's answer. A stop that arrives while a control is in flight gets it after its notice that the answer is coming, and that answer follows on the conversation, not on its turn. A frame the session cap's line holds, waiting or behind a waiter as a follow-up, gets nothing until it is handled, or until the line lets it go (a stop, the wait bound, the gateway stopping), when it gets one after the notice that says so. On an unowned conversation with a turn waiting at the cap, another frame's status or stop notice goes to the waiting turn's reply subject, which that frame didn't take, and its end to its own. An end on `.out` names an admitted frame's id, so on an unowned conversation, which is the shared read-tier principal's, a frame sent with another's id while that one waits can end it for a client reading `.out`; the web console reads only its own reply subject. A steer's turn so ends before the running task does, and that task's answer, mirrored to the steer's reply subject, reaches a client only through the read route. A profile task's status line also names its task and profile
(`taskId`, `addressee`), since a console client can't see the profile's submission on
`a2a.submit`. A top-level profile task's line also names the inbound frame whose turn started it
(`inReplyTo`), and a client takes only the line that answers its own frame as its turn's task. A
delegated child's line has `taskId` and `addressee` but no `inReplyTo` (#9238), so a client can tie
the child's line and its edits to the child and never takes it for the turn's own task. It names
the task that delegated it instead (`parentTaskId`, #9395), so a client walks from its turn's task
down to each child and grandchild. An older client ignores the field, and a gateway that predates
it sends a child's line without one. The tool steps of the task a console frame started, whether it
went to the platform agent, a profile or the conversation's session pod, go out live as step
frames (`kind: step`), on `.out` and the conversation's current reply subject like every other
frame. Each names the frame (`inReplyTo`) and the task (`taskId`), and has no text. Its `step` is
`{kind: "tool", tool, text, truncated?}`: the tool and the activity entry's title, scrubbed again
and cut at 4 KiB as the run read's steps are (`truncated` set when it was cut), and never
the call's input, result, error or call id. A delegated child's steps, a wake's and a canceled
task's are not sent, nor thinking. One turn gets at most one step frame every
250 ms, except at the task's end. A step inside that window replaces the one waiting, and the frame that goes out carries
`stepsNotShown`, the steps skipped since the frame before it (never a running total; a client adds
them up). After 50 frames with a step, one frame with no `step` carries the count skipped since
the last frame, and nothing more goes out until the task ends, when one more count-only frame
carries the steps since, if any. A step still waiting when the task ends goes out before its
terminal frame; a canceled task's is dropped. A step frame never ends a turn and is never a result
or a report. An older client ignores the kind. (The
browser page that read `.out` was removed in #8861; the MCP server is the console client today.)
Outside `a2a.>` on purpose: this is chat transport, not bus protocol, and the payload spec's agreement rules do not apply to it. Each task's end goes out
on `.out` too (added 10/22), as every observer is told it (`observeTaskTerminal`): once per
delegation chain, under the task the turn started, with the hand-off rule applied. It is one
frame with `"kind": "result"`, the A2A `state`, the task the turn started as `taskId` and the
agent that turn was addressed to as `addressee` (not whichever agent answered at the chain's end),
and `messageId` `r-<taskId>-<state>`, so a repeated end (a redelivery, a heal) repeats its id while
a different end of the same task (a never-started heal, then its late completion) is a new frame. An
end the gateway declared itself (the bus unreachable, a task released for producing nothing) is
worded as the page's notice is. A completed
task that handed work to kanban cards and left them unsettled at turn end (the bridge's `handoff`
artifact; emitted on routed chat origins such as Slack, Discord, and Google Chat where
`waitKanbanInTurn` is false and the turn returns immediately so the client receives card completion
via `chat.notify.*`, or when a turn ends with cards still unsettled) carries `"cardsPending":
true`, so a client waits for the cards' notify frames. Any task of a chain may file them, a
delegated child usually does, and several children of a batch may, so the mark is kept on the
chain's root history entry (`CardsPending`, beside `CardsAnswer`), where it survives a gateway
restart, and the chain's end takes it once; on console, MCP and A2A door origins, and on a session's
single platform child (its authority's `via.waitCards`; #8909), only
(`waitsForCardsInTurn`), the bridge's `api` executor instead
holds the turn open in `waitForKanbanCards`, streams specialist card progress and synthesis steps in
turn, folds settled card results directly into the task's `result` artifact, and clears `cardsFiled`
so no `handoff` with `cards` and no `"cardsPending": true` is emitted once the cards settle in turn
(a delegated child on a recorded route other than the console's, the inject door's included, may
publish `handoff` with `cards-reported` instead, which is not a cards-pending signal). Without
`"cardsPending": true`, no unsettled handoff remains and the client need not wait. Its text is the
deliverable for a completed task and the gateway's notice
otherwise. A chain that ends at a child with no wake (the session could not take one) ends failed,
carrying the notice; a console client reads the child's answer from TASKS. A kanban card's post into the conversation is a frame too, with `"kind": "notify"`, the
turn it reports on as `replyTo`, and `"report": true` on the card's report alone ("Proactive posts:
the chat.notify route", the console's route). A notice carries none of those fields, so a client
waiting on a turn can tell the three apart. The
page reads answers from TASKS and gets the notices, so it skips the result frames, and a lost result
frame costs it nothing. It shows the notify frames, which it has no other source for; one whose
frame carries the report mark and names its turn gets a reply button under the text, in a pane that can send, and the next
typed turn after a click carries that `replyTo` on `.in`, so the agent's follow-up opens with the
report. A card's
report is not on TASKS, so a notify frame published while no client holds the conversation's `.out`
subscription (the tab closed, a page reconnecting, the MCP server restarting) is lost: core NATS
keeps nothing, and the notifier answers the card as posted. This is a known limit of the
kanban-era route; card reports become bus child results with the profile dispatcher. A console client such as the MCP server reads each task's end from these frames as it happens. `.out` is not on a stream, so a result frame published while the client is not subscribed (a restart, a reconnect) is not replayed. The `console` and `console-mcp` identities hold TASKS consumer grants, so the client recovers a missed end from the task's own events there. Turn answers to a follow-up inside a live task are not
sent; that client reads them from TASKS or waits for the end. An answer past 256 KiB, or one
whose escaped frame would pass the server's `max_payload`, is cut and says so; TASKS keeps
it whole. An `.in` frame published
while no gateway subscription is live (the gateway restarting, or the NATS config not yet
rolled) is dropped by core NATS without trace; the browser sees only a pending entry that
never attaches. A receipt frame on `.out` is the natural follow-up for the page.

**A turn the client gave up on (#10021).** A client that stops waiting for a turn says so with a frame of `kind: cancel` on `.in` whose `cancel` names that turn's `messageId`. It carries no text. A `.confirm` frame of that kind is dropped. After the owner check, the gateway cancels the running task if its chain's root was started by that frame, the same cancel a typed stop sends, but with no card stop and no withdrawal of the person's pending proposals. If the session cap's line holds the frame, it is taken out of the line: a waiting turn as a stop takes one, its follow-ups with it, or a single follow-up alone. If neither applies, nothing is stopped and the gateway says so. In case the cancel is lost, a turn frame may also carry `deadline`, the client's give-up time in Unix milliseconds: it is recorded on the chain's root (`clientDeadline`) if it's in the future and within two hours. Ten seconds after it passes, if the chain still runs, the gateway cancels it itself. A timer does this, and so does the conversation's next turn, before it is routed, which covers a timer lost to a restart. Either way, the next message starts a turn of its own rather than steering into the abandoned task. The web console sends both: the deadline on every turn, and the cancel when its own turn timeout passes after the gateway answered. On the JSON route it also sends the cancel when the request ends, a closed tab included. The streamed route doesn't end on a closed tab, so there the deadline is what cancels the turn. It holds the tab until the gateway answers the cancel or ten seconds pass, then shows what it heard. A cancel whose own turn ends with no line before it was still taken: on an unowned conversation, a turn taken out of the line gets its line on that turn's reply subject, so the page says the gateway took the cancel and to check the conversation for the outcome. Only no end at all reads as heard nothing back.

**Conversation.** `console:<token>`, one dot-free DNS-1123 label per browser tab, kind `dm`.
The gateway treats it like any DM: one session per conversation, spawned on the first turn,
reaped at the idle TTL.

**Identity.** The `console` NATS user and `console-mcp`, the MCP server's user, are the only
principals granted publish on `chat.console.*.in`, and `console` alone on
`chat.console.*.confirm` (spec-nats-deployment.md, the console surface). So a frame on either
is from a console client, and the adapter reports that as the author; the gateway resolves it to the fixed
principal `nats:console`, `verifiedBy: nats-grant`, with no mapping table - the mechanism is
the connect-time grant, which is the same subject-derived identity `identity` was retired in
favour of. That resolution is bound to the console conversation: the string `console`
arriving on a Discord conversation is an unmapped id and drops. One shared principal is the
posture until the account split gives each person a credential, at which point the entry
becomes one inbound subject per principal and nothing else here changes.

**Backend per message.** One gateway process runs every armed chat backend and the console
together, through a mux that dispatches `post`/`edit`/`roster` on the conversation prefix.
The console stamps its own messages, the mux stamps every chat-backend message that names no
backend with the key of the adapter that delivered it, and the inject and A2A doors each stamp
their own beside the mux. So `authority.requester.backend`, the drop notice and verification
name the backend the message came in on. Where there is no message to ask (the relay holding a
session record), the conversation prefix answers the same question. `openDirect` takes a user
id as `<backend>:<id>` and goes to that backend with the bare id. The direct-message rule is
the mux's: a chat backend name the mux knows (`gchat`, `slack`, `discord`, `console`) that is
not armed is refused by name. With exactly one real backend armed, any id without a known
backend prefix goes whole to it; with several, a bare or unknown-prefixed id is refused. With
no real backend, as on an inject-only eval install, the console is the only chat backend and
runs without a mux. There the console alone refuses every direct message, so no refusal names a
backend. With no backend and no
door, `A2A_CONSOLE_DOOR=true` lets the gateway start on the console alone; the operator renders
it on every next gateway (2026-10-22), so every `mode: next` install runs one.

The inject door, when armed, sits beside the mux rather than inside it, for the reason in "A
side door, not a fourth backend" above: the gateway finds the door's probe and observers by
type assertion on the top of the adapter stack, and the mux has no probe and no key for an
`inject:` conversation. The mux does pass the task observer calls and the session lookup on to
the backend that owns the conversation, since the Slack adapter learns its session threads
from them. The console runs whenever the gateway runs, so an inject-only gateway also exits when the console
adapter does.

**The console outlives each chat backend.** The console is the way in when chat is broken, so
the console and the chat backends do not share a fate. When the console adapter stops, the
gateway exits and restarts. When a chat backend stops (a bad or revoked Discord or Slack token,
a Socket Mode give-up), the mux logs `chat backend stopped` at error with the backend in a
`backend` field, and runs that backend again after a delay that doubles from one second to a
one-minute cap, while the console and the other chat backends keep serving. A run that lasted at least the cap starts the doubling over. A backend
that returns without an error while the gateway is still running has stopped all the same and is
handled the same way. Google Chat never takes this path, since its adapter retries pulls itself.
A dead chat backend therefore shows as that log line on a Running pod, not as a restart.

**Bounds.** A frame's text is capped at 16 KiB; over it, the frame is refused with a notice
naming the cap. Empty, malformed and mis-shaped frames drop with a log line each, as does a
frame whose `kind` is anything but `text`, except `cancel` on `.in`, which carries no text (see "A turn the client gave up on" above). At most 8 turns wait behind one console
conversation: a chat platform paces its own senders, but the console credential can publish as
fast as it likes, so past the cap a frame is dropped. The first drop in each fill logs and posts
one notice, and the rest are silent until the conversation has room again. A NATS render that predates the console identity,
or a NATS pod not yet rolled onto the new one, refuses the adapter's subscription
asynchronously; the adapter logs that with the remedy rather than boot-failing,
because the chat backend beside it is still good.

## The A2A door (added 9/24)

The gateway's ingress for an agent caller: an A2A client (Antigravity, an ADK agent, the MCP
bridge that fronts Claude, `curl`) that speaks the A2A protocol over HTTP. A second side door
beside the inject door, built on the same contract, and differing in what it speaks rather
than in what it may do. This section is the door as `a2a/gateway/a2adoor.go` implements it.

**A side door, again.** The inject door's reasoning holds unchanged. The door holds no bus
credential, mints no id the bus sees and writes no `authority` block; a verified caller's
message becomes an `InboundMessage` into `handleInbound`, and from there the turn is a chat
turn - routed by the same matcher, subject to the same first-event grace, relayed back through
the same `post`/`edit`. It sits beside the mux with the inject door, under the composite that
forwards the gateway's probe and observers by conversation prefix, and it is not counted by the
one-real-backend guard for the reason the inject door is not. Either door alone starts a
gateway; with both doors and no real backend the default attribution is the inject door's, and
every message through either stamps its own backend.

**Wire.** JSON-RPC 2.0 over HTTP at `/a2a`, and the agent card at
`/.well-known/agent-card.json`. Four methods:

- `message/send` is a turn. The door answers with the A2A `Task` once the submission is on the
  bus (`TaskObserver.TaskAccepted`, the inject door's rule: a caller is never handed an id whose
  terminal cannot come), or with the gateway's reply as an A2A `Message` when the turn started
  no task (a status answer, a steer, a refusal). `configuration.blocking: true` holds the call
  until the task's terminal, bounded, which is the one-call `curl` demo. `message.taskId` names
  a running task of the caller's own and lands the text on its conversation, where the gateway
  treats it as a steer. `message.messageId` is the dedupe key: a retry after a dropped
  connection is answered with the task the first attempt started, and starts nothing. Across a
  gateway handover this holds for a send whose first attempt started a task: the gateway stamps
  a hash of the caller, the `messageId` and the text on the task's entry in the conversation's
  record, and answers a repeat on that conversation with the task while the record lists it and
  the task can still be read (a terminal on its stream, or still running). A retry of a turn
  that started no task (a steer, a status answer, a refusal) runs again, and so does a retry of
  a task that can't be read. A send that names a `messageId` and no `contextId` is given a
  `contextId` derived from the same three, so its retry reaches the same conversation, while a
  reused `messageId` with other text gets a conversation of its own. On one gateway a
  `messageId` reused on another context is refused; across a handover it starts a new task,
  since the record that would refuse it is the other context's.
- `tasks/get` returns the `Task` as the door holds it. Scoped to the caller: a task another
  caller started is not found rather than forbidden, so the door confirms no id it will not
  serve. A task the door doesn't hold in memory (after a gateway restart, a failover to
  another replica, or an eviction) is read from its conversation's session record and the
  task's stream: a door task keeps a `doortasks.<id>` index entry, naming its conversation, for
  as long as the conversation's record lists the task (its last 50 tasks, delegated work
  included, until the session is reaped), and the read answers only
  the caller whose conversation it is. A terminal on the stream gives that terminal and the
  result; with no terminal, the state the stream shows is given only while the record still
  holds the task as active.
  Such a task carries `metadata.recovered: true`, and has no posts in its history. Past that
  (the record no longer lists it, or its end has left the stream) the door doesn't know the
  task. Every not-found answer (`-32001`, here and for `tasks/cancel` and a follow-up's `taskId`)
  carries `data` a client acts on without reading the message: `reason`, `servingSince` (when
  this gateway started serving the door) and `mayHaveRun: true`. `reason` is `evicted` for the
  caller's own task the door dropped to stay inside its bounds, and `not-held-since-serving`
  for anything else: a task past the read above, the caller's own task evicted so long
  ago that the door no longer remembers it (it keeps 4096 such ids), and equally another caller's
  id or one no door minted, so the answer still confirms nothing. A client that resubmits with a
  new `messageId` starts the task again and should expect possible duplicate work. After a
  `not-held-since-serving` answer a resubmit with the original `messageId` starts it again too:
  the door could not read the task back, and neither can the gateway's dedupe. A repeated
  `messageId` is answered with its original task only while that task can still be read (on the
  same gateway, or across a handover while its record lists it and its stream or the record says
  how it stands), and on the same gateway after an `evicted` answer, whose message says so.
- `tasks/cancel` is a cancel turn on the task's conversation - the same `kind: cancel` envelope
  the inject door's cancel route and the chat path's `stop` publish - answered once the cancel is
  on the bus (`TaskObserver.CancelPublished`) with the `Task` as it stands. The executor decides
  when the task is canceled; the client polls `tasks/get` for that terminal as for any other. Once
  a cancel for the task is on the bus, any later `tasks/cancel` (a retry after a lost response,
  or one queued behind the first for the conversation's turn) is answered with the `Task` and
  publishes nothing, whatever terminal it has reached since. That terminal reads `canceled` even
  when the executor finished the turn before the cancel took, since nothing a canceled task writes
  afterwards reaches the room or the door ("Stop"). A task that ended with no cancel published refuses
  one with `TaskNotCancelableError` (-32002). A queued cancel checks, while it waits and in the same
  critical section as any claim, whether a cancel is on the bus or the task has ended. It answers as
  soon as either is true, without taking a turn (#5777).
- `message/stream` is refused as unsupported and the card says `streaming: false`. It lands
  next, as SSE frames from the same observer hooks.

Only text parts are accepted. A data or file part has no home on a chat turn, so it is refused
at the door in the protocol's own terms rather than dropped.

**The Task object** is assembled from what the relay posted on the door's conversation, which
is what a chat user would have read. The rolling progress line (`startTask`'s placeholder, which
the relay edits) is `status.message`; the state is `submitted` from `TaskStarted`, `working` from
the first edit, and the terminal state from `TaskTerminal`, whose reason - the executor's
terminal status message, verbatim, which is `reason: <token>` on a failure - replaces the line
on a terminal that carries one. Every other post under the task is an agent message in
`history`, after the caller's own; every message inside the Task carries the binding's
`kind: "message"`, which the bus payload's own message struct does not. On a completed terminal
the task's one artifact, named `result` as the bus names it, is the deliverable the relay hands
the door whole before it posts it in chat-sized chunks (`DeliverableObserver`; the heal path
hands over the artifact the stream carries), so the chunks stay history and the artifact is
never inferred from a post's position. On a canceled terminal the Task shows one artifact only when the executor's canceled result carries the `cardStop` part's result form (a cancel that stopped the turn's Kanban cards, #5528): the `result` artifact with `canceled; ` and the gateway's own reply for that result (`cardStopReply`, titles cleaned as there) and the `cardStop` data part re-encoded from the parsed result, the same schema the card-stop control returns (`CardStopObserver`, handed over by the relay and the heal path before the terminal, bounded like the deliverable, with the part dropped rather than cut and `metadata.resultTruncatedFrom` set). The gateway writes both halves, so none of the executor's text and no field the schema doesn't name passes through: a canceled turn's other output (a partial answer chunked into the same artifact, any other data part) is never rendered, as before. The part names only the caller's own session's cards. A turn that delegates is one Task through its whole chain
("Sessions by default"): the child's and the wake's posts land in its `history`, and the wake's
result is its artifact. A chain that runs past the gateway's task deadline is no longer exempt
from the door's conversation cap while the caller waits, which is a known limit. The door keeps up to 4 MiB of it; a longer deliverable
is cut at a rune boundary with `metadata.resultTruncatedFrom` carrying the original length, so a
client can fall back to `history`, which carries the chunks whole. Everything the door keeps per
task (the caller's text, the posts, the deliverable) is summed across tasks under a 64 MiB budget;
past it the oldest tasks are gone whole, the protocol's `not found`, as under the task-count cap.
A turn's reply is assembled from a per-conversation log bounded in bytes too, and a reply whose
head fell off it says so in `metadata.postsEvicted`. A completed task the relay
handed nothing for (a non-text result) renders no artifact. `metadata.terminalSource` carries whose word the terminal
is, for the reason the inject door's read route carries it. A2A clients read exactly `status`,
`artifacts` and `history`, so nothing here is invented for them. Not mapped yet: an executor's
non-final `input-required` reaches `history` as the relay's ask line, not `status.state`, which
stays `working`; no executor in this tree publishes it, and the streaming change carries status
events through as they come.

**Conversation.** `a2a:<caller>:<contextId>`, kind `dm`. The caller is part of the key so two
callers naming the same `contextId` do not share a conversation; a caller that sends none is
minted one and reads it back on the `Task`. `Roster` is the caller alone, complete;
`openDirect` returns the caller's last conversation, as on the inject door. A Google-verified
caller (below) is `:google:<email>` inside the door and an Entra-verified one `:entra:<object id>`,
so their conversations are `a2a::google:<email>:<contextId>` and
`a2a::entra:<object id>:<contextId>`: an eval caller may not contain a colon, so no eval key starts
`a2a::` and no eval caller equals a verified one, which keeps the three classes' conversations and
task scopes apart even though the static token's holder names their caller freely.

**Identity, first version: the eval class.** The caller names itself - the `X-A2A-Caller` header,
or `message.metadata.caller` for a client that cannot set headers - and is resolved through the
door's **own** principal map at the prefixed key `a2a:<caller>`, whose value must be an eval
identity. The three refusals are the inject door's, and for the same reason: the door takes its
caller from the request, so the map is the only thing between a token holder and a principal of
their choosing. An unmapped or unnamed caller is refused with a JSON-RPC error and starts nothing;
nothing is defaulted. `verifiedBy` is `a2a-bearer`, its own value, so an external agent's
submission and an eval harness's are distinguishable downstream even though both resolve into
the eval namespace today.

**Identity, second class: a developer signed in with Google.** A bearer that is not the door's
static token is checked, when `A2A_DOOR_GOOGLE_CLIENT_ID` is set, as a Google OAuth access
token (with the Entra class also armed, only a bearer carrying Google's `ya29.` prefix comes
here; every other bearer goes to the Entra class):
Google's tokeninfo endpoint must answer for it with the install's one pre-registered client as
its audience or authorized party, a verified email, and an expiry still ahead. The email, as
Google sent it, is the principal - the same string the Google Chat adapter carries for the same
person, case-preserved as Chat keeps it for the audit join - admitted only if it is on the
door's allowlist (`A2A_DOOR_ALLOWED_USERS`, compared case-insensitively; empty admits nobody, and
there is no allow-all). The door checks the list before it holds any conversation or submission for
the caller (the verifier's cache of the token's verdict is the one thing kept, bounded in
bytes), so an account off it cannot fill the door's bounded state, and the gateway checks it again before it
resolves the principal. The authority block records backend `a2a-google` and
`verifiedBy` `a2a-google-token`. A request carrying the token may not also name a caller: the
header or `message.metadata.caller` beside a token is refused, so a token never travels with a
name that disagrees with it. A token Google refuses (tokeninfo's 400) is a 401 a client answers
by signing in again; an account off the list is a 403; a check that could not be made (Google
unreachable or answering with an error of its own, more checks in flight than the door allows)
is a 503. An admission is remembered for at most five minutes or until the token
expires, under a byte bound; a refusal is not remembered. This is a verifier beside the eval
map, never an entry in it: the static token and its map work as before. The roster resolves the
class's own way, never through the chat principal map that is the gateway's default.

Validating a token at the door is not the per-user token brokerage the permission model
declined: the door holds a client id and an allowlist (which the gateway checks again), never a refresh token or a
client secret. The principal this class asserts is attribution: the task's capability is the
install's, as it is for every ingress. Still to come as verifiers of their own, each with its
own `verifiedBy`: JWT access tokens from other OpenID Connect providers (Okta). The
unattended class (`verifiedBy: unattended-ksa`, a trigger's ServiceAccount bound by the callout)
is built as the trigger ingress (scheduling-on-profiles.md §3), dark until the callout grants a
source its submit subject.

**Identity, third class: a person signed in with Microsoft Entra ID.** A bearer without Google's `ya29.` prefix is
checked, when `A2A_DOOR_ENTRA_TENANT_ID` and `A2A_DOOR_ENTRA_CLIENT_ID` are both set, as a
token the tenant issued for the install's one application registration. The check is local:
the door reads the tenant's published signing keys once (refetched when a token names a key the
cached set does not hold, at most once a minute, and daily otherwise), pins the algorithm to RS256
before it reads a key, verifies the signature, and then requires the install's tenant as issuer
(the v2.0 form, or the v1.0 `sts.windows.net` form an application registration issues for its
own scopes by default) and `tid`, the client id or its `api://` application id URI as audience,
and an expiry still ahead and a not-before already past, each within a five-minute skew, and a
delegated scope (`scp`), which an access token a person obtained carries and an ID token for the
same application does not (an ID token's `roles` are no substitute). Nothing
is asked of Microsoft per request, so the class has no per-check concurrency bound. The
principal is the token's object id (`oid`), as Entra sent it and held to the GUID shape (anything
else is refused as not minted for a person), never the user principal name or the display name:
the object id is immutable for the account's life, and it is the string the Teams backend reads
for the same person (`from.aadObjectId`), so one person's Teams turns and API calls share one
principal; `preferred_username` (or `upn`, which a v1.0 access token carries instead) is logged
only when the account is refused off the allowlist, so an admin can see whose object id to add,
and goes nowhere else. It
is admitted only if it is on the class's own allowlist (`A2A_DOOR_ENTRA_ALLOWED_USERS`, object
ids compared case-insensitively; empty admits nobody, no allow-all), checked at the door before
it holds any state for the caller and again by the gateway before it resolves the principal. The
caller is prefixed `:entra:` inside the door, disjoint from the eval class and from the Google
class's `:google:` for the reason the Google prefix has its colon. The authority block records
backend `a2a-entra` and `verifiedBy` `a2a-entra-token`; the hermes bridge treats the class as a
person, as it treats the Google class. A token the tenant would not vouch for (wrong algorithm,
unknown key after a fresh read of the set, bad signature, another tenant or application, no
delegated scope,
expired or not yet valid, an object id that is not a GUID) is a 401; an object id off the list
is a 403; a check that could not be made (the key
set unreachable with the token's key not cached, or a key the set does not hold inside the minute
since it was last read) is a 503. A request carrying the token may not also name a caller, as for
the Google class. The three variables are set by hand on the gateway, as the Google class's are:
the operator renders neither class, and the door itself stays an operator-level flag.

**The card is the catalog.** One skill per destination this door routes to, which today is the
gateway's default addressee. When profiles land the list is rendered from `DIRECTORY` and the
caller's entitlements, per caller, and it is the same list the router's capability catalog is
built from. The card is the one unauthenticated route, because discovery reads it to learn which
security scheme to present; it discloses the endpoint URL, the scheme and the default
destination's name, none of which a 401 hides. With the Google class armed the card lists a
second scheme beside the bearer, `openIdConnect` at Google's OpenID configuration, as an
alternative; with the Entra class armed, another `openIdConnect` scheme at the tenant's OpenID
configuration.

**Posture.** Every RPC request carries a bearer token (`A2A_DOOR_TOKEN`, required whenever
`A2A_DOOR_LISTEN` is set, no unauthenticated mode), or, with the Google class armed, a Google
access token in its place, or, with the Entra class armed, an Entra token; a bearer shaped like
a Google access token (`ya29.`) is then sent to Google's tokeninfo endpoint to be checked, a
bearer shaped like a JWT is checked against the tenant's cached keys, and any other is refused
without leaving the cluster; the caller map is its own file
(`A2A_DOOR_PRINCIPAL_MAP`); the card advertises `A2A_DOOR_PUBLIC_URL` when set, and otherwise
the address the card was fetched from (the request's host, or the forwarded host and scheme
behind a proxy), since behind a port-forward or an ingress the listen address is reachable by
nobody. The operator renders the door the way
it renders the inject door, under its own operator-level flag (`A2A_AGENT_DOOR=true`, never a
CRD field): a loopback bind on its own port, its own one-entry map admitting one caller, a
token Secret minted once, a ClusterIP Service for the port-forward, and the gateway fence
under the door's own name, so each door comes and goes with its own flag. The render counts
the door as a backend the way it counts the inject door (`a2aGatewayBackend`): a `mode: next`
install with no `discord-bot` Secret and this door armed gets its gateway rather than the
`NoChatBackend` condition, which is what the gateway's own start-up check already accepts. The
operator does not yet render either sign-in class's env (Google or Entra); until it does, and
until the door has ingress a customer reaches, it is a dev and eval door like the other.

_Update 2026-10-22: superseded, every `mode: next` install runs a console-only gateway, so the door
no longer decides whether the gateway renders; `a2aGatewayBackend` and the `NoChatBackend` path are
gone (see the update note under "What it also settles")._

## Metrics (added 10/6)

The gateway serves Prometheus counters on a metrics-only listener, the credential broker's
pattern copied: its own port, `/metrics` and `/readyz` and nothing else (any other path is 404, any method
but GET or HEAD 405), every interface rather than loopback because its caller is the managed-Prometheus
collector on the pod network. `A2A_METRICS_PORT` names the port; unset means no listener, and a
value that is not a port, or is either door's port, refuses the boot. A port that will not bind
costs the gateway its metrics and its readiness, and logs an `ALERT` line; conversations carry on,
though the pod never reads Ready, so the CR stays `Provisioning` naming the Deployment and
`kubectl rollout status` does not succeed until a restart binds the port. The operator
renders `A2A_METRICS_PORT=9096` and declares container port `a2a-metrics` on 9096 from one
constant (`a2aGatewayMetricsPort`), and the chart's `<name>-a2a-gateway-monitoring`
`PodMonitoring` scrapes 9096 every 30 seconds behind the `platformAgent.podMonitoring` switch. The
gateway's own NetworkPolicy, `<name>-a2a-gateway-netpol`, renders wherever the gateway Deployment
does, door or no door, including a gateway an older operator scaled to zero replicas for want of
a backend (only the stack's teardown removes it), and admits two peers, to 9096 alone: the `gke-gmp-system` namespace, the
broker's second rule with the gateway's port in it, and the operator's pods from the operator's
namespace, the rule the broker's and the Hermes gateway's policies carry for the usage poller,
which reads the gateway's inbound-message counter. Each armed door renders a copy under its own
name, and the doors' ports admit no pod. The gateway's fence used to render only with a door, which
left the metrics port, bound on every interface, reachable from the whole pod network on an install
with neither door armed; it renders on every install now so that it is not (decided
10/6 on #2473). It is Ingress-only. The gateway's own dials are governed by a second policy,
`<name>-a2a-gateway-egress` (#6553), which renders and goes with the fence: cluster DNS, the
bus's client port, the broker's port, the Kubernetes API server, and TCP 443 except to private,
link-local and shared addresses, for Slack, Discord and the A2A door's token check, and, on an
install whose memory provider is Hindsight-backed, hindsight-api's port, for the per-user memory
the gateway recalls and retains for the session route, and TCP 4318 to the namespace of an
in-cluster OpenTelemetry collector, for its task spans ([`profile-pod-telemetry.md`](profile-pod-telemetry.md),
"Task spans"). Google Chat reaches Google through the broker's relay.

`/readyz` is the kubelet's: the operator's readinessProbe reads it every 5 seconds. It answers 200
once the gateway has bound its event relay and 503 until then, with the reason as the body
(`waiting for stream TASKS: ...`, or `waiting for the bus: ...` while the NATS connection is down).
The relay binds before the adapters and doors start, and on an install
whose provision Job has not created TASKS yet (a three-server bus can take longer to form than
lib's 45-second bind window) the relay waits for the stream rather than exiting
(`SubscribeConfig.WaitForStream`, set on the relay alone). A lost connection during that wait does
not end it either: nats.go reconnects (or lib rebuilds the connection), and the wait goes on there.
Each wait logs when it starts or changes, then every 30 seconds, and warns every 10 minutes. So a gateway waiting on provisioning reads
not Ready, and the CR `Provisioning` naming it, instead of crash-looping. The Deployment is
Recreate until a gateway on its image holds the election's Lease, so the probe opens no gap in
that roll; it shows the one Recreate already has. An elected replica that holds the Lease answers
as above, and an elected gateway's term waits for the `session-state` bucket the same way
(`waiting for bucket session-state: ...`). Its term also waits for a bus that isn't answering
(`waiting for the bus: ...`), but only for 60 seconds: past that it gives the Lease up, so a
standby whose bus works can take it, and stands back for a lease's duration before campaigning
again in the same process (it doesn't exit, so a bus outage puts no replica into
CrashLoopBackOff). A term already under way gives the Lease up too once its connection has been
down for those 60 seconds without a break (a reconnect starts the count again), and then the process
exits as it does on a lost Lease, so the restarted container stands by with fresh adapters and
doors. And a leader whose relay has bound reads not Ready while its connection is down (`waiting
for the bus: the NATS connection is down, so the bound event relay ... can't deliver`), since the
relay delivers nothing then. In a full outage every replica reads not Ready, the leader exits once,
and the Lease then passes between the replicas about every 84 seconds (60 of waiting, 24 of
standing back) without any of them exiting or writing a term number, until the bus answers. A standby answers 200 once it is connected and has read
the Lease (`standby: connected, lease held by <pod>`), so a rolling update's new pod reads Ready
as a standby before an old one stops ([gateway-replicas.md](gateway-replicas.md)). So at two
replicas a Ready standby keeps the Deployment Ready while the leader waits. The CR's `Ready` does
not follow the standby: past a 30-second grace from the leader's election it counts the gateway not
ready and names the leader. The leader's own `/readyz` still names the wait. Its progress
deadline is 1800 seconds rather than Kubernetes' 600, so a wait on a slow provision Job does not
read `ProgressDeadlineExceeded` and end a `kubectl rollout status` early; past 1800 seconds it does,
while the gateway keeps waiting and the CR keeps reading `Provisioning`.

The site's [Observability page](../site/src/content/docs/concepts/observability.md) is
canonical for what an operator reads off these series; this section is the design. Every label
value comes from a closed list, never from a task, a conversation or an executor's
text, so nothing a chat user or an executor sends can mint a series:

| Metric                                                               | Labels                                                                                                                                                                                                                                                                                                      | Counts                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `kubeagents_a2a_gateway_task_terminals_total`                        | `state`: `completed`, `failed`, `canceled`, `rejected`, `other`; `source`: `executor`, `supervisor`, `gateway`, `gateway-never-started`, `other`                                                                                                                                                            | Each task terminal the gateway delivers to a conversation, counted once where every terminal path converges (`observeTaskTerminal`), by its final state and by whose word it is (`TerminalSource`): the executor's on the events subject, the supervisor's on the supervisor subject, or the gateway's own for a task whose submission never reached the bus (`gateway`) or that no executor took inside `A2A_FIRST_EVENT_GRACE` (`gateway-never-started`). A delegation chain is counted once under its root; a session turn that asked to delegate but started no child counts as `failed` even when the executor reported `completed`. The operator's usage poller reads `failed` and `rejected` into `status.usage.chatTurnsErroredTotal`.                                                                                                                                                                                                                                                                     |
| `kubeagents_a2a_gateway_gchat_events_received_total`                 | none                                                                                                                                                                                                                                                                                                        | Google Chat events pulled from the broker's relay, before parsing or classification. A payload that does not parse, or an event that is not a turn, still counts.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `kubeagents_a2a_gateway_gchat_pulls_total`                           | `outcome`: `events`, `empty`, `failed`                                                                                                                                                                                                                                                                      | Pulls of the Chat relay: one that returned an event, one that returned nothing, one that failed (the relay refused or did not answer, or the pull was never made or could not be read). The same counts as the 15-minute `gchat events received` line, without the reset.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `kubeagents_a2a_gateway_gchat_api_request_duration_seconds`          | `method`: `spaces.messages.create`, `spaces.messages.patch`, `spaces.messages.get`, `spaces.members.list`, `spaces.findDirectMessage`, `spaces.setup`, `other`; `outcome`: `ok`, `rate_limited`, `error`                                                                                                    | A histogram of each Chat API call the Google Chat adapter makes through the relay's passthrough (`apiCallContext`), from the request to the end of the relay's response body. `outcome` is `ok` for the relay's 200, `rate_limited` for a Chat API 429 as the relay's answer carries it, and `error` for any other status, a 429 of the relay's own included, or no response.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kubeagents_a2a_gateway_gchat_api_rate_limited_total`                | `method`: as above                                                                                                                                                                                                                                                                                          | Each Chat API call the Chat API answered 429, which the relay carries under `chat` in a 502 after its own retries.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `kubeagents_a2a_gateway_teams_events_received_total`                 | none                                                                                                                                                                                                                                                                                                        | Microsoft Teams activities pulled from the broker's Teams queue, before parsing or classification.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `kubeagents_a2a_gateway_teams_pulls_total`                           | `outcome`: `events`, `empty`, `failed`                                                                                                                                                                                                                                                                      | Pulls of the broker's Teams queue: one that carried an activity, one that came back empty, one that failed (the broker refused or did not answer, or the pull was never made or could not be read).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `kubeagents_a2a_gateway_teams_api_request_duration_seconds`          | `method`: `conversations.activities.create`, `conversations.activities.update`, `conversations.activities.reactions.add`, `conversations.activities.reactions.remove`, `conversations.create`, `conversations.members.list`, `conversations.members.get`, `other`; `outcome`: `ok`, `rate_limited`, `error` | A histogram of each Bot Framework call the Teams adapter made through the broker's passthrough, by the operation its HTTP method and endpoint spell; a typing indicator's post counts as `other`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `kubeagents_a2a_gateway_teams_api_rate_limited_total`                | `method`: as above                                                                                                                                                                                                                                                                                          | Each Bot Framework call Microsoft answered 429, as the broker carries its status under `teams.status`; the identity provider's 429 on the token the call needed arrives the same way and counts too.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `kubeagents_a2a_gateway_teams_ingress_lag_seconds`                   | none                                                                                                                                                                                                                                                                                                        | A histogram of the time from an activity's own `timestamp` to the gateway's receipt of it, for an activity it takes as a turn; a negative lag is observed as 0 and an activity with no parseable `timestamp` is not observed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kubeagents_a2a_gateway_chat_messages_total`                         | `outcome`: `rendered`, `text_only`, `refused`, `invalid`                                                                                                                                                                                                                                                    | Each `kube-agents.chat/v1` message the gateway hands an adapter, and each it drops, on the relay and on a conversation notify ("Chat messages" under the Slack adapter): laid out by the backend; posted as its text by a backend that renders none; refused by a backend that does (too large for it, or its API said no) and posted as its text; or, under `invalid`, dropped for a broken rule with the text standing, or a bad `mark` dropped alone with the layout still rendering. Counted per hand-over, so a live message laid out again on each progress artifact counts each time.                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `kubeagents_a2a_gateway_notify_marks_dropped_total`                  | none                                                                                                                                                                                                                                                                                                        | Conversation notify marks dropped because they name no chain (no `update` key bound to one) while a chain runs in the conversation ("Chat messages" under the Slack adapter).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kubeagents_a2a_gateway_run_steps_write_failures_total`              | `reason`: `tasks_read`, `missing_bucket`, `refused`, `full`, `timeout`, `too_large`, `other`                                                                                                                                                                                                                | Finished unattended runs whose steps record (`SCHEDULED_RUN_STEPS` or `EVENT_RUN_STEPS`, #10231) the gateway could not write, by reason: `missing_bucket` when the bucket was never made, `refused` when the bus's `nats.conf` lacks the gateway's grant on it (heard on the connection's async error, so it ends the write at once). Best effort and off the terminal's path: the run's report is written either way.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `kubeagents_a2a_gateway_child_results_scrubbed_total`                | `path`                                                                                                                                                                                                                                                                                                      | Child results the gateway's scrub changed on their way to a parent (#9807): `child_result` (a profile parent's `.in`), `wake` (a session parent's wake), `fanout` (a fan-out's wake) or `primer` (a re-spawned parent's rehydration primer). It counts scrubs, not deliveries: a resend, a heal, a retry or a primer replay of the same text counts again, so its use is `increase() > 0`. Each is a credential shape an executor's scrub let through, or a rule the two sides disagree on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `kubeagents_a2a_gateway_messages_inbound_total`                      | `platform`: `googlechat`, `slack`, `teams`, `discord`, `console`, `other`                                                                                                                                                                                                                                   | Each chat message the gateway accepted as a turn, counted in `handleInbound` before the sender is verified, so a message from a sender the principal map does not know counts, as the `chat_metrics` plugin counts the Hermes-side ingress before its allowlist; the doors' turns (inject, a2a, a2a-google, a2a-entra) are programs' and are not counted. The operator's usage poller reads it into `status.usage.chatMessagesInboundTotal` beside the plugin's series.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `kubeagents_a2a_gateway_answer_feedback_total`                       | `platform`: `googlechat`, `slack`, `teams`, `discord`, `console`, `other`; `rating`: `up`, `down`, `other`; `answer`: `reply`, `card`, `other`                                                                                                                                                              | Each rating change a verified sender made on an answer ("Answer feedback" under the Slack adapter): a first rating, or a flip between 👍 and 👎, counted once the record is kept, so a repeated rating and one the bucket could not keep are not counted; `answer` is `card` when a card's report settled the ask (`TaskRef.CardsAnswer`), `reply` for the chain's own answer, and `other` when no session record names the rated task (unreadable or reaped).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `kubeagents_a2a_gateway_post_feedback_total`                         | `platform`: `googlechat`, `slack`, `teams`, `discord`, `console`, `other`; `rating`: `up`, `down`, `other`; `kind`: `alert`, `report`, `other`                                                                                                                                                              | Each rating change a verified sender made on a home post the agent made on its own, counted as `answer_feedback_total` counts and apart from it: `alert` for a keyed home post (the event watcher's alert, rewritten in place by its triage), `report` for any other (a scheduled or audit report, a digest).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kubeagents_a2a_gateway_event_reports_total`                         | `trigger`: `event-watcher/ccc-stockout`, `event-watcher/k8s-event`, `drift-detector/gitops-drift`, `other`; `status`: `posted`, `local`, `stored_no_home`, `post_failed`, `post_unknown`, `silent`, `no_delivery`, `other`                                                                                  | Each event trigger report settled by the gateway, counted at most once per settled outcome after this process wins its record write (`deliverScheduledReport` for thread or alert-chat deliveries, skipping `have.settled()`, `redeliver == true`, and identical-bytes read-back recoveries; `recordEventReport` for `status == "local"` with `err == nil`, skipping `scheduled_delivery` and `ErrKeyExists`). A gateway that stops between the store write and the increment (or loses its write ack) does not count that outcome, so totals can undercount slightly and never overcount. Schedule runs are excluded; both labels use closed allowlists so no cluster, ComputeClass, sender or session value becomes a label value. The operator's usage poller folds `trigger="event-watcher/ccc-stockout"` into `status.usage.stockoutReportsPostedTotal` (`posted`) and `status.usage.stockoutReportsStoredNoHomeTotal` (`local` plus `stored_no_home`), excluding `post_failed` and `post_unknown` from both. |
| `kubeagents_a2a_gateway_profile_supervisor_cutoff_timestamp_seconds` | `source`: `env`, `malformed`, `unset`                                                                                                                                                                                                                                                                       | The profile supervisor cutoff the gateway runs with (`A2A_PROFILE_SUPERVISOR_CUTOFF`, #5301), in Unix seconds, 0 when unset. `malformed` is a value that did not parse, read as the Unix epoch, so every five-token supervisor terminal on a profile task is refused (`lib.MalformedCutoff`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kubeagents_a2a_gateway_profile_names_loaded`                        | none                                                                                                                                                                                                                                                                                                        | 1 once the operator's profile names file (`A2A_PROFILE_NAMES_FILE`) has been read, 0 before; with a cutoff and no names read, every addressee reads as a profile, and the relay gives a refused five-token event back to the stream every 30 seconds rather than settling it, up to 20 times, then settles it with an Error. A held event the names then take can render after later events of its task.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `kubeagents_a2a_gateway_profile_names_last_load_timestamp_seconds`   | none                                                                                                                                                                                                                                                                                                        | When the names file was last read, changed or not, in Unix seconds, 0 when never (`lib.ProfileNames.LoadedAt`). It is re-read every 30 seconds and a failed read keeps the names last read, so a value that stops moving is reads failing.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `kubeagents_a2a_gateway_profile_supervisor_drops_total`              | none                                                                                                                                                                                                                                                                                                        | Each five-token supervisor message a read refused as a profile task's terminal (`lib.Client.ProfileSupervisorDrops`); one message read three times counts three. The relay counts a refusal it holds while the names are unloaded once, when it settles it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `kubeagents_a2a_gateway_cap_entries_signed`                          | none                                                                                                                                                                                                                                                                                                        | 1 when the capability-signing seed is configured, 0 when mints are unsigned; no sample before the gateway reads its config                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |

The body also carries `process_start_time_seconds`, captured once at start and never
re-derived, which the operator's usage poller reads to tell an in-place restart from a counter
that fell. Every counter is created at zero, so a `rate()` over a state that has not happened
reads 0 rather than no data. A pull carries at most one event today, so
`gchat_events_received_total` equals `gchat_pulls_total{outcome="events"}`; they are separate so
the first keeps its meaning if a pull ever returns more than one. An install that Chat publishes
nothing to shows `empty` rising and `events` flat; a refused relay shows `failed` rising.

The two `gchat_api_*` series are not created at zero: each appears with its first observation, as
the Slack API series below do, so a gateway on another backend serves none. `method` is the
call's resource path and method joined by dots when `metricsGchatAPIMethods` names it and `other`
otherwise. The event pull and its ack are relay routes, not Chat API calls, and are not timed: the
pull is a long poll that holds for most of its duration by design, and `gchat_pulls_total` already
counts it.

The Teams backend mirrors the set. `teams_pulls_total` and `teams_events_received_total` count the
long poll of the broker's Teams queue the same way, created at zero, so a gateway holding the Teams
backend that nothing forwards into the broker's queue shows `empty` rising. The two `teams_api_*`
series time each call through the broker's `/v1/chat/teams/api` passthrough and, like the
`gchat_api_*` pair, appear with their first observation; `method` is the Bot Framework operation the call's HTTP
method and endpoint spell (`teamsAPIMethodLabel`: a POST to a conversation's activities creates, a PUT
to one updates, a PUT or a DELETE under one's reactions adds or removes a mark, a POST to `v3/conversations` opens a chat, a GET of one
conversation's `pagedmembers` lists its members, a GET of one member of one conversation gets it; the passthrough admits
no other DELETE and no other GET), `other` otherwise, and a 429 is Microsoft's
alone, read from the `teams.status` the broker carries in its 502 body, never a 429 the broker
answered itself. `teams_ingress_lag_seconds` is the activity's own `timestamp` to the gateway's receipt of an
activity it takes as a turn, read before the ack, which spans Microsoft's delivery, the receiver in front of the broker and the queue; like Slack's,
it appears with its first observation.

A Slack gateway adds two unlabelled gauges that are not created at zero, set by the adapter's
event pump from socketmode's own connection events, which share the channel with the envelopes and
so arrive in order. `kubeagents_a2a_gateway_slack_connected` is 0 from Run's start and from every
`connecting` (each dial, the first and every reconnect) and 1 on `connected`;
`kubeagents_a2a_gateway_slack_last_event_timestamp_seconds` is the time of the last Events API or
interactive envelope. Neither serves a sample until a Slack adapter runs, and both are disarmed
when Run ends with its context, as it does on a replica that loses the lease, so a gateway on
another backend and a standby add nothing to the chart's `KubeAgentsSlackDisconnected` alert,
which reads the gauge's `max_over_time` over `slackDisconnectedFor`, then its `max` by scrape job.
A Run that ends in a failure (an `invalid_auth`) leaves the gauge armed at 0, and the process
stays up: the Slack backend is a contained one in `MultiAdapter`, which runs it again after a
backoff from a second up to a minute while the console stays up, so a rejected token reads 0 for
as long as it lasts. The window's maximum also reads 0 across a gap in the series (a missed scrape,
a pod rescheduled mid-outage), where a `for` over the instant value would reset at it. The Slack connection does not
feed `/readyz`: a Slack outage would otherwise take the pod, which also serves the doors, out of
Ready, the `PlatformAgent` with it, and the gateway's PodDisruptionBudget away, for no failover,
since the lease rather than readiness picks the leader.

Four more Slack series time the legs the agent's own latency leaves out, each appearing with its
first observation. `kubeagents_a2a_gateway_slack_ingress_lag_seconds`, unlabelled, is the arrival
time less the event's own Slack timestamp, for a message that becomes a turn (the pump reads its
`event_ts`, or its `ts` when absent) and for every block action (`interactive` reads its
`action_ts`); a negative lag, clock skew, is observed as 0. The bot's own posts and edits, and a
redelivery the dedupe drops, are not observed.
`kubeagents_a2a_gateway_slack_api_request_duration_seconds{method, outcome}` and
`kubeagents_a2a_gateway_slack_api_rate_limited_total{method}` come from a transport on the Web API
client (`slackAPITransport`), so slack-go, the Agent Sessions client and `apps.connections.open`
are all timed without a call site changing; the websocket dial and a shortcut's `response_url` post
are not. `method` is the URL's last segment when `metricsSlackAPIMethods` names it and `other`
otherwise; `outcome` is `ok` for a 2xx, which includes Slack's `ok: false` answers, `rate_limited`
for a 429, and `error` for any other status or no response. The duration ends at the response
headers. `kubeagents_a2a_gateway_slack_first_ack_seconds`, unlabelled, is an ask's wait for its first
receipt: from the adapter receiving the message (`InboundMessage.ArrivedAt`) to the arrival
reaction landing (`drawArrivalMark`'s reactions call succeeded), so it includes the gateway's own
work before the draw (the queue, the capability mint, the publish, a session pod's request). A
reaction whose call failed, a click or an answer (which draw none), a steer, and an ask refused
before its task starts are not observed.

The terminal counter counts every terminal the gateway hands its adapter, not only the relay's.
It counts in `observeTaskTerminal`, the funnel each route ends in once: the relay; the stale-task
heal, which delivers the terminal the relay missed, under the source its subject gives it; the
never-started heal (`gateway-never-started`); `observeChildEnd` for a child whose end started no wake;
and a submission that never reached the bus (`gateway`). A delegation chain is counted once under
its root: `observedAs` keeps both the turn that delegated and its child from reaching `observeTaskTerminal`
separately, and a session turn that asked to delegate but started no child is counted as failed (`handOffEnd`)
even when the executor reported completed. The failures the gateway declares itself (`gateway-never-started`,
`gateway`, and a delegated turn with no child) show `failed` rising under them during a bus outage or on an install
with no executor, rather than reading zero failed tasks while the chat shows ❌. The executor's reason token is not a label.
The gateway does not know the executors' tokens, which are theirs to define, so it has no closed
list to draw one from, and an open one is the cardinality the labels exist to avoid.

## What stage 2 builds from this doc

- The gateway: Discord, Google Chat, Slack and Teams adapters, session manager (spawn / stream
  / reap / rehydrate / sweep), bus client, KV session registry.
- The session pod shim: bus-to-stream-json bridge, event mapping.
- The `authority` block, populated at ingress: `requester` and `audience` advisory,
  `grants` decision-grade by resolution.
- Roster tracking and the `openDirect` primitive.

Not in stage 2: the classifier, the LCD permissions tool, and the transition work
"Sessions by default" names (the gateway-minted child task, the `chat` profile's skills,
the warm pool). (The gchat and slack adapters were on this list until 9/5 and 9/4
respectively; each now has its own section above. `grants` and "anything that makes
`authority` decision-grade" were on it until 9/9, when they landed - the bullet above is
what replaced them. The `/session` opt-in came off when it shipped.)

## Inherited from the kanban retirement (added 8/24)

The subagent framework's kanban inventory assigns the gateway three rebuilds. Recording
them here so the contract lives in the doc that owns it. They land with the kanban
retirement (stage 3), on the gateway built in stage 2:

- **The rolling progress line.** Render `progress` artifacts into a single edited chat
  message at zero model cost. The bar to meet is the current kanban heartbeat-notes
  rendering.
- **Subscription and wake policy.** Auto-subscribe the originating thread, inherit to
  child tasks, don't wake the requester for routine completion. `correlationId` plus
  durable replay is the substrate; the policy is gateway session state.
- **The report-by-thread store.** A conversation's delivered reports keep enough context
  that "apply Option A" replies resolve. No bus home; gateway session state in KV, like
  the rest of it.

## Open Questions

Calls for [@bnaylor]:

- ~~**Payload spec amendment.**~~ Ratified 8/24; the payload spec has carried it since
  0.3.
- ~~**Idle TTL.**~~ Decided 8/24: 30 minutes, config-backed. Amended 11/16 (#2371): 5 minutes for a single-turn DM, also config-backed.
- ~~**Rehydration horizon.**~~ Decided 8/24: retention is the horizon. The compacted
  transcript topic stays the named fix if real users disagree.
- ~~**Discord test tenancy.**~~ Decided 8/24: I own the test server; the bot token is a
  plain Secret in the dev cluster. Test-only posture, stated out loud.
- ~~**Queue vs inject for mid-task messages.**~~ Decided 8/24: inject. The design
  section carries it; the payload spec's steering rule is the A2A shape.
- ~~**Roster cap.**~~ Decided 8/24: 32 stands; large rooms are live-read territory for
  the LCD tool.
