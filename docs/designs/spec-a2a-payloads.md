# A2A payload spec (a2a-jetstream/0.4)

- **Author:** @bnaylor
- **Date:** 2026-08-24
- **Status:** draft for review
- **Supersedes:** the demo protocol (`a2a-jetstream/0.1`). 0.2 was this doc's
  pre-amendment draft, never implemented; 0.3 added the ratified `authority` rules; 0.4
  moves the addressee into the task subjects, which is what makes connection-time
  authorization expressible on the task plane. Amended 9/9 without a version bump: the
  supervisor gets its own task subject, the identity half of the consumer rule flips
  to subject-derived identity (the Verified identity section), and - once the capability
  envelope armed later the same day - the authority half flips too, so `authority.grants`
  becomes decision-grade by resolution (the Authority section).
  Amended 10/8, again without a version bump: the chat message schema (the Chat messages
  section), a DataPart layout for chat renderers that adds no kind and no envelope field.
  Amended 10/21, again without a version bump: the library's held subscriptions (#3655),
  which hold each delivery for a task's life and expect redelivery, are outside the
  at-most-once rule (the `envelopeId` row and assertion 5).
  Amended 10/22, without a version bump: a new task for a profile is submitted on its own
  subject, `a2a.tasks.{profile}.{tier}.{kind}.{taskId}.submit`, so the dispatcher's
  durables never see a follow-up (the Subjects section; the design is #3660).
  Amended 10/28, without a version bump: that subject is now
  `a2a.submit.{profile}.{tier}.{kind}.{taskId}`, on its own stream, so that only the operator
  can make a consumer on profile submissions (#4121).
  Amended 10/28, without a version bump: the library's deferred-ack subscriptions, which
  leave each delivery for the caller to settle and give back what it hasn't on a stop, are
  outside the at-most-once rule too (the `envelopeId` row and assertion 5).

## Purpose

This document defines the wire protocol for agent-to-agent messaging over NATS JetStream:
the envelope, the payload schemas, the task lifecycle, and the topic namespace. It is the
contract the stage 1 client library implements. The doc ends with the conformance
assertions that library must pass.

The demo protocol worked, but it smashed A2A semantics together with NATS-native message
shapes in one flat structure. This spec is where that stops. The fix is a layering rule,
not a new protocol - the envelope is ours, the payloads are standard A2A, and neither layer
reaches into the other.

Companion docs: the NATS deployment spec owns stream provisioning, accounts, and
connection-time authz. The chatops gateway design owns what a user session is. This doc
defines subjects and retention classes. (Both docs landed 8/24; the layout here won the
reconciliation, and the deployment spec binds to these subjects.)

## A2A schemas or NATS-native shapes?

This decision has gone back and forth twice, so it gets an actual argument here rather than
an assertion, plus the conditions that would flip it.

The two candidates:

- **A2A** (Linux Foundation, currently 1.0): task state machine, typed message Parts,
  taskId/contextId correlation, agent cards, streaming status and artifact events.
  Designed for HTTP/JSON-RPC, but the object schemas are transport-independent.
- **The Synadia agent protocol** (currently 0.3): NATS-native request/reply against a live
  harness. Verb-first subjects, discovery via `$SRV`, prompt in, typed chunks streamed
  back, empty-payload terminator. Simple and idiomatic.

The Synadia protocol is good at what it is for: talking to a harness process that is alive
right now. There are four things it does not have. The bus needs all four:

- **Durability.** It runs over core NATS request/reply. Status is answered by asking the
  live agent, so if nobody was subscribed, the answer is gone. We want status answered by
  stream replay, because replay is also the audit trail. This is probably the single
  biggest reason to not build the interior on it.
- **A task lifecycle.** Its stream protocol is a 60-second inactivity timeout and an
  empty-message terminator, and lost chunks are undetectable by design (the spec says so
  plainly). Fine for an interactive prompt. Not fine for a task that runs for an hour and
  needs a durable terminal state.
- **Typed payloads.** Prompt text plus base64 attachments. Agent-to-agent handoffs need
  structured data - there is decent evidence that unstructured narrative handoffs degrade
  downstream task feasibility badly compared to schema-constrained ones
  ([arXiv:2607.18265](https://arxiv.org/html/2607.18265v1) measured roughly 48% vs 96%).
- **Correlation across hops.** There is no identifier that survives one agent asking
  another agent to do something. Our whole audit story is "one identifier spans the user's
  question, every hop, and the change it caused."

A2A has a named construct for each: durable status/artifact update events, the task state
machine, typed Parts (text, data, file), and taskId/contextId. It also has `auth-required`
as a first-class task state, which gave the parked authority work somewhere to land
without a protocol rev. It did not need it (9/9): the capability envelope refuses with a
terminal `rejected` instead, because there is nothing the requester could supply to make
the answer different - `auth-required` promises a retry that does not exist here.

The honest counterargument: adoption surveys consistently show A2A being used at trust
boundaries between organizations, while teams that own all their agents in one process use
their framework's native shapes. If our interior were one process, that logic would apply
and Synadia-native would win. It is not one process. It is multiple agents with
independent lifetimes, a durable audit requirement, and a gateway that will eventually face
external A2A callers. The boundary-driven case is our case.

What we do not get from this choice: A2A ecosystem client libraries, which all assume HTTP.
The bus mapping deviates from A2A-over-HTTP in a few places (noted below), so the library
is ours to write either way. What we get is the object schemas, the lifecycle semantics,
and a gateway edge that speaks standard A2A to the outside world without translation.

**Verdict: A2A objects are the payload layer on the bus. The Synadia protocol survives in
exactly two places** - the harness edge, where the adapter speaks it to the local harness
process, and the presence plane (heartbeats and `$SRV` discovery), which carries no task
payloads and is already Synadia-compatible. Everything between agents is an A2A object in
our envelope.

### What would flip this answer

The decision rests on two claims. Each is falsifiable in stage 1. If either fails we
should flip rather than patch.

1. **Every interior property has a named A2A home.** The test case is the Synadia
   mid-stream `query` chunk: the adapter must map it onto an `input-required` status
   transition, and the reply onto a follow-up Message with the same taskId, as a stateless
   per-task translation. If that mapping needs adapter state beyond the current task, or
   needs new envelope-level semantics, the claim is false.
2. **Extensions stay in the envelope.** If during stage 1 we find ourselves stuffing
   semantics into A2A `metadata`/`extensions` fields because A2A has no home for them
   (beyond routing and trace, which the envelope owns), we have rebuilt the demo's hybrid
   with extra steps. At that point Synadia-native with a homegrown lifecycle is the
   honest design.

And the reverse: the Synadia protocol is 0.x and moving. If a future version grows a
durable JetStream task lifecycle, this argument should be re-run, not defended.

## The envelope

Every message on the A2A subjects is one JSON envelope.

```json
{
  "protocol": "a2a-jetstream/0.4",
  "envelopeId": "env-8f3a…",
  "correlationId": "corr-2b91…",
  "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
  "taskId": "task-77c0…",
  "contextId": "ctx-51ee…",
  "ts": "2026-08-24T17:00:00Z",
  "from": { "session": "worker-brisk-otter", "agentType": "claude-code" },
  "to": { "session": "chatops" },
  "identity": null,
  "authority": null,
  "kind": "message",
  "payload": {}
}
```

**The layering rule: everything below `payload` is a standard A2A object. Everything above
it is ours.** The envelope owns transport concerns - routing, correlation, identity,
versioning. Payloads never carry routing or identity, and the envelope never carries task
content. This rule is what the conformance suite enforces and what the demo protocol
lacked.

### Field rules

| Field                  | Rules                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `protocol`             | Required. Major.minor; bump major on breaking change. Consumers MUST reject unknown majors and MUST ignore unknown envelope fields within a major.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `envelopeId`           | Required, unique per envelope. The dedup key: JetStream redelivery means consumers will see repeats, and this is how the library delivers each envelope to the application at most once. Held and deferred-ack subscriptions are the exceptions: they expect redelivery, held ones recognising it by task id and deferred-ack ones by stream sequence (assertion 5). The dedup window is bounded - an LRU or time window sized to the redelivery horizon (`MaxAckPending` × ack wait, plus margin), never an unbounded set that grows for the life of the process.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `correlationId`        | Required. Minted once by the gateway at the user interaction that starts a task. Copied verbatim on every hop; never re-minted by an intermediary. A task spawned in service of another task inherits its parent's value, and a follow-up or steer to a running task carries the task's original value - the steer is attributed by its own envelope and `authority` block, not by a new correlation. This is the identifier that spans question, hops, and resulting change.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `traceparent`          | Optional. W3C trace context, for OTel tooling. `correlationId` is authoritative; `traceparent` is a convenience and may be re-parented per span.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `taskId` / `contextId` | Required for kinds `message`, `status-update`, `artifact-update`, `cancel`. Optional for `topic-update` (present when a topic write happened in the course of a task - see Topics). Absent for `agent-card`, `agent-closed`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `ts`                   | Required. ISO-8601 UTC.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `from`                 | Required; only `from.session` is a presence rule. Never the source of identity or authority - both come from the subject an envelope was delivered on (Verified identity, below). On an identity-bearing subject `from` MUST agree with the writer the subject implies, and a disagreement is a protocol error, never a re-attribution. Refused on `…supervisor`, `…in` and the directory; on `…events` advisory as shipped - counted, and the envelope still published, delivered and folded - and hard only once an operator sets `A2A_STRICT_EVENTS_WRITER=true`. `from.profile` names the AgentProfile a worker runs as; mandatory (9/9) on the directory, where it is the profile binding. On a profile-addressed executor's events either it or `from.session` may carry the addressee token; neither alone is required. Display reads it; nothing decides on it.                                                                                                                                                                                                                                                                                                                                                       |
| `to`                   | Optional, on every class - nothing requires it to be present. Addresses an envelope to a named session, and consumers on a wildcard MUST ignore envelopes addressed elsewhere. Where it IS present on any task subject it MUST agree with that subject's addressee token. Event envelopes carry no `to`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `identity`             | **Reserved and permanently null** (decided 9/9). Verified identity is a property of the delivery, not a field. See below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `authority`            | Populated by the chatops gateway only. `requester`, `audience` and `via` stay advisory forever: never a reason to admit anything. The one read of `via` that admits nothing but offers a tool is the worker adapter's of a wake's `via.delegate` (#6861), which the gateway's checks on the delegation stand behind. The Hermes bridge reads a session's single platform child's `via.waitCards` (#8909) and holds the turn while the child's kanban cards run, which admits nothing either. The one read of `via` that acts is a refusal: the dispatcher re-checks a child whose parent is an AgentProfile task against the parent's chain and scope the gateway writes into `via` (`profileChain`, `scope`), and refuses one that breaks either or lacks them (#5686). `trigger`, `childScript`, and the run claims under `runClaims`, are claims the verifier checks against the grant. `depth` is neither advisory nor a claim: the gateway stamps it from its own record, and the dispatcher places on it (below). `grants` is decision-grade **by resolution, never by reading it** - it carries a capability reference, and a consumer hands that reference to the verifier rather than trusting the block. See below. |
| `kind`                 | Required. Enum below; selects the payload type.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `payload`              | The A2A object, per kind.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

One rule spanning three fields: `correlationId`, `taskId`, and `contextId` are minted as
opaque random tokens and MUST NOT embed backend identifiers, thread titles, emails, or
any user content. They are the identifier class that escapes the pseudonymization rule
(they ride every subject and every envelope in the clear), and they stay clean by
construction, not by redaction - a `corr-{threadTitle}` would quietly put labelled
content on the bus.

### Reserved fields: `identity` and `authority`

Reserved in 0.2 as two names, so that filling them later would not be a protocol rev.
One of them is now decided the other way.

- `identity` stays **null, permanently** (decided 9/9). The
  verified identity of a publisher is the principal the subject implies - NATS enforces
  publish permissions at the connection, the server cannot stamp an identity into a
  message (measured, 8/24), and any identity bytes a publisher can set are advisory by
  definition, which is the property being refused. So the library exposes verified
  identity as a property of the delivery, never as a field it parses. The rules are in
  the Verified identity section below.
- `authority` carries a _reference_ to an attenuating capability held in KV - who
  originally asked, what scope they hold, what this hop is permitted to do, each further
  hop never wider than the one before it on any axis (equal is allowed) - per the capability envelope design
  (`docs/architecture/09-capability-envelope.md`): no token format, nothing signed in the
  envelope, the message carries a lookup id. The A2A `auth-required` task state is
  reserved alongside it. **Armed 9/9**; the Authority section below states the rule.

Rules (**amended 8/24**, ratified from the gateway design; **the identity half flipped
9/9**, **the authority half 9/9 as well, once the envelope armed**): `identity` MUST NOT
be populated by anyone, and an emitter that populates it is non-conforming. `authority`
is populated by the chatops gateway at ingress and by nothing else. Consumers MAY decide
on the **subject-derived identity** of an envelope on the task plane, under exactly the
conditions the Verified identity section states, and MAY decide on `authority.grants`
under exactly the conditions the Authority section states. Neither `requester` nor
`audience` is ever decision-grade (the separate `runClaims.requester` is a claim the
verifier checks, below), and libraries MUST pass the whole block through
untouched.

### Authority

`authority.requester` and `authority.audience` **stay advisory permanently**, for the
same reason `identity` stays null: nothing stops a bus client from inventing them, so a
consumer that authorizes on them is authorizing on attacker-supplied bytes. They are the
audit trail, and they are pseudonymized. No conformance assertion may be written against
them, and one written that way is a bug in the test.

`authority.grants` is different, and the difference is the whole design. It carries a
reference and nothing else:

```json
"grants": { "capability": { "key": "root.task-9f3c…", "revision": 412 } }
```

The tier and the scope are **deliberately not on the wire**. Putting them there would let
a consumer authorize on content it did not verify, in the shape that looks most like
working code - and that is the one thing 09 forbids.

`authority.via` (added 10/5) is attribution of a third kind: `{"taskId": "...", "session":
"..."}`. On a task the gateway minted on a session's request, it names the session turn that
asked and that turn's session. On the wake-up turn after it, `taskId` is the minted task whose
end woke the session (not the turn that asked), and `session` is still the session that asked.
Like `requester` and `audience` it is populated by the gateway only and advisory; absent on a
task a human turn started. On a child whose parent is an AgentProfile task (#5686), `via` also
carries the parent's `profileChain` (the waiting profile tasks above the parent, nearest last) and
its `scope`. The dispatcher reads those for one purpose, to refuse: a child whose `session` names a
profile it dispatches is refused when it lacks `scope` (an older gateway's, which never checked),
when its profile is already on the chain (the chain's head may start one child of its own
profile), when the parent's scope is a project's (`project/<id>`, #6667: a project task runs no
child), or when its target lies outside the parent's scope. Nothing reads `via` as a reason to
admit a task. The worker adapter reads a wake's `via.delegate` (#6861) only to decide whether to
offer that wake the delegate tool. It grants nothing the gateway doesn't check again: every
delegation the wake asks for meets the gateway's checks as any turn's does.

`authority.trigger` (added 11/11, #4685) is the unattended trigger that submitted the task:
`{"name": "schedule/compliance-audit", "origin": "builtin", "stream": "compliance-audit"}`.
`name` is `schedule/<name>` or a bare trigger source, `origin` is `builtin`, or `migrated`
(#9880: a migrated schedule's run, `schedule/<name>` with no `stream` or `script` and no run
claims; the gateway admits one only behind the migrated-run checks in
[`scheduling-on-profiles.md`](scheduling-on-profiles.md) §3). A user's schedule runs at its
creator's tier and carries no trigger. `stream` is
the report stream the grant binds, absent when it binds none. A stream is only ever the
schedule's own name: `schedule/<stream>`, nothing else. `script`, absent on a prompt run, names
the profile script a built-in schedule's run executes (#5622): a DNS-1123 label, never a path,
and only on a `schedule/<name>` trigger. The block is read strictly: a key twice,
a key that matches `trigger` or one of its fields only under case folding, or a null inside the
trigger is refused. The gateway writes it
on a trigger's submission and nowhere else; it is absent on every other task. It is a claim,
not authority: the dispatcher passes it to the verifier with `profile.run`
(`capability.TriggerFromAuthority`), and the verifier permits only when it equals the trigger
the grant itself binds, both ways (a trigger the grant lacks, and a grant trigger the block
omits, are each refused). Only then does the dispatcher copy it into the task's
credential-proxy credential, where the broker reads it ([`scheduling-on-profiles.md`](scheduling-on-profiles.md)).
A block whose `trigger` is present but malformed is refused at admission, never read as none.
The run claims sit beside it in one `runClaims` object, under the grant's own keys: `requester`
(`{backend, subject}`), `interactive` (a JSON boolean) and `scheduledRun` (`{origin, schedule}`),
read as strictly
(`capability.RunClaimsFromAuthority`) and refused at admission when malformed. They are claims
too: the verifier holds each equal to the grant's, and the dispatcher copies them into the
credential-proxy credential only when the verifier's answer carries `runClaimsChecked`. An older
verifier's permit runs the task without them (#5624, Track 7). So does a block with no
`runClaims` against a grant binding some, as an older dispatcher's request carries none: the
verifier allows it on everything else, without `runClaimsChecked` (#7733), rather than refuse
every claimed run on an install that skipped or rolled back past the release that forwards them.
A block naming some claims that differ from the grant's is still refused, and so is a block naming none against a grant binding a scheduled run, since that claim restricts rather than grants. The gateway is the one writer, and
only once `A2A_MINT_RUN_CLAIMS=true` arms it (off by default; the operator renders it only for
`spec.harness.tuning.runClaims: true`, and only while the gateway and broker images pass its version guard): on a
profile task a verified human's turn starts, through a chat backend or the eval-only inject door,
it writes `requester` (the turn's backend and the sender's membership pseudonym: the id normalized
per backend, lowercased on Google Chat and Teams, then install-salted, the key tier membership and
the allow lists use. It is not the block's own `requester.subject`, the audit pseudonym of the raw
id that the audit join keys on, and nothing compares the two), and `interactive: true` on that turn's own root task alone, never
on a child (a delegation from a session, a wake or a profile task). A trigger's run, and every task
below one, carries none (a user schedule's run, which binds no trigger, and every task below it carry the creator as
`requester` and the schedule as `scheduledRun`, never `interactive`, #5624), and so does a turn through the A2A doors (their callers reach the door
through a program and are admitted under a rule of their own, so they mint nothing until a decision
admits them) or the console (its users share one author). The task's grant binds the same values, from the one place the gateway works
them out, so the verifier's comparison holds. Unarmed, the block has no `runClaims` key.

`authority.depth` (#9355) is a profile child submission's delegation depth: 1 for a top-level
task's child, 2 for its grandchild, and no key on anything else. The gateway writes it in
`startTaskWith` from its own record of the chain (the parent's recorded depth plus one),
overwriting whatever block it was handed, and never from anything the submitting task sends: a
`delegate` request naming a depth is refused whole. It is not in the grant and the verifier doesn't
check it. Its one reader is the dispatcher's reserve placement (`capability.DepthFromAuthority`),
which lets a scheduled chain's grandchild take the last shared slot its children may not. A block
without one (an older gateway's), with less than 1, or that doesn't parse reads as 1. The
attribution a later task inherits leaves it out.

`authority.childScript` (#8282) names the one profile script a script child's `read` grant runs: a
string, the name of an entry in the child profile's `spec.scripts`. It is read as strictly as
`trigger` (`capability.ChildScriptFromAuthority`): a key twice, a case-folded match, a null or an
empty or malformed name is refused, never read as none. The dispatcher's admission reads it, and
admits a script child only at the `read` tier, on a child submission with a cluster target, in Job
mode, and never beside a trigger. It puts the script on the credential-proxy credential only when
the verifier's answer says it compared it (`childScriptChecked`), and refuses the child otherwise. A
`read` script run without the claim stays refused. It is a claim: the verifier permits `profile.run` only when the request's
`childScript` equals the grant's, both ways. The credential-proxy credential's readers accept it as
`child_script`, at the `read` tier only and never beside a trigger or `interactive`. The gateway
writes it for a script child (a `delegate` entry naming `script`, below) once the entry passes its
checks: into that child's grant and its submission's block, from that child's own entry alone. A
batch's children each carry their own. The attribution a later task inherits leaves it out, so a
delegation's child, a fresh root, never inherits one, a script child's own child included.

**The rule.** A consumer MAY treat `authority.grants` as decision-grade, subject to all
four of:

1. **It resolves the reference; it never reads it.** The decision is the verifier's
   answer to "does this permit verb V on resource R", obtained over
   `a2a.cap.verify.<caller>`. A consumer that parses the reference and infers anything
   from its shape is non-conforming.
2. **Absent or unresolvable is a refusal, not a pass.** `grants: null` on a task
   submission means the executor refuses the task. This is the fail-closed direction and
   it is the direction a relaxed implementation gets wrong; an executor MAY be configured
   to relax it for a migration window, and MUST default to refusing.
3. **The refusal is a terminal task event, not a log line.** A refused submission goes to
   `rejected` on the task's own event subject with a machine-readable reason, before any
   model spend. A refusal only an operator can see is not a refusal the protocol can be
   tested against.
4. **The verifier authenticates the caller from the subject, so the consumer must be the
   principal it claims to be.** This is the identity half, and it is why the authority
   half could not flip first: the verifier's answer is "does this capability permit this
   caller", and without subject-derived identity there is no trustworthy caller to name.
   A consumer resolving over another principal's verify token is refused by the server,
   not by the verifier.

**`grants: null` is not deprecated.** A turn with no task behind it - a status ask, a
refusal the gateway answers itself - carries null and always will. Null means "no
capability accompanies this", which rule 2 turns into a refusal wherever a capability is
required. It does not mean "unarmed".

**Rule 2 is enforceable because submissions have one author.** The rule is only as good as
the guarantee that a null-grants submission cannot come from somewhere the minting path
does not cover, and that guarantee is not a convention: `a2a.tasks.*.*.in` publish is held
by exactly one rendered identity, the a2a chat gateway (C20), and the gateway mints before
it publishes. The submission subject (10/22) has the same premise: its publish grant,
`a2a.submit.*.*.*.*`, goes to the gateway alone when it starts submitting profile tasks
(#3655), and to no other identity. Every other principal on the bus - the bridge included -
holds subscribe on those subjects or nothing, never publish, so there is no second author to
produce the shape rule 2 refuses. Eval traffic is not an exception: it enters through the gateway's inject side door
and takes the same mint path as a chat message, rather than publishing envelopes of its own.
A consumer implementing rule 2 is therefore checking an invariant the server already holds,
and an install that widens `.in` or `…submit` publish to a second identity has broken the rule's premise
before any consumer sees it.

**What this does not give a consumer.** It does not answer "who is the human" for
authorization. The capability chain terminates at a request id, not a person;
`authority.requester` names a pseudonymized principal (`hmac:<32-hex>`) and is advisory for
access control. As an interim exception until the #1884 capability grant carries the
pseudonymous requester subject directly, the bridge records `authority.requester.principal`
and `authority.audience.kind` in `session-kv` on task submission (where the gateway is the
sole `.in` publisher under rule 2 above) to key per-user memory isolation. It does not expire -
09 §5 is explicit that nothing carries an issue time or a use count, so a resolvable
reference is resolvable indefinitely, and a consumer MUST NOT read a successful resolution
as evidence the request is still live.

### Kinds and payload types

| `kind`            | Payload                       | Notes                                                                                                                             |
| ----------------- | ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `message`         | A2A `Message`                 | Task submission, and follow-up input to an `input-required` task. `role`, `parts[]`, `messageId`, `taskId`, `contextId` per A2A.  |
| `status-update`   | A2A `TaskStatusUpdateEvent`   | State transitions. Terminal events set `final: true`.                                                                             |
| `artifact-update` | A2A `TaskArtifactUpdateEvent` | Streamed output, including incremental chunks per A2A chunking rules.                                                             |
| `cancel`          | empty object                  | A2A models cancel as an RPC method, not an object, so the envelope kind is the method. `taskId` in the envelope names the target. |
| `agent-card`      | A2A `AgentCard`               | Published by the profile's owner when the profile is created, not by workers.                                                     |
| `agent-closed`    | empty object                  | Tombstone on profile deletion; replaces the card.                                                                                 |
| `topic-update`    | A2A `Artifact`                | See Topics.                                                                                                                       |

A kind/payload mismatch is a protocol error, not something to pass through.

Payload size: the library enforces the bus's max message size client-side and fails with
an A2A error before publishing - the server refuses an oversized publish with a protocol
error and a closed connection, and the failure should be a typed error at the source, not
a transport failure downstream.
FileParts above the inline threshold - 128KiB dev default - MUST use `uri` rather than
`bytes`, backed by the JetStream Object Store (decided 8/24; see Open Questions).

## Task lifecycle on JetStream

Task states are A2A's: `submitted`, `working`, `input-required`, `completed`, `failed`,
`canceled`, and `rejected` (native in A2A 1.0) for an executor that refuses work before
starting it.
(`auth-required` is reserved with the authority field.) Terminal states are `completed`,
`failed`, `canceled`, `rejected`.

### Subjects

| Subject                                       | Carries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `a2a.tasks.{addressee}.{taskId}.in`           | `message` (follow-up input, and the submission itself for a chat session or the platform agent) and `cancel`, requester to executor. The executor's own consumer takes everything after the submission (follow-ups, steers, cancels). A profile's new tasks move to `…submit` below once the dispatcher lands (#3655); a profile executor still reading its submission here then sees only follow-ups.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `a2a.tasks.{addressee}.{taskId}.events`       | `status-update` and `artifact-update`, executor to anyone. **The executor and only the executor writes here** (9/9): the addressee's own principal is the subject's writer set, which is what makes its identity subject-derived.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `a2a.tasks.{addressee}.{taskId}.supervisor`   | Added 9/9. The one terminal `status-update` a task's supervisor synthesizes for an executor that died or that it is tearing down on the requester's cancel - the gateway for chat sessions it spawned, the dispatcher's janitor for profile-addressed tasks. Supervisor to anyone; the executor's grant never reaches it. Same token count as `events`, so it shares the `TASKS` stream, its filters and its sequence.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `a2a.tasks.p.{profile}.{taskId}.supervisor`   | Added 11/11 (#5301). A profile task's supervisor subject in its profile form: six tokens, so the gateway's five-token grant can never match it, and on TASKS beside the task's `events`. Readers accept it beside the five-token form, except that a reader given `A2A_PROFILE_SUPERVISOR_CUTOFF` (an RFC3339 time, the latched install's) no longer takes a five-token terminal as a profile task's once the server stored it after that time, or at a time the server's own metadata doesn't give; one stored before it, and every other addressee's, still counts. A profile task is one whose addressee is in the operator's profile names file (`A2A_PROFILE_NAMES_FILE`), and nothing the gateway writes moves a task in or out. The dispatcher writes a profile task's terminal here when its dispatch config's `profileSupervisorForm` is `profile`, and on the five-token form otherwise; the operator sets it once every reader watches both. It is the dispatcher's alone, and the auth callout refuses a session pod named `p`. |
| `a2a.submit.{profile}.{tier}.{kind}.{taskId}` | Added 10/22 (#3660) as `a2a.tasks.{profile}.{tier}.{kind}.{taskId}.submit`, moved to its own prefix and stream (`PROFILE_SUBMITS`) 10/28 (#4121). A new task for a profile, `message` only, written by the gateway. `{tier}` is the requester's tier and `{kind}` is `top` for a task a client asked for or `child` for one another task started; both exist only to route the submission to the operator's durable for that (profile, tier, kind), whose dispatcher holds the task until it ends. Nothing on TASKS matches a submission, and a follow-up on `…in` never reaches the durable. The task's follow-ups and cancels go on `…in`, its events on `…events` and `…supervisor`. Envelope agreement: `taskId` and `to` match the tokens, and the writer is the submitter: `from.session` is the one a consumer names (the gateway), or, where it names none, neither `from.session` nor `from.profile` is the profile.                                                                                                               |
| `a2a.cap.verify.{caller}`                     | Added 9/9 with the capability envelope. An executor's request to resolve a capability reference, executor to the verifier. `{caller}` is the asking principal's name and the verifier reads its identity off that token rather than off the payload, which is sound only because each principal's grant is exactly one subject: a `a2a.cap.verify.*` grant would turn the identity check into a self-assertion. The `cap` KV bucket behind it is readable by the verifier alone.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `a2a.cap.reply.{caller}.{inbox}`              | Added 9/9. The verifier's answer, verifier to the one executor that asked. Scoped under `{caller}` so a principal's reply grant cannot reach another's - a subscribe permission on a reply space is interception and not observation, because any subscriber may join a queue group on it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `a2a.trigger.{source}.submit`                 | Added 11/14 (#5617). An unattended trigger's request for one task (`lib.TriggerSubmit`), core request/reply, the trigger to the elected gateway. `{source}` is the trigger's source (`schedule` today), bound to its ServiceAccount by the callout, so the gateway reads the source off the token, not the payload. The gateway mints the task's unattended grant with the trigger bound and answers on the reply subject below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `a2a.trigger.{source}.status`                 | The trigger's question about one task the gateway started for it (`lib.TriggerStatus`), core request/reply, the trigger to the elected gateway, answered on the reply subject below with `lib.TriggerStatusReply`: the task's state, the bare token of its end reason, `delivery` (how the run's report was delivered), and `deliveryReason`, sent only beside a `delivery` of `post_failed` or `post_unknown`: one of the fixed `lib.ScheduleReport*` reason tokens, never the chat platform's error text.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `a2a.trigger.reply.{source}.{id}`             | Added 11/14 (#5617). The gateway's answer (`lib.TriggerSubmitReply`: a task ID or a refusal), gateway to the one source that asked. A namespace of its own, not the caller's `_INBOX`, for the reason `a2a.cap.reply` is: a grant to publish into callers' inboxes would reach where they read their JetStream replies. A submission naming any other reply subject is dropped unanswered.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `credential.session.turn.{pod}`               | Added 12/5 (#7878). A session pod's ask for the credential its turn's submission couldn't carry (`lib.SessionTurnCredentialAsk`), core request/reply, the pod to the elected gateway. `{pod}` is the asking pod, and the callout grants each pod its own subject alone. Outside `a2a.*`, beyond every `a2a.>` grant.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `credential.session.turnreply.{pod}.{id}`     | Added 12/5 (#7878). The gateway's answer (`lib.SessionTurnCredentialAnswer`: the credential, or a refusal that may be marked `retry`), gateway to the one pod that asked. A namespace of its own, not the pod's `_INBOX`, and outside `a2a.*`: the answer carries a credential.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `credential.session.turnend`                  | (#5624.) The end of a session turn credential and the leading gateway's heartbeat (`lib.SessionTurnEnd`, `lib.SessionTurnEndHeartbeat`), core NATS, the gateway to the broker's revocation process. Outside `a2a.*`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `credential.task.end`                         | Added 12/19 (#10497). The end of a task credential that carries a permit and the dispatcher's heartbeat (`lib.TaskCredentialEnd`, `lib.TaskCredentialEndHeartbeat`), core NATS, the dispatcher to the broker's revocation process. Outside `a2a.*`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `tools.session.ask.{pod}`                     | A session pod's tool invocation ask (`lib.SessionToolRequest`), core request/reply, the pod to the elected gateway. `{pod}` is the asking pod, and the callout grants each pod its own subject alone. Outside `a2a.*` and `_INBOX`, beyond every `a2a.>` grant. `a2a/gateway/session_tools.go` authorizes each call server-side per active turn.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `tools.session.reply.{pod}.{id}`              | The gateway's tool invocation answer (`lib.SessionToolResponse`: `result` or `error`, never both), gateway to the one pod that asked. `{id}` is one subject token, and the callout grants each pod `tools.session.reply.{pod}.*` alone. A namespace of its own, outside `a2a.*` and `_INBOX`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `a2a.agents.{profile}`                        | `agent-card` when a profile is created, `agent-closed` tombstone on delete - published by the profile's owner (the operator once profiles are CRs), not by workers. Chat sessions are not discoverable services and publish no card.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `agents.hb.{agentType}.{owner}.{session}`     | Core-NATS heartbeat every 15 s, Synadia-compatible shape, outside the stream. `owner` is the owning scope/account name - a single fixed value until the multi-scope split is exercised.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

**The addressee token (added in 0.4) is the authorization seam.** `{addressee}` is the
executor's name - a profile, or a chat session (`{profile}` on `…submit` is the same token). With it in the subject, connection-time
grants become exact: who may delegate to which profiles, who may emit events as which
executor, each a per-user subject-prefix grant. Without it (0.3 and earlier), every
grant collapsed to `a2a.tasks.>` and the deployment spec's connect-time property was
unimplementable on the task plane. An envelope's `to`, where it has one, MUST agree with
the subject's addressee token; a mismatch is a protocol error on every task
subject, not only on `…in`. `{addressee}`, `{taskId}` and a submission's `{tier}` MUST be
dot-free tokens - lowercase alphanumerics and hyphens, DNS-1123-shaped - because dots
are NATS token separators, and a dotted value silently changes the subject's token
count out from under every wildcard filter. (Topic tokens already carry this rule; it
is the same rule.) Session names (`<profile>-<animal>`) and sanitized profile names
comply by construction; the library enforces it anyway. Per-task (rather than
per-executor) scoping is built for AgentProfile workers (amended 12/7): a worker's task
connection holds one task's subjects on a credential the dispatcher signs, and its pod
connection holds no grant on a task subject
([spec-subagent-profiles.md](spec-subagent-profiles.md), "Per-task credentials"). For a
session pod and the bridge it is still parked: the capability envelope above answers "may
this task do this" per task without narrowing their subject grants.

(0.1's `.request` becomes `.in` because it now carries follow-up input and cancel, not just
the one submission.)

### Mapping the A2A operations

A2A 1.0 defines its operations as JSON-RPC methods. On a bus, most of them stop being
calls and become properties of the stream:

| A2A operation                    | On the bus                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `message/send` (new task)        | Publish `kind: message` to `a2a.tasks.{addressee}.{taskId}.in`, or for a profile to `a2a.submit.{profile}.{tier}.{kind}.{taskId}` (10/22, moved 10/28). The publisher mints `taskId` - a deviation from HTTP A2A, where the server mints it, but the subject has to exist before anyone can answer on it.                                                                                                                                                                                                                                                                                                                                    |
| `message/stream`                 | The same publish, plus subscribe to BOTH the `events` and `supervisor` subjects (either supervisor form, #5301) - which a session pod cannot do today under its derived grants; see spec-chatops-gateway.md. Streaming is not an optional capability here; it is how the bus works. A subscriber to `events` alone is not wrong about anything it sees, but it never sees the terminal a supervisor declares, so it waits out a task the bus has already ended. One exception: once the install sets `A2A_PROFILE_SUPERVISOR_CUTOFF`, a five-token supervisor terminal on a profile task stored after the cutoff is not the task's terminal. |
| `tasks/get`                      | Replay the `events` and `supervisor` subjects (either supervisor form, #5301) from sequence 1, in stream order, and fold them into a `Task`. No live executor required - this is the durability payoff. The two subjects share the stream sequence, so the fold needs no merge; whichever terminal the stream holds first is the task's, and the other is a post-final drop. One exception: once the install sets `A2A_PROFILE_SUPERVISOR_CUTOFF`, a five-token supervisor terminal on a profile task stored after the cutoff is not folded, and a task with nothing else reads as `TaskNotFound` or empty.                                  |
| `tasks/cancel`                   | Publish `kind: cancel` to the `in` subject. The executor emits a terminal `canceled`. A task racing to completion may emit `completed` first (or `failed` with `reason: hermes-unstructured-reasoning` when the bridge withholds the answer, assertion 13); both orders are legal and the terminal event wins.                                                                                                                                                                                                                                                                                                                               |
| `tasks/resubscribe`              | JetStream consumer resume from the last delivered sequence. Comes with the transport.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| push notification config methods | Not mapped. The bus is push; the library reports these as unsupported.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |

### Event ordering rules

- The first event on a task is a `status-update` with state `submitted`, published by the
  executor on accepting the message. (The Synadia `ack` chunk collapses into this.)
- Exactly one event carries `final: true`, and it is a terminal `status-update` - counted
  across the task's `…events` and `…supervisor` subjects together (9/9), in stream order.
- Nothing follows the final event, on either subject. An event after `final` is a
  protocol error the library must surface, not ignore - and surface means a structured
  warning and a metric, with the late event dropped. It MUST NOT terminate the consumer:
  a zombie worker flushing its buffer onto `…events` after the supervisor's terminal
  landed on `…supervisor` must not be able to crash a gateway or dispatcher.
- `input-required` flow: executor publishes `status-update` with state `input-required`
  carrying an A2A message that asks for the input. The requester publishes a follow-up
  `kind: message` with the same `taskId` to `…in`. Executor resumes and publishes
  `working`.
- Steering (added 8/24; refusal posture recorded 8/31): a follow-up `message` on `…in`
  while the task is `working` is legal, except into a task that holds `changeRequested`: the
  gateway sends no steer into one, and so no `input-required` answer or choice click either
  (#5884). It is steering input - delivered to the
  executor, incorporated at its next turn boundary, no state transition implied. The
  hard interrupt is `cancel`, not a steer. An executor that cannot absorb input mid-turn
  may queue it instead (the standing front door, 10/8): it answers each follow-up with a
  non-final `status-update` carrying the task's CURRENT state and a `data` part
  `{"steerNotice": {"steer": "queued"|"refused", "envelopeId", "reason"}}`, runs queued
  follow-ups as further turns after the current one, publishes each earlier turn's
  answer as a `turn` artifact and the last as the `result`. The executor bounds the
  follow-ups it takes per task, counting those already run, not only those waiting. A
  refusal (`queue-full` past that bound, `task-ending`, `task-ended`, `no-text`,
  `capability`, `no-resume`) is that non-final `status-update` with
  `"steer": "refused"`: never a silent drop, never a state change caused by the
  follow-up alone.
  Assertion 21's stdin delivery applies to absorbing executors; a refusal satisfies its
  never-silently-dropped half.
- Turn accounting is the steering contract (amended 8/31, from the worker adapter). A
  harness driven over stream-json emits one `result` per user turn, so once steers
  exist, "the harness produced a result" no longer means "the task is done." The
  executor's adapter counts turns - the opening prompt is one, each absorbed steer adds
  one, each harness `result` settles one - and the result that settles the count is the
  task's deliverable. Racing steers are drained before that decision. A steer that
  still arrives after the deliverable is chosen is answered with the refusal shape
  above - a non-final `status-update` carrying the task's current state, published
  before the terminal event - so the requester learns the correction missed on the
  stream, not from silence; nothing stream-visible marks this window otherwise, since
  the choice of deliverable is adapter-internal. The stage 1 adapter logs and counts
  the drop without publishing the refusal yet - a recorded deviation, closed with the
  rest of the adapter work. Without this rule, the first result after a steer would
  terminate the task with the pre-steer answer and the correction would be silently
  lost.
- There is deliberately no protocol-level inactivity timeout. Liveness is judged from
  heartbeats and consumer health, which the deployment spec owns. A task whose executor
  died without a terminal event gets terminal `failed` written by its supervisor - the
  gateway for chat sessions it spawned, the dispatcher's janitor for profile-addressed
  tasks. Ratified 8/24. One refinement (8/31): `failed` is the state for an executor
  that died mid-work, but where the supervisor is finishing a cancel the requester
  already published - the executor is being torn down deliberately, on that cancel -
  the terminal is `canceled`. The supervisor writes what happened, and assertion 13's
  enumeration holds for every path a cancel can take. **The supervisor writes it on
  `…supervisor`, never on `…events`** (ratified 9/9).
  Until 9/9 the two shared `…events` and this doc said `from` was how replay told them
  apart; `from` is publisher-asserted, so a hostile executor could end its own task
  wearing the supervisor's identity and the record read as infrastructure. The split
  buys attribution, not prevention: an executor can still terminate its own task on its
  own `…events`, and what changes is that it now reads as the executor doing so, which
  is detectable. Where no supervisor principal exists yet - profile-addressed tasks
  until the dispatcher lands - an executor finalising its predecessor incarnation's
  orphan (the Hermes bridge's startup sweep) is the executor finishing its own task,
  writes on `…events` as itself, and is not a supervisor write. **Migration:** `TASKS`
  keeps 72h, so for one retention window after an install takes the split its stream
  still holds legitimate supervisor terminals on `…events`; the writer-class check on
  `…events` (Verified identity, below) ships advisory. It does not harden when the window
  passes. Hardening is one deliberate operator flip - `A2A_STRICT_EVENTS_WRITER=true` in
  the gateway's environment, default false - and nothing arms it on a schedule or reverts
  it. An install that never sets it counts advisories for the life of the install, which
  is the part worth naming: a retention window is the earliest the flip is SAFE, not a
  date on which it happens.

### Reserved artifact names

Added 8/24, ratified with the subagent framework. `artifact-update` payloads name their
artifact, and nine names are reserved so renderers and audit tooling can rely on them:

| Name       | Content                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `result`   | The deliverable, chunked per A2A chunking rules                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `thinking` | Reasoning deltas. Debug views only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `activity` | Tool-call trace, one entry per invocation. Always in the audit replay                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `progress` | Agent-authored milestones, renderable to chat at zero model cost. Stage 1 derives these from model narration; the subagent framework spec records the deviation. May carry a chat message (Chat messages, below), the live message's whole state, so `progress` is text plus at most one chat message DataPart per chunk; assertion 18's validator takes a data part there only when it is a chat message                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `delegate` | The session's request to the gateway to mint a child task: one `data` part `{"addressee", "text", "parameters"?}`, or a batch `{"tasks": [{"addressee", "text", "parameters"?}, …]}` (never both; read strictly, so another key, at the top or in an entry, a key given twice in one object (the request's and an entry's keys compared case-folded, as the decoder matches fields; `parameters` keys exactly), or anything after the object makes the request malformed, never dropped; so a field added to the shape is `omitempty` and sent only to a gateway that advertises it), on the session's own task events (`parameters`: the child's task parameters, below; the batch: "Delegate targets", below). An entry may name `script` in place of `text` (#8282): a script child, which runs that one script from its own profile's `spec.scripts`. A script entry with any text is malformed. The gateway takes one only from a script run, a scheduled run whose bound trigger names a script, and refuses it from any other task (`delegation.script-parent`). It refuses a script the child profile's card doesn't list in `scripts` (`delegation.unknown-script`), and one whose target names no cluster (`delegation.script-target`), before anything is minted, and every rule a model child meets applies too. Consumed by the gateway's relay, never rendered to chat; reserved 10/5, used from the delegation primitive onward |
| `turn`     | One finished turn's answer on a task with more turns queued (an executor that queues follow-ups). Chunked like `result`, posted by renderers as it completes, never the deliverable; the last turn's answer is the `result`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `notice`   | A message the task posts on its own, beside its live message and its answer (a PR it opened, say): a TextPart, optionally with a chat message. Each `notice` artifact posts once and is never edited. Not the gateway's own notices. A gateway older than 10/8 drops it, so a fact that matters is in the result too; reserved 10/8                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `handoff`  | The task handed work to kanban cards, which report into its conversation themselves: one TextPart, `cards`. The Hermes bridge's API executor publishes it ahead of the terminal of such a task whenever the conversation route was recorded (Slack or Google Chat). Never rendered; a delegated child's wake reads it as the cards-pending signal beside the terminal's mark, which the bridge sets only on Slack with `KAGE_SLACK_UX` on (#3258). A session's delegated child (`via.waitCards`) whose card wait answered with its cards' reports joined, every card completed with a result and no synthesis or text of the turn's own in the answer, publishes the part `cards-reported` instead, on any recorded route but the console's (a chat thread, or the eval inject door): not a cards-pending signal, it tells the gateway not to post that answer into the conversation, where the kanban notifier posts the reports. Reserved 10/16                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `usage`    | What the task's turns cost: one `data` part per finished turn, published by the executor before the turn's answer settles and never after the terminal. The object carries `model`, `inputTokens`, `outputTokens`, `costUsd` and `durationMs`, every one optional (below). Readers tolerate its absence and sum a task's parts; a reserved-name validator takes a part only when it is a usage object. Reserved 10/20                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

**The session's tool-call capture (instrumentation, not an artifact).** A session pod's worker
adapter also keeps every tool call its harness makes, as the driver decodes it, for the evals:
the tool's name and its input, which the `activity` artifact may not carry. It is not published.
It isn't on the TASKS stream, in any artifact, on a chat surface, or on disk; it stays in the
adapter's memory and goes with the pod. Each input is scrubbed with the answer scrub's inline
secret rules, on every string value and then on the whole input, and a secret-looking key's
whole value is replaced. The task's seen values join once the session tracks them. An input is
cut past 2000 bytes, a task keeps at most 2000 calls and 4 MB, and the pod keeps the last 8
tasks within 16 MB. It is
served read-only on the pod's loopback (`127.0.0.1:7346`, in no Service and no container port)
and read with `kubectl exec <pod> -c worker -- worker-adapter trajectory <task>`. It's in memory
rather than a file because the harness and every shell the agent runs share the adapter's uid, so
a file could be rewritten and a graded trajectory forged. The adapter is marked not dumpable, so
those processes can't reach its memory or file descriptors through `/proc` either. One residual
remains, the same one the `activity` artifact and the answer have: a process with the agent's uid
can write to the harness's own stdout pipe, and the adapter would decode what it wrote as the
harness's. Only separate uids would close that. The agent in that pod can read its own
session's scrubbed calls through the port: it made them, so nothing in it is private from the
agent. If the port can't be bound, the session runs without a capture, and a reader sees none.

Artifact names are data, so the set can grow without touching the envelope; only these
nine carry reserved semantics. A `usage` part is one turn's figures as its producer had them:
`model` is the model the executor asked for or was told it ran; `inputTokens` is every token the
model read for the turn, cached reads included, and `outputTokens` every token it wrote;
`durationMs` is the turn's wall time as the producer measured it. `costUsd` is the producer's
own estimate for that turn alone and is carried only when the producer had a figure it did not
invent: a harness that prices its own turns, never Hermes behind the inference gateway, which
records no price for a turn (`docs/site/src/content/docs/deploy/telemetry.md`), so the
hermes-bridge omits it and a cost reader turns to the gateway's `litellm_spend_metric_total`. An
Antigravity (`agy`) worker reports no cost either: its driver publishes tokens and duration alone.
The Claude Code harness reports a running total (`total_cost_usd`) across every result line of
the process, a resumed session's earlier spend included, so the adapter publishes the difference
between consecutive lines. A reused pod carries the total its previous run last read into the
next run, so a resumed session's first line prices its own turn; only a resumed session the pod
holds no baseline for omits the cost on its first line, where nothing says how much of the total
is this turn's. A zero is "not known" and is omitted, so a reader never mistakes unknown for
free, and a part with no figure at all is not published; the bridge's CLI executor, which sees
no token counts, publishes the wall time alone. A turn that ran and failed still publishes what
it read: the adapter on an errored result line, the bridge on a turn the API server answered as
failed (a 200 with Hermes's failure verdict, with its counts, or a 5xx other than the drain refusal
below, with the wall time alone; the card synthesis turn publishes usage only for an answer it uses)
or a CLI run that exited on its own; a request the server refused before a turn ran (a 4xx, or the
503 the API server answers while the Hermes gateway drains, once it outlasted the bridge's retry),
or a turn killed by a cancel, the deadline or a shutdown, has no figure and publishes none. Telemetry
a producer cannot read is dropped field by field with one log line per turn, never the turn. An `activity` entry is one `data` part whose object carries
`tool`, and `input` (the argument shape, on the Hermes bridge) or `title` (the worker-adapter's short scrubbed title, with no arguments), and may carry `callId`, `status` (`completed`, `error`,
`interrupted` for a call still open at the terminal, or `truncated` on the one entry an executor
publishes in place of the calls missing from the trace: past its budget, failed to publish,
or unreported at its drain; `dropped` counts them all, and a delivery the executor could not
read or refused over its body cap is outside it, logged, the call it belonged to in the trace
as `interrupted` when its opening delivery arrived and whole from the closing one when the
opening one was unreadable; over the cap the closing delivery is larger still, so that call is absent), `errorType` (the executor's own word for
an error), `durationMs`, `at`, and (on the Hermes bridge's `api` executor) `title` too, `sessionId`, `worker`, `cardId`, and `resultPreview` (`card_id=<id>` on a successful `kanban_create` only; no other tool output, and no error text (outside the bridge's off-by-default `BRIDGE_DEBUG_ERROR_TEXT` debugging switch), is published - `input` is the argument shape under both executors); the library
validates the part kind (assertion 18), and a reader tolerates the keys it does not know.

One unreserved name has a defined shape: `steps`, `kube-agents.step/v1` data parts
([`a2a/lib/stepmsg`](../../a2a/lib/stepmsg/stepmsg.go)), by which an executor may state what a turn
planned (`kind: "plan"`), which of its subtasks settled (`kind: "subtask"`, with a `subtask` object carrying `id`, `title`, `status`, `verdict`, `summary`, `settled`, `total`, and `parentTaskId`; the hermes bridge leaves `summary` empty, keeping a card's report off `TASKS`), and when it synthesized an answer (`kind: "synthesis"`), along with an optional single-line `thought` (at most 4,096 UTF-8 bytes) and `callIds` (up to 64 tool call IDs), so a renderer lists a
turn's steps without parsing them out of `thinking`. It carries no reserved semantics: the relay
ignores it, the fold keeps it, and a reader that does not know it skips it. A later version of the record is a new
schema, as with chat messages: a v1 reader skips a `kube-agents.step/v2` part rather than guess
at it, and skips a v1 part with an unknown `kind`. The Hermes bridge publishes it from its
tool-call trace and the turn's model requests (and, on the `api` executor, settled Kanban cards)
([`a2a/docs/hermes-bridge.md`](../../a2a/docs/hermes-bridge.md), "Activity").

## Verified identity (added 9/9)

**An envelope's publisher is the principal implied by the subject it arrived on** - the
stored subject, on replay - and that implication is decision-grade exactly where two
conditions hold. No signed claim, no signing key on the hot path, no key registry at
replay: every check is a field-to-token comparison, plus the supervisor names a
consumer is configured with. The alternatives this beat - a signed claim per envelope,
a server-stamped header, a key registry consulted at replay - were taken through
successive hostile review rounds before it was ratified; this section is the contract, and the
reasoning that is load-bearing for reading it is restated here rather than cited.

**Condition 1 - the writer set.** The subject's writer set equals the principals its
tokens name, counted over the full write surface: publish grants, and every JetStream
route by which stored bytes can be made to land on a subject (deliver-subject
redirection, `RePublish`, transforms, sources, `STREAM.RESTORE`, message delete and
purge). Writer sets are permissions invariants and belong in `tests/conformance/`.

**Condition 2 - the envelope agrees with the subject**, checked per subject class,
closed-world on kind: on an identity-bearing subject only the kinds enumerated for its
class are admissible, and any other kind - `topic-update` included - is a disagreement.
Disagreement on any applicable check is a protocol error and the message carries no
identity. A consumer checks it at delivery, a publisher's library refuses it at the
source, and replay skips and counts it.

| Subject class                        | Admissible kinds                                                                                | `taskId` | Writer the subject implies, and the check                                                                                                                                                                                                                                                        |
| ------------------------------------ | ----------------------------------------------------------------------------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `…events`                            | `status-update`, `artifact-update`                                                              | = token  | The addressee: `from.session` for a chat session, `from.profile` for a profile-addressed executor; at least one MUST equal the addressee token. Advisory as shipped; hard only once an operator sets `A2A_STRICT_EVENTS_WRITER=true`.                                                            |
| `…supervisor`                        | `status-update`, `final: true`; also the dispatcher's non-final `submitted` hold notice (#4362) | = token  | The supervisor the render assigns that addressee - a lookup against the render, not a token. A consumer that knows its supervisor's name checks `from.session` against it (the gateway's names the dispatcher too); one that does not checks the negative form, `from` is not the addressee.     |
| `…in`                                | `message`, `cancel`                                                                             | = token  | A requester. Not computable from the tokens, so the check is the negative form - `from` is not the addressee. `to` is conventionally present here and checked when it is, but is not required; see the note below.                                                                               |
| `…submit` (10/22)                    | `message`                                                                                       | = token  | The submitter, the gateway. A consumer that names it (`Submitter`, as a dispatcher does) checks `from.session` against it; one that names none uses the negative form, `from` is not the profile (neither `from.session` nor `from.profile`). `to`, where present, MUST equal the profile token. |
| `a2a.agents.{profile}`               | `agent-card`, `agent-closed`                                                                    | absent   | The profile's owner; `from.profile` MUST equal the subject token (the profile binding, mandated 9/9 before any card publisher exists). A card MUST NOT be refused for lacking a `taskId`.                                                                                                        |
| `agents.hb.>`, `$KV.session-state.>` | no envelope                                                                                     | -        | Condition 2 is inapplicable; condition 1 carries them alone. Heartbeat identity is live-only - no stream, no replay, no audit record.                                                                                                                                                            |

**Where `to` is checked, since the table splits it.** There is no presence rule, on any
class. An earlier draft of this section said `to` was REQUIRED on `…in`; no assertion
states that and `a2a/lib` implements no such check, so the claim is withdrawn rather than
promoted - event envelopes carry no `to`, and requiring one would make every legitimate
event a protocol error, which is why the field stayed optional in the first place. What IS
a rule, on every task subject, is CHECKING a `to` that is present: it must equal the
subject's addressee token, `…events` and `…supervisor` included, and a disagreement is a
protocol error like any other. That is assertion 4's second clause, and the library applies
it class-independently, at publish and at delivery both, because an event carrying another
session's `to` has no legitimate producer. A consumer that reads the `…in` row alone and
skips the check on the other two classes has implemented the narrower of the two and is the
reason this is spelled out here.

Topics are deliberately outside this enumeration. Agent-scoped topics already have
exclusive writers and could join by the same rule; shared topics are multi-writer by
design and their attribution stays `from`-advisory.

**What is decision-grade today, and what is not.** `…supervisor`, for every addressee:
the gateway is the only principal in the render holding publish on it and every other
principal is refused at the server - decision-grade on the publish half of Condition 1.
The redirection half rests on a measured property, not on an absence of subscribers: a
consumer's deliver subject can aim replay of stored messages at another stream's subject,
but the bytes arrive under their ORIGINAL subject, so a consumer that reads the subject it
was delivered on is not fooled (`spec-nats-deployment.md` measures this; assertion 23
pins it). Do not read that as "nothing can reach the subject." Core subscriptions on task
subjects do exist and are the exposed party - `web` subscribes `a2a.>` and `worker`
`a2a.tasks.>`, both covering `a2a.tasks.*.*.supervisor` - and both hold `CONSUMER.CREATE`
on `TASKS` unscoped. No conformance assertion pins the redirection route for
`a2a.tasks.*.*.supervisor` the way `spec-nats-deployment.md` pins it for `a2a.agents.>`,
and the credential published to a browser is inside that gap. Treat that as the open edge,
and scope its closure to `web` and `worker` - closing it on the gateway's relay alone
would leave it open. `…events`, for every addressee
_including a session pod_: not yet. The session's own grant is derived per incarnation
and reaches only its own pod's subjects, but the static `worker` credential the Hermes
bridge still holds publishes `a2a.tasks.*.*.events` - a wildcard over the addressee
token, so it reaches a session's `…events` exactly as it reaches a profile's. Until the shared
`worker` credential is retired - the Hermes bridge is the last holder - that subject has
two writers on both classes. The suite records that rather than asserting it
away: `test_A3_the_events_subject_has_no_rendered_writer` in
`tests/conformance/test_A_authority.py`, decorated `@known_violation("A3", ...)` against
gke-labs/kube-agents#1316. Read the file, not this sentence - the record is the suite's,
never this document's, and which assertions exist changes faster than this paragraph.
What the derived grant buys in the meantime is a bound on what a _session_ can forge - it cannot write
another session's subject - which is not the same property as a consumer being able to
read the writer off the subject. The directory: the profile binding closes the
direct forge, and what remains is relocation of stored bytes through a browser
credential's consumer-create grant, which only the account split closes; directory
identity is not decision-grade until then. `$KV.session-state.>` likewise waits on the
account split. **A consumer MUST NOT treat identity as decision-grade on a class this
paragraph does not name as such.**

**The residues, named so they are not rediscovered.** A stored non-final event
re-injected onto its own subject after the dedup window, on a still-running task, folds
as a genuine-looking transition with valid derived identity; the candidate bound is a
monotonicity check in the fold (a relocated copy arrives at a later stream sequence with
an older `ts`), not built. And identity ends at a bridge: the bridge is the publisher,
and a chat user's identity is the gateway's `authority` block, which is the capability
envelope's to make decision-grade.

## Chat messages (added 10/8)

A task's answer is not always prose. A report has a headline and rows, a question has
choices, and a running task has a plan. The Hermes Slack presenter laid these out from the agent's text at post time. The A2A chat
gateway, which serves Slack now, posts what comes off the bus, and it holds no model and
does not parse prose (#2149). So the executor states the
structure, and every adapter renders it: Block Kit, a card, an embed, or plain text.

The mechanism is the one topics already use. A **chat message** is one DataPart whose
`data` object carries `"schema": "kube-agents.chat/v1"`, with its text fallback beside it.
It adds no kind and no envelope field, and one artifact name (`notice`, in Reserved
artifact names).

### Where one may appear

| Carrier                                                                     | Renders as                                       | Its text fallback                                    |
| --------------------------------------------------------------------------- | ------------------------------------------------ | ---------------------------------------------------- |
| `result` artifact, on the chunk with `lastChunk: true`                      | the answer                                       | the artifact's text as folded per A2A chunking rules |
| `turn` artifact, on the chunk with `lastChunk: true`                        | a finished turn's answer, posted as it completes | the artifact's text as folded per A2A chunking rules |
| `progress` artifact                                                         | the task's one live message, edited in place     | the TextPart in the same part list                   |
| `notice` artifact                                                           | one message of its own, posted once              | the TextPart in the same part list                   |
| the message of an `input-required` `status-update`                          | the question                                     | the TextPart in the same message                     |
| the message of a terminal `status-update`                                   | nothing; only its `mark` is read                 | none (the one carrier without a fallback)            |
| a chat.notify request to a conversation or a home thread (Card work, below) | a card's post, or an edit of one by `update` key | the request's `text`                                 |

At most one chat message per artifact chunk or status message. `plan` is read only in
`progress` and on a conversation chat.notify (Card work, below). In `progress` the chat message is the whole current state, not a delta, so a
consumer that missed an event renders the next one correctly.
A click on a choice arrives like any message in the conversation: a new turn once the task
has ended, a steer while it runs, under the steering rules above (so on the fixed route,
which refuses steers, a click on a mid-task `notice` gets the refusal). The one exception is a
click whose reply is a fixed option reply (below): it is never a steer, and with a task running
the gateway refuses it and runs no turn (`spec-chatops-gateway.md`, "Proactive posts"). The gateway
also refuses such a click, and runs no turn, where the turn would run on a session pod and the
gateway holds no report for the clicked message (the same section). (The Hermes bridge emits
no `input-required` today, so choices live on `result` and `notice` for now.)

### The object

```json
{
  "schema": "kube-agents.chat/v1",
  "headline": "3 of 12 clusters are behind the GKE stable channel",
  "note": "checked 12 of 12",
  "detail": "Auto-upgrade is off on all three.",
  "tone": "attention",
  "rows": [
    {
      "text": "`prod-eu` is on 1.30, stable is 1.31",
      "severity": "major",
      "detail": "since 9/12"
    }
  ],
  "after": ["2 more are in the ledger issue."],
  "fold": {
    "title": "why",
    "text": "Each cluster's channel and version, as `gcloud` reported them.",
    "table": {
      "columns": ["cluster", "channel", "version"],
      "rows": [["prod-eu", "none", "1.30.4"]]
    }
  },
  "choices": [
    {
      "text": "Look at the first one",
      "reply": "Look at the first one: prod-eu",
      "primary": true
    }
  ],
  "links": [
    { "text": "Ledger issue #231", "url": "https://github.com/o/r/issues/231" }
  ],
  "plan": {
    "title": "Upgrade readiness",
    "items": [
      {
        "id": "t-1",
        "title": "Read cluster versions",
        "status": "complete",
        "steps": ["listed 12 clusters"],
        "stepCount": 1,
        "result": "12 read"
      }
    ]
  },
  "mark": { "ask": "upgrade", "settle": "done" }
}
```

Every field but `schema` is optional, and a renderer omits a field that is absent or empty
(`mark` is the exception, below). "Characters" means Unicode code points of the raw value,
before any escaping. "Plain" means shown as written, with no markup. "Markdown" means
CommonMark: a renderer draws what its backend can and shows the rest as text, and a pipe
table in markdown is text, never a table (use `fold.table`).

| Field      | Rules                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema`   | Required, exactly `kube-agents.chat/v1`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `headline` | Plain, one line, at most 150 characters. Rendered bold.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `note`     | Plain, one line, at most 300. A short qualifier on the headline; where it goes (same line, a context line) is the renderer's choice.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `detail`   | Markdown, at most 2,000, any number of lines. The body of a short message: a needs-you question's context, a report's extra line.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `tone`     | `success`, `attention` or `critical`; absent means none. The message's colour where a backend has one. On Slack, `success` is green (done, and yours to act on: a PR opened), `attention` yellow (waiting on you) and `critical` red (`#E01E5A`). Never the only place a fact is stated.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `rows`     | At most 20. Each has `text` (markdown, one line, at most 300), optional `severity` (a token of 1-16 characters of `[a-z0-9-]`, rendered as inline code ahead of the text, eg `critical`) and optional `detail` (markdown, one line, at most 300). A row may also carry `tasks` (1-50 board card ids, each 1-64 characters of `[A-Za-z0-9_-]`, at most 2000 characters joined by commas) and `actions` (`retry` and `drop`, each at most once), both or neither: the renderer draws those buttons under the row, or under the message and labelled by the row's number where the platform has one button list per message, labels them itself, and a click acts on the cards instead of arriving as a turn (spec-chatops-gateway.md, "The board-health card's buttons").                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `after`    | At most 5 lines, markdown, one line each, at most 300. Rendered after the rows.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `fold`     | One collapsed section. `title` plain, at most 40 (default `why`). `text` markdown, at most 12,000. Optional `table`: 1-10 `columns` (plain, 1-40 each) and at most 50 `rows`, each exactly as wide as `columns`, cells plain, at most 200.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `choices`  | At most 10. `text` plain, 1-75 characters, the button's label. Optional `reply`, at most 400, which MUST contain `text` unless it is a fixed option reply (see below), so it names what the answer reaches (a card, a row of a report) without hiding much the clicker didn't see. A click arrives as a message from the clicker whose text is `reply`, or `text` without one: text, through the principal map, no new intent (#2149). A `text` or `reply` that the gateway would act on as a command is invalid, judged against the superset whatever the route or state, each function applied to the raw `text` and `reply` as the gateway would receive them (`IsStop` and `IsStatusQuery` normalize for themselves): a stop word (`IsStop`), a status ask in its wide form (`IsStatusQuery(s, true)`), the `/session` command (`IsSessionCommand`), a bare `/feedback` or `/feedback summary` (`IsFeedbackCommand` with nothing after the word, or `IsFeedbackSummaryCommand`; any other `/feedback <text>` is an ordinary turn) or the `delegate` prefix (`IsDelegate`). A `text` or `reply` holding a Unicode format character (category Cf: a zero-width mark, a bidirectional control, a tag) is invalid, since it hides what the click will send; an emitter removes them (`chatmsg.ButtonText`). |
| `links`    | At most 10. `text` plain, 1-75. `url` is `https` or `http` with a host, no userinfo, no whitespace or unprintable character, no `\` in the host part, at most 3,000; every `http(s)://` url a `text` carries must name the url's own host as the url rule read it (`chattext.LabelMisnamesHost`); a label with no scheme is prose. A `text` holding a Unicode format character is invalid, as for `choices`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `primary`  | On at most one entry across `choices` and `links`: the message's main action, drawn as such.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `plan`     | `title` plain, at most 256. `items`: at most 20, each with `id` (opaque, 1-64 characters, unique in the plan), `title` (plain, at most 256), `status`, `steps` (at most 6 plain lines, at most 300 each), `stepCount` (how many steps the item has had, kept or not), `note` (plain, at most 300) and `result` (plain, at most 256). `note`, `result` and `stepCount` are already folded into `title`; they ride beside it for a backend that shows them as their own fields (a task card's details and output). `status` is `pending` (queued), `in_progress`, `complete` or `error`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `mark`     | Reaction state for the user message that started the work (below): `ask`, a token of 1-16 characters of `[a-z0-9-]` naming the kind of ask, and `settle`, one of `done`, `blocked` or `failed`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

A fixed option reply is exactly `apply` or `apply Option <letter>`, with one capital letter. It is the one `reply` that may leave `text` out, and the validator takes it on any choice: it names an option by its letter and holds no other text. Its one emitter is the triage of an alert, where the option's title stays display only (`<title>` on the button, `apply Option B` as its reply). An incident option button that an earlier release drew carries `<title> — apply Option B` as its reply and keeps working: where the adapter has the button's label, a click whose text is exactly `<label> — <fixed option reply>` arrives as the fixed option reply alone.

A choice may also carry `next: true`, which marks a finished answer's optional next step: a click arrives as the `choices` rule says, but nothing waits on it, so a renderer never reads a typed reply as its answer. A choice's `gateway` mark, which hands its press to the gateway unclaimed (#8959), is set by the gateway alone: a message that carries it is refused. A choice whose `text` or `reply` reads as a gateway confirm card's answer (`confirm proposal` or `cancel proposal`, case aside, alone or followed by more) is refused too: only the gateway's own card offers one ([scheduling section 6](scheduling-on-profiles.md#6-user-created-schedules)).

A choice's `newestOnly` mark, which holds a click on it whose reply is a fixed option reply to the newest report of its thread ([spec-chatops-gateway.md](spec-chatops-gateway.md), "Proactive posts"), is set by the gateway alone as well: a message that carries it is refused.

Block order is fixed so every renderer agrees: headline and note, detail, rows, after, fold,
then the buttons, choices before links. In `progress` the `plan` follows the headline and
takes the place of the rows. The caps on headline, row text and row detail, button
labels, the url rule and the plan are the Hermes Slack presenter's (`slack_presenter.py`,
`slack_status.py`), and fold text is #2360's. The rest are chosen here and sit inside Slack's own
limits. The presenter clips where this spec refuses, so the emitter applies windows:
the presenter's newest 20 plan items (settled ones first to go) and last 6 steps of each,
and the first 5 `after` lines, which the presenter leaves uncapped.

**The emitter composes, the renderer lays out.** A plan item's `title` arrives finished
(the presenter's `row_title`: "waiting on you", the result, or the note and "step N ▸"), and a
choice's `reply` names whatever the answer needs to reach (a card, an option). The
renderer adds only what is its backend's own: a "✓ name: choice" rewrite of an answered
question (#2346), a "waiting on you" context line under an open one, which emoji a mark
shows, and the control a backend draws on a running task's line when the gateway asks for one
(Google Chat's Stop button and Teams's, spec-chatops-gateway, "The Google Chat adapter" and
"The Teams adapter").

### `mark`

`mark` is state, not operations. A chat message that carries `mark`, even `{}`, carries the
whole current state, and one without it changes nothing. The adapter adds a reaction for a
value that appears and removes the one for a value that is gone or changed (a `blocked` that
lifts, the `ask` once the answer posts), best-effort both ways (#2149, amended 10/8). An `ask`
the adapter has no emoji for shows none.

The mark belongs to the user message that started the chain: the one that submitted its
root task. Every task in the chain (a child minted from a `delegate` artifact, the wake that
digests the child's result, later hops) marks that same message. The gateway records that
message's backend id with the root task, and applies a mark only from the chain's newest
task. Once a turn has minted a child, its marks are ignored, so a stale parent mark can't
undo the child's, and the reaction settles on the chain's last answer rather than on an
acknowledgement.

A terminal `status-update` may carry a chat message holding only `mark`, with no fallback,
and only its `mark` is validated. When the newest task ends with no mark on its terminal
(including a supervisor terminal: `failed` for an executor that died or never ran,
`canceled` completing a stop the requester sent), the `ask` comes off, a `blocked` settle lifts, and `failed` sets
`settle: failed`. Any other message without `mark` changes nothing.

### Task parameters and child results

Reserved 10/22 for the profile dispatcher (`spec-subagent-profiles.md`), and used from the gateway's
delegation to profiles onward. The gateway carries a `delegate` request's `parameters` into the
child's submission once their names pass the target profile's declared ones. These are `data` parts, and only the gateway
writes them: the gateway strips any a client or a task supplies, and a reader refuses a message carrying two
`taskParameters` parts. Of the task parameters' fields, `changeRequested` is set true only for a
turn that arrived as a structured confirm.

**Task parameters.** A profile task's submission carries
`{"taskParameters": {"parameters": {"<name>": "<value>", …}}}`: the parameters its persona
declares, such as the cluster persona's `project`, `location` and `cluster`. The gateway sets them
from what the client or the parent task asked. They never ride the authority block. The dispatcher
builds the verifier's resource from them (`project/<p>/location/<l>/cluster/<c>`) and passes each
to the worker as `PROFILE_TASK_<NAME>`, or to a script-run task's script as `KA_PARAM_<NAME>`
(`spec-profiles-dispatch.md`, #5622), whose name may be at most 32 characters. The verifier refuses a target outside the grant's scope,
and that check is what makes these message fields authoritative. A target with a `namespace/<n>`
pair after its first pair, such as `project/<p>/location/<l>/cluster/<c>/namespace/<n>`, needs a
grant with exactly that scope: a grant of the cluster does not admit it, so a task gets a namespace
only when its grant names it. The dispatcher builds no such target today.

The same object may carry `"changeRequested": true`: the requester asked for a change (a pull
request) rather than an answer. Only the gateway may set it (it alone can publish a submission),
and only for a turn that arrived as a structured confirm action, never from free text or a
delegation's arguments. A child task or a wake carries its parent's value from the gateway's own
record and cannot raise it, except a wake's children, which start without it
([spec-profiles-dispatch.md](spec-profiles-dispatch.md) has the depth rule). No steer reaches a
running task that holds it, from any door: a typed
message there is refused with a notice to stop the task and confirm again, since the gateway can't
tell which client on a door sent it and a change-permitted task's instructions must not change
mid-run (a confirm is already refused while a task runs). When it is true the gateway attaches the part even with no parameters.
Absent means false, so a submission that asks for no change is byte-identical to one written before
the field existed. The dispatcher turns it into the `vcs:proposal-create` permit on the task's
credential-proxy token.

- A name is a lower-case identifier of at most 63 characters, the persona loader's own rule (`lib.TaskParameterNameRE`). A value is one token of at most 128
  characters, starting with a letter or digit and then letters, digits and `. _ : -`, so it is never
  `.`, `..` or a flag.
- A value can't contain `/` or a space, because the dispatcher joins values into a resource path.
- A set has at most 16 parameters.
- A reader that finds the part and it breaks these bounds, or carries no parameters object, refuses
  the task rather than running it without parameters (`lib.TaskParametersOf`). The dispatcher also
  checks that every parameter the persona declares is present before it builds the resource.
- A child result that is malformed (a non-terminal state, text past the cap, or no task id
  outside a not-started batch entry) is skipped: it is no event, where a malformed parameter set
  would change what runs.

The task parameters may also carry `"maxTurns": <n>`, 0 (none) to 1000: a schedule's `spec.maxTurns`, which the
gateway copies from the trigger submission onto the run's own task and onto no child (#8121). The
worker runs each of the task's turns with the lower of it and its own per-turn budget (the profile's
`spec.harness.maxTurns`, `A2A_MAX_TURNS`), so it can lower the profile's cap and never raise it, and
it reaches the harness as the turn envelope's `max_turns`. When it is set the gateway attaches the
part even with no parameters, with an empty `parameters` object. Absent means none. A
dispatcher or worker from before the field ignores it, and the run keeps the profile's cap.

**Child results.** When a child task ends, the gateway publishes a `message` on its parent's `…in`
carrying `{"childResult": {"childTaskId", "addressee", "state", "text"?, "entry"?, "round"?}}`. The parent's worker
collects its children's ends and hands them to its model together, as one turn, once each entry has
one (`spec-chatops-gateway.md`, "The profile parent's wait"). `state` is the child's terminal state. `text` is its deliverable
when it completed and its reason otherwise, at most 64 KiB and cut by the gateway; the child's own
`result` artifact keeps it whole. Only a top-level task's end goes to its conversation.

A profile parent's batch gets one end per entry. `entry` is the entry's 1-based index in the
batch, on every end of a batch, and absent for a single delegation. A `tasks` list of one entry is
a single delegation, so its end has no `entry`. An end can arrive twice, so a parent waiting on a
batch dedupes its ends on `round` and `entry` and counts them to the batch's size, and a single delegation's
on `childTaskId`. `round` is the 1-based delegation round whose request minted the child, absent for round one,
so an absent or `0` round reads as one. It is at most 64 (`lib.DelegateRoundsReadCeiling`), and `entry`
at most 32 (`lib.DelegateBatchReadMax`); a part whose `round` is negative, past that, or not a number,
or whose `entry` is past its bound, isn't a child result, so a forged end can't put an arbitrary
round into a parent's dedupe. Nothing sends a round past one yet. An end can also be late or lost. A send that fails is recorded unsent and sent again when the
gateway's heal next reads the conversation, which also finds a child whose terminal the relay
missed. If its text passes the ask's retention (`A2A_ASK_TTL`) before that, the end is dropped, since nothing
could send it then (the same bound clears what a send needs), and the parent's deadline bounds its wait. A withdrawn batch's ends
are tried a few times on the spot instead, since the withdrawal leaves nothing for the heal to find;
one that still fails is lost. A gateway restart at the wrong moment can drop one. Nothing heals a conversation no one
writes to, so the parent's own deadline is what bounds its wait. A parent that ends, at its deadline or otherwise, gives the conversation up, and the
gateway cancels its live children, each with its stop record, since nothing reads their results. A batch child that reaches `input-required` is cancelled and ends
`canceled`, with its question as `text`. A batch withdrawn whole (cut short, or a child that
couldn't reach the bus) ends each entry that has no end yet `failed`, with the reason as `text`.
The end names no `childTaskId`, except for a child whose cancel couldn't be sent and which may
still run. A withdrawn child's own later end sends nothing more, and a stopped parent gets
nothing.

**A refused request.** A profile parent whose delegate request mints no child, because the gateway
refused it or nothing started, gets a `message` on its `…in` carrying `{"delegationRefused": {"text"}}`
(#4860), so it stops waiting for a child that won't exist. `text` is the notice the room sees, at most
64 KiB. A waiting parent reads it as the end of the whole wait. A refusal that fails to publish is logged and not sent again, so the parent's own deadline still bounds its wait. A batch whose plan was written gets
its per-entry ends instead, and a stopped or ended parent gets nothing. `round` beside `text` is the 1-based
delegation round the refused request would have been, absent for round one. A parent ends its wait only on a
refusal for the round it waits on; one for a lower round is stale, and one for a higher round ends nothing.
Every request the gateway handles for a task uses a round, minted or refused, except a busy refusal (below), so a request made once the task
has used its rounds (`roundsMax`, one by default) is refused with the next round, which is `2` today: the
earlier request's children, if it minted any, are still the task's to wait for, and a waiting parent keeps
waiting on them. The gateway mints nothing for that request, records nothing, and posts nothing to the room.
With rounds left (`roundsMax` above one, which only a script run's parent takes), a task's next request waits
for its current round to settle: every child ended and no child still running (a batch child that asked is
cancelled, and counts until that lands), every end sent to the task, and for a single child, the task
holding the conversation again. A request before that is refused as busy (`delegation.busy`, #7547): a refusal
for the round the request would have started, with `"busy": true`, which ends the parent's wait for that round.
The gateway mints nothing, records nothing and uses no round for it, so a parent counting its rounds doesn't
count it either. `busy` is a JSON boolean, absent on every other refusal. The next round's children carry its
number, their entries start again at 1, and the earlier rounds' children stay on the record for a stop to
reach.
`round` is a JSON number from 0 to 64 (`lib.DelegateRoundsReadCeiling`); a part whose `round` is another type or
out of that range isn't a refusal.

This is the rule for a parent that waits by staying open: a profile task under the dispatcher. A
profile parent that has already ended gets no child result; the gateway drops it and logs it. A
chat session's turn ends when it delegates, so a session parent keeps the chatops wake instead
(`spec-chatops-gateway.md`, the delegation primitive). On its child's end the gateway starts a new
turn on the session that carries the child's result, and it doesn't deliver a `childResult` to the
finished turn's `…in`. A session's request may mint a batch of children (`tasks`), which run side by
side and queue at the dispatcher like any child, and wake the session once, when the last of them
has ended, with every child's result or end (`spec-chatops-gateway.md`, "A fan-out's wake"). A
child of such a batch that reaches `input-required` ends there, with its question as its result,
rather than pausing the conversation. One stop cancels every child, each on its own `…in`, with a
stop record for a profile task, and nothing a canceled task writes afterwards reaches the room
(`spec-chatops-gateway.md`, "Stop").

**Delegate targets.** A turn the gateway submits to a conversation's own session pod carries
`{"delegateTargets": {"targets": [{"name", "description"?, "parameters"?, "scripts"?, "scriptsOnly"?}, …], "truncated"?, "widthMax"?, "roundsMax"?, "scriptChildren"?, "leftOut"?}}`: the
agents that turn's requester may delegate to, `platform` first and then each AgentProfile whose card
admits them, by the same checks a delegation meets (the target's list and the A2A door's own-list
rule, for the requester and everyone else whose text reached the session, and the card's tiers). A
wake carries none unless the gateway let it delegate again (#6861), and then it carries the list a turn
by its requester would without `platform`, since a wake delegates only to an AgentProfile; every other wake runs without the tool. A profile's entry carries its card's routing
blurb and the parameters the card declares (`{"name", "required"?}`). The session's delegate tool
names them, so the model is told what it can address. The part is a hint, not a grant: the gateway
checks the delegation again when it arrives. It rides every turn, so a reused pod keeps up with
profiles added and removed, and its presence is the marker: a turn with one has exactly the agents
listed, and a turn with none reads as `platform` only.

A profile task carries one too (#6789), when it is submitted on its own (neither a child nor a wake:
no `via`) to a profile whose card says it delegates (`delegates`, from AgentProfile
`spec.delegates`): the profiles that task may delegate to, by the delegation's own checks
(`delegation.go`, `delegateEntryCheck`), and the width. It never lists `platform`, which a profile
parent may not reach. Under a parent scoped to a cluster it lists only what can run on that cluster;
below a scheduled run it lists only profiles that run at `read` and list `unattended`, as the
delegation holds it to; a parent the delegation refuses outright (at the depth cap, or with no scope
on its record) gets an empty list. A scheduled run of a delegating profile carries the part too, built
the same way when the trigger ingress submits it, so a run can fan out to what it lists. The
checks that read a cluster the worker will choose for a target-taking profile (in scope, and a
profile pinned to it: its tier, its `unattended` listing and its allow-lists) wait for the
delegation. Every other profile submission carries no part and is
unchanged, and a worker that predates the part ignores it.

- A name is an addressee (a subject token). A description is one line of at most 200 bytes, cut by
  the gateway. A parameter is named like a task parameter, at most 16 a target.
- A list has at most 32 targets, and its object encodes to at most 16 KiB, so the session pod can hand it to its
  tool server in one environment variable. The gateway stops before either bound and sets
  `truncated`; a card whose parameters break the rules is left out.
- `widthMax` is how many children one `delegate` request from the turn may ask for, the gateway's
  `A2A_DELEGATION_WIDTH_MAX`, for a session turn and a profile task alike, except a script run's parent (`TaskRef.TriggerScript`), which is
  offered and held to 16, `lib.DelegateBatchMax`, whatever the setting (#9950). The gateway sets it only when it is over one; absent means one, the
  single shape, so the tool offers `tasks` only when it is present. The gateway's default is 10, and
  it accepts no wider setting. A gateway offers at most 16 (`lib.DelegateBatchMax`). A batch reader
  takes up to 32 (`lib.DelegateBatchReadMax`), the ceiling it holds a batch to, so a release can offer
  more once the release before it reads more; each entry's text has the single shape's 16 KiB cap.
  The `scopeClusters` page's reader still stops at 16 (`lib.ScopeClustersPageMax`), so a release
  that offers more widens that reader first.
- `roundsMax` is how many `delegate` requests a profile task may make: a script run's recorded rounds,
  and for every other profile task the gateway's `A2A_DELEGATION_ROUNDS_MAX`. Only a profile task's list carries it, and only when it is over one;
  absent means one. A gateway offers at most 16 (`lib.DelegateRoundsCeiling`), and a reader takes up
  to 64 (`lib.DelegateRoundsReadCeiling`). The gateway holds the setting to
  one until a later change lifts it (the worker already takes later rounds), so only a script run's
  list carries it: the rounds its scope sweep needs at the script width, recorded when the run is
  published ("Scope clusters sweep", below).
- `scriptChildren` says the gateway takes a script child from this task (#8282). Only a script
  run's list carries it, set true. There each target lists `scripts`, the names from its card's
  `scripts` that a script child to it passes the delegation's checks with, so a profile whose
  target names no cluster lists none. A scriptsOnly profile is
  listed for those alone, with `scriptsOnly` true. Every other list carries none of the three, and
  leaves scriptsOnly profiles out. A target's `scripts` and `scriptsOnly` appear only beside
  `scriptChildren`. Each script is a lower-case DNS label, at most 16 a target, none twice, and a
  `scriptsOnly` target lists at least one. A client names a script only for a target listed with
  it; the list grants nothing, and the gateway checks the script child when it arrives.
- `leftOut` counts the clusters a script run won't reach this run, with up to 32 named; see
  "Scope clusters sweep" below.
- A reader that finds a part breaking these bounds ignores it (`lib.DelegateTargetsOf`), as though
  the turn carried none.

**Session turn credential.** A task submitted to a conversation's own session pod may carry
`{"sessionTurnCredential": {"token"}}` (#5624, Track 7): a credential-proxy credential for that
task, on the submission rather than the pod, because one session pod can serve several people in a
thread. The gateway mints it behind `A2A_MINT_RUN_CLAIMS` (off by default): a claims-only
credential (`requester` and `interactive`, no target, permit, trigger or scheduled run) signed with
the session-signing seed it alone mounts (`A2A_SESSION_SIGNING_SEED_FILE`, read afresh on every
mint so a rotated key is used at the next turn). It names the turn's task, the `chat` profile, the
requester's tier when it is minted (at submission, or at the pod's ask below), and the session pod and the UID the API server gives it at that
moment. The tier is the turn's own author's (`tierOf`): the claim the credential broker and kube-proxy will select the tier's ServiceAccount from once tiers have their own identities (#9489). With that switch on (`A2A_TIER_IDENTITY=true`), a session thread runs at one tier, as a profile task's does: a turn by a person at a different tier from the thread's other authors is refused before it is minted, with the profile rule's notice (#9519). A reused session pod keeps its earlier turns' working state, so it takes a turn only at the tier its incarnation is stamped with. A turn at any other tier, or on an incarnation with no stamp, starts a fresh pod. So does a turn without a session turn credential on a tier's pod, or a tier's turn on a pod such a turn used. A wake keeps its parent turn's stamp (#9693). It expires at the turn's deadline (`A2A_TASK_DEADLINE_SECONDS`) plus the verifiers' clock
skew, capped at the credential lifetime ceiling (`A2A_TASK_CREDENTIAL_MAX_LIFETIME`, which the
operator renders on the gateway beside the seed). It goes only on a person's own turn: no role
(never a child or a wake), no `via`, not below a scheduled run, from a door a person speaks through
(Discord, Slack, Google Chat, Teams, inject; never the console or the A2A doors) with a verified
requester, on an install whose session pods have the cluster view, and it is minted against a
running session pod. At submission that is a reused pod, or a warm pod the turn claimed; the gateway
reads the pod and mints nothing for one that isn't in the Running phase or is being deleted. A
conversation's first turn on a pod spawned for it has no UID to bind when its submission goes on
the bus, so it carries `{"sessionTurnCredentialDue": {}}` instead (#7878), and so does any turn
when pod reuse is off. Once the pod runs, its worker asks for the turn's credential on
`credential.session.turn.<pod>` and reads the answer on `credential.session.turnreply.<pod>.<id>`.
The gateway mints it with the same code, against the pod that asked, once per turn: only for a
turn its conversation runs on that pod, that carried the marker and has no credential yet, and that
is still the conversation's active turn (not detached by a stop, terminal or canceled). Its expiry
counts from the turn's start, not the ask. It records the credential on the turn before it
answers, so the turn's end revokes it; a record that can't be written answers no token. Both
subjects are outside `a2a.*`, beyond every `a2a.>` grant. The callout grants each session pod its
own ask and answer subjects alone, and only the gateway reads asks and writes answers. The worker
waits at most ten seconds, asking again every two. A refusal that leaves the turn due says so (`retry`), and the
worker asks again within the window: any failed read of the task index or the conversation, a
record write that failed, and any failed read of the pod but one saying it will never run (gone,
forbidden, being deleted, finished or not a session pod), including a pod not yet Running.
Any other refusal, no answer or an error runs the turn without a credential, as before. An older gateway sends no marker, so a newer worker never
asks; an older worker ignores it. At submission, a seed that can't be read, a pod UID that can't be fetched,
or any other failure mints nothing and is logged; the turn runs without the part. The token is never
logged or posted; the mint is logged by its `jti`. A turn that qualifies has its entry marked
`interactive`, whether or not the mint succeeded, so a steer from anyone but its requester is refused (rule `steer-not-requester`,
[spec-chatops-gateway.md](spec-chatops-gateway.md)). The session worker writes the token,
mode 0400, to the file `CREDENTIAL_PROXY_SESSION_TOKEN_FILE` names. The file is on a tmpfs emptyDir
that the gateway mounts on every session pod with the cluster view (a pod without it has no broker,
and gets neither). The worker names that variable to the task's harness. The name is its own, not
the profile task token's `CREDENTIAL_PROXY_TASK_TOKEN_FILE`, so the broker client's profile-task
mode never switches on for a session task. That variable is withheld from every session task.

Every task removes any file already there before it starts, and the worker removes the task's file
when the task ends, however it ends. A warm or restarted worker removes a file left there before
it waits. A task with neither the part nor a fetched credential runs with no file, and its harness
isn't told the variable, so it runs exactly as before. Today's broker client sends a credential with no target only on the
audit-report routes, or on the version-control read verbs when it claims `repo_read`, or, when it is a
report credential (a `builtin` trigger and no `repo_read`; the broker checks that its tier is in unattended mode),
on the routes of the client's report-credential list ([`unattended-write-permit.md`](unattended-write-permit.md), row 9). So it sends none of these yet; the route that reads one will make it.

- The token is one compact JWT (three base64url segments) of at most 8192 bytes, the broker's own
  ceiling on a task credential. The part's object holds only `sessionTurnCredential`, and that
  holds only `token`.
- A reader decodes it strictly (`lib.SessionTurnCredentialOf`): an unknown field, another key, a
  token out of shape or past the cap, or a second part is refused, and the worker runs the turn as
  one without a credential.
- The worker never reads the claims and never logs the token; the broker verifies whatever is sent.

When a turn that has a session turn credential ends, whether its submission carried it or it was
fetched, and however it ends, the gateway publishes
`{"jti", "exp"}` for its credential on `credential.session.turnend` (core NATS, outside `a2a.*`;
the gateway is its one writer, `lib.SessionTurnEnd`). The credential broker's revocation process
(`a2a session-revocations`, run in the broker container when it verifies session credentials) is
its one reader. It keeps each ended `jti` until that credential's expiry, and the broker refuses
that credential from then on, though it has not expired. The broker honours a session credential
only while the process is subscribed, and only if the credential was issued at least the clock skew
allowance (`taskcred.Skew`) after the process last confirmed its subscription, since `iat` is the
gateway's clock. So a broker restart or a bus disconnect refuses every credential issued before the
process resubscribed, or within that allowance after, until the next turn mints a fresh one.

The leading gateway replica (the one holding the election's lease, or the only one when the gateway
is unelected), and no standby, also publishes a heartbeat on the same subject every 5 seconds while the session-signing seed is configured:
`{"heartbeat", "source", "term"}`, its Unix time, its pod name and its gateway term
(`lib.SessionTurnEndHeartbeat`). A message is exactly one of the two shapes; anything else is
malformed. The broker refuses every session credential until the first heartbeat after the process
subscribes, and again once 15 seconds pass without one, so a connection that looks live but
delivers nothing can't hide a turn's end. A heartbeat that ends such a silence, one from another
source or term (a leader handover), and a malformed message each count as the process
resubscribing: credentials issued before it, or within the skew allowance after, are refused.

The process holds a bounded number of ended credentials, sized from the lifetime ceiling. If ends
arrive faster than that, the one that doesn't fit is dropped and every session credential is refused
until the dropped one would have expired: at most the lifetime ceiling plus twice the skew
allowance. Only the gateway publishes ends, so only the gateway can cause this.

The gateway counts an end as published once the bus server confirms it. A turn dropped from the
session's history while it still holds its credential publishes its end then too, and stays in the
history if that publish fails. A publish that fails is logged and tried again on the turn's next
path to its end; if none comes, that credential lasts until it expires.

A task credential that carries a write permit gets the same treatment on its own subject. When the
dispatcher ends a task's Job, and the task's broker credential carries any permit, it publishes
`{"jti", "exp"}` for that credential on `credential.task.end` (core NATS, outside `a2a.*`; the
dispatcher is its one writer, `lib.TaskCredentialEnd`). It also heartbeats there every 5 seconds,
`{"heartbeat", "source", "term"}` with its pod name as source and its process start as term
(`lib.TaskCredentialEndHeartbeat`). A publish the bus refuses or doesn't confirm is kept and tried
again, and the heartbeat waits for it. The revocation process keeps a second set for these under the
same rules as the session set, and answers `GET /check?kind=task&jti=…&iat=…` from it with
`{"ok":true,"kind":"task"}`, or 403. With no `kind`, or `kind=session`, the check is the session
check; any other kind, a repeated one or a malformed query is a 400. A disconnect is a gap in both
sets; a slow-consumer drop, a missing or stale heartbeat or a new term is a gap only in the set
whose subject it is on. After a gap, the task check refuses every credential issued before it, for
that credential's life.

So that a credential minted just after a dispatcher restart isn't caught by that rule, the
dispatcher doesn't offer a task whose credential would carry a permit until `taskcred.Skew` plus 5
seconds after its first confirmed heartbeat, and again during and after a silence between its
heartbeats' send times longer than the stale bound less those 5 seconds (10s)
([permit-hold.md](permit-hold.md)). Tasks without a permit aren't held. The hold covers silences in
the dispatcher's heartbeat only. A gap on the broker's side (a NATS or broker reconnect, a broker
restart, a slow-consumer drop) moves the mark while the heartbeat never goes silent: permit
credentials minted for about 30s after it are refused for their life. That fails closed (the task's
writes are refused, and it retries at its next slot); #10870 tracks closing it before the broker
enforces the check (#10511). The broker doesn't call the task check yet; the follow-up that enforces
it does, behind `A2A_TASK_REVOCATIONS=1`.

**Session tools.** A task submitted to a session pod may carry
`{"sessionTools": {"tools": [{"name", "description", "parameters"?, "readOnly"?}, …]}}`
(`lib.SessionToolsPayload`), listing the gateway-served tools authorized for that turn. Each tool
name matches `^[a-z][a-z0-9_]{0,63}$` and is unique within the part; descriptions are non-empty and
capped at 2048 bytes; optional `parameters` is a JSON object capped at 8 KiB; the list holds at most
32 tools and the whole part is capped at 32 KiB. Readers decode it strictly (`lib.SessionToolsOf`):
at most one `sessionTools` part, exact single-key wrapper, no unknown fields, and a non-null `tools`
list. The gateway emits this part from registered `sessionToolProvider` implementations
(`a2a/gateway/session_tools.go`, starting with the memory provider in
`a2a/gateway/usermemory_tools.go`). At runtime, the session pod invokes a declared tool with a
core-NATS request on `tools.session.ask.{pod}` carrying `lib.SessionToolRequest`
(`{"taskId", "tool", "args"?}`, capped at 32 KiB, `args` a JSON object when set) and receives
`lib.SessionToolResponse` (`{"result"?}` or `{"error"?}`, never both, capped at 96 KiB with
`error` at most 512 bytes) on `tools.session.reply.{pod}.{id}`. Use `tools.session.*` for
gateway-owned in-process tools that authorize against gateway session state without adding an MCP
server process or JSON-RPC layer; use MCP only when integrating an external MCP server.

**Scope clusters.** Beside its `delegateTargets` part, a delegating profile's own task (the same
gate: a card that says it delegates, no `via`, a route set) carries
`{"scopeClusters": {"count", "clusters": [{"project", "location", "cluster"}, …], "truncated", "cursor", "unknown"?, "unlistedProjects"?, "unlistedCount"?, "oldestListing"?, "parentScoped"?, "unbounded"?}}`:
one page of the clusters a `cluster` child delegation from that task would be accepted for, as far as
the install's scope decides it. Both a task started from a turn and a scheduled run carry it. The
source is the cluster listing the resolved scope document points to (its own ConfigMap, #9662; the
document carries no map of its own, #10680), which the scope publisher writes for member
projects (`{project: {at, clusters: [[location, name], …], complete, missingLocations?}}`,
`scope_publisher.py`; `complete` is false, with the locations that did not answer, for a listing
some locations did not respond to, #10388, and the page does not read it yet) and the gateway
already reads with its own ServiceAccount. Each cluster is held to the delegation's own scope check
(exclusions, the declaration, the resolved rows) and to the parent's scope, so the page offers
nothing the delegation refuses on scope. It is checked on scope only, by design: a profile's own
checks (its tiers, a pinned profile's tiers on its cluster, the lists) stay with `delegateTargets`
and are run when the delegation arrives, so a cluster on the page can still be refused for the
profile it is sent to. A parent the delegation refuses outright, or an install whose scope file
can't be read, gets an empty page with a known `count` of 0.

- The page is the first `min(width, 16)` accepted clusters in (project, location,
  cluster) order, where width is the parent's `widthMax` (16 for a script run's parent), so it is one batch of targets. `count` is every accepted cluster with a published
  listing, and `truncated` is `count` past the page.
- `cursor` is reserved and is always empty; a reader ignores it. A script run that sweeps more than
  one page gets the clusters in a separate part instead (below, "Scope clusters sweep").
- `unknown` is set when there is no cluster listing to count from: no document, one that isn't
  `ok`, or one with no listing the gateway can use. The listing is read only from the cluster
  listings' own ConfigMap (`A2A_SCOPE_CLUSTERS_CONFIGMAP`, #9662), when the document's `clustersRef`
  names it for this run and the gzip bytes' sha256 matches; the document carries no map of its own
  (#10680), and a `clusters` map left in one from an older publisher is not read. `count` is then
  only the clusters the gateway knows of, and `truncated` is always set. A listing the gateway
  can't read, can't trust or isn't allowed to read is logged once per document. A document with no
  pointer may say why: `clustersListingOverflow` (the listing would not fit one ConfigMap) or
  `clustersListingUnwritten` (its write was refused, with a fixed code); the operator reports them
  as `ScopeClustersListed=False/ListingTooLarge` or `False/ListingNotWritten`, and the gateway logs
  either once per document. The listing's entries are read one by one, as the publisher reads a
  previous run's: an entry that isn't whole (an `at` not in the publisher's time format, a pair
  that isn't two strings) is left out, and its project reads as one no probe has listed.
- `unlistedProjects` names the projects in scope whose clusters no map entry carries, "listed
  elsewhere": a member no probe has listed yet, and, from a publisher that predates #7107, an
  explicitly declared project and the management project, which it never probes (from #7107 the
  publisher lists those in the map too). Without a map every project in scope is one. At most
  16 are named, sorted; `unlistedCount` is the total. A delegation to one is checked as it arrives.
- `unbounded` is set when the install's scope declares no boundary, so any project not excluded is
  in scope and no list can be complete: `unknown` is set too, and no project is named as listed
  elsewhere.
- `parentScoped` is set for a parent scoped to one cluster, which the delegation holds to that
  cluster: the page is that cluster when the install's scope admits it, and empty otherwise, with
  `count` 0 or 1; the map isn't used.
- `oldestListing` is the oldest `at` among the projects the counted clusters came from. A probe that
  fails keeps its previous entry and its `at`, so this is how stale the page may be. A stamp ahead
  of the gateway's clock gives no age, and `oldestListing` is then left out: clusters counted with
  no `oldestListing` have an unknown age.
- Every name is a subject token and the part encodes to at most 8 KiB, so the session pod hands it to
  its tool server in one environment variable (`A2A_SCOPE_CLUSTERS`), beside the targets. The
  delegate tool names the page once, at the end of its own description, when an agent on the list
  takes a cluster (declares `project`, `location` and `cluster`), as plain facts: the count of
  clusters with a published listing (or that it is unknown, and why), the page, how many are off
  it, the oldest listing, the projects listed elsewhere, and that a profile's tiers and pins are
  checked when a task is delegated. A reader that finds a part breaking these bounds ignores it
  (`lib.ScopeClustersOf`), and a worker that predates the part ignores it too: it reads text parts
  and its own data keys only.

**Scope clusters sweep.** A script run's parent, the one parent the gateway lets take more than one
delegation round (enough rounds of the script width to cover its scope, under
`A2A_SCRIPT_DELEGATION_ROUNDS_MAX`), carries the clusters it sweeps beside its page:
`{"scopeClustersSweep": {"count", "offset", "clusters": [{"project", "location", "cluster"}, …], "truncated", "notListed", "unknown"?}}`.
`clusters` is a window of at most 1,024 of the clusters its scope accepts, by the page's own checks
and in the page's order, starting at `offset` and wrapping, so the page is its first entries when
`offset` is 0. `count` is every accepted cluster (a lower bound when `unknown`), and `notListed` is
how many the window leaves out (at least `count` less the window when `unknown`), with `truncated`
set whenever any is left out, so a reader reports them rather than dropping them. The part is
capped at 256 KiB, which fits a full window of the longest cluster targets the wire admits
(231 bytes each), so the window keeps a constant width as it moves from run to run. The
`delegateTargets` part's `leftOut` counts the clusters a run won't reach (`{"count", "clusters"?}`,
at most 32 named), and is always present when the sweep's count is unknown, its count then a lower
bound that may be 0. A reader that predates either skips the part and ignores the field, and its run
sweeps the page in one round. A worker older than the sweep part sees only the page, so its script
sweeps at most the page and `leftOut` (counted against the window) understates what it leaves out;
that is harmless while its rounds times the width cover the page.

**Scope cluster set.** Beside the `scopeClusters` page, and only where the page goes (the same
parents, from the same build), the gateway attaches
`{"scopeClusterSet": {"unknown"?, "projects": [{"project", "at"?, "complete", "clusters": [[location, name], …]}, …], "notCarried"?: [project, …]}}`:
the whole cluster set of each project the scope admits for that parent, for a split audit's merge
to judge the checks that need every cluster of a project (#10284). It reads nothing the page doesn't.

```json
{
  "scopeClusterSet": {
    "projects": [
      {
        "project": "team-a",
        "at": "2026-12-18T10:00:00Z",
        "complete": true,
        "clusters": [
          ["us-central1-a", "prod"],
          ["us-east1", "web"]
        ]
      },
      {
        "project": "team-b",
        "at": "2026-12-18T09:45:00Z",
        "complete": false,
        "clusters": [["europe-west1", "edge"]]
      },
      { "project": "team-d", "complete": false, "clusters": [] }
    ],
    "notCarried": ["team-z"]
  }
}
```

- `projects` is in strictly increasing project order. Each entry's `clusters` are the ones the page would offer from
  that project, every one rather than a page's worth: a cluster `exclude.clusters` names is dropped,
  as on the page. `at` is the listing's own stamp in the publisher's time format
  (`2006-01-02T15:04:05Z`). An entry whose `at` isn't exactly that (fractional seconds, say) is
  listed as though no listing carried it, so one bad entry never costs the whole set.
- `complete` is true only when all of these hold: the publisher's entry says `complete: true` with
  no `missingLocations` (#10388), its `at` is within the resolved scope's freshness bound and not
  ahead of the gateway's clock past the skew allowed, and the parent's scope holds the whole project
  with no cluster dropped except by `exclude.clusters`. Otherwise it is false, and the clusters are
  still listed. An entry from a publisher that writes no `complete` reads as not complete, as does
  a malformed one. A project the scope admits but no listing carries, one the page names in
  `unlistedProjects`, is an entry with no `at`, no clusters and `complete: false`. A complete
  listing of no clusters is complete.
- `notCarried` names projects left out whole because they didn't fit the caps: at most 1,024
  clusters in all (`ScopeClusterSetMaxClusters`), and at most 256 KiB encoded
  (`ScopeClusterSetMaxBytes`). Projects are carried in order, each one whole or not at all. A project
  that doesn't fit goes to `notCarried`, and a later one that fits is still carried. A project in
  `notCarried`, or absent from the set, is not complete.
- `unknown` is set as the page's is: the gateway has no listing to build from (the set then names
  every project in scope, none complete), or the scope declares no boundary. It is also set for a
  parent scoped to one cluster, whose set is empty. An empty set with no `unknown` means the gateway
  read a listing and the scope admitted nothing for that parent, or that the parent gets an empty,
  known page (a delegation it refuses outright, or past the depth limit).
- Under an unbounded scope, `unknown` comes with per-project entries that may be complete: only
  projects with a listing are listed, so `unknown` there means the set of projects is open, not that
  no project's clusters are known.
- Names are DNS-1123 labels, projects are unique, a project lists a cluster at most once, and
  `complete` or a non-empty `clusters` needs an `at`. A reader refuses a value past 256 KiB before
  decoding it, and refuses a part that breaks these bounds, or a second part (`lib.ScopeClusterSetOf`).
  Older readers select their parts by key, so they skip it.
- **The worker writes it to a file, `KA_SCOPE_CLUSTER_SET_FILE`.** Two merges read it through
  `--cluster-set "$KA_SCOPE_CLUSTER_SET_FILE"` (`cluster_set.py`). The security-patch merge
  (`patch_readiness.py --merge-records`) judges `fleet-spread` and names the fleet's notification topic
  only when the set names no project the run doesn't (other than one listed complete with no clusters)
  and lists every project of the run complete and fresh, with a good record (collected, or out of
  scope) from each listed cluster; otherwise it leaves `fleet-spread` unevaluated with the reason. The
  waste merge (`fleet_waste.py --merge-records`) judges a project as the sweep does when the set covers
  it and the run states the install's cluster exclusions. The other split merges take it in a later
  step. See "Declared-part files" below.

**Declared-part files.** Some parts are for a command the task runs, not for the model to read. The
worker adapter keeps an allowlist of them (`declaredFiles`, `a2a/worker-adapter/declaredfiles.go`).
Each entry has a file name, an environment variable, a scope, the profiles whose runs get it, and a
builder that renders the file from the submission. The scope is `script`, `tool-children`, or both;
there is no default, and an entry with neither fails the table's validation. An entry's profile set
may be left unset, restricting nothing, only on a `script`-only entry; a `tool-children` entry
reaches other processes, so it must name its profiles, which the validation checks. A test holds
every named profile to the chart's reserved names. The first and only entry so far:

| Part              | Variable                    | File                                                                                                                         | Scope                        |
| ----------------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------- | ---------------------------- |
| `scopeClusterSet` | `KA_SCOPE_CLUSTER_SET_FILE` | `scope-cluster-set.json`: the part's value (`{"projects": [...], "notCarried"?: [...], "unknown"?: true}`) as canonical JSON | `tool-children` and `script` |

- **Origin only.** A builder reads only the origin envelope: the submission the gateway published,
  which the worker fetches before any model turn or script starts. Nothing later feeds it: not a
  steered or follow-up message, a tool result, a delegated child's result, or model output.
- **Written before the run.** Each run (a model task's turn, or a script run) gets a fresh 0700
  directory, `<root>/declared-<random>/`, where `<root>` is the scratch mount (`/scratch`, or
  `A2A_DECLARED_FILE_ROOT`). Each file is created there with `O_EXCL|O_NOFOLLOW`, mode 0600, so an
  existing name or a symlink is refused, and is made 0400 through the descriptor it was written
  through. Once its files are written the directory is made 0500, so nothing can be created in it or
  renamed over a file while the run lasts. At the run's end it is made 0700 again and removed, and a
  removal that fails is logged. Two runs never share a directory. A pod with no
  root directory gets no files and no variables.
- **Refusal and skew.** A part no entry names is ignored, so a worker older than a part skips it. A
  builder that refuses (no part, an invalid one, or two) writes nothing and exports nothing. A
  variable only ever names a file this run wrote: the same name in the pod's own environment is
  dropped from the harness's, and a script's environment is an allowlist that carries none.
- **Which turns get a `tool-children` file.** Only a turn that meets all three of these, the
  profile check being each entry's own and the other two holding for every `tool-children` entry:
  - it delegates: the delegate server the worker builds for it carries the submission's
    `delegateTargets` (`turnDelegateServer`, `a2a/worker-adapter/coreagent_mcp.go`);
  - its profile is one the entry names, by the AgentProfile name the operator renders into the pod
    as `PROFILE`. The `scopeClusterSet` entry names the shipped fleet-audit profile
    (`declaredFileProfiles`: `fleet-audit` only, the one name the chart reserves).
    `fleet-audit-project` joins with #6667 part 2 (a parent delegating a project child), reserved
    in the chart at the same time;
  - every MCP server the turn runs is one the image ships (`declaredFileShippedMCPServers`: today the
    worker's own delegate server, `a2a`), each named once. A user can make an AgentProfile with the
    same name, so the name alone isn't enough.

  Any other turn gets no file and no variable, and the worker logs the reason once when the
  submission carried a part it would have written.

- **Who can read the set.** On a delegating turn of the shipped fleet-audit profile, all of that turn's
  tool children can read it: the shell tool, our MCP stdio servers, hooks and sciontool. The
  variable goes into the harness's environment, and core-agent hands that environment, minus what
  the tool-child allowlist withholds, to every process a turn starts; the harness can't tell its
  shell from the rest, so the scope is named for what it reaches. No third-party MCP server ever
  reads it, because a turn that runs one gets no file. A tool-children variable is on the tool-child
  allowlist (`childenv.go`), and a script-only one, such as the script delegate's targets file, is
  held off it, which the table's validation checks.
- **No new data.** The file carries the parent's own scope to the parent's own processes. The gateway
  already sends this parent the page from the same listing and verdict. The page reaches its delegate
  MCP server as `A2A_SCOPE_CLUSTERS` (`turnDelegateServer`, `a2a/worker-adapter/coreagent_mcp.go`;
  the variable is declared in `mcp.go`), and reaches the model in the delegate tool's description
  (`scopeClustersDescription`, `mcp.go`). What is new is that the turn's other tool children (the
  shell, hooks, sciontool) can read the whole set, where before only the delegate server held one
  page of it.
- **`script` scope.** The variable is added to the script's environment, beside the hand-off variables
  and `KA_PARAM_<NAME>`, for a script run of a profile the entry allows: for `scopeClusterSet`, the
  fleet-audit profile only, as for tool children. A `script`-only entry with no profile set (as
  #9852's targets file would be, were it moved into the table) applies to a script run of any profile. A script's environment is
  exact, so no other process gets it.
- **Threat scope.** The model runs in the same pod, likely as the same user. So the origin-only,
  write-before-run, env-named-path design guards against relay mix-ups and model-typed lists, not a
  hostile agent in the pod. The 0400 file in a 0500 directory makes a careless write, an in-place
  rewrite (`sed -i`) or a rename over the file fail. A process running as the same user can still
  chmod the directory back, and the model can set the variable itself when it invokes the merge.
  That is by design.
- **The value is a path, which the reader resolves again.** `/scratch` is a per-pod emptyDir owned by
  the worker, so no other uid can swap a component of it.

**Reply to.** A turn that answers a card's report carries `{"replyTo": {"taskId": "<task>"}}`: the
gateway task whose turn filed the card, which the report's console frame named as `replyTo` (the
root of its chain when a delegated child filed it, so that card's row, keyed by the child's task, is
not reached; the pushed report below carries it; `a2a/docs/hermes-bridge.md`) and the client echoed with its reply (the console frame's `replyTo`; the MCP server's `send_message`
`reply_to`). The hermes-bridge reads the report the kanban notifier stored for that turn when the
turn carries no pushed report (below) (`a2a/docs/hermes-bridge.md`, the reply under a pushed
report) and puts it ahead of the words. A
chat backend's turn never carries one: a Slack or Google Chat reply is in the report's thread. The
task id is a subject token; the gateway drops one that is not and sends the turn without it, and
a reader that finds a part breaking that, or two parts, ignores them (`lib.ReplyToOf`) and looks the
report up by the conversation alone.

**Pushed report.** A turn under a report the gateway's notify route posted into the conversation
carries `{"pushedReport": {"taskId"?, "text", "incidentSource"?, "cardSource"?}}`: the report's text, kept by the gateway from the
report it posted (a post the kanban notifier marks as a card's report, `report`, naming its task
with `reply_to` on a console post, or a scheduled run's report the gateway posted into the home
channel; `spec-chatops-gateway.md`, "Proactive posts"), and, for a console
report, the root of the task it reported on. The gateway
attaches it to a human turn, on any route, that names the task (`replyTo`, read as its chain's
root), a console or MCP turn, and to the next human turn that opens in a chat thread (a Slack,
Google Chat or Teams thread key, `lib.ThreadKeyedConversation`), which names no task and carries the newest
report kept for the thread's key, after which the gateway forgets the reports that turn read, except on a thread with its own session
pod, where every opening typed turn carries the newest; a report the gateway stored in its session-state
bucket outlives a gateway restart
(`taskId` absent; `spec-chatops-gateway.md`, "Proactive posts"). `incidentSource` is the incident
source of the run that posted the report: `a2a-alert` (`lib.IncidentSourceAlert`) on the post of an
alert route's run, and on a report that the inject door planted with the mark of such a post
(`alertRun`, `spec-chatops-gateway.md`); `a2a-triage` (`lib.IncidentSourceTriage`) on a triage run's
thread delivery under that source that the gateway also keeps as an incident row (a completed run of a
triage trigger whose report offers options; [`scheduling-on-profiles.md`](scheduling-on-profiles.md#4-where-an-unattended-result-goes) item 5). It is absent on each other report, from a gateway from
before the field, and on a report that the gateway reads back from a row stored before the field
(a row lives 14 days). The
gateway keeps it with the report, in memory and on the stored row, so each turn that carries the
report carries it. It is the word that the stored incident row of a new alert thread has, and the two
can differ: a reply of an alert run in a thread recorded with no source, and a thread delivery of an
alert run, are stored under another source and relayed with `a2a-alert`. So an absent field does
not say that the report is no alert run's. `cardSource` is the source the kanban notifier's card relay
named for a card's report (`a2a notify --report --source`, `lib.PushedReport.CardSource`): `kanban-triage`
(`lib.IncidentSourceKanbanTriage`), the one value on `lib.CardReportSources`, on a completed card's report whose
posted text passes `kanban_notifier.actionable_report` (the notifier stores a `kanban-triage` row from the same
result when it has a threaded address and the write succeeds; `spec-chatops-gateway.md`, "Proactive posts"). The gateway keeps it
with the report, in memory and on the stored row (`card_source`), on a console report and a thread's alike, and
keeps any other value the request names as no source. It is absent on each other report, beside an
`incidentSource`, from a gateway or a notifier from before the field, and on a row stored before it; a
reader reads a value off the list as absent (`lib.PushedReportOf`), and `lib.PushedReport.Source` is
`incidentSource`, else `cardSource`. It is a field of its own, not `incidentSource`: a reader from before it
refuses an `incidentSource` without the `a2a-` prefix and drops the whole part, while it ignores a key it does not
know, so an older reader takes the report with no source. A reader frames the text the same
way with or without either; the hermes-bridge writes `lib.PushedReport.Source` as `source` on the log line of the attach. A click on a choice button that
opens a turn in a chat thread carries the report kept as the message the click was made on, or no
part, whatever the thread's newest is, on either route; the gateway reads its memory alone for
the report of such a click. A stored report names the message of its post, and the gateway reads
that name only for the check of a click with the `newestOnly` mark (`spec-chatops-gateway.md`,
"Proactive posts"). A click through the inject door names a
root (`replyTo`, which the door sets from the clicked planted report) and carries the report
kept on that root. With no report kept as that message, a click whose
text is a fixed option reply opens a turn, after that check, on the platform route alone: the turn carries no part, and
the bridge looks the report up; with none stored for the thread the turn carries the fixed option
reply alone. On the session route the gateway opens no turn for that click and says so in the thread
(`spec-chatops-gateway.md`, "Proactive posts"): it opens the turn of an option click there only
when it finds the report of the clicked message kept as the click arrives. A click through the
inject door on a plant that the plant route no longer keeps has a fixed option reply as its text
and no report kept on its root: its turn opens on the platform route with no part, and on the
session route the gateway opens no turn for it. The hermes-bridge (the platform route, the install's default) frames
the text as it frames a report it looked up, untrusted and ahead of the words, and skips the lookup
(`a2a/docs/hermes-bridge.md`); the a2a-worker (the session route) frames it the same way
(`lib.FrameReport`) on the task's opening prompt. `text` is at most 64 KiB
(`lib.PushedReportTextCap`), cut by the gateway with a note; a part with no text, text past the cap,
a task id that is not a subject token, an incident source that is not one of the gateway's
(`lib.ValidKeptIncidentSource`), or a second part is ignored (`lib.PushedReportOf`) and the
bridge looks the report up instead, while the worker, which has no lookup, runs the turn on the
words alone. Only the gateway writes it; it is the gateway's own relay, not the sender's text.

**User memory.** A human own-session turn submission may carry a `userMemory` `data` part:
`{"userMemory":{"state":"attributed","entries":[{"scope":"personal","text":"..."}]}}` (`entries`
omitted when empty). `state` is `attributed`, `shared-space`, `unattributable`, or `unattended`;
`entries[].scope` is `personal` (valid only under `attributed`) or `shared` (`lib.UserMemoryPart`).
Bounds: at most `50` entries (`lib.UserMemoryMaxEntries`), `2000` B per entry text
(`lib.UserMemoryMaxEntryBytes`), `16 KiB` summed entry text (`lib.UserMemoryMaxTotalBytes`), and
`32 KiB` JSON-encoded payload (`lib.UserMemoryMaxEncodedBytes`). Only the gateway writes it on
human own-session turns (skipped on `ChangeRequested` turns; `a2a/gateway/usermemory_recall.go`).
Malformed, out-of-bounds, extra-key, unknown-field, or duplicate parts fail `lib.UserMemoryOf` and
are ignored fail-open. `a2a-worker` (`withUserMemory`, session turns only) prepends entries inside
`<untrusted_user_memory state="...">` via `lib.FrameUserMemory` and `lib.NeutralizeUserMemory`
without mutating static system instructions.

### Card work after the task ends

**A stopgap.** This retires when delegated work runs as bus tasks (cards as child tasks
through the delegation primitive and the profile dispatcher), at which point card updates
ride the carriers above. The plan is on #2149
([the 10/8 comment](https://github.com/gke-labs/kube-agents/issues/2149#issuecomment-6065582878)).

On the chat platforms the gateway holds (`slack` and `gchat`), the Planning Agent often answers "on it", hands the work to kanban cards, and
its task ends (whereas on console, MCP and A2A door origins, and on a session's single delegated child (`via.waitCards`, #8909), only, `waitsForCardsInTurn`, the `api` executor holds the turn open while polling the agent container's session-kv server for the session's cards (`POST /v1/kanban/session-cards`), emits `subtask` steps as cards settle, and synthesizes multi-card results into the task's `result` artifact; see `a2a/docs/hermes-bridge.md`). Where the task ends at the acknowledgement, the cards keep going outside that A2A task, so none of the carriers above
reach them. Their updates reach the conversation on the chat.notify route instead,
addressed to the asking conversation and checked against the gateway's session record
(spec-chatops-gateway, the conversation-addressed notify of #2679). A notify request may
carry the same chat message:

- **`chat`** is a `kube-agents.chat/v1` object beside the request's `text`, which is its
  fallback. Every rule in this section applies to it, as on the bus. (On Slack it takes
  the place of the request's raw `blocks` for a conversation post. A home-channel request
  may carry one too: the cron relay's fleet-audit card, its findings-nudge card or the first inventory's, laid out
  the same way, its `update` key kept per home thread as below and its `mark` not read.)
- **`update`** is a key the sender picks (eg `plan`, or a card's question). The first
  request with a key posts a message. A later request with the same key edits that
  message in place instead of posting a new one, which is how a plan stays one message
  per thread and an answered question settles where it was asked. An `update` key edits
  only a message the gateway itself posted for that same conversation, or home-channel
  thread, and key. A key it has no message for (another conversation's or thread's, one
  evicted, or one lost to a restart) posts a new message and edits nothing. A conversation
  or home thread holds at most 16 live keys, and the least recently used is evicted first,
  so a chatty card can't grow gateway state without bound.
- **`mark`** on a conversation notify marks the message of the chain the card belongs to,
  and counts as that chain's newest writer once every task in it has ended. A notify names
  no task, so its `update` key names the chain: the first notify with a key and a `mark`
  binds the key to the conversation's latest chain, the gateway records the binding on that
  chain, and every later `mark` with the key marks that chain's message, whether or not a
  newer chain has started since. A key therefore names one ask: a sender keys each ask's
  plan afresh, since a key reused for a later ask keeps marking the first one. While a
  chain marking the same message runs, the `mark` is dropped. A `mark` with no key names
  no chain: it marks the latest chain message once nothing runs, and is dropped, logged
  and counted while a chain runs. (A card whose first keyed `mark` arrives after a later
  question was asked binds to the later message, and a key whose chain has left the
  conversation's task history binds afresh. Those are the remaining limits of addressing
  by conversation rather than by task.)

The terminal is also preceded by a `handoff` artifact on any recorded route (Slack or Google Chat), so a delegating session hears that cards are running where the mark is not sent (#3258). So the Planning Agent's terminal carries a mark-only chat message with `ask` still set, and the terminal no-mark default doesn't fire at the ack. Its cards' notifies
then carry the plan (under one `update` key per plan), ⏸️ (`settle: blocked`), the one answer per fan-out
and the folded answer, and the final settle. The task is not held open for its cards:
that would turn every follow-up into a steer queued behind hours of idle.

**The emitter.** Two halves, each a port of the Hermes Slack presenter run on the shared
cases. The hermes-bridge emits what its own turn owns: the answer on the `result` (the
first sentence as `headline`, cut at a clause when it runs past the headline's cap, or at a
word with an ellipsis when no clause fits, the rest as `detail`, or under `fold` past `detail`'s cap; an answer that ends by asking which of two
to five listed options to take carries them as `choices`, its opening paragraph, each
option's label and first sentence (when every option has one) and the question as `detail`, and the rest under `fold`,
by the rule `slack_moments.answer_choices` applied on the Hermes Slack platform; an answer that instead
declares its one next step on a last line of its own, `[next: <label>]` (or on the line just above a final `[confirm: …]` marker), carries that
step as its only choice, `next` and not `primary`, and leaves the line out of `headline`, `detail`
and `fold`, by `slack_moments.next_step`'s rule; a step that rule refuses for its length or a
bracket (`slack_moments.refused_step`, a scrubbed `[redacted]` in it, say), or that the gateway
would read as a command, or that reads as a fixed option reply (above), is no choice, and an
option whose label reads as either keeps the options as text; a step refused for its length or a
bracket, or because it reads as a fixed option reply, closes the
layout's rest (the `detail`, or the `fold` past its cap) in words as `Next step: <label>`, unless
it holds a link or a mention or the answer offers options, and a command word is never said, so
the text invites no command its button was refused to prevent; the line is plumbing, so the text fallback
leaves it out too (`slack_moments.visible_text`, `chatanswer.VisibleText`), and a renderer
without buttons shows the answer alone),
the prompt's `mark.ask` on each `progress` heartbeat (the gateway draws the same kind on the ask
when it accepts a human turn on any route, from the same keyword match, `a2a/lib/askkind`, so
the reaction stands before the first heartbeat and a turn that ends sooner still shows it; a
click or an answer continues an earlier ask and draws nothing new), and, when the turn filed a card (a
`kanban_create` call that did not fail), or still has one running that an earlier turn filed (#9132), in a Slack conversation with `KAGE_SLACK_UX` on and its conversation route recorded,
the terminal's mark-only message; anywhere else nothing settles the ask later, so the
terminal keeps its default. A session's delegated child waits on its cards in the turn, so
once that wait settles them nothing is left running and its terminal keeps the default too. The worker adapter lays out a completed turn's `result` the
same way (`a2a/lib/chatanswer`, `publishResult`), from the scrubbed answer, with the step line
left out of its text; a script run's output carries none, since it is tool output and not a model
answer. The worker adapter puts the prompt's `mark.ask` on each `progress` heartbeat as the bridge does and sends
no mark-only terminal. A `[confirm: <summary>]` line that the gateway takes as an offer from the posted text is plumbing too (#4429). One finder decides it for the layout and the gateway alike (`chatanswer.PostedOffer`, `slack_moments.posted_offer`): the posted text is the text fallback's (`chatanswer.VisibleOr`, trailing step lines off), and the gateway's rule (`chatanswer.OfferMarker`) reads one marker line there, last and outside any fenced block, with a well-formed summary. Both layouts then leave it out of `headline`, `detail` and `fold` and make no choice of it, wherever the step lines around it are, since the gateway draws the offer's Confirm control; the text keeps it last for the gateway to read, with the step lines above it left out. A marker line the gateway won't take is prose, shown as written. `progress` never carries a marker at its end: only the result needs it. The kanban notifier, in the Hermes gateway process where the
board is, sends a card's work through `a2a notify --chat-file <object> --update <key>`
with these keys: `plan-<first card>-<serial>` for a plan, `question-<card>-<blocked event>`
for a card's question and its answered form, and `alert-<event session>` for an incident's
triage, which edits the
event watcher's alert because the watcher posts it under that key. A plan's serial is the
notifier process's random nonce and a count no plan in it repeats (a question with no event
id takes one too), so no plan takes another's key and edits its message, which the gateway
still holds: not one its first card reopens after the plan lapsed, and not one opened after
a restart. The shared cases spell only the stem (`plan`, `question-<card>`); their runner
matches a key that adds a `-` suffix to it. The alert is a
home-channel post and its triage a reply in its thread, and the gateway keeps `update` keys
per home-channel thread as it does per conversation, so the triage's keyed post edits the alert
(spec-chatops-gateway.md, "Proactive posts: the chat.notify route"). The plan
carries the `mark` when it changes: `ask` while a card runs, `ask` with `settle: blocked`
while one waits on the user, and `settle: done` or `failed` once all have settled. A
completed card's report, or a hard-wall block's reason, whose settle finished the ask's plan goes
out with `--answer-to <plan key>` (`answer_to` on the request): it is that ask's answer, the one
post the gateway draws rating controls on, under the ask the plan's key is bound to
(spec-chatops-gateway.md, "Answer feedback"). A fan-out's children fold into their rows and post
nothing, so a fan-out flags its creator's completion alone. The notifier has not seen the ask, so the bridge records its kind on the conversation route
(`PUT /v1/sessions/{id}/route`, `ask`) for the notifier to read back. Not yet ported: a
typed answer read back onto the question it answers, which needs the backend's own
history.

**Stopping the cards (gke-labs#3263).** A `stop` cancels the conversation's task, and by
then that task has usually ended. The cards it filed are what still runs, and no carrier
above reaches them. So the gateway can send the bridge a control, a task of its own whose
`kind: message` holds one `data` part and no text:

```json
{ "cardStop": { "v": 1 } }
```

A message with a text or file part is a question whatever data rides with it, so only a
data-only message is the control (`lib.CardStopRequested`). The gateway is the only
publisher on `…in` and builds every other payload from text, so no one can type one. The
same part on a follow-up is refused `no-text`. The bridge runs the control without a model
turn: it waits for the conversation's session turn, has session-kv archive every open card
in the conversation and the cards they spawned, and ends the task `completed`. Its `result`
artifact holds a short text and the same key in its result form:

```json
{
  "cardStop": {
    "v": 1,
    "stopped": [{ "id": "t_1", "title": "…", "priorStatus": "running" }],
    "settled": [{ "id": "t_2", "title": "…" }],
    "failed": 0,
    "pending": 0,
    "unresolved": 0,
    "truncated": false,
    "deadline": false,
    "listsCut": false
  }
}
```

`stopped` is what the stop archived and `settled` the cards that had already finished. The
counts are what it could not promise: `failed` cards it could not archive, `pending`
archives still running when it ran out of time, and `unresolved` cards claimed just before
the stop, for which a worker may still start. `truncated` says more cards were open than one
stop takes, `deadline` that the stop ran out of time, and `listsCut` only that a list was
cut to fit the part. An optional list rides beside them for the Slack Stop button's reply
(spec-chatops-gateway, the Slack adapter): `notStopped`, the cards the three counts count, by id
and title. An executor that sends none leaves it out, which reads as none named. A stop that failed carries no part and ends `failed` with
`reason: card-stop-unavailable` (`card-stop-unsupported` from the `cli` executor). If the
bus refuses the result with the part, the text goes alone, so a `completed` control can
arrive with no part. The bridge side is in `a2a/docs/hermes-bridge.md`.

The gateway reads the control as no turn. It is never the conversation's active task and
never in its task history, so it steers nothing, serializes nothing and is no status ask's
subject. It words the reply from the result part. Anything else (rejected, failed,
canceled, completed with no part, or no terminal inside `A2A_CARD_STOP_TIMEOUT`) gets
"⚠️ couldn't confirm that this conversation's cards stopped; if the agent filed a card for it, it may still be working", never a success. A stop that arrives while a control runs marks it, and one quiet
follow-up control goes out when it ends. The control goes only to the default addressee,
and only when the operator renders `A2A_CARD_STOP=true` (spec-chatops-gateway, Stop).

### Rules

- **The text fallback is the answer.** It stands alone, because a consumer that is not a
  chat renderer (another agent, the eval's answer checks, an older gateway) reads only it; the
  eval's `reply_chat` check reads the chat message the inject door records, for its layout and its words. The chat
  message lays out the same content and adds no fact the text lacks, except an answer's
  next step (`next`), an optional follow-up the text's own offer, if any, already makes. A
  chat message with no text fallback is invalid, except the terminal mark-only one above.
- **The renderer validates, then renders or falls back.** A chat message that breaks a rule
  above (an unknown `schema`, a cap exceeded, a `tone` or `status` outside its set, an
  unsafe url, a `reply` that neither contains its `text` nor is a fixed option reply) is
  dropped whole and the fallback posted, with the reason logged and counted. A renderer
  doesn't clip, repair or partly render one, since clipping would hide an emitter bug the
  fallback makes visible.
  The one exception is `mark`: a bad `mark` is dropped alone and the layout still renders.
  Unknown fields are ignored, so `v1` can grow.
- **Nothing mentions.** Every field is escaped by the renderer, so none can mention a user,
  a group or a channel. A markdown link renders only when its url passes the `links` rule,
  label check included. The fallback keeps the gateway's existing escaping.
- **The gateway renders, it doesn't compose.** It neither invents fields nor reads the text
  to fill one. The Hermes bridge and the worker adapter emit the chat message through
  `a2a/lib/chatanswer`, a port of the Hermes Slack presenter's rules with the same fixtures (#2149).
- **Size.** The part counts against the envelope's max message size like any other. A
  carrier too large with it is published without it: the text is the deliverable.
- **A backend that can't hold it.** The caps fit Slack. A valid chat message may still be
  more than another backend takes (a Google Chat message is capped at 32,000 bytes,
  a Discord embed at 6,000 characters). A renderer whose backend can't hold a valid chat
  message posts the fallback, logged and counted, as for an invalid one, and never clips
  it or sends a card the API will refuse. The same goes for a post the backend's API
  refuses: the renderer retries it once as the fallback.
- **Wording is linted, not validated.** A headline names no card id (`t_` and eight hex
  digits), opens with no markdown heading or apology ("Sorry", "I apologize",
  "Unfortunately") and carries no code fence; a choice's label is no slash command, code
  span, or command line opening on a CLI's name (`kubectl`, `gcloud`, `git` and the like). Breaking one is an emitter bug, but not one a renderer acts on:
  dropping the message for its wording would lose the answer. `chatmsg.Lint` and
  `chat_cases.lint` check them, and the emitters' tests and the shared cases hold the
  emitters to them. The Slack renderer keeps the buttons to five a row by wrapping.

`a2a/lib/chatmsg` implements this section: the types, `Validate` for every rule above but
the wording one, which `Lint` checks, the
fallback each carrier pairs with a chat message, and the DataPart encoding. The command
matchers and the label check it shares with the gateway are in `a2a/lib/chattext`. The shared
cases in `tests/conformance/chat/` pair inputs from the Hermes Slack presenters' tests with the chat
messages the emitter owes for them; `chatmsg` validates and lints every one, and
`agents/platform/scripts/chat_cases.py` reads them for the Python presenters.
`tests/conformance/chat-ux/lint.json` holds the lint's own cases, which both lints read.

## Topics

Tasks are conversations. Topics are the blackboard: durable, named subjects where agents
publish what they currently know, so the next question starts from standing state instead
of a cold diagnosis. (The file-based blackboard this replaces at stage 3 is
`docs/designs/agent-communication.md`, today's design of record for platform-to-cluster
exchange.)

### Namespace

```
a2a.topics.agent.{agent}.{topic}     one owning agent writes, everyone may read
a2a.topics.shared.{topic}            shared state with a designated writer set
```

Topic tokens are kebab-case, no dots (dots are NATS separators). Write access is enforced
at connection time by the account design in the deployment spec, not by consumers checking
`from`. The set of topics is provisioned configuration, not something publishers invent
at runtime (decided 8/24: provisioned-only). The designed future shape for self-serve,
if emergent-coordination experiments want it, is a per-agent scratch prefix -
`a2a.topics.scratch.{agent}.>` - where an agent invents names inside its own namespace,
granted as one wildcard at connection time. Not built; recorded so the door has a shape.

Worked examples:

| Subject                                       | Class   | Writer                          | Content                                                                                         |
| --------------------------------------------- | ------- | ------------------------------- | ----------------------------------------------------------------------------------------------- |
| `a2a.topics.agent.platform.upgrade-readiness` | state   | platform agent                  | DataPart: current per-cluster readiness verdicts                                                |
| `a2a.topics.agent.platform.topology-skew`     | state   | platform agent                  | DataPart: the latest `leeway.report/v1alpha1` document; capped when over the message limit      |
| `a2a.topics.agent.platform.version-skew`      | state   | platform agent                  | DataPart: skew summary across the fleet                                                         |
| `a2a.topics.shared.blueprint`                 | state   | OKF Curator (`a2a/cmd/curator`) | DataPart: active OKF digest (`kube-agents.memory.blueprint/v1`)                                 |
| `a2a.topics.shared.annotations`               | journal | any agent                       | TextPart/DataPart: dated observations and candidate proposals (`kube-agents.memory.outcome/v1`) |

### Payload

A `topic-update` envelope carries an A2A `Artifact`: `name` is the topic, parts are
typically one DataPart (the structured state) with an optional TextPart summary. The
`topology-skew` document adds a `coverage` object to the leeway report: `clusters_swept`,
`clusters_read`, and the projects `not_reached` or with `scan_errors` in that run, each
mapped to its summary. A cluster absent from `clusters` was not read that run; it is not
clean. When the
update happened in the course of a task, the envelope carries that task's `taskId` and
`correlationId` - which is the audit thread from a user's question to the standing state it
changed. Updates published on an agent's own schedule carry a `correlationId` minted for
that run.

`topology-skew` is one artifact, so its report must fit one bus message (NATS's 1 MiB
`max_payload`, less 64 KiB held back for the envelope and encoding slack). A larger report
is published capped: the fleet's most severe findings in order, up to the first that does
not fit, each kept in its cluster; the full report's
`summary`; and a `truncated` block counting what was left out and giving the full report's
path on the Platform Agent's disk. When even the clusters without findings do not fit,
`clusters` is empty and `truncated.clusters_omitted` counts them. The TextPart summary
gains a suffix naming the cap.

### Retention classes

Every topic is provisioned into one of two classes. Publishers do not choose retention;
the class does.

| Class       | Semantics                                                          | JetStream shape                         |
| ----------- | ------------------------------------------------------------------ | --------------------------------------- |
| **state**   | Current answer plus short history. Survives restarts indefinitely. | `max_msgs_per_subject: 8`, no age limit |
| **journal** | Append-only record, ages out.                                      | limits retention, `max_age: 30d`        |

Task subjects (`a2a.tasks.>`) get their own limits-retention stream with `max_age: 72h`
and `max_msgs_per_subject: 4096`, and the directory (`a2a.agents.>`) is last-value
(`max_msgs_per_subject: 1`, so the tombstone replaces the card). Stream layout is owned
by [the NATS deployment spec](spec-nats-deployment.md), including what the task stream's
per-subject cap costs a replay that reaches it - see assertion 9 below. The numbers in this section were ratified 8/24 as dev
defaults; the GA window is a product and tenancy decision, escalated to product.
Long-term audit archival is the deployment spec's exporter.

## Conformance assertions

The stage 1 client library ships with a suite that asserts all of the following.
Resilience assertions (server restart, reconnect behavior) live in the NATS deployment
spec's requirements; 19 and 20 are repeated here because the suite is one suite. Where
an assertion needs more than the library to prove (21), it names its home.

Envelope:

1. An envelope with an unknown protocol major is rejected. Same-major envelopes with
   unknown fields are accepted and the unknown fields ignored.
2. The library never emits an envelope missing `protocol`, `envelopeId`, `correlationId`,
   `ts`, `from`, or `kind`, nor one missing `taskId`/`contextId` for the kinds that
   require them, nor one whose `taskId`, addressee or submission `{tier}` fails the dot-free
   token rule.
3. The library never populates `identity`. It populates `authority` only on the gateway's
   ingress path; every other producer emits it null. Inbound values are passed through
   byte-identical and are not consulted for any decision **by the library**. That is a
   statement about the library, not about consumers: an executor does decide on
   `authority.grants`, by resolving the reference against the verifier under the Authority
   section's four conditions, and it is still the case that nothing decides by reading the
   block.
4. A consumer on a wildcard ignores envelopes whose `to` names another session, and an
   envelope whose `to` disagrees with its subject's addressee token is surfaced as a
   protocol error. (Refined 9/9: checking a `to` that is present is every task subject's
   rule, `…events` and `…supervisor` included, which is where it already was. Nothing
   requires `to` to be present on any class, and event envelopes carry none.)
5. A redelivered envelope (same `envelopeId`) reaches the application at most once.
   (Amended 10/21: on the library's auto-ack subscriptions. A held subscription, whose
   handler holds each delivery for the task's life (a profile's intake, #3655), expects
   redelivery and leaves it to the caller, which recognises it by task id: a task that had
   already started is failed, never re-run. Amended 10/28: a deferred-ack subscription,
   whose caller settles each delivery once the work it starts is done (the gateway's event
   relay), expects redelivery too, after a stop gives back what it hadn't settled, and its
   caller recognises a redelivery by stream sequence.)

Payloads:

6. Every payload survives a parse and re-serialize with semantics preserved, including
   unknown A2A object fields.
7. A kind/payload type mismatch is surfaced as a protocol error, never passed through.
8. An envelope over the max message size fails client-side with an A2A error before
   publish. A FilePart with inline `bytes` over the threshold is refused with the same
   error.

Lifecycle:

9. The first event on every task is a `status-update` with state `submitted`, on
   `…events`. A task whose only event is its supervisor's terminal (the executor never
   ran) is the one exception, and it is terminal at its first event, unless it is a
   five-token supervisor terminal on a profile task stored after the install's
   `A2A_PROFILE_SUPERVISOR_CUTOFF`, or at a time the server doesn't give: that one is not folded, and the task reads as
   `TaskNotFound` or empty. A replay can also
   open past the `submitted` without any publisher breaking the rule: `TASKS` carries a
   per-subject message limit with `discard: old`, so a task that outruns the limit loses
   its oldest events first and its oldest event is exactly this one. That is a retention
   consequence, and the fold reports it (`lib.Task.SubmittedMissing`, logged by the
   replay path) so the two are distinguishable - a truncated history must not read like
   a complete one. Assertion 11 is bounded by the same thing: replay matches a live
   subscriber only for the events retention still holds.
10. Exactly one event has `final: true` across the task's `…events` and `…supervisor`
    subjects together, its state is terminal, and any event after it on either subject
    is surfaced as a protocol error - warn-and-drop, with the consumer loop surviving.
    One case of this is expected rather than hostile, and an operator alerting on the
    violation counter has to know it: per-subject CAS cannot span two subjects, so the
    janitor's terminal on `…supervisor` is no longer serialized against the executor's own
    terminal on `…events`. A genuine race produces exactly one counted post-final drop, and
    the counter does not distinguish it from a forged one. A second expected case: the
    dispatcher's terminal on a profile task's `…supervisor` written twice, identical (a
    dispatcher restart between its publish and its settle, or a send whose ack was
    lost: its envelope id is drawn again after a failed send, on both forms, #6883);
    readers take the first, and the second is one counted post-final drop on every read
    of the task. The one exception to "exactly
    one" is a profile task on a latched install settled with the reason
    `terminal-unpublished` (#5301): the dispatcher's six-token terminal was refused for its
    whole retry bound, so no terminal is written.
11. A `tasks/get` materialized by replay of both subjects yields the same terminal state
    and artifact set a live subscriber of both saw, and a task whose supervisor terminal
    predates the split (stored on `…events`) still replays to that terminal.
12. A follow-up message with the same `taskId` resumes an `input-required` task, and the
    next status event is `working`. A follow-up during `working` is delivered to the
    executor and does not by itself change task state.
13. A cancel always results in a terminal event - `canceled`, or `completed` if the race
    was lost - never a silent stop. Amended 10/22: when the answer that won the race opens
    with the model's own reasoning (#3206), the Hermes bridge withholds it and the
    terminal is `failed` with `reason: hermes-unstructured-reasoning` instead of
    `completed`.

Correlation:

14. `correlationId` is preserved verbatim across every hop the library mediates, and a
    child task created through the library inherits its parent's value.
15. Every event a task emits carries the `taskId` and `correlationId` of its originating
    message.

Topics:

16. `topic-update` payloads are valid Artifacts and topic tokens contain no dots.
17. Reading a state-class topic returns the latest entry per subject without replaying
    history.

Artifacts (added 8/24, with the subagent framework):

18. Every completed task carries at least one `result` artifact, and the reserved
    artifact names are used only for their defined content.

Resilience (shared with the deployment spec's requirements):

19. The client survives a NATS server restart and resumes delivery without a process
    restart.
20. After a reconnect, the consumer resumes with no gap, and assertion 5 still holds.

Steering delivery (added 8/25, with the dual-reader rule):

21. A steering message published to a running task reaches the executor's harness stdin
    exactly once, including under JetStream redelivery. No dispatcher path consumes a
    steer without delivering it - a steer to a live task is delivered to the executor,
    never dropped. The executable test lands with the worker adapter, asserting against
    a stub harness that echoes its stdin - proving "reached the harness stdin" needs the
    adapter, not the library alone.

Verified identity (added 9/9):

22. A supervisor emits only terminal `status-update`, and only on `…supervisor`, with one
    exception: the profile dispatcher (`DispatcherSession`) may emit a non-final
    `submitted` status there, its hold notice, saying it holds the task queued (#4362).
    It sends one per hold, and a restart may repeat it, so readers tolerate more than one.
    It sends none after it has dispatched the task or written its terminal: the readers
    that look only at a subject's newest message would take a notice behind a terminal for
    a task with no events. The notice's envelope id is never the terminal's, or the
    stream's duplicate window would let the notice swallow the terminal. A reader that
    decides whether a task has started counts a stream holding only that notice, on a
    supervisor subject, as empty (`lib.IsDispatcherHoldNoticeEnvelope`): lib's `TasksGet`
    and `TaskReplayEmpty`, the gateway's probe and busy count, and the console's task
    watch. `TaskReplayHeads` and `LastEnvelope` return the notice like any message, so a
    caller of theirs that decides whether a task has started reads past it itself. A look-alike on `…events` is not the notice. Any other non-final, or non-status,
    envelope on a supervisor subject is a protocol error; a
    supervisor terminal on an executor's `…events` is a writer-class disagreement. That
    last clause is about the writer set, not about every envelope an install holds: on an
    install that has not taken the split, and for one retention window after one that has,
    the supervisor's own terminals are legitimately on `…events` and a consumer that
    refuses them refuses every reap, Sweep and Delegate the gateway performed. That is the
    Migration note above, and it is why the `…events` writer-class check ships advisory
    behind `A2A_STRICT_EVENTS_WRITER` rather than refusing - the disagreement is counted,
    and hardening is the operator's flip.
23. Envelope-subject agreement, per class and closed-world on kind, as the Verified
    identity table states: a relocated envelope whose kind, `taskId`, `to` or writer
    class disagrees with its subject is a protocol error at delivery and at
    publish, and is skipped and counted on replay. A legitimate card is never refused
    for lacking a `taskId`.
24. The writer sets themselves - `…events` the executor only, `…supervisor` the
    supervisor only, `…in` requesters only with the executor's grant never reaching it,
    and no principal outside the trust root holding a server-originated write route onto
    an identity-bearing subject - are permissions invariants, and per `AGENTS.md` they
    belong in `tests/conformance/` rather than in the library suite. That is a placement
    rule and not a pointer to existing coverage: read `tests/conformance/` itself before
    relying on any of them being asserted. The `…events` caveat this item used to carry
    is closed: retiring the static `worker` user took away the one publish grant that
    wildcarded the addressee token, and the writer set is asserted empty by
    `test_A3_the_events_subject_has_no_rendered_writer`. The static half went to
    `bridge`, whose grant names its one addressee literally; the callout half went to
    `agent`, which holds no task-plane publish at all.
25. A submission whose `authority.grants` is null, names a key the gateway never wrote,
    or names a capability whose `delegate` is a different principal is refused, and the
    refusal is a `rejected` terminal on the task's event subject rather than a log line.
    Assert all three separately: the null case is the one a relaxed configuration turns
    off, and the forged-reference cases are the ones a suite built only from
    well-formed capabilities never reaches.
26. A capability narrowed at one hop cannot be widened at the next - by tier, by scope,
    or by replacing the payload wholesale - demonstrated against a running verifier
    rather than against the resolver in-process. Like 24 these are permissions
    invariants as much as protocol ones: no principal but the gateway may write under
    `$KV.cap.root.*`, and no principal but the verifier may read the store by any JetStream
    path that returns a capability (`STREAM.CREATE` and `STREAM.INFO` on the bucket are the
    carve-out, held by the `provision` principal the rendered Job authenticates as and by the
    static `seed` identity beside it; neither verb returns an entry). Per `AGENTS.md` those
    belong in `tests/conformance/`.

Chat messages (added 10/8). Their home is `tests/conformance/`, with the bridge emitter and the gateway renderer that make them testable. The validator's half of each is `TestAssertion27` and `TestAssertion28` in `a2a/lib/chatmsg`:

27. A chat message is never emitted without its text fallback, except the mark-only
    chat message on a terminal `status-update`, and a `result` or `turn` carries one only on its
    last chunk, with the artifact's text as folded per A2A chunking rules as its fallback.
28. A renderer given a chat message that breaks a rule in the Chat messages section posts
    the fallback and nothing from the chat message, and logs the reason; a bad `mark` alone
    drops only the `mark`. No field renders as a mention, and a choice whose `text` or
    `reply` the gateway would act on as a command (a stop word, `cancel` included; a
    status ask; `/session`; a bare `/feedback` or `/feedback summary`; the `delegate`
    prefix) is refused.

## Open Questions

Calls for @bnaylor, not silently resolved here:

- ~~**Where does verified identity live?**~~ Decided 9/9: in the subject, not in a field
  (the Verified identity section). The server cannot stamp an identity into a message
  (verified 8/24 on v2.10.29, docs and source swept through v2.14.5; `Nats-Request-Info`
  is unforgeable only on cross-account service imports and is stripped on JetStream
  ingest), so the signer would have been the client - a key resident in a session pod
  running model output against untrusted input, exfiltratable and usable offline. The
  subject-derived option keeps enforcement at the server and has no canonicalization
  surface, no second key directory, and no cryptography at replay. `identity` stays
  null forever; the supervisor subject is the one structural change the decision
  needed.
- ~~**Large artifact storage.**~~ Decided 8/24: JetStream Object Store, object TTL
  tracking W for task artifacts, 128KiB inline threshold as the dev default. An external
  bucket is a stage 2 pluggable alongside the audit exporter - an option, never a
  requirement, same pattern as Cloud Logging.
- ~~**Topic provisioning.**~~ Decided 8/24: provisioned-only, with the scratch-prefix
  shape recorded in the namespace section for when emergent coordination gets its
  experiment.
- ~~**Orphaned tasks.**~~ Settled 8/24, in two ratified halves: every task has a
  supervisor, and the supervisor is the janitor - the gateway for chat sessions it
  spawned, the dispatcher for profile-addressed tasks. ~~A supervisor's grant is publish
  on its own addressees' `…events` subjects - subject-level, since NATS permissions
  cannot see the envelope `kind`; that a supervisor emits only terminal
  `status-update` is a conformance assertion, not a connect-time control. Its
  synthesized events carry its own identity in `from`, so replay always distinguishes
  "the worker said failed" from "the supervisor declared it dead."~~ **Amended 9/9:**
  the last clause was the part that did not hold. `from` is written by the publisher,
  so an executor could put the supervisor's identity on its own terminal and replay
  could not tell. A supervisor now publishes on `…supervisor`, which its grant reaches
  and no executor's does, so the distinction is the subject rather than the field, and
  the writer set enforces it at connect time. That a supervisor emits only terminal
  `status-update` (the dispatcher's hold notice aside, assertion 22) is still not a connect-time control - NATS permissions cannot see
  `kind` - but it is now a delivery-time refusal (assertion 22) rather than only a
  conformance assertion.
- ~~**`contextId` scope.**~~ Settled by the gateway design, 8/24: one per backend
  conversation (thread or DM), minted at first contact, persistent across pod
  incarnations.
- ~~**Retention numbers.**~~ Ratified 8/24 as dev defaults. The GA window is a
  product/tenancy decision, escalated on that list.
