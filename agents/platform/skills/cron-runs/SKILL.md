---
name: cron-runs
description: Answer what a past scheduled (cron) job run did — whether it posted anything, what it said, whether it reached chat, when a job last ran and how it ended — from the document the scheduler saved for that run, through get_cron_runs. Never from a script's own log, never by re-running the job, never from a fresh look at the clusters.
---

# cron-runs — What a Scheduled Run Did

Every run of a job on your roster saves one document: what it printed, or that it printed nothing.
This skill answers questions off those documents. It re-runs nothing and looks at no cluster.

## Query it; do not look for the file

Call `get_cron_runs(job_id, on=…)`. It is the only route: the documents are on the agent pod, and
your shell runs in the sandbox pod, which does not carry them. A script's own log (`logs/<job>.log`,
or its copy in Cloud Logging) records failures only, never what a run posted, so silence there
says nothing about the run. `cronjob(action='list')` gives the job ids.

`on` takes the run time in the stamp's own form, as much of it as you know: `2026-11-24`,
`2026-11-24_08`, `2026-11-24_08-31`. Empty is the newest run. The result's `run` is the newest
match:

| `run.kind` | What the run did                                                                                          |
| ---------- | --------------------------------------------------------------------------------------------------------- |
| `printed`  | it printed `run.text`, which is what it posted where it delivers                                          |
| `silent`   | it printed nothing on purpose, so nothing was posted; the only grounds for saying a run "printed nothing" |

`delivery` is the scheduler's log lines about that run: `delivered to chat:<target>`, a skip, a
failure. `unknown` means no line was found: say what the run printed and that its delivery could
not be confirmed. Whether a run completed or failed is the execution ledger's word
(`cronjob(action='runs')`): a failed run may save no document, so `run: null` with a failed
execution is a failure, not silence. `job.last_status` and `job.last_delivery_error` are the newest
run's only.

## Answering

Lead with the answer in one bold line: what the run posted (its headline), or that it posted
nothing. Then the names it listed, and where it went. Give the run's time, not a file path, and
quote the run's own words for what it said rather than summarising them into something it didn't
say. When `run` is null, say no run was saved for that time and name the nearest stamps in
`recent` or `runs`.

Red lines: never answer from `logs/<job>.log` or a Cloud Logging copy of it; never look for the
job's script to guess its output; never re-run the job (`hermes cron run`, `cronjob(action='run')`,
the script by hand) to find out what an earlier run did.
