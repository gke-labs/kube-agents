"""Upload a trusted nightly's recorded answers, from graded runs, to the shared replay cache.

A nightly whose proxy runs in record mode saves answers in the proxy pods
(replay_cache.py). collect_shadow.py copies them out of the cluster while the
eval runs, with the lines and the stored request text, into a directory on the
job's own machine (`--keep-dir`), and calls this every few minutes and once at
the end. Each call works out which run each recorded answer came from
(run_attribution.py) against the cases graded so far (bench-gate's
case-<name>.json under the artifacts directory), and uploads every answer a
graded attempt got, whatever bench-gate's outcome for it (pass, fail, infra,
blocked or not_applicable: each is a real model answer to a real input)
(examples/inference-replay/eval-design.md, "Save every real answer from graded
runs").

What goes up, under gs://<bucket>/replay-cache/<normalizer version>/:
- `alts/<fingerprint>-<answer>.json`: one answer to a request, flat
  (replay_cache.py nests them one directory per fingerprint), named by the
  hash of the answer exactly as stored, opaque ids and signatures aside (the
  log line's `stored_answer_hash`), so every distinct stored answer the
  night's runs gave to a key has a name of its own. One goes up when any
  storable line whose `stored_answer_hash` is that name,
  recorded or not, is attributed to a graded attempt, passing or failing
  (run_attribution.Attribution.decide_alternate): runs that give the same
  answer save it once. A line is attributed by its card, or with no card of
  its own by its eval run tag (`eval_run`) alone, and never when the two name
  different runs; an untagged line with no card, a retried attempt's line and
  traffic no graded run owns are no evidence. The key already holds the normalizer
  version, the LiteLLM config checksum and image, so answers no other run
  could hit cost space only; the version prefix lets a reader fetch only its
  own.
- `answers/<fingerprint>.json`: the older layout's one answer per key, by the
  same rule, for a pod cache an older proxy wrote; record mode writes
  alternates now.
- `slots/<slot key>.json`: a slot pointer to a fingerprint, only once an
  answer to that fingerprint went up. The pointer names the key, not one of
  its answers: replay chooses among the answers the lane loaded for it.
- `variants/<context>-<answer>.json`: every answer a recording gave at a point,
  flat (replay_cache.py nests them one directory per context). A variant only
  vouches that a model really wrote an earlier answer in a history; what is
  served always comes from an answer above.
- `messages/<hash>.json`: the normalized, scrubbed messages a replay miss's
  snippets are drawn from, and, for an answer recorded before entries noted
  `earlier_answers_silent`, an answer slot's check that the recorded
  request's earlier answers were silent reads.
And gs://<bucket>/replay-cache/builds/<build>/publish-<ms>.json, one per call
that changed anything: the graded runs and their outcomes, what was decided,
how many requests' tags and cards named different runs, and the objects this call confirmed are in the bucket (uploaded now, or there
already from an earlier night), each with its size in this night's copy and,
for a slot, the fingerprint of the answer it points at; under `produced`,
per fingerprint, the answers (alternates) this call confirmed and so this
night's graded runs gave; and under `produced_counts`, for every alternate
the build has confirmed so far, how many of its producing requests were
attributed to graded runs (run_attribution.Attribution.graded_count); and
under `root_counts`, the same counts summed by conversation root: the root of
an alternate's key is its recorded request's settings hash and first message
(the saved entry's `diag_settings_hash` and `diag_message_hashes[0]`, or
`message_hashes[0]` in an entry saved before the diagnosis hashes), so a
change to an agent's system prompt, tool schemas or request settings between
two nights shows as a root one night has and the other lacks. The replay lane reads these to fetch
exactly the answers recent nightlies produced, to weigh them, and to decide
whether two nights may pool (fetch_cache.py), and to compare verdicts
(lane_report.py).
And gs://<bucket>/replay-cache/bundles/<build>/bundle-<ms>.tar.gz, one per
record that confirms a served object, at the record's own time: a gzip-compressed
tar of every answer, alternate, slot and variant the record confirms that
this call wrote, by its upload's manifest (one --no-clobber found already in
the bucket is an earlier night's write-once copy, which can differ from
tonight's, so it is left out and the fetch downloads it on its own; stored
messages stay single objects), each as
`<version>/<object name>` at the size the record gives. The record names it
under `bundle`, with its sha256, size and members; a bundle that fails to
upload is left out of the record, and the fetch then downloads those objects
one by one. A bundle cut short by an error while it is written is abandoned
whole. Its upload has its own bound (BUNDLE_UPLOAD_TIMEOUT_SECONDS), and a call
too near the collector's deadline writes none, so a bundle never costs a
record its time. One per call rather than one at the end, so a night the
deadline cuts before its last call still has bundles for what it put up. Not
under builds/: a fetch from before bundles refuses any key there that is not
a record.

Every object is written once (`gcloud storage cp --no-clobber`, and the
recorder's grant cannot overwrite). An alternate's name is the hash of its
stored answer, so one an earlier night wrote under the same name
holds the same answer to the same request; tonight's graded runs producing it is what the
record says. An older-layout answer's name is only its key, so there the
first night to record a key keeps it. An answer no graded run has produced yet
waits for a later call (bench-gate names the graded attempt only once it
grades the case); the last call refuses what is still undecided.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import replay_cache
import run_attribution as RA
import schema as F

CACHE_ROOT = "replay-cache"
BUILDS_DIR = "builds"
PUBLISH_RECORD_PREFIX = "publish-"
PODS_DIR = "pods"
POD_LOGS_DIR = "logs"
POD_CACHE_DIR = "cache"
ANSWERS = replay_cache.ANSWERS_DIR
ALTS = replay_cache.ALTS_DIR
SLOTS = replay_cache.SLOTS_DIR
VARIANTS = replay_cache.VARIANTS_DIR
MESSAGES = replay_cache.MESSAGES_DIR
# Upload order: an answer before the slot pointing at it.
UPLOAD_ORDER = (ANSWERS, ALTS, VARIANTS, SLOTS, MESSAGES)
JSON_SUFFIX = replay_cache.JSON_SUFFIX
VARIANT_SEPARATOR = "-"
SEGMENT_SUFFIX = ".jsonl"
HEX = replay_cache.CACHE_HEX
SAFE_HEX = re.compile(rf"^{HEX}\Z")
# A cache object's name under the version prefix: replay_cache.CACHE_REL_RE's
# layout with each variant and alternate flattened to one name,
# `variants/<context>-<answer>.json` and `alts/<fingerprint>-<answer>.json`.
OBJECT_NAME_RE = re.compile(replay_cache.CACHE_LAYOUT_PATTERN.replace(replay_cache.VARIANT_JOINER, re.escape(VARIANT_SEPARATOR)))
NORMALIZER_VERSION_RE = re.compile(r"^[0-9a-f]{16}\Z")
POD_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?\Z")
# A build id as a path segment: hack/ci-env.sh's REPLAY_SHADOW_BUILD_RE, which
# tests/test_ci_replay_shadow.py holds equal to this.
BUILD_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
BUILD_RE = re.compile(rf"^{BUILD_PATTERN}\Z")
# A publish record's fields, read by fetch_cache.py and lane_report.py.
RECORD_BUILD = "build"
RECORD_FINAL = "final"
RECORD_RUNS = "runs"
RECORD_DECISIONS = "decisions"
RECORD_LOST_LINES = "lost_lines"
# How many of the build's logged requests carry a tag and a card naming
# different runs (run_attribution.Attribution.disagreements); each refuses the
# answer it gave. Not zero means the tags or the cards are wrong somewhere.
RECORD_TAG_CARD_DISAGREEMENTS = "tag_card_disagreements"
RECORD_OBJECTS = "objects"
# Per normalizer version, per fingerprint, the identities of the answers this
# night's graded runs gave (the alternates this record confirms): what the
# lane may load (fetch_cache.py), so a served answer is never older than the
# night that produced it.
RECORD_PRODUCED = "produced"
# Per normalizer version, per fingerprint, per answer: how many times this
# build's graded runs, passing or failing, produced each alternate it has
# confirmed so far, in this call or an earlier one
# (run_attribution.Attribution.graded_count), counted
# again on every call, so a build's newest record holds its fullest count. The
# lane serves a key's answers in proportion to these (fetch_cache.py); a record
# written before it has none, and each answer it produced counts once.
RECORD_PRODUCED_COUNTS = "produced_counts"
# Per normalizer version, per conversation root (ROOT_RE), how many times this
# build's graded runs produced an alternate whose key starts from that root:
# RECORD_PRODUCED_COUNTS summed by root, counted again on every call, so the
# newest record holds the fullest count. The lane compares two nights' roots
# to decide whether they pool (fetch_cache.py); a record written before it
# has none, and the lane then pools as it did before.
RECORD_ROOT_COUNTS = "root_counts"
# A root is `<diag_settings_hash>-<diag_message_hashes[0]>` of the saved entry:
# the request settings (tools, model, LiteLLM setup) and the first (system)
# message, each normalized on its own (diagnosis.py), so neither drifts with
# the rest of the conversation. The key's `message_hashes[0]` shares one
# placeholder mapping with the tools and later messages, so the same system
# prompt can hash differently from one request to the next; it stands in only
# for an entry saved before `diag_message_hashes`.
ROOT_SEPARATOR = "-"
ROOT_RE = re.compile(rf"^{HEX}{re.escape(ROOT_SEPARATOR)}{HEX}\Z")
# The recording job: its Prow job name, the install mode it graded (next; a
# record written before every install ran the A2A stack may read today), its
# forge (github when EVAL_FORGE is unset) and the commit its checkout was at
# (empty when git could not say; records written before it have none). The
# lane fetches objects only from records whose mode and forge match its own
# run's, so a GitLab night's answers, or an old today-mode night's, which it
# can't hit, never take its room, and replays on the newest night's commit
# (fetch_cache.py --print-commit).
RECORD_JOB = "job"
JOB_NAME = "name"
JOB_MODE = "mode"
JOB_FORGE = "forge"
JOB_COMMIT = "commit"
# A full SHA-1 commit id, as `git rev-parse HEAD` prints it (hack/ci-env.sh's
# REPLAY_COMMIT_RE, which tests/test_ci_replay_shadow.py holds equal to this).
COMMIT_PATTERN = r"[0-9a-f]{40}"
COMMIT_RE = re.compile(rf"^{COMMIT_PATTERN}\Z")
MODE_NEXT = "next"
MODE_TODAY = "today"
DEFAULT_FORGE = "github"
RUN_CASE = "case"
RUN_REP = "rep"
RUN_OUTCOME = "outcome"
# Each object a record confirms: its name, its size in the recorder's copy, and
# for a slot the fingerprint of the answer it points at.
OBJECT_NAME = "name"
OBJECT_BYTES = "bytes"
OBJECT_TARGET = "target"
MS_PER_SECOND = 1000
GCLOUD_TIMEOUT_SECONDS = 300.0
TEXT_ENCODING = "utf-8"
UPLOAD_STAGING_PREFIX = "replay-cache-publish-"
RECORD_STAGING_PREFIX = "replay-cache-record-"
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,61}[a-z0-9]\Z")
# Each call's bundle: one gzip-compressed tar of the served objects its record
# confirms, so a fetch downloads one object per call instead of one per answer
# (fetch_cache.py). Under replay-cache/bundles/<build>/, never builds/: a fetch
# from before bundles refuses any key under builds/ that is not a record.
BUNDLES_DIR = "bundles"
BUNDLE_PREFIX = "bundle-"
BUNDLE_SUFFIX = ".tar.gz"
BUNDLE_NAME_RE = re.compile(rf"^{re.escape(BUNDLE_PREFIX)}[0-9]{{1,16}}{re.escape(BUNDLE_SUFFIX)}\Z")
# The kinds a bundle holds: what replay serves. Stored messages, read only to
# diagnose a miss, stay single objects.
BUNDLED_KINDS = (ANSWERS, ALTS, SLOTS, VARIANTS)
# A member's name in the archive: `<normalizer version>/<object name>`.
BUNDLE_MEMBER_SEPARATOR = "/"
# The record's RECORD_BUNDLE: the archive's base name, its sha256 (hex) and
# size, and its members by name. Left out when the call bundled nothing or the
# bundle did not upload.
RECORD_BUNDLE = "bundle"
BUNDLE_NAME = "name"
BUNDLE_SHA256 = "sha256"
BUNDLE_BYTES = "bytes"
BUNDLE_MEMBERS = "members"
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
# gzip's default level: on a night's 2,590 alternates (15.6 MB) it wrote 0.6%
# more than level 9 in two thirds of the time, and each call runs on the
# nightly's deadline.
BUNDLE_COMPRESS_LEVEL = 6
# A bundle's upload gets its own bound, well under a record's, and a call
# leaves this long for its record after it: a bundle is an optimisation, the
# record is what the lane reads. With less than BUNDLE_MIN_UPLOAD_SECONDS
# left for the bundle once that is kept back, the call writes none, and the
# fetch downloads its objects one by one.
BUNDLE_UPLOAD_TIMEOUT_SECONDS = 60.0
BUNDLE_RECORD_RESERVE_SECONDS = 30.0
BUNDLE_MIN_UPLOAD_SECONDS = 10.0
# The publish report's `bundle`: what this call's bundle came to.
BUNDLE_UPLOADED = "uploaded"
BUNDLE_NONE = "none"
BUNDLE_FAILED = "failed"
BUNDLE_SKIPPED_DEADLINE = "skipped_deadline"
# Every member's header is the same apart from its name and size, so a bundle's bytes depend on its content alone.
BUNDLE_MEMBER_MODE = 0o644
BUNDLE_MTIME = 0
HASH_CHUNK_BYTES = 1024 * 1024
# `gcloud storage cp --manifest-path` writes one CSV row per source: its
# Result is OK for an object this copy wrote and skip for one --no-clobber
# found already in the bucket. A bundle holds only objects this call wrote,
# so what it gives is the bucket's write-once copy.
UPLOAD_MANIFEST_NAME = "upload-manifest.csv"
MANIFEST_SOURCE = "Source"
MANIFEST_RESULT = "Result"
MANIFEST_WRITTEN = "OK"

# Why an answer was not uploaded, beside run_attribution's decisions.
NO_RECORDING_LINE = "no_recording_line"
VERSION_MISMATCH = "version_mismatch"
UNREADABLE = "unreadable"

Run = Callable[..., Optional[subprocess.CompletedProcess]]


def cache_prefix(bucket: str, version: str) -> str:
    return f"gs://{bucket}/{CACHE_ROOT}/{version}"


def bundle_member(version: str, name: str) -> str:
    """A bundled object's member name: its version, then its object name."""
    return f"{version}{BUNDLE_MEMBER_SEPARATOR}{name}"


