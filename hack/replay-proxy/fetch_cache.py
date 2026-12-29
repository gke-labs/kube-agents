"""Download what recent trusted nightlies selected from the shared replay cache, for the replay lane.

The nightly uploads answers from graded runs and, per call, a record of
the objects it confirmed in the bucket, with each one's size and, for a slot,
the answer it points at (publish_cache.py). The lane replays those nights: this
lists the records under gs://<bucket>/replay-cache/builds/ younger than
`--max-age-hours`, takes the objects they confirmed under this checkout's
normalizer version (a different version's keys never match), and downloads
them into a cache directory laid out the way replay_cache.py reads it
(variants nested again, one directory per context). It also writes the
records' runs, per build, for the lane's verdict comparison (lane_report.py),
from records back to the bucket's 30-day lifecycle: an answer's object, and
so its `served_from`, is the night that first wrote it, which can be that old,
though a night inside the window produced it; its verdict is read from that
night's newest record (one small object per older build). With
`--night-out` it writes the newest night's builds by the commit they name (the
night --print-commit chooses from, below), so the report can grade each case
against the night that ran the commit the lane replays (lane_report.py).

An answer is loaded only when a build in the window says its graded runs
produced it: an alternate (`alts/`) must be in an in-window record's
`produced` list or `produced_counts` for its build, so a record that merely
found an older night's object in the bucket never brings it in, and no answer
served is older than the window. A build lists an alternate under `produced`
only in the record of the call that first confirmed it, and counts it again in
every later record, so a build whose first record has aged out still makes
its alternate eligible through a newer record's count; the object is then
planned at no size and costed for real once downloaded. An alternate every
producing build in the window now counts 0 times (a producer of it was later
found to disagree with its tag) is refused and counted (`skipped`), even when
an earlier pass uploaded it. An older-layout answer (`answers/`, one per
key, from records written before alternates) is still taken as before, and
can be as old as the bucket's lifecycle. Objects other than alternates (those
answers, slots, variants, stored messages) come only from builds any of whose
in-window records lists a graded run (`runs`), so a build that grades nothing on
the lane's matrix, such as the Slack nightly, never takes a graded build's room;
the summary's `ungraded_build` counts, per kind, what that leaves out.

For each key two or more alternates arrived for, it writes
`weights/<fingerprint>.json` (replay_cache.WEIGHTS_DIR): per answer, how many
requests from graded runs got it, which the proxy draws the key's answers in
proportion to. A build's records count every answer it put up again on each
call (`produced_counts`), so a build's count is its newest in-window record's,
never a sum of its records; builds are different runs, so their counts add.
Only builds whose in-window records list the answer (under `produced` or
`produced_counts`) count, so the weight covers the same window as the answers.
A build with no count for an answer it produced (a record written before
counts) adds 1; one whose newest count is 0 adds nothing. A weights file
past `--max-bytes` is left out and counted; its key's answers then weigh 1.

When the window holds more than one night, each other night is compared with
the anchor, the night --print-commit and --night-out choose (below), by the
conversation roots their builds' newest records count (`root_counts`,
publish_cache.py: an agent's request settings and first message) (prefer_anchor(),
gke-labs/kube-agents#7881). A night is compared only when its graded builds
name more than half of the jobs (shards) the anchor's name (NIGHT_ROSTER_SHARE,
the share newest_night() chooses the anchor by): a one-shard rerun, or an
older night partly aged out of the window, lacks the roots of the clusters
its missing shards ran. A night covering half or fewer is `uncompared` and
pools as before. A night differs from the anchor only when the anchor's
builds of the jobs the night also ran count a root at least ROOT_MIN_COUNT
times that the night never saw: a changed prompt shows as a new root on the
newer, anchor side, and a shard the night did not run, whose cluster's roots
it cannot have, is left out of the anchor's side. A root only
the other night saw is no difference, since a partial anchor (tonight's
shards, before all have graded) can lack a cluster's root (a Cluster Agent's
SOUL names its cluster) that an older full night ran; nor is a rarer root,
or one both saw however often. A night that does not differ pools fully.
A night that differs, an agent's prompt having changed between the two
commits, gives at a key the anchor produced only the answers the anchor produced too,
so a run stays on the anchor's recorded chain, and still gives every
answer of a key the anchor lacks; what it leaves out is counted (`skipped`:
`anchor_preferred`, an alternate a kept build lists with a count of 0
included), and the weights count only what is kept. When none of the
alternates kept for such a key arrives (a failed download, one left out for
room, one the lifecycle deleted), the alternates the rule left out there are
downloaded after all and weighed as before, so the key keeps an answer
(`anchor_missing_restored` in the summary; each that arrives leaves
`skipped`). A night, or an
anchor, with a build whose newest record predates `root_counts` pools as
before. The summary's `nights` names the anchor's builds and each other
night's under `pooled`, `anchor_preferred` or `uncompared`, with how many of
its alternates the rule left out and how many roots only one side counted.
The fetch's anchor is the newest night at fetch time, as --night-out's is
(the lane passes no --ancestor-of to its fetch); in a rare race around the
06:00 UTC lane start it can differ from the night --print-commit chose, and
the lane's report-only ancestor check warns when it does.

What fits is chosen before anything downloads, under two budgets. What replay
serves fits under `--max-bytes`, in this order: answers in the older layout;
alternates; room for a weights file for each key with two or more chosen
alternates; slots whose key has a chosen answer; variants. Stored messages,
which are never served and are read only to diagnose a miss, fit under their
own `--max-message-bytes` (#7036): neither budget can take the other's room, so
a growing cache never leaves out a served object for a message, and a pooled
window of served objects never leaves the lane with no messages. Within each
kind the newest record goes first, but the weights files go by key. Weights
come straight after the answers they weigh, so a slot or variant never takes
their room; the counts come
from the records, so a file is charged at its size over every chosen
alternate, which is never less than the file written over the ones that
arrive. An object is costed as the disk it takes, its size rounded up to
whole 4 KiB blocks plus one block for its directory entry (and a block for
each new variant or alternate directory), from the size the record gives.
What does not fit is left out and counted, never refused: the lane replays
less rather than nothing. After the download each file is costed again at
its real size in the same order (an object the nightly found already in the
bucket can differ from the copy it recorded), and one past its budget's bound is
removed and counted. The weights files are written once the alternates are
in, by key, for every key two or more arrived for, whether or not the plan
found room: one is left out (and counted) only when the arrived answers, and
the weights files before it, leave no room for it. A slot whose
key has no answer that arrived (left out, expired, or never written) is
removed too, so no pointer names a key the pod has no answer for.

Once the plan is made, the served objects it chose (answers, alternates,
slots, variants) come from bundles where one may give them
(publish_cache.RECORD_BUNDLE). Only the bundles of the records the plan reads
are candidates, newest record first, and a bundle may give an object only
when its record gives it the same size and slot target the plan took it at,
and, for anything but an alternate, only when its build is a graded one, as
the plan takes those objects from graded builds alone. A bundle is
downloaded only when it may give a planned object no bundle before it gives.
One that does not arrive is `missing`. One that arrives but is not the size
or sha256 its record gives (an innocent cause: a write-once copy found its
name taken, so the record describes the recorder's own file), or that a
local write fails while taking apart, is `unusable`. Either way its objects
are downloaded one by one. A bundle that matches its sha256 is then checked
whole, and refuses the whole download on a defect its writer made. It is
first decompressed into a file, and set aside as `unusable` the moment it
passes the most write_bundle could write for the members its record lists
(decompressed_cap(): per member a header, a PAX header and its data in
whole blocks, then the end blocks, padded to tar's record size); the header
scan and tarfile read only that bounded file, so what they hold in memory is
bounded whatever a header claims. Each bundle's download and decompressed
copy are deleted once it is taken apart or set aside. Then (scan_bundle_headers(),
bundle_member_problem()): anything but NUL after a PAX header's records, a
metadata header over
BUNDLE_META_MAX_BYTES, more members or more data than its record lists, a
size not in octal, an archive that does not decompress or ends inside a
member; a tar header type publishing never writes (only a per-member PAX
header carrying `path` alone, and regular files, pass); a member that is a
link, not a regular file, sparse, carries a PAX key but `path`, is
absolute, has a `..` segment, is outside the cache layout under a normalizer
version, is not in the record's list, is in the archive twice, or is another
size than the record gives; or a record
listing a member it does not confirm. Only planned members are taken out,
never over an existing file or through a link, and each is then costed and
checked exactly as a single download is; a slot from a bundle that names
another answer than its record's is downloaded on its own instead. An object
no bundle may give and every stored message is downloaded on its own. The
summary's `bundles` counts the bundles fetched, their bytes, the objects
taken from them, the planned served objects downloaded on their own
(`fallback_objects`), and the bundles `missing` and `unusable`.

Only the nightly runner can create objects in the bucket (docs/ci-pool-projects.md,
"The replay cache bucket"). Object keys are still checked before anything
becomes a local path: every listed key must be a record at
`builds/<build>/publish-<ms>.json`, and every name a record confirms must be in
the cache layout (publish_cache.OBJECT_NAME_RE). A key or name that is not,
including one with an empty, `.` or `..` segment, refuses the whole download,
as the shadow bucket's recipe does (hack/replay-proxy/README.md, "In CI"): a
key outside the layout means the writer is not the code this reads.

Prints one JSON summary line; exits 1 when no answer arrived, a key was
refused, or the records could not be listed (`error: list_failed_<class>`, the
class as collect_shadow.error_class names it, never gcloud's own text), so the
lane stops before it spends a cluster on nothing. A bucket with no records
lists empty (`records: 0`), not as a failure. Beside the counts by kind
(`fetched`, `left_out`, `removed`), the line gives the disk the written cache
takes as costed (`disk`, both budgets together, which is what a pod holds), the
same per budget (`disk_by_budget`: `served` against `--max-bytes`, `messages`
against `--max-message-bytes`) and, per kind, the disk that
what did not fit would have taken (`left_out_bytes`): the objects the plan
left out, at the size their record gives (an alternate no in-window record
sizes is charged as an empty file), and those removed after the download for
want of room, at their real size. A slot removed for naming no arrived answer
is not counted there. A limit the cache has outgrown shows as a number.

`--cases a,b` (a pull request's replay, hack/ci-env.sh's
prepare_replay_presubmit_cache) keeps the fetch to builds whose in-window
records list a graded run of one of those cases (`runs`, each with its
`case`), and leaves every other build's records out as `other_case_records`,
whatever they confirm. The anchor night, --night-out's night and every other
night's comparison with it are still chosen from all the window's builds, so
a filter neither moves the anchor nor makes a night look partial; the filter
then narrows what prefer_anchor() kept (only_cases()). The trust, window,
mode, forge and version rules and both budgets are as without it. A record attributes its answers to its build,
not to one run, so a kept build brings every answer its night produced, the
other cases' included; the proxy serves only the listed cases' requests
(REPLAY_SERVE_CASES), so the filter shortens the fetch and the seed and never
widens what is served. A build none of whose records lists a run of a listed
case is left out even when another case's run there produced the same answer.

`--no-messages` (a pull request's replay too) downloads no stored message.
A presubmit serves only the listed cases and has no use for a miss's
closest-earlier-request snippets, while messages are about a third of a
night's objects and the copy's time grows with the object count. Each one
the fetch would have planned is counted once in `messages_not_fetched`, never
in `left_out` (nothing ran out of room; one only an ungraded build confirmed
stays in `ungraded_build`), and the messages budget's disk is 0.
The proxy still logs every miss, with no saved snippet or signature beside
it. Stored messages also answer one serving check: an answer slot whose entry
was recorded before entries began to note `earlier_answers_silent` reads them
to see the recorded request's earlier answers were silent, and without them
refuses the slot (`recorded_history_unknown`) and the request goes live. Entries recorded since carry the note, so that loss ends once the
bucket's lifecycle (CACHE_LIFECYCLE_DAYS) has replaced the older entries.

`--print-commit` downloads nothing but records, and prints the commit the
newest recording night ran (each record's `job.commit`, publish_cache.py), so
the lane's Prow job can check it out before anything else runs and replay the
code that recorded. It lists as a fetch does and takes the same records: young
enough to fetch, of the lane's mode and forge, at any normalizer version
(main's can differ from the recording's, which is the point). A night is one
run of the nightly schedule: its builds all start together from the same main
and publish over the next hours. A build's start is the creation time of its
first record, and graded builds whose starts are no more than NIGHT_SPAN_HOURS
apart, one after another, are one night. The night chosen is the newest whose
builds name more than half of the jobs the window's graded builds name (each
record's `job.name`, one per shard; NIGHT_ROSTER_SHARE). So a rerun of one
shard later in the day never takes over from the night that ran every shard,
while tonight's shards do once most of them have graded a run (every shard
had by about 01:30 UTC on 2026-12-07 and -08), a night missing a shard or two
included, and so does a rerun of most shards. When a newer night is passed
over, the summary names its builds and the jobs it lacked
(`passed_over_builds`, `missing_jobs`). With no night of most shards in the
window (tonight not graded yet, the last full night aged down to a shard or
two), it takes the night with the most jobs, the older on a tie, and the
summary says `no_majority`. A build whose newest record lists no
graded run (`runs` empty: one not yet past its first verdict, or a lane that
grades no case on this matrix, such as the Slack nightly) never sets the
night, here or in `--night-out`; its runs are fetched as before. Nor does a
build of the re-record job (RERECORD_JOB_NAME), whatever hour it ran: it is
fetched, and each such build pools on its own as `uncompared`.
A build's records all name its job, so it reads the newest record of each
build; only when the night's builds name more
than one commit does it read all their records, and print the commit whose
records confirmed answers to the most keys (a key's several alternates
counting once), saying so on stderr. Any listed key
outside the layout, and any record it reads that names an object outside the
layout or a commit that is not one, refuses as in a fetch. It prints nothing
and exits 1 when no build of that night names a commit (records written
before publish_cache.py wrote one), when it refuses, or when the listing
fails; the caller then stays on main. Its counts go to stderr, so stdout is
the commit or nothing.

`--ancestor-of <commit>` (resolved in the git repository at `--repo`, default
the working directory) restricts the choice, for --print-commit and for
--night-out alike, to builds whose commit is that commit or an ancestor of it
(`git merge-base --is-ancestor`), so a run whose checkout is older than the
newest night (a presubmit's base) anchors on the newest night it descends
from, among the builds with a record within `--max-age-hours`: the search is
no deeper than the window, so a base older than every night in it finds none,
and a caller with older bases needs a wider window. The filter comes before
the night and before the tie-break: nights and the jobs they are measured
against are made of the remaining builds, and the most-confirmed rule picks
among ancestors only, so a non-ancestor neither wins, nor joins a night, nor
counts toward any night's jobs.
A build naming no commit cannot be shown to be an ancestor and is left out. A
commit git cannot read in that repository (absent from a shallow clone)
counts as unknown, never as an ancestor: this reads the
repository and never fetches, so the caller decides how deep a clone it
trusts (a shallow one can also answer "no" for a real ancestor past its
boundary, which leaves an older night or none, never a wrong one). With
--print-commit, stderr counts the builds left out either way; with no
ancestor night in the window it prints nothing on stdout and exits 1, saying
how many hours it searched, and with a commit that does not resolve
(`error: ancestor_unresolved`) the same. With --night-out, the night file
names the ancestor night's builds, and is empty when there is none; that
night is also the anchor prefer_anchor() compares the other nights with
(with no ancestor night, nothing is preferred and every night pools as
before). The download and its exit status are otherwise as without the
option. In a fetch, a commit that does not resolve aborts before any
download: the summary line carries `error: ancestor_unresolved` and it exits 1. Without the option the choice is
unchanged.
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable, Collection, Dict, List, Optional, Sequence, Set, Tuple

import collect_shadow
import normalizer
import publish_cache as P
import replay_cache

CACHE_ROOT = P.CACHE_ROOT
BUILDS_DIR = P.BUILDS_DIR
RUNS_FILE = "nightly-runs.json"
# --night-out's file and its fields: the newest night's builds, and those by the commit they name.
NIGHT_FILE = "newest-night.json"
NIGHT_BUILDS = "builds"
NIGHT_COMMIT_BUILDS = "commit_builds"
HEX = P.HEX
# A record's key under replay-cache/.
RECORD_KEY_RE = re.compile(rf"^builds/({P.BUILD_PATTERN})/publish-[0-9]{{1,16}}\.json\Z")
SAFE_HEX = P.SAFE_HEX
# One `gcloud storage ls -l` object line: size, creation time, URL.
LS_LINE_RE = re.compile(r"^\s*(\d+)\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z\s+(gs://\S+)\s*$")
LS_TOTAL_PREFIX = "TOTAL:"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
SECONDS_PER_HOUR = 3600
DEFAULT_MAX_AGE_HOURS = 30.0
# The longest gap between two graded builds' starts that still keeps them in
# one night (--print-commit, --night-out). A build's start is its first record,
# and a night's shards all start from the 00:00 UTC schedule: their first
# records land within the first hour or so (00:20-00:32 UTC on 2026-12-07 and
# -08), a shard that waited for a pool project somewhat later. Four hours keeps
# those shards together and splits them from the night before. A build with no
# graded run never joins a night (graded()). A Deck rerun of one nightly shard
# later in the day is a night of its own, and is passed over: the night chosen
# is the newest whose graded builds name more than NIGHT_ROSTER_SHARE of the
# jobs the window's graded builds name (newest_night(), gke-labs/kube-agents#8230).
NIGHT_SPAN_HOURS = 4.0
# More than this share of the window's shards (jobs) makes a night the one the
# lane anchors on. Half: a night missing a shard or two still takes over (7 of
# the 29 nights from 2026-11-11 to 12-09 UTC had one with no graded run), and a
# rerun of one shard does not while a night of most shards is in the window.
# prefer_anchor() compares a night with the anchor only when the night's jobs
# cover more than this share of the anchor night's (covers_most()), and then
# only by the roots of the anchor's builds of those jobs.
NIGHT_ROSTER_SHARE = 0.5
# The re-record job's Prow name (hack/replay-proxy/README.md, "Re-recording after
# main's prompts move"; hack/ci-env.sh's REPLAY_RERECORD_JOB_NAME and
# rerecord_gate.py read this one). Its builds record the presubmit replay cases
# at any hour, so they never join or form a night (newest_night()) and
# prefer_anchor() pools each on its own as uncompared: a re-record whose first
# record lands within NIGHT_SPAN_HOURS of the nightly's shards would otherwise
# chain into their night, become anchor answers and give it a second commit.
RERECORD_JOB_NAME = "ci-kube-agents-replay-rerecord"
# --print-commit's staging: each build's newest record, then a contested night's records.
NEWEST_RECORDS_DIR = "newest"
NIGHT_RECORDS_DIR = "night"
# The bucket's lifecycle rule deletes an object this long after it was written
# (docs/ci-pool-projects.md, "The replay cache bucket"), so an answer the lane
# serves can have been first written by a night this old. Runs, for the verdict
# comparison, are read from records back this far; objects only from the
# --max-age-hours window.
CACHE_LIFECYCLE_DAYS = 30
SECONDS_PER_DAY = 86400
# `gcloud storage ls` on a prefix that matches nothing exits non-zero with this:
# an empty bucket, not a failure.
LS_MATCHED_NOTHING_RE = re.compile(r"matched no objects", re.IGNORECASE)
LIST_FAILED = "list_failed"
# The replay lane's limit for what replay serves (REPLAY_LANE_CACHE_MAX_BYTES in hack/ci-env.sh),
# which it passes: answers, alternates, weights, slots and variants.
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
# The replay lane's separate limit for stored messages (REPLAY_LANE_MESSAGE_MAX_BYTES), which are never
# served, only read to diagnose a miss: their own budget, so the served kinds never take their room and
# they never take the served kinds' (#7036).
DEFAULT_MAX_MESSAGE_BYTES = 512 * 1024 * 1024
# The cost of an object on the pod's disk: whole blocks, and a block for its
# directory entry (spool.py counts blocks for the same reason).
DISK_BLOCK_BYTES = 4096
FILE_OVERHEAD_BYTES = DISK_BLOCK_BYTES
GCLOUD_TIMEOUT_SECONDS = 600.0
TEXT_ENCODING = "utf-8"
STAGING_PREFIX = "replay-cache-fetch-"
GCLOUD_ENV = {"CLOUDSDK_CORE_DISABLE_PROMPTS": "1"}
# The order kinds are chosen in, and the kinds' names in the summary; the
# weights files (WEIGHTS) are charged between alternates and slots.
PRIORITY = (P.ANSWERS, P.ALTS, P.SLOTS, P.VARIANTS, P.MESSAGES)
# Kinds stored one directory deeper on disk (object_path), each new directory a block.
NESTED_KINDS = (P.VARIANTS, P.ALTS)
# An alternate a recent record confirms but no build in the window says it produced.
NOT_PRODUCED = "not_produced"
# An alternate every build in the window that produced it now counts 0 times
# (a producer later found disagreeing with its tag: publish_cache.py), so no
# graded run vouches for it any more.
ZERO_COUNT = "zero_count"
# The size an alternate is planned at when no in-window record confirmed it
# (its build's confirming record aged out): costed for real once downloaded.
UNKNOWN_SIZE = 0
# The weights files written beside the alternates (replay_cache.WEIGHTS_DIR), by name in the summary.
WEIGHTS = replay_cache.WEIGHTS_DIR
# Summary fields: the disk what was written takes, as disk_cost charges it, both budgets
# together (each budget's own figure, and bound, is SUMMARY_DISK_BY_BUDGET's), and per kind
# the disk what was left out would have taken.
SUMMARY_DISK = "disk"
SUMMARY_LEFT_OUT_BYTES = "left_out_bytes"
# Summary field: the disk the written cache takes per budget, each bounded by its own limit.
SUMMARY_DISK_BY_BUDGET = "disk_by_budget"
BUDGET_SERVED = "served"
BUDGET_MESSAGES = "messages"
# Summary field: per kind, the objects other than alternates left out because only
# builds that graded no run of the lane's mode and forge confirmed them (Fetched.ungraded_build).
SUMMARY_UNGRADED_BUILD = "ungraded_build"
# --ancestor-of: `git merge-base --is-ancestor` exits 0 for an ancestor (or the
# commit itself), 1 for none; anything else (128 for an object git can't read)
# leaves the commit unknown. A lookup is local, so a minute is generous.
GIT_IS_ANCESTOR = 0
GIT_NOT_ANCESTOR = 1
GIT_TIMEOUT_SECONDS = 60.0
# What `--ancestor-of` resolves to: a commit, never a tree or tag object.
GIT_COMMIT_SUFFIX = "^{commit}"
ANCESTOR_UNRESOLVED = "ancestor_unresolved"
# --cases: one case id per entry, comma-separated, the shape the proxy takes in
# REPLAY_SERVE_CASES (replay_proxy.CASE_ID_RE). An empty list is refused
# rather than read as no filter.
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
CASES_SEPARATOR = ","
# A night pools fully with the anchor night (the one --print-commit and
# --night-out choose) unless the anchor's builds of the jobs the night also ran
# start conversations from a root (publish_cache.RECORD_ROOT_COUNTS) the night
# never saw; then the anchor is
# preferred per key (prefer_anchor()). Such a root is a difference only when
# those builds' graded runs produced answers from it at least this many times,
# so a prompt version one errored or odd run reached doesn't split two nights
# that otherwise match. A root both nights have is never one, so a root whose
# count sits near this bound can't flip the comparison from one day to the
# next. The bound was chosen from the same lane days the offline replay
# measured, where the roots of rare runs and those of changed prompts were
# well separated.
ROOT_MIN_COUNT = 50
# How prefer_anchor() treated each night besides the anchor, in the summary's
# SUMMARY_NIGHTS: pooled fully (no root of the anchor's shared jobs is missing from it),
# anchor preferred per key (one is), or not compared (its jobs cover half the anchor's or fewer, a
# night's records predate root counts, or no anchor night), which pools as before.
SUMMARY_NIGHTS = "nights"
NIGHTS_ANCHOR = "anchor"
NIGHT_POOLED = "pooled"
NIGHT_ANCHOR_PREFERRED = "anchor_preferred"
NIGHT_UNCOMPARED = "uncompared"
NIGHT_BUILDS_FIELD = "builds"
# Alternates of this night's that prefer_anchor() left out: at a key the anchor
# produced, given by no night that pools with it, less any restored for want of another answer at the key.
NIGHT_LEFT_OUT = "left_out"
# Roots one of the anchor and this night counts ROOT_MIN_COUNT times and the other lacks (new_roots()); only the
# anchor's decide the rule, the night's are reported.
NIGHT_ROOTS_ONLY_ANCHOR = "roots_only_anchor"
NIGHT_ROOTS_ONLY_NIGHT = "roots_only_night"
# An alternate prefer_anchor() left out, in the summary's `skipped`.
ANCHOR_PREFERRED = "anchor_preferred"
# Summary field: alternates prefer_anchor() left out that came back because
# none of the alternates kept for their key arrived (Fetcher._restore_missing).
SUMMARY_ANCHOR_MISSING_RESTORED = "anchor_missing_restored"
# Where those are staged on download, apart from the planned alternates.
RESTORED_DIR = "restored"
# Bundles (publish_cache.RECORD_BUNDLE): where they are downloaded, and where
# their planned members are taken out before land() moves them into the cache.
BUNDLES_STAGE_DIR = "bundles"
BUNDLED_STAGE_DIR = "bundled"
# Summary field: the bundles downloaded and their bytes, the objects taken
# from them, the planned served objects no bundle covered and so downloaded
# one by one, the bundles chosen that did not arrive, and those that arrived
# unusable: not the size or sha256 their record gives (a write-once copy that
# found the name taken), or a local write that failed while taking them apart.
# The objects of a missing or unusable bundle are downloaded one by one.
SUMMARY_BUNDLES = "bundles"
BUNDLES_FETCHED = "fetched"
BUNDLES_BYTES = "bytes"
BUNDLES_OBJECTS = "objects"
BUNDLES_FALLBACK = "fallback_objects"
BUNDLES_MISSING = "missing"
BUNDLES_UNUSABLE = "unusable"
# A bundle member's name: `<normalizer version>/<object name>`.
BUNDLE_MEMBER_RE = re.compile(rf"^([0-9a-f]{{16}}){re.escape(P.BUNDLE_MEMBER_SEPARATOR)}(.+)\Z", re.DOTALL)
# The member types a bundle may hold: regular files alone.
BUNDLE_FILE_TYPES = (tarfile.REGTYPE, tarfile.AREGTYPE)
PARENT_SEGMENT = ".."
# The only PAX key a bundle member may carry: publish_cache.write_bundle's
# names are longer than a tar header holds, so tarfile writes `path`. No
# member nears 8 GiB, so none needs `size`, which would also override the
# size its header gives.
BUNDLE_PAX_KEYS = frozenset({"path"})
# A tar header block, and the only header types write_bundle emits: a
# per-member PAX header, and regular files as REGTYPE. Not the old type NUL
# (AREGTYPE): tarfile reads one whose name ends in `/` as a directory and
# skips none of the blocks this scan skips as its data.
TAR_BLOCK_BYTES = 512
TAR_PAX_TYPE = tarfile.XHDTYPE
TAR_ALLOWED_TYPES = (tarfile.XHDTYPE, tarfile.REGTYPE)
# A PAX record: `<length> <key>=<value>\n`, the length counting the whole record.
PAX_LENGTH_SEPARATOR = b" "
PAX_KEY_SEPARATOR = b"="
PAX_RECORD_END = b"\n"
TAR_SIZE_FIELD = slice(124, 136)
TAR_TYPE_FIELD = slice(156, 157)
TAR_BASE256_FLAG = 0x80
# tarfile decodes a numeric header field as ASCII before reading it (tarfile.nts).
TAR_FIELD_ENCODING = "ascii"
OCTAL = 8
# The largest metadata header a bundle may carry: a PAX `path` for the
# longest cache name is under 300 bytes.
BUNDLE_META_MAX_BYTES = 4096
SKIP_CHUNK_BYTES = 1024 * 1024
# The most a bundle can decompress to as publish_cache.write_bundle writes it:
# per member its header, a PAX header for its long name (a header block and
# one block of records), and its data in whole blocks; then the end-of-archive
# blocks, the whole padded to tarfile's record size.
TAR_PAX_HEADER_BYTES = 2 * TAR_BLOCK_BYTES
TAR_END_BYTES = 2 * TAR_BLOCK_BYTES
TAR_RECORD_BYTES = tarfile.RECORDSIZE
# Where a bundle is decompressed to, beside the download, before anything parses it.
DECOMPRESSED_SUFFIX = ".tar"
# A failure reading a downloaded bundle that says the archive itself is
# broken (it matched its sha256, so its writer made it so), not a local fault.
ARCHIVE_ERRORS = (gzip.BadGzipFile, EOFError, zlib.error, tarfile.TarError)
# Summary field under --no-messages: the stored messages the kept builds confirmed and the fetch did not download.
SUMMARY_MESSAGES_NOT_FETCHED = "messages_not_fetched"

Run = Callable[..., Optional[subprocess.CompletedProcess]]


@dataclass
class NightCommit:
    """--print-commit's answer: the newest night's commit, and what it was chosen from."""

    commit: str = ""
    records: int = 0
    other_job_records: int = 0
    builds: List[str] = field(default_factory=list)
    # The night's builds that name no commit, and the others by the commit they name.
    uncommitted_builds: int = 0
    commit_builds: Dict[str, List[str]] = field(default_factory=dict)
    # Per commit, the keys its records confirmed an answer to: counted only when the night names more than one.
    answers: Dict[str, int] = field(default_factory=dict)
    # --ancestor-of: the young builds of the lane's job left out because their
    # commit is not an ancestor, or is one git can't read (or names none).
    not_ancestor_builds: int = 0
    unknown_ancestry_builds: int = 0
    # Newer nights' builds passed over for lacking a job the chosen night ran, and those jobs.
    passed_over_builds: List[str] = field(default_factory=list)
    missing_jobs: List[str] = field(default_factory=list)
    # No night named most of the window's jobs, so the night with the most was taken.
    no_majority: bool = False


@dataclass
class NightRule:
    """How prefer_anchor() treated one night besides the anchor (SUMMARY_NIGHTS)."""

    builds: List[str]
    rule: str = NIGHT_UNCOMPARED
    left_out: int = 0
    roots_only_anchor: int = 0
    roots_only_night: int = 0
    # The alternates the rule took out of this night's builds, whether or not another build still gives them.
    taken: Set[Tuple[str, str]] = field(default_factory=set)


Ancestry = Callable[[str], Optional[bool]]


class GitAncestry:
    """--ancestor-of: whether a commit is `target` or an ancestor of it, in the repository at `repo`.

    True or False as `git merge-base --is-ancestor` says; None when git can't
    tell (the commit is not in the repository, or git failed). Never fetches.
    """

    def __init__(self, repo: str, target: str):
        self.repo = repo
        self.target = target
        self.known: Dict[str, Optional[bool]] = {}

    @classmethod
    def resolve(cls, repo: str, ref: str) -> Optional["GitAncestry"]:
        """The ancestry of the commit `ref` names in `repo`, or None when it names none."""
        proc = _git(repo, ["rev-parse", "--verify", "--quiet", ref + GIT_COMMIT_SUFFIX])
        commit = proc.stdout.decode(TEXT_ENCODING, "replace").strip() if proc is not None and proc.returncode == 0 else ""
        return cls(repo, commit) if P.COMMIT_RE.match(commit) else None

    def __call__(self, commit: str) -> Optional[bool]:
        if commit not in self.known:
            proc = _git(self.repo, ["merge-base", "--is-ancestor", commit, self.target])
            status = proc.returncode if proc is not None else None
            self.known[commit] = {GIT_IS_ANCESTOR: True, GIT_NOT_ANCESTOR: False}.get(status)  # type: ignore[arg-type]
        return self.known[commit]


def _git(repo: str, args: Sequence[str]) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError):
        return None


def ancestor_builds(commits: Dict[str, str], ancestry: Ancestry) -> Tuple[Dict[str, str], int, int]:
    """`commits` kept to the builds whose commit `ancestry` says is an ancestor (module docstring, --ancestor-of).

    Returns those, how many builds were left out as not ancestors, and how
    many as unknown: a commit git can't read, or no commit at all.
    """
    kept: Dict[str, str] = {}
    not_ancestor = unknown = 0
    for build, commit in commits.items():
        verdict = ancestry(commit) if commit else None
        if verdict:
            kept[build] = commit
        elif verdict is None:
            unknown += 1
        else:
            not_ancestor += 1
    return kept, not_ancestor, unknown


class Refused(Exception):
    """A key or name outside the layout: the download stops whole."""


@dataclass
class Bundle:
    """One record's bundle (publish_cache.RECORD_BUNDLE), as the fetch checks it against the record."""

    key: str
    # The build whose record names it: objects other than alternates come only from the plan's graded builds.
    build: str
    sha256: str
    bytes: int
    # Member name -> (size, slot target) as the record gives that object.
    members: Dict[str, Tuple[int, str]]


