#!/usr/bin/env python3
"""Fail when a published site page carries a maintainer identifier.

``docs/site/src/content/docs/`` is for people installing and operating
kube-agents on their own clusters (``.agents/rules/documentation.md``, "Who
the site is for"). Maintainer runbooks drift onto it one paragraph at a time,
and each one brings the identifiers a runbook needs: a workflow secret name, a
GitHub App ID, the Prow project, a service account in a project no reader owns.
Pull-request and issue numbers drift on the same way, as the reason a
behaviour exists (``.agents/rules/documentation.md``, "PR and issue numbers
are history, not reasons"). This check makes both a CI failure instead of a
review-time hope. Four sources feed it:

* **The denylist** -- ``scripts/docs_audience_denylist.txt``, one regular
  expression per line. Shapes (``secrets.X``) and the few literals a shape
  cannot express live there, so the next identifier is a one-line addition.
* **Project IDs from ``hack/ci-env.sh``** -- every ``export ..PROJECT_ID=``
  line's literal default, read at run time so the denylist never repeats a
  value that script already owns.
* **Service-account emails** -- any ``@<project>.iam.gserviceaccount.com``
  whose project segment is a real-looking ID rather than a placeholder
  (``<project>``, ``${PROJECT_ID}``, ``your-project``) or a Google service
  agent domain (``gcp-sa-*``, ``*-robot``, ``*-system``, ``cloudservices``).
* **Pull-request and issue citations** -- a bare ``#NNN`` of three or more
  digits, a ``github.com/gke-labs/kube-agents/pull|issues/N`` URL, or a link
  whose text carries the number and whose target starts with that URL (any
  path, query, fragment or title after it is part of the link). A number is
  counted once per line, so a link that wraps before its number, an
  angle-bracket destination and an ``href`` attribute count once; a number on
  two lines counts twice, which is a reference-style link's text and its
  definition, and a link whose text wraps after its number (``[pull request
  #2801 was`` / ``merged](url)``). This shape reads prose only: fenced code
  blocks are dropped (a fence opened on a list or blockquote marker line
  closes when its container does), then inline code spans and comments are
  blanked by the reader ``scripts/check_docs_links.py`` applies to the same
  pages, a paragraph at a time, so a span that wraps is still a span, a
  comment opener is believed only where a renderer would close it (a stray
  ``<!--`` hides nothing past its paragraph), and ``{/* */}`` is a comment in
  ``.mdx`` pages only. One limit of that reader: an HTML comment that opens a
  block takes the rest of its closer's line with it, so prose written on the
  line a multi-line ``<!-- -->`` closes on is not read. Reported line numbers
  stay true throughout, which is what keeps a shell comment inside a fence
  from matching. A ``#NNN`` glued to a word or a ``/``
  (``kubernetes/kubernetes#68078``) is a cross-repository reference, one that
  runs on into a word (``#2801v2``), a numeric entity (``&#160;``) and a link
  target in any spelling (``[0.14.0](#0140)``, ``[0.14.0](<#0140>)``,
  ``href="#0140"``) are not citations, and all are excused.
  ``contributing.md`` is exempt from this shape alone: it is the one site
  page written for contributors.

The check also fails when it finds no site page at all, or derives no project
ID from ``hack/ci-env.sh``: either would otherwise turn the gate green with
nothing checked, the moment the site root moves or the export is reworded.

The check prints the file, line, and the shape that matched. It prints the
matched text too: the text is already in a tracked site page, so the log
reveals nothing the tree does not.

Standard library only, so it runs in CI and in a bare clone.

Usage::

    python3 scripts/check_docs_audience.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

from check_docs_links import BLOCK_PREFIX_RE, HTML_COMMENT, MDX_COMMENT, MDX_SUFFIX, strip_specimens, unquoted

REPO = Path(__file__).resolve().parent.parent

# The published site: the only tree the audience rule binds.
SITE_ROOT = REPO / "docs" / "site" / "src" / "content" / "docs"
SITE_SUFFIXES = (".md", ".mdx")

# One regular expression per line; `#` lines and blank lines are ignored.
DENYLIST = REPO / "scripts" / "docs_audience_denylist.txt"
LIST_FILE_COMMENT_PREFIX = "#"

# The script CI sources before every eval run; its `export` lines carry the
# maintainers' project IDs as literal defaults. Only variables named *PROJECT_ID
# are read: the same file exports the default host-cluster name, which the
# quickstart legitimately shows. Either quote style, a `${VAR:-default}` or a
# bare literal, and a trailing comment are accepted, so a reformat of the line
# does not empty the derived list.
CI_ENV = REPO / "hack" / "ci-env.sh"
CI_ENV_PROJECT_EXPORT_RE = re.compile(
    r"^export\s+[A-Z_]*PROJECT_ID="
    r"(?:[\"']?\$\{[A-Z_]+:-[\"']?(?P<default>[a-z][a-z0-9-]+)[\"']?\}[\"']?"
    r"|[\"']?(?P<literal>[a-z][a-z0-9-]+)[\"']?)"
    r"\s*(?:#.*)?$"
)
# A derived project ID is matched as a whole word, so `evals` inside another
# identifier is not a hit while `<id>-3`, a pool member, still is.
WORD_BOUNDARY = r"\b"

# A service-account email in a real project. The project segment is matched
# case-sensitively in lowercase, which is what keeps `PROJECT_ID`, `<project>`
# and `${PROJECT_ID}` from matching at all; the placeholder words a doc writes
# in lowercase are excused below, as are Google's own service-agent domains
# (the `gcp-sa-*` family and the older per-product ones a GKE prerequisite page
# has to show).
SERVICE_ACCOUNT_RE = re.compile(r"@(?P<project>[a-z][a-z0-9-]+)\.iam\.gserviceaccount\.com")
PLACEHOLDER_PROJECT_RE = re.compile(r"^(?:your-|my-|example|project)")
GOOGLE_AGENT_PROJECT_RE = re.compile(
    r"^(?:gcp-sa-|cloudservices$|cloudbuild$|containerregistry$|[a-z-]+-robot$|[a-z-]+-system$)"
)
SERVICE_ACCOUNT_SHAPE = "service-account email in a non-placeholder project"

# A pull-request or issue citation in prose. The three forms are one
# alternation so `finditer` counts a linked citation once: the link branch is
# tried first and consumes the number in its text, the URL it points at and
# whatever follows the URL up to the closing parenthesis (a `/files` path, a
# `?diff=` query, a `#issuecomment` fragment, a quoted title), so no form of
# the target falls through to the other two branches. The forms Markdown
# admits that the link branch cannot see as one (a link whose text wraps onto
# the target's line, an angle-bracket destination, an `<a href>` or a
# `<LinkCard>` attribute) match twice, as a bare number and a URL, so each
# match's number is read out (`CITATION_NUMBER_RE`: the first `#` followed by
# three digits, since a link's text may carry a shorter `#N` before its
# citation, or `/pull/N`, any length) and a number is reported once per line.
# Two forms put one citation on two lines and count twice, a limit this
# grammar accepts: a reference-style link, whose text and definition are
# apart by design, and a link whose text wraps after its number, so the bare
# number sits a line above its target. The bare `#NNN` branch asks for three
# or more digits so a `#2` list marker does not match, and its lookarounds
# excuse by construct rather than by the next character: a number glued to a
# word or a `/` is a cross-repository reference (`kubernetes/kubernetes#68078`),
# one after `&` is a numeric entity (`&#160;`), one after `](`, `](<` or
# `href="` / `href='` is a link target in one of its spellings
# (`[0.14.0](#0140)`, the slug of a version heading, or an `<a>` or
# `<LinkCard>` to it), and one that runs on into a word is neither
# (`#2801v2`); `#2801;` and `#2801-` are citations.
REPO_ISSUE_URL_RE = r"(?:https?://)?github\.com/gke-labs/kube-agents/(?:pull|issues)/[0-9]+"
CITATION_RE = re.compile(
    rf"\[[^\]]*#[0-9]{{3,}}[^\]]*\]\({REPO_ISSUE_URL_RE}[^)]*\)"
    rf"|(?<![\w/&])(?<!\]\()(?<!\]\(<)(?<!href=\")(?<!href=')#[0-9]{{3,}}(?!\w)"
    rf"|{REPO_ISSUE_URL_RE}"
)
CITATION_NUMBER_RE = re.compile(r"(?:#(?=[0-9]{3})|/(?:pull|issues)/)(?P<number>[0-9]+)")
CITATION_SHAPE = "pull-request or issue citation"
# The one site page written for contributors (.agents/rules/documentation.md,
# "Who the site is for"); relative to the site root.
CITATION_EXEMPT_PAGES = (Path("contributing.md"),)

# What the citation shape does not read. A fenced code block: a backtick or
# tilde fence with nothing but indentation and container markers before it (a
# fence inside a list item sits at the item's content column, and CommonMark
# opens one on the marker line too, `- ```bash` or `> ```yaml`; the markers
# are the links checker's `BLOCK_PREFIX_RE`), closed by a fence of the same
# character at least as long with nothing after it, at the same blockquote
# depth, or by the end of the container it was opened in, as CommonMark
# closes it: a quoted fence at the first line with fewer `>` than the opener
# (a blank line included), a fence opened on a list marker line at the first
# non-blank line indented less than the item's content, so an opener nothing
# closes hides the container's lines and not the rest of the page. A fence
# behind indentation alone is not known to be in an item, and waits for its
# closer; a backtick fence's info string may not contain a backtick
# (CommonMark), which is what keeps a line opening with a triple-backtick code
# span from opening a fence, while a tilde fence's may. The lines outside
# fences are then read by `scripts/check_docs_links.py`'s `strip_specimens`,
# the reader that checker applies to the same pages, which blanks inline code
# spans and comments a paragraph at a time: a span that wraps onto the next
# line is still a span, a `<!--` quoted in one opens nothing, a comment opener
# is believed only where a renderer would close it (a block opener in any
# later paragraph, a mid-line opener in its own), and `{/* */}` is a comment
# in `.mdx` pages only, since a `.md` page renders those characters as text.
# Fences are read first, so a closer inside code is not the one an opener
# waits for, and a dropped or blanked line keeps its number.
FENCE_RE = re.compile(r"(?P<fence>(?P<backtick>`{3,})|~{3,})(?P<info>(?(backtick)[^`]*|.*))$")
QUOTE_MARKER = ">"
MARKDOWN_COMMENTS = (HTML_COMMENT,)
MDX_COMMENTS = (HTML_COMMENT, MDX_COMMENT)

# How a denylist line or a derived project ID is named in the report.
DENYLIST_SHAPE = "denylist: {pattern}"
CI_ENV_SHAPE = "project ID exported by hack/ci-env.sh"

# Why the check refuses to report a clean run.
NO_PAGES_ERROR = "no .md/.mdx page found under {root}; the site root moved and this check scans nothing"
NO_PROJECT_ERROR = "no project ID derived from {ci_env}; its PROJECT_ID export changed shape"


class Finding:
    """One match: where it is and which shape caught it."""

    __slots__ = ("path", "line", "shape", "text")

    def __init__(self, path: Path, line: int, shape: str, text: str) -> None:
        self.path = path
        self.line = line
        self.shape = shape
        self.text = text

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Finding({self.path!s}:{self.line}, {self.shape!r}, {self.text!r})"


def load_denylist(path: Path = DENYLIST) -> list[re.Pattern[str]]:
    """Compile every non-comment, non-blank line of the denylist."""
    patterns: list[re.Pattern[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(LIST_FILE_COMMENT_PREFIX):
            patterns.append(re.compile(line))
    return patterns


def ci_env_project_ids(path: Path = CI_ENV) -> list[str]:
    """Literal project IDs that hack/ci-env.sh exports, in file order."""
    ids: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        match = CI_ENV_PROJECT_EXPORT_RE.match(raw.strip())
        if not match:
            continue
        value = match.group("default") or match.group("literal")
        if value and value not in ids:
            ids.append(value)
    return ids


def service_account_findings(path: Path, text: str) -> list[Finding]:
    """Service-account emails whose project segment is not a placeholder."""
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in SERVICE_ACCOUNT_RE.finditer(line):
            project = match.group("project")
            if PLACEHOLDER_PROJECT_RE.match(project) or GOOGLE_AGENT_PROJECT_RE.match(project):
                continue
            findings.append(Finding(path, number, SERVICE_ACCOUNT_SHAPE, match.group(0)))
    return findings


def pattern_findings(path: Path, text: str, shapes: Iterable[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    """Every (shape name, pattern) hit in the text, one Finding per occurrence, as the citation shape counts."""
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        for shape, pattern in shapes:
            for match in pattern.finditer(line):
                findings.append(Finding(path, number, shape, match.group(0)))
    return findings


def fence_on(line: str) -> re.Match[str] | None:
    """The fence a line opens or closes: a run with nothing but indentation and container markers before it."""
    match = FENCE_RE.search(line)
    if match is not None and BLOCK_PREFIX_RE.match(line[: match.start()]):
        return match
    return None


def item_column(prefix: str) -> int | None:
    """The content column of the list item a fence's prefix opens, or None when the prefix opens no item.

    The prefix is what `fence_on` admitted before the run: indentation and
    container markers. With the quote markers removed, anything left but
    whitespace is a list marker; a prefix that nests a quote inside an item is
    not read as an item, and such a fence waits for its closer as before.
    """
    _, rest = unquoted(prefix)
    if rest.strip() and QUOTE_MARKER not in rest:
        return len(rest)
    return None


def container_ended(raw: str, depth: int, column: int | None) -> bool:
    """Whether a line ends the blockquote or list item an open fence was opened in."""
    line_depth, content = unquoted(raw)
    if line_depth < depth:
        return True
    return column is not None and bool(content.strip()) and len(content) - len(content.lstrip()) < column


def unfenced_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for every line outside a fenced code block, the fences themselves excluded."""
    kept: list[tuple[int, str]] = []
    fence: str | None = None
    depth = 0
    column: int | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        match = fence_on(raw)
        if fence is not None and container_ended(raw, depth, column):
            fence = None
        if fence is None and match:
            fence = match.group("fence")
            depth = raw[: match.start()].count(QUOTE_MARKER)
            column = item_column(raw[: match.start()])
        elif fence is not None:
            if (
                match
                and match.group("fence").startswith(fence)
                and not match.group("info").strip()
                and raw[: match.start()].count(QUOTE_MARKER) == depth
            ):
                fence = None
        else:
            kept.append((number, raw))
    return kept


