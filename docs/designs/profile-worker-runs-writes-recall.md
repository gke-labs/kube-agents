# A long run, a write built-in and memory recall for a profile worker

A proposal for decision. This is the design for #9812 and for the memory ask of #10210, parts of
the epic #6526. The platform agent has a `terminal` tool with a long timeout and a background
mode, the file tools `write_file` and `patch`, a web search, and a memory provider with two recall
tools. This page says what a profile worker gets for each, and it answers open questions 1 and 2
of [`platform-as-profile-inventory.md`](platform-as-profile-inventory.md). Two rows of
[Decisions](#decisions) were for the security approver: row 5 (its build item turns a granted
web search on under a model alias) and row 6 (memory recall). Both have the answer of 2026-12-18
([the comment](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689)),
and this page holds its words. Rows 1 to 4 change no route, no permission, no credential and no
data flow, and take a default that this page records.

Related designs: [`spec-subagent-profiles.md`](spec-subagent-profiles.md) (the profile and its
limits), [`memory.md`](memory.md) (the memory service and its curator),
[`profile-worker-hooks.md`](profile-worker-hooks.md) (it left memory recall out).

## What the platform agent has today

- **A long run.** The `terminal` tool takes a `timeout`, and 600 seconds is its foreground
  maximum. Two prompts tell the model to run a fleet command again with `background: true` when
  it outlasts that (`agents/platform/AGENTS.md:72`, `agents/platform/SOUL.md:246`). Three SOPs
  and one cron prompt tell it the other way. Two of the SOPs say "in the foreground, with the
  terminal tool's `timeout: 600`", "and never in the background"
  (`agents/platform/governance/compliance_audit_sop.md:98`, `obtainability_audit_sop.md:124`); the
  third SOP and the cron prompt say the same in other words (`upgrade_retrospective_sop.md:64`,
  `agents/platform/cron/jobs.json:146`).
- **File tools.** `write_file` runs in the shell sandbox (`agents/platform/AGENTS.md:94`, which
  names `read_file`, `write_file` and `search_files`). No skill, SOP or cron prompt under
  `agents/platform/` tells the model to use `write_file`. One skill permits `patch`, beside a
  short script, for the fields of one finding, and forbids both tools for a whole document
  (`agents/platform/skills/fleet-audit/SKILL.md:113-118`).
- **The six tools of open question 1.** The Hermes source is not in the repository: the image is
  pinned by digest (`tags.env`), and the config says only "the full hermes-cli set (36 tools
  here)" (`agents/platform/config.yaml:311`). `hack/agent_tool_surface.py` prints the tools of a
  running pod by name. In the prompts of `agents/platform/`, `execute_code` is named only to
  forbid it (`fleet-audit/SKILL.md:117`), and `delegate_task`, `todo`, `session_search`, `clarify`
  and `send_message` are not named as tools.
- **Web search.** The prompts tell the model to use it: the persona names `web_search` as the
  fallback behind Developer Knowledge (`agents/platform/SOUL.md:130`), and so does a skill
  reference (`agents/platform/skills/gke-basics/references/cli-reference.md:13-16`). The search
  is DuckDuckGo (`web: backend: "ddgs"`, `deploy/shared/defaults/config.yaml:273-275`). It is a
  tool call of Hermes: a plugin hook can see each tool call
  (`agents/platform/plugins/pr_opened/plugin.yaml:5`), and a turn has a cap of 200 searches
  (`agents/platform/config.yaml:360`).
- **Memory recall.** A read-only provider with `memory_recall` and `memory_reflect`. It is off in
  the config that the image holds (`memory_enabled: false`, `provider: ""`,
  `agents/platform/config.yaml:414-417`); the operator writes a provider for it only when the
  install chose the Hindsight-backed one
  (`k8s-operator/internal/controller/platformagent_manifests.go:1601-1608`). With the provider
  on, a turn gets recalled entries with no tool call: "Relevant entries are injected into your
  context automatically; `memory_recall` searches them and `memory_reflect` synthesises across
  them" (`agents/platform/AGENTS.md:16`). The entries are of two Hindsight banks: the provider
  reads the `scope:shared` entries of the bank `kube-agents-memory` straight from Hindsight, and
  it merges the decision records of the curator, which are in the bank `kube-agents-decisions`
  (`agents/chat/plugins/memory/kube_agents_memory/README.md:4-8`, `a2a/memory/types.go:39`). No
  skill, SOP or cron prompt names the two tools.

