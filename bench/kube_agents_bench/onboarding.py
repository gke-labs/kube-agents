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

"""Read the onboarding stages' files off the shell sandbox and the agent pod.

The prioritization card's worker runs ``inventory_findings.py`` through its
terminal, and with the shell sandbox on that terminal is the sandbox pod: the
files it writes land on the sandbox's data volume, which the agent pod does
not mount. ``harness._agent_shell`` execs into the agent's Service, so it
cannot see them. :func:`sandbox_shell` execs into the sandbox pod instead,
named the way ``hack/ci-eval-pr.sh`` names it. The delivery job runs in the
agent pod and writes its marker there, which :func:`agent_shell` reads, along
with the scheduler's record of the job's runs.

A reply without a sentinel is a failed read, never an empty one: both shells
return ``""`` on any kubectl failure.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Collection
from typing import Any, Literal

from kube_agents_bench.board import BOARD_FILE
from kube_agents_bench.discovery import CLUSTER_KEY_PREFIX, SCAN_MARKER
from kube_agents_bench.worker_trajectory import DATA_ROOT, FALLBACK_PYTHON, HERMES_PYTHON

__all__ = [
    "COMPLETED_MARKER",
    "DELIVERED_FILE",
    "DELIVERY_JOB_ID",
    "EXECUTIONS_DB",
    "ITEMS_FILE",
    "PRIORITIZE_KEY",
    "RAW_FILE",
    "REPORT_FILE",
    "SCORES_FILE",
    "agent_shell",
    "read_delivery_runs",
    "read_files",
    "read_handoff_board",
    "read_items",
    "read_raw_block",
    "read_raw_coverage",
    "read_scored_report",
    "report_store",
    "sandbox_pod",
    "sandbox_shell",
]

_log = logging.getLogger(__name__)

# How much of a failed exec's stderr the debug log keeps.
_STDERR_LOG_CHARS = 200

# The operator's StatefulSet for the agent is `<agent>-shell` with one replica
# (shellSandboxName in k8s-operator/internal/controller/shell_sandbox_manifests.go).
SANDBOX_POD_SUFFIX = "-shell-0"
SANDBOX_CONTAINER = "shell"
DEFAULT_AGENT_SERVICE = "platform-agent"
DEFAULT_AGENT_NAMESPACE = "kubeagents-system"
DEFAULT_AGENT_CONTAINER = "platform-agent"
# The fleet-audit report store's switch, which the operator renders on the
# sandbox's shell container (report_status.py: REPORT_STORE_ENV). Unset, empty
# or `file` is the store on the sandbox's own volume; `broker` is the store the
# credential broker serves, whose files are under the same root on the gateway
# pod's data volume.
REPORT_STORE_ENV = "FLEET_AUDIT_REPORT_STORE"
REPORT_STORE_FILE = "file"
REPORT_STORE_BROKER = "broker"
ReportStore = Literal["file", "broker"]

# agents/platform/scripts/inventory_findings.py: DEFAULT_ITEMS_PATH.
ITEMS_FILE = f"{DATA_ROOT}/INVENTORY.items.json"
ITEMS_PRESENT = "__INVENTORY_ITEMS_PRESENT__"
ITEMS_ABSENT = "__INVENTORY_ITEMS_ABSENT__"
# Far above what a first scan extracts. A file past it fails the check rather
# than streaming an unbounded file through kubectl.
MAX_ITEMS_BYTES = 1 << 20

ItemsState = Literal["present", "absent", "error"]

# agents/chat/scripts/bootstrap_delivery.py: the marker it writes on the agent
# pod when it claims the report, and the sandbox names it reads and archives.
COMPLETED_MARKER = f"{DATA_ROOT}/.bootstrap_completed"
REPORT_FILE = f"{DATA_ROOT}/INVENTORY.md"
DELIVERED_FILE = f"{DATA_ROOT}/INVENTORY.delivered.md"
FILES_READ = "__ONBOARDING_FILES_READ__"
FILE_PRESENT = "present"
FILE_ABSENT = "absent"

# The scheduler's record of each run of the job whose delivery stage posts the report
# (bootstrap_delivery.py: OOBE_JOB_ID), which Hermes keeps in the agent pod's cron store. Read with
# the agent's own interpreter, falling back to python3 as the other reads do:
# the agent image ships no sqlite3 binary.
DELIVERY_JOB_ID = "oobe"
EXECUTIONS_DB = f"{DATA_ROOT}/cron/executions.db"
RUNS_READ = "__ONBOARDING_RUNS_READ__"
# The job ticks every minute, so this reaches back several hours from the
# newest run: far past the claim in any case that just ran.
MAX_RUNS = 500

# Prints the marker's mtime and every run of the job whose window, claimed_at
# to finished_at, holds it: the run that took the claim. A run still going has
# no finished_at. A stat, sqlite or timestamp failure is printed as "error"
# rather than raised, so the verdict names it instead of reading as an
# unreachable pod.
_RUNS_SCRIPT = """
import json, os, sqlite3, sys
from datetime import datetime
marker, db, job, limit, sentinel = sys.argv[1:6]
SQLITE_BUSY_TIMEOUT = 10
out = {"marker": None, "runs": [], "error": None}
try:
    out["marker"] = os.stat(marker).st_mtime
