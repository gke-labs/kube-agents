"""Request normalization and fingerprinting for the shadow-mode replay proxy.

The rules are the "Normalization" and "What goes into the cache key" sections
of examples/inference-replay/eval-design.md. Every identifier that differs
between otherwise identical runs becomes a placeholder numbered by first
appearance in the request (`⟦TASK_1⟧`), so two runs that differ only in IDs
produce the same fingerprint, while state (counts, statuses, CPU and memory
quantities, versions) stays literal.

NORMALIZER_VERSION is a hash of this file's bytes: any change to a rule here
changes every fingerprint, so a fingerprint recorded by one normalizer never
matches one computed by another. Keep rules in this file for that reason.
"""

from __future__ import annotations

import bisect
import calendar
import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

# Hex digits of the normalizer source hash kept in NORMALIZER_VERSION.
NORMALIZER_VERSION_HEX_CHARS = 16
NORMALIZER_VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:NORMALIZER_VERSION_HEX_CHARS]

# Hex digits kept in a per-message hash: enough to make an accidental prefix
# collision across a week of logs negligible, short enough to keep a log line
# with a few hundred messages small.
MESSAGE_HASH_HEX_CHARS = 16
# Replay keys a request a second way, each assistant message as a slot any
# recorded answer to that same context fills (answer_slots). A slot keeps the
# answer's tool calls, by name and arguments, and blanks its words.
ASSISTANT_ROLE = "assistant"
ROLE_FIELD = "role"
# Tools whose arguments a slot blanks too; the name always stays. A tool is here
# only when its source shows that calling it changes nothing, with any
# arguments: then a replay that called it differently and got the same result
# (the result stays in the key) left the world and what the model saw as the
# recording did. Hermes' runtime auto-heartbeat ticks on any tool call, so it
# does not tell one tool from another and does not count against a tool here.
READ_ONLY_TOOLS = (
    # Reads a card. hermes-agent v2026.9.14 tools/kanban_tools.py `_handle_show`
    # resolves the id (`_require_task_id`; no id means the worker's own card) and
    # returns get_task, parent_ids, child_ids, list_comments, list_events,
    # list_runs and build_worker_context from hermes_cli/kanban_db.py, each a
    # SELECT; no claim, heartbeat or write, and no image patch wraps it. The
    # lane trial's only slot fork was kanban_show() against
    # kanban_show(task_id=<own card>).
    "kanban_show",
)
ANSWER_SLOT = "recorded-answer"
CONTENT_FIELD = "content"
FUNCTION_FIELD = "function"
NAME_FIELD = "name"
ARGUMENTS_FIELD = "arguments"

# Request fields that change how the answer is delivered or who asked, never
# what the model sees. Everything else is in the key.
KEY_DROP_FIELDS = ("stream", "user", "metadata")
MESSAGES_FIELD = "messages"

OPEN, CLOSE = "⟦", "⟧"
# A placeholder in a saved answer, for restoring it with the current request's values.
PLACEHOLDER_RE = re.compile(re.escape(OPEN) + r"[^" + re.escape(CLOSE) + r"]+" + re.escape(CLOSE))

# Opaque fields. LiteLLM embeds Gemini's thought signature in tool-call ids
# (`call_…__thought__<base64>`), so no rule ever edits inside one: the whole
# value becomes one ⟦OPAQUE_n⟧, numbered by first appearance so a tool result's
# `tool_call_id` still names the same call as the assistant's `id`. The
# forwarded request is never modified; this is the key only.
OPAQUE_KEY_RE = re.compile(r"signature|provider_specific_fields", re.I)
TOOL_CALL_ID_KEY = "tool_call_id"
OPAQUE_ALWAYS_KEYS = (TOOL_CALL_ID_KEY,)
# `id` is opaque only as the `id` of an item in a `tool_calls` list, whatever
# the provider's prefix (`call_…` from Gemini through LiteLLM, `toolu_…` from
# Claude). Any other string `id` -- a kanban card, a cluster, a resource --
# goes through the normal rules, so a meaningful value is never hidden behind
# a positional placeholder. A numeric `id` is a row id (below).
ID_KEY = "id"
TOOL_CALLS_KEY = "tool_calls"
OPAQUE_CLASS = "OPAQUE"

# Keys whose numeric value is a per-run counter or row id. `comment_id` is the
# row id `kanban_comment` returns: upstream's `add_comment` returns the
# comment's `lastrowid` (deploy/docker/patches/kanban_comment_status.py), one
# counter for the whole install's board, so it counts every comment earlier
# runs left (the Nov 10 lane trial recorded 41 and replayed 43, 44, 45).
# `build-id` is the label the bench fixtures put on what they plant (a
# namespace, the monitoring fixture's alert policy): the Prow build id. The
# text form (`build-id: "<n>"`) already keys through KEYED_NUMBER_TEXT_RE's `id`.
KEYED_NUMBER_KEYS = ("pid", "PID", "run_id", "id", "comment_id", "resourceVersion", "generation",
                     "observedGeneration", "build-id")
# Any key ending in this is a run id too (`current_run_id`, `parent_run_id`).
RUN_ID_SUFFIX = "_run_id"
# Kanban card history: heartbeat entries are liveness pings on a timer, so how
# many a card has depends on timing alone. They are left out of the key (the
# forwarded request is unchanged); every other event stays.
EVENTS_KEY = "events"
EVENT_KIND_KEY = "kind"
HEARTBEAT_KIND = "heartbeat"
# `queued` is the dispatcher noting that the card waited for a free worker
# ("Queued: the system is busy", with how many were running): whether a card
# has one depends on what else was running at that moment. Dropped like a
# heartbeat. A dropped event's values that cannot be put back in an answer (an
# epoch `created_at`, a date) still count against one (Normalizer.dropped_guards).
QUEUED_KIND = "queued"
DROPPED_EVENT_KINDS = (HEARTBEAT_KIND, QUEUED_KIND)
EVENT_PAYLOAD_KEY = "payload"
# A dropped event's payload counts (`running`, `limit`, `ahead`) are plain
# numbers no placeholder can restore. An answer repeating one counts as
# repeating a swapped number when it repeats it next to its key, or anywhere in
# an answer that talks about the queue: no answer quotes the queue without one
# of these words, and refusing every answer holding a small number would refuse
# about one answer in five that follows a queued card (Nov 7 shadow data).
QUEUE_WORDS_RE = re.compile(r"\bqueue[ds]?\b|\bqueu(?:e)?ing\b|\bahead\b|\bbehind\b|system is busy|frees up", re.I)
# gcloud writes warnings to stderr, and the shell tool merges stderr into the
# output in whatever order the two streams arrive: the same command's warning
# came before its JSON in one run and after it in the next. Only that shape is
# rewritten (warnings_last): one JSON document, with blocks of warnings before
# or after it, each a `WARNING: ` line and the indented lines that continue it.
STDERR_WARNING_PREFIX = "WARNING: "
LINE_BREAK = "\n"
# A line that opens a JSON document, and an indented line continuing a warning.
JSON_LINE_RE = re.compile(r"^[{\[]", re.M)
CONTINUATION_PREFIXES = (" ", "\t")
# gcloud's stderr progress line for get-server-config, which lands between or
# after the JSON documents of a chained command run to run. Moved after them
# (progress_lines_last) only when the rest is JSON documents and blank lines;
# the location it names stays in the key.
GCLOUD_PROGRESS_LINE_RE = re.compile(r"^Fetching server config for [a-z0-9-]+$")
# Hermes' skill_view result lists a skill's files per support directory as
# glob/rglob returns them, in directory order, which differs from pod to pod:
# `linked_files` (tools/skills_tool.py `_skill_linked_files`) and, when the
# asked-for file is missing, `available_files` (tools/skills_tool_plugin.py
# `_available_skill_files`). Each group's list is sorted for the key
# (sorted_skill_listings); nothing else in the result is reordered. Read only
# in a tool message answering a skill_view call, found by its tool_call_id.
TOOL_ROLE = "tool"
SKILL_VIEW_TOOL = "skill_view"
SKILL_LISTING_KEYS = ("linked_files", "available_files")
# Hermes' search_files(target="files") lists paths in ripgrep's parallel-walk
# order by default (order="discovery", tools/file_operations_search.py
# `_search_files_rg`), which differs from install to install for the same files.
# Its `files` are sorted for the key (sorted_file_search) only for a call left in
# that order, and only when the result is just `total_count` and every one of
# those `files`: a truncated or paged result is a walk-order subset, and
# order="modified" is newest-first, which means something.
SEARCH_FILES_TOOL = "search_files"
SEARCH_TARGET_ARG = "target"
# Hermes' _handle_search_files maps the alias "find" to "files" (tools/file_tools.py).
SEARCH_TARGETS_FILES = ("files", "find")
SEARCH_ORDER_ARG = "order"
SEARCH_DISCOVERY_ORDER = "discovery"
SEARCH_FILES_KEY = "files"
SEARCH_TOTAL_KEY = "total_count"
NUMBER_CLASS = "NUM"
# A swapped number with at least this many digits counts as repeated wherever an
# answer has it as a whole token (`kill 4821`). A shorter one counts only next
# to its key (`generation: 1`, `run_id=190`, `pid 42`): a bare `1` in an answer
# (`2>&1`, "revision 1") is almost never the swapped value, and treating it as
# one marked about one answer in seven unstorable in the dev-install dry run.
MIN_STANDALONE_REPEAT_DIGITS = 4
SHORT_NUMBER_KEYS = r"(?:resourceVersion|observedGeneration|generation|run_id|run|comment_id|pid|PID|id)"
# A comment id also counts next to the bare word, as "posted comment 41" names
# it; only a value swapped from `comment_id` does, so "comment: 2 pods" next
# to a swapped `generation: 2` stays storable.
COMMENT_ID_KEY = "comment_id"
COMMENT_WORD = "comment"
SHORT_NUMBER_KEY_GAP = r"(?:\s+(?:is|was|now|of)\s+|\W{0,4})"
DIGITS_RE = re.compile(r"^\d+$")
KEYED_NUMBER_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(resourceVersion|observedGeneration|generation|[A-Za-z0-9]*_?run_id|pid|PID|id)"
    r"(\\?[\"']?\s*[:=]\s*\\?[\"']?)(\d+)\b"
)
COMMENT_ID_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(" + COMMENT_ID_KEY + r")"
    r"(\\?[\"']?\s*[:=]\s*\\?[\"']?)(\d+)\b"
)
# `pid 4821`, as a process listing or a sentence names one.
PID_PROSE_RE = re.compile(r"(?<![A-Za-z0-9_])(pid|PID)(\s+)(\d+)\b")

