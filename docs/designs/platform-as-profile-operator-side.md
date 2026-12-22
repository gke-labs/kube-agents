# What Stays Operator-Side When the Platform Agent's Pod Empties

> **STATUS: draft for a decision.** Nothing here ships. This is the design of
> [#9808](https://github.com/gke-labs/kube-agents/issues/9808) for the epic
> [#6526](https://github.com/gke-labs/kube-agents/issues/6526) (run the platform agent as an
> AgentProfile). Each row below is a proposal. A row whose decider is the security approver changes a
> route, a permission, a credential, a data flow between pods or what a pod holds, and it needs that
> decision before any code. A removal that only follows the decision of another row or of another issue
> has no mark of its own. The other rows name the owner of their area in
> [`docs/ownership.md`](../ownership.md). The security approver answered the six questions of this
> document on 2026-12-18; the rows and [Questions](#questions) record each answer.

The operator renders one pod for the platform agent: the Deployment `<agent>-gateway`, with Hermes, its
sidecars and a shell sandbox beside it. The epic moves the work of that pod to profile workers. Group (j)
of the inventory ([`platform-as-profile-inventory.md`](platform-as-profile-inventory.md)) asks which
pieces stay operator-side once that pod empties. This document has one row for each object of that group
that has no full profile counterpart, for the four pieces that the group text names (the broker, the
scope publisher, monitoring and the report store), and for the four parts that #9808 adds (fleet scope,
the board in chat, Teams, and what goes with the shell sandbox).

## The answer in short

- **What "the removal of Hermes" means in this design.** Two containers leave the pod: `platform-agent`,
  which runs Hermes, and `platform-agent-dashboard`. The task path of the `hermes-bridge` container
  leaves with them. Four things stay in the pod: Session KV, the `agent-api-auth` container with its
  listeners, the `fluent-bit` sidecar and the board relay. The agent API door and the two watchers leave
  that container with their own issues (#9209, #6572), before or after this event.
- **The pod stays, as a state pod.** When Hermes leaves, the pod keeps its two volumes, Session KV and
  the two listeners that only the broker calls. The state homes design keeps the data there: "Each move
  of data is a migration, and nothing in the epic needs one before the retirement step"
  ([`platform-as-profile-state-homes.md`](platform-as-profile-state-homes.md)). Each other duty leaves
  the pod with the work that owns it.
- **The pieces beside the pod stay.** The broker, kube-proxy, the scope publisher Job and the scope
  ConfigMaps each have a caller that is not the agent's pod.
- **Three things go away.** The shell sandbox goes with its last user. The Hermes Teams path goes. The
  kanban board goes, and the Retry and Drop buttons go with it. The board route stays for the dial panel.
- **The retirement of the state pod is not in this design.** It is the move of the data to a home off
  the pod (question 10 of the state homes design).

## Decisions

Each row says one of four things. **Stays**: the operator renders the piece after Hermes leaves.
**Home**: the piece gets another home, which the row names. **Goes**: the piece goes away, and the row
says with what. **Not needed**: no counterpart is necessary, with the reason. A row marked NEW is a piece
that the issue text does not name. "The state pod" is the pod of row 1. `Decided (#9808)` in a row is a
decision of the assignee of #9808 of 2026-12-17 on a product call; this document is its written record.
`Decided (approver)` in a row is the answer of the security approver of 2026-12-18 to the question that
the row names
([the questions](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7821332675),
[the answer](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689)). Text in
quotation marks behind it is the approver's own, and each term in it is a term of the approval.
[Questions](#questions) has each answer in full.

| Id  | Piece                                                                                                                                                                                | Decision and proposal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | Decider                                                                                                 |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| 1   | The Deployment `<agent>-gateway`, its pod spec and its PDB                                                                                                                           | **Stays**, as the state pod, until its data has a home off the pod. It holds the two volumes, Session KV (row 3), the listener container (row 4), the log sidecar (row 6) and the board relay (row 25). It holds no model harness. Replicas stay at most 1. Decided (approver): "yes. Session KV's new, narrower broker role is a new grant, approved on these terms: it's admitted only on the routes it calls; the broker accepts the new audience a release before the token is rendered."                                                                                                                                                                                                                                                                                                                                                             | **Security approver** (question 1)                                                                      |
| 2   | The Hermes container `platform-agent`, the dashboard container, and the passthrough of user sidecars, init containers and extra volumes                                              | **Goes** with Hermes. This design gives a profile no passthrough field. When the operator stops the render of Hermes is not in this design: it follows the design of #6666 and the removal plan of the epic.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Operator and install                                                                                    |
| 3   | Session KV. NEW: its start and its image                                                                                                                                             | **Stays** in the state pod. The entrypoint of the Hermes container starts it today, from the agent image. So it needs a container of its own that mounts the two volumes, and an image that the install keeps when the Hermes image goes. It calls the Hermes API on the loopback today; the build lists these calls, and the one that starts a triage turn goes with the watchers (#6572). It reports the dial to the broker with the chat-role token of the Hermes container; the answer to question 1 gives it a new, narrower role (row 1). It reads the chat report record of a fleet-audit job of Hermes through the shell sandbox while the sandbox is on, and it opens the file itself when the sandbox is off. So this read has a form with no sandbox; where those jobs write the record then is a question of their own move (row 23).         | **Security approver** (question 1)                                                                      |
| 4   | The `agent-api-auth` container                                                                                                                                                       | **Stays** for the report store listener (port 8700) and the findings listener (port 8701, state homes design). Its other duties leave. The agent API door on 8643 goes with #9209. The event watcher and the drift detector stay in this container until phase 2 of the plan of #6572 in [`scheduling-on-profiles.md`](scheduling-on-profiles.md): "each watcher runs under its own ServiceAccount". That plan names no pod for a watcher after phase 2. Proposed here: an operator-rendered workload for each watcher, with no volume of the state pod; the design of #6572 confirms or changes it. Decided (approver): yes, that the container stays (row 1).                                                                                                                                                                                           | **Security approver** (question 1)                                                                      |
| 5   | The startup and readiness probes, and the Ready condition                                                                                                                            | **Home**. The probe of the state pod calls `GET /healthz` of Session KV on the loopback, by exec as today. The Ready condition keeps its rule: a ready replica of `<agent>-gateway` and each split workload. It reads no port of Hermes. If Ready also reads the pool of the platform profile is a row for the design of #6666.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Operator and install; #9209 waits for this row                                                          |
| 6   | The `fluent-bit` container and its ConfigMap                                                                                                                                         | **Stays** until the state pod retires. The telemetry design leaves it out with these words: "They stay until that pod retires." Decided (approver): yes (row 1).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | **Security approver** (question 1)                                                                      |
| 7   | The `managed.env` keys                                                                                                                                                               | **Stays** for the keys that Session KV and the dial code read (the dial level and the admin list follow #6673). The stall-watch keys go with the stall watch, which becomes a script run of the schedule track. The Pub/Sub keys follow the Pub/Sub adapter of group (a). The Teams keys follow row 28. `GATEWAY_ALLOWED_USERS` goes with Hermes; we found no reader of it in this tree.                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Operator and install                                                                                    |
| 8   | The agent settings ConfigMap                                                                                                                                                         | **Goes** when Hermes and the shell sandbox are gone: these two mount it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Operator and install                                                                                    |
| 9   | The env of the Hermes container: OTel, `spec.deployment.env`, `AGENT_BROWSER_ARGS`, the home-cluster context, `GITHUB_ORG`, the bus and notify variables                             | **Goes** with the Hermes container. The broker keeps its own copies of the home-cluster context and `GITHUB_ORG`. A profile task takes its target from the task credential, and a profile pod gets no exporter (telemetry design). The bus URL and credential stay for the board relay (row 25). The home-channel post of profile work is not in this design (inventory blocker 5).                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Operator and install                                                                                    |
| 10  | The agent config ConfigMap `<agent>-config`                                                                                                                                          | **Stays** for its key `scope.json` (row 13). Its Hermes keys go with Hermes: `managed-config.yaml`, `leader_elect.py` and the profile overlays. Its key `managed.env` follows row 7.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | Operator and install                                                                                    |
| 11  | The Secret-env hash stamp                                                                                                                                                            | **Stays** on each workload that reads Secret env: the broker, the A2A workloads, the Teams inbound receiver and the state pod.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | Operator and install                                                                                    |
| 12  | The scope publisher Job with its ServiceAccount, Role and NetworkPolicy, and the two ConfigMaps that it writes                                                                       | **Stays** (part 1). Two decided designs keep it as the source of the fleet list. The Job does not call the agent's pod. NEW: it runs from the agent image today, so it needs an image that the install keeps when the Hermes image goes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Operator and install                                                                                    |
| 13  | `scope.json` and the scope env                                                                                                                                                       | `scope.json` **stays**: the Job, the broker, kube-proxy and the A2A gateway mount it. `KUBEAGENTS_SCOPE_FILE` stays on the Job and for the board snapshot of Session KV. `RECONCILE_PROJECT` **goes** with Hermes: the operator pins it empty, and its one reader builds Hermes profiles. A profile worker mounts no scope file today, and this design adds none. It gets no `fleet_scope` tool (row 11 of the reads design; #6667 owns the other answers).                                                                                                                                                                                                                                                                                                                                                                                               | Operator and install                                                                                    |
| 14  | The minimal ClusterRole and the local Role, with their bindings                                                                                                                      | **Stays** for the broker's ServiceAccount: the broker and kube-proxy run as it. The ServiceAccount of the agent's pod leaves both bindings when the watchers leave the pod (#6572). After that, no process of the state pod has a Kubernetes grant. Decided (approver): "yes, once the watchers have left the pod."                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | **Security approver** (question 2)                                                                      |
| 15  | The leader Role and its binding, the Lease, the leader election env and the `is-leader` label                                                                                        | **Goes**. The operator renders at most 1 replica, and at 1 replica nothing runs the election. The label goes when its readers go: the chat scrapes (row 21) and the usage poller (#9810). Decided (approver): yes, with row 14.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | **Security approver** (question 2)                                                                      |
| 16  | The agent Service                                                                                                                                                                    | **Goes**. Its `api` port goes with the door (#9209). Its `dashboard` port goes with Hermes. The Service of the report store stays, and the one of the findings listener when the operator renders it. The StatefulSet form of the pod names this Service, so that form keeps a Service with no port for a caller.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Operator and install                                                                                    |
| 17  | The NetworkPolicy of the agent's pod, the FQDN policy and the egress allowlist policy                                                                                                | **Stays, narrower.** Ingress: the broker's pods, to the two listener ports; and the operator's pods and the metrics scraper, to the one metrics port of row 33. The door rule goes with #9209. Egress: only what Session KV, the listeners and the board relay call. The rules for the model gateway, public HTTPS, the token minter, the memory service, the OTel collector and the sandbox go with their users. The FQDN policy and the allowlist policy go when the pod has no public egress. Decided (approver): "yes, as described: the broker on the two listener ports, the operator and the scraper on one metrics port, and only the egress the remaining processes need."                                                                                                                                                                       | **Security approver** (question 3)                                                                      |
| 18  | The credential broker, with its exec tier                                                                                                                                            | **Stays.** It mounts nothing of the agent's pod. Its one call into that pod is the report store (and the findings listener when it is on).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | No decision needed                                                                                      |
| 19  | The report store                                                                                                                                                                     | **Stays** in the state pod: the listener in `agent-api-auth`, the tree on the data volume, the broker as its only caller, as [`fleet-audit-report-store.md`](fleet-audit-report-store.md) built it. Its home off the pod is part of the retirement. Decided (approver): yes (row 1).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | **Security approver** (question 1)                                                                      |
| 20  | kube-proxy                                                                                                                                                                           | **Stays** (part 4): session pods and routed profile workers call it. Only its caller entry for the shell sandbox goes, with row 23.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Kubernetes API proxy                                                                                    |
| 21  | Monitoring: the scrapes of the watcher port and of the chat metrics port, each in the three scrape forms of the chart, with their two metrics Services and their NetworkPolicy       | The scrape of the watcher port gets a **home**: it follows the watcher to its own workload (#6572). The scrape of the chat metrics port **goes** with Hermes; the A2A gateway has its own chat counters. The policy goes with the two. A profile pod gets no scrape target (decided, telemetry design). The other scrapes stay.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Operator and install                                                                                    |
| 22  | The health rules                                                                                                                                                                     | `KubeAgentsClustersUnwatched` **stays** and follows the watcher's gauges. `KubeAgentsBackgroundTasksGivingUp` **goes** with the kanban board: only the chat metrics listener serves its counter. `KubeAgentsScrapeBroken` loses a job in the same change that removes its scrape. What feeds the usage counters is #9810.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Operator and install                                                                                    |
| 23  | The shell sandbox with its Service, ServiceAccount, NetworkPolicy, volumes and key; `shell-memory-guard.py` and `kubectl-admit.py` in it; its token at the broker and at kube-proxy  | **Goes** with its last user (part 4). Its users are the Hermes terminal, the skill scripts of Hermes, and the platform scripts that run commands through `sandbox_exec`. These scripts are on more than one track: the schedule track, the dial and post-merge code, the forge and token code. Session KV, which stays, reads one record through it, and that read has a form with no sandbox (row 3). The operator refuses an install with no sandbox today; the build removes that refusal, the sandbox's caller entries and its place in the Ready condition. The worker image keeps its own copies of the two files. Decided (approver): "yes, after every caller has moved, the dial switch runs included. No CRD field is removed."                                                                                                                 | **Security approver** (question 4)                                                                      |
| 24  | `automerge_switch.py` and the install switches (question 13 of the state homes design)                                                                                               | **Home**: the broker. The script has three run forms. An admin's dial action starts the switch run: for a repository it can close the pending pull request of the opposite state, delete its branch, and open one new pull request to the rules file. Each read of the board snapshot starts the two check runs, which open nothing. Decided (approver): "the broker. This is a new route, approved as one fixed operation: it takes only repo, kind, environment and state; the broker builds the branch name itself, and may only close or delete switch branches; the dial and write-mode gates stay as they are; no profile gets proposal-close or branch-delete." Session KV asks the broker for the switch run, and no model is in the path. Question 5 has the list of the install switches, and it also says what is open for the two check runs. | **Security approver** (question 5); the owner of the dial and post-merge code reads the answer after it |
| 25  | The board route `chat.board`. NEW: its relay                                                                                                                                         | **Stays** while the dial panel uses it (#6673; part 2). The relay stays in the state pod. It is a part of the Hermes bridge today; the build keeps the relay and drops the task path to Hermes. It keeps the Session KV key and only the two bus subjects of the board. Decided (approver): "yes, with only the two board subjects and no new identity or stream grant."                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | **Security approver** (question 6)                                                                      |
| 26  | The Slack Home tab                                                                                                                                                                   | **Stays.** The A2A gateway draws it from the board snapshot of Session KV. The section of running cards has no source when the kanban board goes. Decided (#9808): accepted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Decided (#9808); the build: Agent-to-agent bus                                                          |
| 27  | The board-health Retry and Drop buttons                                                                                                                                              | **Goes** with the kanban board and its board-health job. The state homes design records that the scheduling inventory retires the two kanban jobs with kanban. Decided (#9808): accepted.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Decided (#9808); the build: Agent-to-agent bus                                                          |
| 28  | Teams on Hermes: the value `hermes` of `spec.integration.teams.backend`, the operator switch `A2A_TEAMS_BACKEND`, the Teams env, the `teams-platform` plugin and its relay transport | **Goes** (part 3). The A2A gateway's Teams backend is the one consumer. It is that today for an install that names no backend, unless the operator runs with `A2A_TEAMS_BACKEND=false`. The value `hermes` and that operator switch go. An install on Hermes moves to `gateway` before Hermes goes; the upgrade table gets the row. The bot secret is in the broker only, so no credential moves. Decided (#9808): accepted.                                                                                                                                                                                                                                                                                                                                                                                                                              | Decided (#9808); the build: Agent-to-agent bus                                                          |
| 29  | CR fields `spec.mode`, `spec.scope.*`, `spec.storage.*`                                                                                                                              | `spec.mode` is **not needed**: it is deprecated and ignored today. `spec.scope.*` **stays** (row 12). `spec.storage.*` **stays** while the state pod holds the volumes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Operator and install                                                                                    |
| 30  | CR fields `spec.integration.*`, forges, repositories, github                                                                                                                         | **Stays**: the A2A gateway and the broker read them. Only the Teams value of row 28 goes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Operator and install                                                                                    |
| 31  | CR fields `spec.harness.*`                                                                                                                                                           | `hermes`, `tuning` and the two `experimental` fields **go** with Hermes and the sandbox; the field of the shell sandbox is ignored and not removed (question 4). The cluster, location, project and universe fields **stay** for the broker. `eventWatcher`, `driftDetector` and `stallWatch` follow their producers. `memory` follows #9812. `retention` stays while the state pod holds the data. `sessionWorker` stays.                                                                                                                                                                                                                                                                                                                                                                                                                                | Operator and install                                                                                    |
| 32  | CR fields `spec.deployment.*`, `spec.security.*`, `spec.telemetry`, `spec.networkPolicy.*`                                                                                           | `deployment` **stays** for the state pod and the broker; its passthrough fields go (row 2). `agentAPIAuth` holds the resources of the container of row 4 and stays with it. `security` and `telemetry` **stay**. `networkPolicy` stays for the other pods; `agentAPIClients` goes with #9209. A field that goes is first ignored with a condition on the resource, and a later API version removes it.                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Operator and install                                                                                    |
| 33  | NEW: what the two metrics listeners of the pod feed beside the usage counters: `status.storageStatus` with `DataVolumeNearlyFull`, `ScopeUndeclared`, `KanbanDispatcherFailing`      | The storage status and `DataVolumeNearlyFull` **stay**: the state pod keeps the data volume. Their reading comes from the event watcher today. When the watcher leaves (row 4), the listener container serves the reading on one metrics port, and the NetworkPolicy keeps its rule for the operator's pods and the scraper on that port (row 17). `ScopeUndeclared` follows the watcher (#6572): it reads the watcher's cluster series. `KanbanDispatcherFailing` **goes** with the kanban board: only the chat metrics listener serves its series. Decided (approver): yes, for the rule on the one metrics port (row 17).                                                                                                                                                                                                                              | **Security approver** (question 3)                                                                      |

## Questions

For the security approver. Each question has our recommendation and its reason. A recommendation is a
proposal: the question stays open until the approver answers it in this document. The approver answered
the six questions on 2026-12-18
([the questions](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7821332675),
[the answer](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689)). Each
"Decided" paragraph below has the answer in the approver's words.

1. After Hermes leaves, does the pod stay as a state pod that holds Session KV, the listener container
   with the report store and the findings listener, the log sidecar and the board relay (rows 1, 3, 4, 6
   and 19)? And which broker role does Session KV keep?

   Recommendation: yes. Session KV gets a role for the routes that it calls, the dial report among them,
   in the place of the chat role of the Hermes container. The build lists these routes.

   Reason: the state homes design keeps the data on that pod and proposes no move before the retirement
   step. The other way is a store off the pod now, which is a migration that nothing in the epic needs.
   The chat role also reaches the chat relay, the MCP relay and the Pub/Sub relay, which Hermes used.

   Decided on 2026-12-18: "yes. Session KV's new, narrower broker role is a new grant, approved on these
   terms: it's admitted only on the routes it calls; the broker accepts the new audience a release before
   the token is rendered." The second term is an order of releases: the release that renders the token
   of the new role comes after a release whose broker accepts its audience.

2. Does the ServiceAccount of the state pod lose each Role and ClusterRole binding when the watchers
   leave the pod (rows 14 and 15)?

   Recommendation: yes.

   Reason: the code gives the two reasons for these subjects: the watcher joins the management cluster,
   and the drift detector reads the object that an audit record names. Session KV and the listeners need
   no grant of their own.

   Decided on 2026-12-18: "yes, once the watchers have left the pod."

3. Does the NetworkPolicy of the state pod admit only the broker's pods to the listener ports and, for
   the storage reading, the operator's pods and the scraper to one metrics port; and only the egress that
   its remaining processes need (rows 17 and 33)?

   Recommendation: yes. The build lists each outbound call of Session KV before it removes a rule.

   Reason: the rules for the model gateway and for public HTTPS exist for Hermes. The operator reads the
   figure of the data volume from a port of the pod today, and the policy has that rule.

   Decided on 2026-12-18: "yes, as described: the broker on the two listener ports, the operator and the
   scraper on one metrics port, and only the egress the remaining processes need." The same comment
   answers the ingress rule of the usage counters
   ([#9810](https://github.com/gke-labs/kube-agents/issues/9810)): the old rule on the state pod is
   dropped, unless this question still uses it. Rows 17 and 33 keep one rule for the operator's pods and
   the scraper, on the one metrics port, for the storage reading. This document did not read if the old
   rule of that answer is this rule; the design of #9810 compares the two.

4. Does the shell sandbox go away when its last user is gone, with its caller entries at the broker and
   at kube-proxy (row 23)?

   Recommendation: yes.

   Reason: a profile worker runs its commands in its own pod and reaches the broker and kube-proxy with
   the task credential. The sandbox then has no caller.

   Decided on 2026-12-18: "yes, after every caller has moved, the dial switch runs included. No CRD field
   is removed." So the field of the shell sandbox in the API stays when the sandbox goes: the operator
   ignores it, as row 32 says for a field that goes, and this answer covers no later removal of it.

5. What carries `automerge_switch.py` and the install switches (row 24)? This is question 13 of the
   state homes design, which has no recommendation. The security approver decides it now, and the owner of
   the dial and post-merge code reads the answer after it (a decision of the assignee of #9808 of
   2026-12-17). The answer is written into that question in the same change that records it here.

   Recommendation: the broker, for the three run forms of row 24. This proposal has less ground than
   the other rows: it adds a duty to the broker, and we did not read each install switch.

   Reason: one switch run can close a pull request, delete a branch and open a pull request, and no
   profile has the first two verbs. An admin's dial action starts the switch run, and the dial report
   already goes to the broker from the one principal that may report the dial. The two check runs only
   read.

   Decided on 2026-12-18: "the broker. This is a new route, approved as one fixed operation: it takes
   only repo, kind, environment and state; the broker builds the branch name itself, and may only close
   or delete switch branches; the dial and write-mode gates stay as they are; no profile gets
   proposal-close or branch-delete." The answer also asks for two things: "Please list every install
   switch the sandbox runs, so nothing is left behind, and record the answer in question 13 of the state
   homes design." The list is below, and question 13 of
   [`platform-as-profile-state-homes.md`](platform-as-profile-state-homes.md) has the answer.

   The approval is for one fixed operation, the switch run. The two check runs only read. How they run
   with no shell sandbox is a point of the build, with the owner of the dial and post-merge code; this
   answer gives them no operation of their own.

   The install switches in the shell sandbox, read in the code on `main` at `60784c87e`. The operator
   delivers three switches to the sandbox, and the entrypoint of the sandbox writes each one to a
   root-owned file under `/run/kube-agents-sandbox`. `kubeagents_switches.py` is the one reader of these
   three files. A switch reads as `off` unless the install sets a value that the switch knows.

   | Switch                        | Values beside `off` | Read through `kubeagents_switches.py` by                                                                                                       |
   | ----------------------------- | ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
   | `KUBEAGENTS_DIAL`             | `on`                | `dial_state.py`, `automerge_switch.py`                                                                                                         |
   | `KUBEAGENTS_AUTOMERGE`        | `practice`, `on`    | `automation_rules.py`, `post_merge_offer.py`, `post_merge_stepdown.py`, `audit_report.py` of the fleet-audit skill, and the broker             |
   | `KUBEAGENTS_POST_MERGE_CHECK` | `silent`, `report`  | `post_merge_check.py`, `post_merge_environment.py`, `post_merge_edited.py`, `github_scan_gate.py`, `dial_state.py`, and the `pr_opened` plugin |

   The module answers from the managed `.env` where that file exists, then from the file of the sandbox,
   then from the environment. So a reader in the agent's pod gets the value of the managed `.env`, a
   reader in the sandbox gets the value of the sandbox's file, and the broker gets the value of its own
   environment. The broker also reads `KUBEAGENTS_DIAL` from its environment, with its own code. The
   copy in the sandbox goes with the sandbox (row 23): each script of the table that runs there needs
   its switch from another carrier when it moves. This document did not read where each script runs;
   the move of each one says it. The entrypoint also writes other values of the operator to files of
   that folder: the scope bit, the audit auto-promote bit, the kubectl cost tier and the memory limit.
   They are no switch of `kubeagents_switches.py`, and this document did not read their readers. The
   build that removes the sandbox lists them.

6. Does the board relay stay in the state pod with the Session KV key and only the two board subjects of
   the bus (row 25)?

   Recommendation: yes, while the dial panel uses the route.

   Reason: the relay has no model in its path, and the bus grants name it as the one reader of the board
   subject. A call from the A2A gateway to Session KV over the network is a new route into the pod.

   Decided on 2026-12-18: "yes, with only the two board subjects and no new identity or stream grant."

## The build list

Each line is one pull request, or a small series, with the "Done when" line that it closes. This list
becomes the build issues of #9808.

1. Operator: render the state pod with no Hermes container when the work is on profiles; Session KV in
   its own container; the new probe (rows 1 to 5, 7 to 11 and 13). Closes lines 1 and 2. The new broker
   role of Session KV comes on the two terms of the answer to question 1: the broker admits it only on
   the routes that Session KV calls, and the broker accepts the new audience one release before the
   operator renders the token. The build lists two routes for that role: `POST /v1/dial`, the report
   of the dial's level, and `POST /v1/track-record`, the report of the post-merge counts. Session KV
   has one more call to the broker that is not on the list, the post of a report card to Slack on
   `POST /v1/chat/slack/api`: it runs only with `SLACK_RELAY_URL` set, and the operator does not render
   that variable.
2. Operator: remove the subjects of the agent's pod from the bindings; narrow the NetworkPolicy; remove
   the agent Service (rows 14 to 17). Closes lines 3 and 4.
3. Bus: the board relay with no task path to Hermes, and its narrower bus grants (rows 25 to 27). Closes
   line 5.
4. Chart and operator: the scrapes, the policy, the rules and the storage reading (rows 21, 22 and 33).
   Closes line 6.
5. Operator: the image of the scope publisher Job and of Session KV (rows 3 and 12). Closes line 7.
6. Teams: remove the Hermes path, with the upgrade row (row 28). Closes line 8.
7. Broker and Session KV: the one fixed operation of the broker for the switch run, on the terms of
   the answer to question 5, and a carrier for each install switch that a moved script reads (row 24).
   Line 9 needs it.
8. Operator: remove the shell sandbox and its caller entries, after each caller has moved, the dial
   switch runs included (rows 20 and 23). Closes line 9.
9. API: ignore each field that goes, with the reference pages (rows 29 to 32). A later API version
   removes an ignored field. The field of the shell sandbox is not removed (question 4). Closes
   line 10.

## Handed to other designs

Some rows leave a point to another design of the epic. Each point needs a row there.

- #6666 (the platform persona as a profile): when the operator stops the render of Hermes (row 2), and
  if the Ready condition also reads the pool of the platform profile (row 5).
- #6572 (the watchers): a yes or a change for the workload that row 4 proposes for each watcher after
  phase 2, with its scrape and its gauges (rows 4, 21, 22 and 33).
- #9810 (the usage counters): what feeds the counters, and the readers of the `is-leader` label (rows 15
  and 22).
- #9812: the CR field `spec.harness.memory` (row 31).
- #9209 (the agent API door): the door on 8643, its Service port, its NetworkPolicy rule and the field
  `agentAPIClients` (rows 4, 16, 17 and 32).
- #6673 (the dial): the dial level and the admin list in `managed.env`, and the end of the board route
  (rows 7 and 25).

## What stays out

- The retirement of the state pod, and each move of data off it (question 10 of the state homes design).
- The agent API door (#9209) and the web console (#9208).
- Telemetry and log shipping for profile pods (#6674), the dial panel (#6673), and the usage counter
  poller (#9810).
- How the platform persona runs as a profile, and when the operator stops the render of Hermes (#6666).
- The move of the watchers (#6572) and of each script that uses the shell sandbox.
- Any change of code. This document changes no code.

## Done when

For this document: the security approver answers its six questions, and the answers are recorded here.
The answers of 2026-12-18 are in [Questions](#questions).

For the build of #9808, with code and tests on `main`:

1. With the platform work on profiles, the operator renders `<agent>-gateway` with no Hermes container
   and no dashboard container. A test of the operator asserts the container list.
2. No probe of that pod names port 8642. The readiness probe names the health route of Session KV.
3. The ServiceAccount of that pod is a subject of no RoleBinding and of no ClusterRoleBinding. A
   conformance test asserts it.
4. The NetworkPolicy of that pod admits ingress only from the broker's pods to the listener ports, and
   from the operator's pods and the scraper to one metrics port. It has no egress rule for the model
   gateway or for public HTTPS. A conformance test asserts it.
5. The A2A gateway gets the board snapshot and sends a dial action with no Hermes bridge in the pod.
6. The chart renders no scrape and no rule that reads a port of Hermes, each job that
   `KubeAgentsScrapeBroken` lists has a scrape, and the storage status has a reading with no watcher in
   the pod.
7. The scope publisher Job and the Session KV container run from an image that the install keeps when
   the Hermes image goes.
8. The API refuses the value `hermes` of `spec.integration.teams.backend`, the operator has no switch
   that keeps an install on the Hermes Teams path, and the upgrade table has the row.
9. The operator renders no shell sandbox, the broker and kube-proxy have no caller entry for it, and
   the Ready condition does not read it. The change removes no CRD field.
10. Each CR field that goes is ignored with a condition, and the reference pages say so.

What these lines need from other work: the platform persona as a profile (#6666), the removal of the
door (#9209), the move of the watchers (#6572), the move of each caller of `sandbox_exec` (they are on
more than one track), the counters of #9810, and the broker's operation for the switch run (question 5).

## Checked, and not checked

Checked in the code on `main` at `f93e3a4f3`, on 2026-12-17. `op/` is `k8s-operator/internal/controller/`,
PAM is `op/platformagent_manifests.go`, PAC is `op/platformagent_controller.go`, and `P/` is
`agents/platform/scripts/`.

- The containers of the pod: `platform-agent` (PAM:6501-6540), the dashboard (PAM:6542-6728),
  `fluent-bit` (PAM:6731-6784), the bridge (`op/platformagent_a2a_bridge.go:494-521`), and the native
  sidecar `agent-api-auth` (PAM:4857-5017).
- No Envoy runs in the agent's pod. The inventory row says "Envoy API auth on :8643"; the listener on
  8643 is a Python handler of the broker code (`deploy/shared/start-services.sh:1451-1453`,
  `P/credential_proxy.py:9917-9923`).
- `agent-api-auth` starts the event watcher, the drift detector, the report store and, behind a switch
  that the operator does not set yet, the findings listener (`deploy/shared/start-services.sh:950`,
  `:1184`, `:1337`, `:1377`; `op/findings_listener.go:24-27`).
- The entrypoint of the Hermes container starts Session KV (`deploy/shared/docker-entrypoint.sh:2353-2369`).
  Session KV has `GET /healthz` (`P/session_kv_server.py:3051`), calls Hermes on the loopback
  (`P/session_kv_server.py:394-395`), reads the chat report record of a fleet-audit job
  through the sandbox when the sandbox is on, and from the file itself when it is off
  (`P/session_kv_server.py:6622-6648`), and reports the dial with the broker token of its container
  (`P/dial_state.py:411-448`).
- `agentAPIProbe` calls `127.0.0.1:8642/api/sessions`; only `platform-agent` uses it, for startup and
  readiness (PAM:6282-6302, PAM:6536-6537). Ready needs a ready replica of `<agent>-gateway` and each
  split workload, the shell sandbox among them (PAC:6140-6145, PAC:5478-5600).
- The bindings: the minimal ClusterRole and the local Role have two subjects each, the broker's
  ServiceAccount and the one of the agent's pod (PAM:7077-7105, PAC:5382-5386, PAC:5401-5404). kube-proxy
  runs as the broker's ServiceAccount (`op/kube_proxy_manifests.go:246`). The leader Role has one subject
  (PAM:7434). The operator renders at most 1 replica (`op/manifest_helpers.go:72-84`).
- The agent Service, the PDB and the three policies select only `app: <agent>-gateway` (PAM:7264-7310,
  PAM:7335-7354, PAM:7849-8171, PAM:7458-7564, `op/platformagent_egress_policy.go:480-484`). The API rule
  of the policy admits the web console and `agentAPIClients`, not the namespace as the inventory row says
  (PAM:7800-7847). Its rules for the two metrics ports admit the collector's namespace and the operator's
  pods (PAM:7881-7911).
- The broker mounts no volume of the agent's pod, and its one call into it is the report store Service,
  which selects `app: <agent>-gateway` (`op/audit_report_store.go:198-227`).
- The scope publisher Job runs `scope_publisher.py` from the agent image with its own ServiceAccount and
  calls only the broker and the API server (`op/platformagent_scope_publisher.go:103-108`, `:496-505`).
  `scope.json` is a key of `<agent>-config`, and four pods beside the agent's pod mount it
  (`op/platformagent_scope_publisher.go:558-573`, `op/credential_proxy_manifests.go:1095-1098`,
  `op/kube_proxy_manifests.go:349-355`, `op/platformagent_a2a_manifests.go:10794-10806`).
- kube-proxy is one Deployment with two replicas, not two Deployments (`op/kube_proxy_manifests.go:70-75`).
  Its callers are the shell sandbox, session pods and routed profile workers
  (`op/kube_proxy_manifests.go:544-553`, `op/kube_proxy_profiles.go:353-380`).
- The operator refuses an install with the sandbox off (`op/shell_sandbox_manifests.go:436-456`).
  `dial_state.py` runs `automerge_switch.py` through `sandbox_exec`: the switch run after a dial action,
  and the two check runs from the board snapshot (`P/dial_state.py:394-395`, `:549`, `:668`, `:787-803`).
  One switch run can call `proposal-close` and `branch-delete` (`P/automerge_switch.py:187`, `:193`).
- The chart has the scrapes of the two ports of the agent's pod in three forms, with two metrics
  Services, and one NetworkPolicy for them (`charts/kube-agents/templates/platform-agent-monitoring.yaml:20-33`,
  `:48-62`, `:275-329`, `:578-610`, `:752-809`). The chat metrics listener alone serves the counter of
  `KubeAgentsBackgroundTasksGivingUp` and the series of `KanbanDispatcherFailing`
  (`op/usage_counters_fold.go:133-134`, `op/usage_counters_scrape.go:280-285`). The storage status and
  `ScopeUndeclared` read the event watcher (`op/usage_storage.go:31-33`, `op/usage_scope.go:33-40`).
- The bridge serves `chat.board` and relays to Session KV; the dial panel sends its taps on that route
  (`a2a/hermes-bridge/board.go:44-58`, `a2a/gateway/slack_home_dial.go:28-31`).
- Teams: the operator reads an absent `backend` as `gateway`, unless it runs with
  `A2A_TEAMS_BACKEND=false`; the Hermes path renders only for `teamsOnHermes`
  (`k8s-operator/api/v1alpha1/platformagent_types.go:919-936`, PAM:3523-3560). The bot secret is env of
  the broker (PAM:5462-5469).
- `spec.mode` "is deprecated and ignored" (`k8s-operator/api/v1alpha1/platformagent_types.go:56`).
- The install switches, read on `main` at `60784c87e` on 2026-12-18. The operator delivers three to the
  sandbox (`op/shell_sandbox_manifests.go:1343`, `:1383-1391`), and the entrypoint writes them to files
  (`deploy/sandbox/entrypoint.sh:87-89`, `:788-790`). `P/kubeagents_switches.py:42-47` names the folder,
  and no other script or Go file of the tree names one of the three files. The calls of its `switch`
  function: `P/dial_state.py:144`, `:599`; `P/automerge_switch.py:322`; `P/automation_rules.py:537`;
  `P/post_merge_offer.py:121`; `P/post_merge_stepdown.py:288`; `P/post_merge_check.py:1417`;
  `P/post_merge_environment.py:130`; `P/post_merge_edited.py:171`; `P/github_scan_gate.py:2084`;
  `P/vcs_broker.py:871`; `agents/platform/skills/fleet-audit/scripts/audit_report.py:3128`;
  `agents/platform/plugins/pr_opened/__init__.py:358`.
- Three calls of Session KV to the broker, read on `main` at `2f55e2853` on 2026-12-22: the report of the
  dial's level and the report of the post-merge counts (`P/dial_state.py:429-448`, `:593-640`), and the
  post of a report card to Slack (`P/session_kv_server.py:6817`, `P/slack_blocks_post.py:80-99`), which
  runs only with `SLACK_RELAY_URL` set; in the operator and in the chart, only test files of the operator
  name that variable.

Not checked: a running install; each outbound call of Session KV, its calls to the Hermes API among
them; which image beside the agent image holds `session_kv_server.py` or `scope_publisher.py`; where
each script that reads an install switch runs; the readers of the other values that the sandbox's
entrypoint writes; the ServiceAccount of the broker's exec tier. Not
found in the tree: a reader of `AGENT_BROWSER_ARGS` or of `GATEWAY_ALLOWED_USERS`; a file of the operator,
of the chart or of the start scripts that starts `helm_renderer_server.py`, so that server is no object of
group (j).
