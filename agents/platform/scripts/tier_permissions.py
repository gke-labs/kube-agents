"""The broker's side of a tier's permission set (#9367, phase one of #9329).

A Tier may carry read rules. The operator renders them into
``tier-permissions.json`` (the ``<agent>-a2a-tier-permissions`` ConfigMap), and
kube-proxy's task credential gate holds each of a profile worker's requests to
its tier's rules, request by request (kube-proxy/taskgate/tierrule.go).

The broker only sees a kubectl command line, not the API requests it makes, so
it can't apply those rules. It refuses a profile task's kubectl outright when
the task's tier is in the file instead: a narrowed tier's kubectl goes through
kube-proxy or doesn't run. A tier the file doesn't list is unchanged.

- A missing file narrows no tier: the operator renders it only while some tier
  sets permissions. A file that goes away after being there is logged once.
- A file that is there but can't be read or parsed refuses every profile
  task's kubectl, since the broker can't tell which tiers are narrowed. A good
  file read earlier stays in effect instead, as kube-proxy keeps its last good
  table.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass

LOGGER = logging.getLogger(__name__)

# The operator renders this on the broker (brokerTierPermissionsFileEnv).
# Unset or blank: no tier is narrowed.
TIER_PERMISSIONS_FILE_ENV = "CREDENTIAL_PROXY_TIER_PERMISSIONS_FILE"

# kube-proxy's ReasonTierPermissions: one rule id for the refusal on either path.
RULE_TIER_PERMISSIONS = "caller.tier-permissions"

REMOVED_MESSAGE = (
    "the tier permissions file is gone; tiers that had permissions are no longer refused kubectl through the broker"
)
FAILED_MESSAGE = "the tier permissions file couldn't be loaded; the last good one stays in effect"

# How much of a load failure the warning quotes.
FAILURE_LOG_LIMIT = 256


@dataclass(frozen=True)
class Decision:
    """Whether a tier's kubectl may run through the broker, and why not."""

    refused: bool
    message: str = ""


ALLOWED = Decision(False)


# The keys each object of the file may hold, spelled exactly: kube-proxy's
# reader refuses any other key, a key in another case and a repeated key, and
# so does this one, so the two read one table.
FILE_KEYS = frozenset({"tiers"})
TIER_KEYS = frozenset({"name", "hash", "error", "kubernetes"})
KUBERNETES_KEYS = frozenset({"rules"})
RULE_KEYS = frozenset({"apiGroups", "resources", "resourceNames", "verbs"})
# kube-proxy decodes these as strings and these as lists of strings, so a value
# of any other type, null included, fails its decode; here it raises.
TIER_STRING_KEYS = ("name", "hash", "error")
RULE_STRING_LIST_KEYS = ("apiGroups", "resources", "resourceNames", "verbs")


def _no_repeated_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"key {key!r} is repeated")
        out[key] = value
    return out


def _no_constant(name: str) -> object:
    # json accepts NaN, Infinity and -Infinity; Go's decoder doesn't.
    raise ValueError(f"{name} isn't JSON")