# Ages: kubectl's human durations (`45s`, `5m`, `3h15m`, `2d3h`, `2y`).
AGE_SHAPE = r"\d+[smhdy](?:\d+[smhd])?"
AGE_FULL_RE = re.compile(r"^" + AGE_SHAPE + r"$")
AGE_TOKEN_RE = re.compile(r"(?<![\w.])" + AGE_SHAPE + r"(?![\w.])")
# A table cell under an age column is read only when it starts with an age; a
# line below the header that is not a row (JSON printed after the table) would
# otherwise have an age cut out of whatever sits at that column, a uid's `83d`.
AGE_CELL_RE = re.compile(r"^\s*" + AGE_SHAPE + r"(?![\w.])")
AGE_CLASS = "AGE"
# An age is only an age in one of these contexts; `120m` CPU never is.
AGE_KEYS = ("age", "lastSeen", "last_seen")
AGE_FIELD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(age|Age|AGE|lastSeen|last_seen)(\\?[\"']?\s*[:=]\s*\\?[\"']?)(" + AGE_SHAPE + r")(?![\w.])"
)
AGE_AGO_RE = re.compile(r"(?<![\w.])(" + AGE_SHAPE + r")(?=\s+ago\b)")
AGE_WORDS_AGO_RE = re.compile(
    r"(?<![\w.])(\d+)(\s+)(seconds?|minutes?|hours?|days?|weeks?|months?|years?)(?=\s+ago\b)"
)
AGE_WORD_UNITS = {"second": "s", "minute": "m", "hour": "h", "day": "d", "week": "w", "month": "mo", "year": "y"}
# An age in words (`2 hours ago`) keys by its step and by the unit word it is
# written in, `⟦AGEmWh_1⟧`: a tool writes `52 minutes` and `2 hours` in different
# words for a reason (relative-time libraries pick the unit from the length), so
# two word ages in different units stay apart even inside one step. The mark is
# upper case, which no step name (AGE_BUCKET_EDGES) is.
AGE_WORD_CLASS_MARK = "W"
# One number and its unit letter in an age (`4m50s` is two).
AGE_PART_RE = re.compile(r"(\d+)([smhdy])")
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400
DAYS_PER_WEEK = 7
# Also the timestamp buckets' month and year (TIME_BUCKETS). kubectl counts a
# year as 365 days; a month, which only a sentence names, is 30.
DAYS_PER_MONTH_BUCKET = 30
DAYS_PER_YEAR_BUCKET = 365
AGE_UNIT_SECONDS = {
    "s": 1, "m": SECONDS_PER_MINUTE, "h": SECONDS_PER_HOUR, "d": SECONDS_PER_DAY,
    "w": DAYS_PER_WEEK * SECONDS_PER_DAY, "mo": DAYS_PER_MONTH_BUCKET * SECONDS_PER_DAY,
    "y": DAYS_PER_YEAR_BUCKET * SECONDS_PER_DAY,
}
# The kubelet's CrashLoopBackOff delay doubles up to a cap of 5 minutes (its
# MaxContainerBackOff, 300 s by default), so a container still
# crash-looping shows a last BackOff under 5m ago, and one seen 5m or more ago
# has stopped.
KUBELET_MAX_BACKOFF_SECONDS = 5 * SECONDS_PER_MINUTE
# An age keys as the step of kubectl's own formatting its length falls in
# (k8s.io/apimachinery pkg/util/duration HumanDuration), named for the units
# kubectl writes in that step: under 2m `45s`, under 10m `4m50s`, under 3h `52m`,
# under 8h `3h15m`, under 2d `20h`, under 8d `2d3h`, under 2y `40d`, under 8y
# `2y10d`, then `9y`. The `4m50s` step is split once more at the kubelet's backoff
# cap (`ms5` from 5m). The number is never keyed, but crossing an edge is: a last
# BackOff 3m ago and one 7m ago, or a pod Pending 4m and one Pending 78m, key
# apart, while 5m and 5m30s, or 52m and 78m, key alike. Every other edge is where
# HumanDuration changes format, so the bucket reads the same from `5m` as from
# `5m0s`, and a compact age another tool writes (`2h`) lands where kubectl's
# `120m` would. An age in words also keys its unit word (AGE_WORD_CLASS_MARK).
AGE_BUCKET_EDGES = (
    (2 * SECONDS_PER_MINUTE, "s"),
    (KUBELET_MAX_BACKOFF_SECONDS, "ms"),
    (10 * SECONDS_PER_MINUTE, "ms5"),
    (3 * SECONDS_PER_HOUR, "m"),
    (8 * SECONDS_PER_HOUR, "hm"),
    (48 * SECONDS_PER_HOUR, "h"),
    (8 * SECONDS_PER_DAY, "dh"),
    (2 * AGE_UNIT_SECONDS["y"], "d"),
    (8 * AGE_UNIT_SECONDS["y"], "yd"),
)
AGE_BUCKET_LAST = "y"
# A card view's prior-attempt heading (Hermes kanban_db `_ctx_prior_attempts`):
# `### Attempt 2 — completed (<profile>, 2026-12-03 07:38, just now)`. The age
# after the start time is a reading of the clock when the card was polled
# (`just now` under a minute, then `5m`/`3h`/`2d ago`), and the start time's
# bucket already says how long ago in equal or coarser steps, so the age becomes one
# unnumbered token: a card polled 50 s or 70 s after the attempt keys alike.
# Only on that heading line, with real or JSON-escaped line breaks.
ATTEMPT_HEADING_AGE_RE = re.compile(
    # `\x00` is CELL_START_MARK: a heading never reads across two table cells.
    r"((?:^|(?<=\\n))### Attempt \d+ (?:—|\\u2014) (?:(?!\\n)[^\n\x00])*?, \d{4}-\d{2}-\d{2} \d{2}:\d{2}, )"
    r"(just now|(\d+[mhd]) ago)(\))(?=$|\n|\\n|\\?\")",
    re.MULTILINE,
)
ATTEMPT_AGE_PLACEHOLDER = f"{OPEN}ATTEMPTAGE{CLOSE}"
# Table columns that hold an age: kubectl's `AGE` and `LAST SEEN`, and the
# `Age` column of `kubectl describe`'s Events table.
AGE_COLUMN_NAMES = ("AGE", "LAST SEEN", "Age")
# A header cell is separated from the next by two or more spaces (kubectl's
# tabwriter pads with at least three), so `LAST SEEN` is one cell.
HEADER_CELL_RE = re.compile(r"\S+(?: \S+)*")
UPPER_HEADER_RE = re.compile(r"^[ A-Z0-9()_/.%-]+$")
DESCRIBE_EVENTS_HEADER_RE = re.compile(r"^\s*Type\s+Reason\s+Age\s+From\s+Message\s*$")
DASH_RULE_RE = re.compile(r"^[\s-]+$")
# kubectl pads each column to its longest raw cell, so a renamed IP or pod
# name one character longer shifts every later column. realign_tables
# re-pads such a table to its normalized cells: cells at least
# TABLE_MIN_GAP spaces apart, rewritten TABLE_COLUMN_GAP apart (kubectl's
# tabwriter padding), only when every row has a non-blank cell at each
# header column start.
TABLE_MIN_COLUMNS = 2
TABLE_MIN_GAP = 2
TABLE_COLUMN_GAP = 3
TABLE_CELL_GAP_RE = re.compile(r" {%d,}" % TABLE_MIN_GAP)
# Every header cell names a column; a cell with no letter (`5`, `1/1`) is data.
HEADER_NAME_RE = re.compile(r"[A-Za-z]")
# Starts a re-padded table's header line in the key, so a table left as
# written never keys like one re-padded. Empty brackets: PLACEHOLDER_RE needs
# a character between them, so restore and the placeholder checks never see it.
TABLE_MARKER_BRACKETS = OPEN + CLOSE
TABLE_MARKER = TABLE_MARKER_BRACKETS + " "
# Put in place of the first space of each gap before a row's cell (same
# length, so age_columns still reads positions) while the rules run, and split
# on after: no rule matches it, so none reads across two cells, and each row
# splits back into its own cells whatever a rule does inside one.
CELL_START_MARK = "\x00"
# Whitespace other than a space: a line holding any is never part of a table
# (a cell of `\r` alone would read as a cell, then strip away).
NON_SPACE_WHITESPACE_RE = re.compile(r"[^\S ]")

# Timestamps become how far they are from the request time, unnumbered:
# whether a certificate expired is what matters, not which second it did.
TIME_CLASS = "TIME"
# The literal text of each bucketed timestamp outside assistant messages is
# also kept, in order, but only for answers: the key keeps the bucket. An
# answer quoting one stores `⟦TIMEVAL_<positions>⟧`, every position its text
# held, and is served with this run's text there, provided the run has the
# same text at all of them (Mapping.restore). Keys that match have the same
# buckets at the same positions, so a position names the same field in both.
TIME_LITERAL_CLASS = "TIMEVAL"
TIME_POSITION_SEPARATOR = "."
TIME_BUCKETS = (
    (SECONDS_PER_DAY, "hours"),
    (SECONDS_PER_DAY * DAYS_PER_MONTH_BUCKET, "days"),
    (SECONDS_PER_DAY * DAYS_PER_YEAR_BUCKET, "months"),
)
TIME_BUCKET_BEYOND = "years"
TIME_WITHIN_HOUR = "within_hour"
TIME_PAST_PREFIX = "past_"
TIME_FUTURE_PREFIX = "future_"
UTC_ZONE = "Z"
ZONE_HOUR_DIGITS = 2
ZONE_NEGATIVE = "-"
ISO_TS_RE = re.compile(
    r"(?<![\w.])(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?(?![\w:])"
)
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTH_ALT = "|".join(MONTHS)
DAY_ALT = "Mon|Tue|Wed|Thu|Fri|Sat|Sun"
# `Mon, 02 Nov 2026 04:13:22 +0000` (kubectl describe, HTTP dates).
RFC1123_RE = re.compile(
    r"\b(?:" + DAY_ALT + r"), \d{1,2} (?:" + MONTH_ALT + r") \d{4} \d{2}:\d{2}:\d{2} (?:GMT|UTC|[+-]\d{4})"
)
# `Nov  2 04:13:22 2027 GMT` (openssl x509 -dates).
OPENSSL_TS_RE = re.compile(r"\b(" + MONTH_ALT + r") {1,2}(\d{1,2}) (\d{2}):(\d{2}):(\d{2}) (\d{4})(?: GMT)?\b")
# `Nov  2 04:13` and `Nov  2  2025` (ls -l).
LS_DATE_RE = re.compile(r"\b(" + MONTH_ALT + r") {1,2}(\d{1,2}) {1,2}(?:(\d{2}):(\d{2})|(\d{4}))\b")
# The `..` entry of `ls -la` shows the parent directory's mtime, which tracks
# how long the install has been up, not anything a case asks about: its time
# keys as one fixed token (Normalizer.ls_time), still noted for answers. The
# line before the date (mode, links, owner, group, size, `-h`'s too) and the name after it
# must be a directory's `..` entry exactly; `.` and every other entry bucket.
LS_PARENT_ENTRY_HEAD_RE = re.compile(r"^d[rwxsStT-]{9}[.+@]?\s+\d+\s+\S+\s+\S+\s+\d+(?:[.,]\d+)?[KMGTP]?\s+$")
LS_PARENT_ENTRY_TAIL = " .."
TIME_LS_PARENT = f"{OPEN}{TIME_CLASS}_ls_parent{CLOSE}"
# `Thursday, November 05, 2026 (UTC, UTC+00:00)`: the date Hermes writes into
# the system prompt as "Conversation started". It has no time of day, so it
# becomes how many calendar days it is from the request's own day (in the
# offset after it, when one is given, else UTC): a nightly recorded on
# Wednesday and a presubmit on Thursday both read `today`. The weekday name is
# dropped with it; the parenthesised zone (Hermes writes zone names, then
# `UTC±HH:MM`) stays as written. A date-only ISO value and an `ls -l` date
# with a year are day-counted the same way. Any of them with a time of day
# beside it (TimeIndex.near, Normalizer.timed) is left alone: day counting would
# lose its time.
LONG_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December")
LONG_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
LONG_DATE_RE = re.compile(
    r"\b(?:(?:" + "|".join(LONG_DAYS) + r"),\s+)?(" + "|".join(LONG_MONTHS) + r")\s+(\d{1,2}),\s+(\d{4})\b"
    r"(?=\s*\((?:[\w/+-]+,\s*)*UTC([+-])(\d{2}):(\d{2})\))?"
)
DATE_TODAY = "today"
# A time of day (`10:42`, `10:42:01`, `10 PM`, `10pm`, `10h42`) beside a date
# keeps the date as written, since day counting would drop what the time says:
# leaving a date as written only costs a match, while day-counting one with a
# time gives two moments a day apart one key. A time already inside a
# timestamp a rule bucketed is not read: Normalizer.bucket_times replaces those
# before any date is day-counted, and the bucket keeps their hour. A time in a
# timestamp no rule buckets (`2026-02-30 10:42`) still counts. Not a time of
# day: digits with a word character or `:` right before them (`110:42`, the
# `42:01` of `10:42:01`), Hermes's `UTC+00:00` offset, or a colon form running
# into more digits (`80:8080`). An escaped `\n`, `\r` or `\t` before one is a
# boundary, not the word character `n`: `...\n10:42:01` in unparsed JSON has a
# time. A `-` before one does not stop it either: `2026-11-05-10:42` has a
# time. Dotted and compact shapes (`10.42.01`, `1042Z`) are not read: they
# collide with versions (`v1.31.2`).
TIME_OF_DAY_RE = re.compile(
    r"(?:(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![\w:]))(?<!UTC[+-])"
    r"\d{1,2}(?::\d{2}(?::\d{2})?(?!\d)|\s?[AaPp]\.?[Mm]\b|h\d{2}\b)"
)
# How far, across line breaks, a time of day reaches a date that is not on its
# line (TimeIndex.near); a time anywhere on the date's own line always does.
TIME_NEAR_DATE_CHARS = 30
# Line breaks, real and JSON-escaped (a tool result can carry `\n` as text).
LINE_BREAK_RE = re.compile(r"\n|\\n")
# The shapes an answer may name a date in, read case-insensitively and
# compared as dates (Mapping.answer_repeats_date), so a new spelling is a new
# shape here, not a missed string. A letter or digit touching a shape stops
# it, so `notes_2026-11-04.md` is read and `2026-11-04T10:00:00Z` (a
# timestamp, with its time) is not.
SHORT_MONTHS = tuple(m[:3] for m in LONG_MONTHS)
SEPT_SPELLING = "sept"
ANSWER_MONTH = r"(" + "|".join(sorted(LONG_MONTHS + SHORT_MONTHS + (SEPT_SPELLING,), key=len, reverse=True)) + r")"
ANSWER_BOUND_BEFORE = r"(?<![A-Za-z0-9])"
ANSWER_BOUND_AFTER = r"(?![A-Za-z0-9])"
ANSWER_GAP = r"[\s._-]*"
ANSWER_ORDINAL = r"(?:st|nd|rd|th)?"
ANSWER_YEAR = r"(?:,?" + ANSWER_GAP + r"(\d{4}))?"
# 2026-11-04, 2026/11/04, 2026.11.04, 2026_11_04, 20261104.
ANSWER_ISO_RE = re.compile(ANSWER_BOUND_BEFORE + r"(\d{4})([-/._]?)(\d{2})\2(\d{2})" + ANSWER_BOUND_AFTER)
# 11/04/2026, 11-04-2026, 04.11.2026: read both ways round.
ANSWER_NUMERIC_RE = re.compile(ANSWER_BOUND_BEFORE + r"(\d{1,2})([/.-])(\d{1,2})\2(\d{4})" + ANSWER_BOUND_AFTER)
# November 4, Nov. 04 2026, nov-04, November 4th.
ANSWER_MONTH_FIRST_RE = re.compile(
    ANSWER_BOUND_BEFORE + ANSWER_MONTH + r"\.?" + ANSWER_GAP + r"(\d{1,2})" + ANSWER_ORDINAL + ANSWER_YEAR
    + ANSWER_BOUND_AFTER, re.I)
# 4 November 2026, 4th of Nov.
ANSWER_DAY_FIRST_RE = re.compile(
    ANSWER_BOUND_BEFORE + r"(\d{1,2})" + ANSWER_ORDINAL + ANSWER_GAP + r"(?:of\s+)?" + ANSWER_MONTH + r"\.?"
    + ANSWER_YEAR + ANSWER_BOUND_AFTER, re.I)
ANSWER_WEEKDAY_RE = re.compile(ANSWER_BOUND_BEFORE + r"(" + "|".join(LONG_DAYS) + r")" + ANSWER_BOUND_AFTER, re.I)
# Fewer whole days from the request's day than this is "day" (one day either way).
DAYS_IN_DAY_BUCKET = 2
# Whole days from the request's day -> bucket: under each limit, with the
# same month and year edges as TIME_BUCKETS, plus "day" for exactly one.
DAY_BUCKETS = (
    (DAYS_IN_DAY_BUCKET, "day"),
    (DAYS_PER_MONTH_BUCKET, "days"),
    (DAYS_PER_YEAR_BUCKET, "months"),
)
# Epoch seconds 2020-2033, and the same in milliseconds, bucketed only under a
# key that names a time: a free-text 10-digit number (`memory: 1717986918
# bytes`) stays literal.
EPOCH_FULL_RE = re.compile(r"^(1[6-9]\d{8})(\d{3})?(?:\.\d+)?$")
TIME_KEY_PATTERN = (
    r"(?:[A-Za-z0-9_]*_at|[A-Za-z0-9]*[a-z](?:At|Time|Timestamp|Date)|time|timestamp|ts|date"
    r"|expires|expiry|expiration|deadline"
    r"|[A-Za-z0-9_]*_(?:time|timestamp|ts|date))"
)
TIME_KEY_RE = re.compile(r"^" + TIME_KEY_PATTERN + r"$")
KEYED_EPOCH_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(" + TIME_KEY_PATTERN + r")(\\?[\"']?\s*[:=]\s*\\?[\"']?)(1[6-9]\d{8}(?:\d{3})?(?:\.\d+)?)(?![\w.])"
)
MILLIS_PER_SECOND = 1000

# IPv4 addresses, kept literal whenever the request names a CIDR range.
IP_CLASS = "IP"
IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]|/\d)")
CIDR_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}(?!\d)")
IPV4_OCTET_MAX = 255
# Special-purpose IPv4 addresses (RFC 6890) stay literal even without a CIDR:
# each means one thing on every host and in every run (loopback, "any address",
# link-local such as the metadata server 169.254.169.254, limited broadcast), so a
# placeholder only hides which one the text names (`127.0.0.1` against `0.0.0.0`).
SPECIAL_IPV4_NETWORKS = tuple(ipaddress.IPv4Network(net) for net in (
    "127.0.0.0/8",
    "0.0.0.0/32",
    "169.254.0.0/16",
    "255.255.255.255/32",
))

# Kubernetes' random-suffix alphabet (k8s.io/apimachinery rand.SafeEncodeString).
K8S_SAFE = "bcdfghjklmnpqrstvwxz2456789"
# Kubelet event and status text names a pod `<pod>_<namespace>(<uid>)`, as in
# `pod=web-7d4b9c8f6d-x2k9p_shop(…)`: the POD class's right edge there.
POD_KUBELET_NS_AFTER = r"(?=_[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\()"
# A ReplicaSet's pod is `<workload>-<template hash>-<5 random>`, its ReplicaSet
# `<workload>-<template hash>`, and the pod carries `pod-template-hash=<hash>`.
# The hash and the 5 random characters get placeholders of their own
# (TEMPLATE_HASH_CLASS, POD). Once a pod name or label has bound a hash, the
# same placeholder replaces it wherever a later string, or the whole of the
# same string (text before the pod too), holds it as a whole token, as a
# ReplicaSet's name does (template_hash_refs). So pods of one rollout key alike
# across runs. A hash the key already kept literal (a ReplicaSet named in an
# earlier message or JSON value than any pod of it: in text, a JSON key, an
# escaped or a shortened name)
# stays literal for the whole request (Mapping.hash_kept_literal): bound
# later, the earlier literal would no longer say whether the pods are that
# ReplicaSet's. Binding follows walk order only, so a message's key never
# depends on the messages after it. Not covered: after a pod has bound the
# hash, or earlier in the pod's own string, a ReplicaSet named as a JSON object
# key, escaped (`web\u002d<hash>`), shortened (`web-<hash start>…`) or joined
# by `_` (`web-<hash>_shop`) stays literal beside the pod's placeholder, as the
# whole ReplicaSet name did before the hash had its own class. Two more stay
# as before: an all-digit hash (JOB_POD_RE) is one POD value with its suffix,
# untied to its label and controller; and a pod's `generateName: <workload>-
# <hash>-` is no whole token, so it keeps the hash literal beside the pod's
# placeholder, or, as a parsed JSON value read first, keeps the pod's hash
# literal (lost hits across builds, never a wrong answer).
TEMPLATE_HASH_CLASS = "PODHASH"
POD_CLASS = "POD"
POD_NAME_START = r"\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?-"
TEMPLATE_HASH = r"[" + K8S_SAFE + r"]{6,10}"
POD_SUFFIX = r"[" + K8S_SAFE + r"]{5}"
POD_NAME_END = r"(?:\b|" + POD_KUBELET_NS_AFTER + r")"
# A Job's pod, `<cronjob>-<scheduled minute>-<5 random>`, has digits where a
# ReplicaSet's has its hash. The two stay one POD value, as before the hash had
# its own class: the minute is no hash, and bound alone it would be swapped
# wherever the same number stood as a token (`wrote 29945678 bytes`). A
# ReplicaSet whose hash happens to be all digits takes this path too.
K8S_SAFE_DIGITS = "".join(c for c in K8S_SAFE if c.isdigit())
JOB_POD_RE = re.compile(POD_NAME_START + r"([" + K8S_SAFE_DIGITS + r"]{6,10}-" + POD_SUFFIX + r")" + POD_NAME_END)
TEMPLATE_HASH_RE = re.compile(POD_NAME_START + r"(" + TEMPLATE_HASH + r")(?=-" + POD_SUFFIX + POD_NAME_END + r")")
# The 5 characters after a hash or its placeholder (group 1), as group 2. The
# pair is what names one pod: an answer's suffix is swapped only where the
# request held it after the same hash (Mapping.pod_pairs), so `web-<other
# hash>-<bound suffix>` stays literal and is refused, as when the two were
# one value.
POD_RE = re.compile(POD_NAME_START + r"(" + TEMPLATE_HASH + r"|" + re.escape(OPEN) + TEMPLATE_HASH_CLASS
                    + r"_\d+" + re.escape(CLOSE) + r")-(" + POD_SUFFIX + r")" + POD_NAME_END)
# The label's key in a parsed JSON object, whose value is the bare hash.
TEMPLATE_HASH_LABEL_KEY = "pod-template-hash"
TEMPLATE_HASH_FULL_RE = re.compile(TEMPLATE_HASH)
# A run of the hash alphabet in walked text, whatever borders it: what
# Mapping.literal_hash_runs collects. As long as a hash's shortest, so a name
# shortened to its first characters (`web-7d4b9c8…`) still counts.
HASH_ALPHABET_RUN_MIN = 6
HASH_ALPHABET_RUN_RE = re.compile(r"[" + K8S_SAFE + r"]{" + str(HASH_ALPHABET_RUN_MIN) + r",}")
# The label as `--show-labels` (`=`), YAML (`: `) or JSON (`": "`, its quotes
# maybe backslash-escaped) writes it.
TEMPLATE_HASH_LABEL_RE = re.compile(
    r"\bpod-template-hash(?:=|\\*\"?\s*:\s*\\*\"?)(" + TEMPLATE_HASH + r")(?![A-Za-z0-9_-])")

