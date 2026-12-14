"""Each eval run's replay counts, written into its own results.json once the run is over.

A replayed answer carries the token counts of the run that recorded it, so a
run's `tokens` read as if the model ran, and rung 3 (bench/kube_agents_bench/
scoring.py, `_liveness_failures`, which reads `tokens.total`) can't tell a
replayed run from a live one (examples/inference-replay/eval-design.md, "What
changes for the gate"). This module matches the proxy's request lines to the
graded runs and adds, to the record of each repetition (the first record of
its `results.json`, at the top level of the record, alongside `tokens`):

- `replay_served_prompt_tokens`: the prompt tokens of its requests the proxy
  answered from the replay cache;
- `replay_live_prompt_tokens`: the prompt tokens of its requests that went to
  the model, written as 0 when every request was served;
- `replay_served_requests` and `replay_requests`: how many of its requests
  were served, of how many the proxy logged for it.

A line in shadow or record mode is never served, so such a run has
`replay_served_prompt_tokens: 0` and all its prompt tokens live. When no line
matched a run, or the proxy logged no line at all, nothing is guessed: the
four counts are left out and `replay_counts_absent` says why
(`no_proxy_lines`, `no_line_matched_this_run`, or `collection_incomplete` when
the collector did not keep every line: a deadline or byte budget cut its last
pass, a listing or copy in it failed, or any pass failed to keep a line or
stored request). A line lost before it reached a segment, a pod gone between
passes, or a line whose analysis was dropped or failed (run_attribution.LogSet.lost:
no fingerprint or request id) counts toward no run, so such a run's counts can
read short.

A line belongs to a run by `join`: the one run its own cards name
(run_attribution.Attribution.run_of); else, with `by_tag`, the graded
repetition its `eval_run` tag names exactly, when its cards name no other run
(Attribution.disagrees); else the run its conversation's other lines name,
when they name exactly one. A line none of these name (an untagged auxiliary call,
a retried attempt's tag) counts toward no run. A line with no `ts`, or one
that is not a finite number, joins no conversation, since conversations are
grouped in `ts` order; it still counts toward the run its own cards or tag
name, and annotate's log says how many there were (`undated_lines`). A
dated line that would reach its run only through an undated one (a cardless
opening whose continuation has no `ts`) counts toward no run either.
lane_report.py counts its lane runs with the same join, without the tag.

Writing is idempotent: each call replaces the five fields and keeps every
other field of the record. collect_shadow.py calls `annotate` in its last pass
in record and replay mode, the modes that keep the lines on the job's machine.
It writes each repetition's results.json in the run directory bench-gate's
case-<name>.json names, which is the record `scoring.load_run` reads, and the
harness's copy of it (`results_<case>_rep<N>.json`, hack/ci-eval-pr.sh
grade_case) in each `copy_dirs` directory that holds one.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

import analyze_replay
import publish_cache as P
import run_attribution as RA
import schema as F

FIELD_SERVED_PROMPT_TOKENS = "replay_served_prompt_tokens"
FIELD_LIVE_PROMPT_TOKENS = "replay_live_prompt_tokens"
FIELD_SERVED_REQUESTS = "replay_served_requests"
FIELD_REQUESTS = "replay_requests"
FIELD_ABSENT = "replay_counts_absent"
RECORD_FIELDS = (FIELD_SERVED_PROMPT_TOKENS, FIELD_LIVE_PROMPT_TOKENS, FIELD_SERVED_REQUESTS, FIELD_REQUESTS,
                 FIELD_ABSENT)
# Why a run's counts are absent.
ABSENT_NO_PROXY_LINES = "no_proxy_lines"
ABSENT_NO_LINE_MATCHED = "no_line_matched_this_run"
ABSENT_COLLECTION_INCOMPLETE = "collection_incomplete"
# One run's row in Join.per_run (lane_report.py reads the same keys).
ROW_REQUESTS = "requests"
ROW_SERVED_REQUESTS = "served_requests"
ROW_PROMPT_TOKENS = "prompt_tokens"
ROW_SERVED_TOKENS = "served_tokens"
ROW_SERVED_FROM = "served_from"
# The harness's copy of a repetition's results.json (hack/ci-eval-pr.sh, grade_case).
RESULTS_COPY_TEMPLATE = "results_{case}_rep{rep}.json"
# What annotate returns, for the collector's log.
STAT_RUNS = "runs"
STAT_COUNTED = "counted"
STAT_ABSENT = "absent"
STAT_WRITTEN = "written"
STAT_UNDATED = "undated_lines"
TMP_SUFFIX = ".tmp"
# The proxy modes whose lines join conversations for the fallback in `join`.
# lane_report.py groups replay lines only; the run records group a recording
# nightly's lines too, which analyze_replay.load would drop.
LANE_MODES = (F.MODE_REPLAY,)
RECORD_MODES = (F.MODE_RECORD, F.MODE_REPLAY)
JSON_INDENT = 2
TEXT_ENCODING = "utf-8"


@dataclass
class Join:
    """The kept lines, each line's run (or None), and per run what it sent and what was served."""

    logs: RA.LogSet
    conversations: List[analyze_replay.Conversation]
    run_of: Dict[str, Optional[str]]
    per_run: Dict[str, Dict[str, Any]]
    unattributed_tokens: int
    # Request lines left out of the conversation grouping for want of a numeric `ts`.
    undated_lines: int = 0


