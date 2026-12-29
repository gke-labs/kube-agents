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

"""Checks for helper runs (the stall watch, #11016; the weekday recap, #11132): what a fired run stored on its own stream.

The stall watch runs as a script task on the helpers profile (#5622). It keeps
its ledger in its run record on the schedule's own stream in the report store
(``helper_state``): each run saves a state record ``state-<task>`` (the
ledger) and publishes a ring entry and ``latest`` whose body holds the run's
chat lines (``lines``), its outcome and, on a canary, ``shadow: true``. The
broker stamps the ring entry's writer sidecar ``builtin-schedule:<stream>:<task>``.
A canary row (``stall-watch-canary``, ``dry_run=true``) runs the same sweep on
its own stream and raises nothing: for a stalled namespace it would alert, its
lines say ``dry run: would raise an alert for <cluster> / `<namespace>`: ...``
and its ledger holds no episode for it.

Two checks read that, for the run the ``builtin-schedule-run-now`` stack fired
and recorded as ``task_id`` in its state file:

``stall_watch_canary_run``
    The canary's fired run stored its record on the canary stream: a good,
    shadow ring entry from that task whose lines hold exactly one would-raise
    line for the planted namespace (the namespace was read, and the run would
    alert for it once), a state record of its own, no episode for the
    namespace in it (nothing raised), and no ring entry from that task on the
    live stream.
``stall_watch_episode_raised``
    The live row's fired run raised the alert: its state record holds an
    episode for the planted namespace with the alert's session. With a second
    fire's state file, the second run's state record holds the same episode
    with the same session: one alert, not two.

A third check reads the weekday recap's script run (#11132), which keeps no
state record: ``eod_report_generator.py`` on the helpers profile prints its
recap, then publishes a ring entry and ``latest`` on its schedule's stream
whose body holds the recap's ``lines``, its outcome (``failed``, stage
``read``, when the broker's events read failed and the recap is its
read-failure card) and, on a dry run, ``shadow: true``:

``eod_recap_run``
    The fired run stored a good ring entry on its stream, ``shadow`` as the
    row's kind calls for, with no read-failure line, whose held-back list
    (``🔕 Informational Events Held Back from Chat``) names each planted
    workload; for a canary, no ring entry from that task on the live stream.

A state file the stack marked ``absent`` (``absent_schedule_fails_the_case``:
the install has no such schedule yet) fails each check: the row under test
is not there, which is the case's red before the row ships.

The read runs in the gateway's agent container, where the report-store
listener's tree (``verifiers.REPORT_STORE_ROOT``) is mounted, under the
install's own store key decided as the broker decides it (the shadow checks'
rule). Lines and the episode's session, card and folded mark are read; no
object rows, no failure detail. The recap check keeps only the held-back
entries that name a planted workload.

Its own module, registered through the ``devops_bench.verifiers`` entry-point
group as ``shadow_run`` is.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Callable, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field, field_validator, model_validator

from kube_agents_bench import oobe, verifiers
from kube_agents_bench.verifiers import _OnboardingPollVerifier, read_state_file
from kube_agents_bench.worker_trajectory import FALLBACK_PYTHON, HERMES_PYTHON

# The install's report_status and gitops_workspace, from the image's
# root-owned copies, as the shadow checks import them (shadow_run.READER_HELPERS_DIR
# and INSTALL_SCRIPTS_DIR).
READER_HELPERS_DIR = "/opt/platform-template/skills/fleet-audit/scripts"
INSTALL_SCRIPTS_DIR = "/opt/defaults/scripts"
NO_FORGE_REPO = "no_forge/local"
# audit_report_store.py: REPORT_WRITER_BUILTIN and STATE_DIR. A run's state
# record is kept outside the stream's tree, at
# `<root>/_state/<stream>/<store key>/<task>.json`.
REPORT_WRITER_BUILTIN = "builtin-schedule"
STATE_DIR = "_state"
HELPER_READ = "__HELPER_RUN_READ__"

# run_now.py: ABSENT_KEY, the state file's mark for a schedule the install does not have.
ABSENT_KEY = "absent"
# helper_state.py: CANARY_SUFFIX, and the body's keys (report_status.OUTCOME_KEY,
# OK_OUTCOME, SHADOW_KEY; helper_state.FAILURE_KEY).
CANARY_SUFFIX = "-canary"
OUTCOME_KEY = "outcome"
OK_OUTCOME = "ok"
SHADOW_KEY = "shadow"
# stall_watch.py: RUN_RECORD_LINES_KEY, EPISODES_KEY, SESSION_KEY, FOLDED_KEY,
# SCOPE_SEPARATOR, DRY_RUN_PREFIX and the would-raise wording
# (episode_lines, scope_label_text). test_helper_run.py holds them equal.
LINES_KEY = "lines"
EPISODES_KEY = "episodes"
SESSION_KEY = "session"
CARD_KEY = "card"
FOLDED_KEY = "folded"
SCOPE_SEPARATOR = "/"
WOULD_RAISE = "dry run: would raise an alert for "
# stall_watch.py: NOTICED_PREFIX and UNROUTED_MARK, as a dry run prints them,
# and UNROUTED_KEY, the ledger's list of scopes already said as unrouted: that
# line is said once per stall, so a canary tick before the fire (the canary
# persists its ledger) leaves the fired run with no line at all.
# A tick raises at most MAX_ALERTS_PER_TICK, oldest stall first, and says how
# many more it held; a cluster with no Cluster Agent profile is said once,
# named, instead of a raise. Either keeps the planted namespace's line off a
# run that did read it, so neither is graded as the run's fault.
HELD_PREFIX = "dry run: 🧭 stall noticed in "
HELD_MARK = " more namespace"
UNROUTED_MARK = "with no Cluster Agent profile to alert"
UNROUTED_KEY = "unrouted"

# helper_state.py: STATE_KEY, FAILURE_KEY, STAGE_KEY, ERROR_CLASS_KEY.
STATE_KEY = "state"
FAILURE_KEY = "failure"
STAGE_KEY = "stage"
ERROR_CLASS_KEY = "error_class"
# The names the in-pod read uses, handed to it on its command line, so the
# copies above are the ones read. The driver's projection keeps its own
# output names (outcome, shadow, lines, failure_stage, failure_class, session,
# card, folded), which _check reads.
RECORD_KEYS = {
    "lines": LINES_KEY,
    "outcome": OUTCOME_KEY,
    "shadow": SHADOW_KEY,
    "failure": FAILURE_KEY,
    "stage": STAGE_KEY,
    "error_class": ERROR_CLASS_KEY,
    "state": STATE_KEY,
    "episodes": EPISODES_KEY,
    "separator": SCOPE_SEPARATOR,
    "session": SESSION_KEY,
    "card": CARD_KEY,
    "folded": FOLDED_KEY,
    "unrouted": UNROUTED_KEY,
}

# eod_report_generator.py: _SECTION_HEADING and _LISTED_EMOJI, the held-back
# list's heading and entry mark (an entry is `<n>. 🔹 *`<label>`* (...)`,
# its label `<namespace>/<workload>`, prefixed `<cluster>:` when the event's
# cluster is not the recap's own: _workload_label); the line that counts the
# groups past _ENTRY_LIMIT; and the read-failure card's heading.
# credential_proxy_client.EOD_REPORT_EVENTS_ROUTE, which the card's reason
# names. test_helper_run.py holds them equal.
EOD_SECTION_HEADING = "🔕 Informational Events Held Back from Chat"
EOD_LISTED_EMOJI = "🔹"
EOD_OVERFLOW_PREFIX = "_…and "
EOD_OVERFLOW_MARK = " not listed._"
EOD_READ_FAILURE = "This recap could not read the event ledger"
EOD_EVENTS_ROUTE = "/v1/helpers/eod-event-watcher-daily-report/events"

STREAM_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
NAMESPACE_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")

# Runs in the gateway's agent container. For each task: the ring entry on
# `stream` whose writer sidecar names the task and holds the SHA-256 of the
# entry's bytes, projected to its lines, outcome, shadow mark and failure
# stage; and the task's state record, projected to the episodes of scopes in
# `namespace` (session, card, folded) and its unrouted scopes in `namespace`. With `other`, the tasks that wrote a
# ring entry on that stream too. Prints one JSON object after the sentinel.
# argv: root, stream, tasks (JSON), writer prefix, scripts dir, helpers dir,
# no-forge repo, namespace, other stream ("" for none), state dir, the record
# keys (JSON: RECORD_KEYS, so the read uses the names the tests hold equal to
# stall_watch.py and helper_state.py), sentinel.
_HELPER_DRIVER = r"""
import hashlib, json, os, sys
root, stream, tasks, writer_prefix, scripts, helpers, no_forge, namespace, other, state_dir, keys, sentinel = sys.argv[1:13]
tasks = json.loads(tasks)
k = json.loads(keys)
out = {"install_repo": None, "error": None, "runs": {}, "other_writers": []}
def finish(error=None):
    if error:
        out["error"] = error
    print(sentinel + json.dumps(out))
    sys.exit(0)