def _object(value: object, keys: frozenset[str], what: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{what} isn't an object")
    unknown = sorted(set(value) - keys)
    if unknown:
        raise ValueError(f"{what} has keys the file doesn't: {unknown}")
    return value


def parse_tier_names(raw: bytes) -> frozenset[str]:
    """The names of the tiers the file lists, rules or deny-all alike.

    Raises ValueError for anything that isn't the operator's shape, read as
    strictly as kube-proxy reads it: UTF-8 only, only the file's own keys,
    spelled exactly and none repeated, a ``tiers`` list of objects each with a
    non-empty string name, string ``hash`` and ``error``, rule fields that are
    lists of strings, no null anywhere, no NaN or Infinity, and no tier listed
    twice.
    """
    text = raw.decode("utf-8")  # strict, as kube-proxy refuses invalid UTF-8
    data = _object(
        json.loads(text, object_pairs_hook=_no_repeated_keys, parse_constant=_no_constant), FILE_KEYS, "the file"
    )
    if not isinstance(data.get("tiers"), list):
        raise ValueError('no "tiers" list')
    names = set()
    for entry in data["tiers"]:
        entry = _object(entry, TIER_KEYS, "a tier entry")
        for key in TIER_STRING_KEYS:
            if key in entry and not isinstance(entry[key], str):
                raise ValueError(f"a tier entry's {key} isn't a string")
        name = entry.get("name")
        if not name:
            raise ValueError("a tier entry with no name")
        if name in names:
            raise ValueError(f"tier {name!r} is listed twice")
        names.add(name)
        if "kubernetes" in entry:
            kubernetes = _object(entry["kubernetes"], KUBERNETES_KEYS, f"tier {name!r}'s kubernetes")
            rules = kubernetes.get("rules", [])
            if not isinstance(rules, list):
                raise ValueError(f"tier {name!r}'s rules aren't a list")
            for rule in rules:
                rule = _object(rule, RULE_KEYS, f"a rule of tier {name!r}")
                for key in RULE_STRING_LIST_KEYS:
                    if key in rule and not (
                        isinstance(rule[key], list) and all(isinstance(item, str) for item in rule[key])
                    ):
                        raise ValueError(f"a rule of tier {name!r} has a {key} that isn't a list of strings")
    return frozenset(names)


class TierPermissions:
    """The tier permissions file, re-read when it changes.

    ``decide`` is called once per profile kubectl command. It stats the file and
    re-reads it only when its size, modification time or inode changed, so an
    unchanged file costs one stat.
    """

    def __init__(self, path: str) -> None:
        self._path = path.strip()
        self._lock = threading.Lock()
        self._stat: tuple[int, int, int, int] | None = None
        self._names: frozenset[str] | None = None  # the last good file's tiers
        self._present = False
        self._unreadable = False
        self._last_failure = ""

    @classmethod
    def from_env(cls, environ: dict[str, str] | os._Environ[str] = os.environ) -> TierPermissions:
        return cls(environ.get(TIER_PERMISSIONS_FILE_ENV, ""))

    def _refresh(self) -> None:
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            if self._present:
                LOGGER.warning("%s path=%s", REMOVED_MESSAGE, self._path)
            self._stat, self._names, self._present, self._unreadable, self._last_failure = None, None, False, False, ""
            return
        except OSError as exc:
            self._fail(exc)
            return
        key = (st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)
        if self._present and key == self._stat:
            return
        try:
            with open(self._path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            self._stat = None
            return
        except OSError as exc:
            self._fail(exc)
            return
        self._stat, self._present = key, True
        try:
            names = parse_tier_names(raw)
        except Exception as exc:  # noqa: BLE001 -- any file that doesn't parse, a RecursionError included, fails closed
            self._fail(exc)
            return
        self._names, self._unreadable, self._last_failure = names, False, ""

    def _fail(self, exc: BaseException) -> None:
        self._present = True
        if self._names is None:
            self._unreadable = True
        failure = f"{type(exc).__name__}: {exc}"
        if failure != self._last_failure:
            self._last_failure = failure
            LOGGER.warning("%s path=%s error=%s", FAILED_MESSAGE, self._path, failure[:FAILURE_LOG_LIMIT])

    def decide(self, tier: str | None) -> Decision:
        """Whether a profile task at ``tier`` may run kubectl through the broker.

        ``tier`` None is a profile caller whose task credential named no tier:
        refused whenever any tier is narrowed, since the broker can't tell
        whether it is one of them.
        """
        if not self._path:
            return ALLOWED
        with self._lock:
            self._refresh()
            names, unreadable = self._names, self._unreadable
        if unreadable:
            return Decision(
                True,
                "The tier permissions file couldn't be read, so the broker can't tell whether this task's tier "
                "narrows what it may read; kubectl isn't run.",
            )
        if not names:
            return ALLOWED
        if tier is None or tier in names:
            return Decision(
                True,
                f"Tier {tier!r} has its own permissions, which only kube-proxy can check request by request; "
                "the broker doesn't run kubectl for it. Turn the profile kube-proxy route on "
                "(the operator's A2A_PROFILE_KUBE_PROXY) so the task's kubectl goes through kube-proxy.",
            )
        return ALLOWED
