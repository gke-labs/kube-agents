#!/usr/bin/env python3
"""Runner for the kube-agents mock fleet scale twin.

Loads a scale profile from bench/scale/mock-profiles/ and does one of:

  --dry-run        print the config the profile resolves to;
  --trigger-chaos  end every open watch with 410 and inject Warning events on
                   a running mock fleet, with no change to its config;
  (default)        replace the config of a running mock fleet with the profile
                   (--chaos adds 429 throttling and oversize Pub/Sub batches),
                   then grade the --measurements file against its limits;
  --grade-only     grade with no change to the mock fleet, and take the
                   unmocked egress count from its /admin/stats.

--host-cluster NAME=FILE adds a real cluster to the applied config, for the
host cluster of an install that sends its Container API calls to the mock.

A replace sets the unmocked egress count of the mock fleet to zero, so apply
the profile before a run and use --grade-only after it.

The verdict has two tiers. Tier 1 (tier1_stability: restarts, unmocked egress,
RSS) decides `overall` and the exit code: 0 for PASS, and 1 for FAIL (a
measurement breaks a limit) and for UNMEASURED (a limit has no measurement).
--allow-unmeasured makes UNMEASURED exit 0, for a run that only applies a
profile. Tier 2 (tier2_latency) reports only. A profile, file or admin error
is exit code 2. docs/designs/mock-fleet-scale-twin.md has the detail.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import sys
import time
import urllib.error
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
EXIT_VERDICT_PASS = 0
EXIT_VERDICT_FAIL = 1
EXIT_USAGE = 2
ERROR_PREFIX = "mock_fleet: "
ERROR_BODY_MAX_CHARS = 500
JSON_INDENT = 2
ENCODING_UTF8 = "utf-8"
APPLY_SECONDS_DIGITS = 3

KEY_FLEET = "fleet"
KEY_CHAOS = "chaos"
KEY_THRESHOLDS = "thresholds"
KEY_TIER1 = "tier1_stability"
KEY_TIER2 = "tier2_latency"
KEY_THROTTLE_EVERY_N = "throttle_every_n"
KEY_RETRY_AFTER_SECONDS = "retry_after_seconds"
KEY_PUBSUB_BATCH_BYTES = "pubsub_batch_bytes"
# The config key for the real clusters the mock describes verbatim, and the
# NAME=FILE form --host-cluster takes.
KEY_HOST_CLUSTERS = "host_clusters"
HOST_CLUSTER_SEPARATOR = "="

KEY_PROFILE = "profile"
KEY_CONFIG = "config"
KEY_MEASUREMENTS = "measurements"
KEY_NAME = "name"
KEY_DESCRIPTION = "description"
PROFILE_KEYS = frozenset({KEY_NAME, KEY_DESCRIPTION, KEY_FLEET, KEY_CHAOS, KEY_THRESHOLDS})
CHAOS_KEYS = frozenset({KEY_THROTTLE_EVERY_N})
FLEET_RESERVED_KEYS = frozenset({KEY_THROTTLE_EVERY_N})

METRIC_UNMOCKED_EGRESS = "unmocked_egress"
# Recorded by an apply; no limit reads it.
METRIC_APPLY_SECONDS = "apply_seconds"

# Each limit a profile may set, the measurement it bounds, and whether that
# measurement is a count. A limit a profile does not set is not checked; a
# limit it sets is checked, and a missing measurement is then UNMEASURED.
TIER1_LIMITS = {
    "max_restarts": ("restarts", True),
    "max_unmocked_egress": (METRIC_UNMOCKED_EGRESS, True),
    "max_watcher_rss_mib": ("watcher_rss_mib", False),
    "max_kube_proxy_rss_mib": ("kube_proxy_rss_mib", False),
}
TIER2_LIMITS = {
    "max_watcher_sync_seconds": ("watcher_sync_seconds", False),
    "max_paged_pod_walk_seconds": ("paged_pod_walk_seconds", False),
}
TIER_LIMITS = {KEY_TIER1: TIER1_LIMITS, KEY_TIER2: TIER2_LIMITS}

STATS_UNMOCKED_REFUSALS = "unmocked_refusals"
GRADE_ONLY_EXCLUDES = ("chaos", "trigger_chaos", "dry_run", "host_cluster")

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


def _mapping(path: Path, what: str, value: Any) -> dict[str, Any]:
    """Return value as a dict; an absent block is empty, any other type is an error."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"profile {path}: '{what}' must be a mapping")
    return dict(value)


