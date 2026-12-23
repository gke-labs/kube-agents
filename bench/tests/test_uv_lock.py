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

"""bench/uv.lock agrees with bench/pyproject.toml and bench/.python-version.

The lock pins every package that `uv sync` and `uv run` install in bench/. A
run installs the files that the lock names. It does not take the newest files
on PyPI, where a release can be half uploaded. The Prow eval jobs run plain
`uv sync` and `uv run`, with no `--locked`. While the lock agrees with
pyproject.toml, uv installs the lock and resolves nothing. When they disagree,
uv resolves again on each run. These tests find some of the disagreements that
an edit of pyproject.toml makes: a changed dependency, dependency group,
requires-python, version or devops-bench commit. `uv lock --check`, which the
bench-tests job runs, finds all of them.

To fix a failure, run `cd bench && uvx uv@<newest> lock` and commit uv.lock in
the same change.

.python-version is held at the python3 of kubekins-e2e, the image that the
Prow eval jobs run in (job configs in GoogleCloudPlatform/oss-test-infra,
prow/prowjobs/gke-labs/kube-agents/). That python3 is 3.13: a nightly's
`uv run` logs it as the interpreter at /usr/bin/python3. A newer pin makes uv
download CPython on each Prow run, and the grader then runs on the Python whose
wheels publish last. The hold lifts when that image's python3 moves. The
bench-tests job sets up the Python that .python-version pins.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

BENCH = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((BENCH / "pyproject.toml").read_text(encoding="utf-8"))
LOCK = tomllib.loads((BENCH / "uv.lock").read_text(encoding="utf-8"))
PYTHON_PIN = (BENCH / ".python-version").read_text(encoding="utf-8").strip()
PROJECT = PYPROJECT["project"]
TOOL_UV = PYPROJECT.get("tool", {}).get("uv", {})
HARNESS = "devops-bench"
#: The index that pyproject.toml pins, as the lock records it.
PYPI = "https://pypi.org/simple"
#: The lock schema that the uv of each runner reads: UV_VERSION in deploy/docker/Dockerfile (which
#: the bench-tests job installs, and .evals/setup-kind.sh where the machine has no uv) and
#: hack/ci-scale-nightly.sh, and the newest uv, which the Prow jobs install on each run.
LOCK_SCHEMA = 1
#: The platform where Prow runs the grader.
CI_PLATFORM = {"sys_platform": "linux", "platform_machine": "x86_64"}
#: Lock options that make each plain `uv sync` resolve again when [tool.uv] does not set them.
CUTOFF_OPTIONS = ("exclude-newer", "exclude-newer-package")
SHA_RE = re.compile(r"[0-9a-f]{40}")
#: uv marks the requires-dist entry of an optional dependency with its extra.
EXTRA_MARKER_RE = re.compile(r"\bextra\s*==")
#: The key of a dependency-group entry that includes another group's requirements.
INCLUDE_GROUP = "include-group"
RELOCK = "bench/uv.lock is stale: run `cd bench && uvx uv@<newest> lock` and commit uv.lock"


def _package(name: str) -> dict:
    """The lock's one entry for name. A universal lock can hold several, one per resolution fork."""
    entries = [p for p in LOCK["package"] if canonicalize_name(p["name"]) == canonicalize_name(name)]
    assert len(entries) == 1, f"uv.lock holds {len(entries)} entries for {name}"
    return entries[0]


def _sha(url: str) -> str:
    shas = set(SHA_RE.findall(url))
    assert len(shas) == 1, f"{url} names {len(shas)} commits"
    return shas.pop()


def _declared(text: str) -> tuple[str, object]:
    req = Requirement(text)
    return canonicalize_name(req.name), (_sha(req.url) if req.url else frozenset(req.specifier))


def _locked(entry: dict) -> tuple[str, object]:
    pin = entry.get("git")
    return canonicalize_name(entry["name"]), (_sha(pin) if pin else frozenset(SpecifierSet(entry.get("specifier", ""))))


def _required(entries: list[dict]) -> set[tuple[str, object]]:
    return {_locked(e) for e in entries if not EXTRA_MARKER_RE.search(e.get("marker", ""))}


