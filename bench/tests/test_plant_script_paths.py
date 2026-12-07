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

"""Where the report-store plants find audit_report, in each container they run in.

The shell sandbox's image has the fleet-audit scripts at /opt/data/skills; the
gateway's platform-agent container has them in the platform profile its
entrypoint scaffolds (the path the cron jobs use), with the image's template as
the baked copy. A plant that looked only at the sandbox's path died at import in
the gateway, before it planted or tore down anything. Each plant now takes the
first directory that holds audit_report.py and names every path it tried when
none does.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PREBUILT = REPO / "bench" / "tf" / "prebuilt"
PLANTS = {
    "scheduled-run-report": PREBUILT / "scheduled-run-report" / "scheduled_report.py",
    "unfinished-audit-run": PREBUILT / "unfinished-audit-run" / "run_start.py",
    "failed-audit-run": PREBUILT / "failed-audit-run" / "failed_run.py",
    "unchanged-finding-wording": PREBUILT / "unchanged-finding-wording" / "plant.py",
    "unchanged-manifest-digest": PREBUILT / "unchanged-manifest-digest" / "plant.py",
}
SANDBOX = "/opt/data/skills/fleet-audit/scripts"
GATEWAY_PROFILE = "/opt/data/profiles/platform/skills/fleet-audit/scripts"
IMAGE_TEMPLATE = "/opt/platform-template/skills/fleet-audit/scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"plant_paths_{name.replace('-', '_')}", PLANTS[name])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULES = {name: _load(name) for name in PLANTS}


ORDER = (IMAGE_TEMPLATE, SANDBOX, GATEWAY_PROFILE)


def layout(root: Path, holding: set[str]) -> tuple[str, ...]:
    """The three candidate directories under `root`, in ORDER, with audit_report.py in those named in `holding`."""
    dirs = []
    for real in ORDER:
        directory = root / real.lstrip("/")
        directory.mkdir(parents=True, exist_ok=True)
        if real in holding:
            (directory / "audit_report.py").write_text("")
        dirs.append(str(directory))
    return tuple(dirs)


@pytest.mark.parametrize("name", list(PLANTS))
def test_every_plant_looks_in_the_three_layouts_in_order(name):
    # Most trusted first: the image's template, then the sandbox's read-only
    # path, then the profile copy on the writable volume.
    assert MODULES[name].SKILL_SCRIPT_DIRS == ORDER
    assert MODULES[name].PLATFORM_SCRIPT_DIRS == ("/opt/defaults/scripts", "/opt/data/scripts")


@pytest.mark.parametrize("name", list(PLANTS))
@pytest.mark.parametrize(
    ("container", "holding", "want"),
    [
        # The shell sandbox: no template; its image has the read-only sandbox
        # path, and the profile copy too.
        ("sandbox", {SANDBOX, GATEWAY_PROFILE}, 1),
        # The gateway's platform-agent container: the image's template wins, even
        # over a stray copy in the default profile's folder at the sandbox path.
        ("gateway", {IMAGE_TEMPLATE, SANDBOX, GATEWAY_PROFILE}, 0),
        # A container with only the scaffolded profile.
        ("gateway profile only", {GATEWAY_PROFILE}, 2),
    ],
)
def test_the_right_directory_is_picked_in_each_container(name, tmp_path, container, holding, want):
    dirs = layout(tmp_path, holding)
    assert MODULES[name].skill_scripts(dirs) == dirs[want], container


@pytest.mark.parametrize("name", list(PLANTS))
def test_no_directory_with_audit_report_fails_naming_every_path(name, tmp_path):
    dirs = layout(tmp_path, set())
    with pytest.raises(SystemExit) as stop:
        MODULES[name].skill_scripts(dirs)
    message = str(stop.value)
    assert all(directory in message for directory in dirs), message


@pytest.mark.parametrize("name", ["unchanged-finding-wording", "unchanged-manifest-digest"])
def test_a_scripts_argument_without_audit_report_falls_through_to_the_layouts(name, tmp_path, monkeypatch):
    # main.tf passes the sandbox's path to the gateway teardown too.
    module = MODULES[name]
    passed = tmp_path / "passed"
    passed.mkdir()
    dirs = layout(tmp_path, {GATEWAY_PROFILE})
    monkeypatch.setattr(module, "PLATFORM_SCRIPT_DIRS", ())
    assert module.script_path((*dirs, str(passed))) == [dirs[2]]


def test_the_passed_directory_is_the_last_resort(tmp_path, monkeypatch):
    for name in ("unchanged-finding-wording", "unchanged-manifest-digest"):
        module = MODULES[name]
        passed = tmp_path / name / "passed"
        passed.mkdir(parents=True)
        (passed / "audit_report.py").write_text("")
        dirs = layout(tmp_path / name, {IMAGE_TEMPLATE})
        monkeypatch.setattr(module, "PLATFORM_SCRIPT_DIRS", ())
        assert module.script_path((*dirs, str(passed))) == [dirs[0]]


class _Looked(Exception):
    pass


def _raises(*args, **kwargs):
    raise _Looked


@pytest.mark.parametrize("name", ["unchanged-finding-wording", "unchanged-manifest-digest"])
def test_load_uses_the_lookup(name, monkeypatch):
    module = MODULES[name]
    monkeypatch.setattr(module, "script_path", _raises)
    monkeypatch.setattr(module, "ensure_proxy_path", lambda *a, **k: None)
    with pytest.raises(_Looked):
        module.load("/opt/data/skills/fleet-audit/scripts")


@pytest.mark.parametrize(
    ("name", "argv"),
    [
        ("scheduled-run-report", ["scheduled_report.py", "seed", "compliance-audit", "eval-mark"]),
        ("unfinished-audit-run", ["run_start.py", "seed", "compliance-audit"]),
        ("failed-audit-run", ["failed_run.py", "seed", "compliance-audit"]),
    ],
)
def test_main_uses_the_lookup(name, argv, monkeypatch):
    module = MODULES[name]
    monkeypatch.setattr(module, "script_path", _raises)
    with pytest.raises(_Looked):
        module.main(argv)


def test_the_gateway_path_is_the_one_the_cron_jobs_run():
    jobs = (REPO / "agents" / "platform" / "cron" / "jobs.json").read_text(encoding="utf-8")
    assert GATEWAY_PROFILE in jobs
    assert SANDBOX not in jobs


def test_the_entrypoint_scaffolds_the_platform_profile_from_the_template():
    entrypoint = (REPO / "deploy" / "shared" / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "/opt/platform-template" in entrypoint
    assert "profiles/platform" in entrypoint


def test_the_image_bakes_the_template_and_the_platform_scripts():
    dockerfile = (REPO / "deploy" / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"COPY .*agents/platform/skills/ /opt/platform-template/skills/", dockerfile)
    assert re.search(r"COPY .*agents/platform/scripts/.* /opt/defaults/scripts/", dockerfile)
