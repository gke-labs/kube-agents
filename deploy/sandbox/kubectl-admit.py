#!/usr/bin/env python3
"""Admit a large `kubectl get` only when the shell has the memory for it.

`/usr/local/bin/kubectl` execs this with the session's arguments. A `get` across the
cluster (`-A`, or a cluster-scoped kind) is charged the peak memory that the cost table
(`kubectl-costs.json`) lists for it, in the install's sizing tier: its command key's
entry, else the sum of its kinds' entries, else the tier's `other` figure. Everything
else (other verbs, one namespace, named objects, watches, `--raw`) runs unchanged; the
memory guard bounds it. Nothing is queried or estimated at run time: the table is
written ahead of time by the cost profiler, which runs each command alone against the
tier's reference cluster; `.agents/skills/update-kubectl-cost-table` gives the procedure.
A command charged `other` is recorded in the event log, so the next profile run can add it.

The charge is booked as a reservation: a file named by this process's pid in a directory
every session user shares, written atomically under an exclusive lock, so two large
reads cannot both see free memory and both start. The free budget is the memory guard's
high watermark, less what is in use outside admitted reads, less every reservation at
full size. A read that fits runs as a child, and its reservation lasts until the child
exits. A read that does not fit now waits up to `ADMIT_WAIT_SECONDS`, then fails with
exit 75. A read larger than one read may ever take fails at once with exit 3. Both print
a `capacity:` reason with the alternatives. A read with a label or field selector narrows
by an amount no table knows, so it is never refused for its size: it reserves what is free,
up to its charge, and waits like any read only while nothing is free.

Every command that reads objects (`SLOTTED_VERBS`; not a watch or `logs -f`) also takes a
slot for as long as it runs, the charged reads and those that pass through alike: the
shell runs at most one read's capacity / (`SLOT_BYTES` + `WAITER_BYTES`) such commands at
once, and as many may wait. A command that finds the slots full waits, then fails with exit
75; one that finds the queue full too, or cannot take the lock, fails at once.
A command that passes through keeps its pid across the exec, so its slot lasts exactly as
long as kubectl does.

The admission is advisory: a session can run `/usr/local/libexec/kubectl` directly, and
the memory guard (`shell-memory-guard`) is the boundary that holds either way. Any error
in this admission runs the command unchanged. A lock it cannot take within
`LOCK_WAIT_SECONDS` is not an error: the command is refused with exit 75.

A session pod, and a profile worker routed through kube-proxy (both a2a/Dockerfile.worker; the
worker at the default tier, as the operator names it none), runs this same admission with three
settings from its environment: `KUBECTL_ADMIT_RUN_DIR` for the state, `KUBECTL_ADMIT_GUARD_PATH` for the guard
(loaded as a library; no guard runs there), and `KUBECTL_ADMIT_ON_BUSY=run`. With `run`, every
command the sandbox refuses with exit 75 (slots full, queue full, lock busy, charge not fitting
by the deadline, no process to spawn) runs instead, unslotted, as kubectl ran there before the
admission, and the event log records it as `ran-busy`. It first waits as it would in the
sandbox: up to `ADMIT_WAIT_SECONDS` for a slot or for its charge to fit, or up to
`LOCK_WAIT_SECONDS` for the lock; a flood runs at once. Only exit 3 is still a refusal. The tier
is the tier file's when there is one, else `KUBEAGENTS_KUBECTL_COST_TIER` if it is a plain
lowercase name, else `default`. Unset, each is the sandbox's.
"""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
import signal
import sys
import time

# json and subprocess each import re, about 40 ms together under gVisor, and a command that
# passes through needs neither: load_slow_path() binds them once the command is slotted.
json = subprocess = None

# The sandbox's layout is the default. A session pod (a2a/Dockerfile.worker) runs the same
# admission with these overridden: its guard is named explicitly, its state lives in a
# directory the session user owns, and its tier comes from the environment, since nothing
# writes a root-owned tier file there. The admission is advisory either way (the docstring).
RUN_DIR_ENV = "KUBECTL_ADMIT_RUN_DIR"
GUARD_PATH_ENV = "KUBECTL_ADMIT_GUARD_PATH"
ON_BUSY_ENV = "KUBECTL_ADMIT_ON_BUSY"
TIER_ENV = "KUBEAGENTS_KUBECTL_COST_TIER"
DEFAULT_RUN_DIR = "/run/kube-agents-sandbox"
DEFAULT_GUARD_PATH = "/usr/local/libexec/shell-memory-guard"
# What a command still waiting at ADMIT_WAIT_SECONDS does: `refuse` (exit 75) in the sandbox;
# `run` on a session pod, where kubectl ran unadmitted before, so the admission adds no
# refusal there but the one for a read larger than one read may ever take.
ON_BUSY_REFUSE = "refuse"
ON_BUSY_RUN = "run"
TIER_MAX_CHARS = 32
TIER_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def env_path(environ, name: str, default: str) -> str:
    """An absolute path from the environment, else the default."""
    value = environ.get(name, "")
    return value if value.startswith("/") else default


