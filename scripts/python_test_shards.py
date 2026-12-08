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
output that looks like another block. `make python-test-durations-refresh`
downloads the logs (scripts/python_test_durations_refresh.py) and runs ``record``.

``verify`` exits 0 only when a durations file is, byte for byte, the file
``record`` writes for the entries the file holds: the header, the paths in
order, each one time, each with a whole number of seconds that ``record``
keeps. It reads the file and writes nothing, and does not ask whether a path
exists. scripts/open_python_test_durations_issue.sh runs it on a file from another job:

    python3 scripts/python_test_shards.py verify <durations file>

``compare`` says whether a re-recorded durations file is worth checking in,
with the sweep's files on stdin:

    printf '%s\\n' tests/test_a.py tests/test_b.py \\
        | python3 scripts/python_test_shards.py compare <checked-in file> <re-recorded file> 5 4

The last two words are the number of shards and the number of workers a shard
runs its files on. It predicts two splits by the re-recorded durations, the
newer measure of what each file takes: the split the checked-in file gives and
the split the re-recorded file gives. The prediction is a shard's wall time,
not the sum of its files' seconds: the workers take the shard's files in the
order the split gives them, each worker the next file when it is free, as the
sweep's xargs does, and the shard ends when the last worker does. So a shard
takes at least its longest file, and about its sum over the workers when no
file is that long. That is the sweep alone: a shard job's step also joins
and reports the coverage after it. `<workers>` is at most MAX_WORKERS. It
prints each shard's wall seconds under both and, last,
``refresh=true`` when the slowest shard of the checked-in split is more than
REFRESH_MARGIN_PERCENT longer than the slowest shard of the re-recorded one,
else ``refresh=false``. It exits 0 for both answers. A durations file that is
missing, or that holds no entry, is an error: the answer would be about
nothing.
"""

from __future__ import annotations

import heapq
import os
import re
import stat
import statistics
import sys
import tempfile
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
#: `compare` answers `refresh=true` when the slowest shard of the checked-in
#: split takes more than this many percent longer than the slowest shard of
#: the re-recorded split, both in predicted wall seconds under the re-recorded
#: durations (`shard_wall_seconds`). The slowest shard sets the time of the
#: required check, so this is the part of that time a refresh takes off. The
#: value sits above what two recordings differ by with nothing changed. On
#: 2026-12-07, by this measure, with five shards of four workers: over six
#: runs of five shards on main, the split of one run was 0 to 3.4 percent
#: behind another run's own, and the split of the medians of two or three
#: runs 0 to 0.8 percent behind that of two or three others; over four
#: earlier runs of three shards, one run was up to 11.9 percent behind
#: another, and one pair's medians up to 1.7 percent behind the other pair's.
#: So the refresh records from five runs, and one run's difference stays
#: under the margin in all but one pair of 42. At the time of writing one
#: file is longer than a fifth of the sweep on four workers, and holds the
#: slowest shard at its own time whatever the split, so a margin under the
#: noise would open pull requests that change no check's time.
REFRESH_MARGIN_PERCENT = 10
#: The last line `compare` prints, for a caller to read.
REFRESH_ANSWER = "refresh={}"
REFRESH_YES = "true"
REFRESH_NO = "false"
PERCENT = 100
#: `<n>` alone, without a leading zero.
COUNT_RE = re.compile(r"[1-9][0-9]*")
#: The most workers `compare` predicts for. A shard job has its runner's
#: cores; a number past this is a mistake, and the prediction holds one slot a
#: worker, so it is a usage error here and not a MemoryError there.
MAX_WORKERS = 256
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
    "       python_test_shards.py record <durations-file> <shard-log>...\n"
    "       python_test_shards.py compare <checked-in-durations> <new-durations> <n> <workers>   (files on stdin)\n"
    "       python_test_shards.py verify <durations-file>"
)
#: The end of the name a durations file being written has until it is whole.
#: The name's middle is random (`tempfile.mkstemp`), so no file that is
#: already there is written to, or through.
PARTIAL_SUFFIX = ".partial"
#: The mode of a durations file that was not there before: mkstemp's own is
#: the owner's alone.
NEW_FILE_MODE = 0o644
EXIT_USAGE = 2
#: `verify`: the file is not one `record` writes.
EXIT_NOT_RECORDED = 1
#: The sweep's paths are relative to this: the repository root.
REPO_ROOT = Path(__file__).resolve().parent.parent


def read_durations(path: Path) -> dict[str, float]:
    """The recorded seconds per file. A missing file is an empty record."""
    return parse_durations(path.read_text()) if path.is_file() else {}


def parse_durations(text: str) -> dict[str, float]:
    """The seconds per file in a durations file's text."""
    durations: dict[str, float] = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith(COMMENT_PREFIX):
            continue
        seconds, _, name = line.partition(FIELD_SEPARATOR)
        durations[name.strip()] = float(seconds)
    return durations


def weight(name: str, durations: dict[str, float]) -> float:
    """What one file adds to its shard, in seconds."""
    return durations.get(name, DEFAULT_SECONDS) + PER_FILE_OVERHEAD_SECONDS


def split(files: list[str], durations: dict[str, float], count: int) -> list[list[str]]:
    """`files` as `count` shards, each longest first, each file in one shard."""
    unique = list(dict.fromkeys(files))
    weights = {name: weight(name, durations) for name in unique}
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


