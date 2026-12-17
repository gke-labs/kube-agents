# A long run, a write built-in and memory recall for a profile worker

A proposal for decision. This is the design for #9812 and for the memory ask of #10210, parts of
the epic #6526. The platform agent has a `terminal` tool with a long timeout and a background
mode, the file tools `write_file` and `patch`, and a memory provider with two recall tools. This
page says what a profile worker gets for each, and it answers open questions 1 and 2 of
[`platform-as-profile-inventory.md`](platform-as-profile-inventory.md). One row of
[Decisions](#decisions) is for the security approver: row 6, memory recall. Each other row
changes no route, no permission, no credential and no data flow, and takes a default that this
page records.

Related designs: [`spec-subagent-profiles.md`](spec-subagent-profiles.md) (the profile and its
limits), [`memory.md`](memory.md) (the memory service and its curator),
[`profile-worker-hooks.md`](profile-worker-hooks.md) (it left memory recall out).

## What the platform agent has today

- **A long run.** The `terminal` tool takes a `timeout`, and 600 seconds is its foreground
  maximum. Two prompts tell the model to run a fleet command again with `background: true` when
  it outlasts that (`agents/platform/AGENTS.md:72`, `agents/platform/SOUL.md:246`). Two SOPs tell
  it the other way: "in the foreground, with the terminal tool's `timeout: 600`", "and never in
  the background" (`agents/platform/governance/compliance_audit_sop.md:98`,
  `obtainability_audit_sop.md:124`).
- **File tools.** `write_file` and `patch` run in the shell sandbox (`agents/platform/AGENTS.md:94`).
  No skill, SOP or cron prompt under `agents/platform/` tells the model to use `write_file`. One
  skill permits `patch`, beside a short script, for the fields of one finding, and forbids both
  tools for a whole document (`agents/platform/skills/fleet-audit/SKILL.md:113-118`).
- **The six tools of open question 1.** The Hermes source is not in the repository: the image is
  pinned by digest (`tags.env`), and the config says only "the full hermes-cli set (36 tools
  here)" (`agents/platform/config.yaml:311`). `hack/agent_tool_surface.py` prints the tools of a
  running pod by name. In the prompts of `agents/platform/`, `execute_code` is named only to
  forbid it (`fleet-audit/SKILL.md:117`), and `delegate_task`, `todo`, `session_search`, `clarify`
  and `send_message` are not named as tools.
- **Memory recall.** A read-only provider with `memory_recall` and `memory_reflect`. It is off in
  the config that the image holds (`memory_enabled: false`, `provider: ""`,
  `agents/platform/config.yaml:414-417`); the operator writes a provider for it only when the
  install chose the Hindsight-backed one
  (`k8s-operator/internal/controller/platformagent_manifests.go:1601-1608`). One
  line tells the model about the two tools (`agents/platform/AGENTS.md:16`); no skill, SOP or cron
  prompt names them.

## What a profile worker has today

The harness of a profile worker is `core-agent` (`a2a/go.mod:9`).

- **Three built-ins.** A persona can grant `read_file`, `web_search` and `shell`
  (`a2a/lib/persona/persona.go:44-51`). "No file-write tool is granted: no persona built-in names
  one (a granted shell can still write)" (`a2a/worker-adapter/coreagent_grant.go:36-37`). The
  worker registers no memory tool of `core-agent` (`a2a/lib/persona/toolgrant/toolgrant.go:126-131`).
- **The shell.** `shell` is the `bash` tool of `core-agent`. One call takes `timeout_seconds`;
  the default is 30 seconds, and the tool has no maximum of its own (`pkg/tools/bash.go` of
  `core-agent` v3.3.0-dev.1). A command that the credential broker runs (`kubectl`, `gcloud`)
  ends after 300 seconds, a bound that no install can change
  (`k8s-operator/internal/controller/credential_proxy_exec_tier.go:87-90`).
- **The task.** `spec.lifecycle.activeDeadlineSeconds` is "the hard ceiling on one task's wall
  clock", a required field (`k8s-operator/api/v1alpha1/agentprofile_types.go:425-429`); the
  `cluster` and `tse` profiles of the chart have 1800 seconds and the fleet audit has 3600
  (`charts/kube-agents/values.yaml:2889,2935,2984`), and the cap of an install is 21600 by
  default. `maxTurns` is the turn budget (`agentprofile_types.go:342-344`).