def env_on_busy(environ) -> str:
    return ON_BUSY_RUN if environ.get(ON_BUSY_ENV, "").strip().lower() == ON_BUSY_RUN else ON_BUSY_REFUSE


def plain_tier(value: str | None) -> str | None:
    """A tier name as deploy/sandbox/entrypoint.sh accepts it (a lowercase letter, then
    lowercase letters, digits and hyphens; the operator caps it at 32), else None."""
    value = (value or "").strip()
    if not value or len(value) > TIER_MAX_CHARS or not value[0].isalpha() or not set(value) <= TIER_CHARS:
        return None
    return value


KUBECTL_NEXT = "/usr/local/libexec/kubectl"
GUARD_PATH = env_path(os.environ, GUARD_PATH_ENV, DEFAULT_GUARD_PATH)
COST_TABLE = "/usr/local/share/kube-agents/kubectl-costs.json"
RUN_DIR = env_path(os.environ, RUN_DIR_ENV, DEFAULT_RUN_DIR)
ON_BUSY = env_on_busy(os.environ)
TIER_FILE = f"{RUN_DIR}/kubectl-cost-tier"
LIMIT_FILE = f"{RUN_DIR}/memory-limit-bytes"
STATE_DIR = f"{RUN_DIR}/kubectl-admission"
LEDGER_DIR = f"{STATE_DIR}/reservations"
LEDGER_LOCK = f"{STATE_DIR}/ledger.lock"
SLOT_DIR = f"{STATE_DIR}/slots"
WAIT_DIR = f"{STATE_DIR}/waiting"
EVENTS_LOG = f"{STATE_DIR}/events.log"
DEFAULT_TIER = "default"
CLUSTER_SCOPE = "cluster"
NAMESPACE_SCOPE = "namespace"
OBJECT_SCOPE = "object"
MIB = 1024 * 1024
# Memory the shell keeps for everything that is not an admitted read: sshd, terminals,
# scripts. One read may take at most the guard's watermark less this.
SHELL_FLOOR_BYTES = 256 * MIB
# The limit a pod's own run directory (a session or profile worker pod, never the shell
# sandbox) is admitted against when no limit can be read (#8100): no limit file, no
# SANDBOX_MEMORY_LIMIT_BYTES, and no cgroup limit the guard trusts, as under gVisor, whose
# cgroup v1 limit is the sandbox's whole memory. Below every shipped session pod limit, so a
# pod whose limit never reached the admission refuses the large reads rather than running
# them into its own OOM kill.
FAIL_CLOSED_LIMIT_BYTES = 1024 * MIB
# kubectl decodes the full objects for these outputs (`-o name` included); the plain
# table is built by the API server and costs about a third as much.
HEAVY_FORMATS = ("json", "yaml", "jsonpath", "custom-columns", "go-template", "template", "name")
# A command that reads objects takes a slot for as long as it runs: a burst of commands each
# under the guard's size floor, all growing at once, outruns any per-process rule. The shell
# takes one read's capacity / (SLOT_BYTES + WAITER_BYTES) of them at once, and at least MIN_SLOTS.
SLOT_BYTES = 96 * MIB
MIN_SLOTS = 4
# Every waiting command is a live process holding memory the guard never stops (each is far
# under its floor), so the queue has a hard size too: as many may wait as may run, and each
# pair of slot and place in the queue is charged SLOT_BYTES + WAITER_BYTES of the one read's
# capacity. Past that, a command is refused at once, before it takes the lock.
WAITER_BYTES = 16 * MIB
# The verbs whose list the cost table charges.
LISTING_VERBS = ("get", "describe")
# Only verbs that decode objects take a slot. Local verbs read none, and a session holds a
# stream (`exec`, `attach`, `logs -f`, `rollout status`, `wait`) open as long as it likes, so a
# slot there would let a few open streams refuse every other session's reads.
SLOTTED_VERBS = ("get", "describe", "events", "top", "logs", "diff", "apply", "delete", "api-resources")
FOLLOW_FLAGS = ("-f", "--follow")
ADMIT_WAIT_SECONDS = 30.0
ADMIT_POLL_SECONDS = 0.5
# How long to wait for the ledger lock before the command is refused with exit 75: a
# session that holds the lock must not stall every other session's reads.
LOCK_WAIT_SECONDS = 5.0
REFUSED_NOW = 3
REFUSED_BUSY = 75  # EX_TEMPFAIL
SIGNAL_EXIT_BASE = 128
SHARED_FILE_MODE = 0o644  # reservations are read by every session user
# The event log lives on the memory-backed /run; past this size it records nothing more.
EVENTS_LOG_MAX_BYTES = 1024 * 1024
TEMP_SUFFIX = ".tmp"
FALSE_VALUES = ("false", "0", "f")
# Short value flags kubectl also takes glued to their value (`-ojson`, `-lapp=x`, `-nteam`).
# The shorthands that take a value. pflag reads a short cluster left to right: each letter
# before the first of these is a boolean flag (`-Ao json` is `-A -o json`), and that one takes
# the rest of the word, or the next word when nothing is left (`-Aojson`, `-nteam`).
SHORT_VALUE_FLAGS = frozenset("olnLcfksv")
# The long spellings of the shorthands the admission reads. kubectl takes both spellings as one
# flag, and the later occurrence wins, so parse() files both under the shorthand.
LONG_FLAG_SHORTHANDS = {"--all-namespaces": "-A", "--selector": "-l", "--output": "-o", "--watch": "-w",
                        "--filename": "-f", "--kustomize": "-k", "--help": "-h"}