## What a profile worker has today

The harness of a profile worker is `core-agent` (`a2a/go.mod:9`).

- **Three built-ins.** A persona can grant `read_file`, `web_search` and `shell`
  (`a2a/lib/persona/persona.go:44-51`). "No file-write tool is granted: no persona built-in names
  one (a granted shell can still write)" (`a2a/worker-adapter/coreagent_grant.go:36-37`). The
  worker registers no memory tool of `core-agent` (`a2a/lib/persona/toolgrant/toolgrant.go:126-131`).
- **The shell.** `shell` is the `bash` tool of `core-agent`. One call takes `timeout_seconds`;
  the default is 30 seconds, and the tool has no maximum of its own (`pkg/tools/bash.go` of
  `core-agent` v3.3.1, where a call that times out now returns its partial output marked `timed_out` rather than an error). A command that the credential broker runs (`kubectl`, `gcloud`)
  ends after 300 seconds, a bound that no install can change
  (`k8s-operator/internal/controller/credential_proxy_exec_tier.go:87-90`).
- **The task.** `spec.lifecycle.activeDeadlineSeconds` is the task deadline: "the hard ceiling on
  one task's wall clock", a required field
  (`k8s-operator/api/v1alpha1/agentprofile_types.go:425-429`); the `cluster` and `tse` profiles of
  the chart have 1800 seconds and the fleet audit has 3600
  (`charts/kube-agents/values.yaml:2889,2935,2984`), and the cap of an install is 21600 by
  default. `maxTurns` is the turn budget: how many model calls one turn of a task makes at most
  (`agentprofile_types.go:342-344`).
- **The end of a turn.** The worker kills each process that a turn left, also a background one
  that left the process group of the harness. Without that, "in a reused pod it would still be
  running, with the pod's credentials and its scratch directory, during the next turn, which can
  be another requester's" (`a2a/worker-adapter/harness.go:536-556`). After each task the worker
  empties each writable mount (`a2a/worker-adapter/profile.go:835-843`).
- **Files.** The root file system is read-only (`k8s-operator/internal/controller/agentprofile_pool.go:749`).
  The writable places for the files of a task are `emptyDir` mounts: `/scratch` (the work
  directory), `/home/node` and `/tmp` (`agentprofile_pool.go:83-105`). The pod has two more
  writable mounts, for the config of the harness and for the task token
  (`agentprofile_pool.go:107-117`). For the shell of a persona, the gate of `core-agent` refuses a
  write target that it can see in a command when the target is "outside workdir and the temp
  directories"; the comment calls this "a best-effort narrowing", and an interpreter passes it
  unseen (`a2a/cmd/core-agent-harness/policy.go:93-98`). By that comment, a redirect to
  `/home/node` is refused.
- **Web search.** The model provider runs it: "no gate or plugin sees its calls"
  (`a2a/lib/coreagentwire/wire.go:70-72`), and it needs no egress of the pod. `core-agent` sends
  the search only for a model name that it knows as Gemini 3 or later; "for any other name (an
  alias such as model-default included) it drops search and logs that once"
  (`a2a/cmd/core-agent-harness/model_test.go:29-32`). Each of the six profiles of the chart has
  `model: model-default` (`charts/kube-agents/values.yaml:2881,2922,2970,3017,3070,3106`).
- **Memory.** A worker pod cannot reach the memory service: its egress is "DNS, the bus, LiteLLM
  and the credential broker's credentialed port only"
  (`k8s-operator/internal/controller/agentprofile_namespace.go:295-297`), and the memory design
  rules it out for each "pod that executes model-chosen commands" (`memory.md:324`). The query
  subject of the curator is granted to the `agent` bus principal
  (`k8s-operator/internal/controller/platformagent_a2a_authmap.go:318-324`) and, while the curator
  is rendered, to the pod connection of the `helpers` profile's `unattended` tier
  (`a2a/authcallout/helpers_curator.go`); no other profile holds it, and a read-only query for a
  profile "is proposed" and not built (`memory.md:366`). A profile can get a bus grant for the
  topic `shared.blueprint`, which holds the decision digest of the curator: `bus.subscribeTopics`
  grants a topic (`agentprofile_types.go:382-389`), and the `tse` profile of the chart has that
  grant (`charts/kube-agents/values.yaml:2885-2886`). No tool of a worker reads a topic:
  `read_topics` is a tool of the console MCP server (`a2a/cmd/mcp/main.go:235`), and the worker
  image gets two programs of the bus module, the worker adapter and the harness, and not its
  topics CLI (`a2a/Dockerfile.worker:41,45,385-386`). One
  profile gets recalled records today, with no grant of its own. For the profile that
  `spec.projectPlanner.profile` names, with the curator on, the gateway "asks the curator for the
  project records that answer the task's question and attaches the ones whose sources the asker
  could already see, as a text part inside an untrusted-data block"
  (`a2a/gateway/project_recall.go:20-25`, `memory.md:724`). The persona of a worker is mounted
  read-only (`k8s-operator/internal/profilepod/profilepod.go:215`).

