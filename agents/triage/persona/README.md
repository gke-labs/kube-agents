# Triage persona

The triage agent written in the [persona format](../../../a2a/lib/persona/README.md): the triage of one alert on one GKE cluster, read-only on that cluster, which each task names through the `project`, `cluster` and `location` parameters. Its alerts will be the ones the install's watchers submit to the A2A gateway, once they submit them there: an event warning (the event watcher), an out-of-band change to a live object (the drift detector), or controllers that stopped making progress (the stall watch). It returns one report, as its final answer, in the format an `apply` reply acts on, and never opens a pull request.

It ships as its own image, `persona-triage` (`a2a/Dockerfile.persona-triage`, with this directory under `/files`). No AgentProfile in the chart runs it yet. The chart's `triage` AgentProfile, rendered behind `platformAgent.harness.tuning.triage.watcherSubmit`, runs `persona-cluster`.

What differs from the [cluster persona](../../cluster/persona/README.md):

- [`instructions.md`](instructions.md) holds the report formats, one per report kind (§8), between `<!-- triage-format: <kind> -->` markers that `bench/tests/test_triage_delivery_contract.py` reads. The formats are ported from the session store's triage, drift and stall card templates (`_triage_task_body`, `_drift_task_body` and `_stall_task_body` in `agents/platform/scripts/session_kv_server.py`), with the kanban delivery taken out: the report is the run's final answer. Until the Hermes triage path is removed both exist, and the contract test holds both to the same anchors and phrase lists.
- [`persona.yaml`](persona.yaml) declares three more parameters, each optional and enumerated in its description:
  - `report`: `event`, `drift` or `stall`, which format to write. No submitter sets it yet; the binary that will submit the run is to set it. Absent is `event`.
  - `open_pull_request`: `true` or `false`, for the event report: whether the install opens the pull request for the recommended fix without a reply. Nothing on the A2A path opens that pull request yet, so the persona treats every value, `true` included, as `false`: the report waits for an `apply` reply. The parameter is declared so the `true` wording can come back once something opens the pull request.
  - `gitops`: `registered` or `none`, read for the drift report: whether the install has a usable GitOps repository. Absent is `registered`.

  An absent or unlisted value is read as the default. For `report` and `open_pull_request` that is the conservative wording; for `gitops` it is `registered`, as on the session store's drift card, which drops the options only when the GitOps check answers that no repository is registered, and an option still waits for an `apply` reply. No parameter widens what the run may do.

- The instructions forbid publishing outright: a triage task never asks for a change.

The rest is the cluster persona's: the same tools (`read_file`, `shell`, `web_search` and `developer_knowledge`), the same [`mcp.yaml`](mcp.yaml), and the same skills, each a byte-identical copy of `agents/cluster/persona/skills`: [`gke-load-bearing-change`](skills/gke-load-bearing-change/SKILL.md), [`gke-observability`](skills/gke-observability/SKILL.md), [`gke-reliability`](skills/gke-reliability/SKILL.md), [`gke-stall-detection`](skills/gke-stall-detection/SKILL.md), [`gke-stockout-investigator`](skills/gke-stockout-investigator/SKILL.md), [`gke-storage`](skills/gke-storage/SKILL.md), [`gke-workload-scaling`](skills/gke-workload-scaling/SKILL.md), [`gke-workload-security`](skills/gke-workload-security/SKILL.md), [`gke-workload-troubleshooting`](skills/gke-workload-troubleshooting/SKILL.md), [`pod-container-creating`](skills/pod-container-creating/SKILL.md), [`pod-crashloop-oom`](skills/pod-crashloop-oom/SKILL.md), [`pod-pending-scheduling`](skills/pod-pending-scheduling/SKILL.md), [`service-connectivity`](skills/service-connectivity/SKILL.md), [`version-control`](skills/version-control/SKILL.md) and [`workload-triage-scan`](skills/workload-triage-scan/SKILL.md) (with [`references/reporting.md`](skills/workload-triage-scan/references/reporting.md)). The `version-control` skill reads the managed repository where a skill says to; the instructions forbid writing through it. `TestTheTriagePersonaIsTheClusterPersonasSkillsAndTools` in `a2a/lib/persona/coreagent` holds the copies, the tools and the parameters to it, so a change to a cluster skill is copied here in the same change.

The reports the formats produce, actionable and not, one set per report kind, are a fixture corpus beside this directory, [`../testdata/triage_reports.json`](../testdata/triage_reports.json). The Go gate (`lib.ActionableReport`, `a2a/lib/triagereports_test.go`), the Python gates (`incident_context._offers_options`, `kanban_notifier.actionable_report`) and the bench delivery-contract test read that one corpus.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

Check it from `a2a/`:

```sh
go run ./cmd/persona validate --in ../agents/triage/persona
```
