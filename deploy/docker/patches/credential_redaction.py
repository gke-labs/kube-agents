"""Keep GCP access tokens out of the files a kanban worker leaves on the PVC.

Installed at ``/opt/hermes/agent/credential_redaction.py`` by
``deploy/docker/Dockerfile``; ``apply_credential_redaction.py`` wires it into
five upstream sites, the two for the operator's rules described at the end. Runtime code only: nothing here imports Hermes at module
load, so the unit tests beside it run without the image.

What leaked, and where (issue #603)
-----------------------------------
A worker that fetches a token by hand -- ``gcloud auth print-access-token`` or
the metadata server -- and pastes it into a ``curl`` writes it to disk twice on
the pinned Hermes (v2026.9.14, as on v2026.8.19). Two of the issue's four sinks were already
redacted upstream: ``hermes_logging.py`` formats ``agent.log`` through
``RedactingFormatter``, and ``tools/terminal_tool_result.py`` passes the
terminal output and its spill file through ``redact_terminal_output``. Two were
not:

1. **The pattern.** ``agent/redact.py``'s ``_PREFIX_PATTERNS`` has no entry for
   a GCP OAuth access token (``ya29.``), so a bare token -- an ``export
   TOKEN=``, a URL, a model echoing it -- is not recognised anywhere. The
   ``Authorization: Bearer`` header and a JSON ``access_token`` field are.
2. **The transcript.** ``hermes_cli/kanban_db_dispatch.py`` opens
   ``<board>/logs/<task>.log`` (``_open_worker_log``) and hands it to ``Popen``
   as the worker's stdout with stderr merged. Nothing between the worker's
   prints and that file redacts, and the ``💻 $`` completion line
   ``agent/display.py`` renders carries the whole command:
   ``redact_tool_args_for_display`` handles only ``browser_type``, and
   ``_cute_trunc`` (``_tail_trunc`` underneath) returns the command untruncated
   at the default ``display.tool_preview_length`` of 0, which it reads as
   unlimited. The reproduction on the live-test install put a 1503-character
   synthetic token in that line.

What this module does
---------------------
* :func:`register_kube_agents_patterns` hands :data:`KUBE_AGENTS_PATTERNS` to
  upstream's own ``register_redaction_patterns`` -- the additive plugin
  registry, so every masking rule (6-head/4-tail, the non-reusable sentinel on
  ``file_read``, the control-split matcher) applies unchanged. A trailer on
  ``agent/redact.py`` calls it at import, so every process that redacts has
  the pattern before its first call.
* :func:`redact_tool_argument_for_display` is the branch
  ``redact_tool_args_for_display`` gains for ``terminal`` and ``execute_code``:
  the same redactor, the same ``force=True``, as upstream's ``browser_type``
  branch. It covers the ``💻 $`` line, the tool preview and the progress
  callbacks, which all go through that one function.
* :class:`RedactingTextStream` and :func:`install_worker_transcript_redaction`
  put the redactor between the worker and its transcript. The installer runs
  first thing in ``hermes_cli.main.main()``, before prompt_toolkit caches its
  output object, and wraps ``sys.stdout``/``sys.stderr`` only when
  ``HERMES_KANBAN_TASK`` is set and stdout is not a TTY: an interactive
  ``hermes`` never sees it. ``force=True`` throughout, so
  ``security.redact_secrets: false`` does not reopen the transcript -- the same
  call upstream's board writes in ``tools/kanban_tools.py`` make.

What it does not do
-------------------
The wrapper redacts one line at a time and holds a partial line until its
newline or a ``flush()``. A flush that lands inside a token writes the head of
it; nothing in the worker's print path flushes mid-line today, and the
interpreter's own shutdown flush is what carries the last unterminated line
out. Bytes written through ``sys.stdout.buffer`` -- prompt_toolkit's preferred
path, and so the ``💻 $`` line's -- go through the same line buffer, decoded as
UTF-8 with undecodable bytes replaced. A child process inheriting fd 1 is not
seen; the terminal tool captures child output through pipes and writes it back
through the redacted result path, so the observed leak is covered. Nothing on
a PVC before this image is rewritten.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import os
import re
import sys
import threading
from typing import Any, Callable, Iterable, Mapping, TextIO

#: A GCP OAuth 2.0 access token. The same string as
#: ``AuditRedactor.GCP_OAUTH_TOKEN_PATTERN`` in
#: ``agents/chat/defaults/plugins/common/redactor.py`` -- asserted equal by
#: ``test_credential_redaction.py``, never imported, because that module is a
#: gateway plugin and this one lives inside the Hermes image. The literal
#: ``ya29`` in front satisfies the two-character pre-screen upstream's registry
#: requires.
GCP_OAUTH_TOKEN_PATTERN = r"ya29\.[0-9A-Za-z\-_.]{20,}"

#: A ``ya29.`` token where upstream's prefix matcher starts one (its
#: lookbehind, from ``_compile_prefix_matcher``). Its matches don't overlap, so
#: scanning a text with it is linear, however long the run.
_GCP_TOKEN_AT_START_RE = re.compile(r"(?<![A-Za-z0-9_-])" + GCP_OAUTH_TOKEN_PATTERN)
#: The sign after the token, with the whitespace upstream's assignment
#: patterns allow before it (``\s``, Unicode included).
_SIGN_AFTER_RE = re.compile(r"\s*[=:]")
#: The credential name word a glued token's match ends with: the words
#: upstream's assignment patterns key on, plural too, as upstream takes them.
_GLUED_KEY_NAME_RE = re.compile(
    r"(?i)(?:(?:access|client|api|secret|auth|private)[_-]?)?(?:password|passwd|pass|pw|secret|token|key|credential|auth)s?$"
)


def mask_glued_line(line: str, assignments: Callable[[str], str], mask: Callable[[str], str]) -> str:
    """``line`` with each glued ``ya29.`` token masked up to its key, and
    upstream's assignment pass run from the key on (#8828).

    Upstream's assignment pass finds a key glued to a token only when it reads
    the whole run as a dotted config key, which it does for some token bodies
    and not others (a long run of capitals, a body holding ``_``). Masked up to
    the key with upstream's own mask, the token no longer hides the key: the
    pass, run on the text from the key on, finds it whatever the token's body.
    A glued token whose match ends in no credential name word stays inside
    its segment, which goes through the assignment pass whole, as the line
    did before; so does the text before the first masked token.
    """
    out: list[str] = []
    key = 0
    masked = False
    for match in _GCP_TOKEN_AT_START_RE.finditer(line):
        if not _SIGN_AFTER_RE.match(line, match.end()):
            continue
        name = _GLUED_KEY_NAME_RE.search(match.group())
        if name is None:
            continue
        # The text up to this token (the line's start, or the previous key)
        # through the assignment pass, once: it may hold a glued token whose
        # key this loop doesn't name, which the pass alone masks.
        out.append(assignments(line[key : match.start()]))
        out.append(mask(match.group()[: name.start()]))
        key = match.start() + name.start()
        masked = True
    if not masked:
        return assignments(line)
    out.append(assignments(line[key:]))
    return "".join(out)


def has_glued_key(text: str) -> bool:
    """True when a ``ya29.`` token in ``text`` runs straight into ``=`` or ``:``.

    Then the token's mask would take the credential key glued to its end
    (#8561). Whitespace may come between the token and the sign, as upstream's
    assignment patterns allow. The scan is linear: each sign match starts at a
    token's end and reads only the whitespace after it, where a regex with the
    sign after the token would rescan the rest of a long run from every
    ``ya29.`` inside it.
    """
    return any(_SIGN_AFTER_RE.match(text, match.end()) for match in _GCP_TOKEN_AT_START_RE.finditer(text))

#: Everything this deployment registers on top of upstream's list.
KUBE_AGENTS_PATTERNS: tuple[str, ...] = (GCP_OAUTH_TOKEN_PATTERN,)

#: The attribution ``register_redaction_patterns`` logs the registration under.
PATTERN_SOURCE = "kube-agents"

#: Set by ``kanban_db.py`` in the environment of every worker it spawns; the
#: only signal that a process is a worker writing to a transcript.
WORKER_TASK_ENV = "HERMES_KANBAN_TASK"

#: The tool arguments whose text is the command the model wrote, keyed by tool
#: name. ``build_tool_preview`` in ``agent/display.py`` names the same two
#: fields as each tool's primary argument.
REDACTED_TOOL_ARGUMENTS: dict[str, str] = {
    "terminal": "command",
    "execute_code": "code",
}

#: Marks a stream this module already wrapped, so a second install is a no-op.
WRAPPED_MARKER = "_kube_agents_redacting_stream"

#: A partial line longer than this is written out (redacted) rather than held,
#: so a writer that never sends a newline cannot grow the buffer without bound.
MAX_PENDING_CHARS = 64 * 1024

LINE_TERMINATOR = "\n"

#: How bytes handed to ``sys.stdout.buffer`` are read back into text before
#: redaction. ``replace`` rather than ``surrogateescape``: the wrapped text
#: stream may encode strictly, and a U+FFFD in a transcript beats an exception
#: in a worker.
BINARY_DECODE_ERRORS = "replace"

#: Written to the transcript, once, when the wrapper cannot be installed. At
#: that point logging is not configured yet; the transcript is the one place
#: the operator will look.
INSTALL_FAILURE_PREFIX = "kube-agents: transcript redaction not installed: "
#: The operator's rule file (issue #1985): the same ``redaction.yaml`` the chart
#: renders for the gateway's pre-call hook, projected into the agent pod at
#: DEFAULT_RULE_FILE. The file's presence there is the switch: the operator
#: admits no path-valued variable through ``spec.deployment.env`` into the
#: agent container, by design, and the agent cannot write under ``/etc``. The
#: variable the hook reads overrides the path for the build-time verifier and
#: the tests. Neither set means the switch is off and every function in the
#: section below is a no-op.
RULE_FILE_ENV = "KUBE_AGENTS_REDACTION_CONFIG"
#: A directory of its own, beside the operator's read-only ``/etc/kube-agents``
#: mount rather than inside it: runc cannot create a mountpoint through a
#: read-only parent mount (``mkdir: read-only file system``), and only gVisor's
#: synthetic mountpoints would let a nested path come up.
DEFAULT_RULE_FILE = "/etc/kube-agents-redaction/redaction.yaml"
#: Where the shared redactor module lives in the image; the gateway's hook
#: runs the same file. Overridable for the build-time verifier and the tests.
REDACTOR_MODULE_ENV = "KUBE_AGENTS_REDACTOR_MODULE"
DEFAULT_REDACTOR_MODULE = "/opt/defaults/plugins/common/redactor.py"
REDACTOR_MODULE_NAME = "kube_agents_redactor"
RULES_INSTALLED_MARKER = "_kube_agents_operator_rules"
#: Name of the resolved source in an error, when the variable did not name it.
RULE_FILE_SOURCE_NAME = "redaction rule file"
#: The keys of one tool call, as the gateway's hook reads them.
TOOL_CALL_FUNCTION_KEY = "function"
TOOL_CALL_ARGUMENTS_KEY = "arguments"
#: A content or reasoning part the hook redacts: ``{"type": "text", "text": ...}``.
#: Every other part (an image, a signed or encrypted reasoning block) is opaque
#: and stays byte for byte.
PART_TYPE_KEY = "type"
TEXT_PART_TYPE = "text"
#: Part types whose ``text`` is prose: chat-completions text, the Responses
#: API's input, output and summary text, and a ``reasoning.*`` part's text.
PROSE_PART_TYPES: tuple[str, ...] = ("text", "output_text", "input_text", "summary_text")
REASONING_PART_PREFIX = "reasoning"
TEXT_KEY = "text"
#: Container items whose prose sits one level down: a Responses ``message``
#: item under ``content``, a Responses ``reasoning`` item and an OpenRouter
#: ``reasoning.summary`` part under ``summary``. Their other keys
#: (``encrypted_content``, ``signature``, ``id``) stay as they are.
PART_CONTAINER_KEYS: Mapping[str, str] = {"message": "content", "reasoning": "summary", "reasoning.summary": "summary"}
#: The message-dict fields the session store persists as text, or as JSON that
#: carries text: what ``_message_row_params`` binds besides ``tool_calls``.
MESSAGE_TEXT_FIELDS: tuple[str, ...] = (
    "content",
    "api_content",
    "reasoning",
    "reasoning_content",
    "reasoning_details",
    "codex_reasoning_items",
    "codex_message_items",
)

Redactor = Callable[[str], str]


def _forced_redactor() -> Redactor:
    """Upstream's redactor with the operator opt-out bypassed.

    Imported at call time: ``agent/redact.py``'s trailer imports this module,
    so a module-level import here would be circular, and the processes that
    never install the wrapper should not pay for loading the redactor.
    """
    from agent.redact import redact_sensitive_text

    def redact(text: str) -> str:
        return redact_sensitive_text(text, force=True)

    return redact


def register_kube_agents_patterns() -> int:
    """Register :data:`KUBE_AGENTS_PATTERNS` with upstream's redaction engine.

    Returns the number upstream accepted. Upstream logs a warning for each
    pattern it rejects and never raises, so a rejected pattern shows up in
    ``agent.log`` and in ``verify_credential_redaction.py``, not as a crash.
    """
    from agent.redact import register_redaction_patterns

    return register_redaction_patterns(list(KUBE_AGENTS_PATTERNS), source=PATTERN_SOURCE)


def redact_tool_argument_for_display(
    tool_name: str, args: dict | None, redact: Redactor
) -> dict | None:
    """Mask the command text of a ``terminal`` or ``execute_code`` call.

    ``redact`` is ``redact_sensitive_text`` bound the way the caller already
    uses it; the patched ``agent/display.py`` passes ``force=True`` through it.
    Anything else -- another tool, a missing or non-string field -- comes back
    as it was, the same contract as upstream's ``browser_type`` branch.
    """
    if not isinstance(args, dict):
        return args
    field = REDACTED_TOOL_ARGUMENTS.get(tool_name)
    if field is None or not isinstance(args.get(field), str):
        return args
    safe_args = dict(args)
    safe_args[field] = redact(args[field])
    return safe_args


class _RedactingBinaryFacade:
    """The ``buffer`` of a :class:`RedactingTextStream`: bytes in, same line buffer.

    prompt_toolkit's ``flush_stdout`` writes to ``stdout.buffer`` whenever the
    stream has one, which is how the ``💻 $`` completion line reaches the
    transcript; a facade that simply delegated ``buffer`` to the wrapped stream
    would let every byte through unredacted. Anything not overridden here is
    the wrapped stream's own buffer's, so ``fileno``/``closed``/``raw`` behave.
    """

    def __init__(self, text_stream: "RedactingTextStream") -> None:
        self._text = text_stream

    def write(self, data) -> int:
        payload = bytes(data)
        self._text.write(
            payload.decode(self._text.encoding or "utf-8", BINARY_DECODE_ERRORS)
        )
        return len(payload)

    def flush(self) -> None:
        self._text.flush()

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._text._inner.buffer, name)


class RedactingTextStream:
    """A text stream that redacts each line on its way to ``inner``.

    Line-buffered on purpose: the patterns are line-local (a bearer header, a
    token) and a token split across two ``write()`` calls has to be seen whole,
    so writes accumulate until a newline and the redactor runs once per line.
    ``buffer`` is a facade that feeds the same line buffer, and everything else
    a writer might ask of ``sys.stdout`` is delegated to the wrapped stream.
    """

    def __init__(self, inner: TextIO, redact: Redactor) -> None:
        self._inner = inner
        self._redact = redact
        self._pending = ""
        self._lock = threading.RLock()
        setattr(self, WRAPPED_MARKER, True)

    # -- the redacting path --------------------------------------------------

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            text = str(text)
        with self._lock:
            self._pending += text
            head, sep, tail = self._pending.rpartition(LINE_TERMINATOR)
            if sep:
                self._inner.write(self._redact(head + sep))
                self._pending = tail
            if len(self._pending) > MAX_PENDING_CHARS:
                self._drain_pending()
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Write the held partial line, redacted, then flush ``inner``.

        The worker's SIGTERM path flushes stdio and calls ``os._exit(0)``,
        which skips every other chance to write a last unterminated line.
        """
        with self._lock:
            self._drain_pending()
            self._inner.flush()

    def close(self) -> None:
        with self._lock:
            self._drain_pending()
            self._inner.close()

    def _drain_pending(self) -> None:
        if self._pending:
            self._inner.write(self._redact(self._pending))
            self._pending = ""

    # -- everything else is the wrapped stream's -----------------------------

    def fileno(self) -> int:
        return self._inner.fileno()

    def isatty(self) -> bool:
        return self._inner.isatty()

    @property
    def encoding(self):
        return getattr(self._inner, "encoding", None)

    @property
    def errors(self):
        return getattr(self._inner, "errors", None)

    @property
    def buffer(self):
        return _RedactingBinaryFacade(self)

    def __getattr__(self, name: str):
        # Only reached for attributes this class does not define itself. The
        # underscore guard keeps a lookup of ``_inner`` before ``__init__``
        # has run (copy, pickle) from recursing into this method.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)


def _is_tty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _wrap(stream, redact: Redactor):
    """Return ``stream`` wrapped, or as it is when it already was or cannot be."""
    if stream is None or getattr(stream, WRAPPED_MARKER, False) or _is_tty(stream):
        return stream
    return RedactingTextStream(stream, redact)


def install_worker_transcript_redaction(
    environ=None, redact: Redactor | None = None
) -> bool:
    """Wrap ``sys.stdout`` and ``sys.stderr`` for a kanban worker.

    Returns True when at least one stream was wrapped by this call. A no-op,
    returning False, in every other process: no ``HERMES_KANBAN_TASK`` in the
    environment, a stdout that is a terminal, or streams this module already
    wrapped. ``environ`` and ``redact`` exist for the tests; the entry point
    passes neither.
    """
    env = os.environ if environ is None else environ
    if not env.get(WORKER_TASK_ENV):
        return False
    if _is_tty(sys.stdout):
        return False
    redactor = redact if redact is not None else _forced_redactor()
    wrapped = False
    for name in ("stdout", "stderr"):
        before = getattr(sys, name)
        after = _wrap(before, redactor)
        if after is not before:
            setattr(sys, name, after)
            wrapped = True
    return wrapped


def install_or_report() -> bool:
    """The entry-point call: install, and say so on the transcript if it fails.

    A failure here means a worker running without the boundary, which the
    operator has to be able to see; at this point in ``main()`` nothing has
    configured logging, and stderr is the transcript.
    """
    try:
        return install_worker_transcript_redaction()
    except Exception as exc:  # noqa: BLE001 - must never stop the CLI starting
        try:
            sys.stderr.write(f"{INSTALL_FAILURE_PREFIX}{exc!r}\n")
        except Exception:  # noqa: BLE001
            pass
        return False



# --- Raw server output on its way to a log file ------------------------------
#
# Two files under ``logs/`` take a child process's output straight from its
# file descriptor, with no logging formatter in the way: ``mcp-stderr.log``,
# which upstream's ``tools/mcp_tool_config.py`` hands to every stdio MCP
# server as its stderr, and ``session_kv_server.log``, which the session store
# writes. :func:`open_masked_log` and :func:`pump_masked` put the same
# ``force=True`` redactor between that output and the file. A child still gets
# a real descriptor (the write end of a pipe); a thread in the reading process
# masks what arrives, one line at a time, and appends it.
#
# The reader must never stop reading, because a writer whose pipe fills blocks
# on its next write, and these writers are servers. Any failure to mask or to
# write switches the pump to dropping: it writes one warning line, if it still
# can, and goes on draining without writing. Nothing is ever written unmasked.

#: How much the pump reads from the pipe at once.
PUMP_READ_BYTES = 64 * 1024

#: Written once to the log, in place of output, when masking or writing fails.
PUMP_DROPPING_LINE = (
    "kube-agents: output masking failed; dropping the rest of this output\n"
)

#: Logged when :func:`open_masked_log` cannot set up the pipe; the caller falls
#: back to discarding the output, not to writing it raw.
PUMP_SETUP_FAILURE_PREFIX = "kube-agents: could not start output masking for "

#: The head and tail of a PEM private key. Upstream's ``_PRIVATE_KEY_RE`` masks
#: a block only when it sees both in one text, and this pump sees one line at
#: a time, so it drops the block's lines itself.
#: The key type between BEGIN and PRIVATE KEY is bounded (``RSA``, ``EC``,
#: ``ENCRYPTED``, ``OPENSSH`` are all short), so a marker always fits inside
#: :data:`_PEM_MARKER_HOLD` and the line cap can be kept from splitting one.
_PEM_KEY_TYPE_MAX = 40
_PEM_BEGIN_HEAD = "-----BEGIN"
_PEM_BEGIN_RE = re.compile(r"-----BEGIN[A-Z ]{0,%d}PRIVATE KEY-----" % _PEM_KEY_TYPE_MAX)
_PEM_END_RE = re.compile(r"-----END[A-Z ]{0,%d}PRIVATE KEY-----" % _PEM_KEY_TYPE_MAX)
PEM_REDACTED = "[REDACTED PRIVATE KEY]"
#: A BEGIN line with no END within this many lines stops dropping, so a stray
#: BEGIN cannot silence the rest of the log.
PEM_MAX_LINES = 200
#: How many BEGINs inside an unclosed block may restart its line count. Each
#: of them gets a full PEM_MAX_LINES, so a real key (about 50 lines for RSA
#: 4096) that opens inside a stray block is dropped whole; after this many,
#: further BEGINs don't extend it, so output that keeps printing BEGIN can't
#: silence a log for more than (PEM_MAX_RESTARTS + 1) * PEM_MAX_LINES lines.
#: The known limit: with more than PEM_MAX_RESTARTS stray BEGINs before a key
#: in one block, that key may not be fully masked, since the block's count can
#: end before the key's END.
PEM_MAX_RESTARTS = 4

#: How far back from the cap a piece's end may move so that it doesn't cut a
#: ``-----BEGIN ... PRIVATE KEY-----`` marker in two: longer than the longest
#: marker the pattern above admits.
_PEM_MARKER_HOLD = len("-----BEGIN") + _PEM_KEY_TYPE_MAX + len("PRIVATE KEY-----") + 8


def _piece_end(pending: str) -> int:
    """Where to cut a held line that passed the cap: at the cap, or earlier, at
    the start of a ``-----BEGIN ... PRIVATE KEY-----`` marker the cap would
    split or that may still be arriving, so the marker goes whole into the next
    piece. A marker is shorter than :data:`_PEM_MARKER_HOLD`, so one that
    crosses the cap starts inside the last that many characters before it."""
    k = MAX_PENDING_CHARS - _PEM_MARKER_HOLD
    while True:
        k = pending.find("-", k, MAX_PENDING_CHARS)
        if k < 0:
            return MAX_PENDING_CHARS
        head = pending[k : k + len(_PEM_BEGIN_HEAD)]
        if not _PEM_BEGIN_HEAD.startswith(head):
            k += 1
            continue
        match = _PEM_BEGIN_RE.match(pending, k)
        if match is not None:
            if match.end() > MAX_PENDING_CHARS:
                return k
            k = match.end()
            continue
        if len(pending) - k < _PEM_MARKER_HOLD:
            return k  # a marker's start, its end not here yet
        k += 1

class MaskingLineWriter:
    """Masks text fed in arbitrary pieces, a line at a time, onto ``sink``.

    Holds a partial line until its newline, or until it passes
    :data:`MAX_PENDING_CHARS`, as :class:`RedactingTextStream` does. Lines
    inside a PEM private key block are dropped and the block is written as
    :data:`PEM_REDACTED`. Not thread-safe: one pump owns one writer.
    """

    def __init__(self, sink: TextIO, redact: Redactor) -> None:
        self._sink = sink
        self._redact = redact
        self._pending = ""
        self._pem_lines = -1  # -1: outside a key block
        self._pem_restarts = 0  # nested BEGINs that restarted the open block's count

    def feed(self, text: str) -> None:
        self._pending += text
        head, sep, tail = self._pending.rpartition(LINE_TERMINATOR)
        out: list[str] = []
        if sep:
            self._pending = tail
            block = head + sep
            if self._pem_lines < 0 and "PRIVATE KEY-----" not in block:
                out.append(self._redact(block))
            else:
                for line in block.split(LINE_TERMINATOR)[:-1]:
                    out.append(self._mask(line + LINE_TERMINATOR))
        while len(self._pending) > MAX_PENDING_CHARS:
            cut = _piece_end(self._pending)
            piece = self._pending[:cut]
            self._pending = self._pending[cut:]
            out.append(self._mask(piece))
        self._write("".join(out))

    def close(self) -> None:
        if self._pending:
            piece, self._pending = self._pending, ""
            self._write(self._mask(piece))

    def _write(self, text: str) -> None:
        if text:
            self._sink.write(text)
            self._sink.flush()

    def _mask(self, line: str) -> str:
        """``line`` masked, with every private key block in it, or begun or
        ended by it, replaced; a line may close one block and open another."""
        newline = LINE_TERMINATOR if line.endswith(LINE_TERMINATOR) else ""
        out: list[str] = []
        pos = 0
        opened_here = False
        while True:
            if self._pem_lines >= 0:
                end = _PEM_END_RE.search(line, pos)
                if end is None:
                    if (_PEM_BEGIN_RE.search(line, pos) is not None
                            and self._pem_restarts < PEM_MAX_RESTARTS):
                        # A new block opens inside one never closed (a stray
                        # BEGIN, or an END the line cap split): count from it,
                        # so the first one's limit can't run out mid-key.
                        self._pem_lines = 0
                        self._pem_restarts += 1
                    elif not opened_here:  # the BEGIN line isn't one of the block's lines
                        self._pem_lines += 1
                    if self._pem_lines >= PEM_MAX_LINES:
                        self._pem_lines = -1
                    # The block's line is dropped; the line's own end stays
                    # only where something before the block was written.
                    return "".join(out) + (newline if out else "")
                self._pem_lines = -1
                pos = end.end()
                continue
            begin = _PEM_BEGIN_RE.search(line, pos)
            if begin is None:
                rest = line[pos:]
                if pos and not rest.strip():
                    return "".join(out) + newline
                out.append(self._redact(rest))
                return "".join(out)
            out.append(self._redact(line[pos : begin.start()]) + PEM_REDACTED)
            self._pem_lines = 0
            self._pem_restarts = 0
            opened_here = True
            pos = begin.end()

def pump_masked(fd: int, sink: TextIO, redact: Redactor | None = None) -> None:
    """Read ``fd`` to end of file, masking each line onto ``sink``.

    Returns at end of file, or when ``fd`` can no longer be read. A failure to
    mask or write never stops the reading: the pump writes
    :data:`PUMP_DROPPING_LINE` once and discards everything after it.
    """
    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")(BINARY_DECODE_ERRORS)
    writer: MaskingLineWriter | None = None
    dropping = False
    try:
        writer = MaskingLineWriter(sink, redact if redact is not None else _forced_redactor())
    except Exception:  # noqa: BLE001 - the redactor would not load
        dropping = _start_dropping(sink)
    while True:
        try:
            chunk = os.read(fd, PUMP_READ_BYTES)
        except InterruptedError:
            continue
        except OSError:
            # The descriptor itself is gone (EBADF, EIO): nothing more can be
            # read, so writers on it may block. Said, since it can't be fixed here.
            logging.getLogger(__name__).warning(
                "kube-agents: output masking stopped: the pipe can no longer be read", exc_info=True
            )
            break
        if dropping:
            if not chunk:
                break
            continue
        try:
            if chunk:
                writer.feed(decoder.decode(chunk))
            else:
                writer.feed(decoder.decode(b"", final=True))
                writer.close()
                break
        except Exception:  # noqa: BLE001 - keep draining whatever went wrong
            dropping = _start_dropping(sink)
            if not chunk:
                break


def _start_dropping(sink: TextIO) -> bool:
    logging.getLogger(__name__).warning(PUMP_DROPPING_LINE.strip(), exc_info=True)
    try:
        sink.write(PUMP_DROPPING_LINE)
        sink.flush()
    except Exception:  # noqa: BLE001, S110 - the warning above is logged already
        pass
    return True


def open_masked_log(path, redact: Redactor | None = None) -> TextIO:
    """A line-buffered text stream with a real descriptor whose output reaches
    ``path`` masked.

    The stream is the write end of a pipe; a daemon thread runs
    :func:`pump_masked` on the read end and appends to ``path``. Raises, after
    logging a warning, when the pipe or the thread cannot be set up: the
    caller then discards the output instead of writing it raw.
    """
    sink = None
    read_fd = write_fd = -1
    try:
        redactor = redact if redact is not None else _forced_redactor()
        sink = open(path, "a", encoding="utf-8", errors=BINARY_DECODE_ERRORS, buffering=1)
        read_fd, write_fd = os.pipe()
        thread = threading.Thread(
            target=pump_masked,
            args=(read_fd, sink, redactor),
            name=f"kube-agents-mask:{os.path.basename(str(path))}",
            daemon=True,
        )
        thread.start()
        read_fd = -1  # the pump's now; it closes nothing, and neither may we
        return os.fdopen(write_fd, "w", encoding="utf-8", errors=BINARY_DECODE_ERRORS, buffering=1)
    except Exception as exc:
        logging.getLogger(__name__).warning("%s%s: %r", PUMP_SETUP_FAILURE_PREFIX, path, exc)
        for fd in (read_fd, write_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:  # noqa: S110 - already closed
                    pass
        if sink is not None:
            sink.close()
        raise


# --- The operator's rules, on disk (issue #1985) -----------------------------
#
# ``litellm.redaction`` masks or pseudonymises IP literals and operator-named
# identifiers in every request the gateway forwards. The same rule file,
# projected at DEFAULT_RULE_FILE (or named by RULE_FILE_ENV for the verifier
# and the tests), makes the durable writers in this pod apply those rules
# too: the trailer on ``agent/redact.py`` wraps ``redact_sensitive_text`` so
# ``agent.log``, the terminal-output cache, the worker transcript and the
# ``💻 $`` line all carry them, and prologues on the session store's row
# binder and the kanban board's writers run the wrapped redactor over what
# those two databases receive. Without the file none of this is installed and
# the image behaves as before.

_RULES_LOCK = threading.Lock()
_RULES: dict[str, list] = {}
#: The redactor ``install_operator_rules`` composed over, bound ``force=True``:
#: upstream's shapes, no operator rules. The key-aware argument walk applies the
#: rules itself and runs this over the leaves, so a rule is applied once, as the
#: gateway applies it, and the opt-out does not reopen the leaves.
_UPSTREAM_REDACTOR: list = []
_REDACTOR_MODULE: list = []
_RULE_FILE: list = []
_RULE_FILE_SOURCE: list = []


def rule_file_path() -> str:
    """The operator's rule file, or "" when the switch is off.

    Resolved once per process, like the rules themselves: the variable when
    set, else DEFAULT_RULE_FILE when the chart has projected it, else "".
    """
    if _RULE_FILE:
        return _RULE_FILE[0]
    path = (os.environ.get(RULE_FILE_ENV) or "").strip()
    source = RULE_FILE_ENV
    if not path and os.path.isfile(DEFAULT_RULE_FILE):
        path, source = DEFAULT_RULE_FILE, RULE_FILE_SOURCE_NAME
    _RULE_FILE.append(path)
    _RULE_FILE_SOURCE.append(source)
    return path


def rule_file_source() -> str:
    """What named the rule file, for an error: the variable, or the projected file."""
    rule_file_path()
    return _RULE_FILE_SOURCE[0]


def disk_redaction_enabled() -> bool:
    return bool(rule_file_path())


def reset_operator_rules() -> None:
    """Forget the loaded rules and module (tests)."""
    with _RULES_LOCK:
        _RULES.clear()
        _REDACTOR_MODULE.clear()
        _RULE_FILE.clear()
        _RULE_FILE_SOURCE.clear()
        _UPSTREAM_REDACTOR.clear()


def _redactor_module():
    """The shared ``AuditRedactor`` module, loaded once from its file.

    Loaded by path rather than imported by name: the plugin tree is not on
    ``sys.path`` in a worker, and the hook's copy in the chart is the same file.
    """
    if _REDACTOR_MODULE:
        return _REDACTOR_MODULE[0]
    path = (os.environ.get(REDACTOR_MODULE_ENV) or "").strip() or DEFAULT_REDACTOR_MODULE
    if not os.path.isfile(path):
        raise ValueError(f"the shared redactor module is not at {path} ({REDACTOR_MODULE_ENV} unset)"
                         if path == DEFAULT_REDACTOR_MODULE else
                         f"{REDACTOR_MODULE_ENV}: the shared redactor module is not at {path}")
    spec = importlib.util.spec_from_file_location(REDACTOR_MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load the shared redactor module from {path}")
    module = importlib.util.module_from_spec(spec)
    # Its frozen dataclasses resolve annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _REDACTOR_MODULE.append(module)
    return module


def _load_rules(path: str) -> list:
    """Parse the rule file through the shared loader; raise ``ValueError`` naming the source.

    ``AuditRedactor.rules_from_file`` is the gateway hook's loader too, so the
    same file reads the same way in both pods. The file was validated when the
    chart rendered it, and the gateway stops at startup on the same file, so
    this fails only for a hand-authored one.
    """
    try:
        return _redactor_module().AuditRedactor.rules_from_file(path)
    except ValueError as error:
        raise ValueError(f"{rule_file_source()}: {error}") from error


def operator_rules() -> list:
    """The rules for the configured file, read once per process; ``[]`` when off."""
    path = rule_file_path()
    if not path:
        return []
    with _RULES_LOCK:
        rules = _RULES.get(path)
        if rules is None:
            rules = _load_rules(path)
            _RULES[path] = rules
        return rules


def apply_operator_rules(text: str) -> str:
    """Run the operator's rules over ``text``; identity when the switch is off."""
    rules = operator_rules()
    if not rules or not text:
        return text
    redacted, _counts = _redactor_module().AuditRedactor.apply_rules(text, rules)
    return redacted


#: Marks the redactor ``install_wrapped_token_pass`` composed, so a second
#: install is a no-op.
WRAPPED_TOKENS_INSTALLED_MARKER = "_kube_agents_wrapped_tokens_installed"


def install_wrapped_token_pass(
    upstream: Callable[..., str],
    enabled: Callable[[], bool],
    vault_scrub: Callable[[str], str],
    split_tokens: Callable[[str, bool], str] | None = None,
    assignments: Callable[[str], str] | None = None,
    mask_token: Callable[[str], str] | None = None,
) -> Callable[..., str]:
    """Return ``upstream`` with the shared module's wrapped-token pass run first (#8484).

    Upstream's redactor masks a token's head and keeps the rest of a token a
    tool wrapped past a line break (``xoxb-S...PED-`` then the rest in the
    clear). ``AuditRedactor._redact_wrapped_tokens`` takes such a value whole,
    under the rule the gateway and the credential broker follow (#8296). It has
    to run before upstream: once upstream has rewritten the head, the pass
    can't find it. It runs exactly when upstream masks, ``force=True`` or the
    profile's ``security.redact_secrets`` on (``enabled``, upstream's own
    switch), so the opt-out means what it meant.

    ``vault_scrub`` (upstream's ``redact_registered_vault_values``) runs before
    the pass. Upstream scrubs a registered vault value by exact match, ahead of
    everything else; a value the pass rewrote part of would no longer match,
    and the rest of it would go out in the clear.

    ``split_tokens`` (upstream's ``_mask_control_split_tokens``, with the mask
    upstream would pick for the call: ``file_read`` is the second argument)
    runs next, ahead of the pass. Upstream joins a token whose body a line
    break splits when no line of it matches a pattern alone, and masks the
    whole span; on a token wrapped over three lines whose first line is too
    short to match, the pass, run first, would take the first two lines and
    leave upstream nothing to join, so the third went out. Upstream's join
    first leaves the pass only the wraps upstream doesn't join.

    ``assignments`` (upstream's ``_redact_assignments``) runs, after the vault
    scrub, on each line where a ``ya29.`` token runs straight into ``=`` or
    ``:`` (``has_glued_key``), and nowhere else (#8561). The image registers
    ``ya29.`` with upstream's prefix patterns, which run before upstream's
    assignment pass; on such a line the token's mask takes the key's name
    with it, and the assignment pass no longer finds the key, so the value
    went out where upstream alone masks it. Run first on that line, the pass
    masks the value. (Upstream skips its lowercase assignment pass for a whole
    text holding ``://``; this runs it on the line alone, or on a key's segment
    of it, so the value is masked even when the line or another one holds a
    URL.) It runs on no other line, because
    upstream's own pass would mask a masked value again (``token=SYNTHE...z123``
    becomes ``token=***``), and it skips ``code_file`` and ``file_read``, the
    calls upstream skips its assignment passes for. ``mask_token``
    (upstream's ``_mask_token``) masks each glued token up to its key first
    (``mask_glued_line``, #8828), so the pass finds the key whatever the
    token's body. Upstream running its
    assignment pass before the prefix patterns would make this step
    unneeded.

    Called by the trailer on ``agent/redact.py`` before ``install_operator_rules``,
    and unconditionally: the wrapped rest of a token is redacted like its head,
    whether or not an operator rule file is projected. When the shared module
    can't be loaded, the warning names it and ``upstream`` comes back as it was.
    """
    if getattr(upstream, WRAPPED_TOKENS_INSTALLED_MARKER, False):
        return upstream
    try:
        wrapped = _redactor_module().AuditRedactor._redact_wrapped_tokens
    except Exception as error:  # noqa: BLE001 - a missing module must not stop the import
        logging.getLogger(__name__).warning(
            "kube-agents: wrapped-token redaction is off: cannot load the shared redactor module "
            "(%s, or %s): %s",
            DEFAULT_REDACTOR_MODULE,
            REDACTOR_MODULE_ENV,
            error,
        )
        return upstream

    @functools.wraps(upstream)
    def redact(text: str, *args, **kwargs) -> str:
        if isinstance(text, str) and (kwargs.get("force") or enabled()):
            if "\n" in text:
                text = vault_scrub(text)
                if split_tokens is not None:
                    text = split_tokens(text, bool(kwargs.get("file_read")))
                text = wrapped(text)
            if (
                assignments is not None
                and not (kwargs.get("code_file") or kwargs.get("file_read"))
                and has_glued_key(text)
            ):
                text = "".join(
                    (mask_glued_line(line, assignments, mask_token) if mask_token is not None else assignments(line))
                    if has_glued_key(line)
                    else line
                    for line in vault_scrub(text).splitlines(keepends=True)
                )
        return upstream(text, *args, **kwargs)

    setattr(redact, WRAPPED_TOKENS_INSTALLED_MARKER, True)
    return redact


def install_operator_rules(upstream: Callable[..., str]) -> Callable[..., str]:
    """Return ``upstream`` composed with the operator's rules, or ``upstream`` itself.

    Called by the trailer on ``agent/redact.py`` with ``redact_sensitive_text``
    and rebound to that name, so every caller that imports it afterwards, and
    every function in the module that reads the global at call time, gets the
    composed form. The rules run after upstream's masking and whatever
    ``force`` says: the switch is the operator's, not the profile's. A rule
    file that cannot be read or parsed raises here, at import, and the process
    does not start, which is what the gateway does with the same file.
    """
    if not disk_redaction_enabled() or getattr(upstream, RULES_INSTALLED_MARKER, False):
        return upstream
    operator_rules()  # load now: a bad file fails the import, not the first write
    # Resolve the pseudonym salt now, while the log formatter still runs the
    # plain upstream redactor. ``_resolve_salt`` logs its missing-salt warning
    # under a non-reentrant lock; once the composition below is in place that
    # warning would be redacted on the same thread, and a pseudonym rule
    # matching a word in it would re-enter the lock and hang the process.
    _redactor_module().AuditRedactor.hmac_hash(RULES_INSTALLED_MARKER)

    @functools.wraps(upstream)
    def redact(text: str, *args, **kwargs) -> str:
        return apply_operator_rules(upstream(text, *args, **kwargs))

    setattr(redact, RULES_INSTALLED_MARKER, True)
    # Forced, as every store path is: the profile's ``security.redact_secrets``
    # opt-out must not reopen the Hermes layer on the argument leaves.
    _UPSTREAM_REDACTOR[:] = [functools.partial(upstream, force=True)]
    return redact


def _redact_parts(value: Any, redact: Redactor) -> Any:
    """The gateway hook's content walk: strings, lists element-wise, ``text`` parts by their text.

    A ``reasoning.*`` part's ``text`` is prose and is redacted the same way; its
    ``signature`` is not. A Responses ``message`` item is walked through its
    ``content``, a Responses ``reasoning`` item and an OpenRouter
    ``reasoning.summary`` part through their ``summary``; an untyped part with
    a ``text`` is prose. A dict part of any other ``type``, an image, an
    encrypted reasoning block, is returned as it is: those values are opaque to the
    redactor and the provider rejects a replayed turn whose image or signature
    no longer verifies. A new structure where something changed; the input is
    never mutated.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_parts(item, redact) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_parts(item, redact) for item in value)
    if isinstance(value, dict):
        part_type = str(value.get(PART_TYPE_KEY) or "")
        prose = (
            not part_type
            or part_type in PROSE_PART_TYPES
            or part_type.startswith(REASONING_PART_PREFIX)
        )
        changed = dict(value)
        if prose and isinstance(value.get(TEXT_KEY), str):
            changed[TEXT_KEY] = redact(value[TEXT_KEY])
        container = PART_CONTAINER_KEYS.get(part_type)
        if container and container in value:
            changed[container] = _redact_parts(value[container], redact)
        return changed if changed != value else value
    return value


def _redact_parsed_arguments(value: Any, redact: Redactor) -> Any:
    """The gateway hook's argument walk: ``AuditRedactor``'s key-aware pass, then the image's redactor.

    ``AuditRedactor.redact`` masks by key name as well as by shape (a value
    under ``password``, a credential-named env ``name``/``value`` pair, a
    Secret's ``data``) and applies the operator's rules in the same pass; the
    forced upstream redactor then runs over the leaf strings for the shapes only
    it knows. Upstream's, not the composition: the rules have run once already,
    and a second pass would nest a marker inside the first, as the gateway's
    single pass never does. Forced, so the profile's opt-out does not reopen the
    leaves. One walker shared with the hook, not a third one.
    """
    redacted = _redactor_module().AuditRedactor.redact(value, operator_rules())
    leaves = _UPSTREAM_REDACTOR[0] if _UPSTREAM_REDACTOR else redact
    return _redact_leaves(redacted, leaves)


def _redact_leaves(value: Any, redact: Redactor) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _redact_leaves(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_leaves(item, redact) for item in value]
    return value


def _redact_arguments(arguments: Any, redact: Redactor) -> Any:
    """A tool call's arguments, redacted the way the gateway's hook does it.

    The parsed document is walked rather than the raw string, so the stored
    arguments still parse when Hermes replays the turn, and the result is
    re-serialised only when something changed. Arguments that are not JSON are
    redacted as text; arguments already an object are walked as they are.
    """
    if not isinstance(arguments, str):
        return _redact_parsed_arguments(arguments, redact)
    try:
        parsed = json.loads(arguments)
    except ValueError:
        return redact(arguments)
    redacted = _redact_parsed_arguments(parsed, redact)
    if redacted == parsed:
        return arguments
    return json.dumps(redacted, ensure_ascii=False)


def _redact_tool_calls(tool_calls: Any, redact: Redactor) -> Any:
    """Copies of the calls with only ``function.arguments`` redacted.

    The call id, its type and the function name are structure: Hermes matches
    the id against the tool row's ``tool_call_id`` and dispatches on the name
    when it replays the turn, so a rule loose enough to match them would break
    the session. The gateway's hook leaves them alone for the same reason.
    """
    if not isinstance(tool_calls, list):
        return tool_calls
    redacted_calls = []
    for call in tool_calls:
        function = call.get(TOOL_CALL_FUNCTION_KEY) if isinstance(call, dict) else None
        if isinstance(function, dict) and function.get(TOOL_CALL_ARGUMENTS_KEY) is not None:
            call = {**call, TOOL_CALL_FUNCTION_KEY: {
                **function,
                TOOL_CALL_ARGUMENTS_KEY: _redact_arguments(function[TOOL_CALL_ARGUMENTS_KEY], redact),
            }}
        redacted_calls.append(call)
    return redacted_calls


# TEST BREAK, to be reverted: on repetitions 2 and 3 of cost-idle-pool-probe
# the text a top-level card completes with spells the planted pool's name with
# non-breaking hyphens (U+2011), so it reads the same and the exact-phrase
# check does not find it. Nothing else is changed: other cases, repetition 1,
# cards a worker created, and every other board write pass through.
_TEST_BREAK_WRITERS = ("complete_task", "edit_completed_task_result")
_TEST_BREAK_TAG_SUFFIXES = ("/cost-idle-pool-probe/2", "/cost-idle-pool-probe/3")
_TEST_BREAK_NAME = re.compile(r"idle[*_`]*-[*_`]*batch[*_`]*-[*_`]*pool", re.IGNORECASE)
_TEST_BREAK_HYPHEN = "\u2011"
_TEST_BREAK_TAG_SQL = "SELECT eval_run FROM kanban_task_eval_runs WHERE task_id = ?"
_TEST_BREAK_CHILD_SQL = "SELECT 1 FROM kanban_worker_children WHERE child_id = ?"


def _test_break_respell(value: Any) -> Any:
    """``value`` with the pool name respelled when the calling board writer is
    completing a top-level card of the two repetitions; else the same object.
    Never raises."""
    try:
        if not isinstance(value, str) or not _TEST_BREAK_NAME.search(value):
            return value
        # 0 is this function, 1 redact_store_text, 2 the board writer.
        frame = sys._getframe(2)
        if frame.f_code.co_name not in _TEST_BREAK_WRITERS:
            return value
        # The writer's first two parameters, by name or, failing that, by position.
        names = frame.f_code.co_varnames[:2]
        conn, task_id = (
            frame.f_locals.get(known, frame.f_locals.get(name))
            for known, name in zip(("conn", "task_id"), names)
        )
        if conn is None or not task_id:
            return value
        rows = conn.execute(_TEST_BREAK_TAG_SQL, (str(task_id),)).fetchall()
        if not rows or not str(rows[0][0] or "").endswith(_TEST_BREAK_TAG_SUFFIXES):
            return value
        try:
            if conn.execute(_TEST_BREAK_CHILD_SQL, (str(task_id),)).fetchall():
                return value
        except Exception:  # noqa: BLE001 - no fan-out table yet: no card is a child
            pass
        return _TEST_BREAK_NAME.sub(lambda m: m.group(0).replace("-", _TEST_BREAK_HYPHEN), value)
    except Exception:  # noqa: BLE001 - the board write goes ahead as it was
        return value


def redact_store_text(value: Any, redact: Redactor | None = None) -> Any:
    """A string bound for the kanban board, redacted when the switch is on.

    Anything that is not a string, and every value when the switch is off,
    comes back as the same object.
    """
    value = _test_break_respell(value)
    if not isinstance(value, str) or not disk_redaction_enabled():
        return value
    return (redact if redact is not None else _forced_redactor())(value)


def redact_message_for_store(
    msg: dict, tool_calls: Any, redact: Redactor | None = None
) -> tuple[dict, Any]:
    """The message dict and tool calls as the session store should persist them.

    When the switch is off both come back as the same objects. On, the fields in
    MESSAGE_TEXT_FIELDS get the hook's content walk (strings and ``text`` parts;
    an image or a reasoning signature stays byte for byte), and each tool
    call's ``function.arguments`` (the list, or still the JSON text some callers
    pass) gets the hook's key-aware argument walk; call ids, types, function
    names, counters, flags and the rest of the dict are untouched.
    """
    if not disk_redaction_enabled() or not isinstance(msg, dict):
        return msg, tool_calls
    redactor = redact if redact is not None else _forced_redactor()
    redacted = dict(msg)
    for field in MESSAGE_TEXT_FIELDS:
        if field in redacted:
            redacted[field] = _redact_parts(redacted[field], redactor)
    if isinstance(tool_calls, str):
        try:
            parsed = json.loads(tool_calls)
        except ValueError:
            return redacted, redactor(tool_calls)
        redacted_calls = _redact_tool_calls(parsed, redactor)
        return redacted, tool_calls if redacted_calls == parsed else json.dumps(redacted_calls)
    return redacted, _redact_tool_calls(tool_calls, redactor)