except FileNotFoundError:
    pass
except OSError as exc:
    out["error"] = str(exc)
rows = []
if out["marker"] is not None:
    try:
        con = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=SQLITE_BUSY_TIMEOUT)
        rows = con.execute(
            "SELECT status, claimed_at, finished_at, error, delivery_outcome FROM executions"
            " WHERE job_id = ? ORDER BY claimed_at DESC LIMIT ?", (job, int(limit))).fetchall()
    except sqlite3.Error as exc:
        out["error"] = "%s: %s" % (db, exc)
    for status, claimed, finished, error, outcome in rows:
        try:
            if not claimed or datetime.fromisoformat(claimed).timestamp() > out["marker"]:
                continue
            if finished and datetime.fromisoformat(finished).timestamp() < out["marker"]:
                continue
        except (TypeError, ValueError) as exc:
            out["error"] = "%s: run claimed_at %r, finished_at %r: %s" % (db, claimed, finished, exc)
            break
        out["runs"].append({"status": status, "claimed_at": claimed, "finished_at": finished,
                            "error": error, "delivery_outcome": outcome})
print(sentinel)
print(json.dumps(out))
"""


# The sweep's raw report and the parser the prioritization stage runs over it,
# as the sandbox stages them (agents/platform/scripts/inventory_findings.py:
# DEFAULT_RAW_PATH; the sandbox stages the image's scripts tree under the data
# root). The sandbox's own copy is the oracle, so the verdict matches what the
# next stage would make of the file on that install.
RAW_FILE = f"{DATA_ROOT}/INVENTORY.raw.md"
PARSER_DIR = f"{DATA_ROOT}/scripts"
PARSER_MODULE = "inventory_findings"
SANDBOX_PYTHON = "python3"
RAW_READ = "__ONBOARDING_RAW_BLOCK__"
# Parser errors carried into the verdict; the rest are counted.
MAX_PARSER_ERRORS = 5

# The raw report's own text, for the sections the parser does not read: the
# Coverage table, one row per audit the hand-off compiled with the card that
# reported it, and the Gaps list. bootstrap_handoff.compose writes both; the
# phrases below are its gap lines for a cluster the sweep audited itself and
# for a fleet cluster no audit reported on. The read stops one byte past
# MAX_RAW_BYTES; a Coverage table that does not end inside it is a failed read.
RAW_TEXT_PRESENT = "__ONBOARDING_RAW_TEXT_PRESENT__"
RAW_TEXT_ABSENT = "__ONBOARDING_RAW_TEXT_ABSENT__"
MAX_RAW_BYTES = 1 << 22
COVERAGE_HEADING = "## Coverage"
GAPS_HEADING = "## Gaps"
COVERAGE_WORKLOADS_HEADER = "Workloads audited"
COVERAGE_IN_FULL_HEADER = "Scanned in full"
COVERAGE_COLUMNS = ("Cluster", "Project", "Location", "Card", COVERAGE_WORKLOADS_HEADER, COVERAGE_IN_FULL_HEADER)
# The machine-readable block at the end of the raw file (bootstrap_handoff.compose):
# one JSON object per finding line, each naming its project, location and
# cluster. The capped check counts them per cluster, so a Coverage row with no
# workload and no finding line on a row scanned in full reads as a cluster
# nothing was read from.
FINDINGS_FENCE_OPEN = "```findings"
FINDINGS_FENCE_CLOSE = "```"
FINDINGS_BLOCK_ABSENT = "absent"
FINDINGS_BLOCK_PRESENT = "present"
FINDINGS_BLOCK_CUT = "cut"
# The cluster identity the hand-off keys on (bootstrap_handoff.IDENTITY_FIELDS,
# pinned equal by bench/tests): two clusters of one name in two locations of
# one project are two clusters, in the Coverage rows, the Gaps lines and the
# findings block alike.
IDENTITY_FIELDS = ("project", "location", "cluster")
SWEEP_AUDITED_RE = (
    r"^- (?P<cluster>[^()]+?) \((?P<project>[^(),]+?)(?:, (?P<location>[^()]*))?\): "
    r"no Cluster Agent card, so the sweep audited it itself$"
)
UNREPORTED_RE = (
    r"^- (?P<cluster>[^()]+?) \((?P<project>[^(),]+?), (?P<location>[^()]*)\): "
    r"listed in the fleet but no audit reported on it$"
)

# The worker's scores (inventory_findings.py: DEFAULT_SCORES_PATH) and the report
# it wrote, read together so a check can tell which of the batch's findings the
# worker scored critical and which of them the report lists. The sandbox's own
# `build_payloads` and `fq.validate_finding` score the batch, as `register`
# would, so the severities are the queue's for the same vectors.
SCORES_FILE = f"{DATA_ROOT}/INVENTORY.scores.json"
SCORED_READ = "__ONBOARDING_SCORED_REPORT__"
# Far above the SOP's 4000-character ceiling; the read stops here.
MAX_REPORT_BYTES = 1 << 16
SCORED_ROW_FIELDS = ("check_slug", "project", "cluster", "namespace", "object", "severity")

# Runs in the sandbox. Prints the report, delivered copy first, and every row of
# the batch with the severity the sandbox's scorer gives it, the line it is
# gathered into (`fq.item_key`) and whether it is rolled up (`fq.rolled_up`), as
# `select` decides them, or why the batch could not be scored. A scorer that
# cannot be imported is printed as "error".
_SCORED_SCRIPT = """
import json, os, sys
items_path, scores_path, delivered, report, parser_dir, module, max_bytes, max_errors, sentinel, fields = sys.argv[1:11]
out = {"report": "absent", "text": None, "rows": None, "errors": None, "error": None}
for state, path in (("delivered", delivered), ("written", report)):
    if os.path.lexists(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                out["text"] = fh.read(int(max_bytes))
            out["report"] = state
        except OSError as exc:
            out["report"] = "unreadable"
            out["text"] = str(exc)
        break
sys.path.insert(0, parser_dir)
try:
    scorer = __import__(module)
except Exception as exc:
    out["error"] = "cannot import %s from %s: %s" % (module, parser_dir, exc)
else:
    try:
        with open(items_path, encoding="utf-8") as fh:
            items = json.load(fh)["items"]
        with open(scores_path, encoding="utf-8") as fh:
            scores = json.load(fh)["scores"]
        payloads = scorer.build_payloads(items, scores)
        out["rows"] = [
            dict(
                {k: row.get(k) for k in fields.split(",")},
                item_key=list(scorer.fq.item_key(row)),
                rolled_up=scorer.fq.rolled_up(row),
            )
            for row in (scorer.fq.validate_finding(p) for p in payloads)
        ]
    except scorer.Failure as exc:
        out["errors"] = exc.errors[: int(max_errors)]
    except Exception as exc:
        out["errors"] = ["%s: %s" % (type(exc).__name__, exc)]
print(sentinel)
print(json.dumps(out))
"""

# bootstrap_scan_gate.py: PRIORITIZE_IDEMPOTENCY_KEY and SCAN_ASSIGNEE, and the
# word the ranking card title bootstrap_handoff.py files carries.
PRIORITIZE_KEY = "bootstrap-inventory-prioritize"
PRIORITIZE_ASSIGNEE = "platform"
PRIORITIZE_TITLE_WORD = "Prioritize"
# bootstrap_handoff.py: SETTLED less DONE, the statuses in which a ranking card
# ranks nothing without a person.
RANKING_WONT_RUN = ("blocked", "triage", "failed", "cancelled")
HANDOFF_READ = "__ONBOARDING_HANDOFF_BOARD__"
# Where the agent pod keeps bootstrap_handoff.py. The board read asks the
# writer's own finding_lines which clusters it lists, so the check cannot
# disagree with the writer about which findings belong in the block.
HANDOFF_MODULE_DIR = f"{DATA_ROOT}/scripts"
HANDOFF_MODULE = "bootstrap_handoff"

# Runs in the sandbox. Parses the raw report with the sandbox's own parser and
# prints the items' (cluster, check, object), or the parser's Failure code and
# errors. A raw file that cannot be read or decoded is reported as such; a
# parser that cannot be imported is an install fault, printed as "error".
_RAW_SCRIPT = """
import json, os, sys
raw, parser_dir, module, limit, sentinel = sys.argv[1:6]
out = {"raw": "absent", "items": None, "code": None, "errors": None, "error_count": 0, "error": None}
if os.path.lexists(raw):
    out["raw"] = "present"
    sys.path.insert(0, parser_dir)
    try:
        parser = __import__(module)
    except Exception as exc:
        out["error"] = "cannot import %s from %s: %s" % (module, parser_dir, exc)
    else:
        try:
            with open(raw, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            out["raw"] = "unreadable"
            out["errors"] = [str(exc)]
        else:
            try:
                items = parser.parse_block(text)
            except parser.Failure as exc:
                out["code"] = exc.code
                out["errors"] = exc.errors[: int(limit)]
                out["error_count"] = len(exc.errors)
            else:
                out["items"] = [{k: i.get(k) for k in ("cluster", "check", "object")} for i in items]
print(sentinel)
print(json.dumps(out))
"""

# Runs in the agent container against the board, read-only. Reads the sweep
# named by the gate's marker; every cluster card created at or after it, with
# the cluster and findings count from the metadata of its latest completed
# run; the keyed ranking card; and any ranking-titled platform card without
# the key, so a fail can say the card was filed unkeyed.
_HANDOFF_SCRIPT = """
import json, os, re, sqlite3, sys
root, board, sentinel, marker, prefix, key, assignee, word, module_dir, module = sys.argv[1:11]
SQLITE_BUSY_TIMEOUT = 10
out = {"sweep": None, "clusters": [], "keyed": [], "unkeyed": [], "error": None, "writer_error": None}


def done(error=None):
    out["error"] = error
    print(sentinel)
    print(json.dumps(out))
    sys.exit(0)


_writer = []


def writer():
    # Imported on first use, so a board on an image without the module still
    # grades: no clusters listed, and ranking cards with ownership unknown.
    if not _writer:
        sys.path.insert(0, module_dir)
        _writer.append(__import__(module))
    return _writer[0]


try:
    with open(os.path.join(root, marker)) as fh:
        lines = fh.readlines()
except OSError as exc:
    done("no discovery sweep has been filed: %s" % exc)
ids = [m.group(1) for m in (re.search(r"(?:^|\\s)task_id\\s*=\\s*(\\S+)", line) for line in lines) if m]
if not ids or not ids[0]:
    done("%s names no task_id" % marker)
try:
    conn = sqlite3.connect("file:%s/%s?mode=ro" % (root, board), uri=True, timeout=SQLITE_BUSY_TIMEOUT)
    row = conn.execute("SELECT id, status, created_at FROM tasks WHERE id = ?", (ids[0],)).fetchone()
    if row is None:
        done("the sweep card %s named by %s is not on the board" % (ids[0], marker))
    out["sweep"] = {"id": row[0], "status": row[1]}
    since = row[2]
    cards = conn.execute(
        "SELECT id, status FROM tasks WHERE substr(idempotency_key, 1, ?) = ? AND created_at >= ? ORDER BY created_at, id",
        (len(prefix), prefix, since)).fetchall()
    for tid, status in cards:
        card = {"id": tid, "status": status, "listed": [], "metadata": "none"}
        if status == "done":
            run = conn.execute(
                "SELECT metadata FROM task_runs WHERE task_id = ? AND outcome = 'completed' ORDER BY id DESC LIMIT 1",
                (tid,)).fetchone()
            try:
                meta = json.loads(run[0]) if run and run[0] else None
            except ValueError:
                meta = None
                card["metadata"] = "invalid"
            if isinstance(meta, dict):
                card["metadata"] = "present"
                try:
                    card["listed"] = sorted({line["cluster"] for line in writer().finding_lines(meta)})
                except Exception as exc:
                    out["writer_error"] = "the hand-off module %s from %s failed: %s" % (module, module_dir, exc)
        out["clusters"].append(card)
    out["keyed"] = []
    for tid, status, body in conn.execute(
            "SELECT id, status, body FROM tasks WHERE idempotency_key = ? AND created_at >= ? ORDER BY created_at, id",
            (key, since)):
        try:
            own = (body or "") == writer()._prioritize_body()
        except Exception:
            own = None
        out["keyed"].append({"id": tid, "status": status, "own": own})
    out["unkeyed"] = [
        {"id": tid, "status": status, "title": title, "key": ikey}
        for tid, status, title, ikey in conn.execute(
            "SELECT id, status, title, idempotency_key FROM tasks WHERE assignee = ? AND created_at >= ? "
            "AND instr(title, ?) > 0 AND (idempotency_key IS NULL OR idempotency_key != ?) ORDER BY created_at, id",
            (assignee, since, word, key))
    ]
    conn.close()
except sqlite3.Error as exc:
    done("kanban board: %s" % exc)
done()
"""


def sandbox_pod() -> str:
    """The sandbox pod: ``EVAL_SANDBOX_POD``, else ``<AGENT_SERVICE_NAME>-shell-0``."""
    agent = os.environ.get("AGENT_SERVICE_NAME", DEFAULT_AGENT_SERVICE)
    return os.environ.get("EVAL_SANDBOX_POD") or f"{agent}{SANDBOX_POD_SUFFIX}"


def _kubectl(verb: str, target: str) -> list[str]:
    """``kubectl <verb> <target>`` in the agent's namespace and, when set, its context."""
    cmd = ["kubectl", verb, target, "-n", os.environ.get("AGENT_NAMESPACE", DEFAULT_AGENT_NAMESPACE)]
    context = os.environ.get("AGENT_CLUSTER_CONTEXT")
    if context:
        cmd.extend(["--context", context])
    return cmd


def _kubectl_exec(target: str, container: str, script: str, timeout: float) -> str:
    cmd = _kubectl("exec", target)
    cmd.extend(["-c", container, "--", "sh", "-c", script])
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug("kubectl exec into %s failed: %s", target, exc)
        return ""
    if proc.returncode != 0:
        _log.debug("kubectl exec into %s exited %d: %s", target, proc.returncode, proc.stderr.strip()[:_STDERR_LOG_CHARS])
        return ""
    return proc.stdout


def report_store(timeout: float) -> ReportStore:
    """Which fleet-audit report store the sandbox's shell uses: ``"file"`` or ``"broker"``.

    Read from the sandbox pod's spec, the env the operator rendered on the
    shell container, not from a shell in it, so a pod that cannot be reached is
    a kubectl failure here rather than an empty answer. RuntimeError when the
    spec cannot be read, when the value is neither, or when it is set
    indirectly (a ``valueFrom`` on the entry, or any ``envFrom`` on the
    container), which the spec does not resolve: a guess would read one store
    and grade the run against it while the run wrote the other.
    """
    pod = sandbox_pod()
    container = f'.spec.containers[?(@.name=="{SANDBOX_CONTAINER}")]'
    entry = f'{container}.env[?(@.name=="{REPORT_STORE_ENV}")]'
    # The value on the first line; anything after it is an indirect setting.
    jsonpath = f'{{{entry}.value}}{{"\\n"}}{{{entry}.valueFrom}}{{{container}.envFrom}}'
    cmd = [*_kubectl("get", f"pod/{pod}"), "-o", f"jsonpath={jsonpath}"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"could not read the spec of the shell sandbox pod {pod}: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.strip()[:_STDERR_LOG_CHARS]
        raise RuntimeError(f"could not read the spec of the shell sandbox pod {pod}: {tail}")
    value, _, indirect = proc.stdout.partition("\n")
    if indirect.strip():
        raise RuntimeError(
            f"{REPORT_STORE_ENV} on the {SANDBOX_CONTAINER} container of {pod} is set indirectly "
            "(valueFrom or envFrom), so which report store to use is unknown"
        )
    if value in ("", REPORT_STORE_FILE):
        return REPORT_STORE_FILE
    if value == REPORT_STORE_BROKER:
        return REPORT_STORE_BROKER
    raise RuntimeError(
        f"{REPORT_STORE_ENV}={value!r} on the {SANDBOX_CONTAINER} container of {pod} is neither "
        f"{REPORT_STORE_FILE!r} nor {REPORT_STORE_BROKER!r}, so which report store to read is unknown"
    )


def sandbox_shell(script: str, timeout: float) -> str:
    """Run ``script`` in the sandbox's shell container and return its stdout.

    Best effort, as ``harness._agent_shell`` is: a missing binary, an
    unreachable cluster or a non-zero exit all return ``""``.
    """
    return _kubectl_exec(f"pod/{sandbox_pod()}", SANDBOX_CONTAINER, script, timeout)


def agent_shell(script: str, timeout: float) -> str:
    """Run ``script`` in the agent container, as ``harness._agent_shell`` does.

    Through ``_kubectl_exec``, like ``sandbox_shell``, so the onboarding
    verifiers reach both pods the same way. Best effort: any failure returns
    ``""``.
    """
    agent = os.environ.get("AGENT_SERVICE_NAME", DEFAULT_AGENT_SERVICE)
    container = os.environ.get("AGENT_CONTAINER", DEFAULT_AGENT_CONTAINER)
    return _kubectl_exec(f"svc/{agent}", container, script, timeout)


def items_command() -> str:
    """The ``sh -c`` line that prints a sentinel, then the items file if there is one."""
    return (
        f'f={shlex.quote(ITEMS_FILE)}; if [ -f "$f" ]; then echo {ITEMS_PRESENT}; '
        f'head -c {MAX_ITEMS_BYTES + 1} "$f"; else echo {ITEMS_ABSENT}; fi'
    )


def read_items(shell: Callable[[str, float], str], timeout: float) -> tuple[ItemsState, str, str]:
    """What ``extract`` wrote on the sandbox, as ``(state, text, why)``.

    ``absent`` means the pod answered and has no items file; ``error`` means
    it could not be read. ``present`` returns the file's text unparsed, cut
    one byte past :data:`MAX_ITEMS_BYTES`: what the worker wrote is the
    verifier's to judge. ``shell`` is :func:`sandbox_shell`, a parameter so
    the tests can fake it.
    """
    reply = shell(items_command(), timeout)
    marker = reply.find(ITEMS_PRESENT)
    if marker < 0:
        if reply.strip() == ITEMS_ABSENT:
            return "absent", "", f"there is no {ITEMS_FILE} on {sandbox_pod()}"
        return "error", "", f"{sandbox_pod()} could not be read (kubectl exec failed or the command did not run)"
    return "present", reply[marker + len(ITEMS_PRESENT) :].lstrip("\n"), ""


def files_command(paths: list[str], links: Collection[str] = ()) -> str:
    """The ``sh -c`` line that prints ``present`` or ``absent`` and the path, per path.

    A path in ``links`` is also present as a dangling symlink.
    """
    tests = []
    for path in paths:
        quoted = shlex.quote(path)
        exists = f"[ -e {quoted} ] || [ -L {quoted} ]" if path in links else f"[ -e {quoted} ]"
        tests.append(f'if {exists}; then echo "{FILE_PRESENT}" {quoted}; else echo "{FILE_ABSENT}" {quoted}; fi')
    return "; ".join([*tests, f"echo {FILES_READ}"])


def read_files(
    shell: Callable[[str, float], str], paths: list[str], timeout: float, links: Collection[str] = ()
) -> dict[str, bool] | None:
    """Which of ``paths`` exist where ``shell`` runs, or ``None`` if the read failed.

    A path in ``links`` that is a dangling symlink exists. A reply missing the
    closing sentinel, or a path, is a failed read.
    """
    lines = shell(files_command(paths, links), timeout).splitlines()
    if not lines or lines[-1].strip() != FILES_READ:
        return None
    seen: dict[str, bool] = {}
    for line in lines[:-1]:
        state, _, path = line.partition(" ")
        if state in (FILE_PRESENT, FILE_ABSENT):
            seen[path] = state == FILE_PRESENT
    if set(seen) != set(paths):
        return None
    return seen


def runs_command() -> str:
    """The ``sh -c`` line that runs the executions read in the agent container."""
    args = " ".join(shlex.quote(a) for a in [COMPLETED_MARKER, EXECUTIONS_DB, DELIVERY_JOB_ID, str(MAX_RUNS), RUNS_READ])
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_RUNS_SCRIPT)} {args}'
    )