try:
    sys.path.insert(0, scripts)
    import gitops_workspace
    managed = list(gitops_workspace.get_managed_repos())
    if not managed:
        install = no_forge
    elif len(managed) == 1:
        install = managed[0]
    else:
        chosen = gitops_workspace.get_gitops_repo(managed) if gitops_workspace.gitops_repo_key_text() else None
        install = chosen or no_forge
except Exception as exc:
    finish("the install's store key could not be read: %s: %s" % (type(exc).__name__, exc))
out["install_repo"] = install
try:
    sys.path.insert(0, helpers)
    import report_status as rs
except Exception as exc:
    finish("report_status could not be imported: %s: %s" % (type(exc).__name__, exc))
def writers(name):
    try:
        runs_dir = os.path.join(rs.store_path(root, name, install), rs.RUNS_DIR)
        names = rs.list_runs(root, name, install)
    except Exception as exc:
        finish("the ring of %s under %s could not be listed: %s: %s" % (name, install, type(exc).__name__, exc))
    found = []
    for entry in reversed(names):
        stem = entry[: -len(".json")]
        try:
            with open(os.path.join(runs_dir, stem + ".writer"), "rb") as handle:
                sidecar = json.loads(handle.read().decode("ascii"))
            with open(os.path.join(runs_dir, entry), "rb") as handle:
                data = handle.read()
        except (OSError, ValueError):
            continue
        if isinstance(sidecar, dict) and sidecar.get("sha256") == hashlib.sha256(data).hexdigest():
            found.append((stem, str(sidecar.get("writer") or ""), data))
    return found
