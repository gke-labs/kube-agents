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

"""Which cases in the matrix need a seeded-fleet fixture the leased project is too young to show.

``docs/designs/fleet-fixtures.yaml`` gives some roles an ``available_from_day``:
the audit's own age gate, counted from the day the stack was applied.
``orphan-disks`` is the case in point: the cost SOP's unattached-disk
collector ignores a disk younger than 30 days, so on a pool project applied
16 days ago ``fleet-cost-idle-pool`` cannot find the disks however well the
agent audits, and its grade says nothing about the agent.

``hack/ci-eval-pr.sh`` lists the leased project's seeded clusters' ``createTime``
at lease and runs this module with that list beside every task in the matrix,
once, before the fan-out. The fleet's age is counted from the OLDEST cluster:
the first apply, which planted the fixtures with it. A case is marked when a
role it names (its ``fixtures:`` list, and every ``fixture_role:`` or
``fixture_roles:`` entry in its checks) has an ``available_from_day`` beyond
that age, in whole days. The mark is ``<out-dir>/<case>``, the same directory
and the same file shape :mod:`kube_agents_bench.fixture_drift` writes, holding
the reason the runner records for each of the case's repetitions instead of
running them (``record_unit_not_run``). The reason leads with
``fixture-age:<role>``; ``scoring.py`` treats it as it treats
``fixture-drift:<role>``. A case the drift module already marked keeps its
drift reason.

The clock errs toward grading. A fixture re-created, or planted on a project
after its first apply, is younger than the oldest cluster, so this module
calls it available too soon and the case is graded as before; it never calls
a fixture unavailable that the first apply's clock has passed.

The change under test cannot widen any of this. On a pull request or a Tide
batch, a change to the catalogue that carries the gates or to this module
excuses nothing, and a case whose own directory the change edits is never
excused. A clock that is missing or will not parse, or a catalogue that will
not read, excuses nothing either, and the run says why. A task file that will
not read leaves that case graded as usual. The only exit other than 0 is
argparse's.

Run:  python -m kube_agents_bench.fixture_age --catalog C --fleet-created F --out-dir D [--changed-files F] TASK...
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: The label every reason this module writes leads with, followed by the
#: role. ``scoring.py`` matches the same literal.
FIXTURE_AGE_LABEL = "fixture-age"

#: The catalogue's keys: its list of fixtures, a fixture's role and its gate.
CATALOG_FIXTURES_KEY = "fixtures"
CATALOG_ROLE_KEY = "role"
CATALOG_GATE_KEY = "available_from_day"

#: The task.yaml keys a case names its fixtures under.
FIXTURES_KEY = "fixtures"
SPEC_KEY = "verification_spec"
CHECK_KEY = "check"
CHILD_CHECKS_KEY = "checks"
ROLE_KEY = "fixture_role"
ROLES_KEY = "fixture_roles"

SECONDS_PER_DAY = 86400
#: The suffix GKE's createTime may carry for UTC, which Python before 3.11
#: does not parse.
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"

#: Repository paths that decide what this module excuses. A pull request that
#: changes one is graded as usual throughout: it could otherwise raise a gate
#: and excuse the cases on it.
AGE_DECIDING_PATHS = frozenset(
    {
        "docs/designs/fleet-fixtures.yaml",
        "bench/kube_agents_bench/fixture_age.py",
    }
)
#: Where a case's own files live, relative to the repository root.
CASES_PREFIX = "bench/tasks/"


class Unusable(Exception):
    """The clock or the catalogue cannot be trusted: grade every case as usual."""


@dataclass(frozen=True)
class FleetAge:
    """How old the leased fleet is, and from which createTime."""

    days: int
    created: datetime


def label(role: str) -> str:
    return f"{FIXTURE_AGE_LABEL}:{role}"


def _parse_time(text: str) -> datetime:
    """An RFC 3339 timestamp with a zone; ``ValueError`` otherwise."""
    value = text.strip()
    if value.endswith(UTC_SUFFIX):
        value = value[: -len(UTC_SUFFIX)] + UTC_OFFSET
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{text!r} carries no time zone")
    return parsed


def fleet_age(path: Path, now: datetime | None = None) -> FleetAge:
    """The fleet's age in whole days from the oldest createTime in ``path``,
    one per line. ``Unusable`` when there is none, or a line will not parse:
    a list that is half wrong says nothing trustworthy about the oldest."""
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeDecodeError) as exc:
        raise Unusable(f"the leased fleet's cluster creation times at {path} do not read ({exc})") from exc
    if not lines:
        raise Unusable(f"no seeded cluster creation time was listed for the leased project ({path} is empty)")
    try:
        created = min(_parse_time(line) for line in lines)
    except ValueError as exc:
        raise Unusable(f"a seeded cluster creation time in {path} does not parse ({exc})") from exc
    elapsed = (now or datetime.now(timezone.utc)) - created
    if elapsed.total_seconds() < 0:
        raise Unusable(f"the oldest seeded cluster's creation time {created.isoformat()} is in the future")
    return FleetAge(days=int(elapsed.total_seconds() // SECONDS_PER_DAY), created=created)


def load_gates(path: Path) -> dict[str, int]:
    """``{role: available_from_day}`` for every role with a gate past day 0.
    ``Unusable`` when the catalogue does not read or a gate is not a whole
    number of days."""
    import yaml  # lazy: the clock half imports with the stdlib alone

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Unusable(f"the fleet fixture catalogue {path} does not read ({exc})") from exc
    entries = doc.get(CATALOG_FIXTURES_KEY) if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise Unusable(f"the fleet fixture catalogue {path} carries no fixtures list")
    gates: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict) or CATALOG_GATE_KEY not in entry:
            continue
        day = entry[CATALOG_GATE_KEY]
        if isinstance(day, bool) or not isinstance(day, int) or day < 0:
            raise Unusable(f"the fleet fixture catalogue {path} gives {entry.get(CATALOG_ROLE_KEY)!r} an {CATALOG_GATE_KEY} of {day!r}")
        if day > 0:
            gates[str(entry.get(CATALOG_ROLE_KEY))] = day
    return gates


def _items(value: Any) -> list[Any]:
    """A list-valued key's entries; anything else holds none."""
    return value if isinstance(value, list) else []