def read_delivery_runs(shell: Callable[[str, float], str], timeout: float) -> dict[str, Any] | None:
    """The claim marker's mtime and the delivery runs that span it, or ``None`` if the read failed.

    A ``"marker"`` of ``None`` means there is no marker. An ``"error"``
    is a marker that could not be stat'd, the store's sqlite failure, or a
    run timestamp that does not parse, read from a pod that answered. ``shell`` is
    :func:`agent_shell`, a parameter so the tests can fake it.
    """
    reply = shell(runs_command(), timeout)
    marker = reply.rfind(RUNS_READ)
    if marker < 0:
        return None
    try:
        parsed = json.loads(reply[marker + len(RUNS_READ) :])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("runs"), list):
        return None
    return parsed


def raw_command() -> str:
    """The ``sh -c`` line that parses the raw report in the sandbox with the sandbox's parser."""
    args = " ".join(
        shlex.quote(a) for a in [RAW_FILE, PARSER_DIR, PARSER_MODULE, str(MAX_PARSER_ERRORS), RAW_READ]
    )
    return f"{SANDBOX_PYTHON} -c {shlex.quote(_RAW_SCRIPT)} {args}"


def _payload(reply: str, sentinel: str) -> dict[str, Any] | None:
    # The sentinel's own line, not its last occurrence: the JSON after it is
    # one line that can carry model-written titles, and json.dumps escapes any
    # newline in them, so no title can forge a line of its own.
    lines = reply.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == sentinel), None)
    if start is None:
        return None
    try:
        parsed = json.loads("\n".join(lines[start + 1 :]))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def read_raw_block(shell: Callable[[str, float], str], timeout: float) -> dict[str, Any] | None:
    """What the sandbox's parser makes of the raw report, or ``None`` if the read failed.

    ``"raw"`` is ``absent``, ``unreadable`` or ``present``; a present file
    carries ``"items"`` or the parser's ``"code"`` and ``"errors"``. An
    ``"error"`` is a parser that could not be imported. ``shell`` is
    :func:`sandbox_shell`, a parameter so the tests can run it locally.
    """
    return _payload(shell(raw_command(), timeout), RAW_READ)