ring = writers(stream)
for task in tasks:
    wanted = "%s:%s:%s" % (writer_prefix, stream, task)
    run = {"run": None, "body": None, "record": "absent", "episodes": {}, "unrouted": []}
    for stem, writer, data in ring:
        if writer == wanted:
            run["run"] = stem
            try:
                body = json.loads(data.decode("utf-8"))
            except ValueError:
                body = None
            if isinstance(body, dict):
                failure = body.get(k["failure"]) if isinstance(body.get(k["failure"]), dict) else {}
                lines = body.get(k["lines"])
                run["body"] = {
                    "outcome": body.get(k["outcome"]),
                    "shadow": body.get(k["shadow"]),
                    "lines": [str(line) for line in lines] if isinstance(lines, list) else None,
                    "failure_stage": failure.get(k["stage"]),
                    "failure_class": failure.get(k["error_class"]),
                }
            break
    try:
        path = os.path.join(rs.store_path(os.path.join(root, state_dir), stream, install), task + ".json")
    except Exception as exc:
        finish("the state record's path could not be made: %s: %s" % (type(exc).__name__, exc))
    try:
        with open(path, "rb") as handle:
            record = json.loads(handle.read().decode("utf-8"))
    except FileNotFoundError:
        record = None
    except (OSError, ValueError) as exc:
        run["record"] = "unreadable: %s" % type(exc).__name__
        record = None
    if isinstance(record, dict):
        run["record"] = "present"
        state = record.get(k["state"]) if isinstance(record.get(k["state"]), dict) else {}
        episodes = state.get(k["episodes"]) if isinstance(state.get(k["episodes"]), dict) else {}
        for scope, episode in episodes.items():
            if str(scope).partition(k["separator"])[2] == namespace and isinstance(episode, dict):
                run["episodes"][scope] = {name: episode.get(k[name]) for name in ("session", "card", "folded")}
        unrouted = state.get(k["unrouted"]) if isinstance(state.get(k["unrouted"]), list) else []
        run["unrouted"] = [str(scope) for scope in unrouted if str(scope).partition(k["separator"])[2] == namespace]
    elif record is not None:
        run["record"] = "not an object"
    out["runs"][task] = run
