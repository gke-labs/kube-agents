# Platform Session Management & Incident Triage Flow

This document details the architecture and workflow for routing GKE Kubernetes warning alerts into persistent diagnostic agent sessions, enabling interactive threaded troubleshooting in chat platforms (Google Chat and Slack).

---

## Architecture Overview

AI agent execution is typically stateless and triggered on-demand. To support proactive GKE warning troubleshooting, we run a local stateful proxy server called `session_kv_server.py` (the REST Bridge) on the Platform Agent host on `127.0.0.1:8699`.

This server acts as a bridge between the **GKE Event Watcher** (monitoring target clusters) and the **Hermes Gateway** (running the LLM reasoning turns). The **drift detector** is a second producer on the watcher's side of that bridge, posting out-of-band cluster changes to the same routes; see [the second producer](#the-second-producer-gitops-drift). The `stall-watch` cron script is a third, posting namespaces whose controllers stopped making progress; see [the third producer](#the-third-producer-controller-stall). The turn it starts runs on the gateway's default profile — the **Planning Agent** — which delegates the diagnosis on the kanban board to the **Cluster Agent** of the cluster that raised the event, so the agent that investigates the failure is the one scoped to the cluster it happened on.

It binds loopback rather than `0.0.0.0` because every one of its callers shares this Pod's network namespace: the event watcher and the drift detector, both in the `agent-api-auth` sidecar, the Platform MCP server, the `incident_context` plugin, the gateway's kanban notifier, and the chat adapter's scheduled-report relay, the two findings scripts, the `stall-watch` cron script, and the hermes-bridge sidecar, which records a gateway conversation's route (`PUT /v1/sessions/{id}/route`), stops that conversation's kanban cards (`POST /v1/sessions/{id}/cards/stop`, below), reads the report stored for a conversation a reply arrives on (`GET /v1/incidents/by-thread`, the `incident_context` read on the `api` executor's path), records a human's `apply` under an alert's report (`POST /v1/incidents/apply` with the card's `card_chat_id` and `card_thread_id`, the hook's record on the same path), stores each scheduled report the A2A gateway posted against its thread (`POST /v1/incidents` with `replace: true` and its own `source`, asked over the bus), relays the Slack Home tab's board (`GET /v1/board`), and reads the kanban cards a console, MCP or A2A-door turn waits on (`POST /v1/kanban/session-cards`, the query in `kanban_session_cards.py`). The hermes-bridge also records a session's origin (`PUT /v1/sessions/{id}/origin`). The work-origin callers are the rest ([below](#work-origin-tables)): the board's insert-time stamp (`deploy/docker/patches/kanban_origin.py`) reads a turn's origin (`GET /v1/sessions/{id}/origin`) and redeems stamp tickets; the bootstrap hand-off and the GitHub scan gate mint those tickets through it; the cron scheduler's origin patch (`deploy/docker/patches/cron_job_template.py`) reads and records a job's origin; the `pr_opened` plugin writes the proposals ledger and, with `KUBEAGENTS_POST_MERGE_CHECK` not `off`, the post-merge records; and the `chat_metrics` plugin reads its counts. The `session_store` plugin writes the `origin` keys of `session_metadata` straight into the database, not through a route, and `post_merge_check.py notice`, `health` and `report`, `post_merge_edited.py fill`, `post_merge_environment.py fill` and `post_merge_followups.py` update `post_merge_records` the same way. No count here on purpose: the list keeps growing and a stated total is what goes stale first. Every route except `/healthz` and `GET /v1/events` also requires a bearer token from the `SESSION_KV_API_KEY` key of the agent's Secret (the ten routes under `/v1/findings` also take a second key, the findings key, which is derived from that key by `findings_key.py`, stored nowhere, and taken by no other route; `GET /v1/events`, a read of the events ledger for the weekday recap, takes only a third key, the events key, derived the same way under a label of its own, and refuses each other key; `POST /v1/post-merge/records` also takes a fourth key, the record insert key, derived the same way under a label of its own and taken by no other route; the findings listener, `findings_listener.py`, forwards the findings routes with the findings key, that read with the events key and that insert with the record insert key, and the operator does not set its switch) — the rows it serves carry chat identifiers, and loopback inside a shared namespace is not on its own an authorization boundary. Deliberately not `API_SERVER_KEY`, which is the non-secret sentinel `cluster-internal-trusted` and would authenticate nothing. When the key is absent the server answers `503` to every authenticated route and logs why; see [the credential-isolation design](../../../docs/credential-isolation-design.md#the-loopback-only-exception).

### Key Responsibilities:

1. **Deduplication:** Maps repeat events to the same troubleshooting session, preventing alert flooding and saving LLM token costs.
2. **Dynamic Thread Resolution:** Captures the Chat API message ID returned from the first alert, saving it as the persistent thread key.
3. **Incident Triage Context Preservation:** Persists completed triage reports inside the local SQLite database.
4. **Gateway Message Rewriting Hook:** Integrates the `incident_context` plugin to intercept user replies on active incident threads and automatically prepend the triage report, allowing the fixer agent session to run with full context. An `apply` among them is also recorded for the recurrence hold ([below](#holding-a-recurrence-while-its-fix-waits-for-review)). An `apply` acts only on a report that offers a fix: the row's `source` is on `INCIDENT_APPLY_SOURCES` (today only the kanban notifier's `kanban-triage`) and the report carries a "What to do" heading followed by a lettered option or the `To authorize:` call to action (`kanban_notifier.actionable_report`). Under any other report (the cron relay's rows, under `cron-relay`; `send_notification`'s, which name no source; and the A2A gateway's `a2a-*` rows, among them `a2a-triage`, a triage run's report that the gateway keeps only when the run completed and the report offers options, stored and relayed but refused for an `apply` until the source is added to the list) the `apply` is not recorded and the agent gets the user's words with a line saying the report offers nothing to apply, not the report; `POST /v1/incidents/apply` answers 409 for such a row. Any other reply gets the report as before. The thread keeps its first report, except that the notifier's `kanban-triage` write takes over a row that names no source (one from before the notifier and the relay named their rows, or a `send_notification` post that landed first); an `a2a-triage` write takes over no row, and the relay's `cron-relay` rows stay as they are.
5. **Severity Gate & Event Ledger:** Records every forwarded event in `intercepted_events`, then alerts on the warning ones only. The drift detector and the stall watch write to the same table under `reason`s of their own; see [the second producer](#the-second-producer-gitops-drift) and [the third](#the-third-producer-controller-stall). Informational events are held back from chat and reported as a count by the daily recap. Events an alert-exclude rule held back in the watcher arrive on `POST /v1/excluded-events` with no session, as rows marked `excluded = 1` (one per object and reason per hour, with later records added to its `occurrences`), and the recap counts them on a line of their own that names the five noisiest workloads. `GET /v1/intercepted-events` lists them with the status `excluded`. They count toward `LEDGER_MAX_ROWS` like every other row.
6. **Daily Alert Ceiling:** Caps how many alerts of each severity reach chat in one UTC day, bounding the volume that survives deduplication.
7. **Scheduled-Report Relay:** Accepts a finished report from a specialist's cron job on `POST /v1/cron-reports`, posts it as written (for the scheduled delivery of a fleet-audit job the image ships, it posts the report `finish` rendered for each repository, with a line naming any it did not finish, or a notice that the run did not finish, and on Slack a one-repository report is replaced by a headline linking its ledger issue), and stores the full report against the thread it lands in, so a reply there reaches the Chat Agent with the report attached. Its caller is the scheduler, not the model: `deliver: "chat"` resolves to a delivery-only platform plugin whose sender POSTs here, and `report_to_chat` remains for a job that needs to report mid-run. Deliberately not a mode of `/sessions/{id}/inject`: a scheduled report has no severity and must not spend the alert ceiling above. See [the design](../../../docs/designs/cron-report-relay.md).
8. **Triage Routing:** Instructs the front door to hand the diagnosis to the Cluster Agent of the cluster the event came from, and records the chat route that carries the report back.

### Triage Routing

The session lands on the front door and cannot land anywhere else. Hermes selects a profile by URL prefix (`POST /p/<profile>/api/sessions`), only when `gateway.multiplex_profiles` is enabled — it is off by default and this install does not set it — and only against that profile's own `API_SERVER_KEY`. A `profile` key in the request body is accepted with a `201` and dropped, so it looks like routing and is not. Routing is therefore a prompt, not a parameter.

`_build_agent_query` writes that prompt for the front door — for an event; a `gitops-drift` or `controller-stall` inject is routed to its own builder at the top of the same function — and it is addressed to a router rather than to a diagnostician: make one `kanban_create` call, assign it to the `cluster-*` agent scoped to the event's cluster, and copy the body between two markers verbatim. `_triage_task_body` builds that body — the event details and the report template — and it is the front door's job to move it across unread. The event's object path, reason and message are written by whoever wrote the Event, so every builder here reads them through `_defang_event_field`: invisible and control characters stripped (`untrusted_text.strip_unsafe`), the text NFKC-normalised, default-ignorable characters such as variation selectors removed, the shared prompt-token list (`untrusted_text.LLM_PROMPT_DELIMITER_TOKENS`) blunted, a backtick, tab or line break replaced with U+FFFD, a run of three or more line characters (any Unicode dash, the minus signs, the low line, macrons and overlines, box-drawing and block characters; spaces between included) shortened unless a letter or digit sits on both sides of it, as in a Kubernetes name, and the words "task body" blunted in any case with a separator between them, with some lookalike letters matched, which blunts the common spellings of a copy-verbatim marker, and each cut (256 characters, 2,048 for the message). The token and marker-word checks, here and in the drift renderers and the copy-marker guard, also read a normalised view: each character decomposed, the marks, format, control, default-ignorable, private-use and unassigned code points and the braille blank in a fixed Unicode 17.0.0 table dropped, and the rest recomposed, with a match replaced over exactly the characters it came from. The quiet follow-up line, the chat alert and the fix reminder read the Event's fields through the same helper, since a model can read them too: the follow-up as a comment on the alert's card, the alert and reminder when a member quotes one in a reply. The alert joins a multi-line message with " / " first, so it still reads as one line in chat. Everything in that design is a response to the front door being helpful: given the brief as instructions rather than as cargo, it summarised, and filed extra cards asking other agents to deliver the report. When `INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true` (a `spec.deployment.env` entry, passed through by the operator like `INCIDENT_WORKLOAD_DEDUP_SECONDS`), `_build_agent_query_with_pull_request` asks the front door for a second `kanban_create` call assigned to `platform` with `parents: ["<triage_card_id>"]` and a verbatim body from `_triage_pr_task_body`; the dispatcher holds that second card in `todo` until the diagnosis card settles (`done` or `archived` — while the diagnosis card is `blocked`, the second card stays held in `todo` and is surfaced by `kanban_board_health`, and if the blocked parent is archived without a report, step 2 of `_triage_pr_task_body` sees `status != 'done'` and completes without opening a pull request), and when the diagnosis completes the Platform Agent opens the GitOps Pull Request for the recommended fix without waiting for a chat reply. That card's branch (`_incident_branch`) is keyed on the workload the way the incident fold keys it (`_fold_key`, [below](#folding-a-workloads-repeat-events)), so every replica of a Deployment lands on one branch, and an event folded into an open incident starts no turn and files no pull-request card.

Delivery is the card itself. Hermes subscribes every card to the session it was filed from, and posts a subscribed card's `result` to chat when it turns terminal — so the Cluster Agent finishes with `kanban_complete` and nothing else, and the report reaches the thread the alert was raised in. The body's whole job on that point is to insist the entire report goes in `result`, since `result` is verbatim what the reader sees.

Two more things travel in that prompt since #656. The call is made without `goal_mode`: a goal-mode card is graded by Hermes's judge against its title and body before `kanban_complete` is allowed through, and a body that is a report template cannot be satisfied that way — on 2026-08-12 a worker whose correct report the judge rejected had no exit but a sticky `needs_input` block with `result = NULL`. And the body states a **Done when** (the `State at HH:MM UTC:` opener from the agent's own read, the root cause with evidence, at least one GitOps option or an explicit no-change finding, the report recorded via `kanban_complete`) and asks for those facts in the one-line `summary` too, because the judge grades `summary` before `result`; a card graded anyway then has something gradeable and an answer that states it. The backstop for a card that blocks regardless is the `kanban-board-health` job on the Platform Agent's roster (`agents/platform/cron/README.md`), which names any card blocked past a day in the home channel, by title and how long it has waited, when it first gets stuck and then weekly while any stays stuck.

The address is what used to be wrong. An event-triage turn arrives over the REST gateway, whose single ingress chokepoint stamps `platform="api_server"` and puts the session id in `chat_id`, so the subscription was written well-formed and pointing at no chat platform that exists — the report was produced, stored on the card, and delivered nowhere. That is issue #630. `deploy/docker/patches/kanban_event_routing.py` closes it inside the image: it looks the session id up in `session_metadata`, which `_register_session_routing` wrote before the turn started, and substitutes the alert's real `platform`/`chat_id`/`thread_id` at subscription time. A session with no recorded route, or one recorded as non-chat, falls through unchanged. The hermes-bridge records a route the same way for its `a2a-*` sessions, so a card filed in a gateway conversation reports back to that conversation, and the lookup follows Hermes's compression lineage when the session has since been renamed; [the gateway spec](../../../docs/designs/spec-chatops-gateway.md) has the conversation route.

The session id is therefore the thread key, and `session_metadata` records the `platform` alongside the `thread_id`: a thread belongs to exactly one chat platform, and a report addressed to the other is not degraded to the home channel but refused outright.

#### Limiting the open triage pull requests

With `INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true` and `INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS` above `0` (chart: `platformAgent.deployment.incidentMaxOpenPullRequests`; `0`, negative or not a number is no limit), `_attempt_triage_start` asks `_triage_pull_request_decision` before it builds the query, for an event triage only. `_claim_triage_pull_request` counts the branches that start with `INCIDENT_PR_BRANCH_PREFIX` and have an open proposal on the forge from the managed repository itself (a row counts when its `sourceRepo` is, whatever its case, the `path` the listing gives beside the repository's key, the forge's own name for the repository; a fork's, whose `sourceRepo` names another repository or none, does not count, and an incident branch in a repository the answer gives no `path` for leaves the count unknown) (one read of the broker's shared listing of the install's own open proposals, `proposal-listing`, with `maxAge` of `TRIAGE_PR_LISTING_MAX_AGE_S`, one day, within `TRIAGE_PR_COUNT_TIMEOUT_S`, 10 s; the count makes no forge call), plus the branches in `triage_pr_reservations`. A repository the listing answers as `none`, one the broker cannot list, is counted the same way from the `proposals` it carries, the rows the broker last knew of it; a `none` that carries no `proposals` adds nothing. The listing is read and the reservations are read and written under one lock (`_TRIAGE_PR_CLAIM_LOCK`), so triages that start together count each other before any pull request exists, and no claim acts on a listing answer older than one another claim already acted on; a broker that does not answer holds each waiting start for up to `TRIAGE_PR_COUNT_TIMEOUT_S` for each claim ahead of it. Under the limit, or when the incident's own branch is already counted (its card revises that pull request), the branch is reserved and the query is `_build_agent_query_with_pull_request`. At the limit, `_build_agent_query` gets `open_pull_request=False` and writes the default query, and once the turn starts `TRIAGE_PR_CAP_NOTE` is posted where `_triage_not_started` posts its notice: in the alert's thread, or under the alert's quoted first line when it has no thread. With no chat platform the note is only logged. A count the listing cannot give (the broker does not answer or refuses, the listing is switched off with `CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING`, or a repository's listing is `unknown`, which one read more than a day ago is) is held the same way with `TRIAGE_PR_UNCOUNTED_NOTE` (`TRIAGE_PR_UNCOUNTED_AT_LIMIT`). The broker keeps the listing by default wherever its readings sweep runs, and, where the sweep is off, when `INCIDENT_TRIAGE_OPEN_PULL_REQUEST` is on and the limit is set: it reads the same two variables from `spec.deployment.env`, literal values only, as the agent does. A reservation's time limit (`TRIAGE_PR_RESERVATION_MAX_S`) releases it only once every listed repository was read after the reservation was made, leaving out a listing kept through failed refreshes or from before its repository grew past what a refresh reads. No text the model reads changes: the held triage gets the query an install without the opt-in gets.

There is one reservation per triage and branch. It is released when its branch shows an open proposal (it then counts as open; in a repository the broker cannot list, the broker adds a pull request it opens to the rows it last knew, so the branch shows there too), when that triage's `Open GitOps PR for …` card assigned to `platform` is `done` or `archived` and opened no pull request after the oldest listing was read (a later one is in no listing yet, so the reservation still counts it; a listing kept through failed refreshes, which answers with `failures`, or from before its repository grew past what a refresh reads, which answers with the reason `too_many_open`, is left out of that oldest time, since the broker adds each pull request it opens there to the kept rows), when the triage does not start (`_triage_not_started`), and after `TRIAGE_PR_RESERVATION_MAX_S` (24 h) once every listed repository was read after the reservation was made, with the same listings left out. The last covers a card never filed, and a card that is `blocked` or held in `todo` behind a blocked triage card: such a card can still open its pull request, so it keeps counting until it settles or that release. Under the watcher's `--mode=shared`, where every incident shares one session, the first settled card, or one triage that does not start, releases every reservation. A daemon start also releases each reservation whose triage never reached `started` (a process that died between the claim and the start), beside the fold anchors. The count is the install's own proposals with the branch prefix: a pull request opened by a reply's `apply` counts when the branch `submit-suggestion` names for it (`platform-agent/<change_type>-<target_id>`) takes the prefix, and not otherwise.

### Daily Alert Ceiling

Deduplication bounds how often _one_ failure is reported. It does nothing about many _distinct_ failures at once — a node draining or a namespace collapsing produces a hundred unrelated pods, each a legitimately new incident. The ceiling is the backstop for that case.

`inject_message` classifies severity (`get_severity_details`), applies the [severity gate](#severity-gate), and then spends one of that severity's daily allowance before anything is posted or any agent turn is started. This is the only place both actions pass through, and severity is not known any earlier — `POST /sessions` carries no payload.

A [`gitops-drift` inject](#the-second-producer-gitops-drift) reaches the ceiling by a different route: it is graded `Warning` unconditionally and skips both the classifier and the gate, because the detector that sent it already decided the record was worth a human's attention. It is billed to a bucket of its own (`GitOpsDrift`) rather than to the `Warning` one its ledger row records it as, because `_claim_alert_quota` keys the table on the string it is handed and the two traffic shapes are not comparable: one `kubectl apply` over a directory is several audit entries and several injects, where the watcher's warnings arrive one incident at a time. Sharing the bucket therefore let routine drift cap-drop a deployed signal. The cost is that the ceilings add up, so a busy day of both posts more total alerts than the single budget allowed; neither ceiling bounds the fan-out itself.

#### Folding a workload's repeat events

The watcher deduplicates on the involved object's UID and the reason, so one broken Deployment reaches `inject_message` once per replica, once per replacement pod, and once per reason in a cascade (`Unhealthy`, then `BackOff`). With `INCIDENT_WORKLOAD_DEDUP_SECONDS` above `0` (default `3600`, which the operator renders into the container and the chart exposes as `platformAgent.deployment.incidentWorkloadDedupSeconds`; `0` turns it off; capped at `86400`; a negative value reads as `0` and an unparseable one as the default), a Warning-or-worse event for a `(cluster, namespace, object kind, fold_key)` that already has an admitted row younger than the window is written with `duplicate_of` set to that row (a Critical only when that row is Critical too, below). It claims no allowance, posts nothing and starts no turn, and the route answers `folded`. The watcher keeps its dedup entry unflagged and counts the event in `k8s_event_watcher_events_folded_total`, not as injected or as a triage session; `filtered` would let the next Warning sighting reopen the entry. A watcher that predates the status reads it as delivered, which keeps the entry the same way and miscounts it. The window runs from the anchor, so once it passes, the next new pod or reason from a workload that is still failing is announced again, unless the workload's fix is waiting for review ([below](#holding-a-recurrence-while-its-fix-waits-for-review)). The anchor lookup (`_workload_incident_anchor`) runs on the inject route under `_WORKLOAD_FOLD_LOCK`, so every event waits on it; it reads the ledger through the partial index `idx_intercepted_events_fold_anchor` on `(cluster, namespace, object_kind, fold_key, id DESC) WHERE fold_key != '' AND (notified != 0 OR delivery_error != '')`, and the start-up clear of `fold_key` walks the same index. The admission term is in the index because every forwarded event writes a row with its `fold_key` set whatever became of it, and a workload its severity's ceiling refuses for the rest of a day writes one row per sighting, none of which anchors: with the index on the key alone each later sighting walked all of them before concluding there was no anchor (1,600,122 SQLite steps on a 200,000-row storm, against 270 with the term), under the lock every other inject waits on. SQLite matches a partial index's `WHERE` against the query's text, so the queries spell the terms beside their bound parameters (`FOLD_ANCHOR_INDEX_TERM`); a reworded query that loses one goes back to scanning the table, which `test_session_kv_server.py` reads out of `EXPLAIN QUERY PLAN`, and the start-up replaces an index of the same name whose SQL lacks the term.

`fold_key` is what makes two events one workload. For a Pod event the watcher fills `context.controller_ref` with the Pod's owning workload, `<Kind>/<name>`, read from the Pod's controller ownerReference with a metadata-only GET once the event is admitted (`k8s-operator/cmd/k8s-event-watcher/owner.go`). A Pod with one folds on it: the pods of one Job, StatefulSet or DaemonSet are one incident, as a Deployment's replicas are, and its incidents of one reason share one pull-request branch. Only those controllers fold (`FOLDABLE_CONTROLLER_KINDS`): a static Pod's controller is its Node, and a Node is not a workload, and a ReplicaSet no Deployment owns (no matching `pod-template-hash`: a bare one, or an Argo Rollout's) is read as no owner. A fix pull request opened before the watcher sent the field, for a StatefulSet, DaemonSet or Job pod, is keyed to the pod's name, so a recurrence after the upgrade is not held by it and opens a pull request of its own; Deployment pods keep their key, except those whose hash is shorter than 8 characters (below). A Deployment's pods fold on the bare Deployment name and every other kind on `<Kind>/<name>`, so a StatefulSet and a Deployment of the same name stay apart. A value of any other shape is ignored. The field is empty when the Pod has no controller of those kinds, when the Pod is gone (a 404), or when the lookup failed (for example, an identity that may not read Pods on that cluster), and then the key is read from the pod's name, as below. A Deployment's pod (its ReplicaSet's pod-template hash, then its own suffix: `checkout-6cfdb6b98b-zwv24`) folds on the workload `clean_workload_name` gives it. The hash is `SafeEncodeString` of a decimal number, so its characters are only `4`–`9`, `b`, `c`, `d` and `f`, and the fold key is set only for a segment of 8–10 of those. That keeps out a CronJob run's pod (`report-29812345-abcde`) and a date-stamped Job's (`db-migrate-20261021-abcde`), which the display cleaner shows under the same prefix: folded, a Job's failure would sit under a same-named Deployment's incident. The hash is shorter than 8 characters for about 0.2% of pod templates, and without a `controller_ref` those Deployments do not fold: a lower bound would also match short name segments and fold different owners together. A non-Pod object folds on its own name. Without a `controller_ref`, any other Pod name has no key, so it neither folds nor anchors: a StatefulSet's `web-0` and `web-1` keep their ordinals, and a DaemonSet's or a Job's pods end in a five-character segment the cleaner also strips from a bare pod, where it is not a replica suffix (`api-cache` and `api-proxy` both display as `api`). Folding those would let one workload's alert silence another's, so they each still alert. A Critical event folds only into a Critical anchor: a workload that gets worse after its Warning went out is announced again.

An admitted row is one with `notified` non-zero or a `delivery_error`. A failed chat post resets `notified` to `0` within seconds while its triage keeps running, so anchoring on `notified` alone would let every sibling open its own triage on an install whose chat route is broken. A row the gate filtered, the ceiling dropped, or that was itself folded never anchors a window, and neither does a row whose triage start was given up: the triage pool retries a start that provably did not begin ([When a triage cannot start](#when-a-triage-cannot-start); a 2xx, a 5xx other than 503 or an error while waiting for the `/chat` answer counts as started, since the turn may have run), and when it gives up it clears the row's `fold_key`, so a sibling that arrives after that is admitted and starts the triage. While the start is queued or retrying the row still anchors: a start is on its way, and a sibling admitted then would open a second triage on the same incident. The same release happens when the background task dies on an exception before the start is queued, and every start of the server clears the fold key of every admitted row (a refused or folded row keeps its key and never anchors, since anchoring needs admission too), because a row whose task never ran (the process died between the insert and the task) or whose queued start the restart lost has nothing else to release it; a workload whose triage did start loses its window, at the cost of one more triage (one per severity, since a Critical folds only into a Critical) for a sibling that arrives after the restart. Siblings that folded into the row before it was released stay folded. For a start the pool gave up on, they are the ones that arrived while it was queued or retrying, up to the queue limit plus the retry budget, and the give-up notice in the anchor's thread is the record that no triage ran for the workload; for a task that died, they are the ones that landed while it ran. The daily recap does not count a folded row as withheld by the ceiling, and `GET /v1/intercepted-events` lists it as `folded`, with the anchor's id in its `duplicate_of`.

#### Holding a recurrence while its fix waits for review

Past the fold window, a workload can break again while the fix for its last incident is still a pull request waiting for review. With `INCIDENT_WORKLOAD_DEDUP_SECONDS` above `0`, `inject_message` then looks for that fix before admitting the event (`_open_fix_pull_request`): among the workload's five most recent admitted incidents that have a session (same cluster, namespace, kind and `workload_key`, with the event's reason the incident's own or one folded into it, since another reason is another fault the fix may not touch; a Critical event only among Critical ones), a pull request a card opened for the incident, which the forge still reports open. A card opened one when the board holds a `pr_opened` event on it (`agents/platform/plugins/pr_opened`), and the card belongs to the incident when it was filed in the incident's own session (`tasks.session_id`, which Hermes stamps on the card the front door files with `INCIDENT_TRIAGE_OPEN_PULL_REQUEST`). A human's `apply` (typed, or an option button's text) is filed by the front door in its own session, so the card that opens that fix counts by another route: `incident_context` records each `apply` in the incident's thread under a report that offers a fix (`POST /v1/incidents/apply`, table `incident_applies`; above), and the first card assigned to `INCIDENT_PR_ASSIGNEE` that carries the thread's subscription (`kanban_notify_subs`) and was created within `INCIDENT_APPLY_CARD_WINDOW_S` (30 min) after one of the thread's five most recent `apply`s (`INCIDENT_APPLIES_SCANNED`) is that incident's fix card. Only a reply found by its own thread is recorded: the first reply in a Google Chat direct message, recovered from its raw payload, is answered at top level, so its card carries no subscription to match. Any other card that only carries the thread's subscription does not count: anything asked for in the thread files one, so its pull request need not be the fix. On the platform the A2A gateway holds, which does not run `incident_context`, the hermes-bridge records the `apply` under a report that offers a fix instead (`lib.IsIncidentApply`, the hook's rule ported, which also reads an option led by its label, `<label> — apply Option B` when the label is the title of the option it names, or `<label> — apply` when it is the report's single proposed fix, read from the report's "What to do" bullets as the buttons are), at the alert's thread, on the opening turn of a reply there, and only when the row it acts on is that thread's own. An `apply` it acts on through a row stored at the turn's session and conversation key, where the kanban notifier stores a card filed in a gateway conversation, is not recorded, and its fix does not hold. A Google Chat quote-reply is not recorded there: the bridge reads the ask the gateway composes around the quote, not the member's words alone. A card filed in that turn is subscribed to the turn's session and conversation key rather than to the incident's thread (`kanban_event_routing._conversation_route`), so the bridge sends that address with the `apply` (`card_chat_id`, `card_thread_id`, nullable columns of `incident_applies` added in place), and the card is matched on either the thread or that address. A row without them, which every hook-written row is, matches the thread alone. A conversation on its own session pod (the a2a-worker) has no session-kv to write to, so an `apply` there is not recorded and its fix does not hold. When one is open, the event is written with `duplicate_of` set to that incident and `pull_request` set to its URL, claims no allowance, starts no turn, and is answered `folded`; on an install with a chat platform, the incident's thread is told once per window that the workload is still failing and the fix is waiting (`_remind_fix_pull_request`, rate-limited through `fix_pr_reminded_at` in the incident's `session_metadata`). A merged pull request whose workload breaks again, a closed one, or none, admits the event as a new incident. The lookup is made outside `_WORKLOAD_FOLD_LOCK` and only when no fold applies, and it fails open: an unreadable board or a forge that does not answer within `FIX_PR_LOOKUP_TIMEOUT_S` (8 s for the whole search) announces the event as before. The ledger read uses the partial index `idx_intercepted_events_workload_incident` on `workload_key`, which holds only the rows that can answer (`workload_key != '' AND duplicate_of IS NULL AND session_id != '' AND (notified != 0 OR delivery_error != '')`, `WORKLOAD_INCIDENT_INDEX_TERM`; the admission term is there for the same reason as in the anchor index, since a refused sighting is written with the inject's session and would otherwise sit in this index too), and the folded-reason test is a correlated `EXISTS` on `idx_intercepted_events_duplicate_reason` (`(duplicate_of, reason) WHERE duplicate_of > 0`), so a hit stops at the first index row and a miss walks none of the refused or folded rows the workload wrote. The forge calls go through `_FixPullRequestLookupPool`: `FIX_PR_LOOKUP_WORKERS` (4) daemon threads on a queue of at most `FIX_PR_LOOKUP_QUEUE_MAX` waiting lookups, with each pull request's state reused for `FIX_PR_STATE_CACHE_TTL_S` (60 s) and callers that arrive while a read is in flight waiting on that read. A caller waits only its own share of the search budget, and the worker's forge call is bounded by the same `FIX_PR_LOOKUP_TIMEOUT_S` (passed to `forge.call`, which shortens the sandbox hop and skips the retry once the budget is spent), so a forge that hangs holds a worker for 8 s rather than for the hop's 90 s; a read that outlives its caller still lands in the cache. Only a state the forge gave is cached, and a full queue answers "unknown", so a forge outage announces events rather than holding them. `workload_key` is what `_incident_branch_workload` reads, and unlike `fold_key` nothing clears it, so the search reaches back past a restart.

A [`controller-stall` inject](#the-third-producer-controller-stall) claims no allowance at all: the stall watch caps itself at three alerts a tick, and that cap is its only bound. Neither does a drift backlog record that is digested (`POST /v1/drift-backlog`): it starts no turn and is counted in one digest (a chat message, which leaves out rows inside a Helm upgrade and `crd` rows written before or during their principal's upgrade, or one unassigned board card on an install with no chat platform enabled). A record that is carded instead — a late `kubectl` write, a late or `crd` row of a principal with fewer than three in the digest, or a live `release` write to kube-agents' own objects with no Helm upgrade under way — bills `GitOpsDrift` as a live record does. Such a `release` write that the ceiling refuses stays in the digest, which names it on a `Review:` line. A refused minority row stays in the digest; a refused late `kubectl` write is suppressed as a live record is.

| Bucket        | Env var                          | Default |
| ------------- | -------------------------------- | ------- |
| `Critical`    | `ALERT_DAILY_LIMIT_CRITICAL`     | `10`    |
| `Warning`     | `ALERT_DAILY_LIMIT_WARNING`      | `5`     |
| `Info`        | `ALERT_DAILY_LIMIT_INFO`         | `5`     |
| `GitOpsDrift` | `ALERT_DAILY_LIMIT_DRIFT`        | `20`    |
| `CCCStockout` | `ALERT_DAILY_LIMIT_CCC_STOCKOUT` | `5`     |

Three of the five are severities and two are not; `GitOpsDrift` is what drift records bill and
`CCCStockout` is what `ccc-stockout` ComputeClass stockout gate alerts bill, whatever they display
as.

The `GitOpsDrift` default of 20 is a judgment, not a measurement. One apply spends one inject for
each object, because the detector does not combine live records (late ones, and an upgrade's writes to
kube-agents' own objects, are digested and bill nothing; see the drift bullets below). `install.sh` and `upgrade.sh` enable the
detector by default, so this value applies to the installs that these scripts manage. Only changes by
people alert, so 20 covers a few hand applies a day. A record that the detector cannot join to a live
object still sends a card with less detail, unless its cluster is outside the install's scope. That
card spends the same budget. Each admitted record starts a triage turn. The detector also reads the
audit logs of each scoped project, so a wider scope sends more records. These are the reasons not to
go higher.

`Info` events do arrive — nothing on the path from the kubelet to `inject_message` filters on `Event.Type`, and `BackOff` is on the watcher's default reason list emitted as `type: Normal` for image-pull back-off — but none of them ever bills this bucket, because the [severity gate](#severity-gate) drops every `Info` event before the claim. The `Info` row is kept regardless: deleting it would turn the entry into a `.get(severity, 0)` miss, and `_claim_alert_quota` treats that miss exactly as it treats a limit of `0` — allowed through, uncapped. Narrowing that gate afterwards would therefore send an unbounded `Info` stream to chat rather than restore a ceiling. Setting a limit to `0` turns that severity's cap off entirely, by the same branch.

The first four (`Critical`, `Warning`, `Info`, and `GitOpsDrift`) are tunable without rebuilding the image. Set them at install time: the `ALERT_DAILY_LIMIT_*` keys in `install.env`, the chart value `platformAgent.deployment.alertDailyLimits`, or the Terraform variable `alert_daily_limits`. Each route renders the keys that are set into the CR's `spec.deployment.env`. The [site's chatops page](https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling) gives the routes and a sizing method. They reach the container because they are on the sandbox env allowlist in `safeSandboxEnvOverrides` (`k8s-operator/internal/controller/platformagent_manifests.go`) — `spec.deployment.env` is filtered, so an arbitrary variable set there is dropped, and a ceiling left off that allowlist is an override that renders, validates and silently does nothing. `ALERT_DAILY_LIMIT_CCC_STOCKOUT` is currently read from the container environment only (not yet on `safeSandboxEnvOverrides` or the install-time surfaces), so operator-managed installs keep the default of `5` until that wiring is added.

An entry on the CR itself also works:

```yaml
spec:
  deployment:
    env:
      - name: ALERT_DAILY_LIMIT_CRITICAL
        value: "25"
      - name: ALERT_DAILY_LIMIT_WARNING
        value: "0" # uncapped
```

On an install that the installer, the chart or Terraform manages, do not edit the CR. Each apply that changes the env list that the chart renders replaces the full list on the CR, and entries added by hand are lost. The [site's chatops page](https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling) tells when this occurs. Use the install-time route for a ceiling, and `platformAgent.deployment.env` for another name.

Behaviour worth knowing before relying on it:

- **Suppression is silent.** Nothing is posted to say the ceiling was reached — announcing it would spend a message to say no more messages are coming. The consequence is that once the cap bites, a quiet channel no longer distinguishes "nothing is wrong" from "the budget is spent", so the accounting lives outside chat: every suppressed alert is counted in `alert_quota`, logged at `WARNING` with the workload it dropped, and readable from `GET /v1/alert-quota`.
- **The counter is fleet-wide,** not per cluster. One collapsing cluster can therefore exhaust the day's budget for every other cluster.
- **It fails open.** If the quota table cannot be read or written, the alert goes through. A ceiling is a comfort feature and must never be the reason an incident is withheld.
- **The suppressed alert is still acknowledged** to the producer with `200 {"status": "suppressed"}`, rather than an error code. A 4xx or 5xx would land in `k8s_event_watcher_inject_errors_total`, which exists to say the daemon is broken; refusing an alert over a configured ceiling is it working. The watcher reads the body, drops its dedup entry and re-offers the workload on its next sighting — deliberately, because the entry's window is 24h and this ceiling resets at 00:00 UTC, so keeping it would mute the workload long after the reason for it expired. The price is a session row per re-offer until the day rolls over. **The drift detector cannot do any of that**, and the asymmetry matters: an audit entry is delivered once, and its `insertId` is marked seen before the reply is read, so a refused drift record is not re-offered on any later sighting. It is lost from chat for the day. The ledger row is the only place it survives, and nothing reports it — the recap below is the event watcher's and excludes drift rows. A `suppressed` reply therefore means "try again later" to one producer and "this change was never escalated" to the other.
- **The budget survives restarts,** because it is on the `system-metadata` PVC rather than in memory. A crash-looping session server would otherwise hand out a fresh day's quota on every restart, which is precisely the condition the cap exists for.
- **The day boundary is UTC midnight,** not the operator's local midnight.
- **The severity gate runs first, and only alerts that survive it are billed.** A budget is a count of alerts sent, so an event that was never going to be posted must not spend one. Claiming first would bill the `Info` bucket for every suppressed image-pull `BackOff` and leave `GET /v1/alert-quota` reporting a day's worth of alerts nobody received. It cannot starve a real alert of its budget — anything graded `Warning` or `Critical` draws on a different bucket from the `Info` churn — so this ordering is bookkeeping, not a safety property.

### The second producer: `gitops-drift`

Everything above describes the k8s-event-watcher, which was the only thing posting to
`/sessions/{id}/inject` until the drift detector
([`k8s-operator/cmd/drift-detector/`](../../../k8s-operator/cmd/drift-detector/README.md)) started
sending a second kind. The route dispatches on the payload's `kind`: `gitops-drift` takes its own
branch, as `controller-stall` does ([the third producer](#the-third-producer-controller-stall)), and
everything else is an event and behaves exactly as described above. Nothing about the
event path changed.

What the drift branch does differently:

- **It skips the severity classifier and the gate.** There is no `Event.Type` to grade and no
  informational tier to hold back — the detector's own classifier already dropped everything it
  judged to be automation rather than a person, upstream of this route. Every record that arrives
  here is graded `Warning`.
- **It bills a bucket of its own,** `GitOpsDrift`, rather than the `Warning` one it is recorded as.
  [The ceiling section](#daily-alert-ceiling) has the reasoning and what the split costs. The
  `Warning` label reaches no reader: it is the `severity` column of the ledger row and a field of
  the suppressed response, and the chat line names no severity at all.
- **Its `suppressed` is terminal,** for the reason the bullet above gives.
- **Late records skip this route.** A record the detector marks as backlog (it queued while no detector was
  pulling, or waited over 30 minutes) goes to `POST /v1/drift-backlog` instead, with no session. The
  route writes a ledger row with `backlog = 1` and the record's `principal`, spends no quota and
  starts no turn. A worker thread posts one digest per burst, after 60 seconds with no new backlog
  row or 10 minutes after the oldest, and marks the rows `2` (posted) or `3` (filed as one board card,
  on an install with no chat platform enabled: unassigned and blocked, so no agent turn files or
  reads it, and it stays in view until a person acts). The late
  rows of a principal with fewer than three rows in the digest are not digested: each gets a session, a quota
  claim and a card, as a live record does, rebuilt from the payload the row stores, and is marked
  `4`. A row the ceiling refuses stays in the digest. A row without a usable stored payload is
  carded from its own columns (summary and cluster). The detector also sends here a live write to
  kube-agents' own objects, with `own_release` on the payload: `crd` for one of the product's
  CRDs, which follows the rule of three, and `release` for the rest. A live `release` row is
  digested only when its change was made inside a Helm upgrade of its own principal: from a row
  carrying `own_release_revision` (the create of Helm's release record Secret) to the first later
  row carrying `own_release_revision_end` for that revision (Helm's update of it when the upgrade
  ends; Helm updates it again when the next upgrade supersedes it, and that one is not the end),
  by each payload's `timestamp`, or for 15 minutes when no end has been seen. The two rows are
  read from the same digest or from the ledger, and the board card names that upgrade. Outside one,
  each live `release` row is carded whatever the count, and a late one follows the rule of three.
  A chat digest leaves out the rows digested inside an upgrade and the `crd` rows whose principal
  has an upgrade, read the same way, that started at most 15 minutes after the CRD was written and
  had not ended when it was
  (`DRIFT_BACKLOG_CHAT_QUIET_CAUSES`), and posts nothing when no other row is left; every claimed
  row is still marked `2`. A `crd` row with no such upgrade is posted. The board card keeps every row.
  A payload over the stored size is stored without its `owners`, and one still over it keeps only
  the keys this decision reads. The post holds a lease row in `drift_backlog_lease` but no
  database lock. The daemon advertises the route as `drift-backlog` in `features` on `/healthz`,
  and that it reads the `own_release` marks as `drift-own-release`; the detector marks nothing
  for a daemon without the second. The detector's README has the rule that marks a record late
  and what it costs.
- **It defangs the fields it renders.** The record describes a change someone made, and several of
  the fields describing it are chosen by that person: `fieldManager` is a free query parameter and
  `callerSuppliedUserAgent` is whatever the client declared. Both are rendered inside a block the
  front door is told to copy verbatim, so a backtick in either would close the span it sits in and
  the rest of the value would read as instruction text. The drift renderers substitute the
  characters that end a span or start a line of their own, replace the chat-template control tokens
  `_CONTROL_TOKEN_RE` matches, and truncate, so a field stuffed with instructions cannot
  outweigh the prompt around it. Replacement is with U+FFFD rather than deletion, because the card
  is evidence and a reader should see that the value was altered. The event prompts defang their
  fields too, with a helper of their own ([Triage Routing](#triage-routing)).
- **It writes its own chat line and its own kanban card,** through a second query builder
  (`_drift_agent_query`) and a second body (`_drift_task_body`). The question is different: an event
  says Kubernetes is unhappy and asks for a root cause; a drift record says someone changed a live
  object outside git and asks whether the declared or the live state should win. The card is
  addressed to the agent for the cluster _the change was made on_, which after the detector's
  multi-cluster fan-in is not necessarily the cluster the detector runs in.
- **Its ledger rows carry `reason = 'OutOfBandChange'`,** which is what keeps them out of the event
  watcher's daily recap.

The detector reaches this server the same way the watcher does — over loopback, with the
`SESSION_KV_API_KEY` bearer token — which means it has to run inside this Pod's network namespace.
The agent images carry the detector and the credential proxy's entrypoint starts it, so the inject
has an in-cluster producer — on an install that has set `spec.harness.driftDetector.enabled` and
applied the `drift-pubsub` Terraform module. Without the field the detector does not start; without
the module it starts and retries a pull that cannot succeed. Either way the flag exists and the
route accepts it, and nothing produces one. `terraform/examples/full-install` takes the two as
separate variables and refuses an apply that sets `enable_drift_detector` without
`enable_drift_pubsub`; the installer front doors write both from one `ENABLE_DRIFT_DETECTOR` key.

#### Asking whether the dispatch is there

`GET /healthz` answers `inject_kinds`, the list of kinds the dispatch above understands, and the
detector probes it at startup and refuses to run if `gitops-drift` is not on it. It also answers
`features`; the detector uses `POST /v1/drift-backlog` only when `drift-backlog` is on it.

The dispatch is an equality test on `kind`, and a daemon predating it cannot say so: the drift
payload falls into the event path, where the defaults render it as a `Warning` Pod alert named
`default/` for reason `Unknown`. That bills the watcher's bucket rather than `GitOpsDrift`, writes a
ledger row the daily recap counts as a watcher event, and still answers `200`, so the producer
records it delivered and never retries. Silent at both ends, and one `kubectl apply` over six
objects is six of them.

The skew is an ordinary deployment window rather than a hypothetical: this script is copied to the
shared PVC from the agent image while the Go producers ship in their own, so the two roll
independently. The event watcher negotiates the same class of problem in the other direction with
`X-Watcher-Features`, and the daemon answers in kind: its `injected` reply to an event lists what it
does with the session beyond posting the alert (`features`, today `followup`), and `/healthz` lists
the same under `features`, which the watcher's sweep reads again before each tick's
follow-ups; together they are how the watcher knows a `k8s-event-followup` will reach the thread
rather than open a second alert, whichever way the two images have rolled.

It is on the unauthenticated `/healthz` so the probe is a precondition of starting rather than
something a producer discovers only once it holds credentials, and the key's _absence_ is the
signal: an old daemon answers `{"status": "ok"}` and nothing else, so a producer that requires its
kind fails closed against one. A kind goes on the list only when the dispatch actually handles it:
`k8s-event` because the event path is a real answer for it rather than a fallback, and
`k8s-event-followup` because it has a branch of its own (below).

### The triage gate: `POST /v1/triage-gate`

A watcher that submits the triage task itself, under its own bus principal, asks this route
instead of `/sessions/{id}/inject`. The event watcher and the drift detector use it only when
`TRIAGE_SUBMIT` is `true` in their environment (the operator renders it with
`spec.harness.tuning.triage.watcherSubmit`) and `/healthz` lists `triage-gate` under `features`;
otherwise they keep the inject, whose answer and triage start are unchanged. So does `TRIAGE_SUBMIT`
without the bus settings beside it (`A2A_BUS_TOKEN_FILE`, `NATS_URL`, `NATS_CA_FILE`). The drift
detector gates live records only; its backlog records keep their own route. The event watcher reads
`/healthz` before each gate call. The drift detector reads it at start, and again if the route
answers `404` or `405`; it sends that record by the inject only when the fresh read no longer lists the gate.

The request is the inject body with `session_id` beside it, and `X-Watcher-Features` has to list
`submit-triage`. The bearer is the same `SESSION_KV_API_KEY`, so the route gives a caller nothing
the inject did not. It serves `k8s-event`, `gitops-drift` and `ccc-stockout` and answers `400` for
every other kind, and for a payload field its fingerprint or ledger row reads
(`TRIAGE_GATE_TEXT_FIELDS`) that is not a string (or for `ccc-stockout`, missing or over-length
required identity fields `project`, `location`, `cluster`, `entity_name` — each capped at 253
characters, `CCC_STOCKOUT_LABEL_MAX_CHARS`, matching Kubernetes DNS-1123 subdomains — or invalid
non-negative integers `pending_count`, `streak_minutes`, `failed_attempts`, each bounded to
`0..SQLITE_INT64_MAX`). `/healthz` advertises
support for `ccc-stockout` under `features` as `triage-gate-ccc-stockout`
(`TRIAGE_GATE_CCC_STOCKOUT_FEATURE`) while keeping `triage-gate` and `triage-gate-close` unchanged;
`ccc-stockout` is served only on `/v1/triage-gate` (refused with `400` on `/sessions/{id}/inject`)
and is not listed in `inject_kinds`.
A `session_id` here, and in the inject route's path, must be letters, digits, `.`, `_` or `-`,
start with a letter or digit (`INJECT_SESSION_ID_RE`), and be at most 200 characters
(`TRIAGE_GATE_SESSION_ID_MAX_CHARS`); any other id
is answered `400`.
It answers `413` for an event whose payload, as the row stores it, is over
`GATE_MESSAGE_MAX_BYTES` (1 MiB) of UTF-8, and `400` for a payload nested deeper than
`GATE_PAYLOAD_MAX_DEPTH` (64) objects and lists; the watchers send at most four.

It runs the inject path's gates in the same order and writes the same ledger row. Then it posts the
alert of an admitted event, and starts no triage. A `200` is a decision: `decision` (`allow`,
`folded`, `filtered` or `suppressed`), `reason`, `duplicate_of`, `pull_request`, `ledger_row_id`
and `session_id`. An `allow` adds `alert`, with its `status`, `gateway_held` and `thread_id`, and on a
gateway-held `posted` alert on Slack, Google Chat or a Teams channel its `platform` and `chat_id`. The
answer carries nothing the task is built from: no prompt, profile, parameters or key.

The alert's `status`:

- `posted`: the alert reached a thread. `gateway_held` is true when the gateway's chat route posted
  it. On Slack, Google Chat and Teams the gateway also records the thread, so the watcher may
  deliver the result there. The alert then also carries `platform` and `chat_id`, the chat the
  gateway named for that thread and keeps on its record, so a delivery into the thread names all
  three. A Teams thread is the channel id with `;messageid=` and the root post's id. Both are left
  out together on any other platform, on a Teams group or personal chat home (no threads), when the gateway named no chat (an older gateway), and
  whenever `gateway_held` is false.
- `queued`: the alert goes to a platform the gateway does not route. `hermes send` there can take
  minutes, so the post runs after the answer, as the inject path's does. A post that later fails is
  this store's to log.
- `sent_without_thread`, `kept_for_digest`, `failed` and `headless`: as the inject path records
  them. None of these, nor `queued`, has a thread.

A routed send is bounded by what is left of an 8-second budget, under the watcher's 10, and isn't
retried. A send with no answer reads as `sent_without_thread`, since it may have landed. A send
that finds the gateway's route not there (a gateway rollout) posted nothing: that platform is left
untried, and when no other platform takes the alert it is `queued`, and the post after the answer
waits the route out as the inject path's does. When the
gates before it leave too little of the budget, the post is queued instead. A gate that fails
answers `503` with `{"detail": {"reason": "failed"}}` and releases the row's fold anchor, so the
watcher's retry is gated again rather than folded.

The gate writes an admitted row already allowed: its route, state and pending record go in the
row's own insert, so no row is left with a fold anchor and no gate state. A retry of the same event
then gets one of two answers:

- while that call is still posting: `503` with `{"detail": {"reason": "deciding"}}` and a
  `Retry-After`. It is not a failure, and the watcher asks again on its next sweep.
- once it has answered: the stored answer again, with the same row and session and no second
  alert.

The match is on the event's workload as the fold names it, or the object's own name, with its
cluster, namespace, kind and severity. For drift it is the `insert_id`. For `ccc-stockout` it is
`(project, location, cluster, entity_name)`, which is also its fold key (`object_kind = ComputeClass`,
empty `namespace`, `reason = CCCStockout`, billed against its own `CCCStockout` daily bucket of 5
rather than Pod `Warning` or `GitOpsDrift`, and never routed through the Pod/namespace severity or
open-fix-PR paths). Caller-supplied `ccc-stockout` display text fields (`project`, `location`, `cluster`,
`entity_name`, `context`) are scrubbed with the same control-character, prompt-token,
Markdown-delimiter and bare-broadcast rules as `/closed` (`context` bounded to 200 characters),
while `idempotency_token` is scrubbed via `_ccc_stockout_clean_token` (Unicode category C and
whitespace collapse only, keeping `_` intact in `object_uid`; omitted tokens fall back to the fold
key).

On an `allow` the watcher builds the task from the event it observed: a prompt of the event's own
facts, the `triage` profile, the event's project, cluster and location as parameters, and the key
`<source>/<kind>/<session_id>` under the answer's session, so a replayed allow is the same run. The
result goes into the alert's thread when the answer names the thread's platform and chat as well
as its `thread_id`, and the gateway holds it, or stays local on a headless install. With neither
(a Teams group or personal chat home, an older gateway, an alert the gateway didn't post) the watcher submits nothing and hands
the row back with `/legacy`: the gateway posts an event trigger's run only into a thread
(`deliversRunReport` in `a2a/gateway/scheduled_reports.go`), so a chat delivery would be a run
whose result nobody sees. It submits on the gateway's trigger ingress, making up to three tries
under the same key when the gateway refuses `unavailable` or doesn't reply. A refusal is never
resent as chat.

The watcher then reports one of three things:

- `POST /v1/triage-gate/{row}/started` with its `task_id`, once the task is submitted;
- `POST /v1/triage-gate/{row}/legacy`, which starts this store's own triage for `k8s-event` and
  `gitops-drift` rows without posting the alert again (it answers `409` and leaves the row untouched
  for `ccc-stockout`, which has no legacy triage fallback — use `/closed` instead). On a row answered `queued` whose post is still running, it marks the
  row handed back (`"handed_back": true` in its `gate_record`, kept afterwards) and answers at once.
  The row stays `gate-allowed`, but no claim, replay or expiry takes it. Its start follows when the
  post ends, with its thread, as `/inject`'s start follows its post; a post that fails still starts
  it. The expiry sweep starts a waiting row whose post is no longer running: one a restart left, or
  one whose post has run longer than every send its walk can make (each attempt killed at its
  timeout, after the route retries, plus one sweep). A release without the flag reads the row as
  `gate-allowed`, so its expiry starts it. A second `/legacy` or a `/started` on a handed-back row
  answers `409`.
- `POST /v1/triage-gate/{row}/closed` with a `reason`, when its run could not start and this
  store's own triage is not the fallback either. Nothing calls it yet. A watcher sends it only when
  `/healthz` lists `triage-gate-close` under `features`: an older store has no such route and
  answers `404` with `Not Found` rather than a ledger row in its detail. The close starts nothing,
  gives none of the day's quota back (the alert was posted), and writes `triage_state = aborted`
  with the reason under `"closed"` in the row's `gate_record`, so the feed reads it as
  `triage_aborted` (or `undelivered` when the alert's own delivery failed or is unconfirmed) and no
  claim, replay or expiry takes it, an older release's included. It also releases the row's fold
  anchor, as every row whose triage never started does, so the workload's next event is gated again
  rather than folded. It leaves one note in the alert's own thread:
  `"⚠️ **Investigation did not start for this alert.** <reason sentence> Reply here to ask the agent
to look into it now."` (for `gitops-drift`, `"Ask about it here to have it reviewed now."`), adding a
  trailing period only when the reason does not already end in `.`, `!`, `?`, or `…`. The store
  uses that row's own alert destination (`chat_id` included, checked with
  `chat_notify.names_thread`) and never falls back to session-level routing. An alert with no
  thread of its own (a headless install, a post that named none, a failed or `kept_for_digest`
  alert, a Teams personal or group chat home, a Slack post whose channel id is empty, or a queued
  post that failed or never recorded a thread) gets no note anywhere else: the reason stays in the
  row's `gate_record` (`"closed"`) and the server log (it is not exposed via
  `GET /v1/intercepted-events`). On a queued row whose post is still registered, the post records
  its destination under `"posted_alert"` and leaves the note when it ends; a close arriving after
  the post ends reads `"posted_alert"` from `gate_record`. The reason is what a reader sees, so a
  watcher writes a plain sentence with no ids. The store replaces every Unicode category C character
  (controls, format, surrogate, private use, unassigned) with a space, neutralises the tokens a
  report label has neutralised to a fixed point while stripping `<`, `>`, backtick, `*`, `_`, `~`,
  `[` and `]` (so split tokens cannot re-form and mention, fence, link and emphasis markers are
  removed), strips `@` from bare `@here`, `@channel` and `@everyone` broadcast words using ASCII
  word boundaries matching the gateway's mention check, collapses spaces, and cuts the result to
  200 characters (`TRIAGE_GATE_CLOSE_REASON_MAX_CHARS`), ending in `…` when cut and re-stripping
  `@` if the cut exposes a bare broadcast word. A reason with nothing left is answered `400`. The
  close answers `200` again for a row already closed, keeping the first reason and sending no
  second note; a note a restart dropped before it was taken (`"close_noted"` still unset) is sent
  on retry or by the next expiry sweep (at-most-once: a crash after `"close_noted"` is taken does
  not resend). It answers `409` for a row started, handed to the store's own triage by `/legacy` or
  the expiry (whichever reaches the row first wins), handed back while its post runs, abandoned, or
  whose gate call never answered; a `/started` or `/legacy` on a closed row answers `409`.

Each answers `404` for an unknown row and `409` for a row not waiting to start (or for `/legacy` on
a `ccc-stockout` row). A row none of them reaches within 15 minutes is handled by the store's one
expiry sweep, which looks every 30 seconds and reads the ledger, so rows a restart left are handled
too: `k8s-event` and `gitops-drift` rows are handed to this store's own start (posting the alert
first when the call that allowed the row died before answering), while `ccc-stockout` rows are
aborted without starting legacy triage (`triage_state = aborted`, `fold_key = ''`, quota kept spent,
and at most one thread note using the same safe target resolution as `/closed` if the alert has a
thread of its own). A `ccc-stockout` row whose gate call died before answering (or whose queued post
never finished before a restart) stays silent, records `notified = 0` and
`delivery_error = 'gate-expired-before-post'` so the daily recap does not count an unposted alert as
delivered, and requires the sender to offer the alert again. The ledger keeps the route in
`triage_route`, the task in `triage_task_id`, and what a retry matches on in `gate_fingerprint`.

### The third producer: `controller-stall`

`stall_watch.py`, the `stall-watch` cron script, sends `kind: controller-stall` for a namespace whose
controllers stopped making progress
([design](../../../docs/designs/stall-watch-inject.md)). It probes `/healthz` before every inject
and sends nothing to a daemon that does not list the kind. Its branch differs from the event path in
these ways:

- **It skips the severity classifier and the gate.** Every stall row is graded `Warning`; there is
  no `Event.Type` to grade.
- **It claims no alert quota.** The watch caps itself at three alerts a tick, and that is the only
  bound.
- **It refuses a malformed record** with `400` before anything is posted: a record with no
  namespace, no cluster or no objects. The event path defaults those fields; this branch's only
  producer always sends them.
- **It writes its own chat line and its own card:** `_inject_stall` writes the alert, and
  `_stall_agent_query` and `_stall_task_body` the card. The query names the Cluster Agent profile the watch resolved instead of
  leaving the Planning Agent to find it, and the body sends that agent to `gke-stall-detection` and
  asks for the scan's `stalled resources:` line in the report. Object names go through the drift
  path's defang; heuristics and durations are rendered only from the values `stall_report.py`
  emits.
- **Its ledger rows carry `reason = 'ControllerStall'`,** which keeps them out of the event
  watcher's daily recap.

The watch files no card itself and finds the one the Planning Agent filed by `tasks.session_id`, so it
can comment on it when new objects stall and complete it when the stall clears.

### The watcher's second record: `k8s-event-followup`

The event watcher sends `kind: k8s-event-followup` on an alert's own session once the object has
emitted no new event for the watcher's quiet period (`WATCHER_QUIET_AFTER`, 15m), and only to a
daemon whose `injected` answer to the alert listed `followup` under `features`. `_inject_followup`
reads the session's routing, posts one line into the alert's thread ("Quiet since HH:MM UTC …") and
leaves the same line as a comment on the card the session filed, found by `tasks.session_id` as the
stall watch finds its card. It writes no ledger row, claims no quota and starts no turn: nothing new
happened, something stopped happening. The line says what it is, silence and not a confirmed recovery,
since the watcher reads events and, of the object, only a Pod's owner, never its state. A session with
a card but no thread, every session on an install
without a chat surface, gets the line on its card alone, written before the answer; while the card is still to come (triage queued or running), or the board will not answer, the answer is a 503 the watcher retries each sweep, for an hour from the daemon's first attempt (`FOLLOWUP_CARD_WAIT_SECONDS`); past that, and for a session with
neither, it is answered `unrouted`. It is a reply rather than an edit of the alert: the alert's update key names whatever message last
took it, the triage report once that landed, so a keyed send here would overwrite it.

An alert whose investigation never starts gets the same thread's line from `_triage_watchdog`,
armed by `trigger_agent_troubleshooter` as soon as the alert is routed to its thread and before the
gateway is contacted (`TRIAGE_WATCHDOG_SECONDS`, 3600, read like the ceilings so a bad value falls
back): if an hour on the session has filed no card and no report has been stored for the thread, it
says so there, stating those two facts and no cause. A board it cannot read is unknown and keeps it
quiet. An in-process timer, so a daemon restart inside the hour drops it for the alerts before it.

Before that hour elapses — and on headless / Web Console installs where no chat thread exists —
`_attempt_triage_start` also arms `_schedule_unfiled_triage_check` (`UNFILED_TRIAGE_RETRY_SECONDS`,
default 300; `UNFILED_TRIAGE_MAX_RETRIES`, default 2) whenever a turn ends `START_OK` or
`START_UNKNOWN`. If the kanban board answers cleanly with no card for the session (and no chat
report is stored), `_check_unfiled_triage` re-queues the turn on `_triage_start_pool` up to the
retry limit, covering dropped turns and turn-1 malformed tool calls. Once retries are exhausted
with no card filed, it marks the triage `aborted`, releases the fold anchor, and drops any
triage PR reservation.

---

## End-to-End Workflow

The diagram below details the lifecycles of alert ingestion, session routing, and interactive GitOps fixes:

> **What joins Phase 1 to Phase 3 is the `incidents` row**, and the kanban notifier writes it in the
> same step that posts the report — the only point where the substituted chat address and the card's
> result are both in hand. Without it `_lookup` finds nothing, the reply passes through unrewritten, and
> the front door gets a bare `apply`; that was `main` between #738, which replaced the egress call that
> used to write the row, and #802, which put the write on the delivery path.

```mermaid
sequenceDiagram
    autonumber
    participant K8s as GKE Target Cluster
    participant Watcher as k8s-event-watcher
    participant Proxy as session_kv_server (Port 8699)
    participant Gateway as Hermes Gateway (Port 8642)
    participant Front as Planning Agent (default profile)
    participant Agent as Cluster Agent for the event's cluster
    participant Fixer as Platform Agent (holds the GitOps write path)
    participant Notifier as Kanban notifier
    participant Chat as Google Chat / Slack
    participant Plugin as incident_context Plugin

    Note over K8s, Watcher: Phase 1: Alert Detection & Initialization
    K8s->>Watcher: Pod Eviction Warning (PDB Violation)
    Watcher->>Proxy: POST /sessions (Creates session ID: k8s-evt-abc123)
    Proxy-->>Watcher: Returns sessionID: k8s-evt-abc123
    Watcher->>Proxy: POST /sessions/k8s-evt-abc123/inject (Payload: Event details)
    Proxy->>Proxy: Spend one of today's alerts for this severity (silently drops if the ceiling is reached)
    Note over Proxy: Record the event in db (intercepted_events table, notified = 1)
    Proxy->>Chat: Post the alert (no diagnosis yet)
    Proxy->>Proxy: Record the alert's platform/chat_id/thread_id under k8s-evt-abc123
    Proxy->>Gateway: POST /api/sessions (session k8s-evt-abc123; lands on the default profile)
    Proxy->>Gateway: POST /api/sessions/k8s-evt-abc123/chat (Route this triage)
    Gateway->>Front: Wake up the front door
    Front->>Agent: kanban_create(assignee=cluster-proj-x-loc, body=the brief, verbatim)
    opt INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true
        Front->>Fixer: kanban_create(assignee=platform, parents=[triage_card_id], body=PR brief, verbatim)
    end
    Note over Front, Agent: The card is subscribed to the alert's thread, not to the api_server origin
    Agent->>Agent: Diagnose (read-only), write the report
    Agent->>Agent: kanban_complete(result=the full report)
    Notifier->>Chat: Post the card's result under the alert's thread
    Notifier->>Proxy: POST /v1/incidents (key the report to that thread, so a reply can be resolved against it)

    Note over K8s, Proxy: Phase 1b: Informational Events Stop Here
    K8s->>Watcher: Normal-type event with a watched Reason (e.g. image-pull BackOff)
    Watcher->>Proxy: POST /sessions/k8s-evt-def456/inject (Payload: Event details)
    Note over Proxy: Record with notified = 0, return {"status": "filtered"}
    Note over Proxy, Chat: No alert, no triage session — counted in the daily recap
    Note over Watcher: Keeps its dedup entry: "filtered" is a policy grade, not a ceiling

    Note over K8s, Watcher: Phase 2: Event Deduplication
    K8s->>Watcher: (Duplicate Warning Event occurs)
    Watcher->>Watcher: Detects active session cache for key
    Watcher->>Proxy: POST /sessions/k8s-evt-abc123/inject (Payload: count=5)
    Proxy->>Chat: Post threaded repeat warning message

    Note over Fixer, Chat: Phase 3: Reporting & Human-in-the-Loop Resolution
    Chat->>Plugin: User replies: "apply" (recommended) or "apply Option B" (Hook: pre_gateway_dispatch)
    Plugin->>Proxy: GET /v1/incidents/by-thread
    Proxy-->>Plugin: Return triage report content
    Plugin->>Proxy: POST /v1/incidents/apply (an apply under a report on INCIDENT_APPLY_SOURCES only, for the recurrence hold)
    Note over Plugin: Rewrite message text to prepend triage report context
    Plugin->>Gateway: Dispatch the rewritten message
    Gateway->>Front: Ordinary chat ingress, so it lands on the front door
    Front->>Fixer: Delegate the apply — the Cluster Agent that wrote the report cannot open a PR
    Fixer->>Fixer: Create branch, edit git manifests, open GitOps PR
    Fixer->>Chat: Post threaded reply "Created PR #334"
```

---

## Database Schemas & Storage

Session and incident data are stored in a local SQLite database inside the Platform Gateway pod:

```text
/var/lib/kube-agents/session/session_kv.db
```

### Table Schemas

#### `session_metadata`

Stores the mapping between the troubleshooter session and the platform chat thread:

```sql
CREATE TABLE session_metadata(
  session_id TEXT PRIMARY KEY,
  metadata TEXT NOT NULL,         -- JSON object storing platform, chat_id, thread_id, origin, origin_platform, and timestamps
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

`origin` and `origin_platform` record where the session's work started. The first writer wins:
the hermes-bridge (`PUT /v1/sessions/{id}/origin`, which answers 409 when the session already has
one), this server for a watcher session on its first inject (`drift` or `event`), or the
`session_store` plugin, which writes `chat` and the platform for a session on a chat platform. A
session with no `origin` resolves as `other`. `GET /v1/sessions/{id}/origin` follows compression
parents, so a rotated session id keeps its parent's origin.

#### `session_eval_runs`

```sql
CREATE TABLE session_eval_runs(     -- PUT/GET /v1/sessions/{id}/eval-run
  session_id TEXT PRIMARY KEY,
  eval_run TEXT NOT NULL,           -- <run>/<case>/<rep>
  recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
);
```

The eval run, case and repetition an API turn's session belongs to, as the harness sent it in
`X-Kube-Agents-Eval-Run`. The API server writes it only while the install has
`KUBEAGENTS_EVAL_RUN_TAGS` on (`deploy/docker/patches/eval_run_tag.py`). The first write wins:
`PUT` answers the tag the session keeps. `GET` follows compression parents, as the origin route
does, and answers 404 when the session has none. The table is created on the first write and
`session_metadata` is not touched. The tag of each card is in `kanban.db`, in the side table
`kanban_task_eval_runs` beside `kanban_task_origins`.

#### Work-origin tables

Three tables hold the origin of work that is not a session. `cleanup_old_records` leaves the first
two: they are durable, not idle-session state.

```sql
CREATE TABLE cron_job_origins(      -- PUT/GET /v1/cron/jobs/{id}/origin
  job_id TEXT PRIMARY KEY,
  origin TEXT,
  origin_platform TEXT,
  recorded_at TEXT
);
CREATE TABLE proposals_opened(      -- POST /v1/proposals/opened, GET /v1/proposals/opened/counts
  url TEXT PRIMARY KEY,
  origin TEXT,
  origin_platform TEXT,
  opened_at TEXT
);
CREATE TABLE kanban_stamp_tickets(  -- POST /v1/board/stamp-tickets, POST /v1/board/stamp-tickets/{ticket}/redeem
  ticket TEXT PRIMARY KEY,
  origin TEXT,
  origin_platform TEXT,
  issued_at REAL,
  redeemed_at REAL NULL
);
```

`cron_job_origins` is the origin a cron job was created or last changed under; the cronjob tool
upserts it on `create` and `update`. `proposals_opened` is the ledger of pull requests the broker
confirmed this install opened, one row per url, where the first record stands; the counts route
answers every origin, an origin with no row as zero. `kanban_stamp_tickets` holds one-time tickets
that stamp one new card's origin at insert; a ticket is spent once, and `cleanup_old_records`
removes it once it is older than `STAMP_TICKET_TTL_SECONDS` (300). The card's stamp itself is in
`kanban.db`, in the side table `kanban_task_origins`.

#### `post_merge_records`

```sql
CREATE TABLE post_merge_records(    -- POST /v1/post-merge/records
  url TEXT PRIMARY KEY,
  repo TEXT, number INTEGER, kind TEXT,
  finding_id TEXT, project TEXT, location TEXT, cluster TEXT, namespace TEXT, object TEXT,
  environment TEXT,
  origin TEXT, origin_platform TEXT, opened_at TEXT,
  task_id TEXT, thread_platform TEXT, thread_chat_id TEXT, thread_id TEXT,
  merged_at TEXT, merge_commit TEXT, closed_at TEXT, merge_checked_at TEXT,
  applied_at TEXT, sync_state TEXT, health_baseline TEXT, health_result TEXT, health_detail TEXT,
  health_at TEXT, health_checked_at TEXT,
  human_edited INTEGER, reverted_at TEXT, outcome TEXT, outcome_at TEXT,
  outcome_detail TEXT, reported_at TEXT, followup_state TEXT, followup_attempts INTEGER,
  followup_detail TEXT, changed_paths TEXT, risk_level TEXT, reason_codes TEXT,
  budget TEXT
);
```

One row per pull request the post-merge check follows, the first record of a url standing. The
`pr_opened` plugin writes it when it claims a proposal while the install's `KUBEAGENTS_POST_MERGE_CHECK`
switch is not `off`; with the switch off nothing is written. For a recipe fix whose record names the
finding it fixes (the fleet audit sets it for a one-workload `no-pdb` fix, with `budget` set to the
fix's `PodDisruptionBudget` name when parsed from the staged YAML), the server derives `kind`
from the finding id's first segment (the kinds in `scripts/fix_recipes/`, which the server and the
plugin both read) and ignores any kind the caller sends. For non-recipe proposals (`track_risk: true`),
the server stores `kind = 'risk:pending'` and `budget = ''` and ignores any opener-supplied classification or target
fields; `post_merge_check.py notice` classifies merged `risk:pending` rows through the credential
broker's `proposal-classify-risk` and populates `kind = 'risk:<PRIMARY_REASON_CODE>'`, `risk_level`,
`reason_codes`, and target coordinates (dropping non-trackable rows). That placeholder row is only for a
request that the `SESSION_KV_API_KEY` key admitted: a request that the record insert key admitted gets no
such row, and with no finding it gets `400`. `project` and `location` come from the Cluster Agent profile
whose `cluster_identity` names that cluster (all three parts must match for the audit's qualified
`<project>/<location>/<name>`), empty when none names it or the profiles that do disagree. The finding itself is
still the opener's word, so the check verifies the fix rather than trusting the row. `repo` is read
off the pull request url, and the thread is the one the opening card reports to: empty outside a
kanban worker, which includes the scheduled audits. `environment` is stored if a caller sends it,
and is `NULL` otherwise (the plugin does not send it). `post_merge_environment.py fill` fills it for a `verified_fixed` or
`still_broken` record: the cluster's resource labels, read with `gcloud` in the shell sandbox and
resolved by `automation_rules.cluster_environment`, or `""` when there is no such label. It runs under
the same switch, reads at most `READS_PER_TICK` clusters a run. A cluster
it cannot read is retried for a day after the outcome, then given `""`. The merge step is `post_merge_check.py notice`,
one run of which reads at most `READS_PER_TICK` (20) waiting records' pull requests, least recently
read first, and reads nothing while the switch is `off`. `POST_MERGE_READS_PER_TICK` in
`spec.deployment.env` (a whole number from 1 to 25, so a run of forge reads fits a five-minute tick) sets that cap for every step. A merge fills
`merged_at`, and `merge_commit` when the forge reports one. A close without a merge fills
`closed_at`; the record is still read for `CLOSED_GRACE` (a day) so a reopen clears it, and past
that it ends with no outcome. Every read stamps `merge_checked_at`. The apply and health steps are
`post_merge_check.py health`, under the same switch and per-run cap, least
recently read first by `health_checked_at`. A record whose cluster the install's declared scope leaves out, by the fleet audit's own rule
(`post_merge_scope.py`), or whose scope cannot be judged, is not read: `sync_state` says why
(`out of scope: ...` or `scope unknown: ...`), and it takes no place in the per-run cap. A scope
that cannot be read at all stops the run before any cluster is read, with a non-zero exit. For a merged record with a `merge_commit` and a cluster it
can name, it reads the Argo CD Applications, Flux Kustomizations and Config Sync RepoSyncs on that
cluster that deliver the repository into the record's namespace, and the git-sourced RootSyncs of the repository
whose `spec.git.dir` holds a file the pull request changed that names the record's workload, so a
RootSync delivering another file of the same pull request never counts (read from its diff only when a RootSync
or more than one namespace match could change the answer, and kept in `changed_paths` once read; a
path narrows the namespace matches and never empties them, and a diff it cannot read whole, or one with
no file naming the workload, is said as `the workload's files unknown` in `sync_state`), asking the broker
(`revision-contains`) whether a later applied commit contains the merge; with none, or when the broker cannot say, it looks for the
object the fix adds, by the `applied` probe its kind's `recipe.yaml` declares (`fix_recipes/probes.py`; for
`no-pdb`, `object_present`: a PodDisruptionBudget selecting the workload, matching `metadata.name == budget` when `budget` is recorded). The reading goes in
`sync_state`. A kind whose recipe declares `health: none` holds no health window: its record passes on the run after it is applied, and a workload is read only when the record names one, for the `object_present` match. Once applied it records `applied_at` and the Ready pods' restart counts
(`health_baseline`), with the counts of pods not Ready yet kept apart (`~`-prefixed keys) so a restart from
before the apply is never counted. Every later run reads the workload again: the first reading that is not healthy fails it at once, and it passes only after `HEALTH_SAMPLES` (2) healthy readings, each on its own run, with the last one past the window, which is `HEALTH_WINDOW` (5 minutes for `no-pdb`) and never under `HEALTHY_AFTER_SYNC` (60 seconds) after the apply. Healthy means the rollout is complete, every pod of the workload (other than one being deleted, or one that has ended in phase `Failed` or `Succeeded`, such as an evicted pod) is Ready, and no container, sidecars and init containers included, restarted past its baseline or was OOMKilled since the apply. A workload scaled to zero replicas is healthy with no pods. A rollout or scale still under way, or a pod that was not Ready at the apply and is still starting, is not settled rather than red: the run waits and the count starts again. A pod that was Ready at the apply, or has been seen Ready since (it then joins `health_baseline`), and is not Ready fails it, even while another pod is starting. The count is kept in `health_detail` while sampling; the result goes in `health_result`, the reason in `health_detail` and the time in `health_at`. A workload that is gone, an unreadable restart baseline or an unreadable apply time fails at once with the reason. Any other read failure is kept, resets the count and is retried. From `HEALTH_SETTLE_LIMIT` (30 minutes) past the window, a run whose own reading is not settled, or fails, fails it as not settled; a healthy reading still counts.

`post_merge_edited.py fill`, under the same switch and per-run cap,
fills `human_edited` for each merged record without one: `1` when anyone but the install, a person or
another automation such as a dependency bot, committed to the pull request or requested changes on it
(the pull-request sweep's rule, read through `proposal-commits` and `proposal-reviews`), `0` when
neither happened, and `NULL` when what was read shows neither but cannot be read in full. It asks again next run, until a day after the
check noticed the merge (`merge_checked_at`), so a merge noticed late is still asked.

The last step (`post_merge_outcome.py`) stores one outcome per merged record in `outcome`,
`outcome_at` and `outcome_detail`, written only over none, so it never changes; `outcome_detail`
starts with a fixed category (`apply`, `health`, `re-check`, `unreadable`, `out of scope`,
`scope unknown`).

- `verified_fixed`: the health window passed and the fleet audit's check (`recheck.py`, imported from
  the image's copy of the skill) no longer fires (recipe fixes). When `budget` is recorded,
  `post_merge_scope.sandbox_recheck` passes it as `recheck.Target.budget` so a `no-pdb` re-check
  requires that specific `PodDisruptionBudget` rather than any covering PDB; if another PDB covers
  the workload instead, `recheck.py` returns `unchecked` and the record ends as `applied_not_rechecked`.
- `verified_healthy`: the reconciler applied a `risk:` change and its health window passed (no recipe
  audit re-check applies).
- `still_broken`: the health window failed, including a workload whose own reading is still not
  settled `HEALTH_SETTLE_LIMIT` past the window, or the check still fires.
- `applied_not_rechecked`: applied, but the workload went away, its baseline could not be read or the
  read failed at the settle limit, the
  re-check could not judge, or the workload or the re-check could not be read for `CHECK_DEADLINE`
  (60 minutes) after the window; or the declared scope leaves the cluster out.
- `not_applied`: not live `APPLY_DEADLINE` (60 minutes for `no-pdb`) after the merge was noticed, the
  workload gone before the apply, no merge commit from the forge, or out of scope before the apply.

A deadline ends a record only on a reading taken after it, so a gap in the runs never ends one on a
stale reading. A record whose scope cannot be judged waits until both deadlines have passed. A pull
request closed without a merge never gets an outcome. At most the per-run cap of re-checks run each
time, and one that did not answer goes behind the rest. `post_merge_report.py` comments on the
outcome.

The `post-merge-check` cron job (every 5 minutes, `no_agent`) runs `post_merge_check.py` with no
arguments, every step in order: notice merges, fill `human_edited`, the apply and health steps, the
outcomes, fill `environment`, report, then the follow-ups and the revert watch. When the declared
scope cannot be read it notices merges, fills `human_edited` and reports outcomes already reached,
and reads no cluster. A run stops starting work once `RUN_BUDGET` (4 minutes) has passed, between
records in the apply and health step and the outcomes and before any later step, so it ends inside
its five-minute schedule. What it left waits for the next run, and the log says the run stopped early.
A clean run prints nothing and keeps its summary in
`logs/post_merge_check.log`. A run in which a record or step errored prints one line on stdout
naming them, which chat posts, and still exits 0: the scheduler's own line for a non-zero exit
would say the check did not run. A failure already reported in the last day does not do so again
(`post_merge_check_failures.json` in the agent home), and a locked database defers the record to the
next run without counting as one. The follow-ups below write `reverted_at`. `cleanup_old_records` leaves the table: each row
is a durable record of a fix pull request, not idle-session state.

The report step is `post_merge_check.py report` (`post_merge_report.py`), under the same switch. It takes each record with an `outcome` and no `reported_at`. At `silent` it
stamps every such record's `reported_at` and posts nothing, so turning `report` on later does not post old
outcomes. At `report` it reads at most `READS_PER_TICK` pull requests a run and comments once on each, from a fixed text per outcome (never
the outcome's detail, which can carry cluster output) ending in a hidden marker; it looks for the
marker first, so a restart between the comment and the stamp never posts twice. A pull request whose
comments do not fit in one read is not commented, and a comment the forge refuses is retried for a
day.

The follow-ups (`post_merge_followups.py`) act once on a `still_broken` or
`verified_fixed` record with an `environment`, within a day of the outcome. `still_broken` runs
`post_merge_stepdown.py` in the shell sandbox; `verified_fixed` reads `clean_merges.ready_in` here and
runs `post_merge_offer.py` only when it says ready. The script's answer goes in `followup_state` and
`followup_detail`. A `retry` is run again, `FOLLOWUP_ATTEMPTS` (5) times in all or until the outcome
is a day old, and then `followup_state` is `failed`. A `retry` whose answer carries
`code: FORGE_RATE_LIMITED` failed on rate-limit refusals alone: `followup_attempts` stays as it was
and the record is run again on the next run. An answer that also carries `retryAt` (epoch seconds) is
kept in `followup_detail` and the record is not run before that time; no refusal on this path carries
a time today. In one run such records are run after the others, and after one refusal the other
records of that repository wait for the next run. A step-down that ends `failed` comments once on
the fix, behind the step-down's marker, saying what did and did not open. A record with no `environment` yet
waits. `reverted_at` is stamped once the revert a step-down opened merges, watched for
eight days.

`GET /v1/post-merge/clean-merges` reads this table and answers the clean merges per repository, kind of
fix and environment, as a `counts` list; `?repo=<url>` narrows it to one repository. The rule and its
thresholds (`REVERT_WINDOW`, `CLEAN_MERGES_NEEDED`, `DAYS_NEEDED`) live in `clean_merges.py`. A table
that does not exist yet answers an empty list; a table missing a column the count needs, or a database
that cannot be read, answers `503`. The Decision Memory sweep (`github_scan_gate.py`'s
`sweep_memory_proposals`) also reads `post_merge_records` directly from Session KV's SQLite file
(`SESSION_KV_DB_PATH`) when evaluating post-merge soak outcomes for remediation pull requests, and
falls back to forge merge soak and diff inspection when no verified `post_merge_records` outcome exists.

#### `incidents`

Stores the triage report context for active incident threads:

```sql
CREATE TABLE incidents(
  chat_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  report TEXT NOT NULL,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (chat_id, thread_id)
);
```

#### `intercepted_events`

One row per event the watcher forwards, whether or not it was announced in chat, plus one per ComputeClass stockout alert the event watcher offers on `/v1/triage-gate` (`reason = 'CCCStockout'`, `occurrences = 1`), one per drift record the detector sends and one per stall alert the stall watch raises. Drift rows are told apart by `reason = 'OutOfBandChange'` and stall rows by `reason = 'ControllerStall'`, and the daily recap excludes both while keeping ComputeClass stockout rows (every number it prints is labelled as the watcher's). Everything below describes the watcher's rows. `notified` is what
lets the `eod-event-watcher-daily-report` cron job report suppressed informational events as a
number instead of losing them; the watcher's own dedup snapshot cannot substitute, because it is a
rolling window of _active_ incidents keyed by `(uid, reason)`, carries no namespace or workload
name, and resets each entry's `count` when its window rolls over.

`notified = 0` covers four unrelated outcomes and the recap must not conflate them. The [severity
gate](#severity-gate) holds back events Kubernetes itself graded informational, and those are the
recap's subject — reported as a count. An alert the [daily ceiling](#daily-alert-ceiling) dropped
carries the same flag but was graded `Critical` or `Warning` and was on its way to chat, so the
recap reads `severity` to tell the two apart. It does not report those: they are outside its scope,
and counting them as informational would inflate the one number it exists to publish. It does count
them privately, because a day that withheld alerts may not be reported as a clean one — the SOP's
"What this recap does not report" owns that contract.

The third is `delivery_error`, and it exists because `notified` is an _intent_ at the moment it is
written. The row goes in before the chat post is attempted: the send runs in a background task, so a
row written afterwards would be lost outright if the process died mid-flight. A send that then fails
comes back and clears the flag, recording why in `delivery_error` — without that correction the row
reads as delivered, and the recap prints its ✅ all-clear over a day an alert never reached anyone. A
send that hangs is killed after 600 seconds (`CHAT_SEND_TIMEOUT_SECONDS`), logging "did not
finish in 600s and was killed; treating it as sent, unconfirmed". That counts as sent, because the
post may have landed before the hang, and the row records it as unconfirmed, the same as a send
whose answer carried no message id.
It is a separate column rather than another `severity` reading because a ceiling drop and a failed
send prescribe opposite remedies: raise the ceiling, or fix the chat credentials. The recap keeps
that distinction in its counts and drops it from its listing: it names neither class, and prints a
separate ⚠️ total for each above the body. No metric counts the delivery-failure class at all, so
that line and this column are together the only record that a delivery failed anywhere in the
system. The SOP's "What this recap does not report" owns the naming-versus-counting line and says
what to query for the detail. Like `cluster`, it postdates the first draft of this table, and the recap selects it only
when `PRAGMA table_info` says it is there — see "Which columns are migrated, and which are not" below for
why that tolerance is in the reader and not in `init_db`, and why `cluster` does not get it.

The fourth is a row folded into its workload's open incident ([Folding a workload's repeat events](#folding-a-workloads-repeat-events)): graded `Critical` or `Warning`, and not posted because an incident for the same workload was already admitted (posted, dispatched headless, or posted and refused by chat). It carries `duplicate_of`, which is how the recap tells it from a ceiling drop. It counts it in neither tally, and keys its group as an alert that went out, so it joins its anchor's group when the reason, severity and delivery match and forms a group of its own when they do not.

It differs from the ceiling in one further respect. `inject_message` returns on a ceiling refusal
before it queues the background task, so no session is ever created. `trigger_agent_troubleshooter`
marks the delivery failure and then still queues the triage start (see "When a triage cannot start"),
so a triage start is queued for every undelivered alert — it only skips
`_register_session_routing` on that branch, leaving the turn with no thread to reply into even
though `_build_agent_query` instructs the model to thread its findings. The turn still writes its
`incidents` row; it just reaches nobody through chat. Nothing announces that session, so the session
log is where it surfaces.

`cluster` is recorded because one session KV database backs every cluster profile in the pod, the
same reason the ceiling is fleet-wide. Without it the recap cannot tell two same-named workloads in
two clusters apart, and it is what lets the recap's header say which clusters a count covers. It
postdates the other columns, and unlike `delivery_error` the reader gets no tolerance for its
absence: `record_intercepted_event` names it in every INSERT, so a table without it records nothing
at all, and the recap reports that as an unreadable ledger rather than a quiet day — see
"Which columns are migrated, and which are not" below.

`object_uid` is recorded, and named in the same INSERT under the same terms, because `workload`
cannot substitute for it: `clean_workload_name` strips the replica suffix before the row is written,
so every pod of one Deployment shares a `workload`, a `namespace` and a `reason`. The recap counts
the alerts the daily ceiling withheld, and those two cases are indistinguishable without it — one
pod re-offered all afternoon writes many rows for one lost alert, while forty replicas failing at
once write rows that look the same and are forty. It is the watcher's own dedup key
(`involvedObject.uid`), which the payload has always carried; the daemon simply did not store it. A
drift row puts the audit entry's Cloud Logging `insertId` here, which plays the same role for the
detector — the one field that separates two rows describing the same object. A stall row puts
the alert's session id here, and names the namespace's stalled objects in `workload`.
A payload without one records `''`, since this pod cannot guess another pod's UID. Rows expire on the same 14-day TTL as the rest of the
database, and on a row cap besides — see "Two bounds, not one":

```sql
CREATE TABLE intercepted_events(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  cluster     TEXT NOT NULL DEFAULT '',
  namespace   TEXT NOT NULL DEFAULT '',
  workload    TEXT NOT NULL DEFAULT '',
  object_uid  TEXT NOT NULL DEFAULT '',  -- the involved object's UID, an audit `insertId` for a drift row, or the alert's session id for a stall row
  object_kind TEXT NOT NULL DEFAULT '',
  reason      TEXT NOT NULL DEFAULT '',
  message     TEXT NOT NULL DEFAULT '',
  severity    TEXT NOT NULL DEFAULT '',
  occurrences INTEGER NOT NULL DEFAULT 1,
  notified    INTEGER NOT NULL DEFAULT 0,  -- 0 when the gate, the ceiling or a failed send held it back; 1 when posted to chat; 2 when dispatched on a headless install with no chat platform enabled
  delivery_error TEXT NOT NULL DEFAULT '',  -- non-empty when the chat post failed after notified = 1
  session_id  TEXT NOT NULL DEFAULT '',  -- the session the inject arrived on, joining the row to GET /v1/sessions/{id}/tasks
  created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  dispatched_at TEXT,                      -- when the dispatcher created the turn's gateway session (sub-second); a drift-backlog row is stamped at carding; NULL = admitted and not yet dispatched
  backlog     INTEGER NOT NULL DEFAULT 0,  -- drift backlog: 1 owed a digest, 2 digested, 3 filed as a board card (no chat platform), 4 carded
  principal   TEXT NOT NULL DEFAULT '',    -- written on drift backlog rows only, for the digest's count
  payload     TEXT NOT NULL DEFAULT '',    -- drift backlog rows only: the record, to decide its digest and to card it from
  triage_state TEXT NOT NULL DEFAULT '',   -- pending when the triage start is queued, then started or aborted; gate-allowed while a row the triage gate allowed waits for the watcher's start, its hand-off or its close, and while a handed-back row waits for its queued alert post; aborted once its watcher closed it; '' when no start was queued (filtered, suppressed, or written before this column)
  duplicate_of INTEGER,                    -- the admitted row this event was folded into; NULL otherwise
  fold_key    TEXT NOT NULL DEFAULT '',    -- what the row folds on: a pod's owning workload (context.controller_ref; a Deployment's as its bare name, others as <Kind>/<name>) or, without one, the workload of a pod named like a Deployment's; a non-Pod object's name; '' when it cannot fold or anchor, was released, or predates the last server start
  workload_key TEXT NOT NULL DEFAULT '',   -- the workload an incident's fix belongs to (_incident_branch_workload); never cleared
  pull_request TEXT NOT NULL DEFAULT '',   -- the open fix pull request a recurrence was held for; '' otherwise
  excluded    INTEGER NOT NULL DEFAULT 0,  -- 1 on a row an alert-exclude rule held back in the watcher (POST /v1/excluded-events); 0 otherwise
  triage_route TEXT NOT NULL DEFAULT '',   -- who starts the row's triage: '' (the inject path), watcher (the triage gate allowed it) or legacy (started by the store's own start; a row handed back while its alert post runs keeps watcher until then)
  triage_task_id TEXT NOT NULL DEFAULT '', -- the watcher's task id, once POST /v1/triage-gate/{row}/started reports it
  gate_record TEXT NOT NULL DEFAULT '',    -- the triage gate's answer, payload, notice and alert (JSON), which a retry replays and the store's start reads; "handed_back": true once /legacy handed the row back while its alert post ran; "posted_alert" ({platform, chat_id, thread_id} or {}) once a queued post finishes; "closed" (the reason) once /closed closed it, and "close_noted": true once its thread note was taken
  gate_fingerprint TEXT NOT NULL DEFAULT '' -- what a retry of the gate's event matches on; never cleared at start-up, unlike fold_key
);
CREATE INDEX IF NOT EXISTS idx_intercepted_events_session_id
  ON intercepted_events (session_id);
CREATE INDEX IF NOT EXISTS idx_intercepted_events_gate
  ON intercepted_events (triage_route, triage_state, id DESC) WHERE triage_route != '';
```

##### When a triage cannot start

`trigger_agent_troubleshooter` posts the alert, writes `triage_state = pending` on the row, and hands
the session create and the `/chat` turn to a pool of 4 threads (`TRIAGE_START_WORKERS`),
then returns. The pool is the cap: every turn holds a worker of the gateway's default executor, which
has `min(32, vCPUs + 4)` workers (8 on a 4-vCPU node), and session creates and the
readiness probe wait on the same executor. A burst of 20 starts at once on a warm gateway lost half of
them to create timeouts; 4 at once lost none. The 4 depends on that executor's size, so measure it again
(a burst of 20 failing pods against a warm gateway, counting `TRIAGE_STARTED` lines and probe timeouts) on
a Hermes upgrade that changes the executor, or on nodes with fewer than 4 vCPUs.

A start is retried only when it provably did not start: a refused connection, a 429 or 503 (after its
`Retry-After`), a create that timed out or lost its connection (the create waits 25 s, above Hermes'
20 s lock wait, and the retry's 409 counts as created) or got a 5xx, and a `/chat` 404, which creates
the session again once, and a `/chat` request that failed while connecting or sending (a `URLError`;
an error while waiting for the answer is not one). A `/chat` call that was sent and got no answer, or a 5xx other than 503, is
never sent again, because the turn may be running; the row records it as `started`, so `started`
means the turn was sent, not that it ran. The budget is 6 answered attempts and 300 s of time spent on
answered attempts and the waits after them. Refused connections spend neither. A start dequeued more than
20 minutes after it was queued still gets one attempt, and no retry: a long queue behind slow turns is not
a gateway fault, and on `main` the start was at least attempted.

A start that gives up logs `TRIAGE_NOT_STARTED session=<id> source=<event|drift|stall> reason=<...>`,
sets `triage_state = aborted` (the feed reports it as `triage_aborted`, or `undelivered` when the
alert's own delivery failed or is unconfirmed), releases the row's fold anchor
([Folding a workload's repeat events](#folding-a-workloads-repeat-events)), and posts one notice in the
alert's thread: triage did not start, whether the alert comes back, and what to do now. An alert
delivered without a thread gets the notice as a new message that quotes the alert's first line; an
undelivered alert and a headless install get no notice, so the session log and `triage_state` are
their record. `TRIAGE_QUEUED`, `TRIAGE_DEQUEUED` and
`TRIAGE_STARTED` log lines mark the other steps. A restart loses the queued starts, and their rows
stay `pending`.

For installs with no chat platform enabled (or external callers reaching the loopback `127.0.0.1:8699` listener via `kubectl port-forward <agent-pod> 8699:8699`), `session_kv_server.py` also exposes `SESSION_KV_API_KEY`-authenticated read-only feed endpoints (`GET /v1/intercepted-events`, `GET /v1/sessions/{session_id}/tasks`, `GET /v1/tasks`, `GET /v1/tasks/{task_id}`, the Home tab's `GET /v1/board`, and the bridge's card wait, `POST /v1/kanban/session-cards`) that open `session_kv.db`, `kanban.db`, and the Hermes session stores (`<agent_home>/state.db` and `<agent_home>/profiles/<profile>/state.db`) with `?mode=ro`, scrubbing worker step text through `AuditRedactor` and the shared supplement rules in `agents/platform/scripts/worker_transcript.py` (the same module the bench's trajectory read loads in the pod) before returning it. A step text that the scrub receives as a JSON document, or with a JSON document as a string value that the scrub parses, is withheld whole when that document nests too deep to parse or to walk. When the arguments of a call are a string that the JSON parser refuses for its depth, the `tool_result` of that call is withheld too. A `tool_result` whose call read a secret is withheld rather than scrubbed, and the detector fails closed: it reads each simple command of the line on its own and each quoted script (`sh -c '…'`) as a line of its own, serves a `kubectl get` whose resources are other kinds by name, serves one of secrets only when the command is provably the bare list (names, types and ages; no output flag in any spelling, no variable, no substitution), withholds one whose resource it cannot tell (from a file, stdin or a variable), and serves a secret store's command only when its subcommand is one of the store's named lists, so an output form nobody enumerated withholds the result. The detector withholds a line that holds a simple command longer than 65,536 characters (`MAX_SIMPLE_COMMAND_CHARS`) with no read, because one very long shell word costs the readers quadratic time. It also withholds a command that prints the caller's own token (a `gcloud auth` subcommand other than the ones named as printing none, and `gcloud config config-helper`) or the environment (`env` with no command behind it, a bare `printenv`, `export`, `declare` or `set`, a `printenv` or `declare -p` of a credential-shaped name, a read of `/proc/<pid>/environ`), another tool's token printer (`gh auth token`, `az account get-access-token`, `aws sts get-session-token`, `kubectl create token`, `oc create token`), or the whole environment from inline code of another language (`python3 -c '…os.environ…'`, `node -e '…process.env…'`). Such a word counts where it is the command: on its own, behind a prefix word (`sudo`, `timeout`), as a shell's `-c` script, in a substitution, or as the command a `kubectl exec`, `docker run` or `ssh` runs. A command word beside a substitution counts too, because the substitution can print nothing (`env$(true)`). The line is read two times, by the rule's own marks and by the bench's shell reader (`bench/kube_agents_bench/shell_words.py`, which the image carries beside the module), and the result is withheld when either read finds such a command. The same word as an argument of another command (`kubectl get pods -n env`), or in a one-line quoted argument that no word on the command runs as a script (`git commit -m "…"`), is served. It also withholds a command that holds the metadata server's path of a service account's `token` or `identity` (`instance/service-accounts/<account>/token`) together with a sign of that server anywhere in the command, one of its hosts or addresses or the `Metadata-Flavor` header; an account's other paths (`email`, `scopes`) and such a path with no sign are served. With a sign, it also withholds an account's path whose whole last part is one shell variable (`instance/service-accounts/<account>/$T`), because the variable can hold `token` or `identity`; a variable with more text in its part (`$NAME.txt`) is served. `GET /v1/intercepted-events` takes `limit` (at most 500), `since_id` (a cursor: the rows after that id, oldest first) and `since` (a UTC time in the ledger's `YYYY-MM-DD HH:MM:SS` form: rows from it on, in either order; `truncated` counts the window's rows only), and is also what the Platform Agent's `get_alert_history` tool reads on every install.

Two routes write to `kanban.db`, and the drift backlog writes one more table there directly: when it files a card, it stamps the card's origin as `drift` in `kanban_task_origins` (`_stamp_board_task_origin`), and the first stamp wins. The first route also signals processes: `POST /v1/sessions/{session_id}/cards/stop`. The hermes-bridge calls it when a gateway conversation's `stop` reaches its cards, with the conversation's context id. The route refuses any session but the `a2a-*` one that context id names; that is a consistency check on what the bridge sends, not an authorization. It archives every open card in the conversation through Hermes' own `archive_task`: the cards filed under the session or its compression continuations (not its branches or delegates), every card those cards fanned out, to any depth and whatever session the child carries, and a session-less card subscribed to that session and thread. It kills each running card's worker, and the processes in the worker's group that carry its `HERMES_KANBAN_TASK`, and no others; a command an ssh client already sent to the shell sandbox runs on. Stop doesn't touch cards from other conversations, crons or alerts that depend on this thread's cards: a `task_links` child filed under another session is left alone even though Hermes copies our thread's subscription onto it, and it is promoted once our card is archived, as it would have been when our card finished. The answer names what was stopped, and what it could not finish in time, within 24 seconds (`CARD_STOP_WORST_CASE_S`: a 20-second deadline plus one 3-second busy wait plus a second of slack); an archive still running at the deadline is reported `pending` and finishes on its own. Every holder of `SESSION_KV_API_KEY` can call it for any `a2a-*` session, so anything in the pod that can record a conversation's route can also stop that conversation's cards; the agent itself could already archive cards.

The second is `POST /v1/board/actions`, the board-health card's Retry and Drop ([`agents/platform/cron/README.md`](../cron/README.md#kanban-board-health-asks-whether-the-board-is-wedged)). Its body is `action` (`retry` or `drop`), `tasks` (1-50 card ids of at most 64 characters) and `by` (who pressed, for the log line). It acts only on a card still `blocked`: Retry is Hermes' `unblock_task`, Drop the card stop's archive above. It answers each card's outcome, `done`, `moved` (no longer blocked), `gone` or `failed`, and a card its deadline (the card stop's) leaves unstarted answers `failed`. Its callers are the hermes-bridge's board route (the gateway's click path) and the Hermes Slack UX's click handler the image still carries, each having decided who may press first. Like the card stop, any holder of `SESSION_KV_API_KEY` can call it, and the agent could already unblock and archive cards.

The same route takes the autonomy dial's three taps from the gateway's Slack Home tab (`agents/platform/scripts/dial_state.py`), answered `{action, ok, message}` (a level adds `reported`, whether the broker took it) and never as a 4xx for a refused tap. `dial.level` (`level`: `explain`, `propose` or `automerge`) records the level in `<agent_home>/kube-agents/dial.json` and reports it to the credential broker's `POST /v1/dial`, which applies it to every write at once. `dial.request` and `dial.stop` (`kind`, `environment`, `repo_key`) run the per-kind switch, `automerge_switch.py`, in the shell sandbox for one managed repository, which opens or closes the pull request to that repository's `.kube-agents/automation.yaml`; the request only at Auto-merge, the stop at Propose or Auto-merge. Each needs `KUBEAGENTS_DIAL` to be `on`, and `user` (the Slack member id the gateway read from the signed interaction) to be in the pinned `KUBEAGENTS_DIAL_ADMINS`. Session KV checks both itself; the gateway's own check only decides what it draws. The member id is the caller's word: any holder of `SESSION_KV_API_KEY` that can name an admin's id passes, so the key's holders are the trust boundary, as for Retry and Drop. `GET /v1/board` carries the dial's state as its `dial` section: the level, who set it and when, the admin list, and per kind of fix and managed repository its clean merges (`clean_merges.py`) and its switch's state there: `off`, `pending` (its rules pull request is open) or `on` (merged, or the file already allowed it), with a `note` when the last tap changed nothing and why. A post-merge step-down (`followup_state` `stepped-down`, its deny rule's pull request in `followup_detail.stepDown`) for a fix merged after the request turns an `on` row `pending` on that pull request, settled as a stop's is, with a `Stepping down` or `Stepped down` note. The oldest such step-down is followed first, and a closed one hands on to the next. While it is open, a stop answers that it is already stopping and a request is refused; neither runs the switch, which does not own the step-down's branch. A tap answers at once and runs the switch off the request's thread, since the bridge waits 28 seconds and a run can take longer; the row shows the outcome. A pending pull request is asked about in the sandbox (`automerge_switch.py --check`) off the request's thread when `GET /v1/board` is read, at most once a minute, and session-kv's minute loop reports both the recorded dial level (to `POST /v1/dial` while `KUBEAGENTS_DIAL` is `on`, because the broker treats an install that has not reported as Explain) and per-kind, per-repo track-record summaries (to `POST /v1/track-record` regardless of `KUBEAGENTS_DIAL`, so the broker can stamp fix pull requests even before the dial is turned on).

##### Two bounds, not one

This is the only table here whose write rate the cluster sets rather than an operator, so the TTL
does not bound the file. Once the day's ceiling for a severity is spent the daemon answers
`suppressed`, and on that answer the watcher rolls its dedup entry back — so a hundred pods failing
at kubelet's repeat cadence write a row per _sighting_ rather than a row per incident, all day, for
fourteen days. The same database carries thread routing and triage context on the shared session
PVC, so the ledger filling the volume takes those down with it.

`cleanup_old_records` therefore trims the ledger to the newest `SESSION_KV_LEDGER_MAX_ROWS` rows
(200,000) after the TTL delete, and `record_intercepted_event` truncates `message` to
`SESSION_KV_LEDGER_MESSAGE_MAX_CHARS` (512) on the way in. At those bounds the table holds on the
order of a hundred megabytes. The recap's own 120-character cut is a display choice applied at render
time and bounds nothing on disk; 512 keeps more than it shows, which leaves room for a
`FailedScheduling` message that names a predicate per node.

##### Which columns are migrated, and which are not

`init_db` runs `ALTER TABLE intercepted_events ADD COLUMN ...` for `session_id`, `backlog`,
`principal`, `payload`, `triage_state`, `duplicate_of`, `fold_key`, `dispatched_at`, `workload_key`, `pull_request`, `excluded`, `triage_route`, `triage_task_id`, `gate_record` and `gate_fingerprint` (which arrived after the table first shipped in 0.2.0, so released 0.2.0+
databases carry `cluster`, `object_uid` and `delivery_error` and gain `session_id`, `backlog`,
`principal`, `payload`, `triage_state`, `duplicate_of`, `fold_key`, `dispatched_at`, `workload_key`, `pull_request`, `excluded`, `triage_route`, `triage_task_id`, `gate_record`, `gate_fingerprint` and `idx_intercepted_events_session_id` in place on startup), and runs `CREATE TABLE IF NOT EXISTS` for everything else: there is no `ALTER TABLE` for
`cluster`, `object_uid` or `delivery_error` anywhere in the tree. Those three columns landed
before the table ever shipped in a release, so the only databases carrying an earlier shape
without them are pre-0.2.0 dev installs that ran an intermediate commit of the change that
introduced the table (#426), and a migration maintained for a pre-release shape no released
install has is machinery that outlives its reason.

**If you have such a pre-0.2.0 dev install missing `cluster`, `object_uid` or `delivery_error`, you must drop the table before rolling the image.** (Released 0.2.0+ installs already carry all three columns and migrate `session_id`, `backlog`, `principal` and `payload` automatically on startup; do not drop the table on a released install.) `CREATE TABLE IF
NOT EXISTS` is a no-op against a pre-0.2.0 table missing those three columns, so they never appear, and how badly that ends depends on
which column is missing:

- **No `cluster`** — the ledger stops recording anything. `record_intercepted_event` names the
  column in its INSERT, so every write raises `no such column: cluster` into the blanket
  `except Exception` around it, is logged once per event, and is dropped. The table stays empty for
  as long as the shape lasts.
- **No `object_uid`** — the session server does not start. `init_db` creates the partial index
  `idx_intercepted_events_drift_uid` on `object_uid` at import, which raises
  `no such column: object_uid`, and the process exits.
- **No `delivery_error`** — events are still recorded correctly and only the correction fails.
  `mark_delivery_failed` raises `no such column: delivery_error`, the same blanket `except`
  swallows it, and the row keeps `notified = 1`, so the recap counts an alert nobody received as
  one that reached chat.

```bash
sqlite3 "$SESSION_KV_DB_PATH" 'DROP TABLE IF EXISTS intercepted_events;'
```

`init_db` recreates it on the next start. The cost is at most a day of recap data, since the recap
reads a 24-hour window (72 on a Monday) — and on the `cluster`-missing shape there is no data to
lose, because none was ever written.

The reader treats the two shapes the way the writer does. A ledger with no `delivery_error` reads
normally, with the column substituted as empty: that keeps a recap running against a ledger written
by an older _session server_ in the same pod during a rollout, which is a skew a drop cannot fix. A
ledger with no `cluster` or no `object_uid` is a **read failure** — the recap prints the 🔴 card
naming the path
instead of a green all-clear over a table nothing can write to. That card is the only warning this
condition produces; the per-event log lines go to the session server's own stderr, which nobody
reads on a day the recap said everything was fine.

#### `alert_quota`

Tracks how much of each bucket's daily allowance has been spent, and how many alerts the ceiling dropped:

```sql
CREATE TABLE alert_quota(
  day TEXT NOT NULL,              -- UTC YYYY-MM-DD
  severity TEXT NOT NULL,         -- Critical | Warning | Info | GitOpsDrift | CCCStockout
  sent INTEGER NOT NULL DEFAULT 0,
  suppressed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, severity)
);
```

The column is named `severity` and three of its five values are one, but the key is whatever
`_claim_alert_quota` was handed: `GitOpsDrift` and `CCCStockout` are billing buckets for records
that display as `Warning`. `GET /v1/alert-quota` reports each capped row as it finds it, so a reader
sees five buckets by default.

Rows age out after `SESSION_KV_CLEANUP_TTL_DAYS`, along with `session_metadata`, `incidents` and `incident_applies`, so roughly two weeks of history is available to answer "what did we drop last week".

#### `triage_pr_reservations`

The branches triages were routed to open a pull request on, which count against `INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS` ([above](#limiting-the-open-triage-pull-requests)):

```sql
CREATE TABLE triage_pr_reservations(
  branch TEXT NOT NULL,           -- platform-agent/incident-<incident>
  session_id TEXT NOT NULL,       -- the triage that reserved it
  reserved_at REAL NOT NULL,      -- epoch seconds
  PRIMARY KEY (branch, session_id)
);
```

Not swept by the TTL: each claim releases the rows that no longer count.

The same database also holds `findings` and `queue_publications`, the findings queue's tables. They are exempt from the TTL sweep — a backlog item disappears when its state says it is finished, not when it gets old. [`docs/designs/inventory-findings-queue.md`](../../../docs/designs/inventory-findings-queue.md) §3.1 is the canonical description of both.

---

## Severity Gate

`get_severity_details` classifies an injected event from its Kubernetes `Event.Type` and `Reason`:
a `Warning` whose reason blocks drain, eviction, or scheduling is `Critical`, any other `Warning` is
`Warning`, and everything else is `Info`. The watcher filters on `Reason` alone and never on
`Event.Type` (`k8s-operator/cmd/k8s-event-watcher/filter.go`), so `Normal`-type events do arrive
here — image-pull `BackOff` being the routine one.

`Info` events are recorded and then dropped: no chat post, no troubleshooter session, and `inject`
returns HTTP 200 with `{"status": "filtered"}`. The 200 is deliberate — a non-2xx counts as an
`injectErrors` failure, so returning one would make a suppressed event look like a broken bridge on
the watcher's metrics.

The word in the body is deliberate too, and is not the `"suppressed"` the daily ceiling answers with
above. The watcher discriminates on that string and nothing else: on `"suppressed"` it drops its
dedup entry so the workload is re-offered, which is right for a ceiling that resets at 00:00 UTC and
wrong here. An `Info` grade is a property of the event, not of the day — the next sighting would
grade the same way — so sharing the word would re-offer every quiet workload at its own repeat
cadence, spending a session, an inject and a ledger row per sighting on an alert nobody was ever
going to receive. On `"filtered"` the watcher keeps the entry and counts
`k8s_event_watcher_events_policy_filtered_total`.

The two halves of that exchange ship on different images — the gate in `session_kv_server.py` on the
agent image, the `"filtered"` handling in a sidecar binary — so either can be older than the other,
and the skew is not equally safe in both directions. An older daemon says `"suppressed"` for both,
which reopens: one redundant session, no silence. An older watcher is the harmful direction, because
it reads the unknown status as delivered, keeps the entry, and has no `MarkPolicyFiltered` to flag
it with — so the re-open described in the next paragraph can never fire and the family's `Warning`
members stay deduped behind the entry for as long as they keep arriving. The daemon therefore does
not answer `"filtered"` unless the caller asked for it: the watcher sends
`X-Watcher-Features: policy-filtered`, and a request without that token gets `"suppressed"` and the
reopen-on-next-sighting behaviour an older watcher already handles correctly.
`k8s-operator/cmd/k8s-event-watcher/README.md` owns that contract in full. The pair is pinned by
`test_the_gate_and_the_ceiling_do_not_answer_with_the_same_word`,
`test_a_watcher_that_cannot_handle_filtered_is_not_sent_it` and by
`TestDispatcherKeepsDedupOnPolicyFilter`.

Keeping the entry needs one qualification, because the entry is not keyed on the event that was
graded. The watcher's key is `(uid, canonical reason)`, and `canonicalizeReason` folds a whole
failure family onto one of them: kubelet's `Normal`-type `BackOff` ("Back-off pulling image"), the
`ErrImagePull` beside it, and the `Warning`-type `Failed` that follows are one incident. A bad image
tag can therefore put the routine member in front, and every `Warning` behind it would be deduped
against an entry held on behalf of an event nobody was told about — permanently, since each sighting
slides the window forward. So the watcher lets the first event the daemon would post re-open the
incident, once per window, counted in `k8s_event_watcher_events_policy_reopened_total` and pinned by
`TestDispatcherReopensPolicyFilteredKeyForWarning`. That is `Warning`, or an empty `Type` — the
endpoint coerces with `payload.get("type") or "Warning"` before grading — and nothing else: a type
the daemon would grade `Info` is refused the reopen rather than spending the family's only one on an
event that comes straight back `filtered`. The watcher README owns that rule in full. That re-opened
event arrives with `count = 1` rather than the family's accumulated count, so `occurrences` keeps
meaning "sightings this row stands for" — the invariant the recap relies on when it sums the column
into "Forwarded _N_ events" and ranks its incident list by it.
`TestDispatcherReopenedPayloadCountsFromOne` pins that number.

The gate is a plain `severity == "Info"` test, and `get_severity_details` reaches that label on
`Event.Type` alone: `Warning` grades `Critical` or `Warning` depending on whether the reason matches
a blocker keyword, and everything else grades `Info`. There is no reason-based exception, which
means a `Normal`-typed event is filtered however serious its reason sounds.

That is a real limit rather than an oversight, and it sits one layer up. Kubernetes types some
failures `Normal` — kubelet records node readiness transitions with
`recordNodeStatusEvent(v1.EventTypeNormal, events.NodeNotReady)`, and the node-lifecycle controller
records the same transition the same way — so a `NodeNotReady` reaching the daemon would be graded
`Info` and filtered. None does: the `--reason` list the operator passes in
deploy/shared/start-services.sh does not forward `NodeNotReady`, and neither the daemon nor a second
copy of a reason list is the place to fix that. `deploy/shared/start-services.sh` decides what the
daemon sees at all, and widening it is what would make a node loss reportable.
`test_the_event_type_is_the_only_thing_that_lifts_an_event_above_info` pins the grading rule so it
is not re-derived by accident.

The label also decides which daily ceiling the alert draws on, so a `Warning`-typed node loss is
billed to `ALERT_DAILY_LIMIT_WARNING` rather than to the informational bucket.

---

## Verification & Troubleshooting

### Check Today's Alert Budget

Suppression is silent in chat, so this is how you tell a quiet day from a capped one:

```bash
kubectl -n kubeagents-system exec deployment/platform-agent-gateway -c platform-agent -- \
  sh -c 'curl -s -H "Authorization: Bearer $SESSION_KV_API_KEY" \
    http://127.0.0.1:8699/v1/alert-quota'
```

Pass `?day=YYYY-MM-DD` for a past day. To see which workloads were dropped:

```bash
kubectl -n kubeagents-system logs deployment/platform-agent-gateway -c platform-agent | grep "Suppressed"
```

### Check Persisted Incidents

To view currently registered incident triage reports. Through Python rather than
the `sqlite3` CLI, which the sandbox image does not ship — the interpreter that
runs the server is the one tool guaranteed to be able to read its database:

```bash
kubectl -n kubeagents-system exec deployment/platform-agent-gateway -c platform-agent -- \
  python3 -c "
import sqlite3
c = sqlite3.connect('/var/lib/kube-agents/session/session_kv.db')
for r in c.execute('SELECT chat_id, thread_id, created_at FROM incidents ORDER BY created_at DESC'):
    print(r)
"
```

### Verify Inbound Plugin Activity

Filter container logs to trace whether the `incident_context` plugin is successfully intercepting threads and rewriting messages:

```bash
kubectl -n kubeagents-system logs deployment/platform-agent-gateway -c platform-agent | grep -E "incident_context|inbound message"
```
