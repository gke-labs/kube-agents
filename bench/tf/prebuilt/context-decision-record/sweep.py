# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Run one scheduled run of the repository watcher and read its scan state.

Runs in the agent container: plant.py streams it in through `kubectl exec`.
The watcher is the Platform Agent's `no_agent` cron job that runs
`github_scan_gate.py`; its `repo_memory` sweep sends the curator one index
request for each registered repository whose revision is new. Three commands:

  check <home> <job>           refuse a job that is not on the roster, is
                               disabled, or is paused: the sweep does not run
                               on such an install, and nothing here changes
                               that
  run <home> <python> <job> <idle seconds> <run seconds>
                               wait until no run of <job> is claimed or
                               running, mark <job> due with Hermes' own
                               `cron.jobs.trigger_job`, and wait until a run
                               claimed after the mark has finished
  state <home>                 print the watcher's scan state as JSON (`{}`
                               when the file is not there)

The run is a real scheduled run, as in prebuilt/audit-chat-report/arm.py: the
profile's cron tick claims the mark, under the job's own lock, so no second
run of the watcher goes beside it. Runs are read from the profile's
`cron/executions.db`. A finished run is not the event that plant.py waits
for: it reads the scan state after each run, where the sweep records the
revision that it sent an index request for.
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

PROFILE = "platform"
PROFILE_HOME = ("profiles", PROFILE)
ROSTER = ("cron", "jobs.json")
EXECUTIONS = ("cron", "executions.db")
# github_scan_gate.py: REPO_SCAN_STATE_REL, below the agent home.
SCAN_STATE = ("memory", "repo_scan_state.json")
NO_SCAN_STATE = "{}"
ACTIVE = ("claimed", "running")
SKIPPED = "skipped"
PAUSED_STATE = "paused"
# The roster's fields this script reads on a job, beside its id.
JOB_ENABLED = "enabled"
JOB_STATE = "state"
JOB_PAUSED_AT = "paused_at"
SQLITE_BUSY_TIMEOUT_S = 10
TRIGGER_SCRIPT = "import sys\nfrom cron.jobs import trigger_job\nsys.exit(0 if trigger_job(sys.argv[1]) else 3)\n"
TRIGGER_TIMEOUT_S = 60
POLL_S = 5


def _job(home, job_id):
    with open(os.path.join(home, *PROFILE_HOME, *ROSTER), encoding="utf-8") as handle:
        store = json.load(handle)
    jobs = store.get("jobs") if isinstance(store, dict) else store
    for job in jobs or []:
        if isinstance(job, dict) and job.get("id") == job_id:
            return job
    raise SystemExit(f"{job_id} is not in the Platform Agent's cron roster")


def _executions(home, job_id):
    """The job's runs as dicts, newest claim first."""
    path = os.path.join(home, *PROFILE_HOME, *EXECUTIONS)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=SQLITE_BUSY_TIMEOUT_S)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT status, claimed_at, started_at, finished_at FROM executions "
            "WHERE job_id = ? ORDER BY claimed_at DESC",
            (job_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def check(home, job_id):
    job = _job(home, job_id)
    # `trigger_job` re-enables a job as it marks it. A job that the install
    # switched off or paused stays as it is: this stack does not start a
    # sweep that the install does not run.
    if job.get(JOB_ENABLED) is False or job.get(JOB_STATE) == PAUSED_STATE or job.get(JOB_PAUSED_AT):
        raise SystemExit(f"the {job_id} job is disabled or paused on this install, so its sweep does not run")


def run(home, python, job_id, idle_seconds, run_seconds):
    check(home, job_id)
    deadline = time.monotonic() + float(idle_seconds)
    while any(row["status"] in ACTIVE for row in _executions(home, job_id)):
        if time.monotonic() > deadline:
            raise SystemExit(f"a {job_id} run is still claimed or running after {idle_seconds}s")
        time.sleep(POLL_S)
    fired = datetime.now(timezone.utc)
    env = {**os.environ, "HERMES_HOME": os.path.join(home, *PROFILE_HOME)}
    done = subprocess.run(
        [python, "-c", TRIGGER_SCRIPT, job_id],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TRIGGER_TIMEOUT_S, check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"trigger_job({job_id}) failed: {(done.stderr or done.stdout).strip()}")
    print(f"marked {job_id} due at {fired.isoformat()}")
    deadline = time.monotonic() + float(run_seconds)
    while True:
        # An occurrence the scheduler dropped is not a run: a `skipped` row,
        # or a row closed without ever starting.
        ours = [
            row for row in _executions(home, job_id)
            if row["status"] != SKIPPED and row["started_at"]
            and row["claimed_at"] and datetime.fromisoformat(row["claimed_at"]) > fired
        ]
        if ours and ours[-1]["finished_at"]:
            print(f"{job_id} finished at {ours[-1]['finished_at']}: {ours[-1]['status']}")
            return
        if time.monotonic() > deadline:
            raise SystemExit(f"{job_id} did not finish a run within {run_seconds}s of {fired.isoformat()}")
        time.sleep(POLL_S)


def state(home):
    try:
        with open(os.path.join(home, *SCAN_STATE), encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        text = NO_SCAN_STATE
    sys.stdout.write(text)


def main():
    command, home = sys.argv[1], sys.argv[2]
    if command == "check":
        check(home, sys.argv[3])
    elif command == "run":
        run(home, sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6])
    elif command == "state":
        state(home)
    else:
        raise SystemExit(f"unknown command {command!r}")


if __name__ == "__main__":
    main()