# The eval pool's GCP projects (docs/ci-pool-projects.md): `kube-agents-evals`,
# then `kube-agents-evals-2` up. Every Prow build leases its own, and the name
# is in the Cluster Agent's profile (`cluster-kube-agents-evals-31-seeded-a-…`),
# the front door's specialist list, the GitOps repository
# (`gke-agentic/kube-agents-evals-31-infra`) and tool results, so it is an
# identifier. A numbered name is one wherever no letter or digit comes before
# it and none follows its number (`xkube-agents-evals-31` stays). The bare name is also the start of names that belong to
# no project and are the same in every run (`kube-agents-evals-large-gitops`),
# so it counts only on its own or before a
# part that pool projects add to their own names. A percent-escape before it is
# a boundary too (`project_id%3D%22kube-agents-evals-22%22` in a console URL).
EVAL_POOL_PROJECT = "kube-agents-evals"
EVAL_POOL_NAME_PARTS = ("infra", "seeded", "platform", "us")
PERCENT_ESCAPE_BEFORE = r"(?<=%[0-9A-Fa-f]{2})"
EVAL_POOL_PROJECT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|" + PERCENT_ESCAPE_BEFORE + r")" + re.escape(EVAL_POOL_PROJECT)
    + r"(?:-\d+(?![A-Za-z0-9])|(?![A-Za-z0-9-])|(?=-(?:" + "|".join(EVAL_POOL_NAME_PARTS) + r")(?![A-Za-z0-9])))"
)
EVAL_POOL_CLASS = "EVALPROJECT"
# The pool's token-minter GitHub App, the identity the agent writes as
# (`kube-agents-evals-token-minter[bot]`). The pool's repositories can be spread
# over copies of the App (hack/eval/minter-apps.txt): the first keeps the bare
# name, the others add their number (`kube-agents-evals-token-minter-2`), and
# which one a run writes as follows from the project it leased, so the name,
# with or without the number, is an identifier.
EVAL_MINTER_APP = "kube-agents-evals-token-minter"
EVAL_MINTER_APP_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])|" + PERCENT_ESCAPE_BEFORE + r")" + re.escape(EVAL_MINTER_APP) + r"(?:-\d+)?(?![A-Za-z0-9-])"
)
EVAL_MINTER_APP_CLASS = "EVALMINTER"
# A repository's commit as `owner/repo@<sha>` (`gke-agentic/kube-agents-evals-31-infra@c99b1ab`): each
# pool project's repository has its own history. The owner and repository may
# already be placeholders when the pattern runs over a normalized answer.
COMMIT_CLASS = "COMMIT"
COMMIT_MIN_HEX = 7
COMMIT_MAX_HEX = 40
COMMIT_HEX = r"([0-9a-f]{" + str(COMMIT_MIN_HEX) + "," + str(COMMIT_MAX_HEX) + r"})(?![0-9A-Za-z])"
COMMIT_RE = re.compile(r"[\w.⟦⟧-]+/[\w.⟦⟧-]+@" + COMMIT_HEX)
# The same commits in a forge URL: `…/blob/<sha>/README.md`, `…/tree/<sha>`, `…/commit/<sha>`.
COMMIT_URL_RE = re.compile(r"/(?:blob|tree|commit|commits)/" + COMMIT_HEX)
# A full commit under a JSON `sha` key: runbook_lookup.py's `searched_repos[].sha`
# and `matches[].sha` are the head of the install's own GitOps repository, so
# they differ between otherwise identical runs. Only a whole 40-hex value under
# that key, so a short or non-hex `sha` stays; the same value gets the same
# placeholder, so two shas the agent compares stay equal or distinct. The quotes
# may be backslash-escaped (a JSON document inside a terminal result's string).
# A commit's placeholder keys on the exact value, under this key or any other
# commit shape, so it would lose that a shorter run of hex the request holds
# (SPENT_REVISION_RE's 12 hex, `repo@<7 hex>` beside a `/commit/<12 hex>` URL)
# abbreviates it: "the branch is still at the spent revision" and "the branch
# moved" would key alike. A commit of any length that another run of hex in the
# request starts, or that starts one, therefore stays literal
# (shas_with_related_hex): a miss, never a wrong answer. Decided over the whole
# raw request, like the CIDR decision, so a later message can change how an
# earlier one keys, and text the key drops or blanks (a recent-work digest, an
# answer's words in answer_slots) still counts.
# The version-control verbs print the same commits under `revision`: `clone`'s
# head of the install's GitOps repository, `publish`'s new commit,
# `remote-branch view`'s branch tip (which a spent revision's 12 hex abbreviates
# when the branch has not moved, so the guard above covers it). Every
# `revision` in agents/ scripts is a commit or a git object id. Helm and
# Deployment revisions are numbers; Argo CD's sync revision is a GitOps commit
# and binding it is intended.
SHA_KEYS = ("sha", "revision")
FULL_SHA_HEX = 40
FULL_SHA_RE = re.compile(r"[0-9a-f]{" + str(FULL_SHA_HEX) + r"}")
SHA_FIELD_RE = re.compile(r'(?<!\w)\\*"(?:' + "|".join(SHA_KEYS) + r')\\*"\s*:\s*\\*"([0-9a-f]{' + str(FULL_SHA_HEX) + r'})\\*"')
# Runs of hex shas_with_related_hex compares: bounded by hex only, so a run
# after an escape (`\n<12 hex>` in a JSON-encoded string) still counts.
RELATED_HEX_RUN_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{" + str(COMMIT_MIN_HEX) + r",}(?![0-9a-f])")
# A JSON escape at any nesting depth. One ending in hex (`\u2014`, `\f`, `\b`)
# glued to a short id would extend the run and hide the id, and one ending in
# another letter (`\n`) fails HEX_RUN_RE's lookbehind, so shas_with_related_hex
# and hex_runs also read the text with each escape blanked.
JSON_ESCAPE_RE = re.compile(r"\\+(?:u[0-9a-fA-F]{4}|[bfnrt])")
# A run of hex an answer may hold a bound commit as, anywhere, or abbreviate one to
# (Mapping.apply_to_answer, hex_runs).
HEX_RUN_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{" + str(COMMIT_MIN_HEX) + r",}(?![0-9A-Za-z])")
# A run of hex with a letter in it: one with digits only is a number, not a commit.
HEX_LETTER_RE = re.compile(r"[a-f]")
# submit_suggestion's `prepare` says which closed or merged proposal last used
# the branch name (agents/platform/skills/submit-suggestion/scripts/
# submit_suggestion.py `clear_spent_branch`): "'<branch>' was the source of
# <url>, which is closed. That proposal's last revision, <12 hex>, is not in
# 'main', ..." and, when it deletes the branch, "Deleted the spent branch at
# <12 hex>". Every eval run opens proposals of its own, so the number and the
# revision are an earlier run's and differ between otherwise identical runs.
# `clear_spent_branch`'s refusals name the revision as "The repository held
# the branch at <12 hex>" and "The repository still holds the branch at <12
# hex>". The number and revision are read only in those sentences, the number
# in a GitHub (`/pull/<n>`) or GitLab (`/-/merge_requests/<n>`) proposal URL,
# the forms the broker's proposals carry. A refusal also quotes the broker's own
# error in parentheses, which can repeat the revision ("is at <12 hex>"), name
# another revision or a proposal URL in other words; that text is left as
# written, so two runs refused alike still key apart there (a miss, not a
# wrong answer). The revision is bound as a commit. The
# number gets a placeholder in the key and is never put back in an answer: it
# is a bare number, and an unrelated `175` in an answer must not become this
# run's. An answer that holds it with no digit beside it is not saved instead
# (Mapping.answer_repeats_bare_number).
SPENT_PROPOSAL_CLASS = "PULL"
SPENT_PROPOSAL_RE = re.compile(r"was the source of https?://[^\s,]+/(?:pull|-/merge_requests)/(\d+)(?=, which is )")
SPENT_REVISION_RE = re.compile(
    r"(?:That proposal's last revision, |(?:held|holds) the branch at |Deleted the spent branch at )" + COMMIT_HEX)
PROPOSAL_NUMBER_BEFORE = r"(?<!\d)"
PROPOSAL_NUMBER_AFTER = r"(?!\d)"
# A container's runtime id as a pod's status and `kubectl describe` give it:
# `containerID: containerd://<64 hex>` (or `docker://`, `cri-o://`). A new one
# is made at every container start, so it differs between otherwise identical
# runs. Only the 64-hex id after one of those schemes, so a runtime version
# (`containerd://1.7.34`) and an image digest (`@sha256:<64 hex>`) stay
# literal; the scheme stays too. Numbered by first appearance, so whether two
# reads name the same container (a restart between them or not) stays in the
# key. An answer abbreviating one is caught as a commit's is (identifier_left_literal).
CONTAINER_CLASS = "CONTAINER"
CONTAINER_ID_HEX = 64
CONTAINER_ID_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:containerd|docker|cri-o)://([0-9a-f]{" + str(CONTAINER_ID_HEX) + r"})(?![0-9A-Za-z])")
# Classes an answer may shorten to a leading run of hex (identifier_left_literal).
HEX_PREFIX_CLASSES = (COMMIT_CLASS, CONTAINER_CLASS)

# GKE's other per-install names, beside the node's (NODE): a node pool's managed
# instance group `gk[e3]-<cluster>-<pool>-<8 hex>-grp` (one per zone, its hash
# the start of its nodes' names), the cluster's pod range
# `gke-<cluster>-pods-<8 hex>`, and an Autopilot auto-provisioned pool
# `nap-<8 [a-z0-9]>`. Each install draws new ones, so they differ between
# otherwise identical runs. Only the hash is replaced: the cluster and pool stay,
# and each distinct hash gets its own placeholder, so which pool, how many pools
# and how many groups stay in the key. A group and its nodes get unrelated
# placeholders; the pool name, and the zone in the group's URL, still tie them. A
# `nap-` name counts only on its own or inside a node or group name
# (`nap-location-any` stays).
GKE_NAME_START = r"\bgk[e3]-(?:[a-z0-9-]|" + re.escape(OPEN) + r"[A-Za-z0-9_]+" + re.escape(CLOSE) + r")+?"
GKE_NAME_HASH = r"([0-9a-f]{8})"
GKE_NAME_END = r"(?![A-Za-z0-9_-])"
MIG_CLASS = "MIG"
MIG_SUFFIX = "-grp"
MIG_RE = re.compile(GKE_NAME_START + "-" + GKE_NAME_HASH + re.escape(MIG_SUFFIX) + GKE_NAME_END)
POD_RANGE_CLASS = "PODRANGE"
POD_RANGE_PART = "-pods-"
POD_RANGE_RE = re.compile(GKE_NAME_START + re.escape(POD_RANGE_PART) + GKE_NAME_HASH + GKE_NAME_END)
NAP_CLASS = "NAP"
NAP_POOL_PREFIX = "nap-"
NAP_POOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])" + re.escape(NAP_POOL_PREFIX) + r"([a-z0-9]{8})"
    r"(?=-[0-9a-f]{8}(?:-[a-z0-9]{4}|" + re.escape(MIG_SUFFIX) + ")" + GKE_NAME_END + "|" + GKE_NAME_END + ")")
# A compact UTC stamp, what `date -u +%Y%m%d%H%M%S` prints (`20261203083630`):
# agents suffix branch names with one (vcs-spent-branch-reuse asks for "the
# current UTC time"; automerge_switch.py's branches carry one), so it differs
# between otherwise identical runs. Only a stamp from the hour before the
# request, give or take STAMP_CLOCK_SKEW_SECONDS of drift between the agent's
# clock and the proxy's, is bound (Normalizer.stamp_recent): this run made it,
# and like an ISO timestamp in that hour (TIME_WITHIN_HOUR) it says only "the
# past hour". Equal stamps share a placeholder, and the stamp is put back in
# answers like any identifier. Any other stamp stays literal: a migration
# version or an older backup names which one, and a future one may be a
# deadline whose side matters. A word character, `.`, `:` or `+` before it
# stops it, bar an escaped `\n`, `\r` or `\t` (the stamp on the line after
# another command's output, in unparsed JSON). A word character, `:` or `+`
# after it stops it, as does `.` or `-` and a digit: an ASN.1 time with a
# fraction or an offset (`20261116200000.500+0200`) is local time, not UTC.
# A sentence-ending `.` does not.
STAMP_CLASS = "STAMP"
STAMP_FORMAT = "%Y%m%d%H%M%S"
STAMP_WINDOW_SECONDS = SECONDS_PER_HOUR
STAMP_CLOCK_SKEW_SECONDS = 10
STAMP_RE = re.compile(
    r"(?:(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<![\w.:+]))"
    r"(20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[01]\d|2[0-3])[0-5]\d[0-5]\d)(?![\w:+]|[.-]\d)")
# An answer may shorten a bound stamp (`202612030836`): a run of at least this
# many digits (the date) that starts one counts as the stamp left literal.
STAMP_MIN_PREFIX_DIGITS = 8
DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{" + str(STAMP_MIN_PREFIX_DIGITS) + r",}(?!\d)")

# A Cloud Monitoring alert policy or condition id: a decimal uint64.
ALERT_ID_DIGITS = r"\d{15,20}"

# (class, pattern, group): identifier classes in the order they are applied.
# Longer, more specific shapes go first. `group` is the part replaced; the
# rest of the match stays literal (a pod keeps its workload name).
ID_CLASSES: List[Tuple[str, "re.Pattern[str]", int]] = [
    # GKE operation: operation-<epoch ms>-<uuid>. Before UID, which would take the uuid alone.
    ("GKEOP", re.compile(
        r"\boperation-(1\d{12}-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b"), 1),
    (COMMIT_CLASS, COMMIT_RE, 1),
    (COMMIT_CLASS, COMMIT_URL_RE, 1),
    (COMMIT_CLASS, SPENT_REVISION_RE, 1),
    (COMMIT_CLASS, SHA_FIELD_RE, 1),
    (SPENT_PROPOSAL_CLASS, SPENT_PROPOSAL_RE, 1),
    (CONTAINER_CLASS, CONTAINER_ID_RE, 1),
    (EVAL_POOL_CLASS, EVAL_POOL_PROJECT_RE, 0),
    (EVAL_MINTER_APP_CLASS, EVAL_MINTER_APP_RE, 0),
    # The fleet audit's declared-intent clone directory, a Python tempfile name:
    # `declared-intent-` (CLONE_TMP_PREFIX in audit_report.py) and 8 random characters.
    ("TMPNAME", re.compile(r"(?<![A-Za-z0-9])declared-intent-([a-z0-9_]{8})(?![A-Za-z0-9_-])"), 1),
    ("UID", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), 0),
    # Hermes session id: 20261102_002640_791a68.
    ("SESSION", re.compile(r"\b\d{8}_\d{6}_[0-9a-f]{4,}\b"), 0),
    (STAMP_CLASS, STAMP_RE, 1),
    # Hermes terminal-output cache file: out-<epoch>-<pid>-<4 hex>.log.
    ("TERMOUT", re.compile(r"\bout-(\d{9,11}-\d+-[0-9a-f]{4})\.log\b"), 1),
    # Scratch file suffix _<epoch>_<pid> before an extension.
    ("SCRATCH", re.compile(r"(_1[6-9]\d{8}_\d+)(?=\.\w+\b)"), 1),
    ("TASK", re.compile(r"\bt_[0-9a-f]{8}\b"), 0),
    ("A2ATASK", re.compile(r"\btask-[0-9a-f]{16}\b"), 0),
    ("INJ", re.compile(r"\binj-\d+\b"), 0),
    # Cloud Monitoring alert policy and condition ids, created afresh by
    # bench/tf/prebuilt/monitoring-alert-policy on every run:
    # alertPolicies/<id>[/conditions/<id>]. The condition is matched after the
    # policy, so its policy id may already be a placeholder. An answer links the
    # same policy in the Cloud Console (`…/monitoring/alerting/policies/<id>?project=…`),
    # where a whole-token swap does not reach an id that follows `/`.
    ("ALERTPOLICY", re.compile(r"\balertPolicies/(" + ALERT_ID_DIGITS + r")(?!\d)"), 1),
    ("ALERTPOLICY", re.compile(r"/monitoring/alerting/policies/(" + ALERT_ID_DIGITS + r")(?!\d)"), 1),
    ("ALERTCOND", re.compile(r"\balertPolicies/(?:" + ALERT_ID_DIGITS + r"|" + re.escape(OPEN) + r"[A-Za-z0-9_]+"
                             + re.escape(CLOSE) + r")/conditions/(" + ALERT_ID_DIGITS + r")(?!\d)"), 1),
    (NAP_CLASS, NAP_POOL_RE, 1),
    (MIG_CLASS, MIG_RE, 1),
    (POD_RANGE_CLASS, POD_RANGE_RE, 1),
    # GKE node: gke-<cluster>-<pool>-<8 hex>-<4> (gk3- on Autopilot); the cluster
    # and pool stay. The name may hold a placeholder already
    # (`gke-⟦EVALPROJECT_1⟧-default-pool-…`, `gk3-…-nap-⟦NAP_1⟧-…`).
    ("NODE", re.compile(GKE_NAME_START + r"-([0-9a-f]{8}-[a-z0-9]{4})\b"), 1),
    # Pod of a ReplicaSet: <workload>-<template hash>-<5>; the workload stays.
    # The hash first, then the 5 characters after it or after its placeholder.
    # Kubelet text joins the namespace with `_` (POD_KUBELET_NS_AFTER), which
    # `\b` does not end at.
    (POD_CLASS, JOB_POD_RE, 1),
    (TEMPLATE_HASH_CLASS, TEMPLATE_HASH_RE, 1),
    (TEMPLATE_HASH_CLASS, TEMPLATE_HASH_LABEL_RE, 1),
    (POD_CLASS, POD_RE, 2),
]

# The identifier classes, whose values a stored answer must never keep literal
# (Mapping.identifier_left_literal). An IP is found only where no digit or
# `.`+digit borders it.
IDENTIFIER_CLASSES = tuple(cls for cls, _, _ in ID_CLASSES) + (IP_CLASS,)
IP_LITERAL_BEFORE = r"(?<![\d.])"
IP_LITERAL_AFTER = r"(?!\d|\.\d)"
# The timestamp shapes the key buckets, in the order text() applies them.
TIMESTAMP_PATTERNS = (ISO_TS_RE, RFC1123_RE, OPENSSL_TS_RE, LS_DATE_RE)

# Hermes appends `## Recent work by @<assignee>` (the assignee's last runs on
# other cards, one `- ` line each, then a blank line) to every card view. It
# differs between otherwise identical runs, so it is dropped from the key
# (#1730). Whether a card view has one at all depends on whether the assignee
# happened to finish another card first, so the header goes too, with the blank
# line that separates it from the section before (Hermes joins sections with
# one): a view with the digest keys as the same view without it. A digest with
# no blank line before it takes the line breaks after it instead. Matched with
# real and JSON-escaped newlines.
RECENT_WORK_SECTION = r"## Recent work by @[^\n]*(?:\n- [^\n]*)*"
RECENT_WORK_RE = re.compile(r"\n\n" + RECENT_WORK_SECTION + r"(?=\n|\Z)|(?m:^)" + RECENT_WORK_SECTION + r"(?:\n\n?)?")
RECENT_WORK_ESCAPED_SECTION = r"## Recent work by @(?:(?!\\n).)*(?:\\n- (?:(?!\\n).)*)*"
RECENT_WORK_ESCAPED_RE = re.compile(
    r"\\n\\n" + RECENT_WORK_ESCAPED_SECTION + r"(?=\\n|\Z|\")|" + RECENT_WORK_ESCAPED_SECTION + r"(?:\\n(?:\\n)?)?"
)

# Hermes ends its system prompt with a runtime environment block, from a probe
# it runs in the terminal backend (hermes-agent v2026.9.14,
# agent/prompt_builder.py `_format_backend_probe`): `  OS: <uname -s> <uname -r>`, then the user, home
# and working directory. The kernel is that of the node the sandbox landed on,
# so it differs between otherwise identical runs when a pool's nodes do (Nov 18:
# 3 of 8 nightly shards on 6.12.110+, the rest and the replay lane on
# 6.12.105+). The key holds a fixed token for it (runtime_kernel_fixed), in a
# system message's block only: the same kernel in a tool result or a user
# message is a node the agent may be reasoning about, and stays literal. The
# token is bound to no value, so no answer is rewritten with it: an answer
# rarely names a kernel, and then one it read in a tool result the key keeps.
# Hermes takes the last heading as the block (split_runtime_boundary uses
# rpartition: prose may quote the heading), so the match starts at the last
# heading before the end marker. The block's other
# lines are the same on every node (User, Home) or already keyed (Working
# directory's card id).
SYSTEM_ROLE = "system"
TEXT_PART_FIELD = "text"
RUNTIME_ENVIRONMENT_HEADING = "# Hermes runtime environment\n"
RUNTIME_ENVIRONMENT_BLOCK_RE = re.compile(
    re.escape(RUNTIME_ENVIRONMENT_HEADING) + r"(?:(?!" + re.escape(RUNTIME_ENVIRONMENT_HEADING) + r").)*?"
    r"<!-- End Hermes runtime environment -->", re.S)
