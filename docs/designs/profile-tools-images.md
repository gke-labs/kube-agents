# Tools images for profile work

A proposal for decision. This is the design for #9813, a part of the epic #6526. It says which
tools images the work of the platform agent needs when that work runs on profiles. It also
answers open question 3 of the inventory. Each row of [Decisions](#decisions) except row 9 has a
pick. A row that needs an answer names who gives it.

Related designs: [`spec-profiles-dispatch.md`](spec-profiles-dispatch.md) and
[`spec-subagent-profiles.md`](spec-subagent-profiles.md) (the `tools` field of an AgentProfile),
[`platform-as-profile-inventory.md`](platform-as-profile-inventory.md) (the rows "gcp-terraform"
and "gitops-helm-chart", group (f) and open question 3),
[`scheduling-on-profiles.md`](scheduling-on-profiles.md) (the helper scripts on the helpers
profile) and [`profile-broker-surface.md`](profile-broker-surface.md) (no role runs `helm`,
`tofu` or `leeway` through the broker).

## What exists today

The `tools` field is in the AgentProfile API, and it takes at most 16 images. The operator
mounts the payload of each image read-only at `/opt/tools/<name>` and puts its `bin/` directory
on `PATH`. A tools image holds no credentials (`k8s-operator/api/v1alpha1/agentprofile_types.go`).
No tools image for a profile is built (`k8s-operator/internal/profilepod/profilepod.go`: "No
tools image ships yet to measure"). The chart has no `tools` key for a shipped profile:
`charts/kube-agents/values.schema.json` has no such key, and
`charts/kube-agents/templates/profiles.yaml` renders no `tools` field. The image `a2a-tools`
(`a2a/Dockerfile.tools`) holds the MCP server and the memory curator. It is not a tools image of
a profile.

A worker pod reaches DNS, the bus, LiteLLM and the credential broker. It reaches `kube-proxy`
when the operator routes its `kubectl` there
(`k8s-operator/internal/controller/agentprofile_namespace.go`). It reaches no registry and no
chart repository. The exec route of the broker runs `gcloud` and `kubectl` only
(`agents/platform/scripts/credential_proxy.py`, `EXEC_ROUTE_EXECUTABLES`). A binary of a tools
image thus runs with the network and the credentials of the worker. It gets no route of its own.

The four tools of open question 3 are in these images today:

| Image                                           | `helm`                             | `tofu` | `leeway`                           | `jq` |
| ----------------------------------------------- | ---------------------------------- | ------ | ---------------------------------- | ---- |
| The shell sandbox (`deploy/sandbox/Dockerfile`) | yes                                | yes    | yes                                | yes  |
| The platform agent (`deploy/docker/Dockerfile`) | no: the build fails if it is there | no     | no: the build fails if it is there | yes  |
| The profile worker (`a2a/Dockerfile.worker`)    | no                                 | no     | no                                 | yes  |

This is what runs each tool today:

| Tool     | What runs it                                                                                                                                          | The command                                                                                       | What the command needs                                            |
| -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| `helm`   | No skill. `gitops-helm-chart` says "Never runs helm", and `test_helm_is_ungoverned_so_no_skill_tells_the_model_to_run_it` holds that                  | None                                                                                              | Nothing                                                           |
| `helm`   | Four governance procedures: `ai_security_audit_sop.md`, `compliance_audit_sop.md`, `obtainability_audit_sop.md` and `fleet_wide_cost_analysis_sop.md` | `helm show values <chart> --repo <repo> --version <version>`, to confirm that a values key exists | A read of a chart repository on the network                       |
| `helm`   | The helm renderer of the risk classifier (`agents/platform/scripts/helm_renderer_server.py`). It is a server, not a skill                             | `helm template` on a chart archive that the classifier sends                                      | No network. The classifier calls it only if a renderer URL is set |
| `tofu`   | The skills `gcp-terraform` and `gke-alert-configuration`. `submit-suggestion` names the check of `gcp-terraform`                                      | `tofu fmt`, with and without `-check -diff`. The skill text permits no other `tofu` command       | No network, no credential, no state                               |
| `leeway` | The scheduled script `leeway-watch`, and the two `topology-drift` skills (platform: several clusters in one run; cluster: one cluster)                | `leeway report`, a read                                                                           | The `kubectl` of its pod. `leeway` holds no credential of its own |
| `jq`     | Skills that filter JSON output                                                                                                                        | Filters                                                                                           | Nothing                                                           |

## Decisions

A product call asks one question: is this tool needed at the removal of the Hermes platform
agent? The owner of the epic answers a product call. The security approver answers a security
row. A row of another owner names that owner. The last column says if the removal needs the
build of the row. A row with the word NEW is a piece that #9813 does not name.

The assignee of #9813 decided the three product calls on 2026-12-17: rows 2, 3b and 5, each as
its row says.

The security approver answered row 3a on 2026-12-18, in
[a comment on #6526](https://github.com/gke-labs/kube-agents/issues/6526#issuecomment-7848149689):
"yes, pinned by digest, with only `tofu` in its `bin/`, and no egress, credential or route." Each
term is a part of row 3a: the image is pinned by digest, its `bin/` holds only `tofu`, and it
gets no egress, no credential and no broker route.

The security approver answered row 8 to the assignee of #9813 on 2026-12-18: yes, for the rule
as the row has it.

| #   | Item                                                       | The decision, and the pick                                                                                                                                                                                                                                                                                      | Who answers                                                | The removal needs the build                                  |
| --- | ---------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | ------------------------------------------------------------ |
| 1   | `helm` for the skill `gitops-helm-chart`                   | No tools image and no egress to a chart repository. The skill never runs `helm`                                                                                                                                                                                                                                 | Nobody: a fact of the code                                 | No build                                                     |
| 2   | NEW: `helm show values` in the four governance procedures  | No tools image, and no home on a profile at the removal: a worker has no route to a chart repository. On a profile, the procedure uses the declared values and says that it did not read the defaults of the chart. A later read of a chart repository is a relay entry of the broker, with a design of its own | A product call. Decided: not needed at the removal         | No. When the procedures move, see build line B4              |
| 3a  | `tofu` for the two Terraform skills: the image             | One tools image `tofu`, on the profile that takes the two skills. It holds the OpenTofu binary of the version that the shell sandbox image pins. It gets no egress, no credential and no broker route, so `tofu init` and `tofu plan` reach nothing. The skill text permits `tofu fmt` only                     | The security approver. Decided: yes, with the terms above  | See row 3b                                                   |
| 3b  | `tofu` for the two Terraform skills: the time of the build | After the removal. Until the image exists, the two skills on a profile do not run the check and say so (build line B3)                                                                                                                                                                                          | A product call. Decided: not needed at the removal         | No                                                           |
| 4   | `leeway` for the leeway watch                              | The `leeway` tools image of the leeway-watch work (#5622, #8310), on the `helpers-cluster` profile. There the `leeway` reads of the watch run as one task for each cluster. This design adds no second image for `leeway`                                                                                       | The owner of #5622: that work owns the image               | Yes: the watch leaves the Hermes cron. The build is of #5622 |
| 5   | `leeway` for the two `topology-drift` skills               | Not at the removal. The skill for one cluster can use the image of row 4 later. The platform skill reads several clusters in one run, and a profile task has one target (blocker 4 of the inventory)                                                                                                            | A product call. Decided: not needed at the removal         | No                                                           |
| 6   | `jq`                                                       | No tools image: the worker image has `jq`                                                                                                                                                                                                                                                                       | Nobody: a fact of the code                                 | No build                                                     |
| 7   | Open question 3: does the shell sandbox have `leeway`?     | Yes. The shell sandbox image has `leeway`, `helm`, `tofu` and `jq`. The platform image has `jq` and none of the other three                                                                                                                                                                                     | Nobody: a fact of the code                                 | No build                                                     |
| 8   | The content of a tools image of the product                | The `bin/` directory of a tools image of the product holds only its own binary. A check of the image build holds it                                                                                                                                                                                             | The security approver. Decided on 2026-12-18: yes          | With the builds of rows 3a and 4                             |
| 9   | NEW: the helm renderer of the risk classifier              | Not decided here. It is a server with `helm template`, and no profile task runs it. The classifier calls it only if `KUBEAGENTS_HELM_RENDERER_URL` is set. A search of the tree found no chart file and no operator file that sets the variable                                                                 | Not decided here                                           | Not decided here                                             |
| 10  | The digest pin of a tools image                            | #10190 owns it. It applies when a shipped profile gets a tools image. By row 4, the first one is `helpers-cluster`                                                                                                                                                                                              | The owner of #10190                                        | No                                                           |

This design does not decide which profile takes the two Terraform skills and the chart skill.
They are GitOps-write skills of the Platform Agent, so they belong to the platform persona
(#6666).

## The build list

Each line names the line of [Done when](#done-when) that it closes. By rows 2, 3b and 5, this
design has no tools image to build in front of the removal. B1 is work of #5622. B3 and B4 are
changes of agent text, and they belong to the move of the skills and of the procedures.

- B1 (line 3): the `leeway` tools image and its publish, a `tools` key for a shipped profile in
  the chart (the schema and the template), and the mount on `helpers-cluster`. This is work of
  #5622.
- B2 (line 6): the `tofu` tools image with the terms of row 3a, its publish and its mount. By
  row 3b, it comes after the removal.
- B3 (line 4), with the move of the skill: the two Terraform skills move to a profile before B2.
  Their text then tells the task to say in its pull request that `tofu fmt` did not run. This is
  a change of agent text, so it starts from an eval case.
- B4 (line 5), with the move of the procedure: the four governance procedures move to a profile.
  The step with `helm show values` then says that the defaults of the chart were not read. This
  is a change of agent text, so it starts from an eval case.
- B5 (line 7): the check of row 8, in the build of each tools image of the product.

## What stays out

- `bq`.
- Each build of the list above. This design names the builds and files no issue for them.
- The `snapshot` verb that the inventory row "gitops-helm-chart" names (#6670).
- A relay entry of the broker for a read of a chart repository.
- A profile shape for the `topology-drift` skill that reads several clusters.
- A home for the helm renderer of the risk classifier (row 9).
- The entry `helm` in the list of evidence commands of the fleet audit (`INSPECTION_BINARIES`).

## Done when

For #9813:

1. Rows 3a and 8 of [Decisions](#decisions) have their answer, written into this design.
2. The inventory names this design in its rows "gcp-terraform" and "gitops-helm-chart", in group
   (f) and in open question 3.

For the builds of [the build list](#the-build-list):

3. The `helpers-cluster` profile mounts the `leeway` tools image. The `leeway` reads of the
   leeway watch run on it, with no Hermes cron job.
4. A task that changes Terraform on a profile with no `tofu` tools image says in its pull request
   that `tofu fmt` did not run. An eval case holds it.
5. A governance audit on a profile says, for a `helm` release, that it did not read the defaults
   of the chart. An eval case holds it.
6. If row 3a has a yes: a profile mounts the `tofu` tools image, and a task on it runs
   `tofu fmt`. The skill text then has no sentence of line 4.
7. The build of each tools image of the product fails if its `bin/` directory holds a file other
   than its own binary.

## Checked, and not checked

Checked in the code on `main` at `13dd4021b`, on 2026-12-17: the text of the `tools` field and
its limit of 16 (`k8s-operator/api/v1alpha1/agentprofile_types.go:84-93`); that no tools image
ships (`k8s-operator/internal/profilepod/profilepod.go:116-117`); that the chart schema has no
`tools` key and the profile template renders none; the header of `a2a/Dockerfile.tools`; the
egress rules of a worker pod (`k8s-operator/internal/controller/agentprofile_namespace.go:296-344`);
the programs of the exec route (`agents/platform/scripts/credential_proxy.py:3288-3293`,
`:14993`); the lines of `deploy/sandbox/Dockerfile` that install `jq`, `helm`, `leeway` and
OpenTofu (`:107`, `:520`, `:606`, `:624`) and its comments on `helm` and `tofu` (`:514-515`,
`:611`); `jq` in the platform image (`deploy/docker/Dockerfile:800`), its build guard
(`:3648-3653`) and that the file has no line with `tofu`; `jq` in the worker image
(`a2a/Dockerfile.worker:148`); "Never runs helm"
(`agents/platform/skills/gitops-helm-chart/SKILL.md:10`) and its test
(`agents/platform/scripts/test_command_policy.py:3334`); the `helm show values` step of the four
procedures (`agents/platform/governance/ai_security_audit_sop.md:237`,
`compliance_audit_sop.md:492`, `obtainability_audit_sop.md:647`,
`fleet_wide_cost_analysis_sop.md:330`); the head and the start code of
`agents/platform/scripts/helm_renderer_server.py`, and a search of the tree for its name and its
URL variable; the two `tofu fmt` commands and the rule
(`agents/platform/skills/gcp-terraform/SKILL.md:204-205`, `:244`), their tests
(`test_command_policy.py:3268-3288`) and the same check in
`agents/platform/skills/gke-alert-configuration/SKILL.md:564-565`; the files under `agents/` that
name `leeway`; the chart comments on `helpers` and `helpersCluster`
(`charts/kube-agents/values.yaml:3026-3028`, `:3043-3057`); the line of the helper scripts in
`scheduling-on-profiles.md`; that tools images have no digest pin (`scripts/release/common.sh:140`).

Not checked:

- No command ran. Each fact above is a read of the code.
- If `helm show values` reaches a chart repository from the shell sandbox today. The skill
  `gitops-helm-chart` says that the shell sandbox has no route to a chart repository
  (`SKILL.md:22-24`).
- If the shell mode of `leeway` works with the `kubectl` of a profile worker.
- Which chart files the work on the `leeway` image changes.
- The size of the OpenTofu binary against the 512Mi limit of a tools image payload.
