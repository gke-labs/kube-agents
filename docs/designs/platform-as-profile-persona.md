# The Platform Persona as an AgentProfile: the Name, the Gateway's Special Cases and the Topics

> **STATUS: draft for a decision.** Nothing here ships. This is the design of
> [#6666](https://github.com/gke-labs/kube-agents/issues/6666) for the epic
> [#6526](https://github.com/gke-labs/kube-agents/issues/6526) (run the platform agent as an
> AgentProfile). Each row below is a proposal, unless the row says that it is decided. A row whose
> decider is the security approver changes a route, a permission, a credential, a data flow between
> pods or what a pod holds, and it needs that decision before any code. The other rows name their
> decider. The security approver answered the five questions and the lane question on 2026-12-18;
> "Questions" has each answer.

The platform agent answers on the bus under the addressee `platform`. Three things tie that name to the
agent's pod of today, and #6666 names each one: the name is reserved for the Hermes bridge, the gateway
has special cases for the name, and the topics below `agent.platform.` belong to the pod's identity.
They are blockers 1 and 8 of the inventory
([`platform-as-profile-inventory.md`](platform-as-profile-inventory.md)). This document says what happens
to each of them when the platform persona runs as an AgentProfile.

## The answer in short

- **The name last.** In step 1 the persona runs on an ordinary profile under an interim name, beside the
  platform agent of today. When the bridge has no work left, ONE change, the cut-over, gives the name
  `platform` to the profile.
- **Step 1 changes nothing that follows the name.** The reserve of the name, the bridge, the gateway's
  special cases and the topics stay as they are. The profile is read-only, publishes no topic and
  starts no child (questions 1 and 3).
- **Step 1 has one new credential.** On `main`, a task with no cluster target is no task of its profile
  at the broker. So the profile reads the audit reports only with a credential for that read. The
  security approver approved it with terms (question 5).
- **The cut-over is its own design.** This document fixes what it must hold. Its rows are written when
  the work list of the bridge is short.
- **We propose that the operator stops the render of Hermes at the cut-over**, not before: until then
  the Hermes container is the executor of `platform`.

The other ways, and why not. The name now, with an install switch between the bridge and the profile:
the two executors share the per-task subjects of the name, so they cannot run side by side, and with the
switch at the profile each thing that still reaches `platform` on the fixed route has no executor.
Another name for good: the default route, the allowed-users lists, the topic names and the word
`platform` in the specifications change for good. A lift of the reserve with no switch: two executors on
one addressee, the case that the reserve stops.

## What must hold

1. One addressee has one executor, in a steady state and in a mixed state (a change, an upgrade, a way
   back).
2. The name `platform` is never silently without an executor: a state with none refuses the task with a
   notice.
3. A profile that runs the platform persona is an ordinary profile: its tasks have a tier, a card,
   checked parameters and a scope. It gets no fixed route.
4. No install changes by an upgrade alone: not the executor of `platform`, not what admission accepts,
   and not what a profile reads.
5. Each topic below `agent.platform.` keeps the writers that it has today, until a decided row moves one.
6. No identity gets wider by the move: not the profile, not a child of it, not a pod or a profile that
   takes a name.
7. A card on DIRECTORY alone never moves the route of `platform`, and a test holds it.

## Decisions

A row that names a piece of today says one of four things. **Stays**: the piece is as today after step 1. **Home**: the piece gets a home, which the row names. **Goes**: the piece goes away, and the row says with what. **Not needed**: no counterpart is necessary, with the reason. A row marked NEW is a piece that the issue text does not name. Rows 1 to 15 are step 1. Rows 16 to 18 are proposals for the cut-over.

| Id  | Piece                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | Decision and proposal                                                                                                                                                                                                                                                                                                                                                                 | Decider                                                                              |
| --- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| 1   | The direction                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | The name last: an ordinary profile under an interim name in step 1, the name `platform` at the cut-over.                                                                                                                                                                                                                                                                              | The lead of the epic (the direction of this design)                                  |
| 2   | NEW. The interim name                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | `platform-persona`. It is a dot-free DNS label, the name plus its longest tier is at most 54 characters (`k8s-operator/api/v1alpha1/agentprofile_types.go:541`, `:563`), and the chart did not reserve it then (the change of row 11 reserves it).                                                                                                                                    | Decided by the assignee of #6666 on 2026-12-17 (an operator sees the name)           |
| 3   | The reserve of the name `platform`: the rule of the CRD (`agentprofile_types.go:542-544`, and the two generated CRD files), the controller (`k8s-operator/internal/controller/agentprofile_identities.go:310-321`) and the chart's list for custom profiles (`charts/kube-agents/templates/profiles.yaml:455`)                                                                                                                                                                                                                                                                                                                            | **Stays** until the cut-over. Proposal for the cut-over design: it decides the guard that takes the place of the CRD rule, and only the profile that the release renders gets the name.                                                                                                                                                                                               | None now; the security approver at the cut-over                                      |
| 4   | The Hermes bridge as the executor of the name: its name value (`a2a/cmd/hermes-bridge/main.go:63`, `a2a/hermes-bridge/bridge.go:310-312`, `k8s-operator/internal/controller/platformagent_a2a_identities.go:441`), its durable `bridge-platform` on `a2a.tasks.platform.*.in` and its publish grant on `a2a.tasks.platform.*.events` (`:464-465`, `:1359`)                                                                                                                                                                                                                                                                                | **Stays**. **Goes** with Hermes at the cut-over (row 16).                                                                                                                                                                                                                                                                                                                             | None now                                                                             |
| 5   | The fixed route of the gateway for `platform`: the task goes on the addressee's `.in` subject with no tier, no card and no parameters, and its grant has the install's tier and scope (`a2a/gateway/profiles.go:208-211`, `:299-307`; `a2a/gateway/authority.go:248-253`)                                                                                                                                                                                                                                                                                                                                                                 | **Stays** for the bridge. **Not needed** for the profile: its tasks take the ordinary profile route (item 3 of "What must hold").                                                                                                                                                                                                                                                     | None now; the cut-over design says what follows it                                   |
| 6   | The default route: `platform` or `session`, and unset means `platform` (`k8s-operator/api/v1alpha1/common_types.go:1310-1313`, `:1552`; `a2a/gateway/config.go:1237`; the operator's fall back in `k8s-operator/internal/controller/platformagent_a2a_manifests.go:5990-6014`)                                                                                                                                                                                                                                                                                                                                                            | **Stays**. In step 1 a person reaches the profile through a client that names an agent (the console, the inject door) or through a session turn that delegates to its card. A default route that names a profile is blocker 9 of the inventory, not this design.                                                                                                                      | None (no change)                                                                     |
| 7   | The rules that the gateway binds to the target `platform`: no DIRECTORY card, its own words for the target, and the delegate lists skip a card of that name (`a2a/gateway/delegatetargets.go:11-13`, `:117-118`, `:127`, `:245`); the gateway takes no DIRECTORY card of that name into its directory, and the cut-over design lifts this rule with the others of the row; no profile parent (`a2a/gateway/delegation.go:567-571`); no wake (`:586-592`); no parameters (`:593-596`); a `platform` task is the parent of no delegation (`:218-232`); the allowed-users lists (`a2a/gateway/config.go:1328-1343`, `delegation.go:666-708`) | **Stay** with the name `platform`. Proposal for the interim profile: the callers of each ordinary read-only profile. While the profile reads the audit reports (rows 11 and 12), the allowed-users lists of `platform` also hold for it; question 2 asks which list holds at which door. Question 2 is decided on 2026-12-18: yes.                                                    | The security approver (question 2)                                                   |
| 8   | The topics `a2a.topics.agent.platform.upgrade-readiness` and `a2a.topics.agent.platform.topology-skew`, which the identities `agent`, `provision` and `seed` publish (`platformagent_a2a_identities.go:1232-1237`, `:979-980`, `:1475-1476`)                                                                                                                                                                                                                                                                                                                                                                                              | **Stay** with their writers. Decided on 2026-12-18 (question 3): the interim profile publishes no topic. A group that moves a writer before the cut-over decides the topic name in its own design.                                                                                                                                                                                    | The security approver (question 3)                                                   |
| 9   | The rule that a profile publishes below `agent.` only the topics of its own name: the operator (`agentprofile_identities.go:386-403`) and the auth callout (`a2a/authcallout/profile_narrowing.go:145-153`)                                                                                                                                                                                                                                                                                                                                                                                                                               | **Stays**, with no change.                                                                                                                                                                                                                                                                                                                                                            | None now; the cut-over design says what a profile of the name `platform` can publish |
| 10  | NEW. The profile of step 1                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Decided on 2026-12-18 (question 1): the tier `read` only, no `publishTopics`, and `delegates` off. Its card declares no `cluster` parameter and the profile has no `clusterRef`, so the gateway gives a task no cluster target (`a2a/gateway/profiles.go:504-513`, `:859-871`) and the task carries no write permit (`a2a/dispatch/admission.go:119-121`).                            | The security approver (question 1)                                                   |
| 11  | NEW. The reader list of the audit-report store. The operator renders it on each install as `fleet-audit,platform` (`k8s-operator/internal/controller/audit_report_store.go:109-118`, `:198-204`). A profile task on the list reads each stream; a task of another profile reads only the stream of its own schedule trigger, and with no trigger it is refused (`agents/platform/scripts/credential_proxy.py:5290-5358`)                                                                                                                                                                                                                  | Decided on 2026-12-18 (question 4): the interim name joins the list only on an install that turns the profile on (row 13), and the change that adds the entry reserves the name in the chart. The eval case of [#8171](https://github.com/gke-labs/kube-agents/issues/8171) asks a question with no trigger and reads the report records, so it depends on this entry and on row 12.  | The security approver (question 4)                                                   |
| 12  | NEW. The broker credential of a task with no cluster target. The dispatcher mints one only as a report credential (the unattended tier with a trigger), as a repository-read credential, or as a claims-only credential for a top-level turn (`a2a/dispatch/dispatcher.go:1524-1535`). The broker treats a claims-only credential as no task (`credential_proxy.py:9065-9068`), so the entry of row 11 alone gives a task of the profile no read                                                                                                                                                                                          | Decided on 2026-12-18 (question 5): a top-level task at the tier `read` of a profile on the reader list gets a credential that the broker holds to the read routes of the audit-report store. It is a new credential shape and mint path, and the answer has its terms. The cut-over design says what the entry `platform` and this credential give the profile that takes the name.  | The security approver (question 5)                                                   |
| 13  | NEW. How the chart renders the profile                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Proposal: the chart renders the profile from a values key of its own, off by default. Decided on 2026-12-18 (a term of the answer to question 4): the change that adds the entry of row 11 adds the name to the chart's reserved list, as for `fleet-audit`.                                                                                                                          | The lead of the epic                                                                 |
| 14  | NEW. The persona text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | **Home**: a new persona folder beside the profile personas of today (`agents/<name>/persona/`), written from the platform's persona texts with the Hermes, kanban and Cluster Agent parts removed. The first release holds only what the case of #8171 needs.                                                                                                                         | The lead of the epic                                                                 |
| 15  | NEW. The skills of the persona                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | **Home**: the persona image carries the skill of the first release, with copies of the shared libraries that its scripts import. Each other skill moves with the group of the inventory that owns its work. `a2a/persona/platform/` stays: it holds the bus skill of the agent's pod (`deploy/docker/Dockerfile:3213`).                                                               | The lead of the epic                                                                 |
| 16  | NEW. When the operator stops the render of Hermes. The work on [#9808](https://github.com/gke-labs/kube-agents/issues/9808) (what stays operator-side) leaves this point to this design                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Proposal: at the cut-over, in this order: the work list of the bridge is empty; the bridge loses the name; the profile gets the name; then the operator renders the pod with no Hermes container. Between the second and the third step the gateway refuses a task to `platform` with a notice. The cut-over design says if the steps are one release or two, and who can start them. | The lead of the epic; the security approver for the permission rows of the cut-over  |
| 17  | NEW. If the Ready condition of the PlatformAgent reads the profile. The work on #9808 leaves this point to this design too                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Step 1: **Not needed**. The interim profile is off by default, and an AgentProfile has its own conditions (`IdentityReady`, `CardPublished`; `agentprofile_types.go:457-473`). Proposal for the cut-over: Ready also needs these two conditions of the profile that holds the name. It reads no count of worker pods: a worker starts for a task.                                     | The owner of the operator ([`docs/ownership.md`](../ownership.md))                   |
| 18  | The end of the interim name                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Proposal: the name `platform` moves to the profile in the cut-over, and the interim name ends. The other way: the interim name stays for good, and `platform` ends with the bridge. This row can wait for the cut-over design.                                                                                                                                                        | The lead of the epic                                                                 |

## Questions

For the security approver. Each question has our recommendation, its reason and the other answers, as
we asked it. Each answer is of 2026-12-18. The answers to questions 1, 3, 4 and 5 and to the lane question are the words
of the security approver in
[the comment on #6526](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689).

1. Is the profile of step 1 read-only: the tier `read`, no `publishTopics`, `delegates` off, no `cluster`
   parameter and no `clusterRef`, so that no task of it carries a write permit (row 10)?

   Recommendation: yes. Reason: the first release holds one persona for one eval case.

   Answer: "yes."

2. Who can ask the interim profile, and which allowed-users list holds at each door that starts a task of
   it (row 7)?

   Recommendation: the callers of each ordinary read-only profile: a person that the ingress admits, a
   session turn, a profile parent with `delegates` on, and a wake. With "yes" to questions 4 and 5, the
   allowed-users lists of `platform` also hold for the interim name. This is one change of the gateway:
   it holds the lists for a second target. The build names the list that holds at each door: chat, the
   console, the inject door, a delegation, the delegate list, a steer into a child and the run of a
   schedule. Reason: with questions 4 and 5, the interim profile is a profile that a person can ask and
   that reads each report stream.

   Decided on 2026-12-18: yes. It is an answer of the security approver to the assignee of #6666.

3. Does the interim profile publish a topic (row 8)?

   Recommendation: no. The two topics that the issue names keep the writers of today.

   Answer: "no."

4. Does the interim name join the reader list of the audit-report store (row 11)?

   Recommendation: yes, with one bound: the operator adds the name only on an install that turns the
   profile on, so no install gets the entry by an upgrade alone (item 4). Reason: the case of #8171 is
   the reason for the first release. The entry has an effect only with question 5. With "no", the lane of
   the first release asks a question that needs no report store, and #8171 waits for the cut-over.

   Answer: "yes, rendered only when the install turns the profile on, with `platform-persona` reserved
   in the chart in the same change."

5. Does a top-level task of a profile on the reader list, at the tier `read` and with no cluster target,
   get a broker credential for the read routes of the audit-report store (row 12)?

   Recommendation: yes, for these routes only and with no permit. Reason: without it the entry of
   question 4 admits nothing for a task with no cluster target, for the interim name now and for
   `platform` at the cut-over. This is a new credential shape: the dispatcher mints it, and the broker
   admits it.

   The other answers. Later: the cut-over design decides it. Then "no" to questions 4 and 5 for step 1:
   the profile ships with no report read, #8171 waits for the cut-over, and step 1 changes no code of
   the gateway, the dispatcher, the broker or the operator. Or no, with another mechanism for the read:
   for example a target for the task, as the project target of
   [`profile-reads-with-no-cluster.md`](profile-reads-with-no-cluster.md). We did not check if such a
   target fits this read.

   Answer: "yes. This is a new credential shape and mint path, approved on these terms:

   - read routes of the audit-report store only;
   - top-level tasks only, nothing below a scheduled chain;
   - no target, and never a permit;
   - both verifiers refuse the claim if they don't know it;
   - the broker side ships a release before the dispatcher mints it."

The lane question. The case of #8171 runs on a lane that renders the profile under the name
`platform-persona` (line 3 of the build list). We asked if that lane fits the case, with "yes" to
questions 4 and 5, and we recommended yes. Answer: "yes."

For the lead of the epic: the end of the interim name (row 18). For the owner of the
operator: row 17.

## What the cut-over design must hold

It holds items 1 and 2 of "What must hold" with an order: the old executor loses the name first, and the
new one gets it last. It also answers these points:

- What follows the fixed route and its grant at the install's tier (row 5), and what happens to each
  rule of row 7 when a profile is the executor of `platform`.
- Who writes the two topics when a profile of the name `platform` can publish below `agent.platform.`
  by the rule of row 9. The third topic there, `agent.platform.curator-outcomes`
  (`platformagent_a2a_identities.go:360`), stays with the identity that writes it today.
- What the entry `platform` of the reader list (row 11) and the credential of row 12 give the profile
  that takes the name.
- The bridge binds its durable before its board and incident answers start
  (`a2a/hermes-bridge/bridge.go:812-840`). A bridge with no intake is new work.
- The TASKS stream keeps a follow-up for up to 72 hours
  (`k8s-operator/internal/controller/platformagent_a2a_manifests.go:4508`), and a pod keeps its bus grant
  until its token ends, one hour by default (`a2a/authcallout/service.go:47-49`).
- The default route, the A2A door and the card-stop control use the default addressee.
- The worker adapter of a session pod knows the name too (`a2a/worker-adapter/delegate.go:109`).
- A draining profile cannot have a reserved addressee as its name
  (`k8s-operator/internal/controller/platformagent_a2a_dispatcher.go:1642-1648`).
- Who can start the move, two PlatformAgents in one namespace, and the way back.
- The front-door split (blocker 13): with the profile as the executor, no Chat Agent stands in front of
  the platform tools. That is a permission row of the cut-over.
- The display of the name (the swarm view, the step view, the wake text).

## The build list

Each line is one pull request, or a small series, with the "Done when" line that it closes. This list
becomes the build issues of #6666. Line 5 of "Done when" holds for each of lines 1 to 3.

1. Persona: the persona folder with the minimal persona and its skill (rows 14 and 15). Closes line 1.
2. Operator, chart, gateway, dispatcher and broker: the entry of the reader list with its condition, the
   credential of row 12, the lists of question 2, the values key and the reserved name (rows 7 and 10
   to 13). Terms of the answers bind this line. The broker side of the credential ships a release
   before the dispatcher mints it, and the change that adds the entry reserves the name in the chart.
   The build shows three more terms of the credential with a test each: "nothing below a scheduled
   chain", "never a permit", and "both verifiers refuse the claim if they don't know it". Closes lines 2
   and 3.
3. Lane: one lane turns the profile on, and the case of #8171 runs there. Closes line 4.
4. The cut-over design (rows 3 to 9, 11, 12 and 16 to 18). Closes line 7.

## What stays out

- The cut-over itself.
- The move of each function of the platform agent to a profile (the other groups of the inventory).
- The front-door split (blocker 13) and a default route that names a profile (blocker 9).
- New topic names.
- The `session` route and its reserve.
- The post of a profile's result to a chat channel
  ([#6668](https://github.com/gke-labs/kube-agents/issues/6668)).

## Done when

The security approver confirms the list below in this document.

For the build of step 1, with code and tests on `main`:

1. A persona folder for the profile is on `main`, and the persona format check (`a2a/cmd/persona`)
   passes for it.
2. The reader list names the interim name only on an install that turns the profile on; a top-level
   task of the profile reads a report record, and its credential reaches no other broker route; at
   each door, a requester outside the list that the answer to question 2 names for that door starts no
   task of the profile and steers into no task of it. A test asserts each.
3. The chart renders the profile only with its values key on, with the tier `read`, no `delegates`, no
   `publishTopics`, no `cluster` parameter and no `clusterRef`, and it refuses a custom profile of that
   name. A render test asserts each.
4. One lane renders the profile, and the case of #8171 is registered there with its red and green
   runs.
5. The tests of today pass with no change: the refusal of a profile named `platform` (the CRD, the
   controller, the chart), the reserved addressees and the delegate lists.
6. A card on DIRECTORY alone never moves the route of `platform`, and a test holds it.

For the design as a whole:

7. The cut-over design exists, with an answer for each of rows 3 to 9, 11, 12 and 16 to 18.

## Checked, and not checked

Read on `main` at `13dd4021b`: each file and line that this document names.

Not checked: what the case of #8171 needs beyond rows 11 and 12 (its skill, its tier and its scope); if
the owner of #8171 accepts a lane under an interim name; if the gateway or the broker stops a confirmed
change at the tier `read`; what the bus does to a live connection at a grant change; which two
verifiers in the code the answer to question 5 means. No test ran.
