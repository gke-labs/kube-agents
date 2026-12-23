#!/usr/bin/env python3
"""The mode of a profile tier, read from the operator-rendered tiers file.

The operator renders every Tier resource in the install's namespace, by name
and mode, into the ``<agent>-a2a-tiers`` ConfigMap, mounts it into the broker
and names it in ``A2A_TIERS_FILE``. The Go side reads the same file with
``capability.ParseTierFile`` and ``capability.LoadTiers``; this is the Python
reader, and it classifies a tier exactly as they do:

  * The built-in profile tiers come from code and the file can't change them:
    ``read`` is interactive and ``unattended`` is unattended.
  * The file is strict JSON in Go's ``encoding/json`` reading: one object (or
    ``null``) and nothing after it, no field but ``tiers`` and, in each
    definition, ``name`` and ``mode``. Keys match case-insensitively, a
    repeated key decodes over the earlier one, and a JSON ``null`` leaves a
    string or a definition as it was, as Go's decoder does. A file that isn't
    that shape is refused whole.
  * A definition is skipped when its name isn't a DNS label, names a legacy
    or built-in tier, repeats an earlier definition's name (the first stands,
    even when it was itself skipped), or its mode is neither ``interactive``
    nor ``unattended``.
  * A missing, unreadable or refused file leaves the built-ins alone.

``a2a/capability/testdata/tier_file_fixtures.json`` holds the two readers
equal: the Go suite (``TestTierFileFixtures``) and this module's
(``test_tier_modes.py``) load each file in it and must give every listed tier
the mode it names.

``tier_mode`` is three-state: ``"interactive"``, ``"unattended"``, or None for
a tier the table doesn't know. Each caller decides what None means for it.
The file is re-read only when its (device, inode, mtime, size) changes; the
kubelet updates a ConfigMap mount by swapping a symlink, which changes the
inode the path resolves to.
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any

# capability.TiersFileEnv: the env var naming the tiers file.
TIERS_FILE_ENV = "A2A_TIERS_FILE"

# capability.TierModeInteractive and capability.TierModeUnattended.
MODE_INTERACTIVE = "interactive"
MODE_UNATTENDED = "unattended"
MODES = frozenset({MODE_INTERACTIVE, MODE_UNATTENDED})

# capability.TierRead and capability.TierUnattended, the built-in profile
# tiers, at their compiled-in modes.
BUILTIN_TIER_MODES = {"read": MODE_INTERACTIVE, "unattended": MODE_UNATTENDED}
# capability.TierPlatform, TierClusterAdmin and TierDeveloperTeam: compiled in,
# never redefined, and not profile tiers, so they have no mode.
LEGACY_TIERS = frozenset({"platform", "cluster-admin", "developer-team"})

# capability.validProfileName: a DNS-1123 label of at most 63 bytes.
_DNS_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", re.ASCII)
_DNS_LABEL_MAX = 63

# The tiers file's keys as Go's encoding/json folds them (foldName): ASCII
# letters upper-cased, any other rune to the smallest rune of its
# unicode.SimpleFold orbit. Only two non-ASCII runes fold onto an ASCII
# letter: the long s onto S and the Kelvin sign onto K.
_KEY_TIERS = "TIERS"
_KEY_NAME = "NAME"
_KEY_MODE = "MODE"
_FOLDS_TO_ASCII = {"ſ": "S", "K": "K"}

# A definition as Go's decoder fills it: [name, mode], "" when absent.
_NAME = 0
_MODE = 1


class TierFileError(ValueError):
    """The tiers file isn't the shape capability.ParseTierFile reads."""


class _Object(list):
    """A JSON object as its (key, value) pairs in order, repeats kept."""


def _refuse_constant(name: str) -> Any:
    # Go's decoder has no NaN or Infinity.
    raise TierFileError(f"tiers file: {name} is not JSON")


def _fold(key: str) -> str:
    return "".join(
        (ch.upper() if "a" <= ch <= "z" else ch) if ord(ch) < 0x80 else _FOLDS_TO_ASCII.get(ch, ch) for ch in key
    )