def segments(keep_dir: str) -> List[str]:
    """Every log segment the collector kept, pod by pod."""
    return [path for _, pod_dir in P.pod_dirs(keep_dir) for path in P.segment_paths(pod_dir)]


def line_run(attribution: RA.Attribution, line: RA.Line, by_tag: bool) -> Optional[str]:
    """The run a line names on its own: by its cards, or else (with `by_tag`) by its tag alone."""
    key = attribution.run_of(line)
    if key is not None or not by_tag:
        return key
    status, tagged = attribution.tag_status(line)
    if status != RA.TAG_RUN or attribution.disagrees(line):
        return None
    return tagged


def dated(entry: Dict[str, Any]) -> bool:
    """Whether a proxy line's `ts` is a finite number, which the conversation grouping orders by."""
    ts = entry.get(F.TS)
    if isinstance(ts, bool):
        return False
    try:
        return math.isfinite(float(ts))
    except (TypeError, ValueError, OverflowError):
        return False


def load_lines(paths: Iterable[str], modes: Iterable[str]) -> Tuple[List[analyze_replay.Line], int]:
    """analyze_replay.load's request lines, for every mode in `modes` rather than replay alone.

    Returns them in `ts` order, and how many request lines of those modes were
    left out for want of a numeric `ts`.
    """
    wanted = set(modes)
    lines = []
    undated = 0
    for path in paths:
        with open(path, encoding=TEXT_ENCODING) as handle:
            for raw in handle:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if (isinstance(entry, dict) and entry.get(F.EVENT) == F.REQUEST_EVENT
                        and entry.get(F.MODE) in wanted):
                    if not dated(entry):
                        undated += 1
                        continue
                    lines.append(analyze_replay.Line.from_entry(entry))
    lines.sort(key=lambda line: line.ts)
    return lines, undated


def join(keep_dir: str, runs: List[RA.Run], by_tag: bool = False, modes: Iterable[str] = LANE_MODES) -> Join:
    """Match the kept lines to `runs` and count each run's requests and prompt tokens, served or not.

    Conversations for the fallback are grouped from the lines of `modes`.
    """
    paths = segments(keep_dir)
    logs = RA.load_logs(paths)
    attribution = RA.Attribution(logs, RA.Store(keep_dir), runs, final=True)
    # A line's run: the one its own cards name, or else the one its conversation's
    # lines name (a front door's opening names no card; its continuation does).
    # These are counts for the report, never a decision to publish anything.
    own = {line.request_id: line_run(attribution, line, by_tag) for line in logs.lines}
    lines, undated = load_lines(paths, modes)
    convs = analyze_replay.conversations([l for l in lines if not l.lost])
    run_of: Dict[str, Optional[str]] = dict(own)
    for conv in convs:
        keys = {own.get(l.request_id) for l in conv.lines} - {None}
        if len(keys) == 1:
            for l in conv.lines:
                run_of[l.request_id] = run_of.get(l.request_id) or next(iter(keys))
    per_run: Dict[str, Dict[str, Any]] = {}
    unattributed_tokens = 0
    for line in logs.lines:
        key = run_of.get(line.request_id)
        if key is None:
            unattributed_tokens += line.prompt_tokens
            continue
        row = per_run.setdefault(key, {ROW_REQUESTS: 0, ROW_SERVED_REQUESTS: 0, ROW_PROMPT_TOKENS: 0,
                                       ROW_SERVED_TOKENS: 0, ROW_SERVED_FROM: set()})
        row[ROW_REQUESTS] += 1
        row[ROW_PROMPT_TOKENS] += line.prompt_tokens
        if line.served:
            row[ROW_SERVED_REQUESTS] += 1
            row[ROW_SERVED_TOKENS] += line.prompt_tokens
            if line.served_from_build:
                row[ROW_SERVED_FROM].add(line.served_from_build)
    return Join(logs, convs, run_of, per_run, unattributed_tokens, undated)