def tar_size(field: bytes) -> int:
    """A tar header's size field, read exactly as tarfile.nti reads it; Refused on a negative size or none.

    tarfile cuts the field at its first NUL, then reads the rest, stripped,
    as an octal integer; reading it any other way (a NUL before the digits)
    would skip blocks tarfile parses as headers.
    """
    text = field.split(b"\0", 1)[0]
    try:
        size = int(text.decode(TAR_FIELD_ENCODING).strip() or "0", OCTAL)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refused("a bundle member's size is not octal") from exc
    if size < 0:
        raise Refused("a bundle member's size is negative")
    return size


def decompressed_cap(sizes: Sequence[int]) -> int:
    """The most a bundle of members of these sizes decompresses to, as write_bundle writes it."""
    body = sum(TAR_BLOCK_BYTES + TAR_PAX_HEADER_BYTES + -(-size // TAR_BLOCK_BYTES) * TAR_BLOCK_BYTES
               for size in sizes) + TAR_END_BYTES
    return -(-body // TAR_RECORD_BYTES) * TAR_RECORD_BYTES


def decompress_bounded(path: str, into: str, cap: int) -> bool:
    """Decompress the gzip at `path` into `into`; False, stopping there, the moment it passes `cap` bytes.

    The header scan and tarfile then read only this bounded file, so neither
    can be made to hold more than the record allows in memory, whatever a
    header claims. Past the cap the bundle is unusable rather than refused:
    the cap has no slack, so a writer emitting one block more than today's
    would otherwise refuse every fetch.
    """
    written = 0
    with gzip.open(path, "rb") as stream, open(into, "wb") as out:
        while True:
            chunk = stream.read(min(SKIP_CHUNK_BYTES, cap - written + 1))
            if not chunk:
                return True
            written += len(chunk)
            if written > cap:
                return False
            out.write(chunk)


def pax_keys(payload: bytes) -> Set[str]:
    """The keys of a PAX header's records; Refused when a record is not in the format."""
    keys: Set[str] = set()
    pos = 0
    while pos < len(payload):
        space = payload.find(PAX_LENGTH_SEPARATOR, pos)
        digits = payload[pos:space] if space > pos else b""
        if not digits.isdigit():
            raise Refused("a bundle's PAX header is not in the format")
        length = int(digits)
        record = payload[pos:pos + length]
        if length <= space - pos + 1 or len(record) != length or not record.endswith(PAX_RECORD_END):
            raise Refused("a bundle's PAX header is not in the format")
        key, separator, _ = record[space - pos + 1:-1].partition(PAX_KEY_SEPARATOR)
        if not separator or not key:
            raise Refused("a bundle's PAX header is not in the format")
        keys.add(key.decode(TEXT_ENCODING, "replace"))
        pos += length
    return keys


def scan_bundle_headers(path: str, members: int, payload: int) -> None:
    """Read a bundle's raw tar headers before tarfile parses them; Refused on one tarfile should never see.

    Only the header types write_bundle emits pass (a per-member PAX header,
    regular files): a global PAX header, a GNU long name or sparse header, a
    link or anything else is refused, as is a PAX header larger than
    BUNDLE_META_MAX_BYTES, out of its format, or with a key other than
    `path` (a `size` would make tarfile read the next member at another
    size than this scan does), or not followed by a member header. Sizes are
    read as tarfile reads them (tar_size()). Refused too on a size in
    base-256, negative or not in octal, more members than its record lists, member data larger in sum
    than the sizes its record gives, or an archive that ends inside a header
    or a member: tarfile reads a metadata header whole into memory and walks
    every member. A PAX header's block must be NUL after its records, since
    tarfile reads the whole block and would apply a record hidden there.
    `path` is the decompressed tar (decompress_bounded()).
    """
    count = total = 0
    # A PAX header read whose member header has not come yet: tarfile reads
    # the next header for it recursively, so a run of them must not pass.
    pending_pax = False
    with open(path, "rb") as stream:
        while True:
            header = stream.read(TAR_BLOCK_BYTES)
            if len(header) < TAR_BLOCK_BYTES:
                raise Refused("a bundle ends inside a tar header")
            if not header.strip(b"\0"):
                if pending_pax:
                    raise Refused("a bundle's PAX header is not followed by a member")
                return
            kind = header[TAR_TYPE_FIELD]
            if kind not in TAR_ALLOWED_TYPES:
                raise Refused("a bundle holds a tar header type publishing never writes")
            field = header[TAR_SIZE_FIELD]
            if field[0] & TAR_BASE256_FLAG:
                raise Refused("a bundle member's size is in base-256")
            size = tar_size(field)
            if kind == TAR_PAX_TYPE:
                if pending_pax:
                    raise Refused("a bundle's PAX header is not followed by a member")
                pending_pax = True
                if size > BUNDLE_META_MAX_BYTES:
                    raise Refused("a bundle member's metadata header is too large")
                data = stream.read(size)
                if len(data) < size:
                    raise Refused("a bundle ends inside a member")
                if pax_keys(data) - BUNDLE_PAX_KEYS:
                    raise Refused("a bundle's PAX header carries a key other than path")
                padding = stream.read(-size % TAR_BLOCK_BYTES)
                if len(padding) < -size % TAR_BLOCK_BYTES:
                    raise Refused("a bundle ends inside a member")
                if padding.strip(b"\0"):
                    raise Refused("a bundle's PAX header has more than NUL after its records")
                size = 0
            else:
                pending_pax = False
                count += 1
                total += size
                if count > members:
                    raise Refused("a bundle holds more members than its record lists")
                if total > payload:
                    raise Refused("a bundle holds more data than its record gives")
                size = -(-size // TAR_BLOCK_BYTES) * TAR_BLOCK_BYTES
            left = size
            while left:
                chunk = stream.read(min(left, SKIP_CHUNK_BYTES))
                if not chunk:
                    raise Refused("a bundle ends inside a member")
                left -= len(chunk)


def bundle_member_problem(member: tarfile.TarInfo, listed: Dict[str, Tuple[int, str]], seen: Set[str]) -> str:
    """Why a bundle member refuses the download, or empty when it may be read.

    A member must be a regular file (no link, directory, device or sparse
    file), carry no PAX key but `path`, be named relative and
    without a `..` segment, in the cache layout under a normalizer version,
    listed once in its record's bundle, and the size the record gives that
    object.
    """
    if member.issym() or member.islnk():
        return "a bundle member is a link"
    if member.type not in BUNDLE_FILE_TYPES:
        return "a bundle member is not a regular file"
    if member.issparse():
        return "a bundle member is a sparse file"
    if set(member.pax_headers) - BUNDLE_PAX_KEYS:
        return "a bundle member carries a PAX key other than path"
    if os.path.isabs(member.name):
        return "a bundle member is named by an absolute path"
    if PARENT_SEGMENT in member.name.split(P.BUNDLE_MEMBER_SEPARATOR):
        return "a bundle member's name climbs out of the cache"
    match = BUNDLE_MEMBER_RE.match(member.name)
    if not match or not P.OBJECT_NAME_RE.match(match.group(2)):
        return "a bundle member is outside the cache layout"
    if member.name not in listed:
        return "a bundle member is not in its record's list"
    if member.name in seen:
        return "a bundle member is in the bundle twice"
    if member.size != listed[member.name][0]:
        return "a bundle member is not the size its record gives"
    return ""


class ListFailed(Exception):
    """The records could not be listed; `args[0]` is the failure's class, never gcloud's own text."""


@dataclass
class Fetched:
    records: int = 0
    # Older records read only for their runs (CACHE_LIFECYCLE_DAYS).
    verdict_records: int = 0
    builds: List[str] = field(default_factory=list)
    objects: int = 0
    # Recent records whose job's mode or forge isn't the lane's, or that name none.
    other_job_records: int = 0
    downloaded: int = 0
    bytes: int = 0
    by_kind: Dict[str, int] = field(default_factory=dict)
    left_out: Dict[str, int] = field(default_factory=dict)
    # Per kind, what did not fit would have taken on disk (disk_cost): left out
    # by the plan at the record's size, or removed at download at the real size.
    left_out_bytes: Dict[str, int] = field(default_factory=dict)
    # What the written objects take on disk (disk_cost), both budgets together: what the pod holds.
    disk: int = 0
    # The same per budget (budget_of): served under --max-bytes, messages under --max-message-bytes.
    disk_by_budget: Dict[str, int] = field(default_factory=dict)
    removed: Dict[str, int] = field(default_factory=dict)
    # Alternates the lane may not load (NOT_PRODUCED, ZERO_COUNT, ANCHOR_PREFERRED).
    skipped: Dict[str, int] = field(default_factory=dict)
    # Per kind, objects other than alternates only ungraded builds confirmed (SUMMARY_UNGRADED_BUILD).
    ungraded_build: Dict[str, int] = field(default_factory=dict)
    runs: Dict[str, List[Dict[str, object]]] = field(default_factory=dict)
    # The newest night of the lane's mode and forge (newest_night), as --night-out writes it.
    night_builds: List[str] = field(default_factory=list)
    night_commit_builds: Dict[str, List[str]] = field(default_factory=dict)
    # --cases: in-window records of builds that graded none of the listed cases, and the builds kept.
    other_case_records: int = 0
    case_builds: List[str] = field(default_factory=list)
    # Every other night of the window, by how prefer_anchor() treated it.
    night_rules: List[NightRule] = field(default_factory=list)
    # Alternates the rule left out that arrived after all, their key having no other (_restore_missing).
    restored: int = 0
    # Bundles (SUMMARY_BUNDLES): downloaded, their bytes, the objects taken from them, chosen but absent.
    bundles_fetched: int = 0
    bundle_bytes: int = 0
    bundled_objects: int = 0
    bundles_missing: int = 0
    bundles_unusable: int = 0
    # Planned served objects (publish_cache.BUNDLED_KINDS) downloaded one by one: no bundle had them.
    fallback_objects: int = 0
    # --no-messages: the stored messages the kept builds confirmed, each counted once, not downloaded.
    messages_not_fetched: int = 0

    def count(self, table: Dict[str, int], kind: str, n: int = 1) -> None:
        table[kind] = table.get(kind, 0) + n

    def leave_out(self, kind: str, cost: int) -> None:
        """Count one object of `kind` left out, and the disk it would have taken."""
        self.count(self.left_out, kind)
        self.count(self.left_out_bytes, kind, cost)


def budget_of(kind: str) -> str:
    """The budget a kind's objects are charged to: stored messages have their own (#7036)."""
    return BUDGET_MESSAGES if kind == P.MESSAGES else BUDGET_SERVED


def disk_cost(size: int) -> int:
    """What a file of `size` bytes takes on disk: whole blocks plus its directory entry."""
    return -(-max(size, 0) // DISK_BLOCK_BYTES) * DISK_BLOCK_BYTES + FILE_OVERHEAD_BYTES


def parse_listing(text: str, bucket: str) -> List[Tuple[int, float, str]]:
    """(size, created epoch, key under replay-cache/) of every listed object; Refused on anything else."""
    prefix = f"gs://{bucket}/{CACHE_ROOT}/"
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(LS_TOTAL_PREFIX):
            continue
        match = LS_LINE_RE.match(raw)
        if not match or not match.group(3).startswith(prefix):
            raise Refused("a listed line is not an object of the cache bucket")
        created = calendar.timegm(time.strptime(match.group(2), TIME_FORMAT))
        out.append((int(match.group(1)), float(created), match.group(3)[len(prefix):]))
    return out


def nested_dir(name: str) -> str:
    """The directory a variant or alternate is nested in on disk (its context or key), or empty for any other kind."""
    sub, _, base = name.partition("/")
    return f"{sub}/{base.partition(P.VARIANT_SEPARATOR)[0]}" if sub in NESTED_KINDS else ""


def object_path(dest: str, name: str) -> str:
    """Where replay_cache.py reads an object: variants and alternates nested one directory per context or key."""
    sub, _, base = name.partition("/")
    if sub in NESTED_KINDS:
        context, _, answer = base.partition(P.VARIANT_SEPARATOR)
        return os.path.join(dest, sub, context, answer)
    return os.path.join(dest, sub, base)


def graded(record: Dict[str, object]) -> bool:
    """Whether a record lists at least one graded run: only such a build can set the newest night.

    publish_cache.py rebuilds `runs` from the verdicts on each call, so a
    record usually lists every run its build has graded so far; a pass that
    can't read its verdicts lists none. By choice the newest record decides,
    in night_commit() and fetch() alike, so such a build sits out the night.
    A record listing none is a build still before its first
    verdict, a pass that couldn't read its verdicts, or a build that grades no
    case on the lane's matrix:
    ci-kube-agents-eval-nightly-slack records as the lane's mode and forge with
    no runs every morning, and would otherwise anchor any lane run after it on
    its commit. That holds only while the Slack lane writes no bench-gate
    case-*.json into the directory it publishes from; if it ever does, its
    builds count as graded again.
    """
    runs = record.get(P.RECORD_RUNS)
    return isinstance(runs, list) and len(runs) > 0


def rerecords(builds, names: Dict[str, str]) -> Set[str]:
    """The builds among `builds` whose newest record names the re-record job (RERECORD_JOB_NAME)."""
    return {b for b in builds if names.get(b, "") == RERECORD_JOB_NAME}


def nights_of(builds, started: Dict[str, float]) -> List[List[str]]:
    """`builds` by start, split wherever two starts are more than NIGHT_SPAN_HOURS apart."""
    nights: List[List[str]] = []
    for build in sorted(builds, key=lambda b: (started[b], b)):
        if nights and started[build] - started[nights[-1][-1]] <= NIGHT_SPAN_HOURS * SECONDS_PER_HOUR:
            nights[-1].append(build)
        else:
            nights.append([build])
    return nights


def night_jobs(builds: Sequence[str], names: Dict[str, str]) -> Set[str]:
    """The jobs (shards) `builds` name; a build naming none counts for none."""
    return {names.get(b, "") for b in builds} - {""}


def covers_most(jobs: Set[str], roster: Set[str]) -> bool:
    """Whether `jobs` name more than NIGHT_ROSTER_SHARE of `roster` (newest_night(), prefer_anchor())."""
    return len(jobs & roster) > NIGHT_ROSTER_SHARE * len(roster)


def newest_night(started: Dict[str, float], commits: Dict[str, str],
                 names: Dict[str, str]) -> Tuple[List[str], Dict[str, List[str]], int, List[str], List[str], bool]:
    """The newest night that ran most of the window's shards (module docstring, --print-commit).

    `started` is each build's first record's creation time; `commits` the
    commit each graded build (graded()) of the lane's mode and forge names,
    empty for none; `names` the job each of them names (its newest record's
    job name, one per shard of the schedule), empty for none.

    The builds, by start, split into nights wherever two starts are more than
    NIGHT_SPAN_HOURS apart; graded reruns that each start within the span of
    the one before chain into one night, which can then name several commits
    (night_commit()'s most-confirmed rule decides). The window's roster is
    every job any of these builds names. The night chosen is the newest whose
    builds name more than half of the roster, so a rerun of one shard later in
    the day never takes over from the night that ran them all
    (gke-labs/kube-agents#8230), while tonight's shards do once most of them
    have graded a run, a night missing a shard or two included. A rerun of
    most shards does too. The roster is the whole window's, never only the
    older night's builds still in it, so a night aging out shard by shard
    never lets a one-shard rerun count as most of it while a night of most
    shards is in the window. With no such night (tonight has graded nothing
    yet, and the last full night has aged out down to a shard or two), the
    night with the most jobs, the oldest of those tied, so a rerun does not
    displace what is left of the night before it; the caller reports that no
    night had most. With no job named at all, the newest night. A build
    naming no job counts for no job.
    Returns the night's builds, those by the commit they name, how many name
    none, the builds of newer nights passed over with the roster's jobs they
    lacked, so a lane held on an older night says why, and whether no night
    had most of the roster.
    """
    skipped = rerecords(commits, names)
    commits = {b: c for b, c in commits.items() if b not in skipped}
    if not commits:
        return [], {}, 0, [], [], False
    nights = nights_of(commits, started)
    jobs = [night_jobs(night, names) for night in nights]
    roster: Set[str] = set().union(*jobs)
    most = [i for i, jobs_of_night in enumerate(jobs) if covers_most(jobs_of_night, roster)]
    if most:
        pick = most[-1]
    elif roster:
        pick = max(range(len(nights)), key=lambda i: (len(jobs[i]), -i))
    else:
        pick = len(nights) - 1
    chosen = nights[pick]
    passed = [b for night in nights[pick + 1:] for b in night]
    lacked: Set[str] = set().union(*(roster - jobs_of_night for jobs_of_night in jobs[pick + 1:]))
    builds = sorted(chosen)
    commit_builds: Dict[str, List[str]] = {}
    for build in builds:
        if commits[build]:
            commit_builds.setdefault(commits[build], []).append(build)
    return (builds, commit_builds, sum(1 for b in builds if not commits[b]), sorted(passed), sorted(lacked),
            bool(roster) and not most)


def new_roots(counts: Dict[str, int], other: Dict[str, int]) -> Set[str]:
    """The roots `counts` reaches ROOT_MIN_COUNT for that `other` never counted (the anchor's shared jobs' against a night's decide prefer_anchor())."""
    return {root for root, count in counts.items() if count >= ROOT_MIN_COUNT and not other.get(root)}


def prefer_anchor(anchor: Sequence[str], started: Dict[str, float], produced_by: Dict[str, Set[Tuple[str, str]]],
                  counted: Dict[str, Dict[Tuple[str, str], int]], roots: Dict[str, Optional[Dict[str, int]]],
                  names: Dict[str, str], rerecord_builds: Collection[str] = ()
                  ) -> Tuple[Dict[str, Set[Tuple[str, str]]], List[NightRule], Set[Tuple[str, str]]]:
    """Each night's answers kept or left out against the anchor night's (module docstring, gke-labs/kube-agents#7881).

    `anchor` is the night newest_night() chose; `produced_by` and `counted`
    are fetch()'s, per build; `roots` is each build's newest in-window
    record's root counts (publish_cache.RECORD_ROOT_COUNTS), None for a record
    without them; `names` the job each graded build names, as newest_night()
    reads them; `rerecord_builds` the builds any in-window record of names the
    re-record job, since one whose newest record is ungraded is not in
    `names`. The other builds that produced anything split into nights
    as nights_of() splits them. A night is compared only when its jobs cover
    more than half of the anchor night's (covers_most(), the share
    newest_night() chooses by): a one-shard rerun, or an older night partly
    aged out of the window, lacks the roots of the clusters its missing shards
    ran, which says nothing about a prompt change. A night differs from the
    anchor only when the anchor's builds of the jobs the night also ran
    (night_jobs()), summed, count a root ROOT_MIN_COUNT times that the night,
    summed over all its builds, never saw (new_roots()): a changed prompt is a
    new root on the newer, anchor side. The anchor's builds of a job the night
    did not run are left out of the sum, since their clusters' roots (a
    Cluster Agent's SOUL names its cluster) are ones the night cannot have; a
    night of 3 of 4 shards with the anchor's prompts so pools. A root only the
    other night has is no difference, so
    a partial anchor (tonight, before every shard has graded) that has not
    yet reached a cluster an older full night ran still pools with it; it is
    counted all the same (NightRule.roots_only_night). A night that does not
    differ pools fully. A night that differs keeps only, at each key the
    anchor produced (an alternate it counts more than 0 times), the
    alternates the anchor produced too; it still gives every alternate of a
    key the anchor lacks. A night covering half the anchor's jobs or fewer, a
    night or an anchor with a build lacking root counts, or no anchor at all,
    pools as before.

    Returns `produced_by` with those alternates taken out of the differing
    nights' builds (so weight() counts only what is kept), each night's rule,
    and the alternates the rule left out: those the window vouched for
    (weight() above 0) that no kept build vouches for any more. One a kept
    build still lists with a count of 0 is among them: only the rule took
    its weight away.
    """
    anchor_builds = [b for b in anchor if b in produced_by]
    # A re-record forms no night: each pools on its own, uncompared, however close to a night it ran.
    candidates = [b for b, pairs in produced_by.items() if pairs and b not in anchor_builds]
    alone = sorted(rerecords(candidates, names) | {b for b in candidates if b in rerecord_builds})
    others = nights_of([b for b, pairs in produced_by.items() if pairs and b not in anchor_builds and b not in alone],
                       started)
    rules = [NightRule(builds=sorted(night)) for night in others] + [NightRule(builds=[b]) for b in alone]
    if not anchor_builds or any(roots.get(b) is None for b in anchor_builds):
        return produced_by, rules, set()
    anchor_jobs = night_jobs(anchor, names)
    anchor_pairs = {pair for b in anchor_builds for pair in produced_by[b] if counted.get(b, {}).get(pair, 1) > 0}
    anchor_keys = {fingerprint for fingerprint, _ in anchor_pairs}
    kept = {build: set(pairs) for build, pairs in produced_by.items()}
    for night, rule in zip(others, rules[:len(others)]):
        jobs = night_jobs(night, names)
        if not covers_most(jobs, anchor_jobs) or any(roots.get(b) is None for b in night):
            continue
        # Only the anchor's shards the night ran: a missing shard's roots are its cluster's, not a prompt change.
        anchor_roots = summed_roots(roots, [b for b in anchor_builds if names.get(b, "") in jobs])
        night_roots = summed_roots(roots, night)
        rule.roots_only_anchor = len(new_roots(anchor_roots, night_roots))
        rule.roots_only_night = len(new_roots(night_roots, anchor_roots))
        if not rule.roots_only_anchor:
            rule.rule = NIGHT_POOLED
            continue
        rule.rule = NIGHT_ANCHOR_PREFERRED
        for build in night:
            out = {pair for pair in kept[build] if pair[0] in anchor_keys and pair not in anchor_pairs}
            kept[build] -= out
            rule.taken |= out
    taken = set().union(*(rule.taken for rule in rules))
    preferred = {pair for pair in taken if weight(pair, kept, counted) == 0 < weight(pair, produced_by, counted)}
    for rule in rules:
        rule.left_out = len(rule.taken & preferred)
    return kept, rules, preferred


def only_cases(kept: Set[str], produced_all: Dict[str, Set[Tuple[str, str]]],
               produced_by: Dict[str, Set[Tuple[str, str]]], counted: Dict[str, Dict[Tuple[str, str], int]],
               rules: List[NightRule]) -> Tuple[Dict[str, Set[Tuple[str, str]]], Dict[str, Set[Tuple[str, str]]],
                                                Set[Tuple[str, str]]]:
    """--cases, once prefer_anchor() has judged every build: produced_all, produced_by and the left-out set, among `kept` only.

    A left-out alternate is one a listed case's build vouched for that no
    such build the rule kept still vouches for, as prefer_anchor() decides it
    over every build; each night's `left_out` is recounted to match.
    """
    produced_all = {build: pairs for build, pairs in produced_all.items() if build in kept}
    produced_by = {build: pairs for build, pairs in produced_by.items() if build in kept}
    pairs = set().union(*produced_all.values()) if produced_all else set()
    preferred = {pair for pair in pairs
                 if weight(pair, produced_by, counted) == 0 < weight(pair, produced_all, counted)}
    for rule in rules:
        rule.left_out = len(rule.taken & preferred)
    return produced_all, produced_by, preferred


def summed_roots(roots: Dict[str, Optional[Dict[str, int]]], builds: Sequence[str]) -> Dict[str, int]:
    """Root counts summed over builds: separate runs, as weight() sums them."""
    out: Dict[str, int] = {}
    for build in builds:
        for root, count in (roots.get(build) or {}).items():
            out[root] = out.get(root, 0) + count
    return out


class Fetcher:
    def __init__(self, *, bucket: str, version: str, run: Run, max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
                 max_bytes: int = DEFAULT_MAX_BYTES, max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
                 clock: Callable[[], float] = time.time,
                 mode: str = P.MODE_NEXT, forge: str = P.DEFAULT_FORGE, ancestry: Optional[Ancestry] = None,
                 cases: Optional[Sequence[str]] = None, no_messages: bool = False):
        self.bucket = bucket
        # --no-messages: no stored message is downloaded, whatever --max-message-bytes allows.
        self.no_messages = no_messages
        # --cases: objects come only from builds that graded one of these; None takes every build.
        self.cases = frozenset(cases) if cases is not None else None
        # --ancestor-of: the night is chosen among builds whose commit this says is an ancestor.
        self.ancestry = ancestry
        # The lane's own install mode and forge: objects come only from records of the same.
        self.mode = mode
        self.forge = forge
        self.version = version
        self.run = run
        self.max_age_seconds = max_age_hours * SECONDS_PER_HOUR
        self.verdict_age_seconds = max(CACHE_LIFECYCLE_DAYS * SECONDS_PER_DAY, self.max_age_seconds)
        self.max_bytes = max_bytes
        self.max_message_bytes = max_message_bytes
        self.clock = clock

    def limit(self, budget: str) -> int:
        """A budget's bound: --max-message-bytes for stored messages, --max-bytes for the rest."""
        return self.max_message_bytes if budget == BUDGET_MESSAGES else self.max_bytes

    def _gcloud(self, kind: str, args: Sequence[str], input: Optional[bytes] = None) -> Optional[subprocess.CompletedProcess]:
        return self.run(kind, ["gcloud", "storage", *args], GCLOUD_TIMEOUT_SECONDS, input=input, env=GCLOUD_ENV)

    def listed(self) -> List[Tuple[float, str]]:
        """(created, key) of every publish record in the bucket, oldest first.

        An empty bucket lists nothing; a listing that fails raises ListFailed
        with the failure's class, so a lane that can't read the bucket never
        reads as one with nothing to replay.
        """
        proc = self._gcloud("list_records", ["ls", "-l", f"gs://{self.bucket}/{CACHE_ROOT}/{BUILDS_DIR}/**"])
        if proc is None:
            raise ListFailed(LIST_FAILED)
        if proc.returncode != 0:
            if LS_MATCHED_NOTHING_RE.search((proc.stderr or b"").decode(TEXT_ENCODING, "replace")):
                return []
            raise ListFailed(f"{LIST_FAILED}_{collect_shadow.error_class(proc.stderr)}")
        listed = parse_listing(proc.stdout.decode(TEXT_ENCODING, "replace"), self.bucket)
        for _, _, key in listed:
            if not RECORD_KEY_RE.match(key):
                raise Refused("a key under builds/ is not a publish record")
        return [(created, key) for _, created, key in sorted(listed, key=lambda item: (item[1], item[2]))]

    def records(self) -> List[str]:
        """Keys of the records young enough to replay, oldest first."""
        oldest = self.clock() - self.max_age_seconds
        return [key for created, key in self.listed() if created >= oldest]

    def _download(self, kind: str, urls: Sequence[str], into: str) -> None:
        os.makedirs(into, exist_ok=True)
        # --continue-on-error: an object a lifecycle rule has expired since its
        # record was written is skipped, not the end of the download.
        self._gcloud(kind, ["cp", "--continue-on-error", "-I", into + os.sep],
                     input=("\n".join(urls) + "\n").encode())

    def _confirmed(self, record: Dict[str, object], version: Optional[str] = None) -> List[Tuple[str, int, str]]:
        """(name, bytes, slot target) of every object a record confirms at a version (default this one); Refused on any outside the layout."""
        out = []
        objects = (record.get(P.RECORD_OBJECTS) or {}) if isinstance(record.get(P.RECORD_OBJECTS), dict) else {}
        items = objects.get(self.version if version is None else version) or []
        if not isinstance(items, list):
            raise Refused("a record's objects at a version are not a list")
        for item in items:
            name = item.get(P.OBJECT_NAME) if isinstance(item, dict) else None
            size = item.get(P.OBJECT_BYTES) if isinstance(item, dict) else None
            if not isinstance(name, str) or not P.OBJECT_NAME_RE.match(name):
                raise Refused("a record confirms a name outside the cache layout")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise Refused("a record gives an object no size")
            target = str(item.get(P.OBJECT_TARGET) or "")
            if name.startswith(P.SLOTS + "/") and not SAFE_HEX.match(target):
                raise Refused("a record gives a slot no answer")
            out.append((name, size, target))
        return out

    def _produced(self, record: Dict[str, object]) -> Set[Tuple[str, str]]:
        """(fingerprint, answer) of every alternate a record says its night's graded runs produced, at this version.

        Refused when the field is there but not in its shape: the writer is
        then not the code this reads.
        """
        produced = record.get(P.RECORD_PRODUCED)
        if produced is None:
            return set()
        if not isinstance(produced, dict):
            raise Refused("a record's produced answers are not a map")
        out: Set[Tuple[str, str]] = set()
        for version, keys in produced.items():
            if not isinstance(keys, dict):
                raise Refused("a record's produced answers are not a map")
            for fingerprint, answers in keys.items():
                if not SAFE_HEX.match(str(fingerprint)) or not isinstance(answers, list) or not all(
                        isinstance(a, str) and SAFE_HEX.match(a) for a in answers):
                    raise Refused("a record names a produced answer outside the cache layout")
                if version == self.version:
                    out.update((fingerprint, answer) for answer in answers)
        return out

    def _produced_counts(self, record: Dict[str, object]) -> Dict[Tuple[str, str], int]:
        """(fingerprint, answer) -> count of every alternate a record counts (RECORD_PRODUCED_COUNTS), at this version.

        Empty for a record written before the field. Refused when it is there
        but not in its shape, as _produced is.
        """
        counts = record.get(P.RECORD_PRODUCED_COUNTS)
        if counts is None:
            return {}
        if not isinstance(counts, dict):
            raise Refused("a record's produced counts are not a map")
        out: Dict[Tuple[str, str], int] = {}
        for version, keys in counts.items():
            if not isinstance(keys, dict):
                raise Refused("a record's produced counts are not a map")
            for fingerprint, answers in keys.items():
                if not SAFE_HEX.match(str(fingerprint)) or not isinstance(answers, dict):
                    raise Refused("a record counts an answer outside the cache layout")
                for answer, count in answers.items():
                    if not (isinstance(answer, str) and SAFE_HEX.match(answer)) or not isinstance(count, int) \
                            or isinstance(count, bool) or count < 0:
                        raise Refused("a record counts an answer outside the cache layout")
                    if version == self.version:
                        out[(fingerprint, answer)] = count
        return out

    def _root_counts(self, record: Dict[str, object]) -> Optional[Dict[str, int]]:
        """A record's root counts (publish_cache.RECORD_ROOT_COUNTS) at this version; None for a record written before them.

        Refused when the field is there but not in its shape, as _produced is.
        """
        counts = record.get(P.RECORD_ROOT_COUNTS)
        if counts is None:
            return None
        if not isinstance(counts, dict):
            raise Refused("a record's root counts are not a map")
        out: Dict[str, int] = {}
        for version, roots in counts.items():
            if not isinstance(roots, dict):
                raise Refused("a record's root counts are not a map")
            for root, count in roots.items():
                if not (isinstance(root, str) and P.ROOT_RE.match(root)) or not isinstance(count, int) \
                        or isinstance(count, bool) or count < 0:
                    raise Refused("a record counts a root that is not one")
                if version == self.version:
                    out[root] = count
        return out

    def _same_job(self, record: Dict[str, object]) -> bool:
        """Whether a record's job graded the lane's own mode on its forge; a record naming no job doesn't."""
        job = record.get(P.RECORD_JOB)
        return isinstance(job, dict) and job.get(P.JOB_MODE) == self.mode and job.get(P.JOB_FORGE) == self.forge

    def _job_name(self, record: Dict[str, object]) -> str:
        """The job a record names (its shard of the schedule), or empty for none or one that is not a string."""
        job = record.get(P.RECORD_JOB)
        name = job.get(P.JOB_NAME, "") if isinstance(job, dict) else ""
        return name if isinstance(name, str) else ""

    def _commit(self, record: Dict[str, object]) -> str:
        """The commit a record's job names, or empty for none; Refused on one that is not a commit."""
        job = record.get(P.RECORD_JOB)
        commit = job.get(P.JOB_COMMIT, "") if isinstance(job, dict) else ""
        if commit and not (isinstance(commit, str) and P.COMMIT_RE.match(commit)):
            raise Refused("a record names a commit that is not one")
        return commit or ""

    def _read_records(self, keys: Sequence[str], stage: str) -> Dict[str, object]:
        """Each record's content by key, downloaded in as few copies as their names allow.

        A copy lands every object in one directory by its base name, which is
        unique within a build only, so keys whose names collide go in later copies.
        """
        return {key: P.read_json(path) for key, path in self._download_keys("fetch_records", keys, stage).items()}

    def _download_keys(self, kind: str, keys: Sequence[str], stage: str) -> Dict[str, str]:
        """Download keys under replay-cache/ into `stage`; returns where each would land (it may not have).

        A copy lands every object in one directory by its base name, so keys
        whose base names collide go in later copies.
        """
        out: Dict[str, str] = {}
        pending = list(keys)
        copy = 0
        while pending:
            batch: List[str] = []
            names: Set[str] = set()
            rest: List[str] = []
            for key in pending:
                name = os.path.basename(key)
                if name in names:
                    rest.append(key)
                else:
                    names.add(name)
                    batch.append(key)
            into = os.path.join(stage, str(copy))
            self._download(kind, [f"gs://{self.bucket}/{CACHE_ROOT}/{k}" for k in batch], into)
            for key in batch:
                out[key] = os.path.join(into, os.path.basename(key))
            pending, copy = rest, copy + 1
        return out

    def _bundle(self, record: Dict[str, object], build: str) -> Optional[Bundle]:
        """A record's bundle (publish_cache.RECORD_BUNDLE), or None for a record without one.

        Refused when the field is there but not in its shape, or lists a
        member its record does not confirm: the writer is then not the code
        this reads. The key is built from the record's own build, never read.
        """
        bundle = record.get(P.RECORD_BUNDLE)
        if bundle is None:
            return None
        if not isinstance(bundle, dict):
            raise Refused("a record's bundle is not a map")
        name, sha, size, members = (bundle.get(P.BUNDLE_NAME), bundle.get(P.BUNDLE_SHA256),
                                    bundle.get(P.BUNDLE_BYTES), bundle.get(P.BUNDLE_MEMBERS))
        if not isinstance(name, str) or not P.BUNDLE_NAME_RE.match(name) or not isinstance(sha, str) \
                or not P.SHA256_RE.match(sha) or not isinstance(size, int) or isinstance(size, bool) or size < 0 \
                or not isinstance(members, list):
            raise Refused("a record's bundle is not in its shape")
        objects = record.get(P.RECORD_OBJECTS)
        described = {P.bundle_member(version, item_name): (item_size, target)
                     for version in (objects if isinstance(objects, dict) else {})
                     for item_name, item_size, target in self._confirmed(record, version)}
        listed: Dict[str, Tuple[int, str]] = {}
        for member in members:
            if not isinstance(member, str) or member not in described:
                raise Refused("a record's bundle lists an object the record does not confirm")
            listed[member] = described[member]
        return Bundle(key=f"{P.BUNDLES_DIR}/{build}/{name}", build=build, sha256=sha, bytes=size, members=listed)

    def _open_bundle(self, path: str, bundle: Bundle, wanted: Set[str], into: str) -> Optional[Dict[str, str]]:
        """Check a downloaded bundle whole, then take out the members in `wanted`; returns member -> local path.

        None when the bundle is unusable: not the size or sha256 its record
        gives (an innocent cause: a write-once copy that found its name taken
        left another file there), or a local write failing while taking it
        apart, or one decompressing past decompressed_cap(); whatever it wrote
        is removed, and its objects are then downloaded one by one. Refused
        only for a defect inside an archive that matches its sha256
        (scan_bundle_headers(), bundle_member_problem(), or one that does not
        decompress): its writer made it so. The download and its decompressed
        copy are deleted before this returns, so staging holds one
        decompressed bundle at a time.
        """
        out: Dict[str, str] = {}
        tar = path + DECOMPRESSED_SUFFIX
        try:
            if os.path.getsize(path) != bundle.bytes or P.file_sha256(path) != bundle.sha256:
                return None
            if not decompress_bounded(path, tar, decompressed_cap([size for size, _ in bundle.members.values()])):
                return None
            scan_bundle_headers(tar, len(bundle.members), sum(size for size, _ in bundle.members.values()))
            with tarfile.open(tar, mode="r:") as archive:
                members = archive.getmembers()
                seen: Set[str] = set()
                for member in members:
                    problem = bundle_member_problem(member, bundle.members, seen)
                    if problem:
                        raise Refused(problem)
                    seen.add(member.name)
                for member in members:
                    if member.name not in wanted:
                        continue
                    target = os.path.join(into, member.name)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    source = archive.extractfile(member)
                    if source is None:
                        continue
                    with source, os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                                   P.BUNDLE_MEMBER_MODE), "wb") as handle:
                        out[member.name] = target
                        shutil.copyfileobj(source, handle)
        except (*ARCHIVE_ERRORS, RecursionError, MemoryError, ValueError) as exc:
            # Whatever the scan missed that tarfile cannot parse is a defect of the archive, never a crash:
            # the decompression bound caps the file, not the size a header makes tarfile ask to read.
            raise Refused("a bundle could not be read") from exc
        except OSError:
            for written in out.values():
                with contextlib.suppress(OSError):
                    os.remove(written)
            return None
        finally:
            for staged in (tar, path):
                with contextlib.suppress(OSError):
                    os.remove(staged)
        return out

    def _fetch_bundles(self, bundles: Sequence[Bundle], planned: Dict[str, Tuple[int, str]],
                       also: Dict[str, Tuple[int, str]], graded_builds: Set[str], stage: str,
                       result: Fetched) -> Dict[str, str]:
        """Download the bundles covering `planned` and take out the members they may give.

        `bundles` are the selected records', newest first; `planned` and
        `also` (alternates prefer_anchor() left out, which may be restored)
        map object names at this version to the (size, slot target) the plan
        took them at. A bundle may give an object only when its record gives
        the same size and target, and, for anything but an alternate, only
        when its build is one the plan takes such objects from (a graded
        build). A bundle is downloaded when it may give a planned object no
        bundle before it gives. Returns object name -> local path for every
        member taken out; the rest are downloaded one by one. A bundle that
        does not arrive is counted `missing`, one that arrives unusable
        (_open_bundle()) `unusable`.
        """
        def gives(bundle: Bundle, name: str, want: Tuple[int, str]) -> bool:
            if P.alternate_parts(name) is None and bundle.build not in graded_builds:
                return False
            return bundle.members.get(P.bundle_member(self.version, name)) == want

        uncovered = dict(planned)
        chosen: List[Bundle] = []
        for bundle in bundles:
            covers = [name for name, want in uncovered.items() if gives(bundle, name, want)]
            if covers:
                chosen.append(bundle)
                for name in covers:
                    del uncovered[name]
        if not chosen:
            return {}
        paths = self._download_keys("fetch_bundles", [b.key for b in chosen], os.path.join(stage, BUNDLES_STAGE_DIR))
        out: Dict[str, str] = {}
        remaining = {**also, **planned}
        for bundle in chosen:
            path = paths[bundle.key]
            if not os.path.isfile(path) or os.path.islink(path):
                result.bundles_missing += 1
                continue
            wanted = {P.bundle_member(self.version, name) for name, want in remaining.items()
                      if gives(bundle, name, want)}
            taken = self._open_bundle(path, bundle, wanted, os.path.join(stage, BUNDLED_STAGE_DIR))
            if taken is None:
                result.bundles_unusable += 1
                continue
            result.bundles_fetched += 1
            result.bundle_bytes += bundle.bytes
            for member, local in taken.items():
                name = BUNDLE_MEMBER_RE.match(member).group(2)  # type: ignore[union-attr]
                remaining.pop(name, None)
                out[name] = local
        return out

    def _checked(self, record: Dict[str, object]) -> str:
        """A record's commit, after the checks a fetch makes of every version's names (Refused on any)."""
        objects = record.get(P.RECORD_OBJECTS)
        for version in (objects if isinstance(objects, dict) else {}):
            self._confirmed(record, version)
        self._produced(record)
        self._produced_counts(record)
        self._root_counts(record)
        return self._commit(record)

    def _case_builds(self, records: Dict[str, object]) -> Set[str]:
        """--cases: the builds whose records (key -> content) list a graded run of a listed case."""
        out: Set[str] = set()
        for key, record in records.items():
            runs = record.get(P.RECORD_RUNS) if isinstance(record, dict) else None
            if not isinstance(runs, list):
                continue
            # A case that is not a string (a list, a dict) matches nothing; `in` would raise on it.
            if any(isinstance(r, dict) and isinstance(r.get(P.RUN_CASE), str)
                   and r.get(P.RUN_CASE) in self.cases for r in runs):  # type: ignore[operator]
                out.add(RECORD_KEY_RE.match(key).group(1))  # type: ignore[union-attr]
        return out

    def night_commit(self) -> NightCommit:
        """The commit the newest night of the lane's mode and forge ran (module docstring, --print-commit).

        A build's records all carry its job, so its newest record says its
        mode, forge and commit: one small object per build. Only when the
        night's builds name more than one commit are all their records read,
        to count the keys (version, fingerprint) each commit's records
        confirmed an answer to, whatever the number of alternates per key.
        """
        result = NightCommit()
        listed = self.listed()
        now = self.clock()
        started: Dict[str, float] = {}
        newest_key: Dict[str, str] = {}
        by_build: Dict[str, List[str]] = {}
        for created, key in listed:  # oldest first: a build's first record sets its start
            build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            started.setdefault(build, created)
            if created >= now - self.max_age_seconds:
                newest_key[build] = key
                by_build.setdefault(build, []).append(key)
        stage = tempfile.mkdtemp(prefix=STAGING_PREFIX)
        try:
            commits: Dict[str, str] = {}
            names: Dict[str, str] = {}
            for key, record in self._read_records(sorted(newest_key.values()), os.path.join(stage, NEWEST_RECORDS_DIR)).items():
                if not isinstance(record, dict):
                    continue
                result.records += 1
                commit = self._checked(record)
                if not self._same_job(record):
                    result.other_job_records += 1
                    continue
                if not graded(record):
                    continue
                build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
                commits[build] = commit
                names[build] = self._job_name(record)
            if self.ancestry is not None:
                commits, result.not_ancestor_builds, result.unknown_ancestry_builds = ancestor_builds(
                    commits, self.ancestry)
            if not commits:
                return result
            (result.builds, result.commit_builds, result.uncommitted_builds, result.passed_over_builds,
             result.missing_jobs, result.no_majority) = newest_night(started, commits, names)
            if len(result.commit_builds) == 1:
                result.commit = next(iter(result.commit_builds))
            if len(result.commit_builds) <= 1:
                return result
            night_keys = [k for b in result.builds if commits[b] for k in by_build[b]]
            answers: Dict[str, Set[Tuple[str, str]]] = {c: set() for c in result.commit_builds}
            for key, record in self._read_records(night_keys, os.path.join(stage, NIGHT_RECORDS_DIR)).items():
                if not isinstance(record, dict):
                    continue
                self._checked(record)
                build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
                objects = record.get(P.RECORD_OBJECTS)
                for version in (objects if isinstance(objects, dict) else {}):
                    # Requests covered, not objects: a key's several alternates count once.
                    answers[commits[build]].update((version, P.answered_key(name))
                                                   for name, _, _ in self._confirmed(record, version)
                                                   if P.answered_key(name) is not None)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        result.answers = {commit: len(names) for commit, names in answers.items()}
        latest = {c: max(started[b] for b in builds) for c, builds in result.commit_builds.items()}
        # The most keys answered; then the latest build to start; then by name, so the choice is stable.
        result.commit = max(answers, key=lambda c: (len(answers[c]), latest[c], c))
        return result

    def _plan(self, confirmed: List[Tuple[str, int, str]], result: Fetched,
              produced_by: Dict[str, Set[Tuple[str, str]]], counted: Dict[str, Dict[Tuple[str, str], int]],
              ) -> Dict[str, List[Tuple[str, int, str]]]:
        """What fits, by kind in PRIORITY order, each kind under its budget's bound (budget_of); the rest counted as left out.

        Once the alternates are chosen, the room for each weights file they
        need (a key with two or more) is charged before slots, at its size
        over all of them, which is never less than the file written over the
        ones that arrive. A file that does not fit is not counted here: the
        download decides it (_write_weights).
        """
        by_kind: Dict[str, List[Tuple[str, int, str]]] = {kind: [] for kind in PRIORITY}
        for item in confirmed:
            by_kind[item[0].partition("/")[0]].append(item)
        chosen: Dict[str, List[Tuple[str, int, str]]] = {kind: [] for kind in PRIORITY}
        answers: Set[str] = set()
        contexts: Set[str] = set()
        alternates_of: Dict[str, List[str]] = {}
        used: Dict[str, int] = {BUDGET_SERVED: 0, BUDGET_MESSAGES: 0}
        for kind in PRIORITY:
            budget = budget_of(kind)
            for name, size, target in by_kind[kind]:
                if kind == P.SLOTS and target not in answers:
                    result.leave_out(kind, disk_cost(size))
                    continue
                cost = disk_cost(size)
                context = nested_dir(name)
                if context and context not in contexts:
                    cost += DISK_BLOCK_BYTES
                if used[budget] + cost > self.limit(budget):
                    result.leave_out(kind, cost)
                    continue
                used[budget] += cost
                if context:
                    contexts.add(context)
                key = P.answered_key(name)
                if key is not None:
                    answers.add(key)
                parts = P.alternate_parts(name)
                if parts is not None:
                    alternates_of.setdefault(parts[0], []).append(parts[1])
                chosen[kind].append((name, size, target))
            if kind != P.ALTS:
                continue
            for fingerprint, names in sorted(alternates_of.items()):
                if len(names) < 2:
                    continue
                cost = weights_cost(weights_of(fingerprint, names, produced_by, counted))
                if used[BUDGET_SERVED] + cost <= self.max_bytes:
                    used[BUDGET_SERVED] += cost
        return chosen

    def _write_weights(self, dest: str, produced_by: Dict[str, Set[Tuple[str, str]]],
                       counted: Dict[str, Dict[Tuple[str, str], int]], answers_of: Dict[str, List[str]],
                       used: int, result: Fetched) -> int:
        """A weights file (replay_cache.WEIGHTS_DIR) for every key two or more alternates arrived for, within the bound.

        Run once the alternates are in and before any slot, variant or
        message, by key; `used` is what the arrived served objects take at
        their real size (the served budget: a weights file is never charged
        to the messages'). A key with one answer has nothing to weigh. A file past
        the bound is left out and counted: its key's answers then each weigh
        1. Returns the bytes used, these files included.
        """
        cache = replay_cache.AnswerCache(dest)
        for fingerprint, names in sorted(answers_of.items()):
            if len(names) < 2:
                continue
            weights = weights_of(fingerprint, names, produced_by, counted)
            cost = weights_cost(weights)
            if used + cost > self.max_bytes:
                result.leave_out(WEIGHTS, cost)
                continue
            if cache.save_weights(fingerprint, weights):
                used += cost
                result.count(result.by_kind, WEIGHTS)
        return used

    def _restore_missing(self, left_out_by_key: Dict[str, List[Tuple[str, int, str]]],
                         answers_of: Dict[str, List[str]], produced_by: Dict[str, Set[Tuple[str, str]]],
                         produced_all: Dict[str, Set[Tuple[str, str]]], result: Fetched,
                         land: Callable[[List[Tuple[str, int, str]]], Tuple[List[str], List[str]]]) -> None:
        """Bring back the alternates prefer_anchor() left out at each key none of the kept alternates arrived for.

        The rule keeps a run on the anchor's chain only while the anchor's
        answer is there to serve: one that fails to download, is left out for
        room, or has expired from the bucket would otherwise leave the key
        with no answer, where pooling would have served the differing night's.
        Those alternates are given back to the builds that produced them, so
        the key's weights count them, downloaded with `land` (at their real
        size, under the served budget), and counted in `objects`. Each that
        arrives leaves the rule's counts (`skipped`, the night's `left_out`):
        one moved into the cache is counted as restored and downloaded, one
        left out for room as removed, never in both places.

        Known limit: restores land after the planned alternates, so near
        `--max-bytes` they compete with the weights files written after them,
        and a restored alternate can take the room a weights file needed (its
        key's answers then weigh 1, as for any weights file past the budget).
        """
        restore = [item for fingerprint, items in sorted(left_out_by_key.items()) if fingerprint not in answers_of
                   for item in items]
        if not restore:
            return
        result.objects += len(restore)
        for name, _, _ in restore:
            pair = P.alternate_parts(name)
            for build, pairs in produced_all.items():
                if pair in pairs:
                    produced_by[build].add(pair)  # type: ignore[arg-type]
        moved, arrived = land(restore)
        result.restored += len(moved)
        for name in arrived:
            pair = P.alternate_parts(name)
            result.count(result.skipped, ANCHOR_PREFERRED, -1)
            for rule in result.night_rules:
                if pair in rule.taken:
                    rule.left_out -= 1
        if not result.skipped.get(ANCHOR_PREFERRED):
            result.skipped.pop(ANCHOR_PREFERRED, None)

    def _newest_roots(self, newest_key: Dict[str, str], stage: str) -> Dict[str, Optional[Dict[str, int]]]:
        """Each build's root counts from its newest in-window record, already in `stage` (prefer_anchor()).

        None for a build whose newest record is unreadable, of another job, or
        written before root counts.
        """
        out: Dict[str, Optional[Dict[str, int]]] = {}
        for build, key in newest_key.items():
            record = P.read_json(os.path.join(stage, BUILDS_DIR, build, os.path.basename(key)))
            out[build] = self._root_counts(record) if isinstance(record, dict) and self._same_job(record) else None
        return out

    def fetch(self, dest: str, runs_out: Optional[str] = None, night_out: Optional[str] = None) -> Fetched:
        result = Fetched()
        listed = self.listed()
        now = self.clock()
        started: Dict[str, float] = {}
        for created, key in listed:  # oldest first: a build's first record sets its start
            started.setdefault(RECORD_KEY_RE.match(key).group(1), created)  # type: ignore[union-attr]
        commits: Dict[str, str] = {}
        names: Dict[str, str] = {}
        # Builds any in-window record of names the re-record job, graded or not (prefer_anchor()).
        rerecord_builds: Set[str] = set()
        keys = [key for created, key in listed if created >= now - self.max_age_seconds]
        # Each build's newest in-window record, as night_commit() reads it: only it can set the night.
        newest_key: Dict[str, str] = {}
        for key in keys:  # oldest first, so the newest wins
            newest_key[RECORD_KEY_RE.match(key).group(1)] = key  # type: ignore[union-attr]
        # Older builds, within the lifecycle, for their runs only: the newest
        # record of each usually holds every run it graded (a pass that can't
        # read its verdicts lists none), so one small object per build, about
        # three a night.
        recent_builds = set(newest_key)
        verdict_keys: Dict[str, str] = {}
        for created, key in listed:
            build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
            if build not in recent_builds and created >= now - self.verdict_age_seconds:
                verdict_keys[build] = key  # oldest first, so the newest wins
        stage = tempfile.mkdtemp(prefix=STAGING_PREFIX)
        try:
            by_build: Dict[str, List[str]] = {}
            for key in [*keys, *verdict_keys.values()]:
                by_build.setdefault(RECORD_KEY_RE.match(key).group(1), []).append(key)  # type: ignore[union-attr]
            # One copy per build: a record's name is unique within its build only.
            for build, build_keys in by_build.items():
                self._download("fetch_records", [f"gs://{self.bucket}/{CACHE_ROOT}/{k}" for k in build_keys],
                               os.path.join(stage, BUILDS_DIR, build))
            for build, key in verdict_keys.items():
                record = P.read_json(os.path.join(stage, BUILDS_DIR, build, os.path.basename(key)))
                runs = record.get(P.RECORD_RUNS) if isinstance(record, dict) else None
                if isinstance(runs, list):
                    result.verdict_records += 1
                    result.runs[build] = [r for r in runs if isinstance(r, dict)]
            # Every in-window record, read once: --cases decides a build by all of them.
            recent: Dict[str, object] = {}
            for key in keys:
                build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
                recent[key] = P.read_json(os.path.join(stage, BUILDS_DIR, build, os.path.basename(key)))
            kept = self._case_builds(recent) if self.cases is not None else set()
            result.case_builds = sorted(kept)
            # Builds any of whose in-window records of the lane's mode and forge
            # lists a graded run: only they supply objects other than alternates,
            # so a build that grades nothing here (the Slack nightly) takes no
            # room. Any record, not the newest: a pass that couldn't read its
            # verdicts lists none, and the build's objects still came from runs.
            # Limit: only in-window records count, so a build whose graded records
            # have all aged out of the window, and whose later passes all failed to
            # read verdicts, is treated as ungraded too (counted in ungraded_build).
            graded_builds = {RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
                             for key, record in recent.items()
                             if isinstance(record, dict) and self._same_job(record) and graded(record)}
            confirmed: Dict[str, Tuple[str, int, str]] = {}
            # Objects other than alternates only ungraded builds confirmed so far.
            ungraded: Dict[str, Tuple[str, int, str]] = {}
            # Per build, the alternates its in-window records say it produced
            # (listed or counted), and its newest record's count of each (weight()).
            produced_by: Dict[str, Set[Tuple[str, str]]] = {}
            counted: Dict[str, Dict[Tuple[str, str], int]] = {}
            # Every alternate an in-window record confirmed, decided once all are read.
            alternates: Dict[str, Tuple[str, int, str]] = {}
            # The bundles of the records whose objects are taken, newest first.
            bundles: List[Bundle] = []
            # Newest first, so what the bound leaves out is the oldest.
            for key in reversed(keys):
                build = RECORD_KEY_RE.match(key).group(1)  # type: ignore[union-attr]
                record = recent[key]
                if not isinstance(record, dict):
                    continue
                result.records += 1
                if build not in result.builds:
                    result.builds.append(build)
                runs = record.get(P.RECORD_RUNS)
                if isinstance(runs, list) and len(runs) > len(result.runs.get(build, [])):
                    result.runs[build] = [r for r in runs if isinstance(r, dict)]
                # Every record's names are checked, matching or not: a name
                # outside the layout means the writer is not this code.
                items = self._confirmed(record)
                produced = self._produced(record)
                counts = self._produced_counts(record)
                self._root_counts(record)
                bundle = self._bundle(record, build)
                if not self._same_job(record):
                    result.other_job_records += 1
                    continue
                # The anchor night and the comparison with it read every build
                # of the lane's job and forge; --cases narrows only what is fetched, below.
                produced_by.setdefault(build, set()).update(produced, counts)
                if self._job_name(record) == RERECORD_JOB_NAME:
                    rerecord_builds.add(build)
                for pair, count in counts.items():
                    counted.setdefault(build, {}).setdefault(pair, count)  # newest record first
                # An ungraded build's runs and alternates still count; the night skips it.
                # Its newest record decides, as in night_commit(): an older one listing runs does not,
                # nor does one behind a newest record that is unreadable or names no job.
                if key == newest_key[build] and graded(record):
                    names.setdefault(build, self._job_name(record))
                    try:
                        commits.setdefault(build, self._commit(record))
                    except Refused:
                        # The cache is still fetched: this build counts as naming
                        # no commit in the night file, and the others keep theirs.
                        commits.setdefault(build, "")
                if self.cases is not None and build not in kept:
                    result.other_case_records += 1
                    continue
                if bundle is not None:
                    bundles.append(bundle)
                for item in items:
                    if P.alternate_parts(item[0]) is not None:
                        alternates.setdefault(item[0], item)
                    elif build in graded_builds:
                        confirmed.setdefault(item[0], item)
                    else:
                        ungraded.setdefault(item[0], item)
            for name in ungraded:
                if name not in confirmed:
                    result.count(result.ungraded_build, name.partition("/")[0])
            if self.no_messages:
                # What the plan would have weighed against --max-message-bytes, each name once.
                unfetched = [name for name in confirmed if name.partition("/")[0] == P.MESSAGES]
                for name in unfetched:
                    del confirmed[name]
                result.messages_not_fetched = len(unfetched)
            if self.ancestry is not None:
                commits = ancestor_builds(commits, self.ancestry)[0]
            result.night_builds, result.night_commit_builds, *_ = newest_night(started, commits, names)
            # What the records say before prefer_anchor() takes anything out:
            # an alternate is refused (NOT_PRODUCED, ZERO_COUNT) by these, and
            # only one they let in can be one the rule left out.
            produced_all = produced_by
            produced_by, result.night_rules, preferred = prefer_anchor(
                result.night_builds, started, produced_all, counted, self._newest_roots(newest_key, stage), names,
                rerecord_builds)
            if self.cases is not None:
                produced_all, produced_by, preferred = only_cases(kept, produced_all, produced_by, counted,
                                                                  result.night_rules)
            if preferred:
                result.count(result.skipped, ANCHOR_PREFERRED, len(preferred))
            # The alternates the rule left out, by key, each as it would be
            # planned: restore_missing() brings back a key's when none of the
            # alternates kept for it arrives.
            left_out_by_key: Dict[str, List[Tuple[str, int, str]]] = {}
            eligible = set().union(*produced_all.values()) if produced_all else set()

            def admit(pair: Tuple[str, str], item: Tuple[str, int, str]) -> None:
                if pair not in eligible:
                    # Confirmed in the bucket, but no build in the window produced
                    # it: it could be an older night's, so it never comes in.
                    result.count(result.skipped, NOT_PRODUCED)
                elif weight(pair, produced_all, counted) == 0:
                    result.count(result.skipped, ZERO_COUNT)
                elif pair in preferred:
                    left_out_by_key.setdefault(pair[0], []).append(item)
                else:
                    confirmed.setdefault(item[0], item)

            for name, item in alternates.items():
                admit(P.alternate_parts(name), item)  # type: ignore[arg-type]
            for fingerprint, answer in sorted(eligible):
                name = f"{P.ALTS}/{fingerprint}{P.VARIANT_SEPARATOR}{answer}{P.JSON_SUFFIX}"
                if name not in alternates:
                    # Counted by a build whose confirming record aged out of the window.
                    admit((fingerprint, answer), (name, UNKNOWN_SIZE, ""))
            result.objects = len(confirmed)
            chosen = self._plan(list(confirmed.values()), result, produced_by, counted)
            # What replay serves comes from the bundles that hold it where one
            # does (publish_cache.RECORD_BUNDLE), each object costed and
            # checked by land() as a single download would be; the rest, and
            # every stored message, one by one.
            bundled = self._fetch_bundles(
                bundles, {name: (size, target) for kind in P.BUNDLED_KINDS for name, size, target in chosen[kind]},
                {name: (size, target) for items in left_out_by_key.values() for name, size, target in items},
                graded_builds, stage, result)
            prefix = P.cache_prefix(self.bucket, self.version)
            # Per budget (budget_of), at the real sizes.
            used: Dict[str, int] = {BUDGET_SERVED: 0, BUDGET_MESSAGES: 0}
            contexts: Set[str] = set()
            answers: Set[str] = set()
            # Each key's alternates that arrived, for its weights file.
            answers_of: Dict[str, List[str]] = {}

            def land(kind: str, items: Sequence[Tuple[str, int, str]], into: str) -> Tuple[List[str], List[str]]:
                """Download `items` of `kind` into `into` and move each that fits into the cache.

                An item a bundle gave is taken from it; one that then fails a
                check of its content (a slot naming another answer than its
                record's) is downloaded on its own instead. Returns the names
                moved, and every name that arrived (moved, or removed for room
                or a wrong target).
                """
                budget = budget_of(kind)
                os.makedirs(into, exist_ok=True)
                single = []
                from_bundle: Set[str] = set()
                for name, _, _ in items:
                    if name in bundled:
                        shutil.move(bundled.pop(name), os.path.join(into, os.path.basename(name)))
                        from_bundle.add(name)
                    else:
                        single.append(name)
                if single:
                    self._download("fetch_objects", [f"{prefix}/{name}" for name in single], into)
                retry = []
                for name, _, target in items:
                    got = os.path.join(into, os.path.basename(name))
                    if name in from_bundle and kind == P.SLOTS and os.path.isfile(got) \
                            and P.read_json(got) != target:
                        os.remove(got)
                        from_bundle.discard(name)
                        retry.append(name)
                if retry:
                    self._download("fetch_objects", [f"{prefix}/{name}" for name in retry], into)
                result.bundled_objects += len(from_bundle)
                if kind in P.BUNDLED_KINDS:
                    result.fallback_objects += len(single) + len(retry)
                moved: List[str] = []
                arrived: List[str] = []
                for name, _, target in items:
                    got = os.path.join(into, os.path.basename(name))
                    if not os.path.isfile(got) or os.path.islink(got):
                        continue
                    arrived.append(name)
                    if kind == P.SLOTS and (P.read_json(got) != target or target not in answers):
                        result.count(result.removed, kind)
                        continue
                    size = os.path.getsize(got)
                    cost = disk_cost(size)
                    context = nested_dir(name)
                    if context and context not in contexts:
                        cost += DISK_BLOCK_BYTES
                    if used[budget] + cost > self.limit(budget):
                        result.count(result.removed, kind)
                        result.count(result.left_out_bytes, kind, cost)
                        continue
                    used[budget] += cost
                    if context:
                        contexts.add(context)
                    target_path = object_path(dest, name)
                    os.makedirs(os.path.dirname(target_path), exist_ok=True)
                    shutil.move(got, target_path)
                    key = P.answered_key(name)
                    if key is not None:
                        answers.add(key)
                    parts = P.alternate_parts(name)
                    if parts is not None:
                        answers_of.setdefault(parts[0], []).append(parts[1])
                    result.downloaded += 1
                    result.bytes += size
                    result.count(result.by_kind, kind)
                    moved.append(name)
                return moved, arrived

            for kind in PRIORITY:
                if kind == P.SLOTS:
                    # Right after the alternates, before anything below them can take the room.
                    self._restore_missing(left_out_by_key, answers_of, produced_by, produced_all, result,
                                          lambda items: land(P.ALTS, items, os.path.join(stage, RESTORED_DIR)))
                    used[BUDGET_SERVED] = self._write_weights(dest, produced_by, counted, answers_of,
                                                              used[BUDGET_SERVED], result)
                if chosen[kind]:
                    land(kind, chosen[kind], os.path.join(stage, kind))
            result.disk = sum(used.values())
            result.disk_by_budget = dict(used)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        if runs_out:
            with open(runs_out, "w", encoding=TEXT_ENCODING) as handle:
                json.dump(result.runs, handle, sort_keys=True)
        if night_out:
            with open(night_out, "w", encoding=TEXT_ENCODING) as handle:
                json.dump({NIGHT_BUILDS: result.night_builds, NIGHT_COMMIT_BUILDS: result.night_commit_builds},
                          handle, sort_keys=True)
        return result


def weight(pair: Tuple[str, str], produced_by: Dict[str, Set[Tuple[str, str]]],
           counted: Dict[str, Dict[Tuple[str, str], int]]) -> int:
    """How often the window's graded runs produced one alternate: summed over the builds that produced it.

    A build's records count again on every call (publish_cache.RECORD_PRODUCED_COUNTS),
    so its newest record's count is the build's and its records are not
    summed; different builds are different runs, so they are. A build whose
    records give no count (written before them) adds 1: it published the
    answer, so it produced it at least once. A build whose newest count is 0
    adds nothing: an answer it put up on an earlier pass lost its graded
    producer. 0 overall means no build in the window vouches for the answer,
    and fetch refuses it.
    """
    return sum(counted.get(build, {}).get(pair, 1)
               for build, pairs in sorted(produced_by.items()) if pair in pairs)


def weights_of(fingerprint: str, names: Sequence[str], produced_by: Dict[str, Set[Tuple[str, str]]],
               counted: Dict[str, Dict[Tuple[str, str], int]]) -> Dict[str, int]:
    """A key's weights file content: each named alternate's weight()."""
    return {name: weight((fingerprint, name), produced_by, counted) for name in sorted(names)}


def weights_cost(weights: Dict[str, int]) -> int:
    """What a weights file takes on disk, written as replay_cache.AnswerCache.save_weights writes it."""
    return disk_cost(len(replay_cache.weights_text(weights).encode(TEXT_ENCODING)))


def answers_arrived(dest: str) -> bool:
    """Whether any answer, in either layout, is in the filled cache directory."""
    for sub in (P.ANSWERS, P.ALTS):
        try:
            if os.listdir(os.path.join(dest, sub)):
                return True
        except OSError:
            continue
    return False


def default_run(kind: str, cmd: Sequence[str], timeout: float, input: Optional[bytes] = None,
                env: Optional[Dict[str, str]] = None) -> Optional[subprocess.CompletedProcess]:
    merged = dict(os.environ)
    merged.update(env or {})
    try:
        proc = subprocess.run(list(cmd), input=input, capture_output=True, timeout=timeout, env=merged,
                              stdin=None if input is not None else subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError):
        return None
    # `cp --continue-on-error` exits non-zero when it skipped an object, and
    # `ls` when it matched nothing; the caller reads both from the status and
    # stderr (Fetcher.listed tells an empty bucket from a failed listing).
    if proc.returncode != 0 and kind not in ("fetch_records", "fetch_objects", "fetch_bundles", "list_records"):
        return None
    return proc


def parse_cases(text: str) -> Optional[List[str]]:
    """--cases's ids, sorted and once each; None when any entry is not a case id, and [] for none."""
    out: Set[str] = set()
    for entry in text.split(CASES_SEPARATOR):
        entry = entry.strip()
        if not CASE_ID_RE.match(entry):
            return None
        out.add(entry)
    return sorted(out)
def nights_summary(result: Fetched) -> Dict[str, object]:
    """SUMMARY_NIGHTS: the anchor night's builds, and every other night under the rule prefer_anchor() gave it."""
    out: Dict[str, object] = {NIGHTS_ANCHOR: result.night_builds}
    for kind in (NIGHT_POOLED, NIGHT_ANCHOR_PREFERRED, NIGHT_UNCOMPARED):
        out[kind] = [{NIGHT_BUILDS_FIELD: r.builds, NIGHT_LEFT_OUT: r.left_out,
                      NIGHT_ROOTS_ONLY_ANCHOR: r.roots_only_anchor, NIGHT_ROOTS_ONLY_NIGHT: r.roots_only_night}
                     for r in result.night_rules if r.rule == kind]
    return out


def print_commit(fetcher: Fetcher) -> int:
    """--print-commit: the newest night's commit on stdout and 0, or nothing on stdout and 1; counts on stderr."""
    summary: Dict[str, object] = {"event": "print_commit"}
    try:
        night = fetcher.night_commit()
    except Refused as exc:
        summary.update(error="refused", reason=str(exc))
        print(json.dumps(summary, sort_keys=True), file=sys.stderr)
        return 1
    except ListFailed as exc:
        summary["error"] = str(exc)
        print(json.dumps(summary, sort_keys=True), file=sys.stderr)
        return 1
    summary.update(records=night.records, other_job_records=night.other_job_records, builds=night.builds,
                   uncommitted_builds=night.uncommitted_builds, commit_builds=night.commit_builds,
                   answers=night.answers)
    if night.passed_over_builds:
        summary.update(passed_over_builds=night.passed_over_builds, missing_jobs=night.missing_jobs)
    if night.no_majority:
        summary["no_majority"] = True
    ancestry = fetcher.ancestry
    if ancestry is not None:
        summary.update(ancestor_of=getattr(ancestry, "target", ""), not_ancestor_builds=night.not_ancestor_builds,
                       unknown_ancestry_builds=night.unknown_ancestry_builds)
    print(json.dumps(summary, sort_keys=True), file=sys.stderr)
    if not night.commit and ancestry is not None:
        print(f"no recording night with a record in the last {fetcher.max_age_seconds / SECONDS_PER_HOUR:g} hours ran"
              " an ancestor of the --ancestor-of commit; nothing to anchor on (an older one needs a wider"
              " --max-age-hours)", file=sys.stderr)
        return 1
    if not night.commit:
        print("no record of the newest night names a commit; the lane stays on main", file=sys.stderr)
        return 1
    if len(night.answers) > 1:
        print(f"the newest night's records name {len(night.answers)} commits; printing {night.commit},"
              f" whose records confirmed the most answers ({night.answers[night.commit]})", file=sys.stderr)
    print(night.commit)
    return 0


def main(argv: Optional[Sequence[str]] = None, clock: Callable[[], float] = time.time) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--dest", default="", help="the cache directory to fill (replay_cache.py's layout)")
    parser.add_argument("--print-commit", action="store_true",
                        help="print the commit the newest recording night ran, and download nothing else")
    parser.add_argument("--runs-out", default="", help=f"where to write the records' runs per build ({RUNS_FILE})")
    parser.add_argument("--night-out", default="",
                        help=f"where to write the newest night's builds by the commit they name ({NIGHT_FILE})")
    parser.add_argument("--version", default=normalizer.NORMALIZER_VERSION,
                        help="the normalizer version to fetch (default: this checkout's)")
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                        help="the disk bound for what replay serves (answers, alternates, weights, slots, variants)")
    parser.add_argument("--max-message-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES,
                        help="the separate disk bound for stored messages, which are never served")
    parser.add_argument("--forge", default="", help="the lane's EVAL_FORGE (empty is github)")
    parser.add_argument("--ancestor-of", default="",
                        help="choose the newest night among builds whose commit is this commit or an ancestor of it")
    parser.add_argument("--repo", default=os.curdir, help="the git repository --ancestor-of is resolved in")
    parser.add_argument("--cases", default=None,
                        help="comma-separated case ids: fetch only from builds that graded one of them")
    parser.add_argument("--no-messages", action="store_true",
                        help="download no stored message (a miss's snippets only); counted as messages_not_fetched")
    args = parser.parse_args(argv)
    if not args.print_commit and not args.dest:
        parser.error("--dest is required unless --print-commit")
    cases = parse_cases(args.cases) if args.cases is not None else None
    if args.cases is not None and not cases:
        parser.error(f"--cases names no case, or one that is not a case id: {args.cases!r}")
    if cases is not None and args.print_commit:
        parser.error("--cases is for a fetch, not --print-commit")
    if args.no_messages and args.print_commit:
        parser.error("--no-messages is for a fetch, not --print-commit")
    summary: Dict[str, object] = {"event": "fetch", "version": args.version}
    if not P.valid_bucket(args.bucket) or not P.NORMALIZER_VERSION_RE.match(args.version):
        summary["error"] = "bad_arguments"
        # --print-commit keeps stdout for the commit alone.
        print(json.dumps(summary, sort_keys=True), file=sys.stderr if args.print_commit else sys.stdout)
        return 1
    ancestry = None
    if args.ancestor_of:
        ancestry = GitAncestry.resolve(args.repo, args.ancestor_of)
        if ancestry is None:
            summary["error"] = ANCESTOR_UNRESOLVED
            print(json.dumps(summary, sort_keys=True), file=sys.stderr if args.print_commit else sys.stdout)
            return 1
    job = P.job_identity("", args.forge)
    fetcher = Fetcher(bucket=args.bucket, version=args.version, run=default_run,
                      max_age_hours=args.max_age_hours, max_bytes=args.max_bytes,
                      max_message_bytes=args.max_message_bytes,
                      mode=job[P.JOB_MODE], forge=job[P.JOB_FORGE], ancestry=ancestry, cases=cases, clock=clock,
                      no_messages=args.no_messages)
    if args.print_commit:
        return print_commit(fetcher)
    try:
        result = fetcher.fetch(args.dest, args.runs_out or None, args.night_out or None)
    except Refused as exc:
        summary["error"] = "refused"
        summary["reason"] = str(exc)
        print(json.dumps(summary, sort_keys=True))
        return 1
    except ListFailed as exc:
        # The class only (collect_shadow.error_class): gcloud's own text can name the bucket.
        summary["error"] = str(exc)
        print(json.dumps(summary, sort_keys=True))
        return 1
    summary.update(records=result.records, verdict_records=result.verdict_records,
                   other_job_records=result.other_job_records, builds=len(result.builds),
                   objects=result.objects,
                   downloaded=result.downloaded, bytes=result.bytes, fetched=result.by_kind,
                   left_out=result.left_out, removed=result.removed, skipped=result.skipped)
    summary[SUMMARY_UNGRADED_BUILD] = result.ungraded_build
    summary[SUMMARY_DISK] = result.disk
    summary[SUMMARY_DISK_BY_BUDGET] = result.disk_by_budget
    summary[SUMMARY_LEFT_OUT_BYTES] = result.left_out_bytes
    if cases is not None:
        summary.update(cases=sorted(cases), case_builds=len(result.case_builds),
                       other_case_records=result.other_case_records)
    if args.no_messages:
        summary[SUMMARY_MESSAGES_NOT_FETCHED] = result.messages_not_fetched
    summary[SUMMARY_NIGHTS] = nights_summary(result)
    summary[SUMMARY_ANCHOR_MISSING_RESTORED] = result.restored
    summary[SUMMARY_BUNDLES] = {BUNDLES_FETCHED: result.bundles_fetched, BUNDLES_BYTES: result.bundle_bytes,
                                BUNDLES_OBJECTS: result.bundled_objects, BUNDLES_FALLBACK: result.fallback_objects,
                                BUNDLES_MISSING: result.bundles_missing, BUNDLES_UNUSABLE: result.bundles_unusable}
    print(json.dumps(summary, sort_keys=True))
    return 0 if answers_arrived(args.dest) else 1


if __name__ == "__main__":
    sys.exit(main())
