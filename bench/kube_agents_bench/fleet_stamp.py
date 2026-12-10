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

"""Which seeded-fleet tree the leased pool project was on, for the run record.

``hack/fleet_reconcile.py`` writes ``applied.json`` into each project it brings
to its tree (``gs://<project>-tf-state/seeded-fleet/applied.json``: ``commit``,
``fleet_tree``, ``finished_at``, ``build``). At lease, ``hack/ci-eval-pr.sh``
copies that object beside its artifacts and runs this module with it and the
fleet tree of the commit the run grades against (main's on a pull request,
HEAD elsewhere). The stamp it writes says what the marker recorded and whether
that tree is the graded one; ``bench-gate case`` and ``bench-gate suite`` read
it back through ``EVAL_LEASE_FLEET_FILE`` (:func:`from_env`) into
``lease_fleet`` in each case record and in ``eval-verdict.json``.

The marker is the reconciler's record of its last successful pass, not a read
of the fleet: a failed or hand apply leaves it as it was. A marker that is
missing, will not parse, is of another schema version, or names another
project gives ``source: unknown`` with the reason, never a guess. Informational:
nothing grades on it, and the only exit other than 0 is argparse's.

Run:  python -m kube_agents_bench.fleet_stamp --project P --applied F --out O [--graded-rev R --graded-tree T]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: The stamp's own schema, and the marker schema this module reads
#: (``APPLIED_SCHEMA_VERSION`` in hack/fleet_reconcile.py).
STAMP_VERSION = 1
APPLIED_SCHEMA_VERSION = 1
#: Where the fleet tree came from: the reconciler's marker, or nowhere.
SOURCE_APPLIED = "applied.json"
SOURCE_UNKNOWN = "unknown"
#: The environment variable naming the stamp file for ``bench-gate``, and the
#: key the stamp goes under in its documents.
LEASE_FLEET_ENV = "EVAL_LEASE_FLEET_FILE"
LEASE_FLEET_KEY = "lease_fleet"
#: A fleet tree is fleet_reconcile.fleet_tree's sha256 hex digest.
FLEET_TREE_RE = re.compile(r"^[0-9a-f]{64}$")
#: The marker's string fields carried into the stamp as they are.
APPLIED_TEXT_FIELDS = ("commit", "finished_at", "build")
#: How many characters of a tree or commit the log line shows.
SHORT_LEN = 12
#: Reasons for an unknown stamp.
REASON_NO_MARKER = "no applied.json was read for the project"
REASON_UNPARSABLE = "applied.json is not a JSON object"
REASON_SCHEMA = "applied.json schema_version %r is not %d"
REASON_PROJECT = "applied.json names project %r, not %r"
REASON_TREE = "applied.json carries no fleet tree"
REASON_STAMP_UNREADABLE = "the lease's fleet stamp at %s could not be read"


def _unknown(project: str, reason: str, graded_rev: str | None, graded_tree: str | None) -> dict[str, Any]:
    return {
        "version": STAMP_VERSION,
        "project": project,
        "source": SOURCE_UNKNOWN,
        "reason": reason,
        "fleet_tree": None,
        "graded_rev": graded_rev,
        "graded_fleet_tree": graded_tree,
        "matches_graded": None,
    }


def build_stamp(
    project: str,
    applied_text: str | None,
    graded_rev: str | None = None,
    graded_tree: str | None = None,
) -> dict[str, Any]:
    """The stamp for one lease: what ``applied_text`` (the marker's bytes, or
    None when it was not read) says, against the graded commit's tree."""
    graded_rev = graded_rev or None
    graded_tree = graded_tree if graded_tree and FLEET_TREE_RE.match(graded_tree) else None
    if applied_text is None:
        return _unknown(project, REASON_NO_MARKER, graded_rev, graded_tree)
    try:
        doc = json.loads(applied_text)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        return _unknown(project, REASON_UNPARSABLE, graded_rev, graded_tree)
    version = doc.get("schema_version")
    if version != APPLIED_SCHEMA_VERSION or isinstance(version, bool):
        return _unknown(project, REASON_SCHEMA % (version, APPLIED_SCHEMA_VERSION), graded_rev, graded_tree)
    if doc.get("project") != project:
        return _unknown(project, REASON_PROJECT % (doc.get("project"), project), graded_rev, graded_tree)
    tree = doc.get("fleet_tree")
    if not isinstance(tree, str) or not FLEET_TREE_RE.match(tree):
        return _unknown(project, REASON_TREE, graded_rev, graded_tree)
    stamp: dict[str, Any] = {
        "version": STAMP_VERSION,
        "project": project,
        "source": SOURCE_APPLIED,
        "fleet_tree": tree,
    }
    for field in APPLIED_TEXT_FIELDS:
        value = doc.get(field)
        stamp[field] = value if isinstance(value, str) and value else None
    stamp["graded_rev"] = graded_rev
    stamp["graded_fleet_tree"] = graded_tree
    stamp["matches_graded"] = (tree == graded_tree) if graded_tree else None
    return stamp


def from_env(environ: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """The stamp ``EVAL_LEASE_FLEET_FILE`` names; None when the variable is
    unset (a run that took no stamp writes the documents it always wrote), and
    an unknown stamp when it is set but the file will not read as one."""
    env = os.environ if environ is None else environ
    path = (env.get(LEASE_FLEET_ENV) or "").strip()
    if not path:
        return None
    try:
        stamp = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stamp = None
    if not isinstance(stamp, dict) or stamp.get("source") not in (SOURCE_APPLIED, SOURCE_UNKNOWN):
        return _unknown("", REASON_STAMP_UNREADABLE % path, None, None)
    return stamp


def summary(stamp: Mapping[str, Any]) -> str:
    """One log line for the stamp."""
    def short(value: Any) -> str:
        return str(value)[:SHORT_LEN] if value else "?"

    if stamp.get("source") != SOURCE_APPLIED:
        return f"Leased project {stamp.get('project')}: fleet tree unknown ({stamp.get('reason')})"
    match = {True: "matches", False: "differs from", None: "cannot be compared with"}[stamp.get("matches_graded")]
    return (
        f"Leased project {stamp.get('project')}: fleet tree {short(stamp.get('fleet_tree'))} "
        f"(applied at {short(stamp.get('commit'))}, {stamp.get('finished_at') or '?'}), "
        f"which {match} the graded tree {short(stamp.get('graded_fleet_tree'))} at {short(stamp.get('graded_rev'))}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True, help="the leased pool project")
    parser.add_argument("--applied", required=True, help="the copied applied.json; a missing file is an unknown stamp")
    parser.add_argument("--out", required=True, help="where to write the stamp")
    parser.add_argument("--graded-rev", default="", help="the commit the run grades against")
    parser.add_argument("--graded-tree", default="", help="that commit's fleet tree (fleet_reconcile.fleet_tree)")
    args = parser.parse_args(argv)
    try:
        applied_text: str | None = Path(args.applied).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        applied_text = None
    stamp = build_stamp(args.project, applied_text, args.graded_rev, args.graded_tree)
    try:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"WARNING: could not write the lease's fleet stamp to {args.out}: {exc}", file=sys.stderr)
    print(summary(stamp))
    return 0


if __name__ == "__main__":
    sys.exit(main())
