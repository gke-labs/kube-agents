"""The run's reads of the shell sandbox's scratch directory that it did not write (#9236).

Within one lease every repetition runs against the same shell sandbox pod, and
its ``/opt/data/scratch`` keeps what earlier repetitions wrote: the per-unit
release clears only the in-flight note and the chat report, and an audit's
own ``start`` only that audit's findings and manifests. A repetition can list
or read an earlier repetition's file and take it for its own. The defence
today is the per-run file names the skills dictate, which a check of names
alone cannot see being bypassed.

This module records each call, the front door's or a worker's, that reads or
lists a scratch path, and whether the run's own capture wrote that path
earlier. The harness writes the record as a sidecar beside ``results.json``
(``KUBE_AGENTS_SCRATCH_READS_FILE``).

Recorded, never scored. ``written_in_run`` is three-valued:

- ``true``: an earlier write in this capture (an earlier call, or earlier in
  the same command) named exactly this path;
- ``false``: the path is concrete and nothing in this capture wrote it, so it
  may be a file an earlier repetition left. It is not proof: a script the
  agent ran, or a worker whose capture had a gap, can write a path the
  capture does not show;
- ``null``: this record cannot tell. The read is a listing (it shows every
  file, the run's own or not), a pattern (``findings_*.json`` can match the
  run's file and an earlier run's alike), a path built from the shell
  (``fleet_versions_$(date +%s)_$$.json``), or a concrete path that only a
  write built that way could have produced.

How a call is read:

- a file tool (``read_file``, ``search_files``, ``glob``, ``grep``,
  ``list_dir`` and kin) reads the scratch paths in its path arguments
  (:data:`PATH_KEYS`); a write tool (``write_file``, ``patch`` and kin) writes
  them. A file's content is never read for paths;
- a shell call is read command by command. A path that is a redirect's
  target (``>``, ``>>``, ``>|``) is written. Otherwise the command's verb
  decides: ``tee``'s files, ``touch`` and ``mkdir``, ``sed -i``'s files, the
  last path of ``cp``, ``mv``, ``install``, ``rsync`` and ``git clone``, and
  the value of a long output flag (``--output``, ``--output-file``,
  ``--output-document``, ``--out``) of any command, of ``curl -o`` (combined
  short flags included) and of ``wget -O`` are written; ``rm``, ``rmdir`` and
  ``unlink`` neither read nor write; anything else is read. A path in a
  Python ``open(path, "w")`` (positional or ``mode=``, ``"a"`` and ``"x"``
  too) or ``Path(path).write_text`` (and ``write_bytes``, ``touch``,
  ``mkdir``, ``open`` for writing) is written. A path that is
  the directory itself, or ends with ``/``, is a listing;
- ``$FLEET_AUDIT_SCRATCH_DIR`` (the fleet-audit chat sweep's directory) is
  read as ``/opt/data/scratch/chat``; any other variable is left as written.

A heredoc's body is not read for operands, a leading ``NAME=value`` word is not
an operand, and a clipped file-tool call is read from the path arguments the
clip kept.

Known gaps, each of which can record a write as a read (``false``): a ``|`` or
``;`` inside quotes is taken for a separator; a wrapper or keyword before the
verb (``timeout``, ``env``, ``then``) is taken for the verb; a script's own
output flag (``inspect_repository.py clone --into``) or a write the command line
does not name (``audit_report.py draft``) is not seen. Not seen at all: a path
reached through ``cd`` and a relative name, a quoted path with a space in it,
or a Python write that names its path through a variable. ``written_in_run`` is
a reading of the command text, not of the directory.

Calls are taken in time order (their ``at``) when every call that names a
scratch path carries one, and in capture order otherwise; ``ordered_by`` says
which. Capture order puts the front door's calls before the workers', and a
parent's before its child's.

The record says whether the worker capture was whole, as
:mod:`kube_agents_bench.worker_memory` does: a ``worker_trajectory.GAP_ENTRY``
on the trajectory makes ``complete`` false and names the gaps.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
from typing import Any

from kube_agents_bench import worker_memory

#: The shell sandbox's scratch directory.
SCRATCH_DIR = "/opt/data/scratch"
#: The fleet-audit chat sweep's scratch directory, and the variable the skill
#: names it by (FLEET_AUDIT_SCRATCH_DIR). Quotes directly around the variable
#: go with it, so ``"$VAR"/x`` reads as one path.
FLEET_AUDIT_SCRATCH_DIR = SCRATCH_DIR + "/chat"
FLEET_AUDIT_SCRATCH_VAR_RE = re.compile(r"(['\"]?)\$\{?FLEET_AUDIT_SCRATCH_DIR\}?\1")
#: A shell expansion inside a path: ``$(...)``, ``$$``, ``${VAR}`` or ``$VAR``.
_EXPANSION = r"\$\([^()]*\)|\$\$|\$\{\w+\}|\$\w+"
#: A scratch path in text: the directory, ending there or followed by ``/``
#: and what follows up to a shell separator, a quote or whitespace, with any
#: shell expansion kept whole.
SCRATCH_PATH_RE = re.compile(
    re.escape(SCRATCH_DIR) + r"(?![^/\s'\"`;|&<>(),])(?:/(?:" + _EXPANSION + r"|[^\s'\"`;|&<>(),$])*)?"
)
_EXPANSION_RE = re.compile(_EXPANSION)
#: Tools that read the paths among their path arguments (Hermes, core-agent
#: and Claude Code names).
READ_TOOLS = frozenset(
    {"read_file", "search_files", "glob", "grep", "list_dir", "read_many_files", "view_file_outline", "Read", "Glob", "Grep"}
)
#: Tools that write the paths among their path arguments.
WRITE_TOOLS = frozenset({"write_file", "patch", "Write", "Edit"})
#: The argument keys a file tool names its paths by.
PATH_KEYS = frozenset({"path", "paths", "file_path", "dir_path", "directory", "filename"})
#: The harness's code tool that runs a Python program, not a shell command.
_EXECUTE_CODE_TOOL = "execute_code"
#: A worker's shell tools other than the harness's code tools, and the key
#: their command is under (core-agent's and Claude Code's names).
BASH_TOOLS = frozenset({"bash", "Bash"})
#: Where one shell command ends and the next begins.
_COMMAND_SEPARATOR_RE = re.compile(r"&&|\|\||(?<!>)\||[;\n]")
#: A redirect into the path that follows it.
_REDIRECT_RE = re.compile(r"(?:>\||>>|>)\s*['\"]?\Z")
#: Verbs whose path operands are all written.
WRITE_VERBS = frozenset({"tee", "touch", "mkdir"})
#: Verbs whose last path operand is written and the others read.
COPY_VERBS = frozenset({"cp", "mv", "install", "rsync"})
#: Verbs that neither read nor write the file's content.
REMOVE_VERBS = frozenset({"rm", "rmdir", "unlink"})
#: Long output flags, for any verb: the word after one (or its ``=`` value) is written.
LONG_OUTPUT_FLAGS = ("--output", "--output-file", "--output-document", "--out")
#: Short output flags, by the verb they belong to (``unzip -o`` is not one).
SHORT_OUTPUT_FLAGS = {"curl": ("-o",), "wget": ("-O",)}
#: A curl short-flag cluster ending in ``o`` (``-sSo``): the next word is written.
_CURL_CLUSTER_RE = re.compile(r"-[A-Za-z]*o\Z")
#: Python writes of a path: ``open('<path>', 'w')`` with the mode positional or
#: as ``mode=``, and ``Path('<path>')`` followed by ``.write_text``,
#: ``.write_bytes``, ``.touch``, ``.mkdir`` or an ``.open`` for writing.
_PY_WRITE_RES = (
    re.compile(r"open\(\s*['\"](?P<path>[^'\"]+)['\"](?:\s*,\s*['\"][wax]|[^)]*\bmode\s*=\s*['\"][wax])"),
    re.compile(
        r"Path\(\s*['\"](?P<path>[^'\"]+)['\"]\s*\)\s*\.\s*"
        r"(?:write_text|write_bytes|touch|mkdir|open\(\s*(?:mode\s*=\s*)?['\"][wax])"
    ),
)
#: A heredoc's opener (``<<EOF``, ``<<-'EOF'``, ``<< "END"``) and its word.
#: Only a ``<<`` that is not part of ``<<<`` (a here-string) and whose word
#: starts with a letter or underscore, so a shift (``1 << 2``) is not one;
#: ``<<\EOF`` and dashed words (``END-OF-FILE``) are.
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)\\?(?P<word>[A-Za-z_][A-Za-z0-9_.-]*)\1")
#: A leading ``NAME=value`` word of a command: an assignment, not an operand.
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=\S*")
#: The ops a read is.
OP_LIST = "list"
OP_READ = "read"
#: How the reads were ordered.
ORDER_AT = "at"
ORDER_CAPTURE = "capture"
#: How much of a recorded path the record keeps.
PATH_CHARS = 300
#: The record's version.
VERSION = 1


def _expand(text: str) -> str:
    return FLEET_AUDIT_SCRATCH_VAR_RE.sub(FLEET_AUDIT_SCRATCH_DIR, text)


def _normal(path: str) -> str:
    """The path with ``//`` and ``/./`` folded, keeping a trailing slash."""
    folded = posixpath.normpath(path)
    return folded + "/" if path.endswith("/") and folded != "/" else folded