RUNTIME_KERNEL_LINE_RE = re.compile(r"(?m)^(  OS: \S+ )\S+$")
KERNEL_PLACEHOLDER = f"{OPEN}KERNEL{CLOSE}"

# Hermes' read_file answers a missing file with `File not found: <path>` and,
# when the directory holds names like it, `similar_files`: up to five picked
# from an `ls` of the directory at that moment (hermes-agent v2026.9.14
# tools/file_operations.py `_suggest_similar_files`; `ReadResult.to_dict` leaves
# the key out when the list is empty). Whether another agent has written a file
# there yet changes the list (`/opt/data/INVENTORY.md` listed in one run and
# not yet in the next), so the key drops it (without_similar_files): only in a
# not-found result, in a tool message answering a read_file call, found by its
# tool_call_id. The model sometimes reads a listed file next (about one answer
# in twenty after such a result, Nov 12 nightlies), so a file named in either
# run's list never crosses runs (Mapping.answer_names_dropped_file): an answer
# naming one of the recording's is not saved, and a saved answer naming one of
# this run's is not served (replay_proxy lookup), since the answer may act on
# the file being there, or on it not being there (`write_file INVENTORY.md`
# would overwrite what another agent wrote).
READ_FILE_TOOL = "read_file"
READ_FILE_ERROR_KEY = "error"
READ_FILE_NOT_FOUND_PREFIX = "File not found:"
SIMILAR_FILES_KEY = "similar_files"
# A dropped file's name counts in an answer where no word character, `.` or `-`
# comes before it and no word character, `-`, or `.` and a word character
# follows it (`config` is not `config.yaml`; a sentence's closing
# `INVENTORY.md.` still counts). A JSON escape
# (`\n`, `\t`, `\r`) also counts as a boundary before it: a tool call's
# `arguments` is a JSON string, so a name starting a line of a `write_file`'s
# content is written `...\nINVENTORY.md`, with a word character before it.
DROPPED_FILE_BEFORE = r"(?:(?<![\w.-])|(?<=\\[ntr]))"
DROPPED_FILE_AFTER = r"(?![\w-]|\.\w)"
# The fleet audit's `start` finds the stream's ledger by label (audit_report.py
# `_open_ledgers_labelled`, logged `[FLEET-AUDIT] forge issue-list <repo>`) and,
# when that listing comes back empty, reads the ledgers the report store
# remembers, highest first, until one is open and labelled or a read fails
# (`_ledger_the_listing_left_out`), logging
# `[FLEET-AUDIT] forge issue-view <repo> #<n>` for each. The numbers, and how many
# there are, come from the install's run history, so they differ between
# otherwise identical runs. What the reads found stays in the key: the output's
# `issue` field, the "left out #<n>" WARNING, a `FAILED:` line and "could not
# read #<n>". So the run of `issue-view` log lines straight after an
# `issue-list` log line for the same repository is dropped from the key (the
# forwarded request is unchanged); any other `issue-view` line stays. A number
# only those lines held is never served: an answer that holds it with no digit
# beside it is not saved (Mapping.answer_repeats_bare_number). A number the
# rest of the text keeps as a ledger (`#<n>`, or `"issue": <n>`: the found
# ledger's) is keyed there and stays allowed.
FLEET_AUDIT_LOG_PREFIX = r"(?:\[[^\]\n\\]*\] )?\[FLEET-AUDIT\] "
FLEET_AUDIT_REPO = r"[\w.⟦⟧-]+/[\w.⟦⟧-]+"
LEDGER_PROBE_RUN_RE = re.compile(
    r"(?m)^(" + FLEET_AUDIT_LOG_PREFIX + r"forge issue-list (" + FLEET_AUDIT_REPO + r"))"
    r"((?:\n" + FLEET_AUDIT_LOG_PREFIX + r"forge issue-view \2 #\d+)+)$")
LEDGER_PROBE_NUMBER_RE = re.compile(r"#(\d+)$", re.M)
LEDGER_PROBE_MARKER = "[FLEET-AUDIT] forge issue-view"
# How the kept text names a ledger: `#<n>`, or the output's `issue` field
# (its quotes may be backslash-escaped). The number follows.
LEDGER_KEPT_BEFORE = r'(?:#|\bissue\\*"\s*:\s*)'
# The front door's kanban_create result carries `"queued": true, "queue":
# {"running": N, "limit": M}` when the new card's class has no free dispatcher
# slot at that moment, and neither key otherwise; being queued doesn't change the
# card's status, and only a `ready` card can carry the fields
# (deploy/docker/patches/kanban_priority.py `queue_fields`, empty inside a
# worker). Whether a slot was free is what else was running, so the key drops
# both (without_queue_fields): only from a JSON object holding `task_id` and
# `subscribed`, in a tool message answering a kanban_create call, found by its
# tool_call_id. The fields are machine-readable only: the thread hears about
# the wait from the dispatcher's `queued` event, and in 9,780 front-door
# answers after a create (4,281 queued) none mentioned a queue. `running` and
# `limit` count like a dropped queued event's payload
# (Mapping.answer_repeats_dropped_count). When the dropped `queued` was set, an
# answer talking about a queue or a slot (QUEUE_WORDS_RE, QUEUE_SLOT_WORDS_RE)
# is not saved either (Mapping.answer_talks_about_dropped_queue): served to a
# run that had a free slot, it would tell the user of a wait that is not
# happening, with or without a number.
KANBAN_CREATE_TOOL = "kanban_create"
KANBAN_CREATE_RESULT_KEYS = ("task_id", "subscribed")
QUEUED_FIELD = "queued"
QUEUE_FIELD = "queue"
QUEUE_SLOT_WORDS_RE = re.compile(r"\bslots?\b|board is full|in use|waiting for a worker", re.I)

# A string that may hold a JSON document (a tool result usually does).
JSON_OPENERS = "{["
# Hash input encoding. A lone surrogate (`"\ud83d"`) is valid in a JSON string
# but not in UTF-8, so it is passed through rather than raising.
TEXT_ENCODING = "utf-8"
ENCODING_ERRORS = "surrogatepass"
# Answer rewriting: a value is swapped only where it is a whole token, so the
# characters that may border a token are excluded on each side.
TOKEN_BEFORE = r"(?<![A-Za-z0-9+/=_-])"
TOKEN_AFTER = r"(?![A-Za-z0-9+/=_-])"
# Classes whose value is the tail of a longer name (`web-` + a ReplicaSet's
# template hash, `gke-…-` + the node's suffix): in an answer that tail follows a
# `-` or `_`, so those may border it on the left. Not a pod's 5 characters: after
# a dash they follow its hash, and the POD pattern reads the two together.
SUFFIX_CLASSES = (TEMPLATE_HASH_CLASS, "NODE", "SCRATCH", "TERMOUT", "TMPNAME", "GKEOP", MIG_CLASS, POD_RANGE_CLASS,
                  NAP_CLASS, STAMP_CLASS)
SUFFIX_TOKEN_BEFORE = r"(?<![A-Za-z0-9+/=])"
# A bare number is a token when no word character, `.` or `-` precedes it and
# no word character or `.`+digit follows it: `1` in `1.31`, `node-pool-1` or
# `--replicas=-1` is not the number 1, but in `generation is 1.` it is.
NUMBER_BEFORE = r"(?<![\w.-])"
NUMBER_AFTER = r"(?!\w|\.\d)"
# Joins a mapping key's class scope and its value.
MAPPING_KEY_SEPARATOR = "\0"
# Classes keyed apart and never swapped into an answer by value: opaque fields,
# bare numbers, a spent proposal's number, and timestamp literals (swapped by
# their own patterns).
UNSWAPPABLE_CLASSES = (OPAQUE_CLASS, NUMBER_CLASS, SPENT_PROPOSAL_CLASS, TIME_LITERAL_CLASS)


def hex_runs(text: str) -> List[str]:
    """The runs of hex (HEX_RUN_RE) in `text` as written and with its JSON escapes blanked (JSON_ESCAPE_RE).

    A tool call's arguments are saved as written when no swap changed them
    (Mapping.apply_to_answer), so a commit after `\\n` in them is read only once
    the escape is blanked.
    """
    return HEX_RUN_RE.findall(text) + HEX_RUN_RE.findall(JSON_ESCAPE_RE.sub(" ", text))


def token_class(token: str) -> str:
    """The class a placeholder names: `POD` for `⟦POD_2⟧`."""
    return token[len(OPEN):-len(CLOSE)].rsplit("_", 1)[0]


def token_number(token: str) -> str:
    """What a placeholder carries after its class: `2` for `⟦POD_2⟧`."""
    return token[len(OPEN):-len(CLOSE)].rsplit("_", 1)[-1]


def stable_hash(value: Any) -> str:
    """SHA-256 of a value's canonical JSON."""
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode(TEXT_ENCODING, ENCODING_ERRORS)).hexdigest()


def warning_block(lines: List[str]) -> bool:
    """Whether `lines` are warnings only: each a `WARNING: ` line or an indented line continuing one."""
    started = False
    for line in lines:
        if line.startswith(STDERR_WARNING_PREFIX):
            started = True
        elif not (started and line.startswith(CONTINUATION_PREFIXES)):
            return False
    return started


def warnings_last(text: str) -> str:
    """A JSON output with stderr warnings around it, as the JSON and then the warnings, in their order.

    Narrow on purpose: anything but one JSON document between blocks of
    warnings keeps its order, because there the order of a warning and the
    line beside it can mean something (`WARNING: disk pressure` then `Pod
    evicted`). Blank lines at the ends of either side do not count.
    """
    if STDERR_WARNING_PREFIX not in text:
        return text
    decoder = json.JSONDecoder()
    for opener in JSON_LINE_RE.finditer(text):
        before = [line for line in text[: opener.start()].split(LINE_BREAK) if line.strip()]
        if before and not warning_block(before):
            return text
        try:
            _, end = decoder.raw_decode(text, opener.start())
        except ValueError:
            continue
        after = [line for line in text[end:].split(LINE_BREAK) if line.strip()]
        if (before or after) and (not after or warning_block(after)):
            return LINE_BREAK.join([text[opener.start(): end]] + before + after)
        return text
    return text


def progress_lines_last(text: str) -> str:
    """JSON documents with gcloud progress lines among them, as the documents and then those lines.

    Any other line (an ERROR, plain output) keeps the whole text in its order.
    """
    lines = text.split(LINE_BREAK)
    progress = [line for line in lines if GCLOUD_PROGRESS_LINE_RE.match(line)]
    if not progress:
        return text
    rest = LINE_BREAK.join(line for line in lines if not GCLOUD_PROGRESS_LINE_RE.match(line)).strip()
    decoder = json.JSONDecoder()
    end = 0
    while end < len(rest):
        if rest[end] not in JSON_OPENERS:
            return text
        try:
            _, end = decoder.raw_decode(rest, end)
        except ValueError:
            return text
        end = len(rest) - len(rest[end:].lstrip())
    if not rest:
        return text
    return LINE_BREAK.join([rest] + progress)
def table_header_starts(line: str) -> List[int]:
    """The start column of each cell when `line` is a table header (as age_header_spans reads one), else []."""
    if not (UPPER_HEADER_RE.match(line) or DESCRIBE_EVENTS_HEADER_RE.match(line)):
        return []
    cells = list(HEADER_CELL_RE.finditer(line))
    if len(cells) < TABLE_MIN_COLUMNS or not all(HEADER_NAME_RE.search(m.group(0)) for m in cells):
        return []
    return [m.start() for m in cells]


def row_fits(line: str, starts: List[int]) -> bool:
    """Whether raw `line` has a non-blank cell starting at each of `starts`, TABLE_MIN_GAP spaces after the last.

    A blank cell, a cell spilling past the next column, or a gap of TABLE_MIN_GAP
    spaces inside any cell but the last fails it: the normalized row is split
    on such gaps, so each must be a column boundary.
    """
    if line[: starts[0]].strip() or NON_SPACE_WHITESPACE_RE.search(line):
        return False
    for i, start in enumerate(starts):
        if len(line) <= start or line[start] == " ":
            return False
        if i and line[start - TABLE_MIN_GAP : start] != " " * TABLE_MIN_GAP:
            return False
        if i + 1 < len(starts) and TABLE_CELL_GAP_RE.search(line[start : starts[i + 1]].rstrip()):
            return False
    return True


def table_regions(raw: str) -> List[Tuple[int, int, List[int]]]:
    """(header line, end line, column starts) of each table in `raw` to re-pad.

    A table is a header line and at least one line after it, up to the next
    blank line; a header-shaped line inside it is a row, so an all-caps row
    (`TOTAL  5`) is read against the header above it, never as a header of its
    own, and a header-shaped line under a line with gaps is not a header.
    Every line must fit the header's column starts (row_fits).
    """
    if CELL_START_MARK in raw:
        return []
    lines = raw.split("\n")
    regions = []
    index = 0
    while index < len(lines):
        # A line with gaps just above would be a header this rule does not read
        # (`CPU(cores)`), so a line below it is a row of that table.
        above = lines[index - 1].strip() if index else ""
        starts = [] if TABLE_CELL_GAP_RE.search(above) else table_header_starts(lines[index])
        end = index + 1
        if not starts:
            index = end
            continue
        while end < len(lines) and lines[end].strip():
            end += 1
        if end - index > 1 and all(row_fits(lines[k], starts) for k in range(index, end)):
            regions.append((index, end, starts))
        index = end
    return regions


def mark_cell_starts(raw: str, regions: List[Tuple[int, int, List[int]]]) -> str:
    """`raw` with CELL_START_MARK for the first space of each gap before a row's cell (row_fits found two there)."""
    lines = raw.split("\n")
    for index, end, starts in regions:
        for k in range(index + 1, end):
            line = lines[k]
            for start in starts[1:]:
                at = start - TABLE_MIN_GAP
                line = line[:at] + CELL_START_MARK + line[at + 1 :]
            lines[k] = line
    return "\n".join(lines)


def realign_tables(text: str, regions: List[Tuple[int, int, List[int]]]) -> str:
    """Re-pad each table of `regions` in `text` (normalized from mark_cell_starts) to its normalized cells.

    Rows split at CELL_START_MARK, so each keeps exactly its raw cells; the
    header (left unmarked for age_columns) splits on its gaps, which no rule
    adds. A table re-padded starts with TABLE_MARKER. One whose header a rule
    shortened a gap of is left as written, its marks spaces again.
    """
    lines = text.split("\n")
    for index, end, starts in regions:
        header = TABLE_CELL_GAP_RE.split(lines[index].strip())
        if len(header) != len(starts):
            for k in range(index + 1, end):
                lines[k] = lines[k].replace(CELL_START_MARK, " ")
            continue
        cells = [header] + [[cell.strip(" ") for cell in lines[k].split(CELL_START_MARK)] for k in range(index + 1, end)]
        widths = [max(len(row[col]) for row in cells) + TABLE_COLUMN_GAP for col in range(len(starts) - 1)]
        for k, row in zip(range(index, end), cells):
            lines[k] = " " * starts[0] + "".join(c.ljust(w) for c, w in zip(row, widths)) + row[-1]
        lines[index] = TABLE_MARKER + lines[index]
    return "\n".join(lines)


def json_document_and_tail(text: str) -> Tuple[Any, Optional[str]]:
    """A tool result's JSON document and the text Hermes appended after it (None when nothing was).

    (None, None) when `text` does not start with JSON. A notice Hermes appends to
    a result (the iteration-budget warning, toolguard guidance, its tool-loop
    warning) makes the whole text unparseable, so the document is decoded alone.
    """
    parsed = Normalizer.parse_json_document(text)
    if parsed is not None:
        return parsed, None
    try:
        parsed, end = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None, None
    return parsed, text.lstrip()[end:]


def sorted_skill_listings(text: str) -> str:
    """A skill_view result with each SKILL_LISTING_KEYS group's file list sorted; any other text as it is.

    Returns `text` itself when nothing moved, so a result already in order keeps its exact text.
    A result Hermes appended a notice to (the iteration-budget warning, toolguard guidance)
    is JSON followed by text: its JSON is sorted and written in canonical form, so two pods'
    copies key alike whichever needed the sort, and the appended text is kept as it is.
    """
    parsed, tail = json_document_and_tail(text)
    if parsed is None:
        return text
    if not isinstance(parsed, dict):
        return text
    moved = False
    for key in SKILL_LISTING_KEYS:
        groups = parsed.get(key)
        if not isinstance(groups, dict):
            continue
        for group, files in groups.items():
            if isinstance(files, list) and all(isinstance(f, str) for f in files) and files != sorted(files):
                groups[group] = sorted(files)
                moved = True
    if tail is not None:
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False) + tail
    return json.dumps(parsed, ensure_ascii=False) if moved else text


def ls_parent_entry(m: "re.Match[str]") -> bool:
    """Whether an LS_DATE_RE match is the date of an `ls -l` line for `..` (LS_PARENT_ENTRY_HEAD_RE)."""
    text = m.string
    line_start = text.rfind("\n", 0, m.start()) + 1
    line_end = text.find("\n", m.end())
    tail = text[m.end():] if line_end < 0 else text[m.end():line_end]
    # A table row's cell marks stand for spaces (mark_cell_starts).
    head = text[line_start:m.start()].replace(CELL_START_MARK, " ")
    return tail == LS_PARENT_ENTRY_TAIL and bool(LS_PARENT_ENTRY_HEAD_RE.match(head))


def sorted_file_search(text: str) -> str:
    """A complete search_files file listing with its `files` sorted; any other text as it is.

    A listing Hermes appended a notice to is written in canonical form and the
    notice kept, as sorted_skill_listings does, so two runs' copies key alike.
    """
    parsed, tail = json_document_and_tail(text)
    if not (isinstance(parsed, dict) and set(parsed) == {SEARCH_TOTAL_KEY, SEARCH_FILES_KEY}):
        return text
    files = parsed[SEARCH_FILES_KEY]
    if not (isinstance(files, list) and all(isinstance(f, str) for f in files)
            and parsed[SEARCH_TOTAL_KEY] == len(files)):
        return text
    parsed[SEARCH_FILES_KEY] = sorted(files)
    if tail is not None:
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False) + tail
    return text if files == parsed[SEARCH_FILES_KEY] else json.dumps(parsed, ensure_ascii=False)


