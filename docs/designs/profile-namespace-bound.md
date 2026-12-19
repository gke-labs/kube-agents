# A namespace bound for a team's tasks

A proposal for the security approver; nothing in it is built. This is the design for the
guardrail of #3009, a part of the epic #2900. It says how a task that a person of a team starts
is held to one Kubernetes namespace of that team. It makes no claim about a person of that team:
the person bound gets a design of its own.

Each row of [Decisions](#decisions) is our proposal, with its other way beside it, or a
decision of the approver; a decided point says "Decided" and its date. After the security
approval we build each row as it stands then. A row that goes the other way changes this
document first.

The security approver decided four points on 2026-11-27
([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7207672849)), on
an earlier text that put the bound in a kind of its own and in a `kubectl` rule of the broker.
This text moves the bound to the task credential and to `kube-proxy`, because a profile worker's
`kubectl` moves there (#7278). The four points were decided for the objects of that earlier
text, so this text asked again for each one that has a new object.

The approver decided eight points of this text on 2026-11-28
([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7245930117)).
Each place below says "Decided on 2026-11-28" at its point:

- The form of row 1: a marked AgentProfile and a binding kind.
- The request rule has no list of resources (row 4).
- A bound credential gets `get`, `list` and `watch` only. A write with a dry run is refused,
  because it still runs the admission webhooks of the cluster (row 4).
- The admission policy of 2026-11-27 carries over to the binding (row 7).
- An empty list of principals refuses each create and each change (row 7).
- The list must name the principal that applies the chart, and the chart refuses to render a
  binding when the list is empty (row 7).
- The same policy guards each write to a bound profile, so only a named principal can remove
  the mark (row 7).
- `default` stays a refused name, on the namespace list of a binding (row 1).

The approver decided four more points on 2026-11-30
([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7282062502)).
Each place below says "Decided on 2026-11-30" at its point:

- The chart adds its own two ServiceAccounts to the list of principals automatically: the
  operator's (finalizer and status) and the pre-delete hook's (delete). The install names only
  the principal that applies the chart and anyone else it chooses (row 7).
- The container of a bound profile's worker restarts between two tasks, so that nothing of one
  team's task is left for the next (row 8).
- A bound profile ships only when a worker pod's own bus connection can no longer reach the
  tasks of other teams (#3889), or when the build shows that no process of a task can use that
  connection. It does not ship on a stated limit alone (row 9).
- A binding lists its members directly, in the form of `spec.tiers.membership`. It names no
  tier (row 1).

The approver decided three more points later on 2026-11-30
([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)),
on three lines that the text had marked as its own readings. Each place below names that
decision at its point:

- The policy admits the operator's ServiceAccount only for the finalizer and status writes, and
  the pre-delete hook only for the delete, on a bound profile. Neither is a principal for a
  binding (row 7).
- The chart's render check reads only the names that the install gives. The chart refuses to
  render a binding when the install names no principal, whatever the chart adds itself (row 7).
- Release B waits for rows 8 and 9 for every bound profile, not only the built-in one (row 6).

Each other row and line is a proposal still. The person bound is not a row of this document,
as decided on 2026-11-27.

Related documents:

- [`profile-namespace-bound-facts.md`](profile-namespace-bound-facts.md) has the facts of today
  that the rows use, and what was checked in the code.
- [`spec-profiles-dispatch.md`](spec-profiles-dispatch.md) has profiles, tiers, membership and
  the task credential.
- [`kube-proxy.md`](kube-proxy.md) has the proxy, its `Authorize` hook and the task credential
  gate.
- [`profile-reads-with-no-cluster.md`](profile-reads-with-no-cluster.md) adds a target shape for
  a project. This design adds one for a namespace, in the same way.
- [`profile-broker-surface.md`](profile-broker-surface.md) has the rules for a grant to the
  profile role.

Words in this document:

- A namespace target is a target of the task credential with four keys: `project`, `location`,
  `cluster` and `namespace`. A cluster target has the first three.
- A bound task is a task with a namespace target. A bound credential is its credential.
- A bound profile is an AgentProfile with the mark of row 1.
- A binding is an object of the kind of row 1. It has the people of one team and, for each
  cluster of the team, a list of namespaces. A team is the people of one binding.
- The gate is the task credential gate of `kube-proxy` (`kube-proxy/taskgate`).
- A pin is an AgentProfile with `clusterRef`. A fixed image is an image that an install sets by
  hand for one component.
- Releases A and B are the two releases of
  [Release order and rollback](#release-order-and-rollback). A bound task can exist from
  release B.

## Summary

- Today each layer stops at the cluster. A profile task reads each namespace of its target
  cluster with the install's identity.
- Rows 1 to 7 hold a bound task to one namespace. The namespace is a key of the signed target
  of the task credential. The gate checks each request of the task against it, with the
  classification of the request that the API server itself uses.
- One ordinary AgentProfile is shared by the teams. A binding says which namespaces a team can
  ask for. The gateway checks the namespace that a task names against the bindings of the
  people who ask, and only then grants the task. Who is on a team was decided on 2026-11-30: a
  binding lists its members directly, and it names no tier.
- The grant carries the bound too. Its scope has the namespace as its last segment, so it is
  longer than the scope of a cluster target.
- A bound fails in the other direction than a grant. A component that does not know a grant
  refuses it. A component that does not know a bound does not apply it. So each new form here
  is one that an older component refuses or cannot produce. Row 6 has each state between the
  components. In each state a bound task has its bound, or it has no read of a cluster. One
  change is not a state between components: a write that makes a profile that was bound into
  a plain one. Row 7 has it, with the policy that guards it.
- The bound is on the task, not on the person. Today the same person can ask the platform agent
  or open a session, and neither path has a tier check. This design does not close those
  paths.
- The design needs the last step of #7278: the operator gives a worker pod the proxy's address
  and turns the gate on. That step is merged. Without it, a bound task has no `kubectl`, and
  the broker refuses it (row 5).
- One profile that the teams share has a cost that a profile for one team does not have: the
  worker pods and the bus subjects of the profile are shared between the teams. Rows 8 and 9
  have the two paths that follow and what the claim needs for each, as decided on 2026-11-30.

What the security page can say:

- The task claim: "A task of a bound profile reads objects of a cluster only in one namespace,
  on one cluster. The namespace is one that a binding gives to each person who asked. The task
  can read the names and the fields of each kind of the cluster, and an object of the
  namespace can name things outside it."
- Four conditions go with the task claim. The cluster of the install enforces NetworkPolicy.
  Where the web console is on, its admission policy is on (row 7). A worker pod keeps nothing
  of one task for the next: no file, no process and no credential. No process of a task can
  use the pod's own connection to the bus. [What the teams share](#what-the-teams-share) says
  what is shown for the last two today, and what is not.
- One sentence goes with the task claim: "A person of a team can still ask the platform agent
  or a session about another namespace."

The guardrail line of #3009 names "the caller's authorized namespaces/repos (per-user tier
membership ...)". By the decision of 2026-11-30 a binding lists its members directly, and it
names no tier. A tier stays a capability level. A hold on what a person can start on the other
paths is for the person bound's own design.

## Decisions

| Id  | Our proposal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | With a no                                                                                                                                                                                                                                                                                                    | Where                                                                                                                   |
| --- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| 1   | The profile and the binding. A bound profile is an ordinary AgentProfile with a mark and with no cluster of its own. A binding is an object of a small kind of its own, with the people of a team and their namespaces on each cluster. See [The profile and the binding](#the-profile-and-the-binding). Decided on 2026-11-28 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7245930117)): this form, a marked AgentProfile and a binding kind; and `default` stays a refused name, on the namespace list of a binding. Decided on 2026-11-30 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7282062502)): a binding lists its members directly, in the form of `spec.tiers.membership`, and it names no tier. The other lines of the section are proposals.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | The decision of 2026-11-28 did not take the other forms: a kind for a team's profile; a list on the PlatformAgent. The decision of 2026-11-30 did not take a tier as a team. For a line of the section that is a proposal: a no removes that line, or takes its other way.                                   | the AgentProfile type and CRD, a new type and CRD, the operator, the card, `a2a/gateway/profiles.go`                    |
| 2   | The hold. The namespace is a key of the signed target, and the last segment of the grant's scope. See [The hold](#the-hold).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | The other form: a list of namespaces in the target. Rows 4 and 6 then change as [The hold](#the-hold) says.                                                                                                                                                                                                  | `a2a/taskcred`, `task_credential.py`, the parity fixtures, `a2a/dispatch`, `a2a/gateway`                                |
| 3   | The target. The gateway takes the cluster of a bound task from the binding. The task names no project, location or cluster. When its namespace is on more than one cluster of the bindings, the task picks one of those by its name in the binding (`team_cluster`). The gate checks the cluster as today, and then the namespace.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | The task names its cluster with the three parameters of today. A gateway below B then gives that task a cluster target with no bound ([The profile and the binding](#the-profile-and-the-binding)).                                                                                                          | `a2a/gateway/profiles.go`, `kube-proxy/taskgate`                                                                        |
| 4   | The request rule of [The request rule](#the-request-rule), in the gate. Decided on 2026-11-28 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7245930117)): the rule has no list of resources, and a bound credential gets `get`, `list` and `watch` only. The other lines of the rule are proposals.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | No bound; the design ends. The decision did not take a closed list of resources, and it did not take a write with a dry run. A no to another line of the rule removes that line.                                                                                                                             | `kube-proxy/taskgate`; rule id `caller.task-namespace`                                                                  |
| 5   | Each other route. At the broker a bound credential reaches the documentation relay only, from a closed list. See [Each other route](#each-other-route).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | The other way: a list of refused routes. A later grant then reaches a bound task on the day it merges. With no list at all the task claim does not hold: `gcloud logging read` returns the logs of each namespace.                                                                                           | `credential_proxy.py`                                                                                                   |
| 6   | Release order and rollback: two releases, the result of each state between the components, and the rollback rule. See [Release order and rollback](#release-order-and-rollback). Decided on 2026-11-30 ([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)): release B waits for rows 8 and 9 for every bound profile, not only the built-in one. The other lines of the section are proposals.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | No release carries rows 1 to 5 until this document has another order. The second decision of 2026-11-30 did not take the other reading, that only the built-in profile waits for rows 8 and 9.                                                                                                               | the upgrade table, the rollback page, `a2a/taskcred`, `task_credential.py`, `a2a/gateway`, `a2a/dispatch`, the operator |
| 7   | Who can change the bound. Decided on 2026-11-28 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7245930117)): the admission policy that was decided on 2026-11-27 for a team's profile carries over to the binding. It lets only named principals create or change a binding, where the `admissionPolicy` values gate renders it. An empty list of principals refuses each create and each change. The list must name the principal that applies the chart, and the chart refuses to render a binding when the list is empty. The same policy guards each write to a bound profile, also a write of the operator and of the chart's pre-delete hook. Decided on 2026-11-30 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7282062502)): the chart adds its own two ServiceAccounts to the list automatically, the operator's (finalizer and status) and the pre-delete hook's (delete); the install names only the principal that applies the chart and anyone else it chooses. Decided on 2026-11-30 ([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)): the policy admits the operator's ServiceAccount only for the finalizer and status writes, and the pre-delete hook only for the delete, on a bound profile, and neither is a principal for a binding; the chart's render check reads only the names that the install gives, so the chart refuses to render a binding when the install names no principal, whatever the chart adds itself. Proposed, and not a part of a decision: for each other object of [Who can change the bound](#who-can-change-the-bound), a principal that can write it can change the bound, and the security page says so. | The decision of 2026-11-28 did not take the other way, no admission policy for the binding. The decision of 2026-11-30 did not take the other way for the two ServiceAccounts, that the install names them. The second decision of that day did not take the other reading, the two as each named principal. | a policy in the chart, the chart's render check, the security page                                                      |
| 8   | The worker pod that the teams share. Decided on 2026-11-30 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7282062502)): the container of a bound profile's worker restarts between two tasks, so that nothing of one team's task is left for the next. See [What the teams share](#what-the-teams-share).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | The decision did not take the other ways of that section: the build shows that the reset of today leaves no process; a pod for each task; a pool for each team.                                                                                                                                              | the worker adapter, the operator's pool                                                                                 |
| 9   | The bus subjects that the teams share. Decided on 2026-11-30 ([the decision](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7282062502)): a bound profile ships only when a worker pod's own bus connection can no longer reach the tasks of other teams (#3889), or when the build shows that no process of a task can use that connection. It does not ship on a stated limit alone. See [What the teams share](#what-the-teams-share).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | The decision did not take the other ways of that section: a bound profile ships with the limit stated on the security page; a pool and a bus identity for each team.                                                                                                                                         | the auth callout, the worker adapter, the security page                                                                 |

Rows 1 to 7 are the task bound. Rows 8 and 9 are what one shared profile needs beside it. The
person bound is not a row here.

### The profile and the binding

Decided on 2026-11-28: the form of this section, a marked AgentProfile and a binding kind.
Each line below is a proposal for the approver, with its other way where one exists; a decided
line says so.

The profile:

- A bound profile is an AgentProfile with the field `targetShape: namespace`. The build can
  change the name of the field.
- A bound profile can set only the fields of a closed list: `description`, `persona`,
  `harness`, `tools`, `lifecycle`, `queueTimeoutSeconds`, `concurrency`, `allowedTiers`,
  `parameters` and `resources`. The rules of the CRD refuse each other field of today:
  `clusterRef`, `yieldToPinned`, `identity`, `delegates`, `bus` topics and `scripts`. They also
  refuse the `unattended` tier and a parameter with the name `project`, `location` or
  `cluster`. Each of those makes the profile a pin, gives it a cluster target, starts a Job
  task, or gives its tasks a path that row 4 does not see.
- Proposed: the operator refuses a bound profile that lists a Tier of the mode `unattended`
  under another name, because the rule of the CRD reads only the tier name. The operator then
  renders nothing for the profile, and its condition `IdentityReady` gives the reason. The
  other way: the operator leaves that tier out and renders the other tiers of the profile.
  This is a line of the build: `resolveOneAgentProfile` in
  `k8s-operator/internal/controller/agentprofile_identities.go` refuses such a profile.
- A later field of an AgentProfile does not reach a bound profile on the day it merges. A test
  fails when the type gets a field that is neither on the closed list nor in the rules; a
  design then gives the field a line here. The other way: a list of refused fields only.
- The other way for `delegates`: a bound task can delegate, and its child is held to the
  parent's namespace. The gateway's delegation code reads only a scope of six segments as a
  cluster scope today, so that way needs a change there and a state of its own in row 6.
- A bound profile declares the parameter `namespace` as required. It can declare the parameter
  `team_cluster`, which a task needs only when its namespace is on more than one cluster.
- The operator writes the mark on the profile's card and on the profile's line for the
  dispatcher.
- One bound profile is shared by the teams. So the model of
  [`spec-profiles-dispatch.md`](spec-profiles-dispatch.md) stays: one profile for each role, and
  no object, identity or card for each cluster. The built-in `devteam` profile of #3009 is the
  first bound profile; it is the next change of #3009.
- `allowedTiers` is the capability level, as for each profile. With `read` on the list, each
  person of the install can address a bound profile. A person with no binding gets a refusal
  and no task.
- A bound profile is not a pin for routing, and its tiers do not cap another profile. A pin on
  the same cluster caps a bound task as it caps each other profile's task; that guard of today
  stays.
- One warm pool of a bound profile serves the tasks of each team, one after the other.
  [What the teams share](#what-the-teams-share) has what follows from that.

The binding:

- The kind is `TeamBinding`, in the install's namespace. It has two fields, and each is
  required: `members` and `clusters`.
- `members` lists people in the form of `spec.tiers.membership` of today: a backend and a user.
  The gateway matches a person as it matches a member of a tier. A person can be in more than
  one binding. A tier stays a capability level. Decided on 2026-11-30: a binding lists its
  members directly, in this form, and it names no tier.
- The decision did not take the other way for `members`: the binding names a tier, and a team
  is the people of that tier. The table below has the limits of that way.
- `clusters` has 1 to 8 items. Each item has a `name` (a DNS label), a `cluster` (project,
  location and cluster name) and `namespaces`, with 1 to 32 items. Each namespace is a DNS
  label. The build sets the limit of `members`. The other way for the numbers: 1 to 32
  clusters, for an install whose teams work on more than 8, and 1 to 200 members. The hard
  limit in each way is the size of the file below.
- Four names are refused as namespaces: `default`, `kube-system`, `kube-public` and
  `kube-node-lease`. The operator also refuses the namespace of the install, which a CRD rule
  cannot name. Decided on 2026-11-28: `default` stays a refused name on this list. This is a
  guard against an error, and it is not a bound: row 7 says who can write the list.
- A list can name a namespace that other teams use. A bound task then reads each object of
  that namespace, also the objects of the other teams. The security page tells the writer to
  list only the namespaces of that one team.
- A binding has no pod, no ServiceAccount, no durable, no card and no warm pool. The operator
  of B renders all bindings into one file, in a ConfigMap of its own that no pod template
  hashes. The gateway mounts it as a directory and reads the file's state on each request, as
  it reads the scope file. A file that the gateway cannot read or parse gives no namespace
  target.
- Other ways for the gateway's read of the bindings: an environment value, as the membership
  of a tier is today, which rolls the gateway on each change; or a read of the objects from
  the API server, which gives the gateway a role that it does not have today.
- The operator refuses a binding that takes the file above its size limit, with a condition.
- A later field that narrows a bound task does not come as an optional field with an open
  default. It comes as a form that an older component refuses or cannot produce, as each form
  of this design does.

How a task gets its target, at a gateway of B:

1. The task addresses a bound profile and names a `namespace`.
2. The gateway takes the bindings that list each author of the task. In a thread with more
   than one author, a binding counts only if it lists each of them.
3. Of the clusters of those bindings, it takes the ones whose list has the namespace. With
   none, it refuses the task. With more than one, the task must name one of them with
   `team_cluster`; else the gateway refuses. It also refuses when two of them have that name.
4. The gateway checks that cluster against the install's scope and the pins, as for each
   cluster target.
5. The gateway grants the task with the scope of row 2. It writes the cluster's project,
   location and name into the task's parameters itself, and it refuses a task that sets one of
   those three.

Six lines of these steps are choices, each with its other way:

- A thread with more than one author. Proposed: a binding counts only if it lists each author
  (step 2). Other ways: a bound profile refuses each thread with more than one author; or the
  binding of one author is enough, which gives a co-author a namespace that no binding gives
  that person.
- Two clusters with one name. Proposed: the gateway refuses the task (step 3). The other way:
  the operator refuses a binding whose cluster name another binding has, so that a name is
  one cluster in an install.
- The text of a refusal. Proposed: it names the namespaces that the authors can ask for, so
  that the model can correct the task. That shows a team's namespace names to the model of a
  member's session. The other way: a fixed text with no names.
- A session's delegation. Proposed: the same steps apply, and the authors are the authors of
  the session's turn. The other way: a session cannot delegate to a bound profile; a person
  in chat then has no path to it, because chat reaches a profile only through a session.
- A profile task as the parent. Proposed: it cannot delegate to a bound profile; the gateway
  refuses it, because such a child has no author of its own. The other way: the child takes
  the authors of the first turn of its chain.
- A steer. Proposed: a steer into a bound task is refused unless a binding gives the task's
  namespace, on the task's cluster, to the author of the steer too. The other way: only an
  author of the task can steer it.

A requester that is no person gets no namespace target: no binding can list the A2A console's
shared principal, the inject door, the MCP server, the shared-token class of the A2A door, a
Teams user, an AgentSchedule or a trigger. The membership of a tier has the same limit today.

Why one profile and a binding, and not a profile for each team:

| Point                                                  | One bound profile that the teams share, and a binding for each team (the form that was decided)       | A kind for a team's profile (the earlier text)                                                                                                              | A tier as a team                                                                                                                                                                              |
| ------------------------------------------------------ | ----------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Objects for a team                                     | One binding. No pod and no identity                                                                   | One profile for each team and cluster, with its ServiceAccounts, pool, durables and card                                                                    | One `Tier`, and its line on a profile                                                                                                                                                         |
| What it adds to the control plane                      | One kind with no controller path of a profile; one file for the gateway                               | A second path in each table that the operator renders from the profile list, and each later feature of an AgentProfile again                                | Nothing new                                                                                                                                                                                   |
| Limits of today                                        | The size of one file                                                                                  | The durables of each profile and tier are consumers of one stream with an allowance of 64; a ServiceAccount and an identity entry for each profile and tier | `allowedTiers` has 4 items at most, so one profile serves 4 teams at most. A tier's name there has 10 characters at most and no hyphen. The membership has 200 entries. A person has one tier |
| A person in two teams                                  | Yes                                                                                                   | Yes                                                                                                                                                         | No                                                                                                                                                                                            |
| The worker pods and the bus subjects of a team's tasks | Shared between the teams. [What the teams share](#what-the-teams-share) has the two paths that follow | The team's own                                                                                                                                              | Shared between the teams, with one profile                                                                                                                                                    |
| A component that does not know the form                | Refuses it or gives no target (row 6)                                                                 | Does not run the profile                                                                                                                                    | An older gateway runs the task at the tier with no bound, unless the profile is of a kind of its own                                                                                          |

#### What the teams share

A profile for one team gives a team its own worker pods and its own bus subjects. One bound
profile that the teams share does not. Two paths between teams follow, and the task claim needs
an answer for each. Rows 8 and 9 are these two answers.

The worker pod:

- A pod of the warm pool takes the tasks of each team, one after the other. The dispatch spec
  says that between two tasks each path that a task can write is reset, or the container
  restarts.
- Shown in the code: after each task the worker adapter empties each reset path, and it ends
  the worker when that fails.
- Not shown: that no process of a task is left after the task.
- A task's credential is in a file that the task's processes can read. The credential is valid
  until its expiry, which follows the task's deadline, also after the task ended. The gate
  checks a credential and not if its task still runs.
- So a process that a task of one team leaves could read the credential of the next task, of
  another team, and call the proxy with it.
- Decided on 2026-11-30 (row 8): the container of a bound profile's worker restarts between
  two tasks, so that nothing of one team's task is left for the next. That is the second form
  of the dispatch spec, and it leaves no process. Its cost is the start of a container for
  each task. The decision did not take the other ways: the build shows that the adapter ends
  each process of a task; a pod for each task; a pool for each team.
- Proposed: each worker says in its answer to an offer if it restarts its container after each
  task, and the dispatcher gives a namespace target only to a pod whose answer says so. A pool
  pod whose answer does not say so then gets no namespace target. In the code, the pool worker
  of a profile with the mark sets the field `restartsAfterTask` in each answer, and no reader
  uses the field.

The bus:

- A worker pod's own connection to the bus holds no grant on a task subject since #8846, the
  last change of #3889: no publish on a task's events, no subscription to a task's input
  subject and no consumer on `TASKS`. It holds the hand-off and the lease renewal of its own
  pod, the pod's inbox and the profile's topics. A task's events, its follow-ups and its
  cancels are on the task connection, which is for that one task and opens with the pod's
  ServiceAccount token and the task credential that the dispatcher signs.
- With one profile that the teams share, the pod's own connection thus reaches the task
  subjects of no task, whichever team the task is of. That was the reach of #3889, which the
  first condition of row 9 names. The hand-off stays on the pod's own connection. The
  dispatcher's offer brings the submission of each task that it offers to this pod, and its
  confirm brings the task's credentials.
- Not checked: if a process of a task can use the pod's own connection.
- Decided on 2026-11-30 (row 9): a bound profile ships only when a worker pod's own bus
  connection can no longer reach the tasks of other teams (#3889), or when the build shows
  that no process of a task can use that connection. It does not ship on a stated limit alone.
- The decision did not take the other ways: a bound profile ships before that, and the
  security page states that a task of one team can reach the task subjects of another team;
  or a pool and a bus identity for each team, at the cost of a profile for each team.

What the binding kind needs in the repository:

- The type, its CRD in the operator and in the chart, the operator's role for it, and its line
  in the operator's RBAC self-check.
- A start gate. The operator of today skips the controller of a kind whose CRD or role is
  absent at its start, and does not look again. The kind needs the look on the steady pass,
  one restart and a condition on the PlatformAgent.
- The file, its mount in the gateway, and the gateway's reader.
- The field pages, the condition texts, the uninstall page and the security page's list of
  custom resources.
- No webhook: only the PlatformAgent has one.

The decision of 2026-11-28 did not take the other way for the binding, a list on the
PlatformAgent. That way needs no kind and no start gate. The policy of row 7 would then name a
field of the PlatformAgent, and the web console's `patch` on that object would reach the list
where its own policy does not render.

### The hold

The gate needs the namespace of the task. Three forms:

- One namespace in the signed target (proposed). The dispatcher mints `namespace` as the fourth
  key of the target. The grant of the task has the scope
  `project/<p>/location/<l>/cluster/<c>/namespace/<n>`. Both verifiers and the gate read the
  key.
- A list of namespaces in the signed target. The dispatcher mints the list, and the gate
  admits each namespace of it.
- Two keys in the identity map, for a profile that serves one team (the earlier text). Each
  strict reader of the map must know the keys first: the broker, the exec tier and the gate.

What each form costs:

| State                             | One namespace in the target                                                                                          | A list in the target                                                                                                          | Two keys in the identity map                                      |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| What changes                      | The minter in `a2a/dispatch`, both verifiers, the gate, the gateway's grant                                          | The same, and a list form in the credential                                                                                   | The operator, and three strict readers. One profile for each team |
| The grant                         | The scope of the grant has the namespace. The capability verifier holds the dispatcher to it                         | A scope is one path and cannot hold a list. Only the dispatcher's own code ties the list to the task                          | No change                                                         |
| A question about three namespaces | Three tasks                                                                                                          | One task                                                                                                                      | One task                                                          |
| A change of a team's list         | No restart. The next task has the new list. A credential that exists keeps its namespace until it expires            | The same                                                                                                                      | The broker restarts, the exec tier and `kube-proxy` roll          |
| A verifier below A                | It refuses the credential whole. Closed                                                                              | The same                                                                                                                      | It does not start on the map                                      |
| A minter below B                  | The capability verifier refuses its ask: the grant's scope is longer than the cluster scope that it asks for. Closed | The older dispatcher asks for the cluster scope and gets it, and mints no list. Open, unless the grant gets a form of its own | An older operator renders no entry                                |

Proposed: one namespace in the target. The grant then carries the bound, and each check of
today holds an older component with no mechanism of its own.

A change of a binding:

- The gateway has the new file after the kubelet's delay. No component restarts.
- A task that runs keeps its credential. A credential is valid until its expiry, which follows
  the task's deadline; the install's lifetime limit holds it (6 hours by default, 168 hours at
  most).
- The gate checks a credential when a request starts. A watch or a log follow that a task
  opened through the worker adapter streams on until the adapter closes it at the end of the
  task.
- So a namespace that a binding lost is closed when each credential that names it has expired.
  The security page says so.

### The request rule

For a request of a caller that the gate's identity map names, with a bound credential, after
the checks of today (the credential, the pod, the profile, the tier, the cluster). The rule is a
closed list. `RequestInfo` is the classification that the proxy makes with the API server's own
classifier, before the gate runs.

| The request                                                                              | Rule                                                                                                                                                                                                                                                                                              |
| ---------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A resource request with the namespace of the target                                      | Passes to the proxy's policy, for the verbs `get`, `list` and `watch`                                                                                                                                                                                                                             |
| A resource request with another namespace                                                | Refused                                                                                                                                                                                                                                                                                           |
| A resource request with no namespace: a cluster-scoped kind, or a list across namespaces | Refused                                                                                                                                                                                                                                                                                           |
| A resource request with another verb                                                     | Refused, also a write with a dry run, which the proxy's mode admits for each other caller (decided on 2026-11-28)                                                                                                                                                                                 |
| A path that is no resource                                                               | `GET` or `HEAD` on the discovery paths that `kubectl` needs pass: `/api`, `/api/<version>`, `/apis`, `/apis/<group>`, `/apis/<group>/<version>`, `/version`, `/openapi/v2`, `/openapi/v3` and the paths below it. Each other path is refused, also `/metrics`, `/healthz`, `/livez` and `/readyz` |
| A path with no cluster                                                                   | Refused, as today                                                                                                                                                                                                                                                                                 |
| A resource request for the resource `namespaces`                                         | Proposed: refused, in each API group, with the name compared without case. The classifier gives the name of a namespace object as its namespace, so the compare alone admits a read of the task's own namespace object. The other way: the rule admits a `get` of that one object                 |
| A resource request for the `exec`, `attach`, `portforward` or `proxy` subresource        | Proposed: refused by the rule, compared without case. The classifier gives the verb `get` for a `GET` of one. The proxy's policy refuses these four in its read-only modes and admits them in its read-write mode with one setting. The other way: the rule leaves them to that policy            |
| A resource request with a method that is not `GET` or `HEAD`, or with no request         | Proposed: refused, also with the verb `get`, `list` or `watch`. The classifier gives the verb `watch` for a `DELETE` of a path with the watch prefix. The proxy's policy has the same line for a read verb. The other way: the rule leaves the method to that policy                              |
| A resource request with no resource, or with an empty or dot part after its namespace    | Proposed: refused: no resource, or an empty part or a dot segment after its namespace. For `/api/v1/namespaces/<namespace>/pods/../../<other>/secrets` the classifier gives the first namespace. The proxy refuses such a path before the gate. The other way: leave it to the proxy              |
| A request with no classification, or a task whose namespace is no namespace name         | Proposed: refused, each request. A namespace name is a DNS label of 1 to 63 bytes, the form that [Names for the build](#names-for-the-build) gives the `namespace` key                                                                                                                            |
| A credential with a cluster target, of a profile that is not bound                       | The rule of today. This rule does not apply                                                                                                                                                                                                                                                       |

The rows that start with "Proposed" are lines of the build, and the table did not have them:
`checkNamespaceRequest` in `kube-proxy/taskgate/namespacerule.go` refuses each of these requests.
No gate calls the function yet. The function makes these checks for each resource request and
passes a request only after the last of them, so today it refuses a request of the first row that
is also a request of a proposed row. What these rows say of the proxy is in
`k8s-api-proxy/pkg/k8sapiproxy/policy.go`: `permitsUpgrade` admits the four subresources only in
the read-write mode, with `AllowUpgradeSubresources` and with no `DenyStreaming`; `Evaluate` admits
a read verb only with a read method; `ValidateURLPath` refuses an empty segment and a dot segment.
The line of the list below on the four subresources is the policy of the read-only modes. The
approver decides each line, as [Answers of the build](#answers-of-the-build) says for a case for
which the design has no line.

Behind the gate the proxy's policy of today applies to a bound task as to each caller:

- `exec`, `attach`, `portforward` and `proxy` are refused, and so is an upgraded connection.
- `pods/log` is a read, and a log follow streams.
- A read of Secrets returns the names and the metadata only. The proxy asks the API server for
  a form with no values, redacts the answer, and removes an annotation that holds a copy of
  the Secret.

A refusal has the rule id `caller.task-namespace` in the audit record and a fixed message that
names the task's namespace, so that the model can correct the call.

Limits of the rule:

- The rule has no list of resources. A bound task reads each namespaced kind of its namespace,
  also a custom kind. The earlier `kubectl` rule had a closed list of kinds, because a rule on
  the command line cannot know if a kind is namespaced; the gate has the namespace of each
  request. The decision of 2026-11-27 held a raw path to that list. Its aim was that no path
  goes around the rule, and here one rule sees each request. Decided on 2026-11-28: no list.
  The decision did not take a closed list of resources by API group.
- The discovery paths show the names and the fields of each kind of the cluster, also the
  custom ones. They show no object.
- ConfigMaps of the namespace are readable, with what they hold. The names and the keys of its
  Secrets are readable.
- An object of the namespace can name things outside it, such as a pod's node. The rule reads
  the request, not the answer.
- A read of the namespace object itself, and what the classifier gives for it, is not checked.
  The build checks it; the rule admits no list of namespaces. The proposed row for the resource
  `namespaces` has what the build found.
- The rule refuses each cluster-scoped read and each health path. The other way: a later design
  gives a chosen one a line in the rule, such as a node's state or `/readyz`. A read that has no
  line stays refused.
- Decided on 2026-11-28: for a resource request of a bound credential the gate admits only
  `get`, `list` and `watch`. A write with a dry run is refused: it stores nothing, but the
  admission webhooks of the cluster still run for it, under the install's identity. The
  decision did not take the dry-run write that the proxy's mode admits for each other caller.
- A namespace's name can go to another team later. The binding is then wrong until a person
  changes it.

### Each other route

A grant to the profile role goes to each profile; that is rule 1 of the broker-surface design.
That design plans more grants, and one is built: the Logging read of the Cloud API relay for "Each
profile", which returns the container logs of each namespace. So a bound task needs a default
that the broker holds:

- The broker has a closed list of routes for a bound credential: the documentation relay, which
  reads public documents only. A route that is not on the list is a refusal.
- So `/v1/exec` is refused, with `kubectl` and `gcloud`, and so are each version-control verb,
  the Cloud API relay and the audit-report store. `logging read` and the serial console read data of each
  namespace, and the version-control reads reach each managed repository.
- The other way for the list: more routes on it, such as the version-control read verbs. Such
  a route needs a tie to the team first, and none exists today.
- That refusal of `/v1/exec` holds in each release, also while a worker's `kubectl` still goes
  to the broker. A bound task then has no `kubectl`. It gets one only through the proxy.
- A later grant to the profile role does not reach a bound task until a design gives it a row
  here. Its conformance row must see the refusal for a bound credential. The pull-request part
  of #3009 is such a row.
- A profile pod reaches only DNS, the bus, LiteLLM, the broker and, with the last step of
  #7278, the proxy. So those two are its only paths to a cluster. That rests on a network
  plugin that enforces NetworkPolicy.

### Release order and rollback

The bound comes in two releases:

1. Release A. Both verifiers accept one more key set in a target: the three keys of a cluster
   target with `namespace`. The key sets of today stay, and so does the project target of
   [`profile-reads-with-no-cluster.md`](profile-reads-with-no-cluster.md) when it is built. Each
   other set is refused, as today. The gate applies row 4 to a credential with the new set, and
   the broker applies row 5. The worker adapter takes the new set.
2. Release B. The binding kind, its CRD and the admission policy of row 7; the field of the
   AgentProfile. The operator renders the bindings' file, and the mark on the card and on the
   dispatcher's line. The gateway reads the mark and the file and grants the scope of row 2.
   The dispatcher mints the fourth key for a profile whose line has the mark.

A grant with the cluster scope contains the longer scope of row 2, because a grant permits each
scope that it is a prefix of. So under a cluster grant a dispatcher of B would mint a namespace
that no binding gave. No gateway gives a marked profile a cluster grant: below B the card gives
no target, and at B the gateway grants the long scope only. Proposed as a second check, in
release B: for an ask with the namespace segment, the capability verifier admits only a grant
with exactly that scope. The project target design has the same check for its scope. The other
way: no second check; at this point the bound then rests on the gateway's rule alone.

Release B needs one more thing that is not of this design: the last step of #7278. That step
is merged. An operator from before it gives no worker pod the proxy's address. An operator
that renders no gate also turns no gate on, and the proxy then accepts no token of a profile
worker. A bound task then starts and has no `kubectl`. Proposed: the code of A
and B does not wait for that step, and the built-in profile of #3009 ships only in a release
that has it. Other ways: release B waits for that step; or the work of this design builds that
step, which is another owner's issue today.

Rows 8 and 9 are a condition of their own, beside that step of #7278. Decided on 2026-11-30
([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)):
release B waits for rows 8 and 9 for every bound profile, not only the built-in one. The
decision did not take the other reading, that only the built-in profile waits for rows 8 and 9.

What follows from that is the text's own and not a part of the decision. Release B waits for
rows 8 and 9 also when it does not wait for that step. From release B an install can make a
bound profile, and the worker pods and the bus subjects of rows 8 and 9 are shared from then,
with or without `kubectl`. So release B has the restart of row 8, and it goes out only when
the condition of row 9 holds.

Safety does not rest on this order. What each state does:

| State                                                                                    | How it comes                                                                                                                                                                                                                                                                | What each component does                                                                                                                                                                                                                                                      | Result                                                                                                            |
| ---------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| The proxy or the broker is below A, and a bound credential exists                        | An upgrade to B on an install below A, between its steps; a harness-only rollback below A; a fixed image                                                                                                                                                                    | The verifier refuses a target key that it does not know, and with it the whole credential                                                                                                                                                                                     | Closed: the task has no read of a cluster through that component                                                  |
| The proxy has no gate, or its gate is off                                                | A fixed image for the proxy from before the gate; an operator that renders no gate                                                                                                                                                                                          | The proxy accepts the token of a profile worker only with the gate on, and then only from a ServiceAccount of the gate's identity map. With no gate it refuses the worker's token                                                                                             | Closed: a bound task has no `kubectl`                                                                             |
| The dispatcher is below B; the gateway is at B                                           | A fixed image for the dispatcher                                                                                                                                                                                                                                            | The dispatcher asks the capability verifier for the cluster scope. The grant's scope is longer, and a grant must be a prefix of what is asked. The verifier refuses                                                                                                           | Closed: the task is not admitted                                                                                  |
| The gateway is below B                                                                   | A fixed image for the gateway; an operator reference with a digest and no tag, or no reference at all; an old pod in a roll                                                                                                                                                 | The gateway does not know the mark. The card names no cluster, so the task gets no target, and its grant has the scope of the install's namespace. The dispatcher mints no credential with a target for such a task                                                           | Closed: the task runs with no read of a cluster                                                                   |
| The dispatcher is at B; the mark is not on its line                                      | An operator below B                                                                                                                                                                                                                                                         | The dispatcher asks for the cluster scope, as in the row of the older dispatcher                                                                                                                                                                                              | Closed                                                                                                            |
| The CRDs are at B or later; the operator is below B                                      | Each upgrade to B, between the CRD apply and the operator's roll; a failed operator step; `helm rollback`; newer CRDs by hand                                                                                                                                               | The operator writes a card with no mark and renders no file. As in the row of the older gateway                                                                                                                                                                               | Closed                                                                                                            |
| The CRDs are below B; the operator is at B                                               | A `helm upgrade` by hand, which applies no CRDs; older CRDs by hand                                                                                                                                                                                                         | The API server drops the field of the profile, and the binding kind is absent. The operator writes no mark and has no binding                                                                                                                                                 | Closed: no task gets a namespace target                                                                           |
| The binding's CRD or the operator's role for it is absent; the operator is at B or later | The same; an operator image ahead of its ClusterRole                                                                                                                                                                                                                        | The operator runs with no controller of the kind and says so in a condition on the PlatformAgent. It looks for the CRD and its role on its steady pass, and restarts one time when both are there. What it does with a file that it rendered before is for the build to state | Closed for a new binding. A file that is left keeps its bindings                                                  |
| The gateway cannot read or parse the file                                                | A defect; a file from a newer operator                                                                                                                                                                                                                                      | No namespace target                                                                                                                                                                                                                                                           | Closed                                                                                                            |
| No operator runs                                                                         | A stopped operator of B                                                                                                                                                                                                                                                     | The file keeps its content                                                                                                                                                                                                                                                    | The bound holds. A change of a binding does not apply                                                             |
| The capability verifier or the auth callout is below B                                   | A fixed image; an old pod in a roll                                                                                                                                                                                                                                         | Each works as today. A scope with eight segments is well-formed for the verifier of today, and a bound profile is an ordinary profile for the callout                                                                                                                         | The bound holds                                                                                                   |
| The worker adapter is below A                                                            | An old worker pod                                                                                                                                                                                                                                                           | The adapter routes by the target's cluster. If it refuses the fourth key, the task has no `kubectl`                                                                                                                                                                           | The bound holds, or closed. The build states which                                                                |
| The operator moves back below B                                                          | The first step of a rollback                                                                                                                                                                                                                                                | The older operator writes the card and the dispatcher's line with no mark, and does not touch the file. As in the rows of the older gateway and of the line with no mark                                                                                                      | Closed                                                                                                            |
| A bound profile loses its mark                                                           | A rollback below B: the older CRDs drop the field. A write by a principal that the install names for the policy of row 7, or by each writer of AgentProfiles where that policy does not render                                                                              | The profile is a plain profile with no cluster parameter. As in the row of the older gateway                                                                                                                                                                                  | Closed. The mark must be set again after the next upgrade to B; the chart does that for a profile that it renders |
| A profile that was bound gets a cluster parameter                                        | A write to the profile. The rules of the CRD of B refuse it for a profile with the mark, and the policy of row 7 holds such a write to the principals that the install names, where it renders. With the CRDs or the chart below B, or after the mark is gone, no rule does | The profile is a plain profile with a cluster target, under the same name                                                                                                                                                                                                     | Row 7                                                                                                             |

The rollback rule:

- A rollback below release B gives no task a namespace target. It does not open the task bound.
  No step before the rollback is necessary for the task claim.
- `kubectl get teambindings -A` lists each binding, before and after the rollback. The objects
  stay, and the next upgrade to B uses them again as they are.
- Proposed: a binding that the chart renders from the value `teamBindings` is an object of the
  Helm release. A rollback to a chart from before the key, an uninstall, and an entry that
  leaves the values delete it.
- The rollback applies the older CRDs, and the API server then drops the mark of each bound
  profile. Such a profile stays a plain profile with no cluster parameter, and its tasks get no
  target. After the next upgrade to B the chart sets the mark again for a profile that it
  renders; a person sets it again for a profile that a person made.
- A chart below B has no admission policy of row 7. A write to a binding or to a profile in
  that time is not held, and the next upgrade to B uses each as it is then.
- The file of the bindings stays after the operator moved back, until the next upgrade to B or
  until a person deletes it. No component below B reads it.
- The rollback page and the upgrade table get a row with these sentences.

### Who can change the bound

| Object                                                                        | What it changes                                                                                                                                                          | Who can write it today                                                                                           | Admission control today                                                                                                                                                                                     |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The binding                                                                   | The people of a team, its clusters and its namespaces                                                                                                                    | New kind                                                                                                         | The rules of the CRD, and the policy of the next lines, where it renders                                                                                                                                    |
| The admission policy of the kind, its binding and the `admissionPolicy` value | Who can create or change a binding, and who can write a bound profile                                                                                                    | A cluster admin, and Helm                                                                                        | None                                                                                                                                                                                                        |
| The CRD of the kind                                                           | The rules of each field. A delete of it deletes each binding                                                                                                             | A cluster admin, and the install and upgrade scripts                                                             | None                                                                                                                                                                                                        |
| A bound profile                                                               | A change that removes the mark and adds a cluster parameter, or a delete and a create, makes a plain profile with the same name, which has a cluster target and no bound | For AgentProfiles today: the operator's ServiceAccount has `patch`, and the chart's pre-delete hook has `delete` | The rules of the CRD of B, which hold only a profile that has the mark, and the policy of the next lines for each write to a bound profile, where it renders. No admission policy names AgentProfiles today |
| The file of the bindings                                                      | The list that the gateway reads                                                                                                                                          | The operator's ServiceAccount, and a principal with write on ConfigMaps of the install's namespace               | None. The operator renders it again                                                                                                                                                                         |
| The dispatcher's Deployment and the task-signing key                          | The minter of each credential                                                                                                                                            | The operator's ServiceAccount                                                                                    | None                                                                                                                                                                                                        |
| The gateway's Deployment                                                      | The component that checks a task against the bindings and grants it                                                                                                      | The operator's ServiceAccount                                                                                    | None                                                                                                                                                                                                        |
| The Deployment of `kube-proxy`                                                | The gate's identity map and its signing keys; the proxy's mode                                                                                                           | The operator's ServiceAccount                                                                                    | None. The operator renders it again                                                                                                                                                                         |
| The `<agent>-profile-identities` Secret                                       | The identity map of the broker, its exec tier and `kube-proxy`                                                                                                           | The operator's ServiceAccount, and a principal with write on Secrets of the install's namespace                  | None. The operator renders it again. Such a principal can also write the task-signing key beside it                                                                                                         |
| The PlatformAgent                                                             | `spec.deployment.image` chooses the broker's image                                                                                                                       | The operator's ServiceAccount. The ServiceAccount of the chart's web console has `get` and `patch`               | A validating webhook, where the install turns it on. A policy holds the web console to three keys of `spec.integration`, only where the policy renders                                                      |
| The operator's Deployment                                                     | The image values for the broker, the gateway, the dispatcher and the proxy                                                                                               | Helm, and a principal with write on Deployments                                                                  | None                                                                                                                                                                                                        |
| The profile namespace                                                         | The pods, the ServiceAccounts, and the NetworkPolicy that row 5 rests on                                                                                                 | The operator's Role there                                                                                        | A policy holds a Job of the dispatcher to the operator's template, only where the `admissionPolicy` gate renders it                                                                                         |

- A principal with the Kubernetes role to write one of these objects can change or open the
  bound. The binding and a bound profile are the exceptions, where the policy of the next
  lines renders. The agent's own roles have no write on these objects.
- Decided on 2026-11-28: a ValidatingAdmissionPolicy lets only named principals create or
  change a binding, where the `admissionPolicy` values gate renders it. The decision of
  2026-11-27 for a team's profile carries over to the binding. The chart has that pattern for
  another kind. Its cost is that gate, Kubernetes 1.30 or later, and a list of principals for
  each install. Where the policy does not render, each writer of the kind can change a
  binding.
- Decided on 2026-11-28: an empty list of principals refuses each create and each change. The
  list must name the principal that applies the chart, and the chart refuses to render a
  binding when the list is empty.
- Decided on 2026-11-28: the same policy guards each write to a bound profile, so only a named
  principal can remove the mark.
- Two writers of AgentProfiles exist today: the operator's ServiceAccount, with `patch` for
  the finalizer and the status of a profile, and the chart's pre-delete hook, with `delete`.
  By the decision of 2026-11-28 the policy has no exception for them: a write of theirs to a
  bound profile passes only when the list names them.
- Decided on 2026-11-30: the chart adds its own two ServiceAccounts to the list
  automatically: the operator's (finalizer and status) and the pre-delete hook's (delete).
  The install names only the principal that applies the chart and anyone else it chooses. The
  decision did not take the other way, that the install names the two.
- Decided on 2026-11-30
  ([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)):
  the narrow reading of the two parentheses of the first decision of 2026-11-30. The policy
  admits the operator's ServiceAccount only for the finalizer and status writes, and the
  pre-delete hook only for the delete, on a bound profile. Neither is a principal for a
  binding. The decision did not take the other reading, that the two are on the list as each
  named principal.
- The text's own notes on that point, not a part of the decision: the policy then refuses a
  write of the two that removes the mark, and the build states how the policy tells those
  writes from each other write.
- Decided on 2026-11-30
  ([the second decision of that day](https://github.com/gke-labs/kube-agents/pull/7354#issuecomment-7288138986)),
  for the decision of 2026-11-28 on an empty list: the chart's render check reads only the
  names that the install gives. The chart refuses to render a binding when the install names
  no principal, whatever the chart adds itself.
- The text's own note on that point, not a part of the decision: with no principal of the
  install, the policy refuses each create and each change of a binding, and each write to a
  bound profile but those writes of the two.
- Proposed, for a binding that the chart renders from the value `teamBindings`: Helm is a
  writer of such a binding, as the principal that applies the chart, and the table above has
  no row for the value. The chart's render check reads the install's list alone, so it
  refuses also where the policy does not render. The chart renders a binding with no gate on
  the served kind and none on `platformAgent.enabled`: a `helm upgrade` by hand with an entry,
  on an install that has no CRD of the kind, fails on the unknown kind. A name that is listed
  twice fails the render. Where the policy renders, the API server checks a write of a
  rendered binding against the list that the policy in the cluster has at that time, so the
  chart's texts say: name the principals in one upgrade, and add the entries in the next one.
  With Helm 3.22, one upgrade that brings the first name and an entry together creates the
  binding ahead of the change of the policy, fails there, and leaves the empty list.
- That policy does not cover the other objects of the table, and the security page says so.
- The task claim needs the policy of the chart's web console where that console is on: its
  `patch` reaches the image field. The policy of the web console needs the `admissionPolicy`
  values gate and Kubernetes 1.30 or later.

## Names for the build

The names of this section are proposals of the build. A name that is decided says "Decided"
and its date, as in the rows.

The names that the rows give stay as they are. They are the target key `namespace`, the scope
of row 2, the rule id `caller.task-namespace`, the kind `TeamBinding`, and the task parameters
`namespace` and `team_cluster`.

| The thing                                                                      | The proposed name or form                                                                                                                                                                                                                                                                                                       | The pattern on `main` that it follows                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The field of the mark on an AgentProfile                                       | `spec.targetShape`: an optional string with one permitted value, `namespace`                                                                                                                                                                                                                                                    | An optional string with a closed set of values, as `spec.harness.type` (`k8s-operator/api/v1alpha1/agentprofile_types.go`)                                                                                                                                                                                                                                                                                                                                                            |
| The keys inside `clusters[].cluster` of a binding                              | `projectId`, `location` and `clusterName`, with the value rules of the type that has them today                                                                                                                                                                                                                                 | `ScopeClusterRef`, the cluster of `spec.hold.clusters` and of `spec.scope.exclude.clusters` (`k8s-operator/api/v1alpha1/platformagent_types.go`). `AgentProfileClusterRef` has the key `cluster` for the name, which gives `cluster.cluster` here                                                                                                                                                                                                                                     |
| The value of the `namespace` key in the credential                             | A DNS label of 1 to 63 bytes: lowercase letters, digits and `-`, with a letter or a digit at each end. A key that is present has such a value, so an empty value and a null are refused. Go and Python have the same rule                                                                                                       | The label rule that both verifiers have for `task`, `profile`, `tier` and `pod`: `lib.ValidSubjectToken` (`a2a/lib/envelope.go`) in `a2a/taskcred/taskcred.go`, and `_label` in `agents/platform/scripts/task_credential.py`. `NAMESPACE_NAME_RE` (`agents/platform/scripts/credential_proxy.py`) and `namespaceName` (`kube-proxy/taskgate/logrule.go`) accept the same strings                                                                                                      |
| The field of the Python target                                                 | `TaskTarget.namespace`: a `str` or `None`, with the default `None`. `None` says that the target has no `namespace` key. The verifier refuses an empty value, so no target has the empty string                                                                                                                                  | `TaskClaims.target`, which is `None` when the credential has no target (`agents/platform/scripts/task_credential.py`). The claims of `TaskTrigger` that can be absent have the default `""`. A bound takes `None`, so that no string stands for the absent key                                                                                                                                                                                                                        |
| The mark on the card and on the dispatcher's line                              | The JSON key `targetShape` with the value `namespace`. A profile with no mark has no such key                                                                                                                                                                                                                                   | `clusterRef`, `yieldToPinned` and `delegates` have the key text of the CRD field on the card (`AgentCard` in `a2a/lib/payload.go`). Each is absent when it is not set. The dispatcher's line is `DispatchProfile` in `a2a/lib/dispatch.go`. The operator has its own copy of each type with the same key text: `a2aAgentCard` (`k8s-operator/internal/controller/agentprofile_card.go`) and `a2aDispatchProfile` (`k8s-operator/internal/controller/platformagent_a2a_dispatcher.go`) |
| The ConfigMap of the bindings' file, and its mount                             | The ConfigMap `<agent>-a2a-team-bindings` with the key `team-bindings.json`. The volume `a2a-team-bindings` is optional. Its mount is read-only and has the whole directory at `/etc/a2a-team-bindings`. `A2A_TEAM_BINDINGS_FILE` has the path of the file. Only the gateway gets the mount                                     | The tier table: `<agent>-a2a-tiers`, `tiers.json`, `a2a-tiers`, `/etc/a2a-tiers` and `A2A_TIERS_FILE` (`k8s-operator/internal/controller/platformagent_a2a_tiers.go`)                                                                                                                                                                                                                                                                                                                 |
| The JSON form of the file                                                      | One object with `v`, the integer `1`, and `bindings`, a list in the order of the names. Each item has `name`, `members` and `clusters`, with the keys of the kind. A reader that finds another `v` reads no file                                                                                                                | The tier table is one object with one list in the order of the names (`k8s-operator/internal/controller/platformagent_a2a_tiers.go`). The resolved scope document has `v`, and its reader reads another version as no document (`a2a/gateway/resolved_scope.go`)                                                                                                                                                                                                                      |
| The size limit of the file                                                     | 1 MiB less 4 KiB, which is 1,044,480 bytes                                                                                                                                                                                                                                                                                      | `a2aDispatchConfigLimitBytes` and `a2aDispatchConfigEnvelopeBytes`, the limit for one key in one ConfigMap (`k8s-operator/internal/controller/platformagent_a2a_dispatcher_ceiling.go`)                                                                                                                                                                                                                                                                                               |
| The broker's rule id for a route that is not on the list                       | `caller.namespace-credential-route`, in the constant `RULE_NAMESPACE_CREDENTIAL_ROUTE`                                                                                                                                                                                                                                          | `caller.report-credential-route` and `caller.repo-read-credential-route` (`agents/platform/scripts/credential_proxy.py`)                                                                                                                                                                                                                                                                                                                                                              |
| The broker's closed list, and its entry                                        | `NAMESPACE_CREDENTIAL_ROUTES`, with the function `namespace_credential_permits`. The one entry is `POST` on the exact path `/v1/mcp/developer_knowledge`. The prefix `/v1/mcp/` is not an entry                                                                                                                                 | `REPORT_CREDENTIAL_ROUTES` and `REPO_READ_CREDENTIAL_ROUTES`: each entry is a method and a pattern for the whole request path (`agents/platform/scripts/credential_proxy.py`). `PROFILE_SERVER_TOOLS` has the server name (`agents/platform/scripts/mcp_policy.py`)                                                                                                                                                                                                                   |
| The values key for the list of principals                                      | `admissionPolicy.teamBindingPrincipals`: a list of user names, empty by default. The policy compares each name with `request.userInfo.username`                                                                                                                                                                                 | Before this key, `admissionPolicy` had one key, `enabled`; its schema refuses each key that it does not name (`charts/kube-agents/values.yaml`, `charts/kube-agents/values.schema.json`). A policy of the chart names its principals by `request.userInfo.username` (`charts/kube-agents/templates/agentschedule-builtin-admission-policy.yaml`)                                                                                                                                      |
| The values key for the bindings that the chart renders                         | `teamBindings`: a list at the top level, empty by default. Each item has `name`, `members` and `clusters`                                                                                                                                                                                                                       | `profiles.custom`: a list whose items have a `name`, so that no name of the install is a key (`charts/kube-agents/values.yaml`, `charts/kube-agents/values.schema.json`)                                                                                                                                                                                                                                                                                                              |
| The condition names                                                            | One condition type, `TeamBindings`, with three reasons. `Rendered` (`True`): the file has each binding. `KindUnavailable` (`False`): the CRD or the operator's role for the kind is absent. `BindingsRefused` (`False`): the message names each binding that the operator refused, and the cause; the size refusal is one cause | `DispatcherCeiling`: one type with the reasons `WithinBudget`, `NearBudget`, `ProfilesRefused` and `OverBudget` (`k8s-operator/internal/controller/platformagent_a2a_dispatcher_ceiling.go`). `condition_docs.go` in that folder has the text of that type                                                                                                                                                                                                                            |
| The object that has each condition of a binding                                | The PlatformAgent. The operator writes nothing to a TeamBinding, and its role for the kind has `get`, `list` and `watch` only                                                                                                                                                                                                   | This is not the pattern of the Tier kind: its `Accepted` condition is on the Tier (`k8s-operator/api/v1alpha1/tier_types.go`). The reason is row 7: the operator's ServiceAccount is no principal for a binding                                                                                                                                                                                                                                                                       |
| The limit of `members`                                                         | 1 to 200 items                                                                                                                                                                                                                                                                                                                  | `spec.tiers.membership` has 200 items at most (`k8s-operator/api/v1alpha1/platformagent_types.go`). [The profile and the binding](#the-profile-and-the-binding) leaves this limit to the build                                                                                                                                                                                                                                                                                        |
| A dispatcher of B that finds a mark value that it does not know                | It keeps the config, and it refuses each task of that profile                                                                                                                                                                                                                                                                   | This is not the pattern of today. One value that the dispatcher does not know refuses the whole config, and the last good config stays (`DispatchConfig.Validate` in `a2a/lib/dispatch.go`, `ConfigStore.Update` in `a2a/dispatch/source.go`). The proposal holds the refusal to the one profile                                                                                                                                                                                      |
| A gateway of B that finds a mark value that it does not know                   | The card stays in the directory with that value, and the gateway refuses each task of that profile. The gateway does not refuse the card                                                                                                                                                                                        | A card that the gateway refuses leaves the card from before in the directory (`apply` in `a2a/gateway/profiledir.go`). That card can have no mark                                                                                                                                                                                                                                                                                                                                     |
| The place for the answers of "Done when" 9, and for a line that the build adds | This section: the list [Answers of the build](#answers-of-the-build)                                                                                                                                                                                                                                                            | This document names no other place for them                                                                                                                                                                                                                                                                                                                                                                                                                                           |

### Answers of the build

The third item has its answer, and the second item has a part of its answer; the other items
have none now. Proposed: the change that an item names records its answer here, in one line.
The first three items are the three checks of "Done when" 9.

- The API requests of `kubectl describe` and `kubectl top pod` for a namespace, against the
  table of [The request rule](#the-request-rule). The change with the handler tests of the gate
  records the answer.
- What a profile worker's key reads on LiteLLM's own endpoints, and if LiteLLM keeps anything
  of the model's session between two tasks. The change that reads the LiteLLM configuration of
  the install records the answer.
  The answer: by LiteLLM's caller hook, a worker's key reaches the inference routes, the model
  list, the model information and `/health`, and the hook refuses each other route that
  reaches it; LiteLLM answers its probes, `/metrics`, its API reference and the static pages
  of its UI without a call to the hook; the LiteLLM configuration that the chart renders has
  no database, no Redis and no response cache; not checked: a request from a worker pod or
  with a worker's key, and what the LiteLLM process or the model provider keeps of a session
  between two tasks.
- What the worker adapter of today does with a target key that it does not know. This is also
  the result of the state "The worker adapter is below A" of row 6. The change with the fixture
  of a namespace target records the answer.
  The answer: the routing drops the key and routes by the cluster of the other three keys, with
  no refusal for the key and no namespace bound of its own, and the script check refuses the
  whole credential, so a script run is closed.
- Each case for which the design has no line. Proposed: the change that meets the case adds
  the line at its row as a proposal, and names it here. The approver decides the line, as for
  each row. Three cases are known. A bound profile has a tier that is a Tier of the mode
  `unattended` with another name. A pool pod from before the mark takes a task with no restart
  between two tasks (row 8). An operator renders the gate and gives a worker no route, so that
  the worker's `kubectl` goes to the broker (row 5). Named so far, as proposals: the rows of the
  table of [The request rule](#the-request-rule) that start with "Proposed" (row 4); the bullet
  of [What the teams share](#what-the-teams-share) that starts with "Proposed" (row 8); the line
  of [The profile and the binding](#the-profile-and-the-binding) on a Tier of the mode
  `unattended` under another name (row 1); the bullet of
  [Who can change the bound](#who-can-change-the-bound) and the bullet of the rollback rule that
  start with "Proposed" (row 7).

## Options for the task bound

| Option                                                                          | What it needs                                                                                | What the facts say                                                                                                                                                             |
| ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A. A namespace list on a profile for each team, held by the profile's name      | A kind for a team's profile, two keys in the identity map, a `kubectl` rule in the broker    | The earlier text. A profile worker's `kubectl` moves from the broker to the proxy, and each strict reader of the map stops on a new key. One profile for each team and cluster |
| B. The namespace in the signed target, checked by the gateway against a binding | A new target shape in the minter, in both verifiers and in the gate; a binding for each team | No value that the model sets reaches the credential with no check. An older verifier refuses the new key, and the capability verifier holds an older minter. Two releases      |
| C. One namespace in the signed target, from a task parameter, with no check     | A new target shape                                                                           | The model in a session can set a task parameter                                                                                                                                |
| D. A Kubernetes identity for each team, with a namespaced RoleBinding           | The proxy and the broker run each call as that identity                                      | Each runs a call as the install's identity. The command policy says that impersonation "is planned, not deployed"                                                              |
| E. Rules in the persona's text                                                  | Nothing                                                                                      | The security page says that persona rules "are guidance, not enforcement"                                                                                                      |

Proposed: B. The decision of 2026-11-28 took its profile and its binding (row 1), and it did
not take the kind of option A. The hold of option B is a proposal still; row 2 has its two
forms.

## What stays out

- The built-in `devteam` profile and its persona. They are the next change of #3009, with its
  bench case. That case needs a requester that a binding can list; the inject door is none
  today.
- The pull-request part of #3009: a repository bound for a proposal (#4428). The confirm from
  chat (#4429), first listed here, has since been delivered by #10451, #10554 and the change
  that gave the cluster persona its offer.
- A write with a dry run for a bound task. The decision of 2026-11-28 refuses it.
- Group claims for a team (#1999). #7355, a follow-up of #3009 below the epic, tracks them. A
  later design can propose that a group takes the place of the `members` list.
- A console for a team's people. The users of the A2A console share one principal (#5557), so
  no binding can list them. This design does not serve the "Web Console" part of #3009.
- More than one namespace in one task.
- Logs of the team from Cloud Logging. `kubectl logs` with `--previous` is the read that stays.
- A bound on a session pod or on the platform agent.
- The person bound: a hold on what a person of a team can start. It gets a design of its own.

## Done when

For the guardrail part of #3009:

1. The security approver approved this document.
2. A bound task is refused outside its namespace and outside its cluster. Unit tests of the
   gate cover each line of [The request rule](#the-request-rule), the refusal of each verb but
   `get`, `list` and `watch` (also a write with a dry run), the text of a refusal, and what
   the classifier gives for a list across namespaces, a cluster-scoped read, a read of a
   namespace object and each discovery path. Unit tests of the broker cover each refused route
   of [Each other route](#each-other-route) and a route that is not on the list.
3. A conformance row and a mutation cover each of those refusals of the broker. The parity
   fixtures of the two verifiers cover the new key set of a target, the sets of today and each
   other set.
4. The CRDs and the operator refuse each case of
   [The profile and the binding](#the-profile-and-the-binding), with a test for each; one
   covers the size refusal of the file, and one fails when the AgentProfile type gets a field
   that is on neither list. Tests of the gateway cover each step of "How a task gets its
   target", a thread with two authors, a session's delegation, the refusal of a profile parent,
   the refusal of a steer, the tier cap of a pin, a requester that is no person, and a file
   that it cannot read. Tests of the chart cover that the admission policy of row 7 renders
   with the gate, that its list has the operator's ServiceAccount and the pre-delete hook's
   with no value of the install, and that the chart refuses to render a binding when the
   install names no principal. Tests against an API server cover that the policy refuses a
   principal that is not named, for a binding and for a write to a bound profile; that it
   refuses the chart's applier when the list does not name it; that the operator's write of
   the finalizer and of the status and the hook's delete pass on a bound profile; that a write
   of the operator's ServiceAccount that removes the mark is refused, and each write of the
   two to a binding; and that with no principal of the install the policy refuses each create
   and each change of a binding.
5. One test for each state of row 6 whose result is "closed" or "the bound holds", by its
   name. A test of a component below A or B runs from the commit alone: a bound credential,
   the card, the dispatcher's line and a grant as B makes them are fixtures in the commit. The
   tests against a verifier, a gate, a broker, a dispatcher and a gateway of today land in
   release A, against the code of A.
6. Those tests include these. A verifier of today refuses a credential with the fourth key, in
   Go and in Python. A capability verifier of today refuses the cluster scope under a grant
   with the namespace segment. A gateway of today gives a task of a card with the mark no
   target. A dispatcher of today mints no credential with a target for a task with no target.
   A capability verifier of B refuses an ask with the namespace segment under a cluster grant.
7. One check on an install, by hand: a bound task reads its namespace and is refused in
   another, at the proxy; the broker refuses its `/v1/exec` call. After a move of the operator
   below B and back, a bound profile has no mark and its task gets no target; with the mark set
   again, a bound task runs again.
8. Rows 8 and 9 hold before release B goes out. A test covers that the worker of
   a bound profile restarts its container between two tasks, and that the next task finds no
   file, no process and no credential of the task before it. For row 9, a test covers that a
   worker pod's own bus connection reaches no task of another team, or that no process of a
   task can use that connection.
9. The build checks three things that this design did not check. They are the API requests of
   `kubectl describe` and `kubectl top pod` for a namespace; what a profile worker's key reads
   on LiteLLM's own endpoints, also if it keeps anything of the model's session between two
   tasks; and what the worker adapter of today does with a target key that it does not know.
10. The documents follow the answers. The security page has the task claim, its conditions,
    who can change the bound, and what a list exposes when it names a namespace that other
    teams use. The upgrade table and the rollback page have the rows of row 6. The proxy's
    design has the request rule. The broker-surface design names a bound credential in its
    rule 1 and in each "Each profile" cell.