PROC_ROOT = "/proc"
# The guard's module once loaded; `rss` reads processes through it.
GUARD = None
# kind (every spelling) -> (canonical name, cluster-scoped)
KINDS: dict[str, tuple[str, bool]] = {}
for _names, _cluster in (
    (("pods", "pod", "po"), False),
    (("nodes", "node", "no"), True),
    (("events", "event", "ev"), False),
    (("services", "service", "svc"), False),
    (("configmaps", "configmap", "cm"), False),
    (("secrets", "secret"), False),
    (("endpoints", "ep"), False),
    (("serviceaccounts", "serviceaccount", "sa"), False),
    (("persistentvolumeclaims", "persistentvolumeclaim", "pvc"), False),
    (("persistentvolumes", "persistentvolume", "pv"), True),
    (("namespaces", "namespace", "ns"), True),
    (("deployments", "deployment", "deploy"), False),
    (("statefulsets", "statefulset", "sts"), False),
    (("daemonsets", "daemonset", "ds"), False),
    (("replicasets", "replicaset", "rs"), False),
    (("jobs", "job"), False),
    (("cronjobs", "cronjob", "cj"), False),
    (("networkpolicies", "networkpolicy", "netpol"), False),
    (("roles", "role"), False),
    (("rolebindings", "rolebinding"), False),
    (("clusterroles", "clusterrole"), True),
    (("clusterrolebindings", "clusterrolebinding"), True),
):
    for _n in _names:
        KINDS[_n] = (_names[0], _cluster)
# What `kubectl get all` lists.
ALL_KINDS = ("pods", "services", "deployments", "replicasets", "statefulsets", "daemonsets", "jobs", "cronjobs")
# Where a canonical kind's collection lives, for the count the refusal suggests.
API_GROUP_PATHS = {"deployments": "/apis/apps/v1", "statefulsets": "/apis/apps/v1", "daemonsets": "/apis/apps/v1",
                   "replicasets": "/apis/apps/v1", "jobs": "/apis/batch/v1", "cronjobs": "/apis/batch/v1",
                   "networkpolicies": "/apis/networking.k8s.io/v1", "roles": "/apis/rbac.authorization.k8s.io/v1",
                   "rolebindings": "/apis/rbac.authorization.k8s.io/v1",
                   "clusterroles": "/apis/rbac.authorization.k8s.io/v1",
                   "clusterrolebindings": "/apis/rbac.authorization.k8s.io/v1"}
CORE_API_PATH = "/api/v1"
CORE_VERSION = "v1"
UNKNOWN_COLLECTION = "/apis/<group>/<version>/<kind>"
VALUE_FLAGS = {"-n", "--namespace", "--context", "--kubeconfig", "-l", "--selector", "-o", "--output",
               "--field-selector", "--request-timeout", "--chunk-size", "--sort-by", "-L", "--label-columns",
               "--cluster", "--user", "--server", "-s", "--token", "--template", "--as", "--as-group", "--as-uid",
               "--certificate-authority", "--client-certificate", "--client-key", "--tls-server-name",
               "--username", "--password", "-v", "--v", "--raw", "--subresource", "--timeout", "--cache-dir",
               "--profile", "--profile-output", "-f", "--filename", "-c", "--container", "-k", "--kustomize",
               "--log-flush-frequency", "--vmodule", "--kuberc", "--since", "--since-time", "--tail",
               "--limit-bytes", "--max-log-requests", "--pod-running-timeout", "--grace-period", "--for",
               "--field-manager", "--cascade", "--replicas", "--image", "--port", "--type", "--proxy-url"}