def write_bundle(path: str, members: Sequence[Tuple[str, str, int]]) -> List[str]:
    """Write a bundle of (member name, local path, size) to `path`; returns the members written.

    A file that is gone, or no longer the size its record gives (copied over
    since it went up), is left out before its header is written, so every
    member is what the record describes; the fetch downloads one left out on
    its own. An OSError once a member's header is written (the file shrank
    while it was read, the disk filled) leaves a member cut short, so it is
    raised and the whole bundle abandoned.
    """
    written: List[str] = []
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=BUNDLE_COMPRESS_LEVEL,
                                                mtime=BUNDLE_MTIME) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for member, local, size in sorted(members):
            try:
                handle = open(local, "rb")
                same = os.fstat(handle.fileno()).st_size == size
            except OSError:
                continue
            with handle:
                if not same:
                    continue
                info = tarfile.TarInfo(member)
                info.size, info.mode, info.mtime = size, BUNDLE_MEMBER_MODE, BUNDLE_MTIME
                archive.addfile(info, handle)
            written.append(member)
    return written


def written_names(manifest: str, items: Dict[str, str]) -> Set[str]:
    """The names among `items` an upload's manifest says it wrote (UPLOAD_MANIFEST_NAME); none when it can't be read."""
    by_base = {os.path.basename(name): name for name in items}
    written: Set[str] = set()
    try:
        with open(manifest, newline="", encoding=TEXT_ENCODING) as handle:
            for row in csv.DictReader(handle):
                # By base name, which a plain path and a file:// URL share.
                name = by_base.get(os.path.basename(row.get(MANIFEST_SOURCE) or ""))
                if name is not None and row.get(MANIFEST_RESULT) == MANIFEST_WRITTEN:
                    written.add(name)
    except (OSError, csv.Error, UnicodeDecodeError):
        return set()
    return written


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def object_name(sub: str, rel: str) -> Optional[str]:
    """The object name (under the version prefix) for a pod cache file `<sub>/<rel>`; None if it isn't one."""
    if not replay_cache.CACHE_REL_RE.match(f"{sub}/{rel}"):
        return None
    if sub in (VARIANTS, ALTS):
        context, answer = rel.split("/")
        return f"{sub}/{context}{VARIANT_SEPARATOR}{answer}"
    return f"{sub}/{rel}"