def time_bucket(when: float, now: float) -> str:
    """The placeholder for a timestamp: how far from `now` it is, and which way."""
    delta = now - when
    distance = abs(delta)
    if distance < SECONDS_PER_HOUR:
        # One token for the hour on each side of `now`: run-to-run timing jitter (a
        # card read 50 s or 70 s after it was claimed) must not flip the key, and the
        # dev-install dry run lost most of its matches there. The side stays, so a
        # certificate that expired 20 minutes ago never matches one valid for 20 more.
        span = TIME_WITHIN_HOUR
    else:
        span = next((label for limit, label in TIME_BUCKETS if distance < limit), TIME_BUCKET_BEYOND)
    name = (TIME_PAST_PREFIX if delta >= 0 else TIME_FUTURE_PREFIX) + span
    return f"{OPEN}{TIME_CLASS}_{name}{CLOSE}"


@dataclass(frozen=True)
class TimeIndex:
    """Where a string's times of day and line breaks are, found in one scan of the whole string.

    The scan runs over the whole string, never a slice, so the lookbehinds
    see what is before any window. Each date's question is then two bisects,
    so a long line with thousands of dates costs its length once, not once
    per date.
    """

    time_starts: List[int]
    time_ends: List[int]
    break_starts: List[int]
    break_ends: List[int]
    length: int

    @classmethod
    def of(cls, text: str) -> "TimeIndex":
        times = [m.span() for m in TIME_OF_DAY_RE.finditer(text)]
        breaks = [m.span() for m in LINE_BREAK_RE.finditer(text)]
        return cls([a for a, _ in times], [b for _, b in times], [a for a, _ in breaks], [b for _, b in breaks],
                   len(text))

    def near(self, start: int, end: int) -> bool:
        """Whether a time of day is on the line of [start, end), or overlaps TIME_NEAR_DATE_CHARS either side of it."""
        before = bisect.bisect_right(self.break_ends, start) - 1
        line_start = self.break_ends[before] if before >= 0 else 0
        after = bisect.bisect_left(self.break_starts, end)
        line_end = self.break_starts[after] if after < len(self.break_starts) else self.length
        # Matches never overlap, so their ends are as sorted as their starts.
        first_on_line = bisect.bisect_left(self.time_starts, line_start)
        if first_on_line < len(self.time_starts) and self.time_ends[first_on_line] <= line_end:
            return True
        first_past_window_start = bisect.bisect_right(self.time_ends, start - TIME_NEAR_DATE_CHARS)
        return (first_past_window_start < len(self.time_starts)
                and self.time_starts[first_past_window_start] < end + TIME_NEAR_DATE_CHARS)


def answer_dates(text: str) -> List[Tuple[Optional[int], int, int]]:
    """Every (year or None, month, day) an answer names in one of the ANSWER_* shapes."""
    found: List[Tuple[Optional[int], int, int]] = []
    for m in ANSWER_ISO_RE.finditer(text):
        found.append((int(m.group(1)), int(m.group(3)), int(m.group(4))))
    for m in ANSWER_NUMERIC_RE.finditer(text):
        first, second, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
        found += [(year, first, second), (year, second, first)]
    for m in ANSWER_MONTH_FIRST_RE.finditer(text):
        found.append((int(m.group(3)) if m.group(3) else None, month_number(m.group(1)), int(m.group(2))))
    for m in ANSWER_DAY_FIRST_RE.finditer(text):
        found.append((int(m.group(3)) if m.group(3) else None, month_number(m.group(2)), int(m.group(1))))
    return found


def month_number(name: str) -> int:
    return [m.lower() for m in SHORT_MONTHS].index(name[:3].lower()) + 1


def day_bucket(days: int) -> str:
    """The placeholder for a date with no time of day: how many calendar days from the request's, and which way."""
    if days == 0:
        name = DATE_TODAY
    else:
        span = next((label for limit, label in DAY_BUCKETS if abs(days) < limit), TIME_BUCKET_BEYOND)
        name = (TIME_FUTURE_PREFIX if days > 0 else TIME_PAST_PREFIX) + span
    return f"{OPEN}{TIME_CLASS}_{name}{CLOSE}"


def key_timed(key: Any) -> bool:
    """Whether an object key holds a time of day. Keys go into the key as written, so a timestamp in one counts."""
    return isinstance(key, str) and bool(TIME_OF_DAY_RE.search(key))


def strip_recent_work(text: str) -> str:
    """Drop the `## Recent work` digest, which the key leaves out (RECENT_WORK_RE)."""
    text = RECENT_WORK_RE.sub("", text)
    return RECENT_WORK_ESCAPED_RE.sub("", text)


def kernel_fixed(text: str) -> str:
    """`text` with the kernel on each runtime environment block's OS line as KERNEL_PLACEHOLDER."""
    return RUNTIME_ENVIRONMENT_BLOCK_RE.sub(
        lambda block: RUNTIME_KERNEL_LINE_RE.sub(lambda line: line.group(1) + KERNEL_PLACEHOLDER, block.group(0)), text)


def runtime_kernel_fixed(message: Any) -> Any:
    """`message`, with kernel_fixed applied to its content (a string or text parts) when it is a system message."""
    if not (isinstance(message, dict) and message.get(ROLE_FIELD) == SYSTEM_ROLE):
        return message
    content = message.get(CONTENT_FIELD)
    if isinstance(content, str):
        fixed: Any = kernel_fixed(content)
    elif isinstance(content, list):
        fixed = [dict(part, **{TEXT_PART_FIELD: kernel_fixed(part[TEXT_PART_FIELD])})
                 if isinstance(part, dict) and isinstance(part.get(TEXT_PART_FIELD), str) else part for part in content]
    else:
        return message
    return message if fixed == content else dict(message, **{CONTENT_FIELD: fixed})


def without_similar_files(text: str) -> Tuple[str, List[str]]:
    """A read_file not-found result without its `similar_files`, and the files that list held; any other text as it is.

    Returns `text` itself when it holds no list to drop. A result Hermes appended
    a notice to (its tool-loop warning) is JSON followed by text: its JSON is
    written in canonical form, with or without a list to drop, so two runs'
    copies key alike, and the appended text is kept as it is.
    """
    parsed, tail = json_document_and_tail(text)
    if parsed is None:
        return text, []
    error = parsed.get(READ_FILE_ERROR_KEY) if isinstance(parsed, dict) else None
    if not (isinstance(error, str) and error.startswith(READ_FILE_NOT_FOUND_PREFIX)):
        return text, []
    listed = parsed.pop(SIMILAR_FILES_KEY, None)
    files = [f for f in listed if isinstance(f, str)] if isinstance(listed, list) else []
    if tail is not None:
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False) + tail, files
    if listed is None:
        return text, files
    return json.dumps(parsed, ensure_ascii=False), files


def without_queue_fields(text: str) -> Tuple[str, bool, Any]:
    """A kanban_create result without its `queued` and `queue`, whether it was queued, and the dropped `queue`.

    Any other text comes back as it is, unqueued. Returns `text` itself when it
    holds neither key and has no appended notice. Queued means a `queued` that is present and not `false`,
    or a `queue` block at all: queue_fields writes only `true`, and anything
    else it might write is read as a wait. A result Hermes appended a notice to
    is written in canonical form and the notice kept, as without_similar_files does.
    """
    parsed, tail = json_document_and_tail(text)
    if parsed is None:
        return text, False, None
    if not (isinstance(parsed, dict) and all(k in parsed for k in KANBAN_CREATE_RESULT_KEYS)):
        return text, False, None
    held = QUEUED_FIELD in parsed or QUEUE_FIELD in parsed
    queued_value = parsed.pop(QUEUED_FIELD, None)
    queue = parsed.pop(QUEUE_FIELD, None)
    queued = (queued_value is not None and queued_value is not False) or queue is not None
    if tail is not None:
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False) + tail, queued, queue
    if not held:
        return text, False, None
    return json.dumps(parsed, ensure_ascii=False), queued, queue


@dataclass
class Mapping:
    """Value <-> placeholder, numbered per class by first appearance."""

    to_placeholder: Dict[str, str] = field(default_factory=dict)
    # The reverse, placeholder -> value, which replay mode restores answers with.
    to_value: Dict[str, str] = field(default_factory=dict)
    counts: Dict[str, int] = field(default_factory=dict)
    # Values swapped that can never be put back in an answer: bare numbers
    # (keyed numbers) and epoch timestamps, which become an unnumbered
    # how-far-from-now time token.
    bare_numbers: set = field(default_factory=set)
    # The bare numbers swapped from a `comment_id`, which an answer also
    # repeats next to the word "comment".
    comment_numbers: set = field(default_factory=set)
    # Dates swapped for a day-count token. The token can't be put back, so an
    # answer naming one is not saved: replayed on another day it would carry
    # the recording's. `today_dates` are the ones on the request's own day,
    # which an answer may also name without the year or by weekday.
    dates: set = field(default_factory=set)
    today_dates: set = field(default_factory=set)
    # Each bucketed timestamp's text outside assistant messages, in order (TIME_LITERAL_CLASS).
    time_occurrences: List[str] = field(default_factory=list)
    # Ages swapped (`5m`, `3 hours`): never put back in an answer. An age is a
    # reading of the clock, and a served `--since 5m` must not become this
    # run's `--since 3m`; an answer repeating one is not saved instead.
    ages: set = field(default_factory=set)
    # What text the key drops held that an answer must not repeat: a dropped
    # event's payload counts and their keys (QUEUE_WORDS_RE), and the runs of
    # hex a dropped recent-work digest held outside any identifier (a commit).
    dropped_counts: set = field(default_factory=set)
    dropped_count_keys: set = field(default_factory=set)
    dropped_hex: set = field(default_factory=set)
    # Spent proposals' numbers (SPENT_PROPOSAL_RE), which an answer must not
    # hold as a number, and the file names of read_file's dropped
    # `similar_files` (without_similar_files), which an answer must not name.
    proposal_numbers: set = field(default_factory=set)
    dropped_files: set = field(default_factory=set)
    # Whether a kanban_create result the key dropped `queued` from was queued
    # (without_queue_fields), which an answer must not talk about.
    create_queued: bool = False
    # Ledger numbers only the dropped fleet-audit probe lines held
    # (LEDGER_PROBE_RUN_RE), which an answer must not hold as a number.
    dropped_ledger_numbers: set = field(default_factory=set)
    # Stamps the key left literal (Normalizer.stamp_recent), which an answer may
    # repeat: has_identifier refuses any other stamp.
    literal_stamps: set = field(default_factory=set)
    # Commits the key left literal beside a related run of hex
    # (shas_with_related_hex), which an answer must not hold in any form:
    # identifier_left_literal refuses them as it does a bound commit.
    literal_commits: set = field(default_factory=set)
    # Runs of the template-hash alphabet the key kept literal
    # (HASH_ALPHABET_RUN_RE), which a pod name or label met later must not bind
    # a hash inside or a start of (hash_kept_literal).
    literal_hash_runs: set = field(default_factory=set)
    # (template hash, suffix) of each pod POD_RE bound, the hash as written
    # (pod_swap).
    pod_pairs: set = field(default_factory=set)

    def pod_swap(self, m: "re.Match[str]") -> str:
        """A POD_RE match with its suffix swapped for its placeholder, if the request held this hash with it."""
        hash_value = self.to_value.get(m.group(1), m.group(1))
        token = self.bound(m.group(2))
        if token is None or token_class(token) != POD_CLASS or (hash_value, m.group(2)) not in self.pod_pairs:
            return m.group(0)
        return m.group(0)[: m.start(2) - m.start(0)] + token + m.group(0)[m.end(2) - m.start(0) :]

    @staticmethod
    def bare_pod_suffix(token: str, value: str) -> bool:
        """Whether a bound value is a pod's 5 characters alone, swapped only after its hash (pod_swap)."""
        return token_class(token) == POD_CLASS and "-" not in value

    def hash_held_literal(self, value: str) -> bool:
        """Whether a template hash appears whole in a run the key kept literal (an answer may repeat it)."""
        return any(value in run for run in self.literal_hash_runs)

    def hash_kept_literal(self, value: str) -> bool:
        """Whether a template hash lies inside a run the key kept literal, or such a run lies inside it."""
        return any(value in run or run in value for run in self.literal_hash_runs)

    def add_date(self, when: "date", today: bool) -> None:
        self.dates.add(when)
        if today:
            self.today_dates.add(when)

    def placeholder(self, cls: str, value: str) -> str:
        age = cls.startswith(AGE_CLASS)
        key = (cls if cls in UNSWAPPABLE_CLASSES or age else "") + MAPPING_KEY_SEPARATOR + value
        if key not in self.to_placeholder:
            number = self.counts.get(cls, 0) + 1
            self.counts[cls] = number
            token = f"{OPEN}{cls}_{number}{CLOSE}"
            self.to_placeholder[key] = token
            if not age:
                self.to_value[token] = value
        if cls == NUMBER_CLASS:
            self.bare_numbers.add(value)
        if cls == SPENT_PROPOSAL_CLASS:
            self.proposal_numbers.add(value)
        if age:
            self.ages.add(value)
        return self.to_placeholder[key]

    def copy(self) -> "Mapping":
        """A copy with each container copied, field by field by name."""
        return Mapping(**{f.name: (type(value)(value) if isinstance(value, (dict, set, list)) else value)
                          for f in fields(self) for value in (getattr(self, f.name),)})

    def swappable_values(self) -> Dict[str, str]:
        """Values an answer may be rewritten with: not opaque, not bare numbers."""
        out = {}
        for key, token in self.to_placeholder.items():
            cls, value = key.split(MAPPING_KEY_SEPARATOR, 1)
            if cls:
                continue
            out[value] = token
        return out

    def bound(self, value: str) -> Optional[str]:
        """The placeholder a swappable value is bound to, if any."""
        return self.to_placeholder.get(MAPPING_KEY_SEPARATOR + value)

    def bound_commit(self, value: str) -> Optional[str]:
        """The placeholder a bound commit is bound to, if `value` is one: a commit is one wherever it is a whole run of hex."""
        token = self.bound(value)
        return token if token is not None and token_class(token) == COMMIT_CLASS else None

    def bound_time(self, literal: str) -> Optional[str]:
        """The placeholder for a timestamp's text: every position it held outside assistant messages, if any."""
        positions = [str(i + 1) for i, seen in enumerate(self.time_occurrences) if seen == literal]
        return f"{OPEN}{TIME_LITERAL_CLASS}_{TIME_POSITION_SEPARATOR.join(positions)}{CLOSE}" if positions else None

    def time_at(self, token: str) -> Optional[str]:
        """This request's text for a `⟦TIMEVAL_…⟧`: its one text at every position named, else None."""
        try:
            positions = [int(p) for p in token_number(token).split(TIME_POSITION_SEPARATOR)]
        except ValueError:
            return None
        if any(not 1 <= p <= len(self.time_occurrences) for p in positions):
            return None
        texts = {self.time_occurrences[p - 1] for p in positions}
        return texts.pop() if len(texts) == 1 else None

    def apply_to_answer(self, text: str) -> str:
        """Swap bound values in an answer for their placeholders.

        Each identifier class is found in the answer by the same pattern, with
        the same boundaries, that bound it in the request (ID_CLASSES, then IPs),
        so a value the key swapped after `=`, `/` or `_` is swapped there too. A
        timestamp the request holds verbatim is swapped for its literal's
        placeholder. Any bound value still left is then swapped where it is a
        whole token (an age, a value in a shape its pattern does not match).

        A JSON document (a tool call's arguments) is read as the key reads one:
        parsed, each string swapped, and written back, but only when a swap
        changed something, so other answers keep their exact text. The key
        parses it too, so the rewritten layout keys the same.
        """
        parsed = Normalizer.parse_json_document(text)
        if parsed is not None:
            swapped = self.apply_to_parsed(parsed)
            return json.dumps(swapped, ensure_ascii=False) if swapped != parsed else text
        for cls, pattern, group in ID_CLASSES:
            if pattern is POD_RE:
                text = POD_RE.sub(self.pod_swap, text)
                continue
            text = Normalizer.sub_group(pattern, group, lambda v: self.bound(v) or v, text)
        text = IPV4_RE.sub(lambda m: self.bound(m.group(0)) or m.group(0), text)
        text = self.swap_bare_commits(text)
        for pattern in TIMESTAMP_PATTERNS:
            text = pattern.sub(lambda m: self.bound_time(m.group(0)) or m.group(0), text)
        return self.swap_whole_tokens(text)

    def swap_bare_commits(self, text: str) -> str:
        """Swap each whole run of hex that is a bound commit for its placeholder."""
        return HEX_RUN_RE.sub(lambda m: self.bound_commit(m.group(0)) or m.group(0), text)

    def swap_whole_tokens(self, text: str) -> str:
        """Swap each bound value where it is a whole token, longest first; a suffix class's may follow `-` or `_`."""
        for value, token in sorted(self.swappable_values().items(), key=lambda kv: len(kv[0]), reverse=True):
            if value not in text or self.bare_pod_suffix(token, value):
                continue
            suffix = token[len(OPEN):].rsplit("_", 1)[0] in SUFFIX_CLASSES
            before = (SUFFIX_TOKEN_BEFORE if suffix else TOKEN_BEFORE) if value[0].isalnum() else ""
            after = TOKEN_AFTER if value[-1].isalnum() else ""
            text = re.sub(before + re.escape(value) + after, lambda _m, t=token: t, text)
        return text

    def restore(self, text: str) -> Tuple[str, List[str]]:
        """Put this request's values back for the placeholders in `text`.

        Returns the restored text and the placeholders this request does not
        bind; a non-empty list means the answer must not be served.
        """
        missing: List[str] = []

        def sub(match: "re.Match[str]") -> str:
            token = match.group(0)
            value = self.time_at(token) if token_class(token) == TIME_LITERAL_CLASS else self.to_value.get(token)
            if value is None:
                missing.append(token)
                return token
            return value

        return PLACEHOLDER_RE.sub(sub, text), missing

    def apply_to_parsed(self, value: Any) -> Any:
        """apply_to_answer on every string of a parsed JSON value; keys stay, as the key leaves them."""
        if isinstance(value, str):
            return self.apply_to_answer(value)
        if isinstance(value, list):
            return [self.apply_to_parsed(v) for v in value]
        if isinstance(value, dict):
            return {k: self.apply_to_parsed(v) for k, v in value.items()}
        return value

    def identifier_left_literal(self, text: str) -> bool:
        """Whether a normalized answer still holds, anywhere, an identifier or IP the request bound.

        A backstop for apply_to_answer: such an answer would be served with the
        recording's value. IPs count only where no digit or `.`+digit borders
        them, so 10.1.2.3 is not found in 10.1.2.30. A commit or container id
        counts also as any run of 7 or more hex digits that starts it, or that it
        starts: an answer may shorten `…@c99b1ab1fee8…` to `c99b1ab`, and no
        pattern binds that.
        A stamp counts also as any run of STAMP_MIN_PREFIX_DIGITS or more digits
        that starts it (`202612030836`). A commit the key kept literal beside
        a related run (literal_commits) counts the same way. Runs of hex are
        read as written and with JSON escapes blanked (hex_runs).
        """
        runs = None
        for key, token in self.to_placeholder.items():
            cls, value = key.split(MAPPING_KEY_SEPARATOR, 1)
            if cls or token_class(token) not in IDENTIFIER_CLASSES:
                continue
            if token_class(token) == STAMP_CLASS and any(value.startswith(run) for run in DIGIT_RUN_RE.findall(text)):
                return True
            if token_class(token) in HEX_PREFIX_CLASSES:
                if runs is None:
                    runs = hex_runs(text)
                if any(run.startswith(value) or value.startswith(run) for run in runs):
                    return True
            if value not in text:
                continue
            if self.bare_pod_suffix(token, value):
                # Literal only as a pod's suffix: `port 52478` is not the pod `web-…-52478`. That is
                # a pod-shaped name ending in it, or its hash and it anywhere, in a shape no
                # pattern reads (`/var/log/containers/web-<hash>-<suffix>_shop_app-….log`).
                if any(m.group(2) == value for m in POD_RE.finditer(text)):
                    return True
                if any(suffix == value and f"{pod_hash}-{suffix}" in text for pod_hash, suffix in self.pod_pairs):
                    return True
                continue
            if token_class(token) != IP_CLASS or re.search(IP_LITERAL_BEFORE + re.escape(value) + IP_LITERAL_AFTER, text):
                return True
        return any(run.startswith(value) or value.startswith(run)
                   for run in hex_runs(text) for value in self.literal_commits)

    def has_identifier(self, text: str) -> bool:
        """Whether a normalized answer still holds an identifier shape (ID_CLASSES), or a dropped digest's hex.

        After apply_to_answer, any left is one the key never bound (it sat in
        text the key drops, like the recent-work digest, or the model made it),
        so no placeholder can bring it up to date. A commit the digest names has
        no identifier shape once an answer writes it as plain hex, so the
        digest's commits are kept to check (dropped_hex). As in
        identifier_left_literal, a run counts when it starts a kept commit or a
        kept commit starts it: an answer may shorten or lengthen a SHA, and runs
        are read as written and with JSON escapes blanked (hex_runs). A stamp
        counts unless the key left the same stamp literal (literal_stamps).
        """
        for cls, pattern, _ in ID_CLASSES:
            if pattern is TEMPLATE_HASH_LABEL_RE:
                # A label naming a hash the key kept literal is as safe as the ReplicaSet name it shares.
                if any(not self.hash_held_literal(m.group(1)) for m in pattern.finditer(text)):
                    return True
                continue
            if cls != STAMP_CLASS and pattern.search(text):
                return True
        if any(m.group(1) not in self.literal_stamps for m in STAMP_RE.finditer(text)):
            return True
        if not self.dropped_hex:
            return False
        return any(run.startswith(kept) or kept.startswith(run)
                   for run in hex_runs(text) for kept in self.dropped_hex)

    def answer_names_dropped_file(self, text: str) -> bool:
        """Whether an answer names, by its file name, a file a dropped read_file `similar_files` listed.

        Read on the answer as written, not normalized: a name holding a bound
        identifier (`kube-agents-evals-22-notes.md`) would otherwise be read
        as its placeholder. By file name, so a relative path (`cat INVENTORY.md`) counts too.
        """
        return any(re.search(DROPPED_FILE_BEFORE + re.escape(name) + DROPPED_FILE_AFTER, text) for name in self.dropped_files)

    def answer_talks_about_dropped_queue(self, text: str) -> bool:
        """Whether an answer talks about a queue or a slot after a kanban_create result whose dropped `queued` was set."""
        return self.create_queued and (QUEUE_WORDS_RE.search(text) is not None
                                       or QUEUE_SLOT_WORDS_RE.search(text) is not None)

    @staticmethod
    def has_timestamp(text: str) -> bool:
        """Whether a normalized answer still holds a timestamp: one the request did not hold verbatim."""
        return any(pattern.search(text) for pattern in TIMESTAMP_PATTERNS)

    def answer_repeats_date(self, text: str) -> bool:
        """Whether an answer names a date the request's key counts by days, which cannot be put back.

        A date with a year must be one the request held; one without a year,
        or a weekday, must be the request's own day's.
        """
        if not self.dates:
            return False
        month_days = {(d.month, d.day) for d in self.today_dates}
        weekdays = {LONG_DAYS[d.weekday()].lower() for d in self.today_dates}
        for year, month, day in answer_dates(text):
            if year is None:
                if (month, day) in month_days:
                    return True
                continue
            try:
                if date(year, month, day) in self.dates:
                    return True
            except ValueError:
                continue
        return any(m.group(1).lower() in weekdays for m in ANSWER_WEEKDAY_RE.finditer(text))

    def answer_repeats_age(self, text: str) -> bool:
        """Whether an answer repeats, as a whole token, an age the request's key swapped."""
        return any(re.search(TOKEN_BEFORE + re.escape(value) + TOKEN_AFTER, text) for value in self.ages)

    def answer_repeats_bare_number(self, text: str) -> bool:
        """Whether an answer repeats a swapped value that cannot be restored."""
        for value in self.bare_numbers:
            if len(value) >= MIN_STANDALONE_REPEAT_DIGITS:
                pattern = NUMBER_BEFORE + re.escape(value) + NUMBER_AFTER
            else:
                pattern = r"(?<![A-Za-z0-9_])" + SHORT_NUMBER_KEYS + SHORT_NUMBER_KEY_GAP + re.escape(value) + NUMBER_AFTER
            if re.search(pattern, text):
                return True
        for value in self.comment_numbers:
            # Any case: an answer often starts a sentence or bullet with it ("Comment 41 posted").
            if re.search(r"(?<![A-Za-z0-9_])" + COMMENT_WORD + SHORT_NUMBER_KEY_GAP + re.escape(value) + NUMBER_AFTER, text,
                         re.IGNORECASE):
                return True
        # Any length, anywhere: `PR #175`, `pull/175` and `proposal view 175` all name it.
        for value in self.proposal_numbers:
            if re.search(PROPOSAL_NUMBER_BEFORE + re.escape(value) + PROPOSAL_NUMBER_AFTER, text):
                return True
        for value in self.dropped_ledger_numbers:
            if re.search(PROPOSAL_NUMBER_BEFORE + re.escape(value) + PROPOSAL_NUMBER_AFTER, text):
                return True
        return self.answer_repeats_dropped_count(text)

    def answer_repeats_dropped_count(self, text: str) -> bool:
        """Whether an answer repeats a dropped event's payload count next to its key, or with the queue (QUEUE_WORDS_RE)."""
        if not self.dropped_counts:
            return False
        queue = QUEUE_WORDS_RE.search(text) is not None
        keys = "|".join(re.escape(k) for k in sorted(self.dropped_count_keys))
        for value in self.dropped_counts:
            token = NUMBER_BEFORE + re.escape(value) + NUMBER_AFTER
            if queue and re.search(token, text):
                return True
            if keys and re.search(r"(?<![A-Za-z0-9_])(?:" + keys + r")" + SHORT_NUMBER_KEY_GAP + re.escape(value) + NUMBER_AFTER,
                                  text):
                return True
        return False