def _is_listing(path: str) -> bool:
    return path.rstrip("/") == SCRATCH_DIR or path.endswith("/")


def _is_pattern(path: str) -> bool:
    return any(c in "*?[" for c in path)


def _is_built(path: str) -> bool:
    return "$" in path


def _as_glob(path: str) -> str:
    """A path built from the shell, as the glob of the names it can produce."""
    return _EXPANSION_RE.sub("*", path)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _arg_paths(entry: dict[str, Any]) -> list[str]:
    """The scratch paths in a file tool's path arguments, never its content."""
    from kube_agents_bench.verifiers import _CLIPPED_ARGS_KEY, _read_clipped_args  # lazy: verifiers is heavy

    args = entry.get("args")
    if not isinstance(args, dict):
        return []
    if set(args) == {_CLIPPED_ARGS_KEY} and isinstance(args[_CLIPPED_ARGS_KEY], str):
        # Clipped in the pod: the path keys the clip kept, which it keeps first.
        args = _read_clipped_args(args[_CLIPPED_ARGS_KEY])
    texts = [s for key, value in args.items() if key in PATH_KEYS for s in _strings(value)]
    return [_normal(m.group(0)) for text in texts for m in SCRATCH_PATH_RE.finditer(_expand(text))]


def _blank_heredocs(text: str) -> str:
    """The text with each heredoc's body blanked to spaces (lines kept), so a
    path the body cites is not read as a command's operand. The opener's own
    line, with its redirect, stays."""
    out = list(text)
    pos = 0
    while (m := _HEREDOC_RE.search(text, pos)) is not None:
        body_start = text.find("\n", m.end())
        if body_start == -1:
            break
        body_start += 1
        end = re.compile(r"^[ \t]*" + re.escape(m.group("word")) + r"[ \t]*$", re.M).search(text, body_start)
        body_end = end.start() if end else len(text)
        for k in range(body_start, body_end):
            if out[k] != "\n":
                out[k] = " "
        pos = end.end() if end else len(text)
    return "".join(out)


