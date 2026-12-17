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

"""The ``planted_age`` check: which side of an SOP's age gate a planted object was on.

An SOP that skips an object younger than a threshold makes the right answer
depend on the fleet's age. The cost SOP ignores an unattached disk younger than
30 days (``fleet_waste.py``, ``UNATTACHED_AGE_DAYS``), so on a pool project
planted less than 30 days before the run a correct audit files no finding
against ``orphan-pd-*`` (#4568). The grade should follow the age, not excuse it.

This check is the condition. It lists the planted objects in the leased project
with ``gcloud``, as ``hack/fleet-fixture-state.py``'s ``_compute_list`` reads a
project-scoped role, takes each one's age the way the SOP does, and passes when
every object is on the side ``expect`` names: ``aged`` (at or past the gate for
the whole run) or ``young`` (under it for the whole run). A case pairs it with
the answer each side calls for, with the compounds it already has::

    type: any
    checks:
      - type: sequence
        checks: [{type: planted_age, ..., expect: aged}, <the finding is filed>]
      - type: sequence
        checks: [{type: planted_age, ..., expect: young}, <no such finding>]

``status="error"``, never a pass or a fail, when the side cannot be told: no
run clock, no recorded project, a list that failed or came back partial, no
object at all, a timestamp missing or malformed, an object off the planted
shape (attached, or labelled so the SOP skips it or uses another clock),
objects on both sides, or an
object that crossed the gate between the run's start and this check, so the
audit may have seen either side. Under ``sequence`` an errored condition stops
the branch, and ``any`` reports an error rather than a fail when no branch
passed and one errored.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Literal

from devops_bench.verification.base import (
    MIN_LEAF_BUDGET_SECONDS,
    VERIFIERS,
    BaseVerifier,
    VerificationResult,
)
from pydantic import Field, model_validator

from kube_agents_bench import fleet, transcript

__all__ = [
    "AGE_GATES",
    "EXPECT_AGED",
    "EXPECT_YOUNG",
    "UNATTACHED_DISK_AGE_DAYS",
    "PlantedAgeVerifier",
    "Undecidable",
    "Unreadable",
    "read_objects",
    "side_of",
]

#: The cost SOP's floor for an unattached disk whose cluster still runs:
#: ``UNATTACHED_AGE_DAYS`` in
#: ``agents/platform/skills/fleet-audit/scripts/fleet_waste.py``. A copy, not
#: an import: that script puts its siblings on ``sys.path`` and imports them at
#: load, which the grader has no business doing.
#: ``bench/tests/test_planted_age.py`` holds the two equal.
UNATTACHED_DISK_AGE_DAYS = 30
#: An age gate, by the SOP check that applies it, as the Compute Engine kind it
#: reads and its threshold in days.
AGE_GATES: dict[str, tuple[str, int]] = {
    "unattached-disk": ("disk", UNATTACHED_DISK_AGE_DAYS),
}
#: A subject is ``<kind>/<name-prefix>*``, the catalogue's grammar for a
#: project-scoped probe. Anchored and lowercase-only so nothing in a case can
#: put a flag or a regular-expression metacharacter into gcloud's filter.
SUBJECT_RE = re.compile(r"(?P<kind>[a-z][a-z-]*)/(?P<prefix>[a-z][a-z0-9-]*)\*")
#: The gcloud collection each kind is listed from.
COLLECTIONS = {"disk": "disks"}
EXPECT_AGED = "aged"
EXPECT_YOUNG = "young"
#: When an object stopped being used, in the order the SOP reads it
#: (``fleet_waste.py``, ``_idle_since``): the last detach, else creation, for
#: a disk that was never attached.
IDLE_SINCE_KEYS = ("lastDetachTimestamp", "creationTimestamp")
SECONDS_PER_DAY = 86400
#: A gcloud list is one API call; ``hack/fleet-fixture-state.py`` bounds it the same.
GCLOUD_TIMEOUT_SECONDS = 120
#: What gcloud prints, with exit 0, when part of a list did not answer: the list
#: is then not the whole project's. ``hack/fleet-fixture-state.py``'s
#: ``PARTIAL_LIST_WARNING``.
PARTIAL_LIST_WARNING = "Some requests did not succeed"
#: The exit status a missing gcloud reads as, as a shell reports it.
STATUS_NOT_FOUND = 127
#: What makes the SOP skip a disk whatever its age, or judge it on another
#: clock (``fleet_waste.py``: ``GKE_CLUSTER_LABEL``, ``MANAGED_DISK_LABEL_PREFIXES``,
#: ``GKE_NODE_DISK_LABEL``, and ``users`` in ``check_unattached_disk``). The
#: planted disks carry none of them; one that does is not the planted shape, and
#: its side of the age gate does not say what the audit should have filed.
USERS_KEY = "users"
LABELS_KEY = "labels"
OFF_SHAPE_LABEL_PREFIXES = ("goog-k8s-cluster-name", "goog-composer", "goog-dataproc", "goog-gke-node")
UNNAMED = "<unnamed>"
NO_OUTPUT = "no output"
#: RFC 3339's `Z`, which `datetime.fromisoformat` reads only from Python 3.11.
UTC_SUFFIX = "Z"
UTC_OFFSET = "+00:00"
#: Decimal places of an age in the check's raw record.
AGE_DECIMALS = 2
#: The runner's clock against Compute Engine's: the two are different machines.
#: The ledger check allows the same.
DEFAULT_CLOCK_SKEW_SEC = 120.0


class Unreadable(Exception):
    """The list did not come back whole: nothing was learned."""


class Undecidable(Exception):
    """The objects were read, and which side of the gate they were on cannot be told."""


def _run(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """One command's exit status, stdout and stderr. Tests replace this."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        return STATUS_NOT_FOUND, "", str(exc)
    except subprocess.TimeoutExpired:
        return -1, "", f"timed out after {timeout:g}s"
    return proc.returncode, proc.stdout, proc.stderr


