#!/usr/bin/env python3
"""DO NOT MERGE: twin-only filter for #7965's diagnostics.

Reads one component's logs (or a pod listing) on stdin and prints only
metadata: fixed fields, fixed message prefixes, and paths with their query
dropped. Presubmit artifacts are public, so nothing free-form is printed: no
error text (it can name an upstream endpoint), no log message bodies, no
argv, no tokens, no command output.

Modes:
  kube-proxy  k8s-api-proxy audit events: time, method, path, cluster, status, outcome.
  broker      the broker's kubectl tool records (time, tier, status, exit code,
              subcommand label, caller pod, duration) and its endpoint-decision
              lines reduced to a constant and a context name.
  adapter     worker-adapter's kube-proxy loopback lines: time, level, a constant
              for the message, path.
  pods        profile worker pods: name, creation time, phase, and whether the
              pod is routed through kube-proxy (KUBE_PROXY_URL set; the mode's value).
"""

import collections
import json
import re
import sys

MAX_ROWS = 4000
# The five list paths collector_run.paged_dump reads, after /clusters/<id>.
WORKLOAD_PATHS = (
    "/apis/apps/v1/deployments",
    "/apis/apps/v1/statefulsets",
    "/apis/apps/v1/daemonsets",
    "/apis/batch/v1/cronjobs",
    "/api/v1/pods",
)
CONTEXT = re.compile(r"gke_[A-Za-z0-9-]+_[A-Za-z0-9-]+_[A-Za-z0-9-]+")
SAFE_WORD = re.compile(r"\A[A-Za-z0-9._:/-]{0,253}\Z")


def records(stream):
    for line in stream:
        start = line.find("{")
        if start < 0:
            continue
        try:
            record = json.loads(line[start:])
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def word(value):
    """A value printed only when it is a plain identifier, else a marker."""
    text = "" if value is None else str(value)
    return text if SAFE_WORD.match(text) else "<dropped>"


def bare_path(value):
    return word(str(value or "").split("?", 1)[0])


def emit(rows, summary):
    for key, count in sorted(summary.items(), key=str):
        print("count", count, json.dumps(key))
    for row in rows[:MAX_ROWS]:
        print(json.dumps(row, sort_keys=True))
    if len(rows) > MAX_ROWS:
        print(f"truncated: {len(rows) - MAX_ROWS} more rows")


def kube_proxy(stream):
    rows, summary = [], collections.Counter()
    for r in records(stream):
        if r.get("msg") != "k8s-api-proxy request":
            continue
        path = bare_path(r.get("path"))
        status = r.get("status_code")
        workload = any(path.endswith(p) for p in WORKLOAD_PATHS)
        if not workload and status != 404:
            continue
        row = {
            "time": word(r.get("time")),
            "method": word(r.get("http_method")),
            "path": path,
            "cluster": word(r.get("cluster")),
            "status": status if isinstance(status, int) else None,
            "outcome": word(r.get("outcome")),
        }
        summary[(row["cluster"], row["status"], row["outcome"])] += 1
        rows.append(row)
    emit(rows, summary)


BROKER_LINES = (
    ("refetch of the provisional kubeconfig for ", "provisional-refetch-failed"),
    ("gke_endpoint is unavailable", "endpoint-module-missing"),
    ("watcher k8s endpoint unresolved", "watcher-endpoint-unresolved"),
)


def broker(stream):
    rows, summary = [], collections.Counter()
    for r in records(stream):
        message = str(r.get("message") or "")
        for prefix, constant in BROKER_LINES:
            if message.startswith(prefix):
                context = CONTEXT.search(message)
                rows.append({"time": word(r.get("timestamp")), "line": constant,
                             "context": context.group(0) if context else None})
                summary[("line", constant)] += 1
                break
        if r.get("event_type") != "tool_execution_audit" or r.get("tool") != "kubectl":
            continue
        row = {
            "time": word(r.get("timestamp")),
            "tier": word(r.get("broker_tier")),
            "broker_pod": word(r.get("broker_pod")),
            "status": word(r.get("status")),
            "exit_code": r.get("exit_code") if isinstance(r.get("exit_code"), int) else None,
            "subcommand": word(r.get("subcommand")),
            "caller_pod": word(r.get("pod")),
            "duration_ms": r.get("duration_ms") if isinstance(r.get("duration_ms"), int) else None,
        }
        if row["status"] != "started":
            summary[(row["caller_pod"], row["status"], row["exit_code"])] += 1
        rows.append(row)
    emit(rows, summary)


ADAPTER_PREFIX = "kube-proxy loopback"


def adapter(stream):
    rows, summary = [], collections.Counter()
    for r in records(stream):
        message = str(r.get("msg") or "")
        if not message.startswith(ADAPTER_PREFIX):
            continue
        # The adapter's own constant text, reduced to identifier characters
        # and cut short, so nothing interpolated could ride along.
        constant = re.sub(r"[^A-Za-z0-9:_-]+", "_", message.split(";", 1)[0])[:100]
        row = {"time": word(r.get("time")), "level": word(r.get("level")), "line": constant}
        if "path" in r:
            row["path"] = bare_path(r.get("path"))
        summary[(row["level"], constant)] += 1
        rows.append(row)
    emit(rows, summary)


def pods(stream):
    try:
        listing = json.load(stream)
    except ValueError as exc:
        print("unreadable:", type(exc).__name__)
        return
    for pod in listing.get("items") or []:
        meta, spec, status = pod.get("metadata") or {}, pod.get("spec") or {}, pod.get("status") or {}
        routed, mode = False, None
        for container in spec.get("containers") or []:
            for env in container.get("env") or []:
                if env.get("name") == "KUBE_PROXY_URL" and env.get("value"):
                    routed = True
                if env.get("name") == "KUBE_PROXY_MODE":
                    mode = word(env.get("value"))
        print(json.dumps({"pod": word(meta.get("name")), "created": word(meta.get("creationTimestamp")),
                          "phase": word(status.get("phase")), "kube_proxy_routed": routed,
                          "kube_proxy_mode": mode}, sort_keys=True))


MODES = {"kube-proxy": kube_proxy, "broker": broker, "adapter": adapter, "pods": pods}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in MODES:
        sys.exit("usage: twin_7965_filter.py " + "|".join(MODES))
    MODES[sys.argv[1]](sys.stdin)
