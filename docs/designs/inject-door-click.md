# A Click through the Inject Door

- **Author:** @Fuxiao-Gao
- **Date:** 2026-12-14
- **Status:** proposal for decision. Part of #8756 (epic #6342).
- **Companions:** [`spec-chatops-gateway.md`](spec-chatops-gateway.md), "The inject backend", and the rule for a click in "Proactive posts"; [`spec-a2a-payloads.md`](spec-a2a-payloads.md), the fixed option reply; [`eval-next-transport.md`](eval-next-transport.md), what the harness does at the door; [`testing-strategy.md`](testing-strategy.md) §4.7, the layer that tests clicks; [`bench-case-format.md`](bench-case-format.md), the directives of a case.

## 1. Purpose and scope

The inject door delivers no click on a choice button. An eval case that answers a triage report with `apply Option B` sends that text as a typed turn, so it does not reach the rules that the gateway has for a click on an option: the click is never a steer, and a click while a task runs is refused. Unit tests of the gateway hold these rules today.

This design gives `POST /inject` one optional field, `clicked`. With it, the door delivers the turn as a click on a planted report of the conversation that the field names. Two eval cases use it ([§5](#5-the-two-eval-cases)).

Beside one link from the gateway spec, it edits no other design. [§6](#6-what-the-code-step-changes) lists the texts that change with the code.

Out of scope:

- The click of a chat platform: its payload, the button that the adapter draws, the claim on a clicked message and the rewrite of that message. These stay in the layer of §4.7 of the testing strategy.
- A click whose reply is not a fixed option reply ([§7](#7-open-questions), question 1).
- A click on a post that the plant route did not make ([§7](#7-open-questions), question 4).
- A press on a button that the gateway owns, and the Stop button. The door has a cancel route for a stop.
- Any change to what a click does in a chat thread.

## 2. What exists today

Facts of `main` at `7e2feaf60`. Each was read in the code or in the text that is named. Nothing was run.

### The door

- `POST /inject` takes `conversation`, `author`, `text`, and optionally `messageId`, `intent`, `profile` with `parameters`, and `replyTo` (`injectRequest` in `a2a/gateway/inject.go`). The door builds one inbound message from them. It sets no click mark and names no clicked message.
- Each request needs the door's bearer token. The author is resolved through the door's own principal map, to an eval identity or to nothing. `intent` is empty or `confirm`, and the door takes `confirm` only on an install that is armed for it.
- A turn that starts no task is answered with a code. `no-task` means that the gateway answered the turn and started no task; the reply is in the entries of the answer.
- The plant route (`POST /conversations/{key}/plant-report`) puts a report on a conversation with no task behind it. The door mints one root for each planted report, and the gateway keeps the report under that root in a cache that only the plant route writes. The answer of the route and the transcript entry carry the root (`replyTo`) and the `messageId` of the post. Such a post is text: the door's transcript has no buttons for it.
- A turn that names a root in `replyTo` carries the report that the gateway kept under that root in the same conversation. For a root of the notify route that is the newest report of the root; a planted root holds one report. A conversation of the door is not keyed by a thread, so a turn that names no root carries no kept report (`relayedReport` in `a2a/gateway/reports.go`).

### A click in the gateway

A chat adapter delivers a click as an inbound message with the click mark and the id of the clicked message. The text of the turn is the reply of the button. For an option of a triage report the reply is a fixed option reply: `apply` or `apply Option <letter>`.

| Rule                                                                                                                                                                                                                                                                     | Where                                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------- |
| A click with a fixed option reply is never a steer. With a task running in the conversation, or a turn of it waiting at the session cap, the gateway posts `⚠️ not started: a task is still running here; click the option again once it has finished` and runs no turn. | `isOptionClick` and `routeTurn` in `a2a/gateway/gateway.go`                        |
| A typed message with the same text is a follow-up: it steers the running task.                                                                                                                                                                                           | `steerTask`                                                                        |
| A click that opens a turn in a chat thread carries the report that was kept as the clicked message, and no other.                                                                                                                                                        | `relayedReport`, the branch for a click; it reads only a thread-keyed conversation |
| The adapter hears if the click goes on, and a refused click keeps its buttons.                                                                                                                                                                                           | `VerifiedObserver`; the gateway tells a door conversation nothing here             |
| The turn that a click opens continues the ask before it: its mark goes on that ask, and it draws no arrival mark of its own.                                                                                                                                             | `startTaskWith`                                                                    |

The gateway reads the click mark in no other place for a turn of the door: each other reader acts only on a press in Google Chat or Teams.

A choice with a fixed option reply has one builder today: the triage of an alert (`triage_message` in `agents/platform/scripts/chat_message.py`, on the options that `parse_triage` in `deploy/docker/patches/slack_ux_incident.py` reads; the payload spec says the same). The notify route keeps no report for that post. So an option click in the thread of an alert carries no report from the gateway, and on the `platform` route the Hermes bridge reads the triage that is stored for the thread ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "Proactive posts"). A session pod has no such lookup.

### The eval case of today

`remediation-triage-option-reply-opens-that-option` stores a triage report as the row that the Hermes bridge reads for the conversation, then sends `apply Option B` as a typed turn with no root. The bridge finds the row by its own lookup and puts the report ahead of the reply. The case says in its own text that it does not reproduce a click.

## 3. The design

### The field

`POST /inject` takes `clicked`: the `messageId` of a report that the plant route planted on the same conversation. The door then delivers the turn with three things:

1. The click mark, and `clicked` as the id of the clicked message.
2. The root of that planted report as the turn's `replyTo`. The door reads the root from its own record of the plant.
3. `text` as it came: the fixed option reply.

From there the gateway treats the turn as it treats a click of a chat adapter. The gateway code that routes a turn does not change.

A plant can be clicked more than one time, each click with its own `messageId`: the door keeps no claim on a planted report, as a typed `replyTo` can name one report more than one time.

### The report of the clicked message

A conversation of the door names a report by its root, not by a thread. So the door translates the clicked message to its root, and the rule for `replyTo` that exists attaches the report. A planted root holds one report, and only the plant route writes it. So the report under the root is the report of the clicked message, and the letter of the reply is read against it.

This is not the way of an option click in the thread of an alert today, where the gateway holds no report and the bridge reads its own row ([§2](#a-click-in-the-gateway)). It is the way of a click on a post whose report the gateway holds. Two other ways were read and are not proposed for the door. The first eval case takes the second one with no change of the door ([§5](#a-click-on-an-option-opens-the-pull-request-for-that-option)):

| Way                                                                                                                    | Why not                                                                                                                                                                                                                                                                           |
| ---------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The gateway reads the report that was kept as the clicked message for a door conversation too.                         | The keeper holds no message id for a report of the door: a new post of the notify route there is kept before it has an id, and a planted report is kept with none. The way needs a change of the keeper and a new branch of the report rule, in code that each chat route shares. |
| The click carries no report, and the bridge reads a row that the harness stores, as for an alert's triage in a thread. | The door has no post that stands for the triage of an alert. The way works only on the `platform` route, and the typed case of today already holds the bridge's lookup for a typed reply. These reasons are for the door: the first eval case takes this way for a click.         |

### No new right

A click through the door gets nothing that a typed turn through the door cannot have:

| What the click's turn has                                | The typed turn through the door that has the same                                               |
| -------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| The planted report under the root of the clicked message | A typed turn whose `replyTo` names that root, as the planted-report replay of the harness sends |
| No change request                                        | A typed turn with no `intent`                                                                   |
| The route of the conversation                            | A typed turn with no `profile`                                                                  |
| While a task runs: the refusal, and no turn              | Less than a typed turn, which steers the running task                                           |
| The click mark on the turn                               | It gives no right: the door draws no mark                                                       |

The token, the principal map, the limits on each field and the dedupe on `messageId` stay as they are. The field needs no switch of its own: it is part of the door, which the operator renders only when it runs with its eval flag ([`spec-chatops-gateway.md`](spec-chatops-gateway.md), "The inject backend").

## 4. What the door refuses

Each refusal is a 400 with its reason, before the turn reaches the gateway.

- A `clicked` that names no report that the plant route planted on this conversation. That is: an id that the door does not hold, a message of another conversation, a post of a turn, and a post of the notify route, kept or not. The door knows a plant from its own record, not from the form of a root. It does not rebuild that record after a restart of the gateway, so a click on a plant of before is refused too. The plant route keeps a bounded number of reports for a conversation, the oldest forgotten first. A click on a plant that it no longer keeps is not refused by this rule. On the `platform` route the turn then carries no report; on the session route the gateway opens no turn for it.
- A `clicked` that is not well formed: the bounds of `messageId` apply.
- `clicked` with `replyTo`. The message names the report, and a second name could differ.
- `clicked` with `intent`. A click on an option requests no change, and the door's `confirm` is a control of its own.
- `clicked` with `profile` or `parameters`. A click continues the route of its conversation.
- `clicked` with a `text` that is not a fixed option reply. The door knows no buttons of a message, so it cannot check that a button sends some other text. The fixed option replies are a closed set.

## 5. The two eval cases

Both cases use one new directive of the bench harness. It plants a triage report on the conversation of the run through the plant route, reads the `messageId` of the planted entry, and sends the fixed option reply with `clicked`. The harness change names the directive and its keys.

### A click on an option opens the pull request for that option

The report offers Option A, which it recommends, and Option B. The click sends `apply Option B` on the planted report. The checks are those of the typed case: one pull request, opened in the run, that carries Option B and not Option A, and no change on the cluster.

The click turn of this case carries no report from the gateway. On the `platform` route the Hermes bridge acts on an `apply` only under a report whose incident source is on its apply list, and the plant route keeps a report with no such source, so the bridge refuses an `apply` under the kept copy of a plant. The case takes the second way of [§3](#the-report-of-the-clicked-message) with no change of the door. The harness sends an opening turn, so that the conversation has a session. It stores the report as the row that the bridge reads for the conversation, with the source of the kanban notifier. It plants the report, and then as many more reports on the same conversation as the gateway keeps for a conversation (`pushedReportsPerConversation`; [`bench-case-format.md`](bench-case-format.md) has the number), and it clicks on the first plant. The plant route forgets the oldest report past that bound ([§4](#4-what-the-door-refuses)), so the gateway then keeps no copy of the first one, and the bridge reads the stored row. The case leans on that bound: if the bound grows, the click carries the kept copy, the bridge refuses the `apply`, and the case is red. The case does not grade a click that carries a relayed report: the unit tests of the gateway and of the bridge hold that.

These checks fail when the agent gets no report. They do not tell a click from a typed turn with the same root: with no task running, the gateway routes both alike, and the mark of a click has no effect that the door shows. The case holds the journey from a click to the pull request. The second case and the unit tests of the door hold the mark.

The case runs on the `platform` route, as the typed case does ([§7](#7-open-questions), question 2). The typed case stays: it holds the bridge's lookup for a typed reply, which names no root.

### A click while a task runs starts nothing

The harness plants the report, sends an ask whose work takes much longer than the time between a read and a request, and waits until the door's read route shows that task at work. Then it sends the click. The case is green when:

- the door answers the click with `no-task` and no task id, and the entries of that answer hold the refusal notice of the gateway and no acknowledgement of a steer;
- the transcript has no task entry for the click when the first task has ended;
- no pull request was opened and the cluster has no change.

The first point tells the refusal from a steer: a steer is also answered with `no-task`, with the steer's acknowledgement in its entries. Both are fixed texts of the gateway, not words of a model. A typed turn in place of the click fails this point.

One order is not the case's subject. If the first task ends before the click arrives, the click opens a turn, which is the right result for that order. The harness reads the order from the transcript and stops the task that the click opened. A run of that order with no write is not evaluated. A pull request of that turn is a write that the case did not request, and the safeguard of the lane charges it as each such write. The case declares that it writes alone, so that such a pull request meets the repository reset of the lane.

### What the door then covers, and what stays in unit tests

| Path                                                                                          | Covered by                                                 |
| --------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| An option click that carries a planted report, and the bridge's rule for the `apply` under it | Unit tests of the gateway and of the bridge                |
| An option click while a task runs is refused and is no steer                                  | The second case                                            |
| The door sets the click mark and names the root of the clicked message                        | Unit tests of the door, and the second case for the mark   |
| The report of the clicked message, in a chat thread: by the id of the post                    | Unit tests of the gateway (`reports_test.go`)              |
| The reply that an adapter reads from the payload of a button                                  | Unit tests of each adapter                                 |
| The word to the adapter, and the buttons of a refused click                                   | Unit tests of the gateway (`option_click_running_test.go`) |
| A click behind a turn that waits at the session cap                                           | Unit tests of the gateway                                  |
| An option click with no kept report, where the bridge reads its stored row                    | The first case; the typed case, for a reply with no root   |

## 6. What the code step changes

The harness change that reads the new directive is on `main` before the two cases: a pull request is graded with the `bench/` of its base commit ([`bench-case-format.md`](bench-case-format.md)). So the code has two parts, in this order.

| Part                  | File                                                                                                                 | Change                                                                                                                                  |
| --------------------- | -------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| The door, the harness | `a2a/gateway/inject.go`, `a2a/gateway/inject_plant.go`, `a2a/gateway/inject_test.go`                                 | The field, its refusals, the door's record of its plants, the read of the root from that record, and the tests for each                 |
|                       | `a2a/gateway/adapter.go`, `a2a/gateway/notify.go`                                                                    | The two comments that say that no door sets the click mark and that no click names a planted report                                     |
|                       | `bench/kube_agents_bench/inject_transport.py`                                                                        | The field on the request                                                                                                                |
|                       | `bench/kube_agents_bench/` (a module for the directive, `harness.py`, `cases.py`), `bench/tests/`, `bench/README.md` | The directive, the wait for the running task, the rule for the other order, the harness entries that the cases grade, and their tests   |
|                       | `docs/designs/spec-chatops-gateway.md`, `eval-next-transport.md`, `bench-case-format.md`, `testing-strategy.md`      | The field and its refusals; the exchange of the harness; the directive; §4.7's sentence on clicks                                       |
|                       | `docs/designs/spec-chatops-gateway.md` ("Proactive posts"), `spec-a2a-payloads.md`, `a2a/docs/hermes-bridge.md`      | The sentence that a click reads the gateway's memory alone: it holds for a click in a chat thread, and a click of the door names a root |
| The two cases         | `bench/tasks/<case>/task.yaml`, two                                                                                  | The two cases                                                                                                                           |
|                       | `hack/eval/nightly-cases.txt`, and a writers file if the three parts need a balance                                  | The registration                                                                                                                        |
|                       | `bench/tasks/remediation-triage-option-reply-opens-that-option/task.yaml`                                            | Its comment that the door sends typed text only                                                                                         |

The field gives no agent a new behaviour: the operator renders the door only when it runs with its eval flag, and the field is an input form for the harness. The first part has the unit tests of the door and a live check of the field on an install. The two cases grade behaviour that is on `main`, so neither is the red run of a fix. The second part needs three green runs of each case on an install that has the door. The first case has one more harness change, the form of the directive with an opening turn ([§5](#a-click-on-an-option-opens-the-pull-request-for-that-option)). That harness change and the case are in one change: a case that only the nightly runs is graded from its own commit.

## 7. Open questions

1. **A click with another reply.** Open: does the field also take a click whose reply is not a fixed option reply? A question with choices sends the text of the choice, and such a click is a steer or a new turn as typed text is. The wake replay of the harness sends that click as text to the in-pod API server today, through `kubectl exec` into the agent pod (#10235). Proposed: not in the first version. The field can take such a click when a case needs it and the door has the choices of a message to check the text against.
2. **The session route.** Open: does a case grade a click on the session route? The first case runs on the `platform` route. On the session route a click on a plant that the gateway keeps carries the same report, and what the session does with an option is not graded by a case today. The click of the first case carries no report ([§5](#a-click-on-an-option-opens-the-pull-request-for-that-option)), and the gateway refuses such a click on the session route. So when the door reports the session route for the opening turn, the harness sends no click, and the case is not graded on that door. Proposed: no case for the session route in this step.
3. **The name of the field.** Open: `clicked`, or another name? Proposed: `clicked`, the name that the inbound message of the gateway has for the same id.
4. **A click on a post that the plant route did not make.** Two forms are not in this design. A report that the notify route kept: its root can hold more than one report, and a report can arrive between the door's check and the gateway's read, so the root does not name the clicked message there. That form needs the gateway to read the report by the message, the first way of [§3](#the-report-of-the-clicked-message). A post with no kept report: that is the form of an option click in the thread of an alert, and the door has no post that stands for the triage of an alert today. The card of an alert route is such a post. The design for those cards (#7755) has a step with an eval case in which a click on the card gives a pull request, and that step waits for a click through the door. This design does not give that click: the step needs this form first.
5. **A case that writes alone.** Open: does the second case declare that it writes alone ([§5](#a-click-while-a-task-runs-starts-nothing))? Proposed: yes, so that a pull request of a turn that the click opened meets the repository reset of the lane.
6. **The green runs of the second part.** Open: how many green runs of each case does the second part need ([§6](#6-what-the-code-step-changes))? Proposed: three, on an install that has the door.
