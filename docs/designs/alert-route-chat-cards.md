# Chat Cards with Action Buttons for Alert Routes

- **Author:** @Fuxiao-Gao
- **Date:** 2026-12-14
- **Status:** proposal for decision. Part of #7755 (epic #6342).
- **Companions:** [`inbound-alert-webhook.md`](inbound-alert-webhook.md), the alert path and its order of work; [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4, the delivery of an unattended result; [`spec-a2a-payloads.md`](spec-a2a-payloads.md), the `kube-agents.chat/v1` message; [`spec-chatops-gateway.md`](spec-chatops-gateway.md), the rule for a click and the default route; [`unattended-write-permit.md`](unattended-write-permit.md), the permit for a write.

## 1. Purpose and scope

A built-in alert (an incident of the Kubernetes event watcher, a GitOps drift alert) posts a card in chat. The card has one button for each fix that the triage proposes. An alert that arrives on an external Pub/Sub alert route gets no card: its result reaches chat as plain text, or not at all ([§2](#why-a-route-of-the-pubsub-platform-plugin-draws-none)). A person must then answer in the thread, or use "Ask about this", to get options.

This design gives the triage report of an alert route a card of the same form: one thread for each incident and one button for each proposed fix. A click continues in the thread of the card, by the rule for a click that exists ([What a click starts](#what-a-click-starts)). It is the detailed form of step 2 of the alert path ("the result of a read-only run in a chat thread", [`inbound-alert-webhook.md`](inbound-alert-webhook.md) §8).

It edits no other design. If it is accepted, the text of these designs changes then:

1. The delivery design: the delivery posts the result of an alert run that asks for `delivery.mode: chat`, with the card that the result carries, and the thread key of such a run has no part for the UTC day ([The thread of an incident](#the-thread-of-an-incident)).
2. The alert design: the fixed task text of the door asks for the report in the form of [The structured result of the triage](#the-structured-result-of-the-triage), and its statements on what the delivery does follow point 1.
3. The payload spec and the gateway spec: the result of an alert run carries the card of a triage, and the delivery keeps the report of that card for its thread.

In scope: the thread of an incident, the structured result of the triage, the card, and what a click starts.

Out of scope:

- A write by the triage run. The triage run is read-only and stays read-only.
- The alert path itself: the read-only tier, the wrapper for untrusted text, the incident key, the receiver.
- A route on the list of first-party routes ([§6](#6-what-this-design-does-not-cover)).

## 2. What exists today

Facts of `main` on the date above. Each was read in the code or in the text that is named. Nothing was run.

### Which paths draw buttons

A button whose click is a turn is always one entry of `choices` in a `kube-agents.chat/v1` message (`a2a/lib/chatmsg/message.go`). The A2A gateway validates the message and draws the buttons itself (`renderSlackChat` in `a2a/gateway/slack_chat.go`). It refuses an interactive element that it did not draw (`refuseSlackChat`, and the check of raw blocks in `a2a/gateway/notify.go`). So the words of a prompt cannot make a button: only a sender that gives the gateway a structured message can.

| Path                           | Who builds the `choices`                                                                                                                                                                         | What binds the thread                                                                                                                                                                                                              |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| An answer in a person's thread | The executor of the turn (the Hermes bridge or the worker adapter), from the options that the answer lists (`a2a/lib/chatanswer`)                                                                | The conversation of the person's message                                                                                                                                                                                           |
| A built-in alert               | The notifier patch, from the option bullets of the triage report (`parse_triage` in `deploy/docker/patches/slack_ux_incident.py`, `triage_message` in `agents/platform/scripts/chat_message.py`) | The alert is a home-channel post with an update key (`alert_update_key` in `agents/platform/scripts/chat_notify.py`). The Session KV server stores the thread on the session's row, and the triage report edits the post in place. |
| A report card                  | The card module of the report (the findings nudge, the audit summary, the first-run inventory report)                                                                                            | The cron relay keeps one home-channel thread for each job and UTC day (`relay_cron_report` in `agents/platform/scripts/session_kv_server.py`)                                                                                      |
| The report of a schedule's run | The card of the stored report, when the report has one (`deliverScheduledReport` in `a2a/gateway/scheduled_reports.go`)                                                                          | The gateway keeps one thread for each job key and UTC day (`a2a/gateway/schedule_threads.go`)                                                                                                                                      |

The notify route of the gateway takes the structured message on a home-channel post: `NotifyRequest.Chat`, with an update key in `NotifyRequest.Update` (`a2a/lib/notify.go`).

The card of a built-in alert has one form (`triage_message`): a headline, the report under a fold, one choice for each option, and a link button for each link on the link line of the report that passes the rule for a link. The label of a choice is the title of the option. The reply is a fixed option reply, `apply Option <letter>`, or `apply` for a single fix ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"). The text fallback of the card lists each option with the reply that asks for it (`triage_text`).

The rule for a click is in [`spec-chatops-gateway.md`](spec-chatops-gateway.md) ("Proactive posts") and in [`spec-a2a-payloads.md`](spec-a2a-payloads.md) ("Chat messages"). The turn of a click runs on the install's default route, `platform` or `session`. A structured confirm is the only form that carries a change request, and no chat platform has a confirm button (`IntentConfirm` in `a2a/gateway/adapter.go`).

The same part of the gateway spec says which report a turn carries. The gateway keeps a report that it posts into a thread (the report of a card on the notify route, and the report of a schedule's run), with the id of its post. A click names the message that it was made on, and its turn carries the report kept as that message. The Hermes bridge and the worker of a session pod or a profile task both put that report in front of the turn as untrusted data (`attachPushedReport` in `a2a/hermes-bridge/incident.go`, `withPushedReport` in `a2a/worker-adapter/adapter.go`). The gateway reads the report of a click from its memory only, so a restart of the gateway loses it (`relayedReport` in `a2a/gateway/reports.go`). With no report kept for the clicked message, on the `platform` route the Hermes bridge reads the report that is stored for the thread. A session pod has no such read.

### Why a route of the Pub/Sub platform plugin draws none

The result of a route reaches chat in one of these ways (`agentplugins/pubsub-platform/files/platforms/pubsub/adapter.py`). None of them gives the gateway a structured message. One form passes a thread id: the `deliver_extra` of a route can name one, and the adapter fills its values from the payload of the alert. That is the path of the third row, which fails on Slack and Google Chat.

| The route sets                               | How its result reaches chat                                                                                                                                                                                                                                                                                                                                                                                                                     |
| -------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent_profile` and `dispatch: kanban`       | A board task. The adapter delivers nothing. A worker whose skill calls `send_notification(message: str, session_id: str = "")` (`agents/platform/scripts/platform_mcp_server.py`) posts a string to the home channel.                                                                                                                                                                                                                           |
| `agent_profile`, and `dispatch: api` or none | A turn of that profile. The answer is written to the log only.                                                                                                                                                                                                                                                                                                                                                                                  |
| No `agent_profile`                           | A turn in the gateway. With the default target, `log`, the answer is written to the log only. With a chat target, the adapter gives a string to the chat adapter of the Hermes runner (`_send_to_platform`). On Slack and Google Chat the A2A gateway holds the platform and the Hermes side of it is not rendered (the status line of [`spec-chatops-gateway.md`](spec-chatops-gateway.md)), so the adapter finds none and the delivery fails. |

Each `send_notification` call with no session is a new top-level post. No record ties two posts of one incident to one thread. The post can have the rating buttons of the gateway, and it has no choice.

### What the alert path plans, and what the delivery does

Step 1 of the alert path gives the run of each alert route the read-only tier: the run starts through the trigger ingress as an unattended task with the trigger `alert-webhook/<sender>` ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §7). Its submission asks for `delivery.mode: chat`, with one `delivery.jobKey` for each incident.

The gateway delivers the report of a run in two cases (`deliversRunReport` in `a2a/gateway/scheduled_reports.go`): each run of a schedule trigger, and the run of an event trigger that names a thread (`delivery.mode: thread`, [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4). For the run of an event trigger with `delivery.mode: chat`, the gateway records the delivery and posts nothing. The ingress admits an event trigger only when the install lists its kind, and the list is empty by default.

The delivery posts the text of the result of a run (`scheduledReportFrom` in `a2a/gateway/scheduled_reports.go`). The one card that it posts is the card of the stored report of a built-in schedule's run. An alert run cannot write that store ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §9).

An executor lays out its answer as a `kube-agents.chat/v1` message on its result, with the shared library `a2a/lib/chatanswer`; the worker adapter does this too (`publishResult` in `a2a/worker-adapter/adapter.go`). That library reads the options of a free answer. It has no reader of the triage form.

## 3. The design

The card belongs to the read-only alert run of the alert path. The gateway posts it when it delivers the result of that run. The run does not post, and it names no channel and no thread.

### The thread of an incident

One incident has one thread, and the card is its first post.

The delivery posts the result of a run whose trigger is `alert-webhook/<sender>` and whose delivery mode is `chat`. This design asks for that case only; it does not change the delivery of a run of another event kind. The post goes where the delivery sends an unattended result: the home channel of the first chat route that has one. An install with no home channel gets no post, and the delivery keeps the report in its store. A channel for each sender is not in this design ([§7](#7-open-questions), question 4).

The delivery records the thread of the post under `delivery.jobKey` alone, with no date. The alert design already sets that key to one label for each incident, and it names "a key with no date" as a point for the delivery design. In the steps of this design the key holds one post: one key gives one run while its record lives ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §2), and each run posts one card at most. The key with no date decides where a later post of the same incident goes. Step 3 of the alert path brings a follow-up notice and the resolution to the conversation of the key; that step has no way to do this yet. If its posts reach chat, they go into the thread of the card, because the job key is the same. For that, the thread key must live as long as the record of the run's key, which lives until 7 days after its last activity by default. The thread store of the delivery has a life of 48 hours ([`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4). So step 3 needs a longer life for the keys of alert runs in that store, or a second bucket for them. Question 5 of [§7](#7-open-questions) names one more point that step 3 must close.

The delivery mode `thread` is not used. It needs a thread that a keyed home post of the gateway's notify route opened, and an alert route has no first post ([§7](#7-open-questions), question 2).

The caps of the alert path bound the count of cards: the cap of the sender's kind, and the sender's count for a day ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §5).

### The structured result of the triage

The triage task text is a fixed text of the door. It asks for the report in the form that the built-in alerts use and that `parse_triage` reads: a "What's wrong" part; a "What to do" part with one bullet for each option and its title, or one "Proposed fix" bullet; and one line that names the recommended option. It asks for each quote of alert text inside a fenced block. The task text is wording that the model reads, so the step that writes it has its eval case in the same pull request.

A fixed parser in the worker adapter, not the model, builds the card. When a run with an `alert-webhook/` trigger ends, the adapter parses the report and puts a `kube-agents.chat/v1` message on the result of the run, on the carrier that an answer uses ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"). For such a run, this message takes the place of the layout of a free answer. The card has the form of the card of a built-in alert ([§2](#which-paths-draw-buttons), `triage_message`):

- the headline of the report, and the report under a fold;
- one entry of `choices` for each option, with the label and the reply of that form. This design adds no form of its own;
- the recommended option as the primary choice;
- no link button ([§7](#7-open-questions), question 6). A link of the report stays text in the folded report.

The text fallback of the message has the form of `triage_text`: the headline, each option with the reply that asks for it, then the report.

The parser follows `parse_triage`, with two bounds of its own ([below](#what-becomes-a-button)). A report with no option, with two "What to do" parts, or with an option that it cannot read gives no card, and the report posts as text. One case of `parse_triage` is for the built-in path: a report that says that a pull request is opened automatically loses its recommended choice. An alert run opens no pull request, and the task text of the door does not ask for that sentence. The parser keeps the case all the same, so that the two parsers give the same card for a report that both give a card. The gateway validates the card as each other message ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), the rules of `choices`), and a card that fails is dropped in favour of the text.

#### What becomes a button

The report of an alert run can hold alert text, and a line of that text can have the form of an option bullet. `parse_triage` reads the option bullets from the "What to do" heading to the end of the report. It makes no button from a line of a fenced block, and a report that names an option that is no button, in a fenced block too, gives no card. The parser of this design keeps both rules for a fenced block and adds two bounds:

- The options of the card are the option bullets of the "What to do" part, up to the next heading. A line of the option form after that heading, outside a fenced block, gives no card.
- A report with more than 5 options gives no card. The security approver set the number ([§7](#7-open-questions), question 1).

In each of these cases the report posts as text, with no button. The bounds do not decide what the triage itself writes as an option after it reads the alert ([§4](#4-security)).

`parse_triage` and `triage_message` are Python, and the worker adapter is Go. The Go library that exists, `a2a/lib/chatanswer`, reads the options of a free answer, which is another form. The code step adds a Go parser and a Go builder for the triage form beside it. The shared chat cases of the tree (`tests/conformance/chat/`) already hold triage reports of the Python parser's tests, each with the card that it gives. The code step runs the Go side on those cases and adds a case where a form has none. Then the two alert cards do not drift where both parsers give a card. The two bounds of the Go parser have cases of their own.

The delivery keeps the posted report for its thread, as it does for each report that it posts, so that a turn in the thread can carry it.

A route needs no new key for the card. An alert route is a route that names a sender, and each alert route with chat delivery gets the card.

### What a click starts

A click on a button of such a card continues in the thread of the card. It follows the rule for a click that exists ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "Proactive posts"; [`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"). That rule says who can click, in which thread and on which route the turn runs, and what the gateway does with a click while a task runs. The security approver accepted this ([§7](#7-open-questions), question 1). On who can click, the answer is: "Allowed members of the home channel is fine. They can already talk to the agent there, and whatever a click starts still goes through the tier and the confirm. Use the `gateway` mark where a choice should be limited further." The answer also has two rules for a click on such a card, in the approver's words:

- "The folded report is acceptable, as long as the click doesn't act on a title alone. The turn a click starts should show the option's full text from the report and go through the normal confirm before anything changes."
- "A stale click should not act. If the newest stored report for the thread says the incident is resolved, or is newer than the report the card came from, answer with that and don't start the option's turn. The person can click again on the newer card if there is one."

Neither rule is built. [§5](#5-order-of-the-work) names the step for each one, and question 7 of [§7](#7-open-questions) asks which confirm the first rule means on the `platform` route. Beside these two rules, this design adds no rule for a click. For a second click, two facts hold today. The gateway refuses a click on an option while a task runs in the thread. On Slack and on Google Chat, the adapter takes the choice buttons off the clicked message after a verified click ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), the adapter of each platform).

Two limits of today decide where the card has buttons and what the turn of a click can do. This design names them and does not remove them.

The first limit is the report. The reply of a click names only the option, so the turn needs the triage report to read that option. The card has buttons only where the turn of a click gets the report:

- On the `platform` route on Slack and Google Chat, the turn gets the report that the gateway keeps for the clicked message. If the gateway holds none, the Hermes bridge reads the report that is stored for the thread. The card posts with its buttons there.
- On the `session` route, and on Teams where the gateway serves it, the turn gets the report only while the gateway holds it in memory for the clicked message, and a restart of the gateway loses it. A session pod has no second read, and on Teams the delivery stores no report for a thread (`keepIncidentAs` in `a2a/gateway/schedule_threads.go`; [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4, "Incident store"). With no report on the `session` route, the gateway opens no turn for the click: it answers with one line in the thread, and the clicked message keeps its buttons ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "Proactive posts"). With no report on the `platform` route on Teams, the turn of a click has only the letter of the option, and what that turn does is not defined today. In both cases the delivery posts the text fallback of the message and not the card. The text lists each option with the reply that asks for it, and a person types that reply in the thread.

The delivery makes that choice when it posts, from the route and the platform of the post. It posts the whole card or the whole text, and it does not take the buttons off a card: a renderer draws a message whole or falls back to its text ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"). The chat rules say that each option is a button, that a message does not ask a person to type a reply, and that a text fallback can list the options (`.agents/rules/chat_ux.md`, "Choices are buttons"). So the text is the form only for a place where a button cannot work, and it is not the end state. The card can come to the `session` route and to Teams when a click there gets the report in each case.

The second limit is the write. On the `platform` route the turn of a click is an ordinary turn on that route, and it can end in a pull request. A write by a profile worker needs a permit that only a structured confirm gives ([`unattended-write-permit.md`](unattended-write-permit.md)), and no chat platform has a confirm button. So on a route where the write is a profile worker's, the turn of a click would end in the proposal as text, with no pull request, until a chat confirm exists. Today such a route has no card with buttons, by the first limit.

The triage run is over when the card posts. Its grant, its tier and its trigger do not reach the turn that the click starts. The triage run gets no write permit, and the conformance rows of the alert design for its refused writes stay as they are.

### Google Chat and Teams

The message is the same on each platform, and the gateway has a renderer and a click path for `choices` on Google Chat and on Teams (`gchat_chat.go`, `gchat_clicks.go`, `teams_chat.go` and `teams_clicks.go` in `a2a/gateway`). Google Chat gets the card with its buttons on the `platform` route. Where the gateway serves Teams, Teams gets the text until a turn there can carry the report in each case. This design proposes that the tests of the code steps cover Slack first.

## 4. Security

- Alert text is untrusted, and it can reach an option of the card: the title of a button, and the option that the button stands for. The triage run writes each option after it reads that text, and a quote of alert text can hold a line of the option form.
- Two bounds limit which lines of a report become a button ([What becomes a button](#what-becomes-a-button)), and the task text asks for each quote of alert text inside a fenced block. They do not limit what the triage writes as an option of its own.
- The reply of a click names only the option ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"). The button carries it as plain text, not as a signed token, and the gateway ties it to the report through the id of the clicked message. A forged value of a button is no escalation: a click is a message from the person who clicks with that value as its text, and that person can type the same text in the thread.
- The report in front of a turn in the thread, of a click or of a typed reply, is marked as untrusted data.
- A review of the pull request is a rule of the repository. This design does not enforce it.
- The run chooses no place. The channel and the thread come from the gateway's record of the run, never from the result, the prompt or the alert.
- The gateway takes a click as a turn only from a choice button that it drew.
- No part of this design gives the triage run a tool, a permit or a post route.

## 5. Order of the work

Each step has its tests beside its module, in the same pull request.

| Step | What                                                                                                                                                                                                                                                                                                                                                                                                      | Depends on                                                                                                                                                                                         |
| ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A    | In the delivery of an unattended result: the text of the result of an alert run with `delivery.mode: chat` posts, and its thread is recorded under the job key with no date; the delivery keeps the report of the post. With its gateway tests.                                                                                                                                                           | No other step. The owner of the delivery design accepted both parts of question 3 of [§7](#7-open-questions)                                                                                       |
| B    | The Go parser and the Go builder of the triage form, tested on the shared chat cases; the worker adapter puts the card on the result of a run with an `alert-webhook/` trigger; the delivery posts the card that the result carries where the turn of a click gets the report, and the text elsewhere. The step is a fixed rule with no model call, which the eval rule exempts as a deterministic guard. | No other step for the parser and the builder; its post of the card builds on step A. Its two bounds and the cap are decided ([§7](#7-open-questions), question 1)                                  |
| C    | The fixed task text of the door asks for the triage form, with its eval case in the same pull request                                                                                                                                                                                                                                                                                                     | Step 1 of the alert path, which adds the door's task text, and a way for the eval lane to read the report of such a run                                                                            |
| D    | The user page: an example alert route, what its card shows, and on which route and platform it has buttons                                                                                                                                                                                                                                                                                                | Steps A to C, and step 1 of the alert path                                                                                                                                                         |
| E    | An eval case on the `platform` route: an alert on a route gives one card with a button, and a click gives a pull request                                                                                                                                                                                                                                                                                  | Steps A to C, F and G, step 1 of the alert path, and a way for the eval lane to send a click through the door (#8756)                                                                              |
| F    | The rule of the answer for a stale click ([What a click starts](#what-a-click-starts)). The proposed place is the gateway, before the turn of the click starts. With its gateway tests.                                                                                                                                                                                                                   | Step A: the record of the post must hold the message of the card, or a report id, and its time. Step 3 of the alert path for the resolved state: no record says today that an incident is resolved |
| G    | The rule of the answer for the full text of the option, and the confirm of that turn ([What a click starts](#what-a-click-starts)). The Hermes bridge has the reply of the click and the report at the same time, when a report is found.                                                                                                                                                                 | Step B for the reader of an option, and the answer to question 7 of [§7](#7-open-questions) for the confirm                                                                                        |

Step A depends on no other step. The parser and the builder of step B depend on no other step; its post of the card builds on step A. Step F waits for step A and, for the resolved state, for step 3 of the alert path. Step G waits for step B and for the answer to question 7 of [§7](#7-open-questions). Step E waits for steps F and G. The card reaches a user when step 1 of the alert path and steps A to C are on `main`. If steps F and G are not on `main` at that time, a click on such a card follows the rule for a click of today.

## 6. What this design does not cover

A route on the list of first-party routes keeps today's authority, and the alert design proposes that it also keeps its own profile and its dispatch form ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §7). The result of such a route reaches chat as today. Ways to give such a route a card were looked at and are not proposed:

| Way                                                                | Against it                                                                                                                                                                                                              |
| ------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A `send_notification` that takes a structured message              | The run would choose the thread and compose the card, with the agent's own authority. In the proposal above, the run names no place, and a fixed parser builds the card.                                                |
| The adapter's `deliver:` leg posts a card through the notify route | The adapter reads text from outside the install, and it would post through the notify route with the grant of the Pod of the Hermes gateway, which has other rights too. The alert path moves the door out of that Pod. |
| A new kind on the inject route of the Session KV server            | One shared bearer token and no identity for the caller. The alert design already refuses this way, and it names the work that retires the route.                                                                        |

A route of this kind gets the card only as an alert route.

## 7. Open questions

1. What does a click start? Decided on 2026-12-15 by the security approver, in [a comment on the issue of this design](https://github.com/gke-labs/kube-agents/issues/7755#issuecomment-7742652981). The proposal was: a click continues in the thread by the rule for a click that exists; on the `platform` route it can end in a pull request; the design adds no turn form of its own. The answer is yes. The answer on the two bounds on what becomes a button ([§3](#what-becomes-a-button)) is yes to both, and it sets the cap: "Cap at 5 options."

   The question also held these four points. The approver answered three of them: the folded report, who can click, and a stale click. The answer on who can click names the mark of the third point:

   - **The folded report.** The card shows the headline and the title of each option, and the report is under a fold. The alert design has one safeguard for an interactive turn: the person who answers reads the report first ([`inbound-alert-webhook.md`](inbound-alert-webhook.md) §9). A button that shows only a title weakens that safeguard, and the title can differ from the body of the option that the turn of the click then acts on. That turn runs on the `platform` route with the authority of the person who clicks. It can end in a pull request, and [§4](#4-security) says that this design does not enforce the review of that pull request. The answer: "The folded report is acceptable, as long as the click doesn't act on a title alone. The turn a click starts should show the option's full text from the report and go through the normal confirm before anything changes."
   - **Who can click.** A click is a message from the person who clicks, and the allowed-users list and the principal map judge it as they judge a typed message ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), the Slack adapter). Slack has no membership for a thread, and the post of an unattended run has no requester. So each allowed member of the home channel can start that turn. The answer: "Allowed members of the home channel is fine. They can already talk to the agent there, and whatever a click starts still goes through the tier and the confirm. Use the `gateway` mark where a choice should be limited further."
   - **A choice that the gateway owns.** A choice can carry the `gateway` mark ([`spec-a2a-payloads.md`](spec-a2a-payloads.md), "Chat messages"): the gateway then decides who can answer it. The delivery would set the mark, because the validator refuses it on a message that a run carries. The answer on who can click names this mark for a choice that is limited further.
   - **A stale click.** A card has no end date, and the thread key of question 3 has no date. A click days later, or after a restart of the gateway, can find no report that the gateway holds for the clicked message. The turn then gets the newest report that is stored for the thread. Question 5 covers only a part of this: a later post in the thread. The answer: "A stale click should not act. If the newest stored report for the thread says the incident is resolved, or is newer than the report the card came from, answer with that and don't start the option's turn. The person can click again on the newer card if there is one."

2. Is there a post before the triage ends? A built-in alert posts at once and the triage edits the post. Proposed: no first post for an alert route. The sender's own channel already shows the alert, and a first post needs a second post path in the delivery.
3. The delivery of an alert run with `delivery.mode: chat`, and its thread key with no date ([§3](#the-thread-of-an-incident)). Decided on 2026-12-15: the owner of the delivery design accepted both, in the comment that question 1 links.
4. Which channel. Proposed: the place of each other unattended result. A channel for alerts apart from reports is the subject of #6472.
5. A later post in the thread. If a follow-up or a resolution posts in the thread, the report of the first card must stay the report that a click on that card reads. The report that is stored for a thread is its newest one. No step of this design posts a second report into the thread. Step 3 of the alert path must keep its posts apart from the stored report of the card before it posts there. By the answer to question 1 on a stale click, a click on the first card does not start the turn of its option when a newer report is stored for the thread.
6. Link buttons. The card of a built-in alert has a link button for each link on the link line of its report that passes the rule for a link. Proposed: the card of an alert route has none in its first version, and the links stay text in the folded report.
7. Which confirm does the turn of a click go through on the `platform` route? Open: for the security approver. The answer to question 1 says that the turn "should show the option's full text from the report and go through the normal confirm before anything changes", and that "whatever a click starts still goes through the tier and the confirm". These are facts of `main` on 2026-12-15, each read in the code or in the text that is named:

   - The turn of a click carries no structured confirm. The gateway sets `ChangeRequested` only for a message whose intent is `IntentConfirm` (`startTask` in `a2a/gateway/gateway.go`), and a click on a choice sets no intent (`a2a/gateway/slack_interactive.go`, `a2a/gateway/gchat_clicks.go`).
   - The structured confirm gates the write of a profile worker: `ChangeRequested` goes on the submission of a profile route (`submissionPayload` in `a2a/gateway/profiles.go`). The console and the inject door send it, and no chat backend has a confirm button for it (`IntentConfirm` in `a2a/gateway/adapter.go`).
   - On the `platform` route, the turn runs under the profile of the Planning Agent, which delegates (`a2a/docs/hermes-bridge.md`). The platform persona can open a pull request on "apply" in reply to an incident-triage option that it offered (`agents/platform/SOUL.md`, §3, item 3). The Planning Agent states the target back and waits for a yes before it delegates a destructive ask (`agents/chat/SOUL.md`). That is a rule of a persona text, and not a control of the gateway.
   - The gateway has a confirm card of its own, with Confirm and Cancel as choices that the gateway owns, and only the press of the requester counts. Its one kind is a schedule's create or update, and no code of `a2a/` outside the tests registers a kind (`a2a/gateway/confirm.go`).

   The order of [§5](#5-order-of-the-work) does not hold the card for steps F and G. Whether the card can reach a user before the two rules of the answer are built is a part of this question.

   This design decides none of it. Step G and step E of [§5](#5-order-of-the-work) wait for the answer.
