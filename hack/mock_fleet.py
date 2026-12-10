#!/usr/bin/env python3
"""Runner for the kube-agents Mock Fleet Scale Twin.

Loads declarative scale profiles from bench/scale/mock-profiles/, optionally
enables chaos configuration (HTTP 429 throttling and oversize Pub/Sub batches)
or triggers live watch 410 rollovers and Warning event injection against active
virtual clusters on a running mock-fleet admin endpoint, and computes the
two-tier verdict:

  Tier 1 (Harness Stability): hard gate on unmocked egress, crashes/restarts,
    and RSS ceilings.
  Tier 2 (Latency & Shape): reported sync/walk timings against profile targets.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = REPO_ROOT / "bench" / "scale" / "mock-profiles"
DEFAULT_PROFILE_NAME = "small"
DEFAULT_ADMIN_URL = "http://127.0.0.1:8090"
DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0

ADMIN_CONFIG_PATH = "/admin/config"
ADMIN_EXPIRE_PATH = "/admin/expire"
ADMIN_INJECT_PATH = "/admin/inject-events"
ADMIN_STATS_PATH = "/admin/stats"

CHAOS_THROTTLE_EVERY_N = 15
CHAOS_RETRY_AFTER_SECONDS = 1
CHAOS_PUBSUB_BATCH_BYTES = 10 * 1024 * 1024
CHAOS_INJECT_EVENTS_PER_CLUSTER = 5

CONTENT_TYPE_JSON = "application/json"
HTTP_OK = 200
EXIT_VERDICT_PASS = 0
EXIT_VERDICT_FAIL = 1

KEY_FLEET = "fleet"
KEY_CHAOS = "chaos"
KEY_THRESHOLDS = "thresholds"
KEY_TIER1 = "tier1_stability"
KEY_TIER2 = "tier2_latency"
KEY_THROTTLE_EVERY_N = "throttle_every_n"
KEY_RETRY_AFTER_SECONDS = "retry_after_seconds"
KEY_PUBSUB_BATCH_BYTES = "pubsub_batch_bytes"

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_WARN = "WARN"
VERDICT_UNMEASURED = "UNMEASURED"


@dataclass(frozen=True)
class ScaleProfile:
    """Loaded scale profile with fleet sizing, chaos defaults, and thresholds."""

    name: str
    description: str
    fleet: dict[str, Any]
    chaos: dict[str, Any]
    thresholds: dict[str, Any]


def resolve_profile_path(name_or_path: str, profiles_dir: Path = PROFILES_DIR) -> Path:
    """Resolve either a named profile under bench/scale/mock-profiles/ or an explicit file path."""
    candidate = Path(name_or_path)
    if candidate.is_file():
        return candidate
    named = profiles_dir / f"{name_or_path}.yaml"
    if named.is_file():
        return named
    raise FileNotFoundError(f"mock-fleet profile not found: {name_or_path} (checked {named})")


def load_profile(name_or_path: str, profiles_dir: Path = PROFILES_DIR) -> ScaleProfile:
    """Parse a YAML scale profile into a ScaleProfile."""
    path = resolve_profile_path(name_or_path, profiles_dir)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"profile {path} must decode to a mapping")
    fleet = dict(raw.get(KEY_FLEET) or {})
    chaos = dict(raw.get(KEY_CHAOS) or {})
    thresholds = dict(raw.get(KEY_THRESHOLDS) or {})
    if not fleet:
        raise ValueError(f"profile {path} is missing a non-empty '{KEY_FLEET}' block")
    return ScaleProfile(
        name=str(raw.get("name") or path.stem),
        description=str(raw.get("description") or ""),
        fleet=fleet,
        chaos=chaos,
        thresholds=thresholds,
    )


def build_runtime_config(profile: ScaleProfile, *, chaos: bool = False) -> dict[str, Any]:
    """Build the POST /admin/config payload for mock-fleet."""
    cfg = dict(profile.fleet)
    throttle = int(profile.chaos.get(KEY_THROTTLE_EVERY_N, 0))
    if chaos:
        throttle = throttle if throttle > 0 else CHAOS_THROTTLE_EVERY_N
        cfg[KEY_RETRY_AFTER_SECONDS] = CHAOS_RETRY_AFTER_SECONDS
        cfg[KEY_PUBSUB_BATCH_BYTES] = max(
            int(cfg.get(KEY_PUBSUB_BATCH_BYTES, 0)),
            CHAOS_PUBSUB_BATCH_BYTES,
        )
    cfg[KEY_THROTTLE_EVERY_N] = throttle
    return cfg


def _parse_int_metric(measurements: dict[str, Any], key: str) -> int | None:
    val = measurements.get(key)
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"metric {key} must be an integer, got bool")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError(f"metric {key} is not finite: {val}")
    return int(val)


def _parse_float_metric(measurements: dict[str, Any], key: str) -> float | None:
    val = measurements.get(key)
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"metric {key} must be numeric, got bool")
    return float(val)


def evaluate_verdict(
    profile: ScaleProfile,
    measurements: dict[str, Any],
) -> dict[str, Any]:
    """Compute the two-tier verdict from live measurements and profile thresholds.

    Metrics omitted from ``measurements`` (or set to ``null``) are recorded under
    ``unmeasured`` rather than silently passing as zero. Non-finite floats
    (``NaN`` / ``Inf``) fail their tier rather than passing comparisons.
    """
    t1_limits = dict(profile.thresholds.get(KEY_TIER1) or {})
    t2_limits = dict(profile.thresholds.get(KEY_TIER2) or {})

    tier1_failures: list[str] = []
    tier1_unmeasured: list[str] = []
    tier2_warnings: list[str] = []
    tier2_unmeasured: list[str] = []

    restarts = _parse_int_metric(measurements, "restarts")
    if restarts is not None:
        max_restarts = int(t1_limits.get("max_restarts", 0))
        if restarts > max_restarts:
            tier1_failures.append(f"restarts={restarts} exceeded max_restarts={max_restarts}")
    elif "max_restarts" in t1_limits:
        tier1_unmeasured.append("restarts")

    unmocked = _parse_int_metric(measurements, "unmocked_egress")
    if unmocked is not None:
        max_unmocked = int(t1_limits.get("max_unmocked_egress", 0))
        if unmocked > max_unmocked:
            tier1_failures.append(
                f"unmocked_egress={unmocked} exceeded max_unmocked_egress={max_unmocked}"
            )
    elif "max_unmocked_egress" in t1_limits:
        tier1_unmeasured.append("unmocked_egress")

    max_watcher_rss = float(t1_limits.get("max_watcher_rss_mib", 0.0))
    if max_watcher_rss > 0:
        watcher_rss = _parse_float_metric(measurements, "watcher_rss_mib")
        if watcher_rss is not None:
            if not math.isfinite(watcher_rss):
                tier1_failures.append(f"watcher_rss_mib={watcher_rss} is not finite")
            elif watcher_rss > max_watcher_rss:
                tier1_failures.append(
                    f"watcher_rss_mib={watcher_rss:.1f} exceeded max_watcher_rss_mib={max_watcher_rss:.1f}"
                )
        else:
            tier1_unmeasured.append("watcher_rss_mib")

    max_kp_rss = float(t1_limits.get("max_kube_proxy_rss_mib", 0.0))
    if max_kp_rss > 0:
        kp_rss = _parse_float_metric(measurements, "kube_proxy_rss_mib")
        if kp_rss is not None:
            if not math.isfinite(kp_rss):
                tier1_failures.append(f"kube_proxy_rss_mib={kp_rss} is not finite")
            elif kp_rss > max_kp_rss:
                tier1_failures.append(
                    f"kube_proxy_rss_mib={kp_rss:.1f} exceeded max_kube_proxy_rss_mib={max_kp_rss:.1f}"
                )
        else:
            tier1_unmeasured.append("kube_proxy_rss_mib")

    max_sync_s = float(t2_limits.get("max_watcher_sync_seconds", 0.0))
    if max_sync_s > 0:
        sync_s = _parse_float_metric(measurements, "watcher_sync_seconds")
        if sync_s is not None:
            if not math.isfinite(sync_s):
                tier2_warnings.append(f"watcher_sync_seconds={sync_s} is not finite")
            elif sync_s > max_sync_s:
                tier2_warnings.append(
                    f"watcher_sync_seconds={sync_s:.2f} exceeded max_watcher_sync_seconds={max_sync_s:.2f}"
                )
        else:
            tier2_unmeasured.append("watcher_sync_seconds")

    max_walk_s = float(t2_limits.get("max_paged_pod_walk_seconds", 0.0))
    if max_walk_s > 0:
        walk_s = _parse_float_metric(measurements, "paged_pod_walk_seconds")
        if walk_s is not None:
            if not math.isfinite(walk_s):
                tier2_warnings.append(f"paged_pod_walk_seconds={walk_s} is not finite")
            elif walk_s > max_walk_s:
                tier2_warnings.append(
                    f"paged_pod_walk_seconds={walk_s:.2f} exceeded max_paged_pod_walk_seconds={max_walk_s:.2f}"
                )
        else:
            tier2_unmeasured.append("paged_pod_walk_seconds")

    if tier1_failures:
        tier1_status = VERDICT_FAIL
    elif tier1_unmeasured:
        tier1_status = VERDICT_UNMEASURED
    else:
        tier1_status = VERDICT_PASS

    if tier2_warnings:
        tier2_status = VERDICT_WARN
    elif tier2_unmeasured:
        tier2_status = VERDICT_UNMEASURED
    else:
        tier2_status = VERDICT_PASS

    return {
        "profile": profile.name,
        "tier1_stability": {
            "status": tier1_status,
            "failures": tier1_failures,
            "unmeasured": tier1_unmeasured,
        },
        "tier2_latency": {
            "status": tier2_status,
            "warnings": tier2_warnings,
            "unmeasured": tier2_unmeasured,
        },
        "overall": tier1_status,
        "measurements": measurements,
    }


def _direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _admin_request(
    admin_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    url = admin_url.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": CONTENT_TYPE_JSON} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with _direct_opener().open(req, timeout=timeout) as resp:
        if resp.status != HTTP_OK:
            raise RuntimeError(f"mock-fleet admin {method} {path} returned HTTP {resp.status}")
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def apply_profile_to_admin(
    admin_url: str,
    profile: ScaleProfile,
    *,
    chaos: bool = False,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Push a profile configuration to a running mock-fleet admin listener."""
    current = _admin_request(admin_url, ADMIN_CONFIG_PATH, timeout=timeout)
    desired = build_runtime_config(profile, chaos=chaos)
    merged = {**current, **desired}
    applied = _admin_request(
        admin_url,
        ADMIN_CONFIG_PATH,
        method="POST",
        payload=merged,
        timeout=timeout,
    )
    stats = _admin_request(admin_url, ADMIN_STATS_PATH, timeout=timeout)
    return {
        "applied_config": applied,
        "stats": stats,
    }