if other:
    for stem, writer, data in writers(other):
        for task in tasks:
            if writer == "%s:%s:%s" % (writer_prefix, other, task):
                out["other_writers"].append(task)
finish()
"""


def helper_read_command(stream: str, tasks: list[str], namespace: str, other_stream: str | None = None) -> str:
    """The ``sh -c`` line that reads ``tasks``' records on ``stream`` in the gateway's agent container."""
    args = [
        verifiers.REPORT_STORE_ROOT,
        stream,
        json.dumps(tasks),
        REPORT_WRITER_BUILTIN,
        INSTALL_SCRIPTS_DIR,
        READER_HELPERS_DIR,
        NO_FORGE_REPO,
        namespace,
        other_stream or "",
        STATE_DIR,
        json.dumps(RECORD_KEYS, sort_keys=True),
        HELPER_READ,
    ]
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_HELPER_DRIVER)} ' + " ".join(shlex.quote(a) for a in args)
    )


def read_helper_runs(
    shell: Callable[[str, float], str],
    stream: str,
    tasks: list[str],
    namespace: str,
    timeout: float,
    other_stream: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """The driver's answer, or None and why there is none."""
    reply = shell(helper_read_command(stream, tasks, namespace, other_stream), timeout)
    marker = reply.find(HELPER_READ)
    if marker < 0:
        return None, "the gateway's agent container could not be read (kubectl exec failed or the read did not run)"
    try:
        parsed = json.loads(reply[marker + len(HELPER_READ):].strip().splitlines()[0])
    except (IndexError, ValueError):
        return None, "the read's answer was not JSON"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("runs"), dict):
        return None, "the read's answer carried no runs"
    if parsed.get("error"):
        return None, str(parsed["error"])
    return parsed, ""


def would_raise_lines(lines: list[str], namespace: str) -> list[str]:
    """The would-raise lines naming ``namespace`` (stall_watch's ``scope_label_text`` ends in `` / `<ns>` ``)."""
    marker = f" / `{namespace}`: "
    return [line for line in lines if line.startswith(WOULD_RAISE) and marker in line]


def _fired_task(state: dict[str, Any] | None, path: str) -> tuple[str | None, VerificationStatus, str]:
    """The fired run's task from the stack's state file, or the status and reason there is none."""
    if state is None:
        return None, "error", f"{path} could not be read: the stack recorded no fire"
    if state.get(ABSENT_KEY) is True:
        return None, "fail", f"AgentSchedule {state.get('schedule')} is not on the install: the stack fired nothing (the row under test has not shipped)"
    task = state.get("task_id")
    if not task:
        return None, "error", f"{path} names no fired task: the stack did not see the run start"
    return str(task), "pass", ""


class _HelperRunVerifier(_OnboardingPollVerifier):
    namespace: str = Field(min_length=1)

    @field_validator("namespace")
    @classmethod
    def _a_namespace(cls, value: str) -> str:
        if not NAMESPACE_RE.match(value):
            raise ValueError(f"namespace {value!r} is not a namespace name (a DNS-1123 label)")
        return value


def _a_stream(value: str) -> str:
    if not STREAM_RE.match(value):
        raise ValueError(f"stream {value!r} is not a report-store stream name (a DNS-1123 label)")
    return value


