---
name: fleet-audit-project
description: Run one project's audit collector, evaluate the audit's checks on its manifest, compose the findings document, and finish the run with audit_report.py.
---

# fleet-audit-project, as a profile task

This skill turns one project's collector manifest into the audit's report. Your credential reaches that project alone, read-only.

## The findings document

Write `findings.json` exactly as the skill's findings-document reference describes, from the collector manifest alone. It isn't in your working directory: load it with `load_skill_resource` (`skill_name` `fleet-audit-project`, `resource_path` `references/findings-document.md`), or read `/var/lib/agent-persona/skills/fleet-audit-project/references/findings-document.md`. This audit's scope entries are projects, as `project/<id>`, not clusters. A check the manifest has no data for is not checked, with the reason: never a clean result.

## Finishing

The scripts and collectors are in the worker image, under `/opt/kube-agents/scripts/fleet-audit`:

```
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py start --audit <audit id> --store-only
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py finish --audit <audit id> --findings-file findings.json --manifest-file <manifest> --store-only
```

- `--audit` is the stream the task's request names.
- Run `start` once, before the collector, so the run has its record; `finish` reads it.
- `--store-only` keeps the report in the store and writes no ledger, issue or chat post. Every shadow run (the task's `dry_run` parameter is `true`, in `PROFILE_TASK_DRY_RUN`) uses it on both steps, and in a shadow run the script refuses a `start` or `finish` that writes without it. A live run's finish is the scheduled job's own, and isn't described here yet.

Never run `remediate` in a shadow run, and never open an issue or a pull request by any other means.