SLOT_ALTERNATIVES = "Options: wait for the commands already running to finish and retry, or run fewer at once."
ALTERNATIVES = ("Options: to count, ask the API server for one item and read the rest from its metadata: "
                "`kubectl get --raw '{collection}?limit=1'` returns one item, and the total is that 1 plus "
                "`metadata.remainingItemCount`; to read the objects, read one namespace at a time (`kubectl get ns "
                "-o name`, then `kubectl get {kinds} -n <namespace>` for each, handling each before the next); a "
                "selector helps only when it matches few objects; or ask for a batch of at most 10 clusters.")


def parse(argv: list[str]) -> dict:
    """The parts of a kubectl command line the admission needs."""
    words, flags, i = [], {}, 0
    while i < len(argv):
        w = argv[i]
        if w.startswith("-") and not w.startswith("--") and len(w) > 2:
            for j in range(1, len(w)):
                name, rest = "-" + w[j], w[j + 1:]
                if rest.startswith("="):
                    flags.setdefault(name, []).append(rest[1:])
                    break
                if w[j] in SHORT_VALUE_FLAGS:
                    if not rest:
                        rest = argv[i + 1] if i + 1 < len(argv) else ""
                        i += 1
                    flags.setdefault(name, []).append(rest)
                    break
                flags.setdefault(name, []).append("true")
        elif w.startswith("-") and w != "-":
            name, eq, value = w.partition("=")
            if name in VALUE_FLAGS and not eq:
                value = argv[i + 1] if i + 1 < len(argv) else ""
                i += 1
            flags.setdefault(LONG_FLAG_SHORTHANDS.get(name, name), []).append(
                value if (eq or name in VALUE_FLAGS) else "true")
        else:
            words.append(w)
        i += 1

    def last(name: str) -> str | None:
        return flags[name][-1] if name in flags else None

    def on(name: str) -> bool:
        value = last(name)
        return value is not None and value.lower() not in FALSE_VALUES

    return {
        "verb": words[0] if words else "",
        "args": words[1:],
        "all_namespaces": on("-A"),
        "selector": bool(last("-l") or last("--field-selector")),
        "output": last("-o") or "",
        "raw": last("--raw") is not None,
        "watch": on("-w") or on("--watch-only"),
        "files": last("-f") is not None or last("-k") is not None,
        "sort_by": last("--sort-by") or "",
        "help": on("-h"),
    }


def canonical(kind: str) -> str:
    """A kind's canonical plural (`pods.v1`, `deployments.apps` and `pod/name` included), else itself.

    A group suffix counts only when it is the kind's own group: `pods.metrics.k8s.io` is
    PodMetrics, not the Pod list, and is charged as the unknown kind it is."""
    base = kind.lower().split("/", 1)[0]
    if base in KINDS:
        return KINDS[base][0]
    head, _, suffix = base.partition(".")
    if head not in KINDS:
        return base
    name = KINDS[head][0]
    group = API_GROUP_PATHS[name].split("/")[2] if name in API_GROUP_PATHS else ""
    own = {group, f"{CORE_VERSION}.{group}"} if group else {CORE_VERSION}
    return name if suffix in own else base


def kinds_of(cmd: dict) -> list[str] | None:
    """The canonical kinds a `get` or a `describe` lists, or None when the call is not a list."""
    if cmd["verb"] not in LISTING_VERBS or cmd["raw"] or cmd["watch"] or cmd["files"] or not cmd["args"]:
        return None
    out: list[str] = []
    for k in cmd["args"][0].split(","):
        out += list(ALL_KINDS) if k.lower() == "all" else [canonical(k)]
    return sorted(set(out))


def heavy(output: str) -> bool:
    return output.split("=", 1)[0].lower().startswith(HEAVY_FORMATS)


def scope_of(cmd: dict, kinds: list[str]) -> str:
    if len(cmd["args"]) > 1 or "/" in cmd["args"][0]:
        return OBJECT_SCOPE
    clustered = {name for name, cluster in KINDS.values() if cluster}
    if cmd["all_namespaces"] or all(k in clustered for k in kinds):
        return CLUSTER_SCOPE
    return NAMESPACE_SCOPE


def full_objects(cmd: dict) -> bool:
    """Whether kubectl holds every object: an object output, a `describe` (it reads the list as
    `get` does, then describes each), or `--sort-by` (the Table request then carries each object)."""
    return cmd["verb"] == "describe" or bool(cmd["sort_by"]) or heavy(cmd["output"])