def _groups(groups: dict, read) -> dict:
    return {canonicalize_name(name): {read(item) for item in items} for name, items in groups.items()}


def _expanded(groups: dict) -> dict:
    """Each dependency group's requirements, with an include-group entry replaced by that group's."""
    named = {canonicalize_name(name): items for name, items in groups.items()}

    def requirements(name: str) -> list:
        items = named[canonicalize_name(name)]
        return [r for i in items for r in (requirements(i[INCLUDE_GROUP]) if isinstance(i, dict) else [i])]

    return {name: requirements(name) for name in named}


def test_the_lock_holds_the_dependencies_of_pyproject():
    locked = _required(_package(PROJECT["name"])["metadata"]["requires-dist"])
    assert locked == {_declared(d) for d in PROJECT["dependencies"]}, RELOCK


def test_an_optional_dependency_is_not_read_as_a_dependency():
    entries = [{"name": "a", "specifier": ">=1"}, {"name": "b", "marker": "extra == 'dev'", "specifier": ">=2"}]
    assert _required(entries) == {("a", frozenset(SpecifierSet(">=1")))}


def test_the_lock_holds_the_dependency_groups_of_pyproject():
    locked = _groups(_package(PROJECT["name"])["metadata"].get("requires-dev", {}), _locked)
    assert locked == _groups(_expanded(PYPROJECT.get("dependency-groups", {})), _declared), RELOCK


def test_an_included_group_is_read_as_its_requirements():
    groups = {"dev": ["a>=1"], "CI": [{"include-group": "Dev"}, "b>=2"]}
    assert _expanded(groups) == {"dev": ["a>=1"], "ci": ["a>=1", "b>=2"]}


def test_the_locked_devops_bench_is_the_pinned_commit():
    pinned = {_sha(Requirement(d).url) for d in PROJECT["dependencies"] if Requirement(d).name == HARNESS}
    required = {_sha(e["git"]) for e in _package(PROJECT["name"])["metadata"]["requires-dist"] if e["name"] == HARNESS}
    assert len(pinned) == 1, f"pyproject.toml pins {HARNESS} to {len(pinned)} commits"
    assert (required, set(SHA_RE.findall(_package(HARNESS)["source"]["git"]))) == (pinned, pinned), RELOCK


def test_the_lock_holds_the_requires_python_of_pyproject():
    assert SpecifierSet(LOCK["requires-python"]) == SpecifierSet(PROJECT["requires-python"]), RELOCK


def test_every_locked_package_comes_from_pypi():
    registries = [(p["name"], p.get("version"), p["source"]["registry"]) for p in LOCK["package"] if "registry" in p["source"]]
    elsewhere = [(name, version, url) for name, version, url in registries if url != PYPI]
    assert registries and not elsewhere, f"locked from another index (UV_DEFAULT_INDEX, UV_INDEX, UV_EXTRA_INDEX_URL, a uv.toml index?): {elsewhere}"


def test_python_version_is_the_floor_of_requires_python():
    floor = max(Version(s.version) for s in SpecifierSet(PROJECT["requires-python"]) if s.operator == ">=")
    assert Version(PYTHON_PIN) == floor


def test_uv_lock_requires_a_wheel_for_the_ci_platform():
    markers = TOOL_UV.get("required-environments", [])
    assert any(Marker(m).evaluate(CI_PLATFORM) for m in markers), "[tool.uv] required-environments misses Linux x86_64"


def test_the_lock_records_no_cutoff_that_pyproject_lacks():
    extra = [k for k in CUTOFF_OPTIONS if k in LOCK.get("options", {}) and k not in TOOL_UV]
    assert not extra, f"uv.lock records {extra}, so each plain `uv sync` resolves again: re-lock with plain `uv lock`"


def test_the_lock_holds_the_version_of_pyproject():
    assert Version(_package(PROJECT["name"])["version"]) == Version(PROJECT["version"]), RELOCK


def test_the_uv_of_every_runner_reads_the_lock_schema():
    assert LOCK["version"] == LOCK_SCHEMA, f"schema {LOCK['version']}: move the uv of every runner to a uv that reads it first"