def _check_roles(node: Any, found: set[str]) -> None:
    """Every ``fixture_role:`` and ``fixture_roles:`` entry in one check subtree."""
    if not isinstance(node, dict):
        return
    if isinstance(node.get(ROLE_KEY), str):
        found.add(node[ROLE_KEY])
    found.update(r for r in _items(node.get(ROLES_KEY)) if isinstance(r, str))
    for child in _items(node.get(CHILD_CHECKS_KEY)):
        _check_roles(child, found)


def case_roles(task_yaml: Path) -> set[str]:
    """Every fixture role one case names. Raises ``OSError``,
    ``UnicodeDecodeError`` or ``yaml.YAMLError`` on a file that will not read."""
    import yaml

    doc = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        return set()
    roles = {r for r in _items(doc.get(FIXTURES_KEY)) if isinstance(r, str)}
    for entry in _items(doc.get(SPEC_KEY)):
        if isinstance(entry, dict):
            _check_roles(entry.get(CHECK_KEY), roles)
    return roles


def age_reason(roles: set[str], gates: dict[str, int], age: FleetAge, project: str) -> str | None:
    """The reason a case's repetitions are recorded under, or None when every
    role it names is past its gate. One clause per gated role, label first."""
    hits = sorted(role for role in roles if gates.get(role, 0) > age.days)
    if not hits:
        return None
    clauses = [f"{label(role)}: available from day {gates[role]}" for role in hits]
    return (
        " | ".join(clauses)
        + f" (the seeded fleet on {project} is {age.days} day(s) old, from its oldest cluster's createTime"
        f" {age.created.isoformat()}; the case was not run before its audit can see the fixture)"
    )


def mark(tasks: list[Path], gates: dict[str, int], age: FleetAge, project: str, out_dir: Path, edited_cases: frozenset[str] = frozenset()) -> dict[str, str]:
    """Write ``<out_dir>/<case>`` for each case on a gated role, unless the
    drift module marked it already; return ``{case: reason}``. Every reason
    is settled before the first write, and a failed write takes back the
    marks this call wrote, so a crash never leaves part of the matrix excused."""
    import yaml

    out_dir.mkdir(parents=True, exist_ok=True)
    marked: dict[str, str] = {}
    for task in tasks:
        name = task.parent.name
        try:
            roles = case_roles(task)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            print(f"WARNING: fixture age: {task} does not read ({exc}); {name} is graded as usual", file=sys.stderr)
            continue
        reason = age_reason(roles, gates, age, project)
        if not reason:
            continue
        if name in edited_cases:
            print(f"Fixture age: {name} needs a fixture its audit cannot see yet, but this change edits the case, so it is graded as usual.", file=sys.stderr)
            continue
        target = out_dir / name
        if target.exists() and target.stat().st_size:
            continue
        marked[name] = reason
    written: list[Path] = []
    try:
        for name, reason in marked.items():
            target = out_dir / name
            written.append(target)
            target.write_text(reason + "\n", encoding="utf-8")
    except OSError:
        for target in written:
            target.unlink(missing_ok=True)
        raise
    return marked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", required=True, help="docs/designs/fleet-fixtures.yaml")
    parser.add_argument("--fleet-created", required=True, help="the leased project's seeded clusters' createTime, one per line")
    parser.add_argument("--project", default="the leased project", help="the leased project, for the reason")
    parser.add_argument("--out-dir", required=True, help="where to write one reason file per case")
    parser.add_argument("--changed-files", help="the paths the change under test edits, one per line, from the repository root")
    parser.add_argument("tasks", nargs="*", help="the matrix's task.yaml paths")
    args = parser.parse_args(argv)
    changed: set[str] = set()
    if args.changed_files:
        try:
            changed = {line.strip() for line in Path(args.changed_files).read_text(encoding="utf-8").splitlines() if line.strip()}
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Fixture age: the change's file list {args.changed_files} does not read ({exc}); every case is graded as usual.", file=sys.stderr)
            return 0
    deciding = sorted(changed & AGE_DECIDING_PATHS)
    if deciding:
        print(f"Fixture age: this change edits {', '.join(deciding)}, which decide the fixtures' age gates; every case is graded as usual.", file=sys.stderr)
        return 0
    edited_cases = frozenset(p[len(CASES_PREFIX):].split("/", 1)[0] for p in changed if p.startswith(CASES_PREFIX))
    try:
        age = fleet_age(Path(args.fleet_created))
        gates = load_gates(Path(args.catalog))
    except Unusable as exc:
        print(f"Fixture age: {exc}; every case is graded as usual.", file=sys.stderr)
        return 0
    marked = mark([Path(t) for t in args.tasks], gates, age, args.project, Path(args.out_dir), edited_cases)
    print(
        f"Fixture age: the seeded fleet on {args.project} is {age.days} day(s) old; "
        f"{len(marked)} case(s) in the matrix need a fixture its audit cannot see yet and are recorded as infrastructure without running.",
        file=sys.stderr,
    )
    for name, reason in sorted(marked.items()):
        print(f"  {name}: {reason}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