def _shell_events(command: str, *, heredocs: bool = True) -> list[tuple[str, str]]:
    """The command's scratch paths in order, each ``("read", path)`` or
    ``("write", path)``. ``heredocs`` is False for a Python program, which has
    none, so a ``<<`` in it is never taken for one."""
    expanded = _expand(command)
    text = _blank_heredocs(expanded) if heredocs else expanded
    py_writes = {m.start("path") for regex in _PY_WRITE_RES for m in regex.finditer(text)}
    events: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    start = 0
    for sep in _COMMAND_SEPARATOR_RE.finditer(text):
        spans.append((start, sep.start()))
        start = sep.end()
    spans.append((start, len(text)))
    for start, end in spans:
        segment = text[start:end]
        seg_paths = list(SCRATCH_PATH_RE.finditer(segment))
        if not seg_paths:
            continue
        # Leading NAME=value words set the command's environment: neither the
        # verb nor an operand.
        assigned_until = 0
        for word in re.finditer(r"\S+", segment):
            if not _ASSIGNMENT_RE.fullmatch(word.group(0)):
                break
            assigned_until = word.end()
        words = segment[assigned_until:].split()
        verb = words[0].rsplit("/", 1)[-1] if words else ""
        subverb = words[1] if len(words) > 1 else ""
        operands = [m for m in seg_paths if m.start() >= assigned_until]
        last = operands[-1] if operands else None
        for m in seg_paths:
            path = _normal(m.group(0))
            before = segment[: m.start()]
            if _REDIRECT_RE.search(before) or (start + m.start()) in py_writes:
                events.append(("write", path))
            elif m.start() < assigned_until or verb in REMOVE_VERBS:
                continue
            elif verb in WRITE_VERBS or (verb == "sed" and any(w.startswith("-i") for w in words[1:])):
                events.append(("write", path))
            elif (verb in COPY_VERBS or (verb == "git" and subverb == "clone")) and m is last:
                events.append(("write", path))
            elif _after_output_flag(before, verb):
                events.append(("write", path))
            else:
                events.append(("read", path))
    return events