def run_fields(joined: Join, run: RA.Run) -> Dict[str, Any]:
    """The fields one run's record gets: its four counts, or why there are none."""
    row = joined.per_run.get(run.key)
    if row is None:
        return {FIELD_ABSENT: ABSENT_NO_LINE_MATCHED if joined.logs.lines else ABSENT_NO_PROXY_LINES}
    return {
        FIELD_SERVED_PROMPT_TOKENS: row[ROW_SERVED_TOKENS],
        FIELD_LIVE_PROMPT_TOKENS: row[ROW_PROMPT_TOKENS] - row[ROW_SERVED_TOKENS],
        FIELD_SERVED_REQUESTS: row[ROW_SERVED_REQUESTS],
        FIELD_REQUESTS: row[ROW_REQUESTS],
    }


def write_fields(path: str, fields: Dict[str, Any]) -> bool:
    """Put `fields` into the record at `path` in place of any earlier ones; True when the file changed.

    The record is the file's object, or the first entry of its list (devops-bench's
    shape); every other field stays. The write replaces the file whole, so a reader
    never sees half of it.
    """
    data = RA.read_json(path)
    if isinstance(data, list):
        record = data[0] if data and isinstance(data[0], dict) else None
    else:
        record = data if isinstance(data, dict) else None
    if record is None:
        return False
    before = {name: record[name] for name in RECORD_FIELDS if name in record}
    if before == fields:
        return False
    for name in RECORD_FIELDS:
        record.pop(name, None)
    record.update(fields)
    tmp = None
    try:
        handle, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or os.curdir, suffix=TMP_SUFFIX)
        with os.fdopen(handle, "w", encoding=TEXT_ENCODING) as out:
            json.dump(data, out, indent=JSON_INDENT)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except OSError:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False
    return True


def record_paths(run: RA.Run, copy_dirs: Iterable[str]) -> List[str]:
    """The run's results.json and each harness copy of it that exists."""
    paths = [os.path.join(run.run_dir, RA.RESULTS_FILE)] if run.run_dir else []
    name = RESULTS_COPY_TEMPLATE.format(case=run.case, rep=run.rep)
    for directory in dict.fromkeys(copy_dirs):
        if directory:
            paths.append(os.path.join(directory, name))
    return [path for path in paths if os.path.isfile(path)]


def annotate(keep_dir: str, verdicts_dir: str, copy_dirs: Iterable[str] = (),
             absent_reason: Optional[str] = None) -> Dict[str, int]:
    """Write every graded run's replay counts into its records; returns what it did, for the log.

    With `absent_reason`, every run's counts are written absent for that reason
    instead (the collector's last pass did not keep every line).
    """
    copy_dirs = list(copy_dirs)
    runs = RA.load_runs(verdicts_dir)
    joined = None if absent_reason else join(keep_dir, runs, by_tag=True, modes=RECORD_MODES)
    stats = {STAT_RUNS: len(runs), STAT_COUNTED: 0, STAT_ABSENT: 0, STAT_WRITTEN: 0,
             STAT_UNDATED: joined.undated_lines if joined is not None else 0}
    for run in runs:
        fields = {FIELD_ABSENT: absent_reason} if joined is None else run_fields(joined, run)
        stats[STAT_ABSENT if FIELD_ABSENT in fields else STAT_COUNTED] += 1
        for path in record_paths(run, copy_dirs):
            stats[STAT_WRITTEN] += int(write_fields(path, fields))
    return stats
