---
name: fleet-audit
description: Compose a fleet-wide audit's findings document from the per-cluster results your delegated cluster tasks returned, and finish the run with audit_report.py.
---

# fleet-audit, as a profile task

This skill turns what your `cluster` children found into the audit's report. You never inspect a cluster yourself: each child read its own cluster, and their results are your only input.

## The findings document

Write `findings.json` exactly as [`references/findings-document.md`](references/findings-document.md) describes. Each finding names the cluster it came from, as the child that found it named it. A cluster no child covered is a gap, not a clean cluster: list it as not inspected, with the reason. A run with no cluster in scope (the delegate tool listed none) still finishes, with that gap and no findings.

## Finishing

The scripts are in the worker image, under `/opt/kube-agents/scripts/fleet-audit`:

```
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py start --audit <audit id> --store-only
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py finish --audit <audit id> --findings-file findings.json --store-only
```

- `--audit` is the stream the task's request names.
- An audit that takes a collector manifest needs `--manifest-file`, or `--no-collector-manifest` with a reason. The script says which.
- Run `start` once, before you delegate, so the run has its record; `finish` reads it.
- `--store-only` keeps the report in the store and writes no ledger, issue or chat post. Every shadow run (the task's `dry_run` parameter is `true`, in `PROFILE_TASK_DRY_RUN`) uses it on both steps, and in a shadow run the script refuses a `start` or `finish` that writes without it. A live run's finish is the scheduled job's own, and isn't described here yet.

Never run `remediate` in a shadow run, and never open an issue or a pull request by any other means.