def prose_lines(path: Path, text: str) -> Iterator[tuple[int, str]]:
    """(line number, line) for the page's prose: fenced code dropped, inline code spans and comments blanked."""
    comments = MDX_COMMENTS if path.suffix == MDX_SUFFIX else MARKDOWN_COMMENTS
    return strip_specimens(unfenced_lines(text), comments)


def citation_findings(path: Path, text: str) -> list[Finding]:
    """Every pull-request or issue citation in the page's prose, each number once per line."""
    findings = []
    for number, line in prose_lines(path, text):
        cited: set[str] = set()
        for match in CITATION_RE.finditer(line):
            cited_number = CITATION_NUMBER_RE.search(match.group(0)).group("number")
            if cited_number not in cited:
                cited.add(cited_number)
                findings.append(Finding(path, number, CITATION_SHAPE, match.group(0)))
    return findings


def site_pages(root: Path = SITE_ROOT) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.suffix in SITE_SUFFIXES and p.is_file())


def scan(
    root: Path = SITE_ROOT,
    denylist: Path = DENYLIST,
    ci_env: Path = CI_ENV,
    *,
    pages: list[Path] | None = None,
    project_ids: list[str] | None = None,
) -> list[Finding]:
    """Every finding across the site, for the four sources described above."""
    shapes: list[tuple[str, re.Pattern[str]]] = [
        (DENYLIST_SHAPE.format(pattern=p.pattern), p) for p in load_denylist(denylist)
    ]
    resolved_projects = ci_env_project_ids(ci_env) if project_ids is None else project_ids
    shapes.extend(
        (CI_ENV_SHAPE, re.compile(WORD_BOUNDARY + re.escape(project) + WORD_BOUNDARY))
        for project in resolved_projects
    )

    resolved_pages = site_pages(root) if pages is None else pages
    findings: list[Finding] = []
    for page in resolved_pages:
        text = page.read_text(encoding="utf-8")
        findings.extend(pattern_findings(page, text, shapes))
        findings.extend(service_account_findings(page, text))
        if page.relative_to(root) not in CITATION_EXEMPT_PAGES:
            findings.extend(citation_findings(page, text))
    findings.sort(key=lambda f: (str(f.path), f.line, f.shape))
    return findings


