---
name: fleet-audit
description: Compose a fleet-wide audit's findings document from the per-cluster results your delegated cluster tasks returned, and finish the run with audit_report.py.
---

# fleet-audit, as a profile task

This skill turns what your `cluster` children found into the audit's report. You never inspect a cluster yourself: each child read its own cluster, and their results are your only input.

## The findings document

Write `findings.json` exactly as the skill's findings-document reference describes, once every child's result is in: delegating needs nothing in it, so don't open it before you delegate. It isn't in your working directory: load it with `load_skill_resource` (`skill_name` `fleet-audit`, `resource_path` `references/findings-document.md`), or read `/var/lib/agent-persona/skills/fleet-audit/references/findings-document.md`. Each finding names the cluster it came from, as the child that found it named it. A cluster no child covered is a gap, not a clean cluster: list it as not inspected, with the reason.

Write the document in pieces, and keep every shell command under about 12,000 characters. A command's text reaches the worker only when the call is complete, and a call that large is cut before then: the run stores nothing and fails. So never put the whole document, a cluster's whole `scope` entry with its `checks_run`, or a block of findings in one command (a heredoc, a `python3 -c`, an `echo`), and write no report text in your reply. Do it one of two ways:

- When your task's request has you compose the document from a manifest a collector wrote, a short Python script that reads the manifest and writes `findings.json`.
- Otherwise, as when your children reported in prose (the compliance audit's do), build it up from what they reported. One short command writes the skeleton: an empty `scope.clusters` list and an empty `findings` list. Then one short command per cluster adds its `scope` entry (split its `checks_run` over more commands if it is long), then one short command per finding adds that finding. Each command loads `findings.json`, adds its part and writes it back.

## Finishing

The scripts are in the worker image, under `/opt/kube-agents/scripts/fleet-audit`:

```
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py start --audit <audit id> --store-only
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py finish --audit <audit id> --findings-file findings.json --store-only
```

- `--audit` is the stream the task's request names.
- An audit that takes a collector manifest needs `--manifest-file`, or `--no-collector-manifest` with a reason. The script says which.
- Run `start` once, before you delegate, so the run has its record; `finish` reads it.
- Run `finish` before you reply. Your reply stores nothing: a run that answers with the report instead of writing `findings.json` and running `finish` ends with no report, however complete the reply.
- `--store-only` keeps the report in the store and writes no ledger, issue or chat post. Every shadow run (the task's `dry_run` parameter is `true`, in `PROFILE_TASK_DRY_RUN`) uses it on both steps, and in a shadow run the script refuses a `start` or `finish` that writes without it. A live run's finish is the scheduled job's own, and isn't described here yet.

Never run `remediate` in a shadow run, and never open an issue or a pull request by any other means.
