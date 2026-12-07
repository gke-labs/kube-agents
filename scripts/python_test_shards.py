#!/usr/bin/env python3
"""Order the Python test sweep and split it into shards by recorded duration.

The Makefile's ``python_test_shard_files`` calls ``assign`` with the sweep's
files on stdin, and the sweep runs what it prints. It prints the files of one shard, longest first:

    printf '%s\\n' tests/test_a.py tests/test_b.py \\
        | python3 scripts/python_test_shards.py assign scripts/python_test_durations.tsv 2/5

A shard is one bin of a longest-first pack: each file, longest first, goes to
the shard with the least time so far. The result depends only on the file
list, the durations file and the shard count, so every shard job computes the
same split and the shards hold each file once. A file with no recorded
duration weighs DEFAULT_SECONDS, so a new test file needs no entry. An entry
for a file that is not in the sweep is not read.

A shard that is malformed, or that gets no file, prints BAD_SHARD_WORD alone.
The sweep's worker refuses that word as a path that is not a file, so the
shard fails.

``record`` writes the durations file from the logs of the shard jobs of one or
more green runs of ``.github/workflows/python-tests.yml``:

    gh run view <run id> --repo gke-labs/kube-agents --job <shard job id> --log >shard-1.log
    python3 scripts/python_test_shards.py record scripts/python_test_durations.tsv shard-*.log

It reads each file's ``==> <path>`` block and the block's last
``Ran N tests in S s`` line. A file in more than one log gets the median. A
file in no log keeps its entry while the file exists, so the logs of some of
the shards leave the other shards' entries as they were. Use the logs of green runs: a red file's block can hold
output that looks like another block.
"""

from __future__ import annotations

import re
import statistics
import sys
from pathlib import Path

#: What a malformed or empty shard prints; PYTHON_TEST_SHARD_BAD in the Makefile.
BAD_SHARD_WORD = "invalid-PYTHON_TEST_SHARD"
#: The weight of a file with no recorded duration, in seconds.
DEFAULT_SECONDS = 1
#: What each file costs beside its tests: interpreter start, imports and the
#: coverage data write. Measured as the shards' wall time times their four
#: workers, less the summed `Ran` times, per file, on 2026-12-04.
PER_FILE_OVERHEAD_SECONDS = 1
#: `record` leaves out files shorter than this; they weigh DEFAULT_SECONDS.
#: The files under it are four in five of the sweep and a tenth of its time.
MIN_RECORDED_SECONDS = 5
#: `<k>/<n>`, both without a leading zero.
SHARD_RE = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")
#: The header the sweep prints above one file's output.
BLOCK_RE = re.compile(r"==> (\S+\.py)\s*$")
#: unittest's summary line for one file.
RAN_RE = re.compile(r"\bRan \d+ tests? in ([0-9.]+)s\s*$")
#: The durations file: this header, then `<seconds><TAB><path>` lines.
DURATIONS_HEADER = (
    "# Seconds each Python test file takes in CI, for the sweep's run order and shards.\n"
    "# Written by `scripts/python_test_shards.py record`; do not edit by hand.\n"
)
COMMENT_PREFIX = "#"
FIELD_SEPARATOR = "\t"
USAGE = (
    "usage: python_test_shards.py assign <durations-file> <k>/<n>   (files on stdin)\n"
    "       python_test_shards.py record <durations-file> <shard-log>..."
)
EXIT_USAGE = 2
#: The sweep's paths are relative to this: the repository root.
REPO_ROOT = Path(__file__).resolve().parent.parent


def read_durations(path: Path) -> dict[str, float]:
    """The recorded seconds per file. A missing file is an empty record."""
    durations: dict[str, float] = {}
    if not path.is_file():
        return durations
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith(COMMENT_PREFIX):
            continue
        seconds, _, name = line.partition(FIELD_SEPARATOR)
        durations[name.strip()] = float(seconds)
    return durations


def split(files: list[str], durations: dict[str, float], count: int) -> list[list[str]]:
    """`files` as `count` shards, each longest first, each file in one shard."""
    unique = list(dict.fromkeys(files))
    weights = {name: durations.get(name, DEFAULT_SECONDS) + PER_FILE_OVERHEAD_SECONDS for name in unique}
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for name in sorted(unique, key=lambda name: (-weights[name], name)):
        index = min(range(count), key=lambda shard: (loads[shard], shard))
        shards[index].append(name)
        loads[index] += weights[name]
    return shards


def assign(files: list[str], durations: dict[str, float], shard: str) -> list[str]:
    """The files of shard `<k>/<n>`, or [BAD_SHARD_WORD]."""
    match = SHARD_RE.fullmatch(shard)
    if not match:
        return [BAD_SHARD_WORD]
    index, count = int(match[1]), int(match[2])
    if index > count:
        return [BAD_SHARD_WORD]
    return split(files, durations, count)[index - 1] or [BAD_SHARD_WORD]


def read_log(text: str) -> dict[str, float]:
    """The seconds of each file's block in one shard job's log."""
    seconds: dict[str, float] = {}
    current = None
    for line in text.splitlines():
        block = BLOCK_RE.search(line)
        if block:
            current = block[1]
            continue
        ran = RAN_RE.search(line)
        if ran and current:
            seconds[current] = float(ran[1])
    return seconds


def record(logs: list[str], previous: dict[str, float] | None = None) -> str:
    """The durations file's text for the given logs' texts.

    An entry of `previous` for a file no log has a block for is kept, so the
    logs of some of the shards do not drop the other shards' entries.
    """
    samples: dict[str, list[float]] = {}
    for text in logs:
        for name, seconds in read_log(text).items():
            samples.setdefault(name, []).append(seconds)
    for name, seconds in (previous or {}).items():
        samples.setdefault(name, [seconds])
    lines = []
    for name in sorted(samples):
        seconds = round(statistics.median(samples[name]))
        if seconds >= MIN_RECORDED_SECONDS:
            lines.append(f"{seconds}{FIELD_SEPARATOR}{name}\n")
    return DURATIONS_HEADER + "".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "assign":
        files = sys.stdin.read().split()
        print("\n".join(assign(files, read_durations(Path(argv[1])), argv[2])))
        return 0
    if len(argv) >= 3 and argv[0] == "record":
        recorded = read_durations(Path(argv[1]))
        previous = {name: seconds for name, seconds in recorded.items() if (REPO_ROOT / name).is_file()}
        text = record([Path(log).read_text(errors="replace") for log in argv[2:]], previous)
        Path(argv[1]).write_text(text)
        return 0
    print(USAGE, file=sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