def alternate_parts(name: str) -> Optional[Tuple[str, str]]:
    """(fingerprint, answer identity) of an alternate's object name, or None for any other name."""
    if not name.startswith(ALTS + "/") or not OBJECT_NAME_RE.match(name):
        return None
    fingerprint, _, answer = name[len(ALTS) + 1: -len(JSON_SUFFIX)].partition(VARIANT_SEPARATOR)
    return fingerprint, answer


def answered_key(name: str) -> Optional[str]:
    """The fingerprint an answer object (either layout) answers, or None for any other name."""
    parts = alternate_parts(name)
    if parts is not None:
        return parts[0]
    if name.startswith(ANSWERS + "/") and OBJECT_NAME_RE.match(name):
        return name[len(ANSWERS) + 1: -len(JSON_SUFFIX)]
    return None


def produced(names: Iterable[str]) -> Dict[str, List[str]]:
    """RECORD_PRODUCED for one version: each fingerprint's answer identities among `names`, sorted."""
    out: Dict[str, List[str]] = {}
    for name in names:
        parts = alternate_parts(name)
        if parts is not None:
            out.setdefault(parts[0], []).append(parts[1])
    return {fingerprint: sorted(answers) for fingerprint, answers in sorted(out.items())}


def entry_root(entry: Dict[str, object]) -> str:
    """A saved entry's conversation root (RECORD_ROOT_COUNTS), or empty when the entry lacks either hash.

    The first message's hash is `diag_message_hashes[0]`; `message_hashes[0]`
    only when the entry has no `diag_message_hashes` (saved before them).
    """
    settings = entry.get(replay_cache.ENTRY_DIAG_SETTINGS_HASH)
    hashes = entry.get(replay_cache.ENTRY_DIAG_MESSAGE_HASHES)
    if hashes is None:
        hashes = entry.get(replay_cache.ENTRY_MESSAGE_HASHES)
    first = hashes[0] if isinstance(hashes, list) and hashes else None
    root = f"{settings}{ROOT_SEPARATOR}{first}" if isinstance(settings, str) and isinstance(first, str) else ""
    return root if ROOT_RE.match(root) else ""