def age_bucket(seconds: int) -> str:
    """The AGE_BUCKET_EDGES step an age `seconds` long falls in."""
    return next((name for edge, name in AGE_BUCKET_EDGES if seconds < edge), AGE_BUCKET_LAST)


def age_seconds(value: str) -> int:
    """How long a kubectl age (`4m50s`, `2d3h`) is, in seconds."""
    return sum(int(number) * AGE_UNIT_SECONDS[unit] for number, unit in AGE_PART_RE.findall(value))


class Normalizer:
    """Normalizes one request. Holds the request time and the mapping."""

    def __init__(self, now: float, keep_ips: bool, literal_shas: FrozenSet[str] = frozenset()):
        self.now = now
        self.keep_ips = keep_ips
        # Commits the key keeps literal beside a related run of hex (shas_with_related_hex).
        self.literal_shas = literal_shas
        self.mapping = Mapping()
        # The timestamp texts walked since the caller last cleared this, in order,
        # and whether bucket_times notes them: not while timed only asks
        # whether a string holds a time, or every text would be noted twice.
        self.time_literals: List[str] = []
        self.noting_times = True
        # Whether a value in any object or list enclosing the one being walked
        # holds a time of day (timed): then no date in it is day-counted.
        self.time_beside = False
        # Whether the message being walked is an assistant message (walk_message):
        # then text() also swaps bound values as Mapping.apply_to_answer does.
        self.in_answer = False
        # The tool_call ids of the read_file calls walked so far (walk_message).
        self.read_file_calls: Set[str] = set()
        # Per-request caches: a string's parsed JSON document (nested_json),
        # whether a string or container holds a time of day (timed), and a
        # string's TimeIndex, so each is computed once however often it is asked.
        self.parsed: Dict[str, Any] = {}
        self.timed_strings: Dict[str, bool] = {}
        self.timed_containers: Dict[Tuple[int, Optional[str], bool], bool] = {}
        self.time_indexes: Dict[str, TimeIndex] = {}
        # The tool_call ids of the skill_view calls walked so far (walk_message).
        self.skill_view_calls: Set[str] = set()
        # The tool_call ids of the kanban_create calls walked so far (walk_message).
        self.kanban_create_calls: Set[str] = set()
        # The tool_call ids of the discovery-order file searches walked so far (walk_message).
        self.file_search_calls: Set[str] = set()
        # The pattern template_hash_refs finds the mapping's bound template
        # hashes by, and how many were bound when it was made.
        self.template_hash_re: Optional["re.Pattern[str]"] = None
        self.template_hash_count = 0

    # -- structure ---------------------------------------------------------
    #
    # What the key keeps of a value is decided once, by `replacement` (a value
    # swapped whole for a token) and `kept_items` (the children walked, after
    # dropping heartbeats). Both `walk` and `timed` read through them, so a time
    # in something the key drops or replaces never decides a date.

    def walk(self, obj: Any, key: Optional[str] = None, in_tool_call: bool = False, is_tool_call: bool = False) -> Any:
        """Normalize `obj`, found under `key`; `in_tool_call` when its parent is a tool call, `is_tool_call` when it is one."""
        replace = self.replacement(obj, key, in_tool_call)
        if replace is not None:
            return replace()
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, (list, dict)):
            items = self.kept_items(obj, key, is_tool_call)
            self.dropped_guards(obj, key)
            # A dict's keys are kept as written, before any value under them.
            for _, item_key, _, _ in items:
                if isinstance(item_key, str):
                    self.kept_literal(item_key)
            beside = self.siblings_timed(items)
            walked = [self.beside(flag, lambda item=item: self.walk(*item)) for item, flag in zip(items, beside)]
            if isinstance(obj, dict):
                return {item[1]: value for item, value in zip(items, walked)}
            return walked
        if isinstance(obj, (int, float)) and not isinstance(obj, bool):
            self.kept_literal(str(obj))
        return obj

    def walk_message(self, message: Any) -> Any:
        """Walk one request message; an assistant message's text also gets the answer-only swaps (text).

        An assistant message's read_file, skill_view and discovery-order
        search_files(target="files") calls are noted, so the tool message
        answering one is walked without a not-found's `similar_files`
        (without_similar_files), with its file listings sorted
        (sorted_skill_listings), or with a complete result's `files` sorted
        (sorted_file_search); and its kanban_create calls, so the result
        answering one is walked without `queued` and `queue`
        (without_queue_fields).
        """
        outer = self.in_answer
        self.in_answer = isinstance(message, dict) and message.get(ROLE_FIELD) == ASSISTANT_ROLE
        if self.in_answer:
            self.note_read_file_calls(message)
            self.note_skill_view_calls(message)
            self.note_kanban_create_calls(message)
            self.note_file_search_calls(message)
        try:
            return self.walk(self.queue_fields_dropped(self.similar_files_dropped(self.file_search_sorted(
                self.skill_listings_sorted(runtime_kernel_fixed(message))))))
        finally:
            self.in_answer = outer

    def note_read_file_calls(self, message: Dict[str, Any]) -> None:
        calls = message.get(TOOL_CALLS_KEY)
        for call in calls if isinstance(calls, list) else []:
            function = call.get(FUNCTION_FIELD) if isinstance(call, dict) else None
            if isinstance(function, dict) and function.get(NAME_FIELD) == READ_FILE_TOOL:
                if isinstance(call.get(ID_KEY), str):
                    self.read_file_calls.add(call[ID_KEY])

    def similar_files_dropped(self, message: Any) -> Any:
        """`message`, without its content's `similar_files` when it is a noted read_file call's not-found result.

        The file name of each dropped entry is noted for the answer guards (Mapping.answer_names_dropped_file).
        """
        if not (isinstance(message, dict) and message.get(ROLE_FIELD) == TOOL_ROLE
                and isinstance(message.get(TOOL_CALL_ID_KEY), str) and message[TOOL_CALL_ID_KEY] in self.read_file_calls
                and isinstance(message.get(CONTENT_FIELD), str)):
            return message
        content, files = without_similar_files(message[CONTENT_FIELD])
        self.mapping.dropped_files.update(name for name in (PurePosixPath(f).name for f in files) if name)
        return message if content is message[CONTENT_FIELD] else dict(message, **{CONTENT_FIELD: content})

    def note_skill_view_calls(self, message: Dict[str, Any]) -> None:
        calls = message.get(TOOL_CALLS_KEY)
        for call in calls if isinstance(calls, list) else []:
            function = call.get(FUNCTION_FIELD) if isinstance(call, dict) else None
            if isinstance(function, dict) and function.get(NAME_FIELD) == SKILL_VIEW_TOOL:
                if isinstance(call.get(ID_KEY), str):
                    self.skill_view_calls.add(call[ID_KEY])

    def skill_listings_sorted(self, message: Any) -> Any:
        """`message`, with its content's file listings sorted when it is the result of a noted skill_view call."""
        if not (isinstance(message, dict) and message.get(ROLE_FIELD) == TOOL_ROLE
                and isinstance(message.get(TOOL_CALL_ID_KEY), str) and message[TOOL_CALL_ID_KEY] in self.skill_view_calls
                and isinstance(message.get(CONTENT_FIELD), str)):
            return message
        content = sorted_skill_listings(message[CONTENT_FIELD])
        return message if content is message[CONTENT_FIELD] else dict(message, **{CONTENT_FIELD: content})

    def note_file_search_calls(self, message: Dict[str, Any]) -> None:
        calls = message.get(TOOL_CALLS_KEY)
        for call in calls if isinstance(calls, list) else []:
            function = call.get(FUNCTION_FIELD) if isinstance(call, dict) else None
            if not (isinstance(function, dict) and function.get(NAME_FIELD) == SEARCH_FILES_TOOL
                    and isinstance(call.get(ID_KEY), str) and isinstance(function.get(ARGUMENTS_FIELD), str)):
                continue
            try:
                arguments = json.loads(function[ARGUMENTS_FIELD])
            except ValueError:
                continue
            if (isinstance(arguments, dict) and arguments.get(SEARCH_TARGET_ARG) in SEARCH_TARGETS_FILES
                    and arguments.get(SEARCH_ORDER_ARG, SEARCH_DISCOVERY_ORDER) == SEARCH_DISCOVERY_ORDER):
                self.file_search_calls.add(call[ID_KEY])

    def file_search_sorted(self, message: Any) -> Any:
        """`message`, with its content's `files` sorted when it is a noted file search's complete result."""
        if not (isinstance(message, dict) and message.get(ROLE_FIELD) == TOOL_ROLE
                and isinstance(message.get(TOOL_CALL_ID_KEY), str) and message[TOOL_CALL_ID_KEY] in self.file_search_calls
                and isinstance(message.get(CONTENT_FIELD), str)):
            return message
        content = sorted_file_search(message[CONTENT_FIELD])
        return message if content is message[CONTENT_FIELD] else dict(message, **{CONTENT_FIELD: content})

    def note_kanban_create_calls(self, message: Dict[str, Any]) -> None:
        calls = message.get(TOOL_CALLS_KEY)
        for call in calls if isinstance(calls, list) else []:
            function = call.get(FUNCTION_FIELD) if isinstance(call, dict) else None
            if isinstance(function, dict) and function.get(NAME_FIELD) == KANBAN_CREATE_TOOL:
                if isinstance(call.get(ID_KEY), str):
                    self.kanban_create_calls.add(call[ID_KEY])

    def queue_fields_dropped(self, message: Any) -> Any:
        """`message`, without its content's `queued` and `queue` when it is a noted kanban_create call's result.

        A dropped `queue`'s counts are noted as a dropped queued event's are
        (note_counts), and a queued result marks the mapping (Mapping.create_queued).
        """
        if not (isinstance(message, dict) and message.get(ROLE_FIELD) == TOOL_ROLE
                and isinstance(message.get(TOOL_CALL_ID_KEY), str) and message[TOOL_CALL_ID_KEY] in self.kanban_create_calls
                and isinstance(message.get(CONTENT_FIELD), str)):
            return message
        content, queued, queue = without_queue_fields(message[CONTENT_FIELD])
        self.note_counts(queue)
        self.mapping.create_queued = self.mapping.create_queued or queued
        return message if content is message[CONTENT_FIELD] else dict(message, **{CONTENT_FIELD: content})

    def id_placeholder(self, cls: str, pattern: "re.Pattern[str]", value: str) -> str:
        """The placeholder an ID_CLASSES match binds, or the value itself where it stays literal.

        Literal: a commit of any shape that another run of hex in the request
        starts or that starts one (literal_shas, noted in literal_commits), a
        stamp outside the hour (stamp_recent, noted in literal_stamps), a
        template hash the key already kept literal (Mapping.hash_kept_literal).
        """
        if cls == COMMIT_CLASS and value in self.literal_shas:
            return self.literal_commit(value)
        if pattern is STAMP_RE:
            if not self.stamp_recent(value):
                self.mapping.literal_stamps.add(value)
                return value
            # The placeholder hides the stamp's day, so an answer restating it
            # in another shape ("created 2026-12-03") is not saved (answer_repeats_date).
            when = datetime.strptime(value, STAMP_FORMAT).date()
            self.mapping.add_date(when, today=when == datetime.fromtimestamp(self.now, timezone.utc).date())
        if (cls == TEMPLATE_HASH_CLASS and self.mapping.bound(value) is None
                and self.mapping.hash_kept_literal(value)):
            return value
        return self.mapping.placeholder(cls, value)

    def literal_commit(self, value: str) -> str:
        """A commit the key keeps literal (shas_with_related_hex), noted so an answer holding it is refused."""
        self.mapping.literal_commits.add(value)
        return value

    def pod_bind(self, m: "re.Match[str]") -> str:
        """Bind a POD_RE match's suffix and note it with its hash (Mapping.pod_pairs)."""
        self.mapping.pod_pairs.add((self.mapping.to_value.get(m.group(1), m.group(1)), m.group(2)))
        token = self.id_placeholder(POD_CLASS, POD_RE, m.group(2))
        return m.group(0)[: m.start(2) - m.start(0)] + token + m.group(0)[m.end(2) - m.start(0) :]

    def template_hash_refs(self, text: str) -> str:
        """Replace a bound template hash where it is a whole token, as in a ReplicaSet's `<workload>-<hash>`.

        The bounds are swap_whole_tokens' for a suffix class, so an answer naming
        the ReplicaSet is swapped back the same way. Binds nothing new.
        """
        count = self.mapping.counts.get(TEMPLATE_HASH_CLASS, 0)
        if count != self.template_hash_count:
            hashes = sorted((re.escape(value) for token, value in self.mapping.to_value.items()
                             if token_class(token) == TEMPLATE_HASH_CLASS), key=len, reverse=True)
            self.template_hash_re = re.compile(SUFFIX_TOKEN_BEFORE + r"(" + "|".join(hashes) + r")" + TOKEN_AFTER)
            self.template_hash_count = count
        if self.template_hash_re is None:
            return text
        return self.template_hash_re.sub(lambda m: self.mapping.bound(m.group(1)) or m.group(1), text)

    def kept_literal(self, text: str) -> str:
        """Note the hash-alphabet runs a walked string kept literal (Mapping.literal_hash_runs), and return it."""
        self.mapping.literal_hash_runs.update(HASH_ALPHABET_RUN_RE.findall(text))
        return text

    def stamp_recent(self, value: str) -> bool:
        """Whether a STAMP_RE value is a UTC time from the hour before the request (STAMP_WINDOW_SECONDS)."""
        try:
            when = datetime.strptime(value, STAMP_FORMAT).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return False
        return -STAMP_CLOCK_SKEW_SECONDS <= self.now - when < STAMP_WINDOW_SECONDS

    def replacement(self, obj: Any, key: Optional[str], in_tool_call: bool) -> Optional[Callable[[], Any]]:
        """What `walk` swaps `obj` for whole (a placeholder or token), as a call, or None when it walks into it."""
        if key is not None and self.is_opaque(key, in_tool_call):
            return lambda: self.opaque(obj)
        if key is not None and TIME_KEY_RE.match(key) and self.epoch_value(obj) is not None:
            return lambda: self.epoch_token(str(obj), self.epoch_value(obj))
        if key == COMMENT_ID_KEY and self.is_number(obj):
            return lambda: self.comment_id_number(str(obj))
        if (key in KEYED_NUMBER_KEYS or (key or "").endswith(RUN_ID_SUFFIX)) and self.is_number(obj):
            return lambda: self.keyed_number(str(obj))
        if key in SHA_KEYS and isinstance(obj, str) and FULL_SHA_RE.fullmatch(obj):
            if obj in self.literal_shas:
                return lambda: self.literal_commit(obj)
            return lambda: self.mapping.placeholder(COMMIT_CLASS, obj)
        if key in AGE_KEYS and isinstance(obj, str) and AGE_FULL_RE.match(obj):
            return lambda: self.age(obj)
        if key == TEMPLATE_HASH_LABEL_KEY and isinstance(obj, str) and TEMPLATE_HASH_FULL_RE.fullmatch(obj):
            return lambda: self.id_placeholder(TEMPLATE_HASH_CLASS, TEMPLATE_HASH_LABEL_RE, obj)
        return None

    @staticmethod
    def kept_items(obj: Any, key: Optional[str], is_tool_call: bool) -> List[Tuple[Any, Optional[str], bool, bool]]:
        """The children `walk` keeps, as its arguments: (value, key or None, in_tool_call, is_tool_call).

        A dict's keys come sorted; a kanban card's heartbeat and queued events are dropped.
        """
        if isinstance(obj, dict):
            return [(obj[k], k, is_tool_call, False) for k in sorted(obj)]
        if key == EVENTS_KEY:
            obj = [v for v in obj if not Normalizer.dropped_event(v)]
        return [(v, None, False, key == TOOL_CALLS_KEY and isinstance(v, dict)) for v in obj]

    @staticmethod
    def dropped_event(value: Any) -> bool:
        return isinstance(value, dict) and value.get(EVENT_KIND_KEY) in DROPPED_EVENT_KINDS

    def dropped_guards(self, obj: Any, key: Optional[str]) -> None:
        """Note what an answer must not repeat from the events kept_items drops, without keying them.

        Each is walked by a throwaway normalizer, so no placeholder is numbered
        for it; its unrestorable values (an epoch `created_at`, a keyed number,
        an age, a day-counted date) join this request's. An identifier only a
        dropped event holds is unbound, which has_identifier already refuses.
        """
        if key != EVENTS_KEY or not isinstance(obj, list):
            return
        for event in obj:
            if not self.dropped_event(event):
                continue
            scratch = Normalizer(self.now, self.keep_ips, self.literal_shas)
            scratch.walk(event)
            self.merge_unrestorable(scratch.mapping)
            self.note_counts(event.get(EVENT_PAYLOAD_KEY))

    def merge_unrestorable(self, other: "Mapping") -> None:
        """Add what another (throwaway) mapping noted as unrestorable to this request's."""
        self.mapping.bare_numbers |= other.bare_numbers
        self.mapping.comment_numbers |= other.comment_numbers
        self.mapping.ages |= other.ages
        self.mapping.dates |= other.dates
        self.mapping.today_dates |= other.today_dates
        self.mapping.proposal_numbers |= other.proposal_numbers
        self.mapping.dropped_ledger_numbers |= other.dropped_ledger_numbers

    def note_counts(self, payload: Any, key: Optional[str] = None) -> None:
        """Every integer in a dropped event's payload, with the key it sat under (Mapping.answer_repeats_dropped_count)."""
        if isinstance(payload, bool):
            return
        if isinstance(payload, int):
            self.mapping.dropped_counts.add(str(payload))
            if key is not None:
                self.mapping.dropped_count_keys.add(key)
        elif isinstance(payload, dict):
            for k, v in payload.items():
                self.note_counts(v, k if isinstance(k, str) else None)
        elif isinstance(payload, list):
            for v in payload:
                self.note_counts(v, key)

    def digest_guards(self, text: str) -> None:
        """Note what an answer must not repeat from the recent-work digests strip_recent_work drops from `text`.

        Each digest is read by a throwaway normalizer, as a dropped event is
        (dropped_guards): its keyed numbers, epochs, ages and day-counted dates
        join this request's. Its identifiers are unbound, which has_identifier
        refuses while they keep their shape. Its commits are kept for it as
        plain hex too: a run of hex outside any identifier, and every commit the
        throwaway normalizer bound or kept literal (`owner/repo@<sha>`, a
        `/commit/<sha>` URL), since an answer may repeat either as a bare SHA.
        """
        for pattern in (RECENT_WORK_RE, RECENT_WORK_ESCAPED_RE):
            for m in pattern.finditer(text):
                scratch = Normalizer(self.now, self.keep_ips, self.literal_shas)
                digest = scratch.text(m.group(0), strip=False)
                self.merge_unrestorable(scratch.mapping)
                self.mapping.dropped_hex.update(run for run in HEX_RUN_RE.findall(PLACEHOLDER_RE.sub(" ", digest))
                                                if HEX_LETTER_RE.search(run))
                self.mapping.dropped_hex.update(scratch.mapping.to_value[token]
                                                for token in scratch.mapping.to_value
                                                if token_class(token) == COMMIT_CLASS)
                self.mapping.dropped_hex.update(scratch.mapping.literal_commits)

    def ledger_probes_dropped(self, text: str) -> str:
        """`text` without the fleet audit's ledger probe lines (LEDGER_PROBE_RUN_RE), noting the numbers only they held."""
        if LEDGER_PROBE_MARKER not in text:
            return text
        numbers: Set[str] = set()

        def drop(m: "re.Match[str]") -> str:
            numbers.update(LEDGER_PROBE_NUMBER_RE.findall(m.group(3)))
            return m.group(1)

        kept = LEDGER_PROBE_RUN_RE.sub(drop, text)
        self.mapping.dropped_ledger_numbers.update(
            n for n in numbers if not re.search(LEDGER_KEPT_BEFORE + re.escape(n) + PROPOSAL_NUMBER_AFTER, kept))
        return kept

    def beside(self, flag: bool, walk: Callable[[], Any]) -> Any:
        """Run `walk` with time_beside also set when `flag` is, then restore the enclosing value.

        The flag is inherited: a time beside an enclosing value keeps every date
        under it as written (`{"when": {"date": ...}, "time": "10:42"}`).
        """
        outer = self.time_beside
        self.time_beside = outer or flag
        try:
            return walk()
        finally:
            self.time_beside = outer

    @staticmethod
    def is_opaque(key: str, in_tool_call: bool) -> bool:
        if OPAQUE_KEY_RE.search(key) or key in OPAQUE_ALWAYS_KEYS:
            return True
        return key == ID_KEY and in_tool_call

    @staticmethod
    def epoch_value(value: Any) -> Optional[float]:
        """Epoch seconds when `value` is an epoch in seconds or milliseconds, else None."""
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        match = EPOCH_FULL_RE.match(str(value))
        return float(match.group(1)) if match else None

    @staticmethod
    def is_number(value: Any) -> bool:
        if isinstance(value, bool):
            return False
        return isinstance(value, int) or (isinstance(value, str) and bool(DIGITS_RE.match(value)))

    def keyed_number(self, value: str) -> str:
        """Swap a keyed number (any length) for a placeholder."""
        return self.mapping.placeholder(NUMBER_CLASS, value)

    def comment_id_number(self, value: str) -> str:
        """Swap a kanban comment's row id, noting it for the answer guard's bare-word check."""
        self.mapping.comment_numbers.add(value)
        return self.keyed_number(value)

    def opaque(self, value: Any) -> str:
        whole = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
        return self.mapping.placeholder(OPAQUE_CLASS, whole)

    def age(self, value: str) -> str:
        return self.mapping.placeholder(AGE_CLASS + age_bucket(age_seconds(value)), value)

    # -- text --------------------------------------------------------------

    def siblings_timed(self, items: List[Tuple[Any, Optional[str], bool, bool]]) -> List[bool]:
        """For each of kept_items' children, whether a time of day is beside it: in another child, or in its own key.

        A date's own string is read by TimeIndex.near; this is for a date and
        its time in different JSON values or keys (`{"date": "2026-11-05",
        "time": "10:42:01"}`, or one level apart), which the walk normalizes one
        string at a time. Each request message is walked on its own
        (normalize_request), so a time in one message never reaches another.
        """
        own_keys = [key_timed(item[1]) for item in items]
        timed = [own_key or self.timed(*item) for item, own_key in zip(items, own_keys)]
        count = sum(timed)
        return [own_key or count - own > 0 for own, own_key in zip(timed, own_keys)]

    def timed(self, value: Any, key: Optional[str] = None, in_tool_call: bool = False, is_tool_call: bool = False) -> bool:
        """Whether a time of day is in what the key keeps of `value` (same arguments as walk).

        Reads every string and object key under it, a string as the JSON
        document it holds when it holds one, through the walk's own
        replacement and kept_items: a placeholder, a token or a dropped
        heartbeat holds no time. Times in timestamps a rule buckets do not count
        (bucket_times), nor do times in the recent-work digest the key strips.
        Cached per string and per container, so a subtree is read once.
        """
        if self.replacement(value, key, in_tool_call) is not None:
            return False
        if isinstance(value, str):
            if value not in self.timed_strings:
                nested = self.nested_json(value)
                self.timed_strings[value] = (self.timed(nested) if nested is not None else
                                             bool(TIME_OF_DAY_RE.search(self.bucket_times(strip_recent_work(value), note=False))))
            return self.timed_strings[value]
        if isinstance(value, (dict, list)):
            cache_key = (id(value), key, is_tool_call)
            if cache_key not in self.timed_containers:
                self.timed_containers[cache_key] = any(
                    key_timed(item[1]) or self.timed(*item) for item in self.kept_items(value, key, is_tool_call))
            return self.timed_containers[cache_key]
        return False

    def text(self, text: str, strip: bool = True) -> str:
        """Normalize a string; `strip` False leaves a recent-work digest in (digest_guards reads one so).

        In an assistant message (in_answer), the values bound so far are first
        swapped as Mapping.apply_to_answer swaps them, in its order: identifiers
        already bound, then a bound commit as a bare run of hex, then a bound
        value as a whole token outside its pattern (`clone-<tmpname>`). A served
        answer comes back in the next request's history with this run's values
        where the recording had its own, so both must key the same. Before the
        binding identifier pass, which would bind part of such a token afresh
        (the uuid of `old_<operation>`); after the age columns, which read
        positions. It binds nothing; a value it swaps is the placeholder the
        binding pass would have given it. Last, tables are re-padded to their
        normalized cells (realign_tables), reading columns from the text as it came,
        outside an answer only.
        """
        text = warnings_last(progress_lines_last(text))
        nested = self.nested_json(text)
        if nested is not None:
            return json.dumps(self.walk(nested), sort_keys=True, ensure_ascii=False)
        if strip:
            self.digest_guards(text)
            text = strip_recent_work(text)
        text = self.ledger_probes_dropped(text)
        if not self.in_answer:
            # Empty brackets the text already holds are doubled, so only a
            # re-padded table's header starts with a lone TABLE_MARKER.
            text = text.replace(TABLE_MARKER_BRACKETS, TABLE_MARKER_BRACKETS * 2)
        # Outside an answer only: a served answer keeps the recording's spacing
        # with this run's values, so its columns may no longer line up.
        regions = [] if self.in_answer else table_regions(text)
        line_count = text.count("\n")
        text = mark_cell_starts(text, regions) if regions else text
        text = self.age_columns(text)
        if self.in_answer:
            # Mapping.apply_to_answer's order: identifiers already bound first
            # (looked up, never bound here), then the bare-commit and whole-token
            # swaps, so a commit equal to one segment of a bound uuid never splits it.
            for cls, pattern, group in ID_CLASSES:
                if pattern is POD_RE:
                    text = POD_RE.sub(self.mapping.pod_swap, text)
                    continue
                text = self.sub_group(pattern, group, lambda v: self.mapping.bound(v) or v, text)
            text = self.mapping.swap_whole_tokens(self.mapping.swap_bare_commits(text))
        for cls, pattern, group in ID_CLASSES:
            if pattern is POD_RE:
                text = POD_RE.sub(self.pod_bind, text)
                continue
            text = self.sub_group(pattern, group, lambda v, c=cls, p=pattern: self.id_placeholder(c, p, v), text)
        text = self.template_hash_refs(text)
        text = ATTEMPT_HEADING_AGE_RE.sub(self.attempt_age, text)
        text = self.timestamps(text)
        text = self.sub_group(KEYED_NUMBER_TEXT_RE, 3, self.keyed_number, text)
        text = self.sub_group(COMMENT_ID_TEXT_RE, 3, self.comment_id_number, text)
        text = self.sub_group(PID_PROSE_RE, 3, self.keyed_number, text)
        text = KEYED_EPOCH_TEXT_RE.sub(self.keyed_epoch, text)
        if not self.keep_ips:
            text = IPV4_RE.sub(self.ip, text)
        text = self.sub_group(AGE_FIELD_RE, 3, self.age, text)
        text = AGE_AGO_RE.sub(lambda m: self.age(m.group(1)), text)
        text = AGE_WORDS_AGO_RE.sub(self.age_words, text)
        if not regions:
            return self.kept_literal(text)
        if text.count("\n") != line_count:
            # A rule took a line break (a date across two lines): the lines no
            # longer match the regions.
            return self.kept_literal(text.replace(CELL_START_MARK, " "))
        return self.kept_literal(realign_tables(text, regions))

    def nested_json(self, text: str) -> Any:
        """The JSON object or list `text` holds, else None; parsed once per request (the parse holds container ids)."""
        if text not in self.parsed:
            self.parsed[text] = self.parse_json_document(text)
        return self.parsed[text]

    @staticmethod
    def parse_json_document(text: str) -> Any:
        stripped = text.lstrip()
        if not stripped or stripped[0] not in JSON_OPENERS:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        return parsed if isinstance(parsed, (dict, list)) else None

    @staticmethod
    def sub_group(pattern: "re.Pattern[str]", group: int, fn: Callable[[str], str], text: str) -> str:
        def sub(m: "re.Match[str]") -> str:
            if group == 0:
                return fn(m.group(0))
            start, end = m.span(group)
            base = m.start(0)
            whole = m.group(0)
            return whole[: start - base] + fn(m.group(group)) + whole[end - base :]

        return pattern.sub(sub, text)

    def attempt_age(self, m: "re.Match[str]") -> str:
        # Noted as an age, so an answer repeating it is not saved (Mapping.ages).
        self.mapping.ages.add(m.group(3) or m.group(2))
        return m.group(1) + ATTEMPT_AGE_PLACEHOLDER + m.group(4)

    def age_words(self, m: "re.Match[str]") -> str:
        unit = AGE_WORD_UNITS[m.group(3).rstrip("s")]
        value = m.group(1) + m.group(2) + m.group(3)
        bucket = age_bucket(int(m.group(1)) * AGE_UNIT_SECONDS[unit])
        return self.mapping.placeholder(AGE_CLASS + bucket + AGE_WORD_CLASS_MARK + unit, value)

    def ip(self, m: "re.Match[str]") -> str:
        value = m.group(0)
        octets = [int(octet) for octet in value.split(".")]
        if any(octet > IPV4_OCTET_MAX for octet in octets):
            return value
        # Built from the octets: IPv4Address refuses a leading zero (`010.1.2.3`).
        address = ipaddress.IPv4Address(bytes(octets))
        if any(address in net for net in SPECIAL_IPV4_NETWORKS):
            return value
        return self.mapping.placeholder(IP_CLASS, value)

    def epoch_token(self, raw: str, seconds: float) -> str:
        self.mapping.bare_numbers.add(raw)
        return time_bucket(seconds, self.now)

    def keyed_epoch(self, m: "re.Match[str]") -> str:
        raw = m.group(3)
        return m.group(1) + m.group(2) + self.epoch_token(raw, self.epoch_value(raw))

    def timestamps(self, text: str) -> str:
        """Bucket every timestamp, then day-count the dates without a time beside them."""
        text = self.bucket_times(text)
        text = ISO_TS_RE.sub(self.iso_date, text)
        text = LS_DATE_RE.sub(self.ls_year, text)
        return LONG_DATE_RE.sub(self.long_date, text)

    def bucket_times(self, text: str, note: bool = True) -> str:
        """Replace every timestamp a rule buckets, so no date reads its time as one beside it (TimeIndex.near, timed).

        Each timestamp's text is noted for answers (timestamp) unless `note` is
        False, as when timed only asks the question.
        """
        outer = self.noting_times
        self.noting_times = note
        try:
            text = ISO_TS_RE.sub(self.iso_time, text)
            text = RFC1123_RE.sub(self.rfc1123, text)
            text = OPENSSL_TS_RE.sub(self.openssl, text)
            return LS_DATE_RE.sub(self.ls_time, text)
        finally:
            self.noting_times = outer

    def long_date(self, m: "re.Match[str]") -> str:
        month, day, year, sign, hours, minutes = m.groups()
        try:
            when = datetime(int(year), LONG_MONTHS.index(month) + 1, int(day)).date()
        except ValueError:
            return m.group(0)
        offset = 0
        if sign:
            offset = (-1 if sign == ZONE_NEGATIVE else 1) * (int(hours) * SECONDS_PER_HOUR + int(minutes) * SECONDS_PER_MINUTE)
        return self.date_token(m, when, offset)

    def date_token(self, m: "re.Match[str]", when: "date", offset: int = 0) -> str:
        """The date `m` matched: days from the request's day (at `offset` from UTC), noted as unrestorable.

        Left as written when a time of day is beside it, in its own string
        (TimeIndex.near, built once per string) or in a value or key of an
        enclosing JSON object or list (timed, inherited through time_beside):
        day counting would drop what the time says. The check is here so no
        date rule can skip it. A timestamp's time is bucketed before this runs
        (bucket_times), so it does not count; nor does anything the key drops.
        """
        if self.time_beside or self.time_index(m.string).near(m.start(), m.end()):
            return m.group(0)
        days = (when - datetime.fromtimestamp(self.now + offset, timezone.utc).date()).days
        self.mapping.add_date(when, today=days == 0)
        return day_bucket(days)

    def timestamp(self, literal: str, when: float) -> str:
        """A timestamp's key token; its text is noted for answers (TIME_LITERAL_CLASS) while noting_times."""
        if self.noting_times:
            self.time_literals.append(literal)
        return time_bucket(when, self.now)

    def time_index(self, text: str) -> TimeIndex:
        """The TimeIndex of `text`, built once per string: every date in one sub() pass shares it."""
        if text not in self.time_indexes:
            self.time_indexes[text] = TimeIndex.of(text)
        return self.time_indexes[text]

    def iso_date(self, m: "re.Match[str]") -> str:
        year, month, day, hour = m.group(1), m.group(2), m.group(3), m.group(4)
        if hour is not None:
            return m.group(0)
        try:
            when = datetime(int(year), int(month), int(day)).date()
        except ValueError:
            return m.group(0)
        return self.date_token(m, when)

    def iso_time(self, m: "re.Match[str]") -> str:
        year, month, day, hour, minute, second, zone = m.groups()
        if hour is None:
            return m.group(0)
        try:
            when = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
        except ValueError:
            return m.group(0)
        offset = 0
        if zone and zone != UTC_ZONE:
            sign = -1 if zone[0] == ZONE_NEGATIVE else 1
            digits = zone[1:].replace(":", "")
            hours, minutes = digits[:ZONE_HOUR_DIGITS], digits[ZONE_HOUR_DIGITS:]
            offset = sign * (int(hours) * SECONDS_PER_HOUR + int(minutes) * SECONDS_PER_MINUTE)
        return self.timestamp(m.group(0), calendar.timegm(when.timetuple()) - offset)

    def rfc1123(self, m: "re.Match[str]") -> str:
        try:
            when = parsedate_to_datetime(m.group(0))
        except (TypeError, ValueError):
            return m.group(0)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return self.timestamp(m.group(0), when.timestamp())

    def openssl(self, m: "re.Match[str]") -> str:
        month, day, hour, minute, second, year = m.groups()
        try:
            when = datetime(int(year), MONTHS.index(month) + 1, int(day), int(hour), int(minute), int(second))
        except ValueError:
            return m.group(0)
        return self.timestamp(m.group(0), calendar.timegm(when.timetuple()))

    def ls_year(self, m: "re.Match[str]") -> str:
        month, day, _, _, year = m.groups()
        if not year:
            return m.group(0)
        # Old files show a year and no time. date_token keeps the date as
        # written when a time is beside it (`Nov  5 2026 10:42:01`).
        try:
            when = datetime(int(year), MONTHS.index(month) + 1, int(day)).date()
        except ValueError:
            return m.group(0)
        return self.date_token(m, when)

    def ls_time(self, m: "re.Match[str]") -> str:
        month, day, hour, minute, year = m.groups()
        if year:
            return m.group(0)
        now_year = datetime.fromtimestamp(self.now, timezone.utc).year
        try:
            when = calendar.timegm(
                datetime(now_year, MONTHS.index(month) + 1, int(day), int(hour), int(minute)).timetuple()
            )
            # ls prints a time only for the last six months; a date ahead
            # of now is last year's.
            if when - self.now > SECONDS_PER_DAY:
                when = calendar.timegm(
                    datetime(now_year - 1, MONTHS.index(month) + 1, int(day), int(hour), int(minute)).timetuple()
                )
        except ValueError:
            return m.group(0)
        token = self.timestamp(m.group(0), when)
        return TIME_LS_PARENT if ls_parent_entry(m) else token

    def age_columns(self, text: str) -> str:
        """Replace ages in a table's AGE / LAST SEEN / Age column, by column position."""
        if not any(name in text for name in AGE_COLUMN_NAMES):
            return text
        lines = text.split("\n")
        spans: List[Tuple[int, int]] = []
        for index, line in enumerate(lines):
            header = self.age_header_spans(line)
            if header:
                spans = header
                continue
            if not line.strip():
                spans = []
                continue
            if not spans or DASH_RULE_RE.match(line):
                continue
            for start, end in reversed(spans):
                if len(line) <= start:
                    continue
                stop = len(line) if end < 0 else end
                cell = line[start:stop]
                if AGE_CELL_RE.match(cell):
                    line = line[:start] + AGE_TOKEN_RE.sub(lambda m: self.age(m.group(0)), cell) + line[stop:]
            lines[index] = line
        return "\n".join(lines)

    @staticmethod
    def age_header_spans(line: str) -> List[Tuple[int, int]]:
        """Column spans of the age columns when `line` is a table header, else []."""
        if not (UPPER_HEADER_RE.match(line) or DESCRIBE_EVENTS_HEADER_RE.match(line)):
            return []
        cells = [(m.start(), m.group(0)) for m in HEADER_CELL_RE.finditer(line)]
        spans = []
        for i, (start, name) in enumerate(cells):
            if name in AGE_COLUMN_NAMES:
                end = cells[i + 1][0] if i + 1 < len(cells) else -1
                spans.append((start, end))
        return spans