- **The end of a turn.** The worker kills each process that a turn left, also a background one
  that left the process group of the harness. Without that, "in a reused pod it would still be
  running, with the pod's credentials and its scratch directory, during the next turn, which can
  be another requester's" (`a2a/worker-adapter/harness.go:536-556`). After each task the worker
  empties each writable mount (`a2a/worker-adapter/profile.go:835-843`).
- **Files.** The root file system is read-only (`k8s-operator/internal/controller/agentprofile_pool.go:749`).
  The writable places are `emptyDir` mounts: `/scratch` (the work directory), `/home/node` and
  `/tmp` (`agentprofile_pool.go:83-105`).
- **Web search.** The model provider runs it: "no gate or plugin sees its calls"
  (`a2a/lib/coreagentwire/wire.go:70-72`), and it needs no egress of the pod. `core-agent` sends
  the search only for a model name that it knows as Gemini 3 or later; "for any other name (an
  alias such as model-default included) it drops search and logs that once"
  (`a2a/cmd/core-agent-harness/model_test.go:29-32`). Each shipped profile has
  `model: model-default` (`charts/kube-agents/values.yaml:2881,2922,2970`).
- **Memory.** A worker pod cannot reach the memory service: its egress is "DNS, the bus, LiteLLM
  and the credential broker's credentialed port only"
  (`k8s-operator/internal/controller/agentprofile_namespace.go:295-297`), and the memory design
  rules it out for each "pod that executes model-chosen commands" (`memory.md:324`). The query
  subject of the curator is granted to the `agent` bus principal alone
  (`k8s-operator/internal/controller/platformagent_a2a_authmap.go:318-324`); a read-only query for
  a profile "is proposed" and not built (`memory.md:366`). A profile can read the
  decision digest of the curator on the topic `shared.blueprint`: `bus.subscribeTopics` grants a
  topic (`agentprofile_types.go:382-389`), the worker reads it with `read_topics`
  (`a2a/mcp/topics.go:22-23`), and the shipped `tse` profile has that grant
  (`charts/kube-agents/values.yaml:2885-2886`). The persona of a worker is mounted read-only
  (`k8s-operator/internal/profilepod/profilepod.go:215`).

## Decisions

"Decider: none" marks a row that changes nothing in the product: the page records what exists
and a default. Row 6 waits for the answer of the security approver; this page gets his answer
before it merges.