def read_json(path: str):
    return RA.read_json(path)


def pod_dirs(keep_dir: str) -> List[Tuple[str, str]]:
    """(pod name, its directory) for every pod the collector kept files from."""
    root = os.path.join(keep_dir, PODS_DIR)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [(n, os.path.join(root, n)) for n in names if POD_NAME_RE.match(n) and os.path.isdir(os.path.join(root, n))]


def segment_paths(pod_dir: str) -> List[str]:
    logs = os.path.join(pod_dir, POD_LOGS_DIR)
    try:
        return sorted(os.path.join(logs, n) for n in os.listdir(logs) if n.endswith(SEGMENT_SUFFIX))
    except OSError:
        return []


def pod_version(segments: Sequence[str], known: Optional[Dict[str, str]] = None) -> str:
    """The normalizer version the pod's proxy started with (its start line), or empty.

    `known`, kept between calls, maps a segment already read to the version it gave.
    """
    for path in segments:
        if known is not None and path in known:
            return known[path]
        try:
            with open(path, encoding=TEXT_ENCODING) as handle:
                for raw in handle:
                    try:
                        entry = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get(F.EVENT) == F.START_EVENT:
                        version = str(entry.get(F.NORMALIZER_VERSION) or "")
                        if NORMALIZER_VERSION_RE.match(version):
                            if known is not None:
                                known[path] = version
                            return version
        except OSError:
            continue
    return ""


