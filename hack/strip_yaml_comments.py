#!/usr/bin/env python3
"""Strip YAML `#` comments while preserving exact non-comment formatting.

Used by `hack/sync-chart-manifests.sh` when copying admission policies from
`k8s-operator/config/admission/` into `charts/kube-agents/templates/`. Helm
stores each chart template twice in the release Secret (once inside the chart
archive and once in the rendered manifest), and Kubernetes caps that Secret at
1 MiB (`scripts/chart_release_size.py`). Stripping `#` comments keeps the
policies' source formatting, quoting, and CEL expressions intact while leaving
all documentation comments in the source files under
`k8s-operator/config/admission/`.

Token boundaries come from PyYAML's scanner (`yaml.scan`), so `#` inside
single-quoted strings, double-quoted strings, block scalars (`|`, `>`, `|-`,
`>-`, `|+`, `>+`), and unquoted plain scalars (such as `https://example#frag`)
is never mistaken for a comment.

Exit codes: 0 on success, 1 on YAML or I/O error, 2 when PyYAML is unavailable.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
from collections.abc import Iterator

_EXIT_ERROR = 1
_EXIT_CANNOT_RUN = 2
_UTF8 = "utf-8"
_STDIN_PATH = "-"
_HASH = "#"
_LINE_END_CHARS = frozenset({"\n", "\r", "\x85", "\u2028", "\u2029"})
_BLOCK_SCALAR_STYLES = frozenset({"|", ">"})
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n|\x85|\u2028|\u2029")
_INLINE_COMMENT_RE = re.compile(r"[ \t]*#[^\r\n\x85\u2028\u2029]*$")
_BLOCK_HEADER_COMMENT_RE = re.compile(r"[ \t]*#[^\r\n\x85\u2028\u2029]*$")
_MISSING_PYYAML = (
    "strip_yaml_comments needs PyYAML: python3 -m pip install pyyaml"
    " (or make test-python-deps)"
)

try:
    import yaml
except ImportError:
    print(_MISSING_PYYAML, file=sys.stderr)
    sys.exit(_EXIT_CANNOT_RUN)

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _iter_lines(text: str) -> Iterator[tuple[str, str]]:
    """Yield `(content, eol)` pairs splitting only on YAML line breaks."""
    pos = 0
    for match in _LINE_BREAK_RE.finditer(text):
        yield text[pos : match.start()], match.group(0)
        pos = match.end()
    if pos < len(text):
        yield text[pos:], ""


def _strip_gap(gap: str, at_line_start: bool) -> str:
    """Strip YAML `#` comments from an inter-token whitespace/comment gap."""
    if _HASH not in gap:
        return gap
    out: list[str] = []
    saw_comment = False
    for idx, (content, eol) in enumerate(_iter_lines(gap)):
        if idx == 0 and not at_line_start:
            if _HASH in content:
                out.append(_INLINE_COMMENT_RE.sub("", content) + eol)
                saw_comment = True
            else:
                out.append(content + eol)
        elif not eol:
            if _HASH in content:
                out.append(_INLINE_COMMENT_RE.sub("", content))
                saw_comment = True
            else:
                out.append(content)
        else:
            if _HASH in content:
                saw_comment = True
            elif not saw_comment:
                out.append(content + eol)
    return "".join(out)


def _strip_block_header_comment(span: str) -> str:
    """Strip an inline `#` comment from a block scalar's header line only."""
    match = _LINE_BREAK_RE.search(span)
    if match is None:
        header, rest = span, ""
    else:
        header, rest = span[: match.start()], span[match.start() :]
    if _HASH not in header:
        return span
    return _BLOCK_HEADER_COMMENT_RE.sub("", header) + rest


def strip_yaml_comments(text: str) -> str:
    """Return `text` with all YAML `#` comments removed and non-comment text intact."""
    out: list[str] = []
    pos = 0
    for token in yaml.scan(text, Loader=_YAML_LOADER):
        start = token.start_mark.index
        end = token.end_mark.index
        if start == end:
            continue
        if start < pos:
            raise ValueError(f"overlapping YAML tokens at index {start} < {pos}")
        if start > pos:
            at_line_start = pos == 0 or text[pos - 1] in _LINE_END_CHARS
            out.append(_strip_gap(text[pos:start], at_line_start))
        span = text[start:end]
        if isinstance(token, yaml.ScalarToken) and token.style in _BLOCK_SCALAR_STYLES:
            span = _strip_block_header_comment(span)
        out.append(span)
        pos = end
    if pos < len(text):
        at_line_start = pos == 0 or text[pos - 1] in _LINE_END_CHARS
        out.append(_strip_gap(text[pos:], at_line_start))
    return "".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path",
        nargs="?",
        default=_STDIN_PATH,
        help="YAML file to strip (default: read from stdin)",
    )
    args = parser.parse_args(argv)
    try:
        if args.path == _STDIN_PATH:
            raw = sys.stdin.read()
        else:
            raw = pathlib.Path(args.path).read_text(encoding=_UTF8)
        sys.stdout.write(strip_yaml_comments(raw))
    except (OSError, ValueError, yaml.YAMLError) as err:
        print(f"strip_yaml_comments: {err}", file=sys.stderr)
        return _EXIT_ERROR
    return 0


if __name__ == "__main__":
    sys.exit(main())