def command_key(cmd: dict) -> str | None:
    """The cost table's key: `get <kinds> <cluster|namespace|object> <json|table>`, or None if not a list.
    A `describe` is keyed as the `get` of the same kinds in full objects."""
    kinds = kinds_of(cmd)
    if not kinds:
        return None
    return f"get {','.join(kinds)} {scope_of(cmd, kinds)} {'json' if full_objects(cmd) else 'table'}"


def cost(table: dict, tier: str, cmd: dict) -> tuple[int, bool]:
    """(bytes, listed) for a list: its key's entry, else the sum of its kinds' entries, else `other`.
    A table read of a kind with no table entry is charged that kind's full-object entry, its
    upper bound, rather than `other`."""
    column = table.get("tiers", {}).get(tier) or table.get("tiers", {}).get(DEFAULT_TIER, {})
    commands = column.get("commands", {})
    key = command_key(cmd)
    entry = commands.get(key) or commands.get(key.rsplit(" ", 1)[0] + " json")
    if entry is not None:
        return int(entry["peak_mib"]) * MIB, True
    kinds = kinds_of(cmd) or []
    suffix = " ".join(key.rsplit(" ", 2)[1:])  # scope and format
    scope = suffix.split(" ", 1)[0]
    listed = 0
    for k in kinds:
        entry = commands.get(f"get {k} {suffix}") or commands.get(f"get {k} {scope} json")
        listed += int(entry["peak_mib"]) if entry else 0
    if listed:
        return listed * MIB, True
    return int(column.get("other", {}).get("peak_mib", 0)) * MIB, False


def max_cost(table: dict, tier: str) -> int:
    """The most cost() can return on this tier for any argv, in bytes. cost() returns one entry
    (its key's), or `other`, or a sum over distinct kinds, one entry each, all of one scope and
    format; such a sum can only pick up the single-kind entries (`get <kind> ...`, no comma), the
    format's own where the table has one, else the scope's json. So the bound is the largest of
    the largest entry, `other`, and, per scope and format, that sum over every single-kind entry.
    The session wrapper's fast path (kubectl_session_fastpath.py) rests on this: change it with
    cost()."""
    column = table.get("tiers", {}).get(tier) or table.get("tiers", {}).get(DEFAULT_TIER, {})
    commands = column.get("commands", {})
    best = max([int(e["peak_mib"]) for e in commands.values()] + [int(column.get("other", {}).get("peak_mib", 0))])
    singles: dict[str, set[str]] = {}  # scope -> kinds with an entry there
    for key in commands:
        parts = key.split(" ")
        if len(parts) == 4 and parts[0] == "get" and "," not in parts[1]:
            singles.setdefault(parts[2], set()).add(parts[1])
    for scope, kinds in singles.items():
        for fmt in ("json", "table"):
            total = 0
            for k in kinds:
                entry = commands.get(f"get {k} {scope} {fmt}") or commands.get(f"get {k} {scope} json")
                total += int(entry["peak_mib"]) if entry else 0
            best = max(best, total)
    return best * MIB


def collection(kinds: list[str]) -> str:
    """The API path of the first kind, for a count by `?limit=1`."""
    name = kinds[0] if kinds else ""
    if name not in {n for n, _cluster in KINDS.values()}:
        return UNKNOWN_COLLECTION
    return f"{API_GROUP_PATHS.get(name, CORE_API_PATH)}/{name}"


