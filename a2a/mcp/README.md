# MCP server

A [Model Context Protocol](https://modelcontextprotocol.io) endpoint for one install, so an external coding agent or IDE host can talk to it. It is a console client of the install's A2A bus: it holds its own bus credential, `console-mcp`, and nothing else. On the bus it reads the task, directory and topic streams and sends messages through the A2A gateway's console door, but it can't publish on the door's confirmation subject.

It answers `connection_status`, `read_topics` and `inspect_pr`, the turn tools `send_message` and `task_control`, `manage_session`, and `poll_events`, and serves the workstation bridge's swarm view. Further tools come in later changes.

## Turning it off

The server runs by default beside the console server:

- `<agent>-a2a-mcp`: a Deployment running `/mcp` from the `a2a-tools` image, and a ClusterIP Service on port 8089;
- `<agent>-a2a-mcp-netpol`: deny-all ingress on that pod, so the only way in is `kubectl port-forward`;
- `<agent>-a2a-mcp-token`: the bearer token callers present, minted once by the operator.

The operator also renders the server's ServiceAccount, `<agent>-a2a-mcp`, and its token Secret, `<agent>-a2a-mcp-token`. If either name is already taken by an object the operator does not control, the server is not rendered and the PlatformAgent carries the `A2AMCPServer` condition ([conditions](../../docs/site/src/content/docs/operator/platformagent-crd.md)).

Set `operator.mcpServer.enabled: false` in the chart (or `A2A_MCP_DOOR=false` on the operator) to turn it off; all of its objects are removed, the token included.

## Connect a client

For a step-by-step setup of the workstation bridge in Claude Code, the Antigravity CLI or the Antigravity editor, which reads the token and opens the port-forward itself, see [Using kube-agents over MCP](../../docs/site/src/content/docs/install/mcp.md).

Forward the Service, and read the token into your client's configuration without printing it, for example into an environment variable the client reads:

```sh
kubectl -n kubeagents-system port-forward svc/platform-agent-a2a-mcp 8089:8089
```

```sh
export KUBE_AGENTS_MCP_TOKEN="$(kubectl -n kubeagents-system get secret platform-agent-a2a-mcp-token -o jsonpath='{.data.token}' | base64 -d)"
```

Reading the Secret needs `get` on it, and the port-forward needs `pods/portforward`; together they are the access gate.

The workstation bridge (`kube-agents-mcp`, gke-labs/kube-agents#3689) reads `KUBE_AGENTS_MCP_TOKEN` too. Set `KUBE_AGENTS_MCP_TOKEN_DEPLOYMENT` to the saved name of the deployment the token belongs to. The bridge matches it exactly, never by a base name or kube context. When it is set, the token goes only to the deployment saved under exactly that name, even with one deployment saved. If it names none of them, the bridge sends the token nowhere and logs a warning. When it is unset, the token goes to the only saved deployment, or nowhere, with a warning, when several are saved.

The match fails closed. The bridge renames a deployment to `<kube-context>/<name>` when another context holds one called `<name>`. After that rename, or after the deployment is removed, the old value names nothing. The token is not sent until you set the variable to the new saved name. If a different deployment is later saved under the same name, the variable names that one, so update or unset it when you remove an install.

The bridge's token belongs to the deployment's saved target, not its name. A connection whose kube context, namespace or direct MCP URL differs from the saved deployment's does not get it, such as a `connect_deployment` call that overrides `kube_context` or `namespace`. The bridge reads that target's own token Secret instead, where there is one, and logs a warning. Such an override applies to that connection only: the bridge doesn't save it or make it the active deployment, and reconnects to it until the next `connect_deployment`.

When a turn call carries `_meta.conversation_id` or `stream_steps: true` (which the workstation bridge sets automatically when its host passes `_meta.conversation_id`, unless its `KUBE_AGENTS_MCP_STREAM_STEPS` setting is `off`, which sends `stream_steps: false`, or `on`, which sets it for every host), `send_message` and `task_control` (`get`) return a `_custom_tool_result` JSON envelope (`title`, `markdown`, `result`) after each step window on the task's `steps` artifact, with `result` starting ``STREAMING_STEP_CONTINUE: Task `<addressee>/<task-id>` is actively running`` while the task is still running, so the workstation bridge surfaces each step's plan title, tool activity, any `thinking` parts a worker adapter publishes, and card subtask outcomes before the final answer. Tool activity carries tool names, statuses, card ids, durations, error types and worker labels, and an activity title that the Hermes bridge builds from the call's arguments: file paths, cluster names, card titles, tool-search queries and a summary of a shell command. The Hermes bridge publishes no raw arguments, results, error text (outside a maintainer's debugging switch) or model reasoning. `task_control` takes `task_id` as an alias for `task` and `wait_timeout_seconds` as an alias for `wait_seconds`. A streamed `get` of a finished turn that delegated, read with no live watch of its chain (a re-read, not the stream that sent it), settles at once with the root's own answer and a note that its delegated tasks were not followed. Without step streaming, each call waits for the turn to finish (or the wait window to end) and returns one plain-text answer.

Point an MCP client at `http://localhost:8089/mcp` with the header `Authorization: Bearer <token>`. The endpoint takes JSON-RPC 2.0 over `POST`, one JSON answer per request. It refuses any request that carries an `Origin` header, so a browser page cannot use it. `GET /healthz` answers without a token.

A request that names an MCP revision this server doesn't speak (the `MCP-Protocol-Version` header) is refused with 400; a request without the header is served.

To rotate the token, write a new value into the Secret. The server reads it on every request, so the new one is accepted, and the old one refused, as soon as the kubelet updates the mounted file, usually within a minute. A value that is blank, or holds a byte no request header could carry (a line break or another control character other than a tab), is replaced: the operator mints a new token over it.

## What it reads

`inspect_pr` reads one pull or merge request, with its comments and diff, from a repository the install manages. It asks the credential broker's `proposal-view` with the pod's own projected token, so it works on GitHub and GitLab and the pod holds no forge credential; the broker refuses any repository outside the install's managed list, and the token's role reaches that one read and nothing else. The tool is offered only when the operator has wired the broker in (`A2A_MCP_BROKER_URL`). Everything the pull request's authors wrote, its title, description, comments and diff, is shown as data: fenced, capped on line boundaries with a count of what was cut, control and bidi characters shown as `<U+XXXX>`, and introduced by a line saying it is the authors' content.

`connection_status` reports the bus endpoint and identity, whether the connection is TLS, the size of the four message streams, whether the gateway and the platform agent are consuming, and the agents registered on `DIRECTORY`. It reads all of it through the console's grants, at most once every five seconds whatever the call rate. Agent names and descriptions are shown as code, as published, shortened.

`read_topics` reads the install's standing topics and agent cards, through the same grants. `list` shows every topic provisioned on `TOPICS-STATE` and `TOPICS-JOURNAL` with its newest entry, or that it has none yet (up to 256 per stream; past that the list says so). `read` shows one topic: a state topic's latest entry, or a journal topic's newest 16 entries from the last 1024 messages of its stream, or its latest entry alone if none falls in that window. `cards` shows the agent cards on `DIRECTORY`. A topic is named by its name, `shared.<name>` or `agent.<agent>.<name>`, or its subject; a bare name that several topics share is refused as ambiguous. A name that is not dot-separated subject tokens is refused before the bus is asked, and one that names no provisioned topic is refused before any consumer is opened. A repeated call within five seconds is answered from the last read. Entries are written by agents and shown as quoted data: one line each in the list, fenced and capped at 2 KiB per summary and per data block in a read by default (or 64 KiB when `full: true` is requested, and optionally narrowed by `cluster`). Every caller reads every topic the console can.

## The swarm view

`POST /mcp/swarm` serves the workstation bridge's swarm view (gke-labs/kube-agents#3689): the bridge posts its conversation table, its subagent lineage and the board ledger it kept from the last call, and gets back the members, new board posts and view it writes into Antigravity's Swarm UI. It sits behind the same `Origin` refusal and bearer token as `/mcp`, takes JSON of at most 1 MiB (413 past it), and answers 400 to a body that isn't a swarm request or that names more than 512 conversations or more than 512 subagents.

It projects only the conversations the request names. This server's own conversation names only resolve them: where the server holds a request entry's name, the conversation is the server's, since that is where the name's turns went, so the server's token is used and returned; the entry keeps the bridge's name and every other field the bridge sent. An entry whose name or token isn't valid is dropped, and `notes` says how many were. The server's other names are neither shown nor returned.

It reads, bounded:

- the newest 4096 messages on `TASKS`, keeping those from the last hour, in one drain within a bus read's 4 MiB budget. When the hour holds more messages than that, the oldest are the ones not read. When the messages hold more bytes than the budget, the drain, which reads oldest first, stops before the newest, so the newest tasks and states may be missing. Either way `notes` says so. A read cut short (by the budget, its deadline or its caller), or skipped because the server's bus readers are busy, is still answered with a line in `notes`, and isn't kept for the next call;
- the agent cards, from the same cached read `connection_status` uses.

A call holds at most one bus reader, and concurrent calls share a complete read: one `TASKS` read answers every call for three seconds. A read cut short (by the budget, its deadline or its caller) isn't shared, so on an install past the budget every call reads again, and the swarm view can take readers the turn tools need (tracked in #4219).

It keeps only the tasks of those conversations, and the tasks delegated from them. A task submitted before the hour that took a follow-up message inside it is still shown, since it is live, but without a prompt: the follow-up isn't its submission. A task whose submission is older than the read's start (the hour, or the newest 4096 messages) isn't shown even while it runs, since the conversation it belongs to is only on its submission.

It never reads the request's `deployment`: the server takes no endpoint or credential from a client, and always answers for the install it runs in (`deploymentIgnored: true`). Pending push events aren't served yet (`pendingEventsServed: false`, `pendingEvents: []`).

## Conversations

Each call names its conversation with `conversation` (a name; `default` if omitted) or `conversation_token` (the token an earlier answer reported, as `<token>` or `console:<token>`). A token given where a name goes, in either form, names that conversation too, whether or not this server still holds a name for it. There is no server-wide active conversation.

Names are this server's memory only, and they're shared:

- A restart forgets them, and so does the table itself past 1024 names, starting with the least recently used. A conversation resumes by its token either way.
- Every caller holds the same bearer token, so every caller sees and can use every name.
- A name is at most 128 characters, and holds nothing `list` couldn't show back as typed: no backticks, pipes, control or invisible characters, spaces at either end, doubled or other than the plain space, and nothing spelled like a token (`mcp` and 24 lower-case hex digits).

`manage_session` handles the names and the console's control turns:

- `list`: the named conversations, most recently used first, with token, description and last use;
- `new`: create a name, with an optional description of at most 200 characters; an existing name is refused;
- `delete`: forget a name, given as the name or as the conversation's token. The conversation's history stays on the bus, and a `/session` worker for it idles out by itself. To end one now, stop its running task and send `session_off` first;
- `session_on`, `session_off`, `help`: send `/session`, `/session off` or `help` on the conversation, exactly as `send_message` would, and return the answer. `/session` and `/session off` are the gateway's commands. `help` is a message to the agent, sent like any other: while the conversation's turn is still running it waits for it to end, as a second `send_message` does.

The original client's `switch`, `debug_on`, `debug_off`, `transcript` and `clear_killed` are not offered, and neither is `status` yet: sent as a message, it would wait out a running turn rather than report its progress, so it comes back once it can (read a task's progress with `task_control get` meanwhile). A call to one is answered with an error that says why.