def shard_wall_seconds(shards: list[list[str]], durations: dict[str, float], workers: int) -> list[float]:
    """The predicted wall seconds of each shard under `durations`, on `workers` workers.

    The sweep hands a shard's files to `xargs -P <workers>` in the shard's
    order, and xargs starts the next file when a worker is free. So each file
    here goes to the worker that is free first, and the shard takes as long as
    its last worker.

    How close that is, on 2026-12-07: 3 s under to 29 s over the sweep's own
    time in each of the 30 shard jobs of six runs on main, which took 188 to
    422 s. That figure is in-sample: each job was predicted from the times its
    own log records. A job predicted from the recorded medians of several
    runs, which is what `compare` does, can sit tens of seconds off its sweep,
    because a runner's speed differs from run to run. And the job's step is
    longer than its sweep: after the sweep it joins and reports the coverage,
    which this does not count.
    """
    walls = []
    for shard in shards:
        free = [0.0] * workers
        for name in shard:
            heapq.heappush(free, heapq.heappop(free) + weight(name, durations))
        walls.append(max(free))
    return walls


def compare(
    files: list[str], current: dict[str, float], refreshed: dict[str, float], count: int, workers: int
) -> tuple[list[float], list[float], bool]:
    """Each shard's wall seconds for the split `current` gives and the split
    `refreshed` gives, both under `refreshed`, and whether the refresh is worth checking in.
    """
    now = shard_wall_seconds(split(files, current, count), refreshed, workers)
    then = shard_wall_seconds(split(files, refreshed, count), refreshed, workers)
    warranted = max(now) * PERCENT > max(then) * (PERCENT + REFRESH_MARGIN_PERCENT)
    return now, then, warranted


def compare_report(now: list[float], then: list[float], warranted: bool, workers: int) -> str:
    """What `compare` prints: one line a shard, the slowest of each split, the answer.

    Each line names its unit: predicted wall seconds on `workers` workers.
    scripts/open_python_test_durations_issue.sh reads these lines for its table.
    """
    unit = f"s wall on {workers} worker{'' if workers == 1 else 's'}"
    lines = [
        f"shard {index}/{len(now)}: {round(a)} {unit} with the checked-in durations, {round(b)} s re-recorded"
        for index, (a, b) in enumerate(zip(now, then), start=1)
    ]
    lines.append(
        f"slowest shard: {round(max(now))} {unit} with the checked-in durations, {round(max(then))} s re-recorded"
        f" (margin {REFRESH_MARGIN_PERCENT}%)"
    )
    lines.append(REFRESH_ANSWER.format(REFRESH_YES if warranted else REFRESH_NO))
    return "\n".join(lines)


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


def is_recorded(text: str) -> bool:
    """Whether `text` is, byte for byte, the file `record` writes for the
    entries `text` holds: the header, the paths in order, each one time, with
    a whole number of seconds that is not below MIN_RECORDED_SECONDS."""
    try:
        return record([], parse_durations(text)) == text
    except (ValueError, OverflowError):
        # A number that is no number, and one too large to round (`inf`, hundreds of digits).
        return False


def write_durations(path: Path, logs: list[str]) -> None:
    """Write the durations file at `path` from the logs' texts, keeping the
    entries no log covers of the files that still exist."""
    recorded = read_durations(path)
    previous = {name: seconds for name, seconds in recorded.items() if (REPO_ROOT / name).is_file()}
    text = record(logs, previous)
    # Whole or not at all: a run that stops part-way leaves the file as it was.
    # The new text goes to a file of a new name beside the target, and is
    # renamed over it. The target is the file a symlink at `path` names, so
    # the link stays a link; the new file takes the mode of the one it replaces.
    target = path.resolve()
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else NEW_FILE_MODE
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=PARTIAL_SUFFIX)
    try:
        with os.fdopen(handle, "w") as partial:
            partial.write(text)
        os.chmod(name, mode)
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "assign":
        files = sys.stdin.read().split()
        print("\n".join(assign(files, read_durations(Path(argv[1])), argv[2])))
        return 0
    if len(argv) >= 3 and argv[0] == "record":
        write_durations(Path(argv[1]), [Path(log).read_text(errors="replace") for log in argv[2:]])
        return 0
    if (
        len(argv) == 5
        and argv[0] == "compare"
        and all(COUNT_RE.fullmatch(word) for word in argv[3:5])
        and int(argv[4]) <= MAX_WORKERS
    ):
        files = sys.stdin.read().split()
        if not files:
            # No file gives every shard no seconds, and that reads as no refresh.
            print("python_test_shards.py: no test file on stdin", file=sys.stderr)
            return EXIT_USAGE
        # A missing file is an empty record to `assign`. Here it would be an
        # answer about nothing, so it is an error.
        missing = [path for path in argv[1:3] if not Path(path).is_file()]
        if missing:
            print(f"python_test_shards.py: no durations file at {', '.join(missing)}", file=sys.stderr)
            return EXIT_USAGE
        current, refreshed = read_durations(Path(argv[1])), read_durations(Path(argv[2]))
        # A file with no entry weighs every test file alike, and the answer is `refresh=false`.
        empty = [path for path, durations in zip(argv[1:3], (current, refreshed)) if not durations]
        if empty:
            print(f"python_test_shards.py: no entry in the durations file at {', '.join(empty)}", file=sys.stderr)
            return EXIT_USAGE
        workers = int(argv[4])
        print(compare_report(*compare(files, current, refreshed, int(argv[3]), workers), workers))
        return 0
    if len(argv) == 2 and argv[0] == "verify":
        try:
            # No newline translation: a carriage return is a byte `record` does not write.
            with open(argv[1], newline="") as durations:
                text = durations.read()
        except (OSError, ValueError) as error:
            print(f"python_test_shards.py: cannot read {argv[1]}: {error}", file=sys.stderr)
            return EXIT_NOT_RECORDED
        if not is_recorded(text):
            print(f"python_test_shards.py: {argv[1]} is not a file `record` writes", file=sys.stderr)
            return EXIT_NOT_RECORDED
        return 0
    print(USAGE, file=sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