def load_guard(path: str):
    """The memory guard's module, for its memory figure and watermark: one formula for both."""
    loader = importlib.machinery.SourceFileLoader("shell_memory_guard", path)
    spec = importlib.util.spec_from_loader("shell_memory_guard", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def write_shared(path: str, record: dict) -> None:
    """Write a JSON file every session user can read, atomically: a reader sees the old or the new, never half."""
    temp = f"{path}{TEMP_SUFFIX}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SHARED_FILE_MODE)
    try:
        os.fchmod(fd, SHARED_FILE_MODE)  # the session's umask must not narrow it
        os.write(fd, json.dumps(record).encode())
    finally:
        os.close(fd)
    os.replace(temp, path)


def rss(pid: int) -> int:
    """A process's memory as the guard counts it (anonymous plus shared), so the two figures agree."""
    proc = GUARD.process(PROC_ROOT, str(pid)) if GUARD else None
    return proc[2] if proc else 0


def alive(pid: int) -> bool:
    """Whether a process exists; a permission error means it does, under another user."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def live_reservations(ledger_dir: str) -> list[dict]:
    """Every reservation whose wrapper still runs; a dead one is skipped (and removed where permitted)."""
    out = []
    for name in os.listdir(ledger_dir):
        path = os.path.join(ledger_dir, name)
        if not name.isdecimal() or not alive(int(name)):
            if not name.endswith(TEMP_SUFFIX):
                try:
                    os.unlink(path)
                except OSError:
                    pass
            continue
        try:
            out.append(json.loads(read(path) or "{}"))
        except ValueError:
            continue
    return out


def free_budget(high: int, used: int, reservations: list[dict], rss_of=None) -> int:
    """The watermark less memory in use outside admitted reads, less every reservation at full size."""
    rss_of = rss_of or rss
    held = sum(min(rss_of(r["child"]), r["bytes"]) for r in reservations if r.get("child"))
    return high - max(used - held, 0) - sum(r.get("bytes", 0) for r in reservations)


def log(record: dict) -> None:
    """One line in the event log, never a command line (it can hold a token); nothing past its size cap."""
    try:
        if os.path.exists(EVENTS_LOG) and os.path.getsize(EVENTS_LOG) >= EVENTS_LOG_MAX_BYTES:
            return
        with open(EVENTS_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), "uid": os.getuid(), **record}) + "\n")
    except OSError:
        pass


def pass_through(argv: list[str]) -> None:
    """Run kubectl in this process as if the admission were not there."""
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it; a pipe reader closing must end kubectl
    os.execv(KUBECTL_NEXT, [KUBECTL_NEXT, *argv])


def exit_code(rc: int) -> int:
    return SIGNAL_EXIT_BASE - rc if rc < 0 else rc


def advice(cmd: dict) -> str:
    kinds = kinds_of(cmd) or []
    return ALTERNATIVES.format(kinds=cmd["args"][0], collection=collection(kinds))


def run(argv: list[str], reservation: dict, cmd: dict) -> int:
    """Run kubectl as a child under the reservation. Nothing after the spawn may raise: the
    caller's fail-open path would run the command a second time."""
    child = subprocess.Popen([KUBECTL_NEXT, *argv])
    path = os.path.join(LEDGER_DIR, str(os.getpid()))
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda s, _f: child.send_signal(s))
        write_shared(path, {**reservation, "child": child.pid})
    except (OSError, ValueError):
        pass  # the reservation stays at its full size without the child's pid
    rc = child.wait()
    try:
        os.unlink(path)
    except OSError:
        pass
    if rc == -signal.SIGKILL:
        sys.stderr.write(f"capacity: this read was stopped (SIGKILL), most likely by the shell's memory guard "
                         f"because the shell reached its memory limit; the install cannot take it now. "
                         f"{advice(cmd)}\n")
    return exit_code(rc)


class LockTimeout(Exception):
    pass


def _lock_timeout(_signum, _frame):
    raise LockTimeout


def take_lock(lock) -> bool:
    """Wait for the ledger lock in the kernel, not by polling, for at most LOCK_WAIT_SECONDS.

    An alarm that lands after flock returns reads as a timeout; the caller closes the file,
    which releases the lock, and refuses the command."""
    previous = signal.signal(signal.SIGALRM, _lock_timeout)
    try:
        try:
            signal.setitimer(signal.ITIMER_REAL, LOCK_WAIT_SECONDS)
            fcntl.flock(lock, fcntl.LOCK_EX)
            return True
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except LockTimeout:
        return False
    finally:
        signal.signal(signal.SIGALRM, previous)