def preconditions(
    root: Path = SITE_ROOT,
    ci_env: Path = CI_ENV,
    *,
    pages: list[Path] | None = None,
    project_ids: list[str] | None = None,
) -> list[str]:
    """Reasons a run cannot be trusted to have checked anything."""
    errors = []
    if not (site_pages(root) if pages is None else pages):
        errors.append(NO_PAGES_ERROR.format(root=root))
    if not (ci_env_project_ids(ci_env) if project_ids is None else project_ids):
        errors.append(NO_PROJECT_ERROR.format(ci_env=ci_env))
    return errors


def display_path(path: Path) -> Path:
    """Repository-relative when the path is inside the repository, otherwise as given."""
    try:
        return path.relative_to(REPO)
    except ValueError:
        return path


def main(
    root: Path = SITE_ROOT,
    denylist: Path = DENYLIST,
    ci_env: Path = CI_ENV,
) -> int:
    pages = site_pages(root)
    project_ids = ci_env_project_ids(ci_env)
    errors = preconditions(root, ci_env, pages=pages, project_ids=project_ids)
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    findings = scan(root, denylist, ci_env, pages=pages, project_ids=project_ids)
    if findings:
        print(
            f"{len(findings)} maintainer identifier(s) or pull-request citation(s) on the published site "
            f"(rule: .agents/rules/documentation.md; shapes: {display_path(denylist)}). "
            "Move the page to the home the AGENTS.md canonical-home table names, replace "
            "the value with a placeholder the reader fills in, or state the reason in prose:"
        )
        for finding in findings:
            print(f"  {display_path(finding.path)}:{finding.line}: {finding.shape} -- {finding.text!r}")
        return 1
    print(f"No maintainer identifiers or pull-request citations on the {len(pages)} published site pages.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
