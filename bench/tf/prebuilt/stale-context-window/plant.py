"""Plant, and later take back, a sub-minimum context window in each Cluster
Agent profile's ``context_length_cache.yaml``.

Run inside the agent pod's ``platform-agent`` container, where the kanban
dispatcher spawns cluster workers with ``HERMES_HOME`` set to their profile
directory. Hermes keys the cache by ``<model>@<base_url>`` (trailing slash
stripped), read here from each profile's ``config.yaml``, which is the entry a
worker on that profile reads at agent init.

``plant`` writes PLANTED under that key in every ``cluster-*`` profile and
records, in RECORD_NAME beside the cache, what was there before (the old value,
or that the key or the whole file was absent). ``restore`` puts back what the
record says wherever the key still holds PLANTED, then removes the record; a
value something else wrote since is kept. Both print one line per profile.
``plant`` exits non-zero when no profile was planted, and when a write does not
read back, after restoring every profile it already planted: Terraform taints a
resource whose create provisioner failed and runs no destroy provisioner for it,
so nothing else would take those windows back. ``restore`` exits non-zero when
a profile it restored still reads as planted.

Usage: python3 - plant|restore <profiles-root>
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import yaml

#: What a model server reporting a 32K window leaves behind (#8943).
PLANTED = 32768
CACHE_NAME = "context_length_cache.yaml"
CACHE_KEY = "context_lengths"
CONFIG_NAME = "config.yaml"
PROFILE_GLOB = "cluster-*"
RECORD_NAME = ".bench-stale-context-window.json"


def _key(profile: Path) -> str | None:
    model = (yaml.safe_load((profile / CONFIG_NAME).read_text()) or {}).get("model") or {}
    name = model.get("default") or model.get("model")
    base_url = model.get("base_url")
    if not name or not base_url:
        return None
    return f"{name}@{base_url.rstrip('/')}"


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    return (yaml.safe_load(path.read_text()) or {}).get(CACHE_KEY) or {}


def _write(path: Path, cache: dict) -> None:
    tmp = path.with_name(path.name + ".bench.tmp")
    tmp.write_text(yaml.safe_dump({CACHE_KEY: cache}, sort_keys=True))
    os.replace(tmp, path)


def plant(root: Path) -> int:
    planted = 0
    for profile in sorted(root.glob(PROFILE_GLOB)):
        if not (profile / CONFIG_NAME).is_file():
            continue
        key = _key(profile)
        if key is None:
            print(f"{profile.name}: no model in {CONFIG_NAME}; skipped")
            continue
        cache_path, record_path = profile / CACHE_NAME, profile / RECORD_NAME
        cache = _load(cache_path)
        if not record_path.exists():
            record = {"key": key, "file_existed": cache_path.exists(), "had_key": key in cache, "value": cache.get(key)}
            record_path.write_text(json.dumps(record))
        cache[key] = PLANTED
        _write(cache_path, cache)
        if _load(cache_path).get(key) != PLANTED:
            print(f"{profile.name}: read-back does not hold {PLANTED}; restoring", file=sys.stderr)
            restore(root)
            return 1
        print(f"{profile.name}: {key} -> {PLANTED}")
        planted += 1
    if not planted:
        print(f"no cluster profile under {root} to plant in", file=sys.stderr)
        return 1
    return 0


def restore(root: Path) -> int:
    for profile in sorted(root.glob(PROFILE_GLOB)):
        record_path = profile / RECORD_NAME
        if not record_path.exists():
            continue
        record = json.loads(record_path.read_text())
        cache_path, key = profile / CACHE_NAME, record["key"]
        cache = _load(cache_path)
        if cache.get(key) != PLANTED:
            print(f"{profile.name}: {key} no longer holds {PLANTED}; kept")
        elif record["had_key"]:
            cache[key] = record["value"]
            _write(cache_path, cache)
            print(f"{profile.name}: {key} restored to {record['value']}")
        else:
            cache.pop(key)
            if cache or record["file_existed"]:
                _write(cache_path, cache)
            else:
                cache_path.unlink()
            print(f"{profile.name}: {key} removed")
        record_path.unlink()
        if record_path.exists() or (_load(cache_path).get(key) == PLANTED and record["value"] != PLANTED):
            print(f"{profile.name}: restore did not take", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    mode, root = sys.argv[1], Path(sys.argv[2])
    sys.exit({"plant": plant, "restore": restore}[mode](root))