@VERIFIERS.register("stall_watch_canary_run")
class StallWatchCanaryRunVerifier(_HelperRunVerifier):
    """Checks that the canary's fired run read the planted namespace, would raise once for it, and raised nothing.

    Reads, for the task the stack recorded in ``since_state_file``:

    - its ring entry on ``stream`` (the canary's, ``<row>-canary``): there,
      ``outcome: ok`` and ``shadow: true``;
    - the entry's lines: exactly one ``dry run: would raise an alert for``
      line naming ``namespace``, and with ``object_phrase`` that line names it
      too. A line for the namespace says its rows were read and would alert
      (a namespace not read has no rows; one read and not stalled has no line);
    - its state record on ``stream``: present (the canary keeps its own
      ledger) and with no episode for ``namespace`` (a raise opens one);
    - the live stream (``stream`` less ``-canary``): no ring entry from the
      task.

    The stack's ``absent`` mark fails: the canary row is not on the install.
    A state file with no fired task, a store the read could not reach, and a
    run with no line for the namespace that held namespaces past its alert
    cap or named the namespace's cluster as having no Cluster Agent profile
    (in its lines, or in its ledger's unrouted list, since that is said once
    per stall) are ``status="error"``: the install, not the run, kept the line off.
    """

    type: Literal["stall_watch_canary_run"]
    stream: str = Field(min_length=1)
    since_state_file: str = Field(min_length=1)
    object_phrase: str | None = None

    @field_validator("stream")
    @classmethod
    def _a_canary_stream(cls, value: str) -> str:
        _a_stream(value)
        if not value.endswith(CANARY_SUFFIX) or value == CANARY_SUFFIX[1:]:
            raise ValueError(f"stream {value!r} is not a canary's stream: a canary row keeps its record on <row>{CANARY_SUFFIX}")
        return value

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        state = read_state_file(oobe.agent_shell, self.since_state_file, read_timeout)
        task, status, why = _fired_task(state, self.since_state_file)
        if task is None:
            return status, why, None
        live = self.stream[: -len(CANARY_SUFFIX)]
        parsed, why = read_helper_runs(oobe.agent_shell, self.stream, [task], self.namespace, read_timeout, live)
        if parsed is None:
            return "error", why, None
        run = parsed["runs"].get(task) or {}
        body = run.get("body")
        raw = {"task": task, "run": run.get("run"), "record": run.get("record"), "episodes": run.get("episodes"), "unrouted": run.get("unrouted"), "other_writers": parsed.get("other_writers")}
        if run.get("run") is None:
            return "fail", f"the fired run {task} stored no run record on {self.stream}", raw
        if not isinstance(body, dict):
            return "fail", f"the fired run {task}'s ring entry on {self.stream} is not a JSON object", raw
        raw["outcome"] = body.get("outcome")
        if body.get("outcome") != OK_OUTCOME:
            return "fail", f"the fired run {task} stored outcome {body.get('outcome')!r} (stage {body.get('failure_stage')!r}, {body.get('failure_class')!r})", raw
        if body.get("shadow") is not True:
            return "fail", f"the fired run {task}'s ring entry on {self.stream} is not marked shadow: it did not run as a canary", raw
        lines = body.get("lines")
        if not isinstance(lines, list):
            return "fail", f"the fired run {task}'s ring entry carries no lines", raw
        matched = would_raise_lines(lines, self.namespace)
        raw["would_raise"] = matched
        if not matched:
            marker = f" / `{self.namespace}`"
            if run.get("unrouted") or any(UNROUTED_MARK in line and marker in line for line in lines):
                return "error", f"the run found namespace {self.namespace} on a cluster with no Cluster Agent profile, so no alert, real or dry, is routed: the install lacks what the case needs", raw
            if any(line.startswith(HELD_PREFIX) and HELD_MARK in line for line in lines):
                return "error", f"the run held namespaces past its alert cap, oldest stall first, so the planted namespace {self.namespace} may be one held: older stalls on the install fill the cap, and the case cannot grade this run", raw
        if len(matched) != 1:
            return "fail", f"the fired run {task} said {len(matched)} would-raise line(s) for namespace {self.namespace}, not one (of {len(lines)} line(s))", raw
        if self.object_phrase and self.object_phrase not in matched[0]:
            return "fail", f"the would-raise line for namespace {self.namespace} does not name {self.object_phrase!r}", raw
        if run.get("record") != "present":
            return "fail", f"the fired run {task} kept no state record on {self.stream} ({run.get('record')})", raw
        if run.get("episodes"):
            return "fail", f"the canary's ledger holds an episode for namespace {self.namespace}: it raised, or recorded a raise", raw
        if task in (parsed.get("other_writers") or []):
            return "fail", f"the fired run {task} wrote a ring entry on the live stream {live}", raw
        return "pass", f"the canary's run {task} would raise once for namespace {self.namespace}, kept its ledger on {self.stream} and raised nothing", raw