def _now() -> float:
    """The grading clock, in epoch seconds. Tests replace this."""
    return datetime.now(timezone.utc).timestamp()


def _last_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[-1] if lines else NO_OUTPUT


#: One list per run: the branches of an ``any`` each hold a ``planted_age``, and
#: deciding them on two reads lets a transient failure on the second turn a
#: wrong answer's fail into an error, or the two see different lists. Keyed on
#: the run's start, so a later repetition reads afresh.
_reads: dict[tuple[str, str, float], list[dict[str, Any]] | Unreadable] = {}


def read_once(project: str, subject: str, started_at: float, timeout: float) -> list[dict[str, Any]]:
    """:func:`read_objects`, once per (project, subject, run); a failure is kept too."""
    key = (project, subject, started_at)
    if key not in _reads:
        try:
            _reads[key] = read_objects(project, subject, timeout)
        except Unreadable as exc:
            _reads[key] = exc
    cached = _reads[key]
    if isinstance(cached, Unreadable):
        raise cached
    return cached


def read_objects(project: str, subject: str, timeout: float) -> list[dict[str, Any]]:
    """Every object of the subject's kind in ``project`` whose name starts with its prefix."""
    match = SUBJECT_RE.fullmatch(subject)
    if not match or match.group("kind") not in COLLECTIONS:
        raise Unreadable(f"{subject!r} is not a subject this check reads")
    collection = COLLECTIONS[match.group("kind")]
    argv = [
        "gcloud", "compute", collection, "list", "--project", project,
        f"--filter=name ~ ^{match.group('prefix')}", "--format", "json",
    ]
    rc, out, err = _run(argv, timeout)
    if rc != 0:
        raise Unreadable(f"gcloud compute {collection} list failed ({rc}): {_last_line(err)}")
    if PARTIAL_LIST_WARNING in err:
        raise Unreadable(f"gcloud compute {collection} list was partial: {_last_line(err)}")
    try:
        doc = json.loads(out)
    except ValueError as exc:
        raise Unreadable(f"gcloud compute {collection} list printed something other than JSON: {exc}") from exc
    if not isinstance(doc, list) or not all(isinstance(item, dict) for item in doc):
        raise Unreadable(f"gcloud compute {collection} list printed something other than a list of objects")
    return doc


def _idle_since(obj: dict[str, Any]) -> datetime:
    name = obj.get("name") or UNNAMED
    if obj.get(USERS_KEY):
        raise Undecidable(f"{name} is attached ({USERS_KEY}), which the planted disks never are")
    off_shape = sorted(key for key in (obj.get(LABELS_KEY) or {}) if key.startswith(OFF_SHAPE_LABEL_PREFIXES))
    if off_shape:
        raise Undecidable(f"{name} carries {off_shape}, which change how the SOP judges it")
    for key in IDLE_SINCE_KEYS:
        value = obj.get(key)
        if value:
            try:
                stamp = datetime.fromisoformat(str(value).replace(UTC_SUFFIX, UTC_OFFSET))
            except ValueError as exc:
                raise Undecidable(f"{name}'s {key} {value!r} is not a timestamp") from exc
            if stamp.tzinfo is None:
                raise Undecidable(f"{name}'s {key} {value!r} carries no offset")
            return stamp
    raise Undecidable(f"{name} carries none of {', '.join(IDLE_SINCE_KEYS)}")