## Sending a turn to an AgentProfile

`send_message` takes two optional fields that send the turn straight to an AgentProfile instead of the conversation's agent:

- `addressee`: the profile's name, for example `cluster`. It must be one subject token: no spaces, dots or wildcards.
- `parameters`: the profile's task parameters, an object of string values, for `cluster` its `project`, `location` and `cluster`. They are refused without an `addressee`.

Both go into the console frame as the gateway's `ConsoleInFrame` reads them (`addressee`, `parameters`). Without them the frame is the same as before. An `addressee` is refused on a stop word, a bare `/feedback` or `/feedback summary`, and any `/session` text, a message after it included, since those are commands for the conversation rather than tasks. An addressed turn is a new task for the profile, never a session. Everything else is the gateway's to check: it refuses an unknown profile, a tier the profile doesn't run at, or a target outside the install's scope, and its notice is the turn's answer. `read_topics` with `action: cards` lists the agent cards on `DIRECTORY` by profile.

The gateway publishes a profile's task on `a2a.submit`, which the console account can't read, so the turn can't find its task from the submission the way a plain turn does. Instead, the gateway's status line for a profile turn (`⏳ submitted…`) names the task, the profile it went to and the inbound frame whose turn started it (`taskId`, `addressee`, `inReplyTo`). The turn takes only the line that answers its own frame, so another turn's line on the same conversation (an earlier turn's that came late, or another client's) is not taken for it, and follows that task's events and terminal on `TASKS`, as it follows its own. A delegated child's line names its task and profile but no `inReplyTo`, so it is never taken for the turn's task; it is kept as that child's status line, readable with `task_control get` under the child's reference. The line also names the task that delegated it (`parentTaskId`). A turn's steps walk from its task down through those lines, to a depth of 8, within the conversation's line cap. They show each waiting child's or grandchild's line once per edit, prefixed with the profile it runs on (`prod-east: ⏳ …`), and a later gateway notice that names one of them, unprefixed, as for the turn's own tasks. The walk starts from the turn's task and every task it follows, so a child that a followed task delegated shows too. A full conversation drops a finished line before a child's, and passes over, among child lines, one that another kept line names as its parent and the children of such a line, while another child's line can go instead, so a working child that delegated doesn't leave its child unreachable while there's a choice. A line from a gateway that predates the field names no parent and shows on no step, and another turn's children are never walked. A turn still running when the wait ends returns the task as `<profile>/<task-id>`. Read it with `task_control get` under that reference, which always resolves. A bare task id resolves only while this server still holds the task as running, since otherwise it is looked up from the task's submission, which the console can't see.