def max_slots(high: int) -> int:
    """How many kubectl commands the shell runs at once, and how many may wait: one read's
    capacity, from the container's limit, in pairs of SLOT_BYTES and WAITER_BYTES."""
    return max(MIN_SLOTS, (high - SHELL_FLOOR_BYTES) // (SLOT_BYTES + WAITER_BYTES))


def count_alive(directory: str) -> int:
    """Entries whose pid still runs, read without the lock and without removing anything."""
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    return sum(1 for name in names if name.isdecimal() and alive(int(name)))


def unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def refuse_flood(running: int, waiting: int, tier: str, key) -> int:
    sys.stderr.write(f"capacity: the shell is already running {running} kubectl commands and {waiting} more are "
                     f"waiting, the most it takes; the install cannot take this one now. {SLOT_ALTERNATIVES}\n")
    log({"event": "refused-flood", "tier": tier, "key": key, "slots": running, "waiting": waiting})
    return REFUSED_BUSY


def unslotted(cmd: dict, argv: list[str]) -> bool:
    """A command that takes no slot and no charge: a local verb, a watch, a stream, a help request."""
    follows = False
    for a in argv:  # the last of `-f`, `--follow` and `--follow=<bool>` wins, as in kubectl
        name, eq, value = a.partition("=")
        if name in FOLLOW_FLAGS:
            follows = not eq or value.lower() not in FALSE_VALUES
    return cmd["verb"] not in SLOTTED_VERBS or cmd["watch"] or cmd["help"] or (cmd["verb"] == "logs" and follows)


def admit(argv: list[str], guard, table: dict, tier: str, limit: int | None) -> int:
    """Run the command if a slot is free and its charge fits, else refuse with a capacity reason."""
    cmd = parse(argv)
    used = guard.memory_in_use()
    if unslotted(cmd, argv) or limit is None or used is None:
        pass_through(argv)
    kinds = kinds_of(cmd)
    charged = bool(kinds) and scope_of(cmd, kinds) == CLUSTER_SCOPE
    gvisor = guard.on_gvisor()
    high = guard.effective_watermark(limit, gvisor, guard.process_count() if gvisor else 0)
    cap = high - SHELL_FLOOR_BYTES
    slots_max = max_slots(high)
    key = command_key(cmd) if charged else None
    need = 0
    if charged:
        need, listed = cost(table, tier, cmd)
        if not listed:
            log({"event": "other", "tier": tier, "key": key})
        if need > cap and not cmd["selector"]:
            sys.stderr.write(f"capacity: `kubectl {cmd['verb']} {cmd['args'][0]}` across this fleet is measured at about "
                             f"{need // MIB} MiB, and the shell can give one read at most {cap // MIB} MiB; "
                             f"the install cannot take this read. {advice(cmd)}\n")
            log({"event": "refused-size", "tier": tier, "key": key, "need": need, "cap": cap})
            return REFUSED_NOW
    # A flood is refused at once and without the lock: every command blocked on it is one more
    # process in memory.
    running, waiting = count_alive(SLOT_DIR), count_alive(WAIT_DIR)
    if running >= slots_max and waiting >= slots_max:
        if ON_BUSY == ON_BUSY_RUN:
            run_busy(argv, "flood", tier, key, slots=running, waiting=waiting)
        return refuse_flood(running, waiting, tier, key)
    deadline = time.monotonic() + ADMIT_WAIT_SECONDS
    mine = str(os.getpid())
    my_wait = os.path.join(WAIT_DIR, mine)
    slots, free, reservations, queued, busy = [], 0, [], False, None
    try:
        while True:
            with open(LEDGER_LOCK, "a", encoding="utf-8") as lock:
                # A command that cannot take the lock is refused, never run unslotted: unslotted
                # commands after a lock timeout are how a starved burst outgrew the shell.
                if not take_lock(lock):
                    if ON_BUSY == ON_BUSY_RUN:
                        busy = "lock"
                        break
                    sys.stderr.write("capacity: the shell is too busy to admit this kubectl command now; the "
                                     f"install cannot take it now. {SLOT_ALTERNATIVES}\n")
                    log({"event": "refused-lock", "tier": tier, "key": key})
                    return REFUSED_BUSY
                slots = live_reservations(SLOT_DIR)
                free, reservations, book = 0, [], 0
                if len(slots) < slots_max:
                    if not charged:
                        write_shared(os.path.join(SLOT_DIR, mine), {"pid": os.getpid()})
                        break
                    reservations = live_reservations(LEDGER_DIR)
                    free = free_budget(high, guard.memory_in_use() or 0, reservations)
                    book = min(need, free) if cmd["selector"] else need
                    if book <= free and (book > 0 or not cmd["selector"]):
                        write_shared(os.path.join(SLOT_DIR, mine), {"pid": os.getpid()})
                        reservation = {"pid": os.getpid(), "bytes": book, "key": key}
                        write_shared(os.path.join(LEDGER_DIR, mine), reservation)
                        break
                if not queued:
                    waiting = len(live_reservations(WAIT_DIR))
                    if waiting >= slots_max:
                        if ON_BUSY == ON_BUSY_RUN:
                            busy = "flood"
                            break
                        return refuse_flood(len(slots), waiting, tier, key)
                    write_shared(my_wait, {"pid": os.getpid()})
                    queued = True
            if time.monotonic() >= deadline:
                if ON_BUSY == ON_BUSY_RUN:
                    busy = "slots" if len(slots) >= slots_max or not charged else "memory"
                    break
                return refuse_full(cmd, slots, slots_max, charged, need, free, reservations, tier, key)
            time.sleep(ADMIT_POLL_SECONDS)
    finally:
        if queued:
            unlink_quietly(my_wait)
    if busy:
        run_busy(argv, busy, tier, key, slots=len(slots), need=need, free=free)
    if not charged:
        pass_through(argv)  # the same pid, so the slot lasts exactly as long as kubectl
    log({"event": "admitted", "tier": tier, "key": key, "need": book, "free": free})
    try:
        return run(argv, reservation, cmd)
    except OSError:
        if ON_BUSY == ON_BUSY_RUN:
            for path in (os.path.join(SLOT_DIR, mine), os.path.join(LEDGER_DIR, mine)):
                unlink_quietly(path)
            run_busy(argv, "spawn", tier, key)
        # No process to start kubectl in: refuse, rather than let the fail-open path run it unslotted.
        sys.stderr.write(f"capacity: the shell could not start this read; the install cannot take it now. "
                         f"{SLOT_ALTERNATIVES}\n")
        log({"event": "refused-spawn", "tier": tier, "key": key})
        return REFUSED_BUSY
    finally:
        for path in (os.path.join(SLOT_DIR, mine), os.path.join(LEDGER_DIR, mine)):
            unlink_quietly(path)


def run_busy(argv: list[str], reason: str, tier: str, key, **detail) -> None:
    """Under ON_BUSY=run, what a command the sandbox would refuse as busy does instead: it runs
    unslotted and unbooked, in this process, as kubectl ran before the admission. The event log
    records it; the session sees nothing."""
    log({"event": "ran-busy", "reason": reason, "tier": tier, "key": key, **detail})
    pass_through(argv)


def refuse_full(cmd, slots, slots_max, charged, need, free, reservations, tier, key) -> int:
    """The refusal after the wait: no slot came free, or the charge never fit."""
    if len(slots) >= slots_max or not charged:
        sys.stderr.write(f"capacity: the shell is already running {len(slots)} kubectl commands, the most it "
                         f"takes at once; the install cannot take this one now. {SLOT_ALTERNATIVES}\n")
        log({"event": "refused-slots", "tier": tier, "key": key, "slots": len(slots)})
    else:
        sys.stderr.write(f"capacity: this read needs about {need // MIB} MiB and the shell has "
                         f"{max(free, 0) // MIB} MiB free beside {len(reservations)} running reads; the "
                         f"install cannot take it now. Retry in a minute, or narrow it. {advice(cmd)}\n")
        log({"event": "refused-busy", "tier": tier, "key": key, "need": need, "free": free})
    return REFUSED_BUSY


def make_state_dirs() -> None:
    """The state directories, under a run directory the environment names. The sandbox's
    entrypoint makes its own as root; a session pod's run directory belongs to its one user,
    so the first command that needs them makes them."""
    for path in (LEDGER_DIR, SLOT_DIR, WAIT_DIR):
        os.makedirs(path, mode=0o700, exist_ok=True)


def load_slow_path() -> None:
    global json, subprocess
    import json
    import subprocess


def pod_limit(guard) -> int | None:
    """The memory limit the admission charges against: the run directory's limit file, else
    the guard's reading. The shell sandbox's guard reads the cgroup only, since its root-owned
    file is the operator's figure and a session there controls its own environment. A pod with
    a run directory of its own (a session or profile worker pod, whose user owns that directory
    and the file in it anyway) also takes SANDBOX_MEMORY_LIMIT_BYTES, which the gateway and the
    operator set from the container's limit through the Downward API, and with no limit at all
    is held to FAIL_CLOSED_LIMIT_BYTES rather than admitting every read (#8100)."""
    text = read(LIMIT_FILE) or ""
    if text.isdecimal() and int(text) > 0:
        return int(text)
    if RUN_DIR == DEFAULT_RUN_DIR:
        return guard.memory_limit({})
    limit = guard.memory_limit(os.environ)
    if limit is None:
        log({"event": "no-limit", "limit": FAIL_CLOSED_LIMIT_BYTES})
        return FAIL_CLOSED_LIMIT_BYTES
    return limit


def main(argv: list[str]) -> int:
    try:
        # Decide a pass-through before loading the guard and the table: most calls are one.
        cmd = parse(argv)
        if unslotted(cmd, argv):
            pass_through(argv)
        load_slow_path()
        global GUARD
        guard = GUARD = load_guard(GUARD_PATH)
        with open(COST_TABLE, encoding="utf-8") as f:
            table = json.load(f)
        tier = read(TIER_FILE) or plain_tier(os.environ.get(TIER_ENV)) or DEFAULT_TIER
        if RUN_DIR != DEFAULT_RUN_DIR:
            make_state_dirs()
        limit = pod_limit(guard)
        return admit(argv, guard, table, tier, limit)
    except Exception as exc:  # noqa: BLE001 -- an admission failure must not block the command
        sys.stderr.write(f"kubectl admission skipped ({type(exc).__name__}: {exc})\n")
        pass_through(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
else:
    load_slow_path()  # imported as a module (the profiler, the tests): every path is available