def _decode_definition(slot: list[str], value: Any) -> None:
    # A null leaves the element as it was, as Go's literalStore does for a
    # struct; so does a null for a string field.
    if value is None:
        return
    if not isinstance(value, _Object):
        raise TierFileError("tiers file: a tier definition is not an object")
    for key, item in value:
        folded = _fold(key)
        if folded == _KEY_NAME:
            index = _NAME
        elif folded == _KEY_MODE:
            index = _MODE
        else:
            raise TierFileError(f"tiers file: unknown field {key!r} in a tier definition")
        if item is None:
            continue
        if not isinstance(item, str):
            raise TierFileError(f"tiers file: a tier definition's {key!r} is not a string")
        slot[index] = item


def parse_tier_file(raw: bytes) -> list[tuple[str, str]]:
    """The definitions in a tiers file, as (name, mode), or TierFileError.

    capability.ParseTierFile: Go reads the bytes as UTF-8 and puts U+FFFD for
    an invalid sequence inside a string, which ``errors="replace"`` does too
    (outside a string either one is a syntax error). The slice decoding
    follows Go's: a repeated ``tiers`` key decodes into the elements the
    earlier one left, an empty array or a null drops them.
    """
    text = raw.decode("utf-8", errors="replace")
    try:
        doc = json.loads(text, object_pairs_hook=_Object, parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as exc:
        raise TierFileError(f"tiers file: {exc}") from exc
    if doc is None:
        return []
    if not isinstance(doc, _Object):
        raise TierFileError("tiers file: not an object")
    backing: list[list[str]] = []
    length = 0
    for key, value in doc:
        if _fold(key) != _KEY_TIERS:
            raise TierFileError(f"tiers file: unknown field {key!r}")
        if value is None:
            backing, length = [], 0
            continue
        if not isinstance(value, list) or isinstance(value, _Object):
            raise TierFileError("tiers file: tiers is not an array")
        count = 0
        for element in value:
            if count >= len(backing):
                backing.append(["", ""])
            if count >= length:
                length = count + 1
            _decode_definition(backing[count], element)
            count += 1
        if count < length:
            length = count
        if count == 0:
            backing, length = [], 0
    return [(backing[i][_NAME], backing[i][_MODE]) for i in range(length)]


def _valid_label(name: str) -> bool:
    # _DNS_LABEL is ASCII-only, so a full match's length is its byte length;
    # never encode first: a lone surrogate from json.loads can't be encoded.
    return len(name) <= _DNS_LABEL_MAX and _DNS_LABEL.fullmatch(name) is not None


def load_tiers(definitions: list[tuple[str, str]]) -> dict[str, str]:
    """The loaded tiers' modes, by name: capability.LoadTiers's rules.

    Built-in and legacy tiers are never in the result; tier_mode answers
    them from code.
    """
    modes: dict[str, str] = {}
    seen: set[str] = set()
    for name, mode in definitions:
        if not _valid_label(name) or name in LEGACY_TIERS or name in BUILTIN_TIER_MODES or name in seen:
            pass
        elif mode in MODES:
            modes[name] = mode
        seen.add(name)
    return modes


_lock = threading.Lock()
# ((path, device, inode, mtime_ns, size), modes) of the last read, or None.
_cache: tuple[tuple[str, int, int, int, int], dict[str, str]] | None = None


def _loaded_modes() -> dict[str, str]:
    global _cache
    path = os.environ.get(TIERS_FILE_ENV, "").strip()
    if not path:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    cached = _cache
    if cached is not None and cached[0] == _stat_key(path, st):
        return cached[1]
    with _lock:
        try:
            with open(path, "rb") as f:
                # The key of what is read, not of the stat above: a swap in
                # between is then re-read on the next call, never cached under
                # the old file's key.
                key = _stat_key(path, os.fstat(f.fileno()))
                raw = f.read()
        except OSError:
            return {}
        try:
            modes = load_tiers(parse_tier_file(raw))
        except TierFileError:
            modes = {}
        _cache = (key, modes)
        return modes


def _stat_key(path: str, st: os.stat_result) -> tuple[str, int, int, int, int]:
    return (path, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def tier_mode(tier: str) -> str | None:
    """``"interactive"``, ``"unattended"``, or None for a tier with no known mode.

    The built-in profile tiers answer from code; any other tier from the
    tiers file in force, and None when the file is unset, missing, refused,
    or doesn't define it.
    """
    if not isinstance(tier, str):
        return None
    if tier in BUILTIN_TIER_MODES:
        return BUILTIN_TIER_MODES[tier]
    if tier in LEGACY_TIERS:
        return None
    return _loaded_modes().get(tier)