@VERIFIERS.register("stall_watch_episode_raised")
class StallWatchEpisodeRaisedVerifier(_HelperRunVerifier):
    """Checks that the live row's fired run raised one alert for the planted namespace, and a second run held it.

    Reads the state record on ``stream`` of the task the stack recorded in
    ``since_state_file``: it must hold one episode for ``namespace`` with the
    alert's session. An episode folded into an event incident carries a
    session but raised no alert of its own, and fails here: this case
    expects the watch's own alert, and its namespace raises no Warning event. With ``then_state_file`` (the
    stack's second fire), that task's state record must hold the same
    episode with the same session: a new session is a second alert.

    The stack's ``absent`` mark fails. A state file with no fired task and a
    store the read could not reach are ``status="error"``.
    """

    type: Literal["stall_watch_episode_raised"]
    stream: str = Field(min_length=1)
    since_state_file: str = Field(min_length=1)
    then_state_file: str | None = None

    @field_validator("stream")
    @classmethod
    def _a_live_stream(cls, value: str) -> str:
        _a_stream(value)
        if value.endswith(CANARY_SUFFIX):
            raise ValueError(f"stream {value!r} is a canary's: a canary raises nothing, so it has no episode to grade")
        return value

    @model_validator(mode="after")
    def _two_files(self) -> "StallWatchEpisodeRaisedVerifier":
        if self.then_state_file is not None and self.then_state_file == self.since_state_file:
            raise ValueError("then_state_file must be the second fire's own state file")
        return self

    def _episode(self, run: dict[str, Any], task: str) -> tuple[tuple[str, dict[str, Any]] | None, str]:
        if run.get("record") != "present":
            return None, f"the run {task} kept no state record on {self.stream} ({run.get('record')})"
        episodes = run.get("episodes") or {}
        if not episodes:
            return None, f"the run {task}'s ledger holds no episode for namespace {self.namespace}: it raised no alert for it"
        if len(episodes) > 1:
            return None, f"the run {task}'s ledger holds {len(episodes)} episodes for namespace {self.namespace}"
        scope, episode = next(iter(episodes.items()))
        if episode.get(FOLDED_KEY):
            return None, f"the run {task} folded namespace {self.namespace} into an event incident rather than raising its own alert"
        if not episode.get(SESSION_KEY):
            return None, f"the run {task}'s episode for namespace {self.namespace} has no alert session: no alert was raised"
        return (scope, episode), ""

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        files = [self.since_state_file] + ([self.then_state_file] if self.then_state_file else [])
        tasks: list[str] = []
        for path in files:
            task, status, why = _fired_task(read_state_file(oobe.agent_shell, path, read_timeout), path)
            if task is None:
                return status, why, None
            tasks.append(task)
        if len(set(tasks)) != len(tasks):
            return "error", f"both state files name the same task {tasks[0]}: the second fire adopted the first run", None
        parsed, why = read_helper_runs(oobe.agent_shell, self.stream, tasks, self.namespace, read_timeout)
        if parsed is None:
            return "error", why, None
        runs = [parsed["runs"].get(task) or {} for task in tasks]
        raw = {"tasks": tasks, "runs": runs}
        first, why = self._episode(runs[0], tasks[0])
        if first is None:
            return "fail", why, raw
        scope, episode = first
        if len(tasks) == 1:
            return "pass", f"the run {tasks[0]} raised an alert for {scope}", raw
        second, why = self._episode(runs[1], tasks[1])
        if second is None:
            return "fail", f"after the first run raised for {scope}: {why}", raw
        if second[0] != scope or second[1].get(SESSION_KEY) != episode.get(SESSION_KEY):
            return "fail", f"the second run {tasks[1]} holds another alert for namespace {self.namespace} than the first run raised: raised twice", raw
        return "pass", f"the run {tasks[0]} raised one alert for {scope}, and the run {tasks[1]} held it", raw