def raw_text_command() -> str:
    """The ``sh -c`` line that prints a sentinel, then the raw report's text if there is one."""
    return (
        f'f={shlex.quote(RAW_FILE)}; if [ -e "$f" ] || [ -L "$f" ]; then echo {RAW_TEXT_PRESENT}; '
        f'head -c {MAX_RAW_BYTES + 1} "$f"; else echo {RAW_TEXT_ABSENT}; fi'
    )


def _section(lines: list[str], heading: str) -> list[str] | None:
    """The lines under ``heading`` up to the next ``## `` heading, or ``None`` when it is
    absent or does not end inside the read."""
    start = next((i for i, line in enumerate(lines) if line.strip() == heading), None)
    if start is None:
        return None
    for end in range(start + 1, len(lines)):
        if lines[end].startswith("## "):
            return lines[start + 1 : end]
    return None


def cluster_identity(obj: dict[str, Any]) -> tuple[str, str, str]:
    """The (project, location, cluster) triple of a Coverage row, a roster entry,
    a Gaps-line match or a finding line; a missing field is the empty string."""
    return tuple(str(obj.get(f) or "").strip() for f in IDENTITY_FIELDS)  # type: ignore[return-value]


def parse_raw_coverage(text: str, truncated: bool = False) -> dict[str, Any]:
    """The Coverage rows and the per-cluster gap lines of a raw report.

    ``"rows"`` is each Coverage row's cluster, project, location and card, or
    ``None`` with ``"error"`` when the table is missing, malformed, or (for a
    ``truncated`` read) does not end inside the text. ``"sweep_audited"`` and
    ``"unreported"`` are the ``[project, location, cluster]`` triples the Gaps list names
    as audited by the sweep itself and as never reported on. ``"finding_order"`` is the
    triple of every findings-block line, in file order.
    """
    lines = text.splitlines()
    out: dict[str, Any] = {
        "rows": None, "sweep_audited": [], "unreported": [], "error": None,
        "finding_counts": [], "finding_order": [], "findings_block": FINDINGS_BLOCK_ABSENT,
    }
    coverage = _section(lines, COVERAGE_HEADING)
    if coverage is None:
        if truncated:
            out["error"] = f"the read stopped at {MAX_RAW_BYTES} bytes before the {COVERAGE_HEADING!r} table ended"
        else:
            out["error"] = f"there is no {COVERAGE_HEADING!r} section ending in a further heading"
        return out
    table = [[c.strip() for c in line.strip().strip("|").split("|")] for line in coverage if line.strip().startswith("|")]
    if len(table) < 2 or any(col not in table[0] for col in COVERAGE_COLUMNS):
        out["error"] = f"the {COVERAGE_HEADING!r} table has no header naming {list(COVERAGE_COLUMNS)}"
        return out
    at = {col: table[0].index(col) for col in COVERAGE_COLUMNS}
    rows = []
    for cells in table[2:]:
        if len(cells) != len(table[0]):
            out["error"] = f"a {COVERAGE_HEADING!r} row has {len(cells)} cells, not {len(table[0])}: {cells}"
            return out
        rows.append({col.lower(): cells[i] for col, i in at.items()})
    out["rows"] = rows
    gaps = _section(lines, GAPS_HEADING) or []
    for line in gaps:
        for field, pattern in (("sweep_audited", SWEEP_AUDITED_RE), ("unreported", UNREPORTED_RE)):
            m = re.match(pattern, line.strip())
            if m:
                out[field].append(list(cluster_identity(m.groupdict())))
    counts: dict[tuple[str, str, str], int] = {}
    opened = next((i for i, line in enumerate(lines) if line.strip() == FINDINGS_FENCE_OPEN), None)
    if opened is None and truncated:
        # The block sits at the end of the file; a read that stopped before its
        # fence says nothing about the lines it holds.
        out["findings_block"] = FINDINGS_BLOCK_CUT
    if opened is not None:
        # Cut until the closing fence is seen, whether the read was capped or the file ends inside the block.
        out["findings_block"] = FINDINGS_BLOCK_CUT
        for line in lines[opened + 1 :]:
            if line.strip() == FINDINGS_FENCE_CLOSE:
                out["findings_block"] = FINDINGS_BLOCK_PRESENT
                break
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                key = cluster_identity(item)
                counts[key] = counts.get(key, 0) + 1
                out["finding_order"].append(list(key))
    out["finding_counts"] = [[*key, n] for key, n in sorted(counts.items())]
    return out