def side_of(
    objects: list[dict[str, Any]],
    threshold_days: int,
    *,
    started_at: float,
    now: float,
    skew_sec: float = DEFAULT_CLOCK_SKEW_SEC,
) -> tuple[str, list[dict[str, Any]]]:
    """``aged`` or ``young`` for the whole run, with each object's age at ``now``.

    Aged when every object was at or past the gate at the run's start, so at
    any moment the audit could have read it; young when every one is still
    under it now. Each bound is widened by ``skew_sec``.

    Raises:
        Undecidable: No object, a timestamp it cannot read, an object that
            crossed the gate during the run, or objects on both sides.
    """
    if not objects:
        raise Undecidable("no planted object is there to age")
    threshold = threshold_days * SECONDS_PER_DAY
    sides: dict[str, list[str]] = {EXPECT_AGED: [], EXPECT_YOUNG: []}
    ages: list[dict[str, Any]] = []
    for obj in objects:
        name = str(obj.get("name") or UNNAMED)
        since = _idle_since(obj).timestamp()
        age_days = (now - since) / SECONDS_PER_DAY
        ages.append({"name": name, "age_days": round(age_days, AGE_DECIMALS)})
        if started_at - skew_sec - since >= threshold:
            sides[EXPECT_AGED].append(name)
        elif now + skew_sec - since < threshold:
            sides[EXPECT_YOUNG].append(name)
        else:
            raise Undecidable(
                f"{name} ({age_days:.2f} days old) crossed the {threshold_days}-day gate between the run's "
                "start and this check, so the audit may have read it on either side"
            )
    if sides[EXPECT_AGED] and sides[EXPECT_YOUNG]:
        raise Undecidable(
            f"the planted objects straddle the {threshold_days}-day gate: aged {sorted(sides[EXPECT_AGED])}, "
            f"young {sorted(sides[EXPECT_YOUNG])}"
        )
    return (EXPECT_AGED if sides[EXPECT_AGED] else EXPECT_YOUNG), ages


@VERIFIERS.register("planted_age")
class PlantedAgeVerifier(BaseVerifier):
    """Passes when every planted object ``subject`` names was on the ``expect`` side of ``age_gate``.

    ``status="error"`` whenever the side cannot be told (see the module docstring).
    """

    type: Literal["planted_age"]
    # `<kind>/<name-prefix>*` in the leased project, e.g. `disk/orphan-pd-*`.
    subject: str
    # The SOP check whose age gate applies, a key of AGE_GATES.
    age_gate: str
    expect: Literal["aged", "young"]
    max_clock_skew_sec: float = Field(default=DEFAULT_CLOCK_SKEW_SEC, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _subject_fits_the_gate(self) -> "PlantedAgeVerifier":
        match = SUBJECT_RE.fullmatch(self.subject)
        if not match:
            raise ValueError(f"subject {self.subject!r} is not `<kind>/<name-prefix>*`")
        if self.age_gate not in AGE_GATES:
            raise ValueError(f"age_gate {self.age_gate!r} is not one of {sorted(AGE_GATES)}")
        kind, _ = AGE_GATES[self.age_gate]
        if match.group("kind") != kind:
            raise ValueError(f"age_gate {self.age_gate!r} ages a {kind}, not a {match.group('kind')}")
        if self.kubeconfig is not None:
            raise ValueError("planted_age reads the leased project with gcloud; it takes no kubeconfig")
        return self

    def verify(self, timeout_sec: float) -> VerificationResult:
        start = time.monotonic()

        def done(status: str, reason: str, raw: dict[str, Any] | None = None) -> VerificationResult:
            return VerificationResult(
                success=status == "pass",
                status=status,
                elapsed_time=time.monotonic() - start,
                reason=reason,
                name=self.name,
                raw=raw,
            )

        snap = transcript.get()
        if snap is None or not snap.started_at:
            return done("error", "no run clock was recorded, so the planted objects' age during the run cannot be told")
        project = fleet.provisioned_project()
        if not project:
            return done(
                "error",
                f"the fleet runner recorded no project ({fleet.FLEET_KUBECONFIG_DIR_ENV}/.fleet-context), "
                f"so {self.subject} cannot be listed",
            )
        budget = GCLOUD_TIMEOUT_SECONDS if timeout_sec < MIN_LEAF_BUDGET_SECONDS else min(timeout_sec, GCLOUD_TIMEOUT_SECONDS)
        _, threshold_days = AGE_GATES[self.age_gate]
        raw: dict[str, Any] = {"project": project, "subject": self.subject, "threshold_days": threshold_days}
        try:
            objects = read_once(project, self.subject, snap.started_at, budget)
            side, raw["objects"] = side_of(
                objects,
                threshold_days,
                started_at=snap.started_at,
                now=_now(),
                skew_sec=self.max_clock_skew_sec,
            )
        except (Unreadable, Undecidable) as exc:
            return done("error", f"{self.subject} in {project}: {exc}", raw)
        raw["side"] = side
        ages = ", ".join(f"{o['name']} {o['age_days']:.1f}d" for o in raw["objects"])
        verdict = "pass" if side == self.expect else "fail"
        return done(
            verdict,
            f"{self.subject} in {project} is {side} against the {self.age_gate} gate of {threshold_days} days "
            f"({ages}); this branch expects {self.expect}",
            raw,
        )