def _after_output_flag(before: str, verb: str) -> bool:
    """Whether the path right after ``before`` is an output flag's value: a long
    flag (``--output <path>``, ``--output=<path>``) for any verb, or a short one
    of the verb's (``curl -o <path>``, ``-o<path>``, the cluster ``-sSo``)."""
    words = before.rstrip("'\"").split()
    if not words:
        return False
    last = words[-1]
    short = SHORT_OUTPUT_FLAGS.get(verb, ())
    if last.endswith("="):
        return last[:-1] in LONG_OUTPUT_FLAGS
    return last in LONG_OUTPUT_FLAGS or last in short or (verb == "curl" and bool(_CURL_CLUSTER_RE.match(last)))


def _written_in_run(path: str, written: list[str]) -> bool | None:
    if _is_listing(path) or _is_pattern(path) or _is_built(path):
        return None
    if path in written:
        return True
    if any(_is_built(w) and fnmatch.fnmatchcase(path, _as_glob(w)) for w in written):
        return None
    return False


def _shell_command(entry: dict[str, Any]) -> str | None:
    """The command of a shell call, the harness's code tools' or a worker's
    ``bash``/``Bash``, decoded from a clipped argument object as ``verifiers``
    decodes a ``terminal`` call's."""
    from kube_agents_bench.verifiers import _CODE_TOOLS, _TERMINAL_TOOL, _code_call_text  # lazy: verifiers is heavy

    name = entry.get("name")
    if name in _CODE_TOOLS:
        return _code_call_text(entry)
    if name in BASH_TOOLS:
        return _code_call_text({**entry, "name": _TERMINAL_TOOL})
    return None


def _events(entry: dict[str, Any]) -> list[tuple[str, str]] | None:
    """The call's scratch events, or None for a call that is not a shell or file tool."""
    from kube_agents_bench.verifiers import _CODE_TOOLS  # lazy: verifiers is heavy

    name = entry.get("name")
    if name in _CODE_TOOLS or name in BASH_TOOLS:
        command = _shell_command(entry)
        return _shell_events(command, heredocs=name != _EXECUTE_CODE_TOOL) if command else []
    if name in READ_TOOLS:
        return [("read", p) for p in _arg_paths(entry)]
    if name in WRITE_TOOLS:
        return [("write", p) for p in _arg_paths(entry)]
    return None


def _ordered(trajectory: list[Any] | None) -> tuple[list[tuple[dict[str, Any], list[tuple[str, str]]]], str]:
    calls = []
    for entry in trajectory or []:
        if not isinstance(entry, dict):
            continue
        events = _events(entry)
        if events:
            calls.append((entry, events))
    stamps = [entry.get("at") for entry, _ in calls]
    if calls and all(isinstance(at, (int, float)) and not isinstance(at, bool) for at in stamps):
        return sorted(calls, key=lambda call: call[0]["at"]), ORDER_AT
    return calls, ORDER_CAPTURE


def reads(trajectory: list[Any] | None) -> list[dict[str, Any]]:
    """Each read or listing of a scratch path, in the order :func:`record` names.

    One row per path per call: ``agent`` and ``task`` (the worker's profile and
    card; both ``None`` for the front door's own calls), ``tool``, ``op``
    (``read`` or ``list``), ``path`` (clipped to :data:`PATH_CHARS`),
    ``pattern`` (the path has a glob character), and ``written_in_run``
    (``true``, ``false`` or ``null``, as the module says).
    """
    return _reads(_ordered(trajectory)[0])


def _reads(calls: list[tuple[dict[str, Any], list[tuple[str, str]]]]) -> list[dict[str, Any]]:
    written: list[str] = []
    found: list[dict[str, Any]] = []
    for entry, events in calls:
        seen: set[str] = set()
        for kind, path in events:
            if kind == "write":
                written.append(path)
                continue
            if path in seen:
                continue
            seen.add(path)
            found.append(
                {
                    "agent": entry.get("agent"),
                    "task": entry.get("task"),
                    "tool": entry.get("name"),
                    "op": OP_LIST if _is_listing(path) else OP_READ,
                    "path": path[:PATH_CHARS],
                    "pattern": _is_pattern(path),
                    "written_in_run": _written_in_run(path, written),
                }
            )
    return found


def record(trajectory: list[Any] | None) -> dict[str, Any]:
    """The sidecar's payload:
    ``{"v": 1, "complete": ..., "gaps": [...], "ordered_by": "at"|"capture", "reads": [...]}``.

    ``complete`` is False when the worker capture had a gap, which ``gaps``
    names; ``reads`` is then what the partial capture held. An empty
    ``reads`` with ``complete`` True means no call read scratch.
    """
    gaps = worker_memory.capture_gaps(trajectory)
    calls, ordered_by = _ordered(trajectory)
    return {"v": VERSION, "complete": not gaps, "gaps": gaps, "ordered_by": ordered_by, "reads": _reads(calls)}