def held_back_section(lines: list[str]) -> tuple[list[str], bool]:
    """The recap's held-back entry lines, and whether the list was cut at its limit.

    The section runs from its heading line to the first blank line, as
    generate_markdown_report prints it; lines outside it (the silenced list,
    the counts) are not entries.
    """
    heading = f"*{EOD_SECTION_HEADING}*"
    if heading not in lines:
        return [], False
    section: list[str] = []
    for line in lines[lines.index(heading) + 1:]:
        if not line:
            break
        section.append(line)
    entry = re.compile(rf"^\d+\. {re.escape(EOD_LISTED_EMOJI)} ")
    cut = any(line.startswith(EOD_OVERFLOW_PREFIX) and line.endswith(EOD_OVERFLOW_MARK) for line in section)
    return [line for line in section if entry.match(line)], cut


def listed_count(entry: str) -> int | None:
    """The event count a held-back entry prints, ``(`<reason>` • N event[s])``, or None."""
    match = re.search(r" • (\d+) events?\)$", entry)
    return int(match.group(1)) if match else None


def listed_entry(entries: list[str], namespace: str, workload: str) -> str | None:
    """The held-back entry naming ``namespace/workload`` exactly, under any cluster prefix, or None."""
    label = re.compile(rf"^\d+\. {re.escape(EOD_LISTED_EMOJI)} \*`(?:[^`]+:)?{re.escape(namespace)}/{re.escape(workload)}`\*")
    return next((line for line in entries if label.match(line)), None)


