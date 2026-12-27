# Telemetry and Log Shipping for Profile Pods

> **STATUS: draft for a decision.** Six parts here ship: the adapter's per-tool line and its web
> search line, with the task keys and their label ("The activity of a task"), the task keys in the log lines of the
> adapter, the dispatcher and the gateway ("The task keys"), the log read rule of "Who can read
> these lines", the dispatcher's task counter ("The dispatcher's metrics port"), the task spans of the gateway and the dispatcher ("Task spans"), and the broker's
> audit record with the task keys on each broker route that the profile role reaches (the row
> "Credentialed calls"). This is the telemetry design for the epic
> [#6526](https://github.com/gke-labs/kube-agents/issues/6526), for its group
> [#6674](https://github.com/gke-labs/kube-agents/issues/6674). Each network rule, port and record
> below needs the decision of the security approver before any code, and the approver confirms
> the "Done when" list here.

The platform agent's pod ships its logs, a record for each tool call and each message, and its
traces. A profile pod has no log shipper, no OpenTelemetry variable and no exporter
([`platform-as-profile-inventory.md`](platform-as-profile-inventory.md), blocker 15). So work that
moves to a profile becomes less visible than the same work on the platform agent. This document
has one row for each signal, says what profile work has today, and proposes the counterpart.

## What was checked

Checked in the code on `main` at `be60d590d`, by the author and by a second read in a clean
context: each statement about today's code in this document. The row "Credentialed calls" of
"What profile work ships today" was checked again, in the code of the change that writes the
broker's record on those routes. Not checked: a running install,
apart from the reads of "The open fact"; the code of the `hermes_otel` plugin, which is not in
this repository; the collector that GKE manages; whether the harness can write to the stderr of
its container. The rows "Log lines of the worker" and "Log lines of other parts", and what "The
task keys" says is built, were checked again in the code on `main` at `adbfd8cfc`.

## What the platform agent's pod ships today

| Signal                      | What makes it                                                                                                                                                                                                                                                                            | Where it goes                                                                                                                                                                                                                                                                                                                                                                                                   |
| --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Log lines                   | Hermes writes log files on the data volume. A `fluent-bit` sidecar, always on, tails the `logs` folder of the front door.                                                                                                                                                                | The sidecar writes each line to its own stdout as JSON. It has no cloud output: the node log agent ships that stdout. Its cursors are on the `system-metadata` volume.                                                                                                                                                                                                                                          |
| A record for each tool call | The `tool_call_audit` plugin, in the platform agent's own process: a start and an end record with the arguments, the result and the duration, masked and cut at 2000 characters. The same plugin writes a record for each approval request and answer, and one for each inbound message. | The `logs/audit.jsonl` of each Hermes profile, which the sidecar tails with a JSON parser. The Admin Console reads these records from the platform agent's namespace.                                                                                                                                                                                                                                           |
| A record for each message   | The `chat_message_audit` hook: three events for a message, cut at 4000 characters.                                                                                                                                                                                                       | The same file.                                                                                                                                                                                                                                                                                                                                                                                                  |
| Traces                      | The `hermes_otel` plugin exports spans for a turn, its tool calls and its MCP calls (from the observability page; the plugin's code is not in this repository). A boot step points it at the endpoint. A second plugin adds the user and the session.                                    | An endpoint from a ladder: the deployment's variable, `spec.telemetry.otlpEndpoint`, a variable of the operator, then discovery of a collector Service in the cluster (the collector that GKE manages first). If a probe finds none, the export is off. If discovery is off, or a probe does not complete and no earlier result exists, the endpoint is the collector that GKE manages. We render no collector. |
| Metrics                     | Ports on the platform agent's pod, the chat process, the broker, the A2A gateway and others.                                                                                                                                                                                             | The chart renders one PodMonitoring for each. The health rules read operator gauges, one gauge of the A2A gateway and `up`. No rule reads a log.                                                                                                                                                                                                                                                                |

The issue says that health rules read the pod's logs and traces. In the code, no rule reads a log
or a trace.

## What profile work ships today

| Signal                    | What exists                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The pod                   | One container, `worker`, and init containers on some installs, in the namespace `<agent namespace>-profiles`. No sidecar. Its one port serves `/readyz` and `/healthz`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| The network               | The NetworkPolicy of the namespace permits no ingress. It permits egress only to DNS, the bus, the inference gateway and the broker, and to `kube-proxy` once it admits profile workers.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Log lines of the worker   | The worker adapter writes JSON lines on stderr. A profile worker makes a logger for each task that it holds, with `task`, `correlationId`, `profile` and `tier`, and with `trigger` and `triggerOrigin` for a task whose grant binds a trigger; "The task keys" lists the lines with `task` and no `correlationId`. A script run writes one line with the script, the exit code and the time. Of the harness's stderr, the adapter keeps the last 2048 bytes, for a failure reason, and logs only three fixed-shape lines: a refused tool call, a model call sent again after a cut, and a model stream that ended in an error, with counts of what it had yielded and the last finish reason a chunk carried. Of the harness's stdout, the adapter logs the first 200 characters of each line that it cannot decode, under the key `line`.                                                                                                 |
| Log lines of other parts  | The dispatcher makes one logger for a task's submission, with `profile`, `tier`, `kind`, `task` and `correlationId`, and it adds `trigger` and `triggerOrigin` at the admission of a task whose grant binds a trigger. The A2A gateway (below: the gateway) writes an ingress line and a task-end line with `task`, with the `correlationId` that it holds for the task, and with `profile` and `tier` for a task that goes to a profile. The key for the task of a line has one name, `task`, in the adapter, the dispatcher and the gateway; the id of another task has a key of its own. The `task_id` of the platform's tool records is the id of Hermes, not the bus task. The inference gateway writes a started and a finished line for each model call, keyed by LiteLLM's call ID, which a worker's model-call line logs as `gatewayCallId` ([the call log](../site/src/content/docs/concepts/inference-gateway.md#the-call-log)). |
| Tool calls                | The adapter publishes the tool and its input as an `activity` artifact on the bus, at the start of a call, best effort. The bus gets no end event, no result and no duration. A script run publishes none. The gateway, the relay and the swarm tools read it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| How long the bus keeps it | The stream `TASKS` keeps at most 72 hours, 8 GiB and 4096 messages for each subject.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| The join key              | Each envelope has a `correlationId`, which the gateway makes once and each hop copies. [`spec-a2a-payloads.md`](spec-a2a-payloads.md) calls it authoritative. The envelope's `traceparent` carries W3C trace context: the gateway sets it on a profile task's submission ("Task spans").                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Traces                    | None from the pod (no worker imports the span package); the gateway and the dispatcher export task spans ("Task spans"), and the Claude harness runs with its own telemetry off. The inference gateway has metrics for each model call, and spans only where `litellm.otel` is on (off by default in the chart).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Metrics                   | None on the pod. The dispatcher's task counter is on its metrics port ("The dispatcher's metrics port"). The schedule controller counts runs and skips for each schedule. The gateway's task counter counts a delegation chain one time, under its root, so a delegated profile task has no count of its own.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Credentialed calls        | The profile role reaches six broker routes: the exec route, the version-control route, the MCP relay, the audit-report store, the schedule tool's route and the Cloud API relay. Each writes an audit record: the tool, a subcommand label, the status and the caller, never the arguments. On each of the six, the record has keys for the task id, the `jti`, the profile and the tier, and the trigger's name and origin for a task with a trigger. A claims-only credential or no credential gives no such keys. The version-control route also writes a metric, and a line for each task write that succeeds. The feedback route also writes the record; the profile role does not reach it.                                                                                                                                                                                                                                           |

## What a profile pod can forge

A profile pod runs a model on text that a tenant can write. Four facts limit what its own
signals are worth:

- A worker opens a connection for each task, and that connection reaches the events of its own
  task alone. The pod's own connection holds no grant on a task subject
  ([#3889](https://github.com/gke-labs/kube-agents/issues/3889)). So, of the pods of a
  profile, only the pod that holds a task's credential can publish an `activity` artifact of
  that task. The artifact is still the word of that pod, which runs the model.
- The harness and the adapter run with one user id in one container. We did not test whether the
  harness can write a line to the container's stderr. This design does not depend on a "no". The
  adapter already copies up to 200 characters of a harness stdout line that it cannot decode
  into its own log line, as a value.
- The platform's own tool record has the same limit: the platform agent's process writes it.
- The log lines of a profile pod are in the container logs of the profile namespace. "Who can
  read these lines" has the rule for a log read by the profile role.

So nothing that a profile pod writes is a record of authority. For what a task did with a
credential, the broker's record is the only record that the pod cannot write; its `request_id` on
the exec route is the caller's value. The lines of the dispatcher, the gateway and the inference
gateway are also outside the pod's reach, but they say only that a task started, got a
credential, ended and called a model. A reader that must trust a line filters on the namespace
and the container, which the node log agent sets, and not on a key of the payload.

[`spec-a2a-payloads.md`](spec-a2a-payloads.md) calls the replay of the stream the audit trail and
puts `activity` in it. That stays true for what was published, inside the limits of the stream.
This document adds only that the content is the publisher's word.

## The options

- **A. No new rule in the profile namespace.** Each signal leaves the pod on a path that exists:
  stderr for the node log agent, and the bus. Other parts carry the metrics and the spans.
- **B. The platform's form on each profile pod.** The operator sets the `OTEL_*` variables with
  the same ladder, the worker gets an exporter, and the namespace gets an egress rule to the
  collector. The worker gets a metrics port, a PodMonitoring and an ingress rule.
- **C. One exporter on the bus.** A consumer of the `TASKS` stream, outside the profile namespace,
  turns the activity artifacts into records.

A is the design (question 1). Each rule in the profile namespace is a grant that a prompt injection
can use, and A adds none. C adds a reader of the bus that inherits the limits of the stream (72
hours, 4096 messages, best effort) and writes what a pod can forge or flood into a second log. B
gives the most detail, and it is the form for spans from inside the worker, which question 2 does
not take. A's cost is the list in "What the platform has and this proposal does not give". A
needs the node log agent to ship the worker's stderr; "The open fact" has the answer, yes, and
its limits.

The issue asks for telemetry that the operator declares for each profile. Under A the operator
declares nothing on a profile pod: each signal comes from a path that each profile already has.
B is the option that declares it for each profile.

## The proposal, signal by signal

| Signal                 | Proposed counterpart                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Grant that it needs                                                                                                                     | What changes                                                  |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------- |
| Log lines              | The adapter's stderr through the node log agent, with no sidecar. The platform's sidecar exists only because Hermes writes files. Each line gets the run keys.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | None.                                                                                                                                   | The adapter's logger.                                         |
| The harness's stderr   | Stays a 2048-byte tail in the failure reason. It can hold tenant text.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | None.                                                                                                                                   | Nothing.                                                      |
| Credentialed calls     | The broker's audit record, on each route that the profile role reaches: also the version-control route, the MCP relay and the audit-report store. It gets keys of its own for the profile, the task and the trigger, from the verified credential.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | None.                                                                                                                                   | The broker's audit record.                                    |
| The activity of a task | The adapter writes the per-tool line of the hooks design, at the start of a tool call and at its result. It is a trail of what the worker says it did, with the limits of "What a profile pod can forge". See the next section.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | None.                                                                                                                                   | The adapter.                                                  |
| Messages               | No new record. The task's messages stay on the bus, and the delivery of a result has its own records.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | None.                                                                                                                                   | Nothing.                                                      |
| The join of one task   | The task id and the `correlationId` in each log line of the adapter, the dispatcher and the gateway. This needs no exporter. The broker record carries the task id; see "The task keys" for its join.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | None.                                                                                                                                   | The adapter, the dispatcher, the gateway, the broker.         |
| Spans                  | Spans for a task and its hops, from the gateway and the dispatcher. No span from inside the worker (question 2).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | An egress rule for the gateway to the collector in the cluster ("Task spans"). The dispatcher's egress is not fenced, so it needs none. | The gateway, the dispatcher, the operator's policies.         |
| Metrics                | A counter and a duration at the dispatcher, by profile, tier, kind and end. The dispatcher knows the ends that it writes itself (failed by deadline or lease, canceled, rejected) and "finished" from the last renewal of the worker, which had no state. The split of finished into completed and failed is by a new state field on that renewal. Three rules hold for the split: it is labelled as the worker's own word; no alert and no gate reads it; the new field is optional in both directions. The approver's words: "the completed/failed split is the worker's own word. Label it that way, and keep alerts and gates off it. The new field is optional in both directions." ([the answer](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7560592123)). The dispatcher gets a metrics port and a PodMonitoring. No scrape of profile pods, and no change of the gateway's task counter. | A scrape of the dispatcher. For the split: a field on the renewal (question 6).                                                         | The dispatcher, the adapter, the chart's monitoring template. |
| Health rules           | One rule from the dispatcher's counter: the share of task ends that the dispatcher failed, for each profile.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | None.                                                                                                                                   | The chart's health rules.                                     |

The gateway's task counter does not change, for two reasons: its series come from closed lists,
and the usage poller of the operator reads it. The dispatcher's counter feeds the health rule
only; no usage reading takes it. The health rule does not read the split of finished into completed
and failed.

### The task keys

Decided by bnaylor
([the answer of 2026-12-11](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7629509104)):
the keys of this section are the right set, and the trigger's name can be a key of a log line
(question 7).

A person who looks for one task must find it in each signal. We propose that each log line and
each record of a task carries the task id and the `correlationId`, each under one name, with the
profile, the tier and the trigger's origin and name. A metric carries only the labels with a
closed or small set of values: profile, tier, kind, the end and the trigger's origin (one value
today, `builtin`, or none). The broker takes each key from the verified task credential, never
from a value that the pod sends.

The names of the keys in the broker's record are `task` (the task id), `jti` (the id of the task
credential), `profile`, `tier`, `trigger` (the trigger's name) and `triggerOrigin`.

The task credential carries the task, the profile, the tier and the trigger today, not the
`correlationId`. So the broker record carries the task id and the `jti`, and a reader joins
through the mint line of the dispatcher, which has the `jti`. A `correlationId` claim is a change
of `a2a/taskcred` and of both verifiers, and the credential gets none now (question 7).

As built, the log lines of the adapter, the dispatcher and the gateway name the task id `task` and
the correlation id `correlationId`, and the other keys `profile`, `tier`, `trigger` (the trigger's
name) and `triggerOrigin`. The names are the constants of `a2a/lib/taskkeys.go`. Two more keys
keep `task` for the task of the line: `otherTask` is the id of a task that is not the task of the
line, and `post` is the id of a rated post of the agent, which is no task. Eight more keys, on 14
lines, hold ids that are not the task of the line either, under names of their own. In the
gateway, `replyTo` is the sender's word for the task whose report a message answers, on 3 lines:
the line of a message that is steered into a running turn has it cut to a cap and not checked,
the line of a turn that drops it, because it does not have the form of a task id, has it cut to
the same cap, and the line of a console post of the notifier has the root of its chain, or the
word as it came when the record does not hold it. `root` is the root task of the chain of a
pushed report, on the 3 lines of the store of pushed reports, and it can be the same word of a
sender; on the line of a report that the inject door plants, it is an id that the door makes for
the plant, which is no task. A value that can be the word of a sender stays under its own name
and is not the `task` of a line. `active` is the task
that holds the conversation of a child that is not woken (2 lines), `wake` is the wake task that
the end of a child started, and `requesterTaskIds` and `batchTextTaskIds` (one line) are the
tasks whose kept request and whose kept batch text the ask bound cleared. In the adapter,
`reportTask` is the task of a pushed report that a turn answers (2 lines), and `earlier` is a
task that the kube-proxy loopback ends when the next one begins. The key `tasks` is not the id of
one task either: on the 13 lines of a board row in the gateway it holds the ids of the tasks of
the row, and on 9 lines it is a count of tasks, which are the 7 lines of the gateway that the
paragraph on its source test names and 2 lines of the adapter for a delegation that a turn
published. The counts of this paragraph are of `main` at `95f7c6c07`.

A line of the gateway on the event of a child task (its end, its wake, its result for a parent)
carries the child's id as `task`, with the `correlationId` that the gateway holds for the child,
beside the relation key or keys that the line has (`child`, `parent`), which keep their names. A
line on an event of the parent (a refusal that goes to it, the stop of its children), and a line
that has no child task to name, carries the parent's id as `task`, with the `correlationId` that
the gateway holds for the parent; a line with no child task keeps `child` with no value. A line of
the delegation itself (the mint of a child, a refusal of the request) is on the logger of the task
that delegates: it carries that task's id as `task`, and the child's id only as `child`.

Not each line carries the `correlationId`. The places in the code that write `task` and no
`correlationId` are a closed list, by part and by reason. The counts are of `main` at `adbfd8cfc`:

- The adapter, 6 lines and the lines of 4 functions. One line is a confirm that the worker does
  not wait for; it is on the pod's logger, with the id of the confirm. 4 lines of a session pod's
  loop name the task that ended, and the loop has the pod's logger. One line is the failed run of
  a pod in `main`, which has the pod's logger and the id that the pod started with. The 4
  functions make a logger with the task id and no key of an envelope: `loop`, for an offer that
  the worker declines; `Run`, for a one-task pod and the first task of a session pod, before the
  fetch of the envelope, and for the lines of the bus connections of a one-task pod, which keep
  that logger after the fetch; `subjectLog`, for a message that the task watcher of a session pod
  skips, with the id of the task that the subject names (the line of a submission for another
  session adds the keys of its envelope); and `startLogger`, for a pod that starts with a task:
  the lines that `main` writes before `Run`. The count of this part is of `main` at `581568654`
  and the change that added `subjectLog` and `startLogger`.
- The dispatcher, 13 lines outside a submission, where it has a subject, a payload, a lease key
  or a holding, and no envelope: an accept that no live offer waits on, a renewal for a task that
  is not confirmed to this pod, 4 lines of the lease sweep, the 5 lines of a renewal for a task
  that this process does not hold, and the 2 lines of a read of the stop stream for a task that
  this process holds. Each carries the task id, the profile and the tier. The 2 lines of the stop
  read also carry the `correlationId` that the holding keeps; a new holding has none for the
  moment between its reservation and the write of its id, and a read in that moment gives lines
  with none. That read is one for a profile and a task id, and its lines carry the tier of one
  holding of that id. The count of this part is of `main` at `581568654` and the change that
  added the 2 lines of the stop read.
- The gateway, 55 lines. On 6 lines the read or the lookup of the conversation's record failed, or
  the record is retired. 3 lines of the relay hold one inbound event and no record; the
  correlation id of an inbound envelope is the sender's word and is never logged as the task's.
  18 lines are from sites that read no session record: the line of a kept note on a rating, the
  line of a recorded proposal and the 7 lines of its answer and its write, 4 lines of the notifier
  for a post with the rated id that it answers, 4 lines of the edit of a running task's line and
  of the post of a rated answer, and the line of the reply to a trigger submission. 4 lines of a
  trigger run's mint loop come before the run's correlation id is minted. 7 lines are on the
  logger of an adapter, 5 on the doors' own and 2 of a chat adapter for the Stop button of a
  task: an adapter reads the gateway's records only through the calls that the gateway hands it,
  and none returns the id. 17 lines of the chat adapters carry a rated id: 15 are rating lines,
  where a rating comes from a button that carries the rated id alone, and 2 are the edit of a
  rated message, which the adapter gets with its rated id. The adapter holds no record. At run
  time, each other line of the gateway that carries `task` has the `correlationId` only when the
  gateway holds an id for the task: a lookup that misses, an entry from before the id was recorded
  or a pod with no annotation gives a line with no `correlationId`. The count of this part is of
  `main` at `daa751768` and the change that gave the task id to the lines that have it in hand.
- The library client (`a2a/lib`), 8 lines. The client writes on the logger that its process gives
  it, so its lines are in the log of each process that opens it, the gateway, the dispatcher and
  the adapter among them. 3 lines of the fold of a task's stored events and 3 lines of the replay
  behind it get the task id from their caller, and no correlation id. 2 lines hold an envelope
  whose writer disagrees with its subject, in the read of the newest message of a subject and in
  the delivery of a subscription. The correlation id of a stored or a delivered envelope is its
  writer's word and is never logged as the task's. One more line of the client carries both keys
  on a logger with no task key: the line of a publish whose writer disagrees with its subject
  holds the envelope that the process itself made. On the logger of a task, each of the 9 lines
  has the keys of that logger alone. The count of this part is of `main` at `c3545fd14` and the
  change that gave these lines the task id.

The source test of each part (`taskkeys_test.go` in `a2a/worker-adapter`, `a2a/dispatch` and
`a2a/gateway`) holds these lines as closed lists, and it is the home of the single lines. The
test of the library client (`tasklog_test.go` in `a2a/lib`) holds these 9 lines of the client by
name: a line that loses its key fails it. It keeps no list of the other lines of the client.

The source test of the gateway also names functions that work on one task: they delegate for it,
start, steer, cancel, stop, heal or wake it, write a notice on its line in the chat, draw a mark on
its ask, build its scope clusters page, or write a line of its scheduled report. Each line
of a named function carries the task id, but for 2 lines, which are a closed list: the refusal of
a session turn before the gateway records or publishes its task, and the record write after the
heal of the tasks that a stop cancelled, which is for each of them. The test holds 12 lines of
other functions by name, each with no `task` and its reason. 2 lines refuse a turn before a task
exists for it. 3 lines are a board press of a chat adapter, which is for each task of its row;
the ids are under `tasks`. 7 lines of the relay are for a batch of events of one conversation,
which can hold events of more than one task; they carry `session`. The counts are of `main` at
`270229406` and the change that added these lists. The named functions and the 12 lines are the
ones that a read of the gateway's lines about a task found. The test also holds each line that
passes `otherTask` or `tasks` among its own arguments as a closed list: 4 lines with `otherTask`,
13 lines of a board row with its ids under `tasks`, and 5 lines where `tasks` is a count of
tasks. 2 more lines of a delegation (`delegation refused` for a batch that is too wide,
`delegation ignored` for a malformed request) get that count through a helper, and the list does
not hold them. This count is of `main` at `daa751768` and the change that added this list.

The source test of the gateway also reads each function of the package that names a task id: its
source has an identifier `taskID`, or a field or a method `TaskID`. Each log line of such a
function carries the task id, but for a closed list by reason, and a new line with no task id
fails the test. The list has 66 lines: the 2 lines and 8 of the 12 lines of the paragraph above
(the refusal of a profile task and the 7 lines of the relay), and 56 lines in five classes. 20
lines are for an inbound message for which the function holds no task id at that place: the
gateway or a door drops, refuses, queues or fails the turn, answers it with no task, or has not
minted its task yet. The wait of a door gives it no id for a message that started nothing; when
the gateway minted a task and did not publish it, the note of the door's line names that task in
its text. 5 lines are a stop, a cancel or a mark that changes no task: the gateway or a door
refuses or drops it, or it names a task that the record does not hold; the id of that task, or of
the turn that runs in its place, is under `otherTask`. 5 lines drop a rating before the gateway
admits its sender or reads its ids. 22 lines are of the conversation's record, of its session or
of a pod, and are not for one task; one of them is the line of the read route's probe when the
probe is about no task, or when the read of its conversation failed and no record says its task.
On 4 lines the thing that holds the task id is not read at that place: the proposals bucket or
the proposal of an answer, and the trigger ingress's own subscription. A line that takes its keys
as a list has the task id when its list has it. A line on a logger that a caller hands down has the
keys of that logger, and the test holds that such a logger is made with the task id. The test
reads names: it does not read a function that holds a task id under another name only, and its
comment has the forms of a line that it does not see. The counts are of `main` at `daa751768` and
the change that gave the task id to the lines that have it in hand.

A line of the adapter for a dispatch message that it cannot decode or refuses as malformed, and a
line of the dispatcher for a delivery off a non-submission subject, or for an accept, a renewal or
a stop record that it cannot parse, is not for a task and has no `task`. The adapter's model
gateway proxy lives as
long as the pod. It writes the lines of a model call (the call, a call that failed, an answer
that sent nothing for too long, and the line of its HTTP library for a read of the answer that
failed) on the logger of the task that runs when the call starts, in each kind of pod: a pod of
one task, a session pod with reuse, a warm pod and a profile worker. So these lines carry `task`
and the `correlationId`, also when the call ends after its task. A model call that starts while
no task runs is not for a task and has no `task`. The proxy's stop line and the lines of its HTTP
server, which holds no call of a task, are lines of the pod and have no `task`.

The adapter gives the NATS library five lines at the dial of a bus connection, each for the raw
connection: a refusal by the bus, another asynchronous error of the library, and the drop, the
return and the last close of the connection. They are on the logger that the dial has, for as
long as the connection lives. The library client that the same dial opens writes its lines on
that logger (`a2a/lib/client.go`), and what follows holds for its connection lines too. A profile
worker opens a connection for each task with the logger of that task, so there the five lines
carry `task` and the `correlationId`. A pod of one task dials with the logger that `Run` makes for
its task before the fetch of the envelope. Its connection lives as long as its task, so there the
five lines carry `task`, and no `correlationId`. Each other connection is opened with the pod's
logger, and its five lines are lines of the pod and have no `task`. The pod connection of a
profile worker reaches no subject of a task
([`spec-subagent-profiles.md`](spec-subagent-profiles.md)). A warm pod dials with no task. A
session pod with reuse runs each later task on the same connection, so the id at the dial is the
id of the first task only. On a dial with the logger of a task, the library client passes no task
key and no correlation id of its own, so no line has a key two times. On a dial with the pod's
logger, the 9 lines of the client that the list above names carry the task id of the line itself.

The write-permit design ([`unattended-write-permit.md`](unattended-write-permit.md)) has a row for
the broker's line of an admitted unattended write. That line and the record of this document must
be one record; the keys follow one decision. A route that another design opens to a profile writes
the same record.

The requester keys follow
[`audit-logging-user-attribution.md`](audit-logging-user-attribution.md).

### The activity of a task

Decided by bnaylor on 2026-11-26
([#7308](https://github.com/gke-labs/kube-agents/issues/7308)): one line for a tool call.

The adapter's per-tool line is the one line for a tool call. The hooks design
([`profile-worker-hooks.md`](profile-worker-hooks.md)) owns its source and its fields; this design
owns its task keys and how it ships. This line is the trail of this design, and the adapter copies
no activity entry to stderr.

Rows 2 and 3 of the hooks design give the line, which that design calls the per-tool record. The
adapter writes it at the start of a tool call and at its result, with the task keys of the task's
logger, a call id, the tool's name, the status, the duration that the adapter measures (on the end
line), the label `reportedBy` with the value `worker`, and the skill's name when the tool is the
harness's skill tool. The line holds no result, and no tool input apart from that skill's
name and, for a failed `read_file`, the path it asked for when it lies under the persona or the workspace (`other` elsewhere) and the failure's class. It ships as each adapter line does: stderr and the node log agent, with the keys of "The task
keys".

The activity entry stays on the bus, and this design does not change it.

A web search of the model is no tool call of the worker: the model provider runs it, so it has no
per-tool line. A core-agent turn whose model responses name search queries gets one line when
its result arrives, with the message `web searches in the turn`, the task keys of the task's
logger, the count `webSearches`, `content` with the value `untrusted`, and the label `reportedBy`
with the value `worker`. The count is the harness's reading of the responses (the query list of
their grounding metadata), and the same count is on the turn's `usage` part when the turn has
one. A turn that is stopped before its result gets no line and no count, as it gets no token
counts. The line holds no query and no result. A turn whose model route refused a request that
carried the search gets one more line, with the task keys and a fixed message that says that
the harness sends the rest of the turn without the search.

What the trail is and is not:

- It is the worker's own word. It has the trust of the platform's tool record, and it is not an
  audit record. It does not use the `audit_event` key, so no reader takes it for one.
- The answer of bnaylor to question 4 has a condition: "It's the worker's own word, so label it
  that way and keep alerts and gates off it."
  ([the answer of 2026-12-11](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7629509104)).
- Its source, a result and an event from a hook are questions of the hooks group
  ([#6671](https://github.com/gke-labs/kube-agents/issues/6671)), not of this document.
- A script run has its own line and no activity entry.
- The Admin Console reads audit records from the platform agent's namespace. Profile work does
  not show there under this proposal (question 5).
- By the rule of "Who can read these lines", a log read by the profile role does not return the
  lines of this trail.

### Who can read these lines

Decided by bnaylor on 2026-11-26
([#7308](https://github.com/gke-labs/kube-agents/issues/7308)): a log read by the profile role does
not return the container logs of the profile namespace or of the platform namespace. The lines of
this document are in those logs: the adapter's lines, its copy of undecoded harness output, and
the failure reasons.

- The broker already rewrites the filter of a logging read, on the exec route and on the Cloud
  API relay, to drop the entries of an excluded cluster. The same rewrite is the means of this
  rule for a `gcloud logging read` of the profile role. A `kubectl logs` cannot take a clause,
  so the broker refuses one in either namespace. A worker whose `kubectl` goes through
  `kube-proxy` reads a container log as a request for the `log` subresource, and the task
  credential gate of `kube-proxy` refuses that request in either namespace. These are the three
  routes that give the profile role a log read, and a conformance row holds each: the rows of the
  two broker routes run the rule, and the row of the `kube-proxy` route holds its wiring, with the
  rule's behaviour in the Go tests beside the gate.
- A duty that must read the install's own logs gets a grant of its own.

The broker-surface design ([`profile-broker-surface.md`](profile-broker-surface.md)) grants the
Logging read of the Cloud API relay to each profile, a fourth route with a log read. This rule
applies to that route also.

### What the platform has and this proposal does not give

- Spans for each tool call and each MCP call, and the user and session attributes on them. They
  need spans from inside the worker.
- The arguments and the result of a tool call in a record.
- A record for each message.
- A record for each approval request and answer.

Spans come from the gateway and the dispatcher only ("Task spans"), not from the bus client
library and not from inside a worker, as question 2 decided; [`spec-nats-deployment.md`](spec-nats-deployment.md)
says so.

### The dispatcher's metrics port

The dispatcher serves its task counter and duration on a metrics-only listener, port 9098
(container port `metrics`, `A2A_DISPATCHER_METRICS_PORT`), beside its probes on 8080. The chart
scrapes it with `<name>-a2a-dispatcher-monitoring` (and `<name>-dispatch-metrics` for the
Prometheus and VictoriaMetrics operators). The listener binds every interface, so the operator
renders a fence on the dispatcher's pods, `<name>-a2a-dispatcher`: ingress from `gke-gmp-system`
on 9098 and nothing else, as the A2A gateway's own fence does for its metrics port. It renders
wherever the dispatcher's Deployment does, a refused or Degraded PlatformAgent included. With
`monitoringScraperNamespace`, the chart's `<name>-disp-mon-netpol` admits that namespace on 9098
too. Egress is not fenced.

The counter is `kubeagents_a2a_dispatcher_task_ends_total` by `profile`, `tier`, `kind` and `end`.
`end` is `finished` for the worker's final renewal, and for the ends the dispatcher writes,
`failed_deadline`, `failed_lease`, `failed_no_worker`, `failed_queue_timeout` (no slot or ready worker
took it before its queue timeout), `failed_other`, `canceled` and `rejected`.
The health rule, `KubeAgentsProfileTasksFailing`, reads the `failed_` ends over every end, for each
profile. The split of `finished` is `kubeagents_a2a_dispatcher_task_worker_states_total`, by
`worker_state`: the state field (`state`) the worker sets on its final renewal, the worker's own
word. The field is optional in both directions, a final renewal without it counts as `unstated`, and
no alert, gate or breaker reads it.

### Task spans

The A2A gateway and the dispatcher export spans over OTLP/HTTP to the collector that the agent's
own pod exports to: the operator resolves it with the same ladder and sets
`OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` on both pods, or
`OTEL_SDK_DISABLED=true` when the cluster has no collector, with `OTEL_SERVICE_NAME`
`<name>-a2a-gateway` and `<name>-a2a-dispatcher`, the names their spans are found under. No profile
worker exports a span.

- The gateway's span, `a2a.gateway.submit`, is its publish of a profile task's submission. It writes
  its W3C trace context into the envelope's `traceparent`.
- The dispatcher's span, `a2a.dispatch.delivery`, is the first delivery of that submission. It
  continues the gateway's trace and ends when that delivery's handling returns: at a queued or
  refused answer, or, when it hands the task off or adopts it, once the task settles or the
  dispatcher stops. A queued submission comes back every retry delay; a later delivery records a span
  only when it ends the task. Any end the dispatcher writes before a worker holds the task is on a
  delivery span.
- The dispatcher's span `a2a.dispatch.task` is a held task's run, from its worker's confirm (or
  first renewal) to its end, recorded when it settles. Its parent is the span of the delivery that
  handed the task off or adopted it, when that delivery recorded one: the first delivery's span. A
  later delivery records no span when it hands off or adopts, so the task span is then under the
  gateway's `a2a.gateway.submit` span, or, when the envelope has no `traceparent` (for example, one
  from an older gateway), a root trace of its own. The `task` key joins such a span to the task's
  others.

Each span carries task keys of "The task keys" under one name each: `task` (the task id), `profile`
and `tier`, beside the submission kind (`kind`); a span that ends a task also carries its end (`end`,
the counter's values). The trigger's name and origin (`trigger`, `triggerOrigin`) are on the gateway's
submit span and the dispatcher's task span for a task whose grant binds a trigger; a user schedule's
run binds none and carries neither, and a delivery span never does, since admission reads the
trigger after it starts. The task span also carries `jti`, the id of the credential-proxy credential
its worker was confirmed with, when the worker got one. A task adopted after a dispatcher restart
has a task span with neither `jti` nor trigger. No span carries the `correlationId`, though the
gateway and the dispatcher hold it: the broker's record, built from the task credential, has none,
so the task id is what joins a span to it.

The egress rule is a rule of the gateway's egress policy, `<name>-a2a-gateway-egress`: TCP 4318 to
the pods of the collector's namespace, the namespace the operator reads from the endpoint's host
(the second label of `<service>.<namespace>`, the form the agent's own collector rule reads). When
export is off, or the host has no in-cluster form, the policy has no such rule. Only the HTTP port
is opened, since the exporters speak OTLP/HTTP alone; a collector whose pods serve OTLP/HTTP on
another port gets no spans, as for the agent's rule. The dispatcher needs no rule: its egress is not
fenced ("The dispatcher's metrics port").

## The open fact

Does the node log agent ship the stderr of a profile pod? Answered on 2026-11-26: yes. A JSON
line of the adapter arrives as a `jsonPayload`.

The read was of Cloud Logging, on a GKE test install. The cluster's audit log shows warm worker
pods made there for the built-in `tse` profile on 2026-11-11 and for the built-in `cluster`
profile on 2026-11-13. On 2026-11-13 the install ran a build of `main` of 2026-11-09 with the
changes of two pull requests. The log has lines of the `worker` container of the profile
namespace. The read printed the shape of the newest of them, which are from one `cluster` pod at
its start: each is from stderr and has a `jsonPayload`. The keys are in the payload as the
adapter writes them: `msg`, `level` and `time`, and the keys of the line, for example `profile`,
`tier`, `pod` and `oneShot` on the line that a worker writes at its start. The read printed the
names of the keys only, and no printed line is a line of a task.

What follows:

- The log row needs no new object. Option A's path for a log line exists.
- A filter in Cloud Logging on the namespace and the container can then find a line by
  `jsonPayload.msg` and read one of its keys. The per-tool line of the hooks design is read the
  same way when the adapter writes it, for example its field for the skill's name.

The limits of the answer: it is from one install on GKE. The read did not check the cluster's
version, its logging settings or its log sinks. An install that turns workload logs off, or that
excludes the profile namespace from its sink, has no such line in Cloud Logging. Two earlier
reads, on two test installs of release 0.38.0, found no line from a profile namespace, because
no profile worker pod ran there in the two days of the read.

## What stays out

- Usage measurement: the usage counters and their poller, the chat metrics, the outcome counts
  and the attribution tag.
- The hook and plugin mechanism for profile workers (#6671; its design is
  [`profile-worker-hooks.md`](profile-worker-hooks.md)).
- The sidecar, the plugins and the hook of the platform agent's pod. They stay until that pod
  retires.
- A collector of our own, and a change of the endpoint ladder.
- Dashboards, and the delivery of results to chat.
- Any change of code. This document changes none.

## Questions

For the security approver:

bnaylor decided questions 1, 2, 3 and 6 on 2026-12-09
([the answer](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7560592123)),
questions 4 and 7 on 2026-12-11
([the answer of 2026-12-11](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7629509104))
and questions 5 and 8 on 2026-12-16
([the answer of 2026-12-16](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7780646445)).
Each of the eight states its result. Two more points were open for the decider in the text.
bnaylor decided both on 2026-11-26
([#7308](https://github.com/gke-labs/kube-agents/issues/7308)): one line for a tool call ("The
activity of a task"), and the scope of log reads ("Who can read these lines").

1. The issue asks for telemetry that the operator declares for each profile. Option A is the
   design in place of that: no new network rule, exporter or scrape in the profile namespace, with
   the losses of "What the platform has and this proposal does not give".
2. Spans (open question 6 of the inventory): spans come from the gateway and the dispatcher only,
   with one egress rule from those two to the collector (the gateway's alone in the end: the
   dispatcher's egress is not fenced, "Task spans"). The two other choices are not taken: no
   spans, and spans from inside the worker with an exporter and an egress rule in the profile
   namespace.
3. The broker's record is the record of authority for profile work, and it also gets a record
   on the version-control route, the MCP relay and the audit-report store. The keys of that
   record are question 7.
4. The per-tool line is the trail on stderr, and it is the worker's own word. The answer of
   bnaylor: "yes, with the same condition as last time. It's the worker's own word, so label it that
   way and keep alerts and gates off it."
   ([the answer of 2026-12-11](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7629509104)).
   The decision on one line for a tool call makes it the only trail, and row 2 of the hooks design
   is the same question. The other choices are no trail outside the bus, or an exporter on the bus
   (option C).
5. Does the Admin Console show profile work in this group? Recommendation: no; later, from the
   broker's record. The answer of bnaylor: "Part B: yes to B."
   ([the answer of 2026-12-16](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7780646445)).
   Part B of [the question list](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7738654464)
   had this recommendation for this question: no. We build no Admin Console view of profile work in
   this group.
6. The scrape is a scrape of the dispatcher, which gets a metrics port; a profile pod gets no
   scrape target. The split of "finished" into completed and failed is by a state field on the
   last renewal. The row "Metrics" of the proposal has the rules of the split.
7. The keys of "The task keys" are the right set, and the trigger's name can be a key of a log
   line. The task credential gets no `correlationId` claim now: the `jti` joins.
8. Is the retention of the log bucket sufficient for a line of profile work, with no rule of our
   own? Recommendation: yes. The answer of bnaylor: "Part B: yes to B."
   ([the answer of 2026-12-16](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7780646445)).
   Part B of [the question list](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7738654464)
   had this recommendation for this question: yes. The retention of the log bucket stays the one
   rule for these lines.

## Done when

The security approver confirms this list in this document.

Confirmed by bnaylor on 2026-12-16
([the answer of 2026-12-16](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7780646445)):
"Part A: yes to all". Part A of
[the question list](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7738654464) asked
if the approver confirms the eight lines other than the second, as they are on `main`. The eight
lines have the words that they had at the time of the question. The one condition of that answer
is on a row of the hooks design ([`profile-worker-hooks.md`](profile-worker-hooks.md)). The first
sentence of the second line has its wording by the answer of 2026-12-15, and its second sentence
is a decision of the assignee of #6674 of 2026-12-18. Both records are below the list.

For #6674:

- Each signal of the platform agent's pod has a decision in this document: a profile
  counterpart, or "not needed" with a reason.
- Each log line of the adapter, the dispatcher and the gateway for a task carries the task id,
  and the `correlationId` on each line but the ones that this design lists with their reason,
  each under one name, and each broker record carries the task id, with a test for each part. A
  log line for a task is a line at which the task id of that line is in hand.
- A call of a profile task on each broker route that the profile role reaches has a broker audit
  record with keys for the profile and the task, with a test.
- The adapter writes the per-tool line of the hooks design with the task keys, and copies no
  activity entry to stderr, with a test. No alert and no gate reads the line.
- The gateway and the dispatcher export a span for a task and its hops, and their egress rule is
  named here.
- The dispatcher exports a task counter by profile, tier, kind and end, and one health rule reads
  it. No alert and no gate reads the split of finished into completed and failed.
- The NetworkPolicy of the profile namespace has no new rule.
- The open fact has an answer from an install where a profile worker pod ran.
- A log read by the profile role does not return the container logs of the profile namespace or
  of the platform namespace, with a conformance row.

Decided by bnaylor on 2026-12-15, on the wording of the first sentence of the second line
([the answer of 2026-12-15](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7742652468)):
"R1, P2, R4, R7, R3: yes." Row R3 of the question asked if this wording of the line is right. "The
task keys" has the list that the line names.

Decided by the assignee of #6674 on 2026-12-18, on the second sentence of the second line: a log
line for a task is a line at which the task id of that line is in hand.

Decided by bnaylor on 2026-12-16, on the reading of the third line
([the answer of 2026-12-16](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7780646445)):
"Part A: yes to all". The one condition of that answer is on a row of the hooks design. Part A of
[the question list](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7738654464)
said that the broker refuses some requests before a route, and asked if such a request is outside
the third line when it has no verified credential. The answer is yes: a request that the broker
refuses before a route, and that has no verified credential, is outside the third line. The
question gave this reason: the broker takes each key of the record from the verified task
credential ("The task keys"), so such a request has no key for a record. The question did not ask
about a request that the broker refuses before a route with a verified credential.

A request with a verified credential that the broker ends before a tool runs is outside the third
line too, with one exception. A request that the route list of a verified task credential refuses
has a broker audit record with the keys for the profile and the task, and with the rule that
refused it. The security approver reviews the change that writes this record.

What these lines need from other work: the broker lines and the log-read line change
`credential_proxy.py`. The per-tool line
of the hooks design ([`profile-worker-hooks.md`](profile-worker-hooks.md)) is in the adapter with
the task keys of "The task keys" (question 7).