def pod_files(pod_dir: str, sub: str) -> List[Tuple[str, str]]:
    """(object name, local path) of every kept cache file under `sub` in one pod."""
    base = os.path.join(pod_dir, POD_CACHE_DIR, sub)
    out: List[Tuple[str, str]] = []
    for dirpath, _, names in os.walk(base):
        for name in names:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            rel = os.path.relpath(path, base).replace(os.sep, "/")
            obj = object_name(sub, rel)
            if obj is not None:
                out.append((obj, path))
    return sorted(out)


@dataclass
class Selection:
    """What one call decided: objects to upload by version, and the counts behind them."""

    objects: Dict[str, Dict[str, Dict[str, str]]] = field(default_factory=dict)  # version -> sub -> name -> path
    answered: Set[Tuple[str, str]] = field(default_factory=set)  # (version, fingerprint) with an answer selected
    slot_targets: Dict[str, Dict[str, str]] = field(default_factory=dict)  # version -> slot object -> fingerprint
    decisions: Dict[str, int] = field(default_factory=dict)
    runs: List[RA.Run] = field(default_factory=list)
    lost_lines: int = 0
    disagreements: int = 0
    # version -> fingerprint -> answer -> graded producer count (RECORD_PRODUCED_COUNTS),
    # for every alternate already in the bucket or published by this call.
    counts: Dict[str, Dict[str, Dict[str, int]]] = field(default_factory=dict)

    def add(self, version: str, sub: str, name: str, path: str) -> None:
        self.objects.setdefault(version, {}).setdefault(sub, {}).setdefault(name, path)
        key = answered_key(name)
        if key is not None:
            self.answered.add((version, key))

    def count(self, decision: str) -> None:
        self.decisions[decision] = self.decisions.get(decision, 0) + 1

    def set_count(self, version: str, parts: Tuple[str, str], count: int) -> None:
        self.counts.setdefault(version, {}).setdefault(parts[0], {})[parts[1]] = count


@dataclass
class State:
    """What a Publisher keeps between calls, so each call reads only what is new."""

    store: Optional[RA.Store] = None
    reader: RA.LogReader = field(default_factory=RA.LogReader)
    results: Dict[Tuple[str, int, int], Set[str]] = field(default_factory=dict)
    versions: Dict[str, str] = field(default_factory=dict)
    # (version, object name) already in the bucket: not read or decided again.
    done: Set[Tuple[str, str]] = field(default_factory=set)
    # (version, fingerprint) with an answer, in either layout, in the bucket.
    answered: Set[Tuple[str, str]] = field(default_factory=set)
    # (version, fingerprint) -> its conversation root (entry_root), for every
    # alternate read and published: RECORD_ROOT_COUNTS on every later call.
    roots: Dict[Tuple[str, str], str] = field(default_factory=dict)

    def add_done(self, version: str, name: str) -> None:
        self.done.add((version, name))
        key = answered_key(name)
        if key is not None:
            self.answered.add((version, key))