## Decisions

"Decider: none" marks a row that changes nothing in the product: the page records what exists
and a default. Rows 5 and 6 have the answer of the security approver of 2026-12-18; the text
below the table has its words.

| #   | Item                                                           | Proposal for a profile worker                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Where it is, its default, what a task gets                                                                                                                                                                                                                                                                                                                                                                       | Decider                                                                                                                                                                                                                                 |
| --- | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | A long run in the foreground (`terminal`, `timeout` up to 600) | It exists; no new setting. One shell call runs as long as its `timeout_seconds` says, inside the task deadline.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | The argument `timeout_seconds` of a shell call; default 30 seconds; no maximum of the tool. The bounds are the task deadline of the AgentProfile and 300 seconds for a command that the broker runs. A text that moves from a platform SOP names the argument (build item 1).                                                                                                                                    | none                                                                                                                                                                                                                                    |
| 2   | A background run (`background: true`)                          | No background mode; the need has an equivalent. Two platform prompts use `background: true`, each for a fleet command that outlasts the 600 seconds foreground maximum of `terminal`. The shell of a profile has no such maximum, so the same command runs in one foreground call with a larger `timeout_seconds`, inside the task deadline. A process that outlives its turn is what the worker removes on purpose.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Nothing new. A text that moves from a platform SOP does not tell the model to start a background run (build item 1).                                                                                                                                                                                                                                                                                             | none                                                                                                                                                                                                                                    |
| 3   | A write built-in (`write_file`, `patch`)                       | Not needed. No platform skill, SOP or cron prompt tells the model to use `write_file`, and the one use of `patch` has a short script beside it. A task with `shell` writes files with shell commands; a task with no `shell` has no need to write a file. A write that must last goes through a version-control verb of the broker, not through a file tool.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | The work directory `/scratch` and `/tmp`, with a granted `shell`; the gate refuses a write target that it can see in another place. The worker empties each writable mount after each task.                                                                                                                                                                                                                      | none                                                                                                                                                                                                                                    |
| 4   | Open question 1: the six Hermes tools                          | Answer: the repository cannot list the bundle, and this design does not need the list. The tree shows `execute_code` (a patch blocks it on cron runs) and `delegate_task` (the kanban patches), and the toolsets `todo` and `session_search` (the Chat Agent turns them off by name). It names the `send_message` tool module of Hermes in the chat adapter (`deploy/docker/plugins/chat/adapter.py:474`) and `clarify` in a click handler (`deploy/docker/patches/slack_ux_clicks.py:12`). No platform skill, SOP or cron prompt tells the model to use one of the six, so a profile worker needs none of the six.                                                                                                                                                                                                                                                                                                                                                                                                                        | Nothing. Delegation of a profile is a task on the bus (group (k) of the inventory), and a post to chat is group (d).                                                                                                                                                                                                                                                                                             | none                                                                                                                                                                                                                                    |
| 5   | Open question 2: `web_search` from a profile                   | Answer: the egress of the pod does not block it, because the model provider runs the search. On a default install it still does not run: each profile of the chart has the model alias `model-default`, and `core-agent` drops the search for a name that it does not know. The prompts of the platform agent tell the model to use the search, so the grant must work under the alias before a profile takes that work (build item 2). The security approver said yes on 2026-12-18, with three conditions (they are in build item 2). After build item 2, a turn of a persona that grants `web_search` sends the queries that the model chose to the search of the model provider, with no gate on a call. It is another search than the one of the platform agent: the server-side search of the model provider in place of DuckDuckGo, with no cap for a turn (a cap is decided as not needed now, #7392) and no plugin hook. Its results are web content that nobody checked, in a turn that can hold a shell and broker credentials. | The persona grant `web_search` (the `cluster` and `tse` personas have it). Default after build item 2: on for a persona that grants it, when the route behind the alias offers a search.                                                                                                                                                                                                                         | The answer to the question: none. Build item 2: the security approver. The code is `a2a/cmd/core-agent-harness`, of the area "Agent-to-agent bus" (`a2a/`, [`ownership.md`](../ownership.md)), and the module `core-agent` that it uses |
| 6   | Memory recall (#10210): `memory_recall`, `memory_reflect`      | An equivalent through the gateway; no route and no grant for the worker pod. (a) A worker pod does not dial the memory service: the memory design rules that out. (b) For a task that the gateway sends to a profile that the install names, the gateway recalls the shared records that answer the question of the task. It attaches them as a text part inside an untrusted-data block (build item 3). That is the carrier of the project recall for the project planner profile. The shared records are of two banks, the `scope:shared` entries of `kube-agents-memory` and the decision records of `kube-agents-decisions`. The security approver said yes for both banks and decided the way to each bank, the filter and the tasks (below the table). A task that carries a write permit gets no recall for now. (c) The topic grant for `shared.blueprint` is no equivalent: no tool of a worker reads a topic. (d) The read-only query of the curator for a profile, which `memory.md` proposes, stays a proposal of that design. | The gateway reads the profile name from `A2A_SHARED_RECALL_PROFILE` (stripped, an exact match); no field of the PlatformAgent sets it yet. Default: off. A task gets the records at its start, as quoted data, and has no recall tool during the task. A choice of this proposal: with no Hindsight-backed memory on the install, the gateway attaches nothing, as the platform agent has no recall there today. | The security approver: yes, on 2026-12-18                                                                                                                                                                                               |

Why row 6 proposes the gateway. The platform agent got its read because the need stayed without
one: "withholding it did not stop this agent needing the corpus", and "a specialist with no
sanctioned route improvised five, the worst of which was a 79,815-byte fork of the shared corpus
written into its own skill file" (`agents/platform/config.yaml:383-389`). A profile worker cannot
keep such a copy: its persona is mounted read-only, and the worker empties each writable mount
after each task. The memory design keeps each pod that runs model-chosen commands away from the
memory service. So the proposal gives the worker pod no route and no grant: the gateway asks, and
the task gets text. That path is on `main` for one profile and for the project records.

A comment on #6671 of 2026-12-03 describes the same shape for the per-user memory of the front
door, as "a shape a profile worker could reuse for memory"
([the comment](https://github.com/gke-labs/kube-agents/issues/6671#issuecomment-7393291506)). There
the gateway recalls before the turn and sends the hits as a data part; the worker harness registers
an in-process memory backend over those items, so the model has memory tools; a write is recorded
in the result of the turn, and the gateway applies it after a scope check. It has "no new egress
from the worker", and a search in the turn covers only the items that were delivered. Row 6 takes
the first half of that shape and differs in three points: the records are a text part inside an
untrusted-data block, the worker registers no memory tool, and there is no write.

Three things that row 6 left open, with the answer of the security approver to each one
([the comment](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689) of
2026-12-18). The project recall has a rule for the first two (`a2a/gateway/project_recall.go`).

- **The filter.** The project recall keeps a record only when the asker could already see each
  of its sources, and it drops a record with no source (`project_recall.go:118-134`). The
  `scope:shared` entries come from chat and have no typed sources, so that check would drop each
  of them. The platform agent reads them today by the tag `scope:shared` alone, and it gets the
  decision records by the shared query of the curator. The answer for the bank
  `kube-agents-memory`, where the proposal was the tag `scope:shared` alone, read-only, and
  never a `user:<id>` entry: "the tag alone. The `scope:shared` filter is fixed in code,
  read-only, and never returns a `user:<id>` entry. Since Hindsight has no per-caller auth, that
  filter is the only control, so it gets a conformance row and a mutation." The answer for the
  bank `kube-agents-decisions`, where the question was if the gateway may use the filter of the
  shared query of the curator with no new filter: "yes."
- **The tasks.** The project recall runs only for a task that the gateway itself sent to the
  named profile, with the grant that the gateway minted, and never for a child below a schedule
  (`project_recall.go:70-91`); a child of the turn of a person gets the records. The memory
  states of the session route have another rule for the bank `kube-agents-memory`: a scheduled
  run with no person gets "Shared memory only", and "a task delegated to a profile" gets "No
  conversational memory at all" (`a2a/usermemory/scope.go:87-94,175-184`, which
  `a2a/gateway/usermemory_recall.go` calls for session-route recall). The platform agent has its read in each turn today. So two rules of the tree meet here.
  The answer: "yes, as you recommend. `kube-agents-memory`: the session route's rule (a
  delegated task gets none; a scheduled run gets shared entries only), plus shared entries for a
  task the gateway sent to the named profile at the root. Decision records: the identity rule as
  it is." A task is at the root when the gateway starts it with no parent task.
- **Where the text can go.** A recalled record is in the context of the model. So it can reach
  each output of the task: its result and what is posted from it, and a proposal that the
  profile publishes through the broker. The platform agent has the read and its outputs in one
  pod today. The dispatch design has a rule for a profile task: "A task treats recalled memory as
  untrusted context, and an Unattended task never proposes a change on the strength of memory
  alone" (`spec-profiles-dispatch.md:134-136`). The answer: "the design sentence is enough, with
  one addition. Recalled text goes in an untrusted-data block. A task carrying a write permit
  gets no recall until the permit's own design has looked at it." This page reads "the permit's
  own design" as the write-permit design
  ([`unattended-write-permit.md`](unattended-write-permit.md), #6672). The gateway decides when
  it sends the task, on what it has there: a task whose change was requested gets no part, and a
  run of a schedule that `A2A_UNATTENDED_WRITE_SCHEDULES` names gets none. That variable is a
  JSON array of schedule names. When it is set and cannot be read, or one of its names is no
  valid object name, no run of a schedule gets a part.

What build item 3 adds to the product. The build has a boundary change for each bank that it
recalls. The answer of the security approver in the same comment is "yes, for both banks", and
it names the way to each bank.

- **The `scope:shared` entries of `kube-agents-memory`.** The curator does not serve this bank:
  its query refuses each bank but `kube-agents-decisions` and the bank that its own config names
  (`a2a/memory/curator.go:3030-3045`). On a Hindsight-backed install the operator gives the
  gateway the address of Hindsight and an egress rule to it, for the per-user memory of the
  session route (`k8s-operator/internal/controller/platformagent_a2a_manifests.go`,
  `platformagent_a2a_gateway_egress.go`). In `a2a/`, `a2a/gateway/usermemory_recall.go` wires
  `usermemory.NewHindsightStore` against `kube-agents-memory` for session conversational memory when
  `A2A_MEMORY_MODE=hindsight` and `HINDSIGHT_API_URL` is set, while profile workers do not yet read
  `kube-agents-memory`; on this path build item 3 reuses the gateway's existing Hindsight egress for
  profile shared recall. It adds no route and no grant. Hindsight has no per-caller auth
  (`a2a/memory/types.go:41-42`), so the split between the `scope:shared` entries and the
  `user:<id>` entries of that bank then rests on the tag filter of the gateway alone. The
  answer: "`scope:shared` comes through the gateway's existing memory egress, with no new route
  or grant." So the build takes this path.
- **The decision records of `kube-agents-decisions`.** The curator serves them on the shared
  query, which is for the `agent` principal alone. The gateway is in the bus account TRUSTED, and
  the curator is in APP. The project query is the only service that APP exports to TRUSTED, and
  the curator answers it "from the project bank alone"
  (`k8s-operator/internal/controller/platformagent_a2a_identities.go:362-367`,
  `platformagent_a2a_manifests.go:1797-1803`). This page named three ways for the gateway to
  these records: a second service export of APP; a project query that also answers decision
  records; or a read of the bank on the Hindsight path above. The answer: "For the decision
  records, please take the second way in the design: the curator's project query also answers
  decision records. That keeps the curator the only reader of that bank, and needs no new
  grant." So the project query also answers decision records, and the rule that it answers from
  the project bank alone ends. The curator answers a request with `records: decisions` from
  `kube-agents-decisions` under the tag `scope:shared`, behind its switch
  `CURATOR_PROJECT_QUERY_DECISIONS`. The gateway sends that request for a task of the named
  profile and attaches the records in the block `shared-memory`. A record that the curator
  marked as untrusted has the line `untrusted: true` below its id in that block. Each record
  has one `sources:` line there. The curator gives the sources from its own record index
  ([`memory.md`](memory.md), the project query): the
  sources that the record names, `sources: none`, or `sources: not known` for a record that the
  index does not hold. The first way and the third way are no part of the proposal.

Beside that, the build adds a setting that names the profile and one more text part in a task.
The build recalls both banks, as the platform agent gets both today. Of the build, the gateway
part for the decision records is on `main`. The `scope:shared` entries of `kube-agents-memory`
and the setting of the PlatformAgent are not built yet. Until that setting exists, the decision
records reach a task only where a project planner is named too, because the operator renders
the publish grant of the gateway on the project query only for such an install.

The CR field `spec.harness.memory` chooses the memory provider today: "Only a Hindsight-backed
provider reaches the specialist profiles, and only read-only"
(`k8s-operator/api/v1alpha1/common_types.go:1732-1733`). Its part for the platform agent goes
with the Hermes pod, and build item 3 says what turns the shared recall on for a profile. Its
part for the front door belongs to the row `multiuser_memory` of group (l) of the inventory.

When build item 3 comes was a product call, and row 6 does not decide it. The decision of
2026-12-18: build item 3 comes before Hermes is removed, for an install that chose the
Hindsight-backed provider. Two facts spoke for it: the path exists today for the project planner
profile, and the config comment says that the agent needed the corpus. Until the build, the
platform persona on a profile gets no shared record in a turn: no entry is put into its context,
and it has no recall tool. An install with the default provider loses nothing, because the
platform agent has no recall there today.

## The build list

1. **The texts that move.** A change that moves a platform SOP, skill or cron prompt to a profile
   persona writes the shell call with `timeout_seconds` where the platform text has
   `timeout: 600`, and takes out each `background: true`. It is a part of the change that moves
   the text, with the eval of that change; it is no pull request of its own. Closes line 1 of
   [Done when](#done-when).
2. **Web search under the model alias.** The worker adapter and the harness (`a2a/worker-adapter`,
   `a2a/cmd/core-agent-harness`), which the area "Agent-to-agent bus" owns: a turn whose policy
   grants `web_search` sends the search when the route behind the alias of the profile offers it.
   Two ways are open for the owner: the profile names the model of the route, or the harness gets
   one setting that says that the route offers a search. With a test for the alias. The answer
   of the security approver of 2026-12-18 is "yes, with conditions", and each condition is a
   part of this item: "Only personas that already grant `web_search`." "Results are labelled as
   untrusted content." "The build records a per-turn search count, so it's visible the way the
   current tool loop's cap is." Closes line 2.
3. **Shared recall through the gateway.** The gateway, the curator and the operator
   (`a2a/gateway`, `a2a/memory`, `k8s-operator`): for a task that the gateway sends to the
   profile that the install names, the gateway recalls the shared records and attaches the kept
   ones as a text part inside an untrusted-data block. The model is the project recall
   (`a2a/gateway/project_recall.go`). The banks, the way to each one, the filter and the tasks
   are the answer of the security approver to row 6 (the text below the Decisions table has its
   words). Three terms of that answer are parts of this item: the `scope:shared` filter is fixed
   in code and gets a conformance row and a mutation; the recalled text goes into an
   untrusted-data block; and a task that carries a write permit gets no recall until the
   write-permit design has looked at it. Closes line 3.

Rows 2, 3 and 4 have no build work.

## Done when

For the build (code and tests on `main`):

1. Each text that a profile persona got from a platform SOP, skill or cron prompt names
   `timeout_seconds` for a long command and tells no background run.
2. A profile with the model alias of the install and a persona that grants `web_search` sends
   the search to the model route, with a test of the harness for the alias and a test that a
   persona with no grant sends none. The results are labelled as untrusted content, and the
   build records the search count of each turn.
3. A task that the gateway sends to the profile that the install names for shared recall carries
   the shared records as a text part inside an untrusted-data block. The tests show it for that
   profile, show that a task of another profile carries none, and show that a refusal, a timeout
   or a backend that is off attaches nothing. A task that carries a write permit carries none.
   The `scope:shared` filter has a conformance row and a mutation. A worker pod has no memory
   grant and no egress to the memory service.

For the text:

4. The rows of the inventory that this page names give their destination (in the change that adds
   this page). With the answers to rows 5 and 6, the memory row and the summary of group (i) of
   the inventory, and the toolsets comment of the worked `platform` profile in
   `spec-subagent-profiles.md`, say the result (in the same change).

## What stays out

- The run limits that have their decision: the web-search cap and the model stream deadline
  (#7392), the turn limit of a scheduled run (`maxTurns` of an AgentSchedule), and
  `permission_refusal_halt_after`.
- Plugins and hooks (`profile-worker-hooks.md`), and the writable memory of the front door
  (the row `multiuser_memory` of group (l) of the inventory).
- The shell sandbox and what goes away with it (#9808), and the tools images of a profile (#9813).
- A list of the tools of the Hermes bundle from a running pod.

## Checked, and not checked

Checked in the code on `main` at `f93e3a4f3`, each at the file and line that this page names: the
three built-ins of a persona and the sentence on a file write; the classes of the `core-agent`
built-ins and the memory tools that a worker does not register; the default and the argument of
the shell timeout, in the source of `core-agent` at the version that `a2a/go.mod` pins; the 300
seconds of a broker command; the deadline and the turn budget of an AgentProfile and the values
of the chart profiles; the kill of leftover processes and the reset of the writable mounts; the
read-only root, the writable mounts and the comment on the write-target check of the harness; the
web search of the model provider, the drop for an alias in the test of the harness, and the model
alias of the six chart profiles; the egress rule of a worker pod; the lines of `memory.md`; the
bus grant of the curator query; the topic grant of an AgentProfile, the grant of the `tse`
profile, the server that registers `read_topics` and the two programs of the worker image; the
project recall of the gateway, with its source check and its identity rule, and the service export
of its query; the memory states of the session route; the search backend, its cap and the plugin
hook of the platform agent; the comment on the auth of Hindsight; the bank rule of the query of
the curator, the two banks of the memory provider, and the Hindsight address and egress rule that
the operator gives the gateway; the lines of the platform prompts and of the platform config that
this page quotes; the memory overlay of the operator and the comment of the CR field; the
read-only mount of the persona. The sentences on `A2A_SHARED_RECALL_PROFILE`, on
`A2A_UNATTENDED_WRITE_SCHEDULES` and on the `records: decisions` request were checked later, in
`a2a/gateway/shared_recall.go`, `a2a/gateway/config.go` and `a2a/memory/project_query.go`, with
the change that added the gateway part. The sentence on the `sources:` line was checked in
`a2a/gateway/shared_recall.go` and `a2a/memory/project_query.go`, with the change that added the
line.

Not checked:

- No run on an install. That a web search is dropped under the alias is read in the code and in
  its unit test; no live turn shows it. That the gate refuses a redirect to `/home/node` is read
  in the comment of the harness; no shell call ran against it. The list of the Hermes bundle
  needs a run of `hack/agent_tool_surface.py` in a pod.
- How often a turn of the platform agent sends a web search or gets a recalled entry. The
  prompts tell the first and the provider does the second; the repository has no record of
  either.
- The four other routes that the comment of the platform config counts; it does not list them.
- Whether the gateway reads `kube-agents-memory` for profile workers today. The gateway dials
  Hindsight on `kube-agents-memory` for session conversational memory (`a2a/gateway/usermemory_recall.go`
  and `a2a/usermemory/hindsight.go`), not yet for profile workers' shared/decision recall.
- The curator answers a shared query from local record files when it has no Hindsight
  (`a2a/memory/curator.go:3083`). The proposal does not use that: row 6 attaches nothing with no
  Hindsight-backed memory.
- If `core-agent` has a setting that turns the search on for a model name that it does not know
  (build item 2 names two ways and picks none).
- How the harness labels the results of a search that the model provider runs, and where it
  counts the searches of a turn. Build item 2 decides both.
- Each platform prompt for a background run or a file tool: this page quotes the places that tell
  one, from a search of `agents/platform/` for `background`, `write_file` and `patch`. It did not
  read the prompts of `agents/chat/` or of an AgentPlugin.
- `memory.md` says that AgentProfile pods read the digest topic and run local
  `decision_memory.py` and `curator check` (its lines 366, 754 and 760). The build file of the
  worker image names neither program. That no tool of a worker reads a topic comes from a search
  for `topic` in the worker adapter, the harness, the persona library and the wire library of the
  harness; one README has the word. `profile-worker-hooks.md` says that memory recall belongs to
  the memory work; row 6 of this page is its place now. Those lines belong to the two designs;
  this change does not edit them.
- The inventory still cites the Claude Code persona renderer, which is gone, in the row
  "`hermes-cli` / `hermes-api-server` bundles" and in blocker 11, and the "Where" cell of its
  memory row has line numbers of an older `main`. Those cells belong to other work; this change
  does not edit them.