Once `ProfileSupervisorForm` latches, the operator sets `A2A_PROFILE_SUPERVISOR_CUTOFF` and mounts a profile names file beside it (`A2A_PROFILE_NAMES_FILE`). A task is then read as a profile task when its addressee is in that file, which lists the bound profiles and the ones still draining. Nothing else decides it, not the agent cards and not how this server learned the task. So a session task whose name a profile has since taken reads as still running if its gateway terminal was stored after the cutoff. If the names file has never been read, every task is read as a profile task. It's re-read every 30 seconds, and a later read that fails keeps the names last read.

`GET /healthz` reports the gate under the `profileSupervisorGate` key. `cutoff` is the cutoff the server runs with, absent when there is none. `source` says where it came from: `env`, `unset`, or `malformed` for a value that did not parse. The server reads a malformed value as the Unix epoch, so it refuses every old-form terminal on a profile task. `profileNamesLoaded` says whether the names file has been read. `profileNamesLoadedAt` is when it was last read, changed or not, and is absent when it never has. It stops moving while reads fail. `drops` counts the terminals the cutoff has refused.

Two known limits:

- The gateway posts the status line before it publishes the submission. If that publish fails, the turn reports a running task that never existed, until its wait runs out.
- Against a gateway older than this change, the status line names no task, so an addressed turn returns after the gateway's notice with no task, about ten seconds later.

