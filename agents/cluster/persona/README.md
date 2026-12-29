# Cluster agent persona

The cluster agent written in the [persona format](../../../a2a/lib/persona/README.md):
an SRE for one GKE cluster, read-only on that cluster, which each task names
through the `project`, `cluster` and `location` parameters. It opens a pull
request on the install's managed repository only when the task asks for that
change, and the credential broker admits that write only under the task's
permit. It is the example persona for
#3656, for the profile dispatcher (#3655) to run.

It ships as its own image, `persona-cluster` (`a2a/Dockerfile.persona-cluster`,
with this directory under `/files`), and the chart's `profiles.cluster.enabled`
renders the generic `cluster` AgentProfile that runs it (#3658). A profile
worker pod mounts the image at `/persona`. The chart README's
[Optional AgentProfiles](../../../charts/kube-agents/README.md#optional-agentprofiles-profilestse-profilescluster-profilesfleetaudit-profileshelpers-profileshelperscluster)
section, under `profiles.cluster`, says when a pod runs it.

`skills_manifest.sha256` is this directory's content manifest, which the
profile worker checks the image's files against at start
([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)).
After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

The Hermes cluster profiles don't use it: `deploy/docker/Dockerfile` copies only
the Hermes template items (`SOUL.md`, `AGENTS.md`, `CAPABILITIES.md`,
`config.yaml`, `skills/`) into `/opt/cluster-template`, leaving this directory
out of the `platform-agent` image. This directory is the generic version of the
same agent, with the kanban loop, the per-cluster stamping and the pinned
kubeconfig taken out: credentials for the task's target come from the credential
proxy under the task's grant.

The profile worker sets `PROFILE_TASK_PROJECT`, `PROFILE_TASK_LOCATION` and
`PROFILE_TASK_CLUSTER` from the task's parameters; the instructions' first step
reads the target from them.

Each skill's `SKILL.md` (and
[`workload-triage-scan/references/reporting.md`](skills/workload-triage-scan/references/reporting.md))
is its `agents/cluster/skills` source with only the edits
`a2a/lib/persona/coreagent/cluster_persona_test.go` lists, except
`version-control`, which has no cluster source: its `SKILL.md` is written for a
profile, which reaches a narrower set of the broker's verbs than the platform
agent, and `cluster_persona_vcs_test.go` holds it to that set, and
`gke-stockout-investigator`, whose source is the platform agent's
`agentplugins/gke-stockout-investigator` plugin skill: the persona's copy only
diagnoses and reports. `cluster_persona_stockout_test.go` pins both its rules and clauses and
`pod-pending-scheduling`'s capacity hand-off, and
`tests/test_stockout_persona_skill_commands.py` and
`tests/test_pod_pending_persona_skill_commands.py` (alongside
`TestAShippedPersonasCommandsGetPastTheGatesOwnChecks`) check their fenced and
inline commands against `session_kubectl_flag_refusal`, `command_policy`, and
`task_confinement`. Every other file
is a byte-identical copy: the assets of the same path under
`agents/cluster/skills`, and the four scripts of
`agents/platform/scripts/stall_report.py`,
`agents/platform/scripts/workload_triage.py`,
`agents/platform/skills/gke-workload-security/scripts/audit_cluster.sh` and
`agents/platform/skills/version-control/scripts/vcs.py`. The same test checks
both. `vcs.py` imports its client from the `a2a-worker` image
(`a2a/Dockerfile.worker`), which also carries a git that holds no credential;
the profile namespace's NetworkPolicy bounds the worker's egress. `gke-workload-security` runs its script by the path
the rendering writes it to (`/var/lib/agent-persona/skills/...`, #10225); `gke-stall-detection` and
`workload-triage-scan` still run theirs by skill-relative paths (`scripts/...`) from the skill's directory (#10414). A skill names its `references/`
and `assets/` files, and another skill's, for `load_skill_resource` with the
skill's name, since a profile worker reads a relative path against its own
directory, not the skill's; `persona_file_refs_test.go` in
`a2a/lib/persona/coreagent` holds that.

What it holds:

- [`persona.yaml`](persona.yaml): the manifest, with the three parameters and
  the tools it grants (`read_file`, `shell`, `web_search` and `developer_knowledge`);
- [`instructions.md`](instructions.md): the instructions;
- [`mcp.yaml`](mcp.yaml): the `developer_knowledge` server on the broker's
  relay, limited to the two document reads a profile worker may use. The `gke`
  server is left out: the broker refuses it to profile workers, whose `kubectl`
  and `gcloud` reach the task's target instead;
- the skills:
  [`gke-load-bearing-change`](skills/gke-load-bearing-change/SKILL.md),
  [`gke-observability`](skills/gke-observability/SKILL.md),
  [`gke-reliability`](skills/gke-reliability/SKILL.md),
  [`gke-stall-detection`](skills/gke-stall-detection/SKILL.md),
  [`gke-stockout-investigator`](skills/gke-stockout-investigator/SKILL.md),
  [`gke-storage`](skills/gke-storage/SKILL.md),
  [`gke-workload-scaling`](skills/gke-workload-scaling/SKILL.md),
  [`gke-workload-security`](skills/gke-workload-security/SKILL.md),
  [`gke-workload-troubleshooting`](skills/gke-workload-troubleshooting/SKILL.md),
  [`pod-container-creating`](skills/pod-container-creating/SKILL.md),
  [`pod-crashloop-oom`](skills/pod-crashloop-oom/SKILL.md),
  [`pod-pending-scheduling`](skills/pod-pending-scheduling/SKILL.md),
  [`service-connectivity`](skills/service-connectivity/SKILL.md),
  [`version-control`](skills/version-control/SKILL.md) and
  [`workload-triage-scan`](skills/workload-triage-scan/SKILL.md).

The [triage persona](../../triage/persona/README.md) carries a byte-identical copy of
these skills and of `mcp.yaml`, with its own instructions:
`TestTheTriagePersonaIsTheClusterPersonasSkillsAndTools` in
`a2a/lib/persona/coreagent` fails until a change here is copied there too.

Check it from `a2a/`:

```sh
go run ./cmd/persona validate --in ../agents/cluster/persona
go run ./cmd/persona render --harness core-agent --in ../agents/cluster/persona --out "$(mktemp -d)" \
  --relay-url http://credential-proxy:8765/v1/mcp \
  --relay-command 'node /opt/mcp-remote/dist/proxy.js {url} --transport http-only'
```
