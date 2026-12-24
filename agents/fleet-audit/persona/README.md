# fleet-audit persona

The persona of the `fleet-audit` AgentProfile: the parent of the install's fleet-wide scheduled audits and of onboarding's first inventory. It reads no cluster itself. It delegates one `cluster` task per cluster, collects their results, and composes the audit's report with the `fleet-audit` skill's scripts. [`instructions.md`](instructions.md) is that procedure.

It's published as the `persona-fleet-audit` image (`a2a/Dockerfile.persona-fleet-audit`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as `persona-cluster` and `persona-tse` are.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

## The skill

`skills/fleet-audit/` is the persona's own [`SKILL.md`](skills/fleet-audit/SKILL.md) and [`references/findings-document.md`](skills/fleet-audit/references/findings-document.md), a copy of the platform skill's with its one path and three links to references the persona doesn't carry rewritten. It also carries [`references/onboarding-audit.md`](skills/fleet-audit/references/onboarding-audit.md), a verbatim copy of the onboarding audit's SOP (`agents/platform/governance/onboarding_audit_sop.md`), which the onboarding canary's prompt points at for the ranking. `a2a/lib/persona/coreagent/fleet_audit_persona_test.go` holds both copies to their sources, the first with only those edits.

The report scripts aren't in the persona: `audit_report.py` alone is over the persona loader's 1 MiB file limit. The worker image copies them from their sources at build time into `/opt/kube-agents/scripts/fleet-audit` (`a2a/Dockerfile.worker`), flat, with the modules they import beside them, and the build fails if one no longer imports from there. The image also carries the collectors a split run uses, each with a child mode that reads one cluster and a parent mode that reads none:

- the compliance audit's `collect.py`, which a fan-out child runs for its one cluster (`--project` with `--cluster`), with the fleet-upgrade-verification readiness modules its webhook check imports at `/opt/kube-agents/fleet-upgrade-verification/scripts`;
- the drift audit's `fleet_drift.py`: each child prints its cluster's record (`--cluster-record`), and the parent votes over them (`--vote-records`);
- the upgrade retrospective's `upgrade_retrospective.py`: the parent hands out slices (`--slices`), each child reviews its cluster (`--cluster-review`), and the parent merges the reviews (`--merge-reviews`);
- the waste audit's `fleet_waste.py`, below.

`tests/test_worker_fleet_audit_scripts.py` holds the copies to their sources. A child's record reaches the parent as its command printed it: the worker returns the record line from an allowlisted command's own stdout (`verbatim-results.json`), and the parent's worker saves each child's result to a file and names it in the delivery as `Saved verbatim to <path>`. A parent passes that path to its collector and never copies the record itself.

### The waste audit in split mode

Each child runs, for its one cluster:

```bash
python3 /opt/kube-agents/scripts/fleet-audit/fleet_waste.py --cluster-record --project <project> --location <location> --cluster <cluster> --scope-projects <project> [--project-reads]
```

Exactly one child per project takes `--project-reads`, which adds the project's disk, address, load-balancer and registry reads, their traffic, and the recommender at that cluster's location. When two or more of a project's children carry them, none is used. The parent merges the saved results, reading nothing, into the manifest path under `/scratch` that the row's prompt names, and runs `audit_report.py precheck` and `finish` on it as on the sweep's:

```bash
python3 /opt/kube-agents/scripts/fleet-audit/fleet_waste.py --merge-records <project>/<location>/<cluster>=<saved result path> ... [--scope-projects <projects> --scope-unread <project>=<outcome>,...] > /scratch/<the manifest path the prompt names>
```

The parent passes `--scope-projects` and `--scope-unread` (`project=outcome` entries) when its task has them; on a profile task, or an install that declares a scope, a merge given neither refuses, as the sweep does, rather than read as the whole of the scope. A declared project with no record then gets its `project/<id>` entry with its project checks unevaluated, and an unread one gets the sweep's `project/UNENUMERATED_PROJECTS` row. With no declared scope, that row says the merge read only the projects its records name.

Split mode withholds what it can't judge from the clusters it was handed, which may not be all of a project's. A child lists only its own cluster, and the parent's list may be short:

- `idle-address` and `orphan-lb` are always unevaluated, because they clear an address or a forwarding rule against every cluster's Services.
- `unattached-disk` runs without the dead-cluster floor and node boot-disk judgments, and skips every disk a PersistentVolumeClaim created, even one labelled for a cluster the run read, because a cluster the run was not handed, or one of that name in another location, may still bind it, until the run has the project's whole cluster list. The entry's limitations say so.
- `registry-no-cleanup` runs as in the sweep.
- No candidate carries a repository declaration: a child has no GitOps workspace, so `--merge-records` refuses `--workspace`.
- A recommender query outside the project child's location is a note on the project's entry, not a corroboration.

Because two checks are always unevaluated, `precheck` never closes a split run early.

A record over 60 KiB drops its project reads first; that project's checks are then unevaluated for size. A cluster entry still too large becomes `record too large`, and the merge reports that cluster as a gap.

## What a run needs that isn't here

- The profile's opt-in to delegation, which delegation from a profile task requires.
- A live finish other than a built-in schedule's report-only one (`report_only=true` on a run a built-in schedule started, #11071).