def select(keep_dir: str, verdicts_dir: str, final: bool, state: Optional[State] = None) -> Selection:
    """Decide which kept cache files may go up, against the cases graded so far."""
    state = state or State()
    if state.store is None:
        state.store = RA.Store(keep_dir)
    selection = Selection(runs=RA.load_runs(verdicts_dir, state.results))
    pods = [(name, path, segment_paths(path)) for name, path in pod_dirs(keep_dir)]
    logs = state.reader.load(p for _, _, segments in pods for p in segments)
    selection.lost_lines = logs.lost
    attribution = RA.Attribution(logs, state.store, selection.runs, final)
    selection.disagreements = attribution.disagreements()
    # Every line of the build that gave an answer, by (fingerprint, stored_answer_hash),
    # the hash of the answer as stored and so the alternate's name: its
    # producers, recorded or not, from any pod (decide_alternate). A line counts
    # only for the file holding exactly the answer it got.
    producers: Dict[Tuple[str, str], List[RA.Line]] = {}
    for line in logs.lines:
        if line.stored_hash:
            producers.setdefault((line.fingerprint, line.stored_hash), []).append(line)
    # (version, slot object, local path, answer fingerprint), in pod order:
    # decided once every pod's answers are, since two pods can each hold a
    # pointer for one slot key, each to its own answer.
    slots: List[Tuple[str, str, str, str]] = []
    for _, pod_dir, segments in pods:
        version = pod_version(segments, state.versions)
        if not version:
            continue
        recorded: Dict[str, RA.Line] = {}
        for line in state.reader.load(segments).lines:
            if line.recorded:
                recorded.setdefault(line.fingerprint, line)
        for sub in (ANSWERS, ALTS):
            for name, path in pod_files(pod_dir, sub):
                parts = alternate_parts(name)
                if (version, name) in state.done:
                    if parts is not None and producers.get(parts):
                        selection.set_count(version, parts, attribution.graded_count(producers[parts]))
                    continue
                fingerprint = parts[0] if parts is not None else name[len(ANSWERS) + 1: -len(JSON_SUFFIX)]
                line = recorded.get(fingerprint) if parts is None else None
                if (not producers.get(parts)) if parts is not None else line is None:
                    selection.count(NO_RECORDING_LINE)
                    continue
                entry = read_json(path)
                if not isinstance(entry, dict) or entry.get(replay_cache.ENTRY_FINGERPRINT) != fingerprint:
                    selection.count(UNREADABLE)
                    continue
                if entry.get(replay_cache.ENTRY_NORMALIZER_VERSION) != version:
                    selection.count(VERSION_MISMATCH)
                    continue
                if parts is not None:
                    decision = attribution.decide_alternate(producers[parts]).decision
                else:
                    decision = attribution.decide_answer(line).decision
                selection.count(decision)
                if decision in RA.GRADED:
                    selection.add(version, sub, name, path)
                    if parts is not None:
                        selection.set_count(version, parts, attribution.graded_count(producers[parts]))
                        state.roots.setdefault((version, fingerprint), entry_root(entry))
        for sub in (VARIANTS, MESSAGES):
            for name, path in pod_files(pod_dir, sub):
                if (version, name) not in state.done:
                    selection.add(version, sub, name, path)
        for name, path in pod_files(pod_dir, SLOTS):
            if (version, name) in state.done:
                continue
            target = read_json(path)
            if isinstance(target, str) and SAFE_HEX.match(target):
                slots.append((version, name, path, target))
    # A pointer is a candidate only once an answer to its key is selected or
    # already up, so one to a key no answer will go up for never takes the
    # name from one whose answer will. One whose answer is already up goes
    # first: a failed answer upload in this call then cannot cost the slot.
    def already_up(slot: Tuple[str, str, str, str]) -> bool:
        version, _, _, target = slot
        return (version, target) in state.answered

    for version, name, path, target in sorted(slots, key=lambda slot: not already_up(slot)):
        if (version, target) in selection.answered or (version, target) in state.answered:
            selection.add(version, SLOTS, name, path)
            selection.slot_targets.setdefault(version, {}).setdefault(name, target)
    return selection