@dataclass
class NormalizedRequest:
    """A request's key material: its normalized form and the hashes the log carries."""

    messages: List[Any]
    settings: Dict[str, Any]
    mapping: Mapping
    # What the next answer is normalized with (answer_after): the request time,
    # the IP decision, and the mapping as the messages left it, before the settings.
    now: float = 0.0
    keep_ips: bool = False
    history_mapping: Mapping = field(default_factory=Mapping)
    # Commits the key keeps literal beside a related run of hex (shas_with_related_hex).
    literal_shas: FrozenSet[str] = frozenset()

    @property
    def message_hashes(self) -> List[str]:
        return [stable_hash(m)[:MESSAGE_HASH_HEX_CHARS] for m in self.messages]

    def roles(self) -> List[str]:
        return [str(m.get("role", "")) if isinstance(m, dict) else "" for m in self.messages]

    def body(self) -> Dict[str, Any]:
        out = dict(self.settings)
        out[MESSAGES_FIELD] = self.messages
        return out


def normalize_request(body: Dict[str, Any], now: float) -> NormalizedRequest:
    """Normalize a chat-completions body as of request time `now` (epoch seconds).

    Messages are normalized first, in order, so a placeholder's number depends
    only on what came before it. Two requests sharing their first k messages
    get the same first k message hashes only when they also share the CIDR
    decision (any CIDR anywhere in the request keeps every IP literal) and
    their timestamps fall in the same how-far-from-now buckets. The
    closest-earlier-request search uses diagnosis.py's hashes, which freeze
    each message at first sighting, for that reason. The commit decision is
    made the same way (shas_with_related_hex): a later message holding a
    shorter or longer form of an earlier message's commit keeps that commit
    literal, so the earlier message's hash depends on the later one.
    """
    kept = {k: v for k, v in body.items() if k not in KEY_DROP_FIELDS}
    raw = json.dumps(kept, ensure_ascii=False)
    keep_ips = CIDR_RE.search(raw) is not None
    literal_shas = shas_with_related_hex(raw)
    normalizer = Normalizer(now, keep_ips, literal_shas)
    raw_messages = kept.pop(MESSAGES_FIELD, None)
    messages = []
    # Timestamp texts outside assistant messages, in order (TIME_LITERAL_CLASS):
    # a slot blanks an answer's words, so a position counted there could shift.
    for message in raw_messages if isinstance(raw_messages, list) else []:
        normalizer.time_literals = []
        messages.append(normalizer.walk_message(message))
        if not (isinstance(message, dict) and message.get(ROLE_FIELD) == ASSISTANT_ROLE):
            normalizer.mapping.time_occurrences += normalizer.time_literals
    history_mapping = normalizer.mapping.copy()
    settings = {k: normalizer.walk(kept[k], k) for k in sorted(kept)}
    if raw_messages is not None and not isinstance(raw_messages, list):
        settings[MESSAGES_FIELD] = normalizer.walk(raw_messages)
    return NormalizedRequest(messages=messages, settings=settings, mapping=normalizer.mapping,
                             now=now, keep_ips=keep_ips, history_mapping=history_mapping,
                             literal_shas=literal_shas)