## Card reports and poll_events

On the Hermes bridge's `api` executor, a console or MCP turn that files Kanban cards holds the turn open while its cards run (`waitForKanbanCards`), streams card `subtask` steps (`steps` artifact) and `progress` updates in turn, and folds settled card results directly into the task's `result` artifact, clearing `cardsFiled` so no `handoff` artifact or `cardsPending: true` result flag is emitted when the cards settle in turn. When a turn instead ends with unsettled cards (a card still open at turn exit), the card's report arrives on the conversation as a `notify` frame on `chat.console.<token>.out`, naming the task whose turn filed the card in `replyTo`. A delegation chain's terminal result is posted there too, as a `result` frame under the chain's root task. The server keeps those too, for `poll_events`: a streamed turn can settle before its delegated chain answers (below), and the answer then reaches the client only as that frame. A turn in progress reads one flag off its own result frame, below.

The server listens to every conversation it knows: every name in its table, and every token a caller has used. A conversation no name holds keeps its listener for an hour after its last use or report; that's checked when a listener is added, so one can stay longer. A conversation whose name is deleted while nothing is kept for it stops being listened to at once, unless a turn on it is still gathering. Listeners are capped at 1024: past that the least recently active goes, one without a name first, but a named conversation's listener can go too. It's listened to again the next time it's used, and frames posted in between are lost.

