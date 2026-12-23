# fleet-audit persona

The persona of the `fleet-audit` AgentProfile: the parent of the install's fleet-wide scheduled audits and of onboarding's first inventory. It reads no cluster itself. It delegates one `cluster` task per cluster, collects their results, and composes the audit's report with the `fleet-audit` skill's scripts. [`instructions.md`](instructions.md) is that procedure.

It's published as the `persona-fleet-audit` image (`a2a/Dockerfile.persona-fleet-audit`): this directory under `/files`, on the base image that `images.json` pins for the persona images, as `persona-cluster` and `persona-tse` are.

`skills_manifest.sha256` is this directory's content manifest, which the profile worker checks the image's files against at start ([Content manifest](../../../a2a/lib/persona/README.md#content-manifest)). After changing any file here, run `make persona-manifests` (or `make docs-generate`, which runs it) from the repository root; `a2a/cmd/persona`'s tests fail until the manifest matches.

## The skill

`skills/fleet-audit/` is the persona's own [`SKILL.md`](skills/fleet-audit/SKILL.md) and [`references/findings-document.md`](skills/fleet-audit/references/findings-document.md), a copy of the platform skill's with its one path and three links to references the persona doesn't carry rewritten. It also carries [`references/onboarding-audit.md`](skills/fleet-audit/references/onboarding-audit.md), a verbatim copy of the onboarding audit's SOP (`agents/platform/governance/onboarding_audit_sop.md`), which the onboarding canary's prompt points at for the ranking. `a2a/lib/persona/coreagent/fleet_audit_persona_test.go` holds both copies to their sources, the first with only those edits.

The report scripts aren't in the persona: `audit_report.py` alone is over the persona loader's 1 MiB file limit. The worker image copies them from their sources at build time into `/opt/kube-agents/scripts/fleet-audit` (`a2a/Dockerfile.worker`), flat, with the modules they import beside them, and the build fails if one no longer imports from there. The image also carries the compliance audit's collector (`collect.py` and its closure), for a fan-out child to run for its one cluster (`--project` with `--cluster`; the persona's instructions to do so come in a later PR), with the fleet-upgrade-verification readiness modules its webhook check imports at `/opt/kube-agents/fleet-upgrade-verification/scripts`. `tests/test_worker_fleet_audit_scripts.py` holds both copies to their sources.

## What a run needs that isn't here

- The profile's opt-in to delegation, which delegation from a profile task requires.
- A live finish other than a built-in schedule's report-only one (`report_only=true` on a run a built-in schedule started, #11071).