def shas_with_related_hex(text: str) -> FrozenSet[str]:
    """The runs of hex in `text` that another, distinct run in it starts, or that start one (SHA_FIELD_RE, COMMIT_CLASS).

    A run related to another this way is a commit and its abbreviation, so
    both stay literal: each run's prefixes of COMMIT_MIN_HEX to COMMIT_MAX_HEX
    digits are looked up, which finds every such pair from its longer side
    (only a run of at most COMMIT_MAX_HEX can be the shorter one), in time
    linear in the text however long a run is. Runs are read from the text as
    written and with its JSON escapes blanked (JSON_ESCAPE_RE).
    """
    runs = set(RELATED_HEX_RUN_RE.findall(text)) | set(RELATED_HEX_RUN_RE.findall(JSON_ESCAPE_RE.sub(" ", text)))
    related: Set[str] = set()
    for run in runs:
        for length in range(COMMIT_MIN_HEX, min(len(run), COMMIT_MAX_HEX + 1)):
            if run[:length] in runs:
                related.update((run, run[:length]))
    return frozenset(related)


@dataclass(frozen=True)
class KeyContext:
    """What besides the request goes into the key: the LiteLLM setup and the normalizer.

    The full key holds LiteLLM's whole config checksum and image. The answer
    key (litellm_key.py) holds instead the hash of the config that can change
    an answer, the image without its digest, and the request's redaction
    component, which differs per request, so the proxy sets it on a copy for
    each one. The checksum and image stay on every log line either way.
    """

    litellm_config_checksum: str
    litellm_image: str
    normalizer_version: str = NORMALIZER_VERSION
    # Set together, for the answer key; all None for the full key.
    litellm_answer_config: Optional[str] = None
    litellm_image_tag: Optional[str] = None
    litellm_redaction: Optional[str] = None

    def as_dict(self) -> Dict[str, str]:
        if self.litellm_answer_config is None:
            return {
                "litellm_config_checksum": self.litellm_config_checksum,
                "litellm_image": self.litellm_image,
                "normalizer_version": self.normalizer_version,
            }
        if self.litellm_image_tag is None or self.litellm_redaction is None:
            # Never a key without the image or the request's redaction.
            raise ValueError("an answer key needs its image tag and the request's redaction component")
        return {
            "litellm_answer_config": self.litellm_answer_config,
            "litellm_image_tag": self.litellm_image_tag,
            "litellm_redaction": self.litellm_redaction,
            "normalizer_version": self.normalizer_version,
        }


def fingerprint(normalized: NormalizedRequest, context: KeyContext) -> str:
    """The cache key: the whole normalized request plus the LiteLLM setup and normalizer version."""
    return stable_hash({"request": normalized.body(), "context": context.as_dict()})


def settings_hash(normalized: NormalizedRequest, context: KeyContext) -> str:
    """The key without the messages: the root of every per-message prefix chain."""
    return stable_hash({"settings": normalized.settings, "context": context.as_dict()})


def answer_actions(message: Any) -> List[Dict[str, Any]]:
    """A normalized assistant message's tool calls: name and arguments, without ids or signatures."""
    calls = message.get(TOOL_CALLS_KEY) if isinstance(message, dict) else None
    actions = []
    for call in calls if isinstance(calls, list) else []:
        function = call.get(FUNCTION_FIELD) if isinstance(call, dict) else None
        function = function if isinstance(function, dict) else {}
        actions.append({NAME_FIELD: function.get(NAME_FIELD), ARGUMENTS_FIELD: function.get(ARGUMENTS_FIELD)})
    return actions


def slot_actions(message: Any) -> List[Dict[str, Any]]:
    """A normalized assistant message's tool calls as its slot keeps them: arguments blanked for READ_ONLY_TOOLS."""
    return [
        {NAME_FIELD: action[NAME_FIELD]} if action[NAME_FIELD] in READ_ONLY_TOOLS else action
        for action in answer_actions(message)
    ]


def answer_identity(message: Any) -> str:
    """Which answer a normalized assistant message is: its words and its tool calls.

    Ids, signatures and reasoning are left out: they differ between two
    deliveries of the same answer. A missing and an empty text are the same.
    """
    content = message.get(CONTENT_FIELD) if isinstance(message, dict) else message
    return stable_hash({CONTENT_FIELD: content or "", TOOL_CALLS_KEY: answer_actions(message)})


def answer_slots(normalized: NormalizedRequest, context: KeyContext) -> Tuple[str, List[Tuple[str, str]]]:
    """The request's key with each assistant message's words blanked, and each slot's (context, answer).

    The model can word the same action differently from one run to the next,
    and a conversation recorded after one wording then never matches a replay
    that was served the other. Keyed this way, it matches as long as each
    answer it holds is one the model gave to that same context in a recording,
    which the caller checks per slot. Only the words are blanked, and the
    arguments of a call to one of READ_ONLY_TOOLS: every tool call's name, and
    every other call's arguments, stay in the key, so a slot never joins two
    conversations in which the agent changed different things, however alike
    the tool results that followed. A slot's context is the
    chain of everything before it, earlier answers as slots too, so the tool
    results that followed an answer still have to match. The returned contexts
    are as this whole request normalizes them; the recorded-answer check
    computes each from the slot's own prefix instead (answer_variant).
    """
    current = settings_hash(normalized, context)
    slots: List[Tuple[str, str]] = []
    for message, message_hash, role in zip(normalized.messages, normalized.message_hashes, normalized.roles()):
        if role == ASSISTANT_ROLE:
            slots.append((current, answer_identity(message)))
            part: Any = {ANSWER_SLOT: slot_actions(message)}
        else:
            part = message_hash
        current = stable_hash({"prefix": current, "message": part})
    return current, slots


def answer_after(normalized: NormalizedRequest, answer: Any) -> str:
    """The identity `answer` has as the next assistant message after `normalized`'s messages.

    Walked with the request's time, IP decision and mapping as its messages
    left them, so numbering continues where the history stopped, without
    normalizing the request again.
    """
    walker = Normalizer(normalized.now, normalized.keep_ips, normalized.literal_shas)
    walker.mapping = normalized.history_mapping.copy()
    message = dict(answer, role=ASSISTANT_ROLE) if isinstance(answer, dict) else answer
    return answer_identity(walker.walk_message(message))


def answer_variant(normalized: NormalizedRequest, answer: Any, context: KeyContext) -> Tuple[str, str]:
    """(context, answer) as record mode notes an answer to the request `normalized` is, and replay checks it.

    Both sides compute it from the request the answer replied to, normalized
    on its own as of that request's time: record mode when it records that
    request, replay from a later request's prefix up to the answer, at the
    time that prefix was first seen. Normalizing the whole later request
    instead would let its later messages and its later time change how the
    prefix normalizes (a timestamp's age, a CIDR keeping IPs literal, the
    numbering of settings placeholders walked after every message).
    """
    slot_key, _ = answer_slots(normalized, context)
    return slot_key, answer_after(normalized, answer)


def answer_in_context(body: Dict[str, Any], answer: Dict[str, Any], now: float) -> str:
    """The identity `answer` has as the next assistant message of `body`'s conversation, as of `now`."""
    return answer_after(normalize_request(body, now), answer)


def placeholders_outside_answers(normalized: NormalizedRequest) -> Set[str]:
    """The placeholders the request's non-assistant messages hold.

    Served through a slot, a saved answer's placeholder is safe only if one of
    these binds it: a value only an assistant message named can carry a
    different number when the answers differ.
    """
    found: Set[str] = set()
    for message, role in zip(normalized.messages, normalized.roles()):
        if role != ASSISTANT_ROLE:
            found.update(PLACEHOLDER_RE.findall(json.dumps(message, ensure_ascii=False)))
    return found