def _require_known_keys(path: Path, what: str, block: dict[str, Any], known: frozenset[str]) -> None:
    """Refuse a key the runner does not read: a misspelled limit would otherwise check nothing."""
    unknown = sorted(str(key) for key in block if key not in known)
    if unknown:
        raise ValueError(
            f"profile {path}: unknown key(s) in '{what}': {', '.join(unknown)} (known: {', '.join(sorted(known))})"
        )


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite(value: float) -> bool:
    """An integer too large for a float is not a finite measurement or limit."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _require_limit(path: Path, what: str, value: Any) -> None:
    """A limit is a finite number that is not negative."""
    if not _is_number(value) or not _is_finite(value) or value < 0:
        raise ValueError(f"profile {path}: '{what}' must be a number that is not negative, got {str(value)[:ERROR_BODY_MAX_CHARS]}")


def _require_count(path: Path, what: str, value: Any) -> None:
    """A count the mock fleet takes as an integer is a whole number that is not negative."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"profile {path}: '{what}' must be a whole number that is not negative, got {str(value)[:ERROR_BODY_MAX_CHARS]}")


def load_profile(name_or_path: str, profiles_dir: Path = PROFILES_DIR) -> ScaleProfile:
    """Parse a YAML scale profile into a ScaleProfile."""
    path = resolve_profile_path(name_or_path, profiles_dir)
    try:
        raw = yaml.safe_load(path.read_text(encoding=ENCODING_UTF8))
    except yaml.YAMLError as err:
        raise ValueError(f"profile {path} is not YAML: {' '.join(str(err).split())}") from err
    if not isinstance(raw, dict):
        raise ValueError(f"profile {path} must decode to a mapping")
    _require_known_keys(path, KEY_PROFILE, raw, PROFILE_KEYS)
    fleet = _mapping(path, KEY_FLEET, raw.get(KEY_FLEET))
    chaos = _mapping(path, KEY_CHAOS, raw.get(KEY_CHAOS))
    thresholds = _mapping(path, KEY_THRESHOLDS, raw.get(KEY_THRESHOLDS))
    if not fleet:
        raise ValueError(f"profile {path} is missing a non-empty '{KEY_FLEET}' block")
    # The runner always sets these keys itself, so a value under fleet would
    # be replaced without a word.
    reserved = sorted(FLEET_RESERVED_KEYS & set(fleet))
    if reserved:
        raise ValueError(
            f"profile {path}: '{KEY_FLEET}' cannot set {', '.join(reserved)}; set it under '{KEY_CHAOS}'"
        )
    try:
        json.dumps(fleet, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as err:
        # YAML has types that JSON does not (a date, a set), and the config
        # goes to the mock fleet as JSON.
        raise ValueError(f"profile {path}: '{KEY_FLEET}' has a value with no JSON form: {err}") from err
    if KEY_PUBSUB_BATCH_BYTES in fleet:
        _require_count(path, f"{KEY_FLEET}.{KEY_PUBSUB_BATCH_BYTES}", fleet[KEY_PUBSUB_BATCH_BYTES])
    if KEY_RETRY_AFTER_SECONDS in fleet:
        _require_count(path, f"{KEY_FLEET}.{KEY_RETRY_AFTER_SECONDS}", fleet[KEY_RETRY_AFTER_SECONDS])
    _require_known_keys(path, KEY_CHAOS, chaos, CHAOS_KEYS)
    _require_known_keys(path, KEY_THRESHOLDS, thresholds, frozenset(TIER_LIMITS))
    for tier, limits in TIER_LIMITS.items():
        tier_block = _mapping(path, tier, thresholds.get(tier))
        _require_known_keys(path, tier, tier_block, frozenset(limits))
        for key, value in tier_block.items():
            _require_limit(path, f"{tier}.{key}", value)
        thresholds[tier] = tier_block
    for key, value in chaos.items():
        _require_count(path, f"{KEY_CHAOS}.{key}", value)
    return ScaleProfile(
        name=str(raw.get(KEY_NAME) or path.stem),
        description=str(raw.get(KEY_DESCRIPTION) or ""),
        fleet=fleet,
        chaos=chaos,
        thresholds=thresholds,
    )


def load_host_clusters(pairs: list[str]) -> dict[str, Any]:
    """Read each --host-cluster NAME=FILE into {name: the cluster's Container API describe}."""
    clusters: dict[str, Any] = {}
    for pair in pairs:
        name, sep, path = pair.partition(HOST_CLUSTER_SEPARATOR)
        if not name or not sep or not path:
            raise ValueError(f"--host-cluster takes NAME{HOST_CLUSTER_SEPARATOR}FILE, got {pair!r}")
        try:
            described = json.loads(Path(path).read_text(encoding=ENCODING_UTF8))
        except (OSError, json.JSONDecodeError) as err:
            raise ValueError(f"--host-cluster {name}: cannot read {path}: {err}") from err
        if not isinstance(described, dict):
            raise ValueError(f"--host-cluster {name}: {path} is not a JSON object")
        clusters[name] = described
    return clusters


def build_runtime_config(profile: ScaleProfile, *, chaos: bool = False, host_clusters: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the POST /admin/config payload for mock-fleet."""
    cfg = dict(profile.fleet)
    if host_clusters:
        cfg[KEY_HOST_CLUSTERS] = host_clusters
    throttle = profile.chaos.get(KEY_THROTTLE_EVERY_N, 0)
    if chaos:
        throttle = throttle if throttle > 0 else CHAOS_THROTTLE_EVERY_N
        # A retry time the profile sets stays; chaos supplies one when it sets none.
        cfg.setdefault(KEY_RETRY_AFTER_SECONDS, CHAOS_RETRY_AFTER_SECONDS)
        cfg[KEY_PUBSUB_BATCH_BYTES] = max(cfg.get(KEY_PUBSUB_BATCH_BYTES, 0), CHAOS_PUBSUB_BATCH_BYTES)
    cfg[KEY_THROTTLE_EVERY_N] = throttle
    return cfg


def _check_metric(key: str, value: Any, limit: float, is_count: bool) -> str | None:
    """Return why a measurement breaks its limit, or None when it is inside it.

    A value that is not a measurement (not a number, not finite, negative, or a
    count with a fraction) breaks the limit: it does not pass a comparison and
    it does not stop the run.
    """
    if not _is_number(value):
        return f"{key}={str(value)[:ERROR_BODY_MAX_CHARS]!r} is not a number"
    if not _is_finite(value):
        return f"{key} is not finite"
    if value < 0:
        return f"{key}={value} is negative"
    if is_count and value != int(value):
        return f"{key}={value} is not a whole number"
    if value > limit:
        return f"{key}={value:g} exceeded the limit {limit:g}"
    return None


def _grade_tier(
    limits: dict[str, Any],
    known: dict[str, tuple[str, bool]],
    measurements: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Return the limits a tier breaks and the measurements it lacks."""
    broken: list[str] = []
    unmeasured: list[str] = []
    for limit_key, (metric, is_count) in known.items():
        if limit_key not in limits:
            continue
        value = measurements.get(metric)
        if value is None:
            unmeasured.append(metric)
            continue
        reason = _check_metric(metric, value, float(limits[limit_key]), is_count)
        if reason:
            broken.append(f"{reason} ({limit_key})")
    return broken, unmeasured


def _json_safe(value: Any) -> Any:
    """A non-finite float has no JSON form; the verdict records it as text, at any depth."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def evaluate_verdict(
    profile: ScaleProfile,
    measurements: dict[str, Any],
) -> dict[str, Any]:
    """Compute the two-tier verdict from measurements and the profile's limits.

    A limit the profile sets is checked. A measurement that is missing (or
    ``null``) for such a limit is recorded under ``unmeasured``; it does not
    pass as zero. A value that is not a valid measurement fails tier 1 and
    warns in tier 2. ``overall`` is the tier 1 status: tier 2 reports only.
    """
    tier1_failures, tier1_unmeasured = _grade_tier(
        dict(profile.thresholds.get(KEY_TIER1) or {}), TIER1_LIMITS, measurements
    )
    tier2_warnings, tier2_unmeasured = _grade_tier(
        dict(profile.thresholds.get(KEY_TIER2) or {}), TIER2_LIMITS, measurements
    )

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
        KEY_PROFILE: profile.name,
        KEY_TIER1: {
            "status": tier1_status,
            "failures": tier1_failures,
            "unmeasured": tier1_unmeasured,
        },
        KEY_TIER2: {
            "status": tier2_status,
            "warnings": tier2_warnings,
            "unmeasured": tier2_unmeasured,
        },
        "overall": tier1_status,
        KEY_MEASUREMENTS: _json_safe(measurements),
    }


class AdminError(RuntimeError):
    """The mock-fleet admin endpoint refused a call or could not be reached."""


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
    data = json.dumps(payload).encode(ENCODING_UTF8) if payload is not None else None
    headers = {"Content-Type": CONTENT_TYPE_JSON} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _direct_opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode(ENCODING_UTF8)
    except urllib.error.HTTPError as err:
        # The body is the server's reason (an unknown key, a value out of
        # range); the status line alone does not say what to change.
        # The error is the response: close it, or its socket stays open until
        # the collector finds it and warns on stderr.
        with err:
            reason = err.read().decode(ENCODING_UTF8, errors="replace").strip()[:ERROR_BODY_MAX_CHARS]
        raise AdminError(f"{method} {url} returned HTTP {err.code}: {reason}") from err
    except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
        raise AdminError(f"{method} {url} failed: {err!r}") from err
    try:
        decoded = json.loads(raw) if raw.strip() else {}
    except ValueError as err:
        raise AdminError(f"{method} {url} did not answer in JSON: {err}") from err
    if not isinstance(decoded, dict):
        raise AdminError(f"{method} {url} did not answer with a JSON object")
    return decoded


def apply_profile_to_admin(
    admin_url: str,
    profile: ScaleProfile,
    *,
    chaos: bool = False,
    host_clusters: dict[str, Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Push a profile configuration to a running mock-fleet admin listener.

    Posts the resolved profile config directly (rather than merging onto the
    server's mutated state) so ``POST /admin/config`` resets omitted chaos and
    fault fields to defaults.
    """
    desired = build_runtime_config(profile, chaos=chaos, host_clusters=host_clusters)
    applied = _admin_request(
        admin_url,
        ADMIN_CONFIG_PATH,
        method="POST",
        payload=desired,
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
        help="Apply chaos config overrides: HTTP 429 throttling, a Retry-After when the profile sets none, and oversize Pub/Sub batches.",
    )
    parser.add_argument(
        "--trigger-chaos",
        action="store_true",
        help="Trigger watch 410 rollovers and Warning event injection against active clusters without resetting config.",
    )
    parser.add_argument(
        "--host-cluster",
        action="append",
        default=[],
        metavar="NAME=FILE",
        help="A real cluster the mock describes verbatim on a Container API get: its name and a file holding "
        "`gcloud container clusters describe --format=json`. For the host cluster of an install under test. Repeatable.",
    )
    parser.add_argument(
        "--measurements",
        default="",
        help="JSON object of the measurements to grade (restarts, unmocked egress, RSS, latency); a limit with no measurement is UNMEASURED.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved runtime config without contacting --admin-url.",
    )
    parser.add_argument(
        "--grade-only",
        action="store_true",
        help="Grade the measurements with no change to the mock fleet; the unmocked egress count comes from its /admin/stats.",
    )
    parser.add_argument(
        "--allow-unmeasured",
        action="store_true",
        help="Exit 0 when a tier 1 limit has no measurement (overall UNMEASURED); without it that is exit 1.",
    )
    parser.add_argument(
        "--verdict-out",
        default="",
        help="Optional path to write the two-tier JSON verdict.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the command; a profile, file or admin error is one line and exit 2."""
    args = parse_args(argv)
    try:
        return _run(args)
    except (AdminError, ValueError, OSError, RecursionError) as err:
        # One line also when the reason has line breaks (an HTML error page).
        print(f"{ERROR_PREFIX}{' '.join(str(err).split()) or type(err).__name__}", file=sys.stderr)
        return EXIT_USAGE


def _load_measurements(path: str) -> dict[str, Any]:
    if not path:
        return {}
    loaded = json.loads(Path(path).read_text(encoding=ENCODING_UTF8))
    if not isinstance(loaded, dict):
        raise ValueError(f"measurements file {path} must decode to a JSON object")
    return loaded


def read_unmocked_egress(admin_url: str, *, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> Any:
    """Return the unmocked egress count of a running mock fleet.

    Stats without the count are an error: the endpoint is not a mock fleet
    (the mock LLM serves the same path), and a count from the measurements
    file would pass a limit on a number the mock did not count.
    """
    stats = _admin_request(admin_url, ADMIN_STATS_PATH, timeout=timeout)
    if STATS_UNMOCKED_REFUSALS not in stats:
        raise AdminError(
            f"GET {admin_url.rstrip('/')}{ADMIN_STATS_PATH} has no '{STATS_UNMOCKED_REFUSALS}': is it the admin endpoint of the mock fleet?"
        )
    return stats[STATS_UNMOCKED_REFUSALS]


def _run(args: argparse.Namespace) -> int:
    if args.grade_only:
        clash = [name for name in GRADE_ONLY_EXCLUDES if getattr(args, name)]
        if clash:
            flags = ", ".join("--" + name.replace("_", "-") for name in clash)
            raise ValueError(f"--grade-only changes nothing on the mock fleet; it cannot go with {flags}")
    if args.trigger_chaos and args.host_cluster:
        raise ValueError("--trigger-chaos does not change the config; it cannot go with --host-cluster")
    profile = load_profile(args.profile)
    host_clusters = load_host_clusters(args.host_cluster)
    runtime_cfg = build_runtime_config(profile, chaos=args.chaos, host_clusters=host_clusters)
    if args.dry_run:
        print(json.dumps({KEY_PROFILE: profile.name, KEY_CONFIG: runtime_cfg}, indent=JSON_INDENT))
        return EXIT_VERDICT_PASS

    if args.trigger_chaos:
        result = trigger_runtime_chaos(args.admin_url)
        print(json.dumps(result, indent=JSON_INDENT))
        return EXIT_VERDICT_PASS

    # Read the measurements first: a file that is missing or not JSON stops
    # the run before the live config is replaced.
    measurements = _load_measurements(args.measurements)
    if args.grade_only:
        # The mock fleet counted the refusals itself, so its count replaces
        # one in the file.
        measurements[METRIC_UNMOCKED_EGRESS] = read_unmocked_egress(args.admin_url)
    else:
        started = time.monotonic()
        apply_profile_to_admin(args.admin_url, profile, chaos=args.chaos, host_clusters=host_clusters)
        measurements[METRIC_APPLY_SECONDS] = round(time.monotonic() - started, APPLY_SECONDS_DIGITS)

    verdict = evaluate_verdict(profile, measurements)
    output = json.dumps(verdict, indent=JSON_INDENT, allow_nan=False)
    if args.verdict_out:
        Path(args.verdict_out).write_text(output + "\n", encoding=ENCODING_UTF8)
    print(output)
    overall = verdict["overall"]
    if overall == VERDICT_PASS or (overall == VERDICT_UNMEASURED and args.allow_unmeasured):
        return EXIT_VERDICT_PASS
    return EXIT_VERDICT_FAIL


if __name__ == "__main__":
    sys.exit(main())
