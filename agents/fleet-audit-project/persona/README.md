# fleet-audit-project persona

The persona of the `fleet-audit-project` AgentProfile (#6667): a built-in schedule's run of a per-project audit, the GCE compute and networking fabric audits. Its task's credential reaches one Google Cloud project, the task's `project`, read-only; it runs the audit's collector for that project, evaluates the audit's checks on the collector's manifest, and composes the report with the `fleet-audit-project` skill's scripts. [`instructions.md`](instructions.md) is that procedure. It never delegates: a project task runs no child (docs/designs/profile-reads-with-no-cluster.md row 10).

It's published as the `persona-fleet-audit-project` image (`a2a/Dockerfile.persona-fleet-audit-project`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as `persona-fleet-audit` is.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

## The skill

`skills/fleet-audit-project/` is the persona's own [`SKILL.md`](skills/fleet-audit-project/SKILL.md) and [`references/findings-document.md`](skills/fleet-audit-project/references/findings-document.md), a copy of the platform skill's with its one path and three links to references the persona doesn't carry rewritten. `a2a/lib/persona/coreagent/fleet_audit_project_persona_test.go` holds the copy to its source with only those edits.

The report scripts and the two audits' collectors aren't in the persona: they're in the worker image, in `/opt/kube-agents/scripts/fleet-audit` (`a2a/Dockerfile.worker`).

## What a run needs that isn't here

- The audit to run, its collector and its scope flags: each built-in schedule row that runs this persona names them in its request (#10241's `gce-compute-fleet-audit-canary`; #10242's comes later). The checks each run evaluates are the ones its collector's manifest lists.
- A live finish.