def read_raw_coverage(shell: Callable[[str, float], str], timeout: float) -> dict[str, Any] | None:
    """The raw report's Coverage rows and per-cluster gap lines, or ``None`` if the read failed.

    ``"raw"`` is ``absent`` or ``present``; a present file carries what
    :func:`parse_raw_coverage` makes of it. ``shell`` is :func:`sandbox_shell`,
    a parameter so the tests can run it locally.
    """
    reply = shell(raw_text_command(), timeout)
    marker = reply.find(RAW_TEXT_PRESENT)
    if marker < 0:
        if reply.strip() == RAW_TEXT_ABSENT:
            return {
                "raw": "absent", "rows": None, "sweep_audited": [], "unreported": [], "error": None,
                "finding_counts": [], "finding_order": [], "findings_block": FINDINGS_BLOCK_ABSENT,
            }
        return None
    text = reply[marker + len(RAW_TEXT_PRESENT) :].lstrip("\n")
    truncated = len(text.encode("utf-8", errors="replace")) > MAX_RAW_BYTES
    return {"raw": "present", **parse_raw_coverage(text, truncated)}


def handoff_command() -> str:
    """The ``sh -c`` line that reads the sweep's hand-off off the agent's board."""
    args = " ".join(
        shlex.quote(a)
        for a in [
            DATA_ROOT,
            BOARD_FILE,
            HANDOFF_READ,
            SCAN_MARKER,
            CLUSTER_KEY_PREFIX,
            PRIORITIZE_KEY,
            PRIORITIZE_ASSIGNEE,
            PRIORITIZE_TITLE_WORD,
            HANDOFF_MODULE_DIR,
            HANDOFF_MODULE,
        ]
    )
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_HANDOFF_SCRIPT)} {args}'
    )


