---
name: cron-runs
description: Answer what a past scheduled (cron) job run did — whether it posted anything, what it said, whether it reached chat, when a job last ran and how it ended — from the document the scheduler saved for that run, through get_cron_runs. Never from a script's own log, never by re-running the job, never from a fresh look at the clusters.
---

# cron-runs — What a Scheduled Run Did

The scheduler saves a document for each run of a job on your roster. This skill answers questions
off those documents. It re-runs nothing and looks at no cluster.

## Query it; do not look for the file

Call `get_cron_runs(job_id, on=…)`. It is the only route: the documents are on the agent pod, and
your shell runs in the sandbox pod, which does not carry them. A script's own log (`logs/<job>.log`,
or its copy in Cloud Logging) is not a record of what a run posted, so finding nothing there says
nothing about the run. `cronjob(action='list')` gives the job ids.

`on` takes the run time in the stamp's own form, as much of it as you know: `2026-11-24`,
`2026-11-24_08`, `2026-11-24_08-31`. Empty is the newest run. The result's `run` is the newest
match:

| `run.kind`    | What the run did                                                                                          |
| ------------- | --------------------------------------------------------------------------------------------------------- |
| `printed`     | it printed `run.text`                                                                                     |
| `silent`      | it printed nothing on purpose, so nothing was posted; the only grounds for saying a run "printed nothing" |
| `failed`      | it did not finish; `run.status` says why (`refused`: refused before it started), `run.text` what followed |
| `no_response` | an agent run that answered nothing, so nothing was delivered                                              |

`run.source` says what `text` is. `script_output` is what a no_agent script printed, which is
what the scheduler posted. `final_message` is an agent run's last message, which is not always
what was posted: a job whose `job.skills` include `fleet-audit` posts its audit report instead, so
for what such a run posted, use the `fleet-audit-reports` skill. `run.truncated` means `text` was
cut; say so.

`delivery` is the scheduler's log lines about that run, from the one saving its document on: a
delivery, a skip, a failure. `unknown` means that line was not found. Whether a run completed or
failed is the execution ledger's word (`cronjob(action='runs')`): a run that failed before it saved
anything has no document, so `run: null` beside a failed execution is a failure, not silence.
`job.last_status` and `job.last_delivery_error` describe the newest run only.

## Answering

Lead with the answer in one bold line: what the run posted (its headline), or that it posted
nothing. Then the names it listed, quoting the run's own words rather than summarising them into
something it didn't say. Say where it went in the user's terms (the channel's name, or "the home
channel"); never quote a `delivery` line, a file path or a `platform:target` string. When delivery
is `unknown`, say what the run printed and that its delivery couldn't be confirmed.

Give times as times, in the scheduler's time zone, such as 08:31 on 24 November, never as a stamp. When `run` is null, say no
run was saved for that time and name the nearest run times from `recent` or `runs`. A `failed` run
is one plain line: that it failed and, in plain words, why (`run.status`, `job.last_error`).

Red lines: never answer from `logs/<job>.log` or a Cloud Logging copy of it; never look for the
job's script to guess its output; never re-run the job (`hermes cron run`, `cronjob(action='run')`,
the script by hand) to find out what an earlier run did.