| #   | Item                                                           | Proposal for a profile worker                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Where it is, its default, what a task gets                                                                                                                                                                                                                                                         | Decider                                                                                                                   |
| --- | -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| 1   | A long run in the foreground (`terminal`, `timeout` up to 600) | It exists; no new setting. One shell call runs as long as its `timeout_seconds` says, inside the wall clock of the task.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | The argument `timeout_seconds` of a shell call; default 30 seconds; no maximum of the tool. The bounds are `spec.lifecycle.activeDeadlineSeconds` of the AgentProfile and 300 seconds for a command that the broker runs. A text that moves from a platform SOP names the argument (build item 1). | none                                                                                                                      |
| 2   | A background run (`background: true`)                          | No background mode; the need has an equivalent. Two platform prompts use `background: true`, each for a fleet command that outlasts the 600 seconds foreground maximum of `terminal`. The shell of a profile has no such maximum, so the same command runs in one foreground call with a larger `timeout_seconds`, inside the task deadline. A process that outlives its turn is what the worker removes on purpose.                                                                                                                                                                                                                                                  | Nothing new. A text that moves from a platform SOP does not tell the model to start a background run (build item 1).                                                                                                                                                                               | none                                                                                                                      |
| 3   | A write built-in (`write_file`, `patch`)                       | Not needed. No platform skill, SOP or cron prompt tells the model to use `write_file`, and the one use of `patch` has a short script beside it. A task with `shell` writes files with shell commands; a task with no `shell` has no need to write a file. A write that must last goes through a version-control verb of the broker, not through a file tool.                                                                                                                                                                                                                                                                                                          | The writable mounts of the worker pod (`/scratch`, `/home/node`, `/tmp`), with a granted `shell`. The worker empties them after each task.                                                                                                                                                         | none                                                                                                                      |
| 4   | Open question 1: the six Hermes tools                          | Answer: the repository cannot list the bundle, and this design does not need the list. The tree shows `execute_code` (a patch blocks it on cron runs) and `delegate_task` (the kanban patches), and the toolsets `todo` and `session_search` (the Chat Agent turns them off by name); it shows nothing for `clarify` and `send_message`. None of the six is named as a tool by a platform skill, SOP or cron prompt, so a profile worker needs none of the six.                                                                                                                                                                                                       | Nothing. Delegation of a profile is a task on the bus (group (k) of the inventory), and a post to chat is group (d).                                                                                                                                                                               | none                                                                                                                      |
| 5   | Open question 2: `web_search` from a profile                   | Answer: the egress of the pod does not block it, because the model provider runs the search. On a default install it still does not run: the profile has the model alias `model-default`, and `core-agent` drops the search for a name that it does not know. The work of the platform agent uses the search today: its persona names it as the fallback behind Developer Knowledge (`agents/platform/SOUL.md:130`), and so does a skill reference (`agents/platform/skills/gke-basics/references/cli-reference.md:13-16`). So the grant must work under the alias before a profile takes that work (build item 2); the item is on the path of the removal of Hermes. | The persona grant `web_search` (the `cluster` and `tse` personas have it). Default after build item 2: on for a persona that grants it, when the route behind the alias offers a search.                                                                                                           | none for the answer. Build item 2: the owner of the area "Agent-to-agent bus" (`a2a/`, [`ownership.md`](../ownership.md)) |
| 6   | Memory recall (#10210): `memory_recall`, `memory_reflect`      | No direct route, and no new grant for the removal of Hermes. (a) A worker pod does not dial the memory service: the memory design rules that out. (b) The equivalent that exists is the decision digest on the topic `shared.blueprint`, for a profile that has the topic in `bus.subscribeTopics`. (c) The read-only query of the curator for a profile, which `memory.md` proposes, stays a proposal of that design; the removal of Hermes does not need it.                                                                                                                                                                                                        | `bus.subscribeTopics` of the AgentProfile; default: no topic (the shipped `tse` profile has `shared.blueprint`); a task reads the digest with `read_topics`, as quoted data. With the curator off, the topic has no digest.                                                                        | The security approver                                                                                                     |

Why row 6 proposes no route. The platform agent got its read because a specialist with no
sanctioned read kept a copy of its own: "a 79,815-byte fork of the shared corpus written into
its own skill file" (`agents/platform/config.yaml:384-389`). A profile worker cannot keep such a
copy: its persona is mounted read-only, and the worker empties each writable mount after each
task. On the platform agent, recall is off until an install turns it on, and no skill, SOP or
cron prompt names the two tools. A route for each worker would be a new bus grant and a new data
flow, for a need that no text has today.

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
   one setting that says that the route offers a search. With a test for the alias. Closes line 2.

Rows 2, 3, 4 and 6 have no build work with the proposals of this page. If the security approver
answers row 6 with "a route", the build is the proposal of `memory.md` (a query subject for the
caller and a reply subject of its own), and it belongs to the memory design.

## Done when

For the build (code and tests on `main`):

1. Each text that a profile persona got from a platform SOP, skill or cron prompt names
   `timeout_seconds` for a long command and tells no background run.
2. A profile with the model alias of the install and a persona that grants `web_search` sends
   the search to the model route, with a test of the harness for the alias and a test that a
   persona with no grant sends none.
3. The rows of the inventory that this page names give their destination (in the change that adds
   this page).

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
of the shipped profiles; the kill of leftover processes and the reset of the writable mounts; the
read-only root and the three writable mounts; the web search of the model provider, the drop for
an alias in the test of the harness, and the model alias of the shipped profiles; the egress rule
of a worker pod; the two lines of `memory.md`; the bus grant of the curator query; the topic
grant of an AgentProfile, the `read_topics` tool and the grant of the `tse` profile; the lines of
the platform prompts that this page quotes; the memory block of the platform config and the
memory overlay of the operator; the read-only mount of the persona.

Not checked:

- No run on an install. That a web search is dropped under the alias is read in the code and in
  its unit test; no live turn shows it. The list of the Hermes bundle needs a run of
  `hack/agent_tool_surface.py` in a pod.
- If `core-agent` has a setting that turns the search on for a model name that it does not know
  (build item 2 names two ways and picks none).
- Each platform prompt for a background run or a file tool: this page quotes the places that tell
  one, from a search of `agents/platform/` for `background`, `write_file` and `patch`. It did not
  read the prompts of `agents/chat/` or of an AgentPlugin.
- The inventory still cites the Claude Code persona renderer, which is gone, in the row
  "`hermes-cli` / `hermes-api-server` bundles" and in blocker 11, and the "Where" cell of its
  memory row has line numbers of an older `main`. Those cells belong to other work; this change
  does not edit them.
