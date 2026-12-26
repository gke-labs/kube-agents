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

"""bench/tf/prebuilt/stale-context-window/plant.py: plant writes the stale
window under each cluster profile's own key, and restore leaves every cache as
it found it."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "bench" / "tf" / "prebuilt" / "stale-context-window" / "plant.py"
GATEWAY = "http://inference-gateway.kubeagents-system.svc.cluster.local/v1/"
KEY = "model-default@http://inference-gateway.kubeagents-system.svc.cluster.local/v1"


def _module():
    spec = importlib.util.spec_from_file_location("stale_context_window_plant", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLANT = _module()


def _profile(root: Path, name: str, cache: dict | None = None) -> Path:
    profile = root / name
    profile.mkdir()
    (profile / "config.yaml").write_text(
        yaml.safe_dump({"model": {"default": "model-default", "base_url": GATEWAY, "provider": "custom"}})
    )
    if cache is not None:
        (profile / "context_length_cache.yaml").write_text(yaml.safe_dump({"context_lengths": cache}))
    return profile


def _cache(profile: Path) -> dict | None:
    path = profile / "context_length_cache.yaml"
    if not path.exists():
        return None
    return yaml.safe_load(path.read_text())["context_lengths"]


def test_plant_writes_the_key_a_worker_reads_and_restore_puts_everything_back(tmp_path):
    other = {"other-model@https://example.com/v1": 200000}
    absent = _profile(tmp_path, "cluster-p-a-us")
    existing = _profile(tmp_path, "cluster-p-b-us", {KEY: 1048576, **other})
    without_key = _profile(tmp_path, "cluster-p-c-us", dict(other))
    platform = _profile(tmp_path, "platform")

    assert PLANT.plant(tmp_path) == 0
    for profile in (absent, existing, without_key):
        assert _cache(profile)[KEY] == PLANT.PLANTED
    assert _cache(platform) is None
    assert _cache(existing)["other-model@https://example.com/v1"] == 200000

    assert PLANT.restore(tmp_path) == 0
    assert _cache(absent) is None
    assert _cache(existing) == {KEY: 1048576, **other}
    assert _cache(without_key) == other
    assert not list(tmp_path.glob("*/" + PLANT.RECORD_NAME))


def test_a_second_plant_keeps_the_first_record(tmp_path):
    profile = _profile(tmp_path, "cluster-p-a-us", {KEY: 1048576})
    assert PLANT.plant(tmp_path) == 0
    assert PLANT.plant(tmp_path) == 0
    assert PLANT.restore(tmp_path) == 0
    assert _cache(profile) == {KEY: 1048576}


def test_restore_keeps_a_value_written_since(tmp_path):
    profile = _profile(tmp_path, "cluster-p-a-us")
    assert PLANT.plant(tmp_path) == 0
    (profile / "context_length_cache.yaml").write_text(yaml.safe_dump({"context_lengths": {KEY: 1048576}}))
    assert PLANT.restore(tmp_path) == 0
    assert _cache(profile) == {KEY: 1048576}


@pytest.mark.parametrize("names", [(), ("platform",)])
def test_plant_fails_with_no_cluster_profile(tmp_path, names):
    for name in names:
        _profile(tmp_path, name)
    assert PLANT.plant(tmp_path) == 1


def test_a_failed_read_back_restores_what_was_already_planted(tmp_path, monkeypatch):
    first = _profile(tmp_path, "cluster-p-a-us", {KEY: 1048576})
    second = _profile(tmp_path, "cluster-p-b-us")
    real_load = PLANT._load

    def load(path):
        cache = real_load(path)
        if path.parent == second:
            cache.pop(KEY, None)
        return cache

    monkeypatch.setattr(PLANT, "_load", load)
    assert PLANT.plant(tmp_path) == 1
    monkeypatch.setattr(PLANT, "_load", real_load)
    assert _cache(first) == {KEY: 1048576}
    assert not list(tmp_path.glob("*/" + PLANT.RECORD_NAME))