It keeps each conversation's `notify` frames, at most 256 of them or 1 MiB, whichever comes first, and 32 MiB across all conversations, dropping the oldest and counting what it dropped. An update to a report replaces it in place; a report's original that arrives after its update is dropped. Frames that aren't JSON are dropped, and a frame's text is cut at 16 KiB characters. The gateway posts a `result` frame at the end of every console turn, so it keeps one, whose task id is a task id (or, from an older gateway, whose `r-<task>` message id names one), only while no turn has returned that root's answer. When a turn returns its answer (`send_message`, or `task_control get` of a finished task that delegated nothing), any result kept for its root is removed and a later one is dropped; those marks are kept for an hour, at most 4096 of them. So an ordinary turn's answer doesn't come back from `poll_events`, and a pending chain's answer isn't pushed out by later turns. Results count toward the bounds above, and have two of their own: a conversation keeps its newest 8, dropping the oldest result (never a report) and counting it, and a result is kept for an hour after it was heard.

What it keeps is live only. Lost:

- frames posted before the server first heard of the conversation, or while its listener was evicted;
- frames past the bounds;
- everything, across a restart of the server.

`send_message` (and the terminal step of a streamed turn) gathers any `notify` reports on the turn. Without step streaming, once the turn's task and the tasks delegated from it have ended, it keeps collecting `notify` reports on any of those tasks until no new one has come for 15 seconds, or the wait ends, whichever is first; on a streamed turn (`stream_steps: true`), when the chain settles with no `cardsPending` signal, no `handoff` artifact, and no `subtask` card steps, it snapshots any already-buffered `notify` frames for the chain and returns immediately (`gatherStepReports`), citing the gateway's `result` frame only if it was heard (the poll often sees the root end before that frame arrives; otherwise it says no handoff or card signal was seen), or otherwise gathers for up to 5 seconds (`reportGatherBudget`). Only reports heard after the turn was sent count, so a report from an earlier turn on the same task isn't taken for this one. The turn also reads the gateway's `result` frame for its own task: one without `cardsPending` means no unsettled card handoff remains, and gathering stops at once; with `cardsPending`, or when no result frame arrives (an older gateway), it waits for the quiet period as above. It returns them in the order they arrived, each labelled as a card's report and shown as quoted text, and says why it stopped: the tasks were still running, so these are only the reports that had arrived; or they ended and no new report came; or they ended and the wait ran out. When a card settles after the turn has already returned, read its report with `poll_events`.

A streamed turn whose root delegated waits up to 10 minutes (`delegationFollowGrace`) for its chain to answer once its followed tasks have ended. A child submitted to an AgentProfile that waits queued at the dispatcher isn't followed, so the turn can reach that grace with the chain still to answer. If the root's `result` frame has arrived by the time it settles, that frame's text is the answer. Otherwise it settles as `pending`, not `completed`. It shows the root's own text (`delegated to <profile>`) as the delegation step, not the answer, stops gathering reports at once, and says: "The delegated chain (root <root-id>) has not answered yet: its answer will arrive on poll_events as the chain result for root <root-id> (conversation_token `<token>`, since <cursor>); poll it there, where later card reports arrive too." A turn that loses sight of its chain before it answers settles the same way: its watch closed (a caller that paused past the turn's hold), or a followed task is too large to read. When the woken session answers, the gateway posts the chain's end as the root's `result` frame, and `poll_events` returns it. Only a turn that returned its chain's answer marks its root answered.

A message that answers a report passes `reply_to`: the task the report's heading gave as `on task`. The turn's frame carries it as `replyTo`, and the agent reads that report before answering; without it a reply under a card's report starts from the words alone. A `reply_to` that is not a task id is refused.

`poll_events` reads a conversation's kept frames: `conversation` or `conversation_token` as for `send_message`, `since` (a cursor; 0 for everything kept), and `wait_seconds` (up to 60) to wait for a frame newer than `since`. A name must be one the server knows; an unknown name is refused rather than created. A token the server hadn't heard of is listened to from that call on. It returns the frames newer than `since` in cursor order, the new cursor, how many were dropped, and whether any dropped frame was newer than `since`. A card's report is labelled `Report from a card`; a chain's result is labelled `Chain result for root <root-id>`, so a client can tell the answer to a pending turn from a report. An updated report comes back under a new cursor. One cursor counts across all conversations, so a cursor stays valid when a conversation's listener goes and comes back; a `since` past the server's cursor, as after a restart, reads from 0.

The workstation bridge (`kube-agents-mcp`) offers `poll_events` too and forwards it here. It takes the `conversation_token` and `since` a `send_message` answer gives, as written. Given its own conversation alias or console token instead, it sends the alias, the name its `send_message` sent the turns under, since its console tokens are not this server's. It clamps `wait_seconds` to 60.

The swarm view's pending events come from this buffer in a later change.