class Publisher:
    """Uploads what select() allows and has not gone up yet; called repeatedly, then once with final=True."""

    def __init__(self, *, keep_dir: str, verdicts_dir: str, bucket: str, build: str, run: Run,
                 env: Optional[Dict[str, str]] = None, emit: Callable[[Dict[str, object]], None] = lambda r: None,
                 clock: Callable[[], float] = time.time, job: Optional[Dict[str, str]] = None,
                 time_left: Callable[[], Optional[float]] = lambda: None):
        self.keep_dir = keep_dir
        # Seconds left before the caller's deadline, or None while it has none (collect_shadow.py's last pass sets one).
        self.time_left = time_left
        # What the last call's bundle came to (BUNDLE_UPLOADED and the rest), for its report.
        self.bundle_status = BUNDLE_NONE
        # The recording job's identity (RECORD_JOB), written into every record.
        self.job = dict(job or {})
        self.verdicts_dir = verdicts_dir
        self.bucket = bucket
        self.build = build
        self.run = run
        self.env = env
        self.emit = emit
        self.clock = clock
        self.state = State(store=RA.Store(keep_dir))
        self.uploaded = self.state.done  # (version, object name) in the bucket
        self.recorded_runs: Optional[Tuple[Tuple[str, str], ...]] = None
        # Names confirmed in the bucket whose record did not upload yet.
        self.unrecorded: Dict[str, Dict[str, Dict[str, object]]] = {}
        # (version, object name) -> the local file that went up, for the bundle of the record that confirms it.
        self.local: Dict[Tuple[str, str], str] = {}
        self.totals: Dict[str, int] = {}

    def _upload(self, version: str, sub: str, items: Dict[str, str]) -> Tuple[List[str], Set[str]]:
        """Upload `items` (object name -> local path) into one directory.

        Returns the names that are in the bucket now, and those of them this
        copy wrote (its manifest's Result is OK): one --no-clobber found
        already there is the bucket's earlier copy, which may differ from
        tonight's, so it goes in no bundle. A manifest that can't be read
        names none as written.
        """
        stage = tempfile.mkdtemp(prefix=UPLOAD_STAGING_PREFIX)
        try:
            paths = []
            for name, path in sorted(items.items()):
                staged = os.path.join(stage, os.path.basename(name))
                shutil.copyfile(path, staged)
                paths.append(staged)
            manifest = os.path.join(stage, UPLOAD_MANIFEST_NAME)
            cmd = ["gcloud", "storage", "cp", "--no-clobber", f"--manifest-path={manifest}", "-I",
                   f"{cache_prefix(self.bucket, version)}/{sub}/"]
            data = ("\n".join(paths) + "\n").encode()
            if self.run("publish", cmd, GCLOUD_TIMEOUT_SECONDS, input=data, env=self.env) is None:
                return [], set()
            return sorted(items), written_names(manifest, items)
        except OSError:
            return [], set()
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _record(self, selection: Selection, final: bool, confirmed: Dict[str, Dict[str, Dict[str, object]]]) -> None:
        """Upload this call's record: the graded runs, the decisions and the names confirmed in the bucket."""
        runs = tuple(sorted((run.key, run.outcome) for run in selection.runs))
        if not final and not confirmed and (not runs or runs == self.recorded_runs):
            return
        stage = tempfile.mkdtemp(prefix=RECORD_STAGING_PREFIX)
        try:
            ms = int(self.clock() * MS_PER_SECOND)
            name = f"{PUBLISH_RECORD_PREFIX}{ms}{JSON_SUFFIX}"
            path = os.path.join(stage, name)
            bundle = self._bundle(confirmed, ms, stage)
            with open(path, "w", encoding=TEXT_ENCODING) as handle:
                json.dump({
                    RECORD_BUILD: self.build, RECORD_FINAL: final, RECORD_JOB: self.job,
                    RECORD_RUNS: [{RUN_CASE: r.case, RUN_REP: r.rep, RUN_OUTCOME: r.outcome} for r in selection.runs],
                    RECORD_DECISIONS: selection.decisions, RECORD_LOST_LINES: selection.lost_lines,
                    RECORD_TAG_CARD_DISAGREEMENTS: selection.disagreements,
                    RECORD_OBJECTS: {version: [objects[n] for n in sorted(objects)]
                                     for version, objects in confirmed.items()},
                    RECORD_PRODUCED: {version: produced(objects) for version, objects in confirmed.items()},
                    RECORD_PRODUCED_COUNTS: self._produced_counts(selection),
                    RECORD_ROOT_COUNTS: self._root_counts(selection),
                    **({RECORD_BUNDLE: bundle} if bundle else {}),
                }, handle, sort_keys=True)
            dest = f"gs://{self.bucket}/{CACHE_ROOT}/{BUILDS_DIR}/{self.build}/{name}"
            if self.run("publish_record", ["gcloud", "storage", "cp", "--no-clobber", path, dest],
                        GCLOUD_TIMEOUT_SECONDS, env=self.env) is not None:
                self.recorded_runs = runs
            else:
                # Retried on the next call, which records these names again.
                for version, objects in confirmed.items():
                    self.unrecorded.setdefault(version, {}).update(objects)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _bundle(self, confirmed: Dict[str, Dict[str, Dict[str, object]]], ms: int,
                stage: str) -> Optional[Dict[str, object]]:
        """Upload, write-once, this call's bundle of the served objects its record confirms (BUNDLED_KINDS).

        Every confirmed object this call wrote goes in (_upload()), at the
        size the record gives; one an earlier night wrote first is left out,
        so the fetch downloads the bucket's write-once copy of it. Returns
        RECORD_BUNDLE, or None when nothing was bundled, the bundle could not
        be written whole, the upload failed, or too little time is left before
        the deadline to upload it and still leave the record its time
        (BUNDLE_RECORD_RESERVE_SECONDS): the fetch then downloads those
        objects one by one.
        """
        self.bundle_status = BUNDLE_NONE
        members = [(bundle_member(version, name), self.local[(version, name)], int(described[OBJECT_BYTES]))
                   for version, objects in sorted(confirmed.items()) for name, described in sorted(objects.items())
                   if name.partition("/")[0] in BUNDLED_KINDS and (version, name) in self.local]
        if not members:
            return None
        if self._upload_timeout() is None:
            self.bundle_status = BUNDLE_SKIPPED_DEADLINE
            return None
        name = f"{BUNDLE_PREFIX}{ms}{BUNDLE_SUFFIX}"
        path = os.path.join(stage, name)
        try:
            written = write_bundle(path, members)
            if not written:
                return None
            bundle = {BUNDLE_NAME: name, BUNDLE_SHA256: file_sha256(path), BUNDLE_BYTES: os.path.getsize(path),
                      BUNDLE_MEMBERS: written}
        except OSError:
            self.bundle_status = BUNDLE_FAILED
            return None
        # Read again: writing the bundle took time the record may need.
        timeout = self._upload_timeout()
        if timeout is None:
            self.bundle_status = BUNDLE_SKIPPED_DEADLINE
            return None
        dest = f"gs://{self.bucket}/{CACHE_ROOT}/{BUNDLES_DIR}/{self.build}/{name}"
        if self.run("publish_bundle", ["gcloud", "storage", "cp", "--no-clobber", path, dest],
                    timeout, env=self.env) is None:
            self.bundle_status = BUNDLE_FAILED
            return None
        self.bundle_status = BUNDLE_UPLOADED
        return bundle

    def _upload_timeout(self) -> Optional[float]:
        """The bundle upload's bound now: BUNDLE_UPLOAD_TIMEOUT_SECONDS, less what the record needs before the deadline.

        None when that leaves under BUNDLE_MIN_UPLOAD_SECONDS: no bundle then.
        """
        left = self.time_left()
        if left is None:
            return BUNDLE_UPLOAD_TIMEOUT_SECONDS
        timeout = min(BUNDLE_UPLOAD_TIMEOUT_SECONDS, left - BUNDLE_RECORD_RESERVE_SECONDS)
        return None if timeout < BUNDLE_MIN_UPLOAD_SECONDS else timeout

    def _produced_counts(self, selection: Selection) -> Dict[str, Dict[str, Dict[str, int]]]:
        """RECORD_PRODUCED_COUNTS: this call's count of every alternate this build has confirmed in the bucket."""
        out: Dict[str, Dict[str, Dict[str, int]]] = {}
        for version, keys in sorted(selection.counts.items()):
            for fingerprint, answers in sorted(keys.items()):
                for answer, count in sorted(answers.items()):
                    name = f"{ALTS}/{fingerprint}{VARIANT_SEPARATOR}{answer}{JSON_SUFFIX}"
                    if (version, name) in self.state.done:
                        out.setdefault(version, {}).setdefault(fingerprint, {})[answer] = count
        return out

    def _root_counts(self, selection: Selection) -> Dict[str, Dict[str, int]]:
        """RECORD_ROOT_COUNTS: RECORD_PRODUCED_COUNTS summed by each key's root; roots that sum to 0, or keys with none, left out."""
        out: Dict[str, Dict[str, int]] = {}
        for version, keys in self._produced_counts(selection).items():
            for fingerprint, answers in keys.items():
                root = self.state.roots.get((version, fingerprint), "")
                total = sum(answers.values())
                if root and total:
                    roots = out.setdefault(version, {})
                    roots[root] = roots.get(root, 0) + total
        return out

    def publish(self, final: bool = False) -> Dict[str, object]:
        self.bundle_status = BUNDLE_NONE
        selection = select(self.keep_dir, self.verdicts_dir, final, self.state)
        uploaded_now: Dict[str, int] = {}
        confirmed: Dict[str, Dict[str, Dict[str, object]]] = {v: dict(o) for v, o in self.unrecorded.items()}
        self.unrecorded = {}
        for version, subs in sorted(selection.objects.items()):
            for sub in UPLOAD_ORDER:
                items = {n: p for n, p in subs.get(sub, {}).items() if (version, n) not in self.uploaded}
                if sub == SLOTS:
                    # A pointer goes up only once an answer to the key it names has.
                    targets = selection.slot_targets.get(version, {})
                    items = {n: p for n, p in items.items() if (version, targets.get(n, "")) in self.state.answered}
                if not items:
                    continue
                done, written = self._upload(version, sub, items)
                targets = selection.slot_targets.get(version, {})
                for name in done:
                    self.state.add_done(version, name)
                    if name in written:
                        self.local[(version, name)] = items[name]
                    described: Dict[str, object] = {OBJECT_NAME: name, OBJECT_BYTES: _size(items[name])}
                    if sub == SLOTS:
                        described[OBJECT_TARGET] = targets.get(name, "")
                    confirmed.setdefault(version, {})[name] = described
                uploaded_now[sub] = uploaded_now.get(sub, 0) + len(done)
                self.totals[sub] = self.totals.get(sub, 0) + len(done)
        self._record(selection, final, confirmed)
        report: Dict[str, object] = {
            "event": "publish", "final": final, "runs": len(selection.runs),
            "decisions": selection.decisions, "uploaded": uploaded_now, "total_uploaded": dict(self.totals),
            "lost_lines": selection.lost_lines, RECORD_TAG_CARD_DISAGREEMENTS: selection.disagreements,
            RECORD_BUNDLE: self.bundle_status,
        }
        self.emit(report)
        return report


def job_identity(name: str, forge: str, commit: str = "") -> Dict[str, str]:
    """The record's job block from the eval's own settings (EVAL_FORGE) and its
    checkout's commit; every install grades the A2A stack, so the mode is
    always next."""
    return {JOB_NAME: name, JOB_MODE: MODE_NEXT, JOB_FORGE: forge or DEFAULT_FORGE, JOB_COMMIT: commit}


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def valid_bucket(bucket: str) -> bool:
    return bool(BUCKET_RE.match(bucket))


def valid_bucket_and_build(bucket: str, build: str) -> bool:
    return valid_bucket(bucket) and bool(BUILD_RE.match(build)) and ".." not in build