@VERIFIERS.register("eod_recap_run")
class EodRecapRunVerifier(_HelperRunVerifier):
    """Checks that the weekday recap's fired run published a good recap naming each planted workload as held back.

    Reads, for the task the stack recorded in ``since_state_file``, its ring
    entry on ``stream`` (writer ``builtin-schedule:<stream>:<task>``):

    - ``outcome: ok``, and no line of the read-failure card (its heading, or
      a reason naming the broker's events route): the recap read the ledger;
    - ``shadow: true`` when ``expect_shadow`` (a canary's stream, the
      default), and not marked shadow on the live row's (``expect_shadow:
      false``);
    - the held-back list names ``namespace/<w>`` for each of ``workloads``:
      the planted Info rows, held back at the severity gate, were read and
      ranked. The title and date are not read;
    - for a canary, no ring entry from the task on the live stream.

    The stack's ``absent`` mark fails: the recap's row is not on the install.
    A state file with no fired task and a store the read could not reach are
    ``status="error"``. A list cut at its limit without a planted workload
    fails when its smallest group has fewer events than
    ``planted_occurrences`` (the plant should have ranked), and is an error
    otherwise: noisier groups on the install filled it, and the case cannot
    grade this run.
    """

    type: Literal["eod_recap_run"]
    stream: str = Field(min_length=1)
    since_state_file: str = Field(min_length=1)
    workloads: list[str] = Field(min_length=1)
    expect_shadow: bool = True
    # Each planted row's occurrences (the stack's event_count): a list cut at its
    # limit whose smallest group has fewer should have ranked the plant.
    planted_occurrences: int | None = Field(default=None, ge=1)

    @field_validator("stream")
    @classmethod
    def _a_named_stream(cls, value: str) -> str:
        _a_stream(value)
        if value == CANARY_SUFFIX[1:]:
            raise ValueError(f"stream {value!r} names no row")
        return value

    @field_validator("workloads")
    @classmethod
    def _workload_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not NAMESPACE_RE.match(name):
                raise ValueError(f"workload {name!r} is not a workload name (a DNS-1123 label)")
        return value

    @model_validator(mode="after")
    def _shadow_matches_the_stream(self) -> "EodRecapRunVerifier":
        canary = self.stream.endswith(CANARY_SUFFIX)
        if self.expect_shadow != canary:
            raise ValueError(
                f"expect_shadow {self.expect_shadow} does not fit stream {self.stream!r}: a canary row (<row>{CANARY_SUFFIX}) runs dry and its record is shadow; the live row's is not"
            )
        return self

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        state = read_state_file(oobe.agent_shell, self.since_state_file, read_timeout)
        task, status, why = _fired_task(state, self.since_state_file)
        if task is None:
            return status, why, None
        canary = self.stream.endswith(CANARY_SUFFIX)
        live = self.stream[: -len(CANARY_SUFFIX)] if canary else None
        parsed, why = read_helper_runs(oobe.agent_shell, self.stream, [task], self.namespace, read_timeout, live)
        if parsed is None:
            return "error", why, None
        run = parsed["runs"].get(task) or {}
        body = run.get("body")
        raw: dict[str, Any] = {"task": task, "run": run.get("run"), "other_writers": parsed.get("other_writers")}
        if run.get("run") is None:
            return "fail", f"the fired run {task} stored no run record on {self.stream}", raw
        if not isinstance(body, dict):
            return "fail", f"the fired run {task}'s ring entry on {self.stream} is not a JSON object", raw
        raw["outcome"] = body.get("outcome")
        if body.get("outcome") != OK_OUTCOME:
            return "fail", f"the fired run {task} stored outcome {body.get('outcome')!r} (stage {body.get('failure_stage')!r})", raw
        lines = body.get("lines")
        if not isinstance(lines, list):
            return "fail", f"the fired run {task}'s ring entry carries no lines", raw
        if any(EOD_READ_FAILURE in line or EOD_EVENTS_ROUTE in line for line in lines):
            return "fail", f"the fired run {task}'s recap is its read-failure card: the events read through the broker failed", raw
        if self.expect_shadow and body.get("shadow") is not True:
            return "fail", f"the fired run {task}'s ring entry on {self.stream} is not marked shadow: it did not run as a canary", raw
        if not self.expect_shadow and body.get("shadow") is True:
            return "fail", f"the fired run {task}'s ring entry on {self.stream} is marked shadow: the live row ran dry", raw
        entries, cut = held_back_section(lines)
        found = {workload: listed_entry(entries, self.namespace, workload) for workload in self.workloads}
        raw["listed"] = [line for line in found.values() if line is not None]
        missing = [workload for workload, line in found.items() if line is None]
        if missing:
            counts = [count for count in map(listed_count, entries) if count is not None]
            if cut and self.planted_occurrences and counts and min(counts) < self.planted_occurrences:
                return "fail", f"the fired run {task}'s held-back list was cut at its limit without {', '.join(f'{self.namespace}/{w}' for w in missing)}, though its smallest group has {min(counts)} events, fewer than the {self.planted_occurrences} each planted row has: the plant should have ranked", raw
            if cut:
                return "error", f"the recap's held-back list was cut at its limit without {', '.join(f'{self.namespace}/{w}' for w in missing)}: noisier groups on the install filled it, and the case cannot grade this run", raw
            return "fail", f"the fired run {task}'s held-back list does not list {', '.join(f'{self.namespace}/{w}' for w in missing)} (of {len(entries)} entr{'y' if len(entries) == 1 else 'ies'})", raw
        if live is not None and task in (parsed.get("other_writers") or []):
            return "fail", f"the fired run {task} wrote a ring entry on the live stream {live}", raw
        return "pass", f"the recap's run {task} listed {', '.join(f'{self.namespace}/{w}' for w in self.workloads)} as held back, on {self.stream}", raw
