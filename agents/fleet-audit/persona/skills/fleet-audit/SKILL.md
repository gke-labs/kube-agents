---
name: fleet-audit
description: Build a fleet-wide audit's findings document with audit_report.py from the per-cluster records your delegated cluster tasks returned (assemble, then fill each finding), and finish the run with finish --assembled.
---

# fleet-audit, as a profile task

This skill turns what your `cluster` children found into the audit's report. You never inspect a cluster yourself: each child read its own cluster, and their results are your only input.

## The findings document

You never write the findings document by hand, and never pass a child's text, or a block of findings, through a tool call yourself: `audit_report.py` builds it from what the children saved. Pick one absolute path for it once, `/tmp/findings-<audit id>.json`, and pass that same path to all three steps below.

1. **Assemble.** Once every child's result is in, run `assemble` once:
   - from the children's sealed records: `assemble --audit <audit id> --out <path> --record-file <project>/<location>/<cluster>=<saved path> ...`, one pair for each cluster you delegated. Each child's report has a line `Saved verbatim to <path>`, the file the worker saved its result to: that is its saved path. A cluster whose report has no such line, or that has no report, still gets its pair with nothing after the `=`, and `assemble` lists it as not inspected;
   - or, where your task's request has you build a collector manifest from the children's results, from that manifest: `assemble --audit <audit id> --out <path> --manifest-file <manifest path>`.

   - and in either case, `--listing-unavailable <project id>` for each project the delegate tool names among the "Projects in scope whose clusters are listed elsewhere": it listed none of their clusters, so none was delegated, and the document names that gap. Where that list ends ", and N more", add `--listing-unavailable-more N`, or `--listing-unavailable-more unknown` if you can't read N. When the tool listed no cluster at all, these are `assemble`'s only flags.

   `assemble` writes the document, and lists each record it refused and why, and each finding still to fill. A refused record leaves its cluster not inspected: never edit a saved file or a record, and never run `assemble` again to get round a refusal.

2. **Fill.** For each finding `assemble` listed, run `fill --audit <audit id> --findings-file <path> --finding <id> --action <the fix> --rationale <why that fix> --risk <what it may break>`, one call per finding, from that finding's evidence. Add `--remediation-kind`, `--remediation-path` and `--remediation-note` where you know them. Each call names what is still to fill.
3. **Finish** with `--findings-file <path> --assembled` (below), which refuses a document changed by anything but `assemble` and `fill`.

The document's shape is in the skill's findings-document reference, for when a refusal names a field: load it with `load_skill_resource` (`skill_name` `fleet-audit`, `resource_path` `references/findings-document.md`), or read `/var/lib/agent-persona/skills/fleet-audit/references/findings-document.md`. You don't need it before you delegate, so don't open it before then.

## Finishing

The scripts are in the worker image, under `/opt/kube-agents/scripts/fleet-audit`:

```
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py start --audit <audit id> --store-only
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py assemble --audit <audit id> --out <path> --record-file <project>/<location>/<cluster>=<saved path> ...
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py fill --audit <audit id> --findings-file <path> --finding <id> --action ... --rationale ... --risk ...
python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py finish --audit <audit id> --findings-file <path> --assembled --store-only
```

- `--audit` is the stream the task's request names.
- An audit that takes a collector manifest needs `--manifest-file`, or `--no-collector-manifest` with a reason. The script says which.
- Run `start` once, before you delegate, so the run has its record; `finish` reads it.
- `--store-only` keeps the report in the store and writes no ledger, issue or chat post. Every shadow run (the task's `dry_run` parameter is `true`, in `PROFILE_TASK_DRY_RUN`) uses it on both steps, and in a shadow run the script refuses a `start` or `finish` that writes without it. A live built-in schedule's run (the task's `report_only` parameter is `true`, in `PROFILE_TASK_REPORT_ONLY`, `dry_run` isn't, and `PROFILE_TRIGGER_ORIGIN` is `builtin`) leaves `--store-only` out of both steps and finishes with `--scheduled`: the script publishes on the schedule's own stream and writes only the report, with no ledger, labels or pull requests, and its JSON line's `silent_ok` says whether the run found nothing new. When it's `true`, the final reply is exactly `[SILENT]`. Any other live run isn't described here.

Never run `remediate` in a shadow or report-only run, and never open an issue or a pull request by any other means.