def read_handoff_board(shell: Callable[[str, float], str], timeout: float) -> dict[str, Any] | None:
    """The sweep, its cluster cards and the ranking cards, or ``None`` if the read failed.

    An ``"error"`` is no sweep marker, a sweep the board does not know, or a
    board that cannot be queried, read from a pod that answered. ``shell`` is
    :func:`agent_shell`, a parameter so the tests can run it locally.
    """
    parsed = _payload(shell(handoff_command(), timeout), HANDOFF_READ)
    if parsed is None or not isinstance(parsed.get("clusters"), list):
        return None
    return parsed


def scored_command() -> str:
    """The ``sh -c`` line that reads the report and scores the batch in the sandbox."""
    args = " ".join(
        shlex.quote(a)
        for a in [
            ITEMS_FILE,
            SCORES_FILE,
            DELIVERED_FILE,
            REPORT_FILE,
            PARSER_DIR,
            PARSER_MODULE,
            str(MAX_REPORT_BYTES),
            str(MAX_PARSER_ERRORS),
            SCORED_READ,
            ",".join(SCORED_ROW_FIELDS),
        ]
    )
    return f"{SANDBOX_PYTHON} -c {shlex.quote(_SCORED_SCRIPT)} {args}"


def read_scored_report(shell: Callable[[str, float], str], timeout: float) -> dict[str, Any] | None:
    """The report and the batch's scored rows, or ``None`` if the read failed.

    ``"report"`` is ``delivered``, ``written`` (not yet delivered), ``absent``
    or ``unreadable``, with its text in ``"text"``. ``"rows"`` holds each
    finding's identity and severity, with its ``"item_key"`` and
    ``"rolled_up"`` from the sandbox's queue module, or is ``None`` with ``"errors"`` saying
    why the batch could not be scored. An ``"error"`` is a scorer that could
    not be imported. ``shell`` is :func:`sandbox_shell`, a parameter so the
    tests can run it locally.
    """
    parsed = _payload(shell(scored_command(), timeout), SCORED_READ)
    if parsed is None or "rows" not in parsed:
        return None
    return parsed