def trigger_runtime_chaos(
    admin_url: str,
    *,
    per_cluster: int = CHAOS_INJECT_EVENTS_PER_CLUSTER,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Trigger a 410 watch rollover and synthetic Warning event burst on active clusters."""
    expired = _admin_request(
        admin_url,
        ADMIN_EXPIRE_PATH,
        method="POST",
        payload={},
        timeout=timeout,
    )
    injected = _admin_request(
        admin_url,
        ADMIN_INJECT_PATH,
        method="POST",
        payload={"per_cluster": per_cluster},
        timeout=timeout,
    )
    return {
        "expired": expired,
        "injected": injected,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Drive the kube-agents Mock Fleet Scale Twin.")
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE_NAME,
        help="Profile name under bench/scale/mock-profiles/ or explicit YAML path.",
    )
    parser.add_argument(
        "--admin-url",
        default=DEFAULT_ADMIN_URL,
        help="Admin endpoint of a running mock-fleet instance.",
    )
    parser.add_argument(
        "--chaos",
        action="store_true",
        help="Apply chaos config overrides (HTTP 429 throttling and oversize Pub/Sub batches).",
    )
    parser.add_argument(
        "--trigger-chaos",
        action="store_true",
        help="Trigger watch 410 rollovers and Warning event injection against active clusters without resetting config.",
    )
    parser.add_argument(
        "--measurements",
        default="",
        help="Optional JSON file holding collected pod/latency measurements for two-tier verdict grading.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved runtime config without contacting --admin-url.",
    )
    parser.add_argument(
        "--verdict-out",
        default="",
        help="Optional path to write the two-tier JSON verdict.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    profile = load_profile(args.profile)
    runtime_cfg = build_runtime_config(profile, chaos=args.chaos)
    if args.dry_run:
        print(json.dumps({"profile": profile.name, "config": runtime_cfg}, indent=2))
        return EXIT_VERDICT_PASS

    if args.trigger_chaos:
        result = trigger_runtime_chaos(args.admin_url)
        print(json.dumps(result, indent=2))
        return EXIT_VERDICT_PASS

    started = time.monotonic()
    applied = apply_profile_to_admin(args.admin_url, profile, chaos=args.chaos)
    elapsed = round(time.monotonic() - started, 3)
    stats = applied["stats"]
    measurements: dict[str, Any] = {}
    if args.measurements:
        loaded = json.loads(Path(args.measurements).read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"measurements file {args.measurements} must decode to a JSON object")
        measurements.update(loaded)
    measurements.setdefault("unmocked_egress", int(stats.get("unmocked_refusals", 0)))
    measurements["apply_seconds"] = elapsed

    verdict = evaluate_verdict(profile, measurements)
    output = json.dumps(verdict, indent=2)
    if args.verdict_out:
        Path(args.verdict_out).write_text(output + "\n", encoding="utf-8")
    print(output)
    return EXIT_VERDICT_FAIL if verdict["overall"] == VERDICT_FAIL else EXIT_VERDICT_PASS


if __name__ == "__main__":
    sys.exit(main())
