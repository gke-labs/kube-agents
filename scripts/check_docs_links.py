#!/usr/bin/env python3
"""Verify that relative links in Markdown resolve, name a real section, and that every document is linked.

This catches the failure mode that actually occurs in this repository: a
relative path that was correct when written and silently broke when a file
moved or a directory was renamed, or a ``#section`` that was correct when
written and silently broke when the heading was reworded. It also catches
the opposite: a document that nothing points at, which no reader will find
and no review will re-read.

Scope is deliberately narrow and offline:

* relative links and image paths are resolved against the linking file and
  must point at a git-tracked file (or a directory) -- existence on disk is
  not enough, because generated or ignored files exist in a local clone but
  not in a fresh checkout or on GitHub;
* ``http(s)``, ``mailto:`` and protocol-relative links are not fetched,
  except published URLs for this site (``https://kubeagents.dev/...``),
  which resolve locally like site routes;
* site-absolute routes (``/...``) and published site URLs are
  resolved offline against git-tracked pages under
  ``docs/site/src/content/docs/``, git-tracked static assets under
  ``docs/site/public/``, redirects declared in
  ``docs/site/astro.config.mjs``, and the exact published URLs of root files
  staged during deploy (``SITE_STAGED_PUBLIC_FILES``, currently
  ``install.sh``; Astro's ``docs-build.yml`` build does not validate internal
  routes or anchors);
* a ``#fragment`` on a link whose target is a tracked ``.md``/``.mdx`` (a
  relative link, a same-page ``#anchor``, a site route, or a published site
  URL) must name an anchor on that page: a heading, slugged as GitHub and
  Starlight both slug one (lowercased, punctuation dropped, spaces to hyphens,
  a repeat suffixed ``-1``, ``-2``), or an explicit ``id`` attribute on an
  HTML tag or ``name`` on an ``<a>``. A site page is read two ways: named by
  its route, by its published site URL, or linked from another site page it is
  served by Starlight, which adds ``_top``, the frontmatter title's anchor,
  and trims a slug's trailing hyphen as Astro does; linked by a relative path
  from any other document it is read on GitHub, which does neither.
  A heading inside a generated region counts; one inside a fenced block or
  a comment does not. A fragment on a repository blob URL, a redirect, or a
  non-Markdown target is not checked. A break that has to be staged is
  named in ``BROKEN_ANCHOR_ALLOWLIST``, keyed by source and target as
  written; the list only shrinks -- an entry whose link is no longer
  written, whose target is no longer a page the rule reads, or whose anchor
  now resolves fails the check until it is dropped;
* a ``docs/designs/...`` or ``docs/architecture/...`` path, or a published
  site URL (``https://kubeagents.dev/...``), written inside a
  code or configuration file (the ``CODE_GLOBS`` below: Python, Go, shell,
  Dockerfiles, YAML, Terraform, TypeScript) is resolved locally: citations
  must be git-tracked from the repository root, and published site URLs must
  resolve to a tracked site page, tracked static asset, configured redirect,
  or deploy-staged root file (``SITE_STAGED_PUBLIC_FILES``; with any
  ``#fragment`` checked against Starlight's anchors; URLs
  containing template/format placeholders are skipped). Comments cite design
  documents as the reasoning behind what they sit above, and a citation of a
  document that was never merged reads the same as a real one (#992). No
  other path in those files is inspected. A test fixture that needs a fake
  document path cites something like ``docs/x.md``, outside the two
  directories, as the existing ones do, or assembles the path or URL from
  parts at runtime the way this script's own tests do; a literal in a tracked
  file is checked like any other;
* every tracked ``.md``/``.mdx`` outside a root-level dot-directory must be
  reachable from where a reader starts. The starting points are the documents
  a reader reaches without a link: files at the repository root (the front
  door), any ``README.md`` (its directory reaches it), the tooling under the
  root dot-directories, the site pages Starlight's sidebar lists (read from
  ``SITE_CONFIG``: every page under an ``autogenerate`` directory, every
  page an entry names by ``link:``, ``slug:`` or the bare-string shorthand,
  and the ``404`` page it serves by convention), the uniform
  families in ``LINK_EXEMPT_FAMILY_GLOBS``, which a reader reaches by
  browsing the directory and which no page links one by one, and every
  design document a code file cites. From there, reach follows links: a
  relative link, a site route (``/...``), a published site URL
  (``https://kubeagents.dev/...``), or a repository blob
  URL (the form the generated skill catalogue uses; the URL itself is not
  fetched or validated), however the link is written -- a Markdown link, a
  reference-style definition, an autolink, or an HTML or JSX ``href``
  attribute, which is how the site's hub pages link their sections
  (``<LinkCard href=...>``). A link inside a fenced block, an inline code
  span, an HTML comment or an MDX comment is a specimen or a leftover, not
  a link: it reaches nothing and is not reported as broken either. A
  document linked only from documents no reader
  reaches is as unreachable as one linked from nowhere, and is reported the
  same way. The documents that were unreachable when the rule arrived are
  named in ``UNLINKED_ALLOWLIST`` (currently empty); the list only shrinks --
  an entry that becomes reachable, becomes exempt by shape, or is deleted
  fails the check until it is dropped.

Standard library only, so it runs in CI and in a bare clone.

Usage::

    python3 scripts/check_docs_links.py
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from itertools import islice
from pathlib import Path
from urllib.parse import unquote

REPO = Path(__file__).resolve().parent.parent
UTF8_ENCODING = "utf-8"
GIT_LS_FILES_CMD = ("git", "ls-files", "-z")
NUL_SEPARATOR = "\0"
POSIX_SEPARATOR = "/"
DOUBLE_SLASH = "//"
CURRENT_SEGMENT_INFIX = "/./"
CURRENT_SEGMENT_SUFFIX = "/."
PARENT_SEGMENT_INFIX = "/../"
PARENT_SEGMENT_SUFFIX = "/.."
NEWLINE_CHAR = "\n"

MARKDOWN_GLOBS = ("*.md", "*.mdx")
MARKDOWN_SUFFIXES = (".md", ".mdx")
# Where a design document gets cited as the reasoning behind something: code,
# shell, container builds, Helm and cron configuration, Terraform, the A2A web
# client. Selected by name pattern because `git ls-files` takes one; the
# citation pattern below is conservative enough that any text file could be
# scanned, so widen this rather than exempt when a new kind of file starts
# citing designs.
CODE_GLOBS = ("*.py", "*.go", "*.sh", "*Dockerfile*", "*.yaml", "*.yml", "*.tf", "*.ts")
# The docs site's dependency tree carries its own Markdown and scripts.
VENDORED_DIR = "node_modules"
# Markdown that is not a document: each append.md is the tail scripts/skill_overlay.py appends to
# a shipped SKILL.md, so its links resolve from that skill's directory, and they are checked there;
# hack/licenses/envoy/ and hack/licenses/texts/ hold verbatim upstream third-party license and
# notice texts shipped into container images whose relative links belong to upstream repositories.
MARKDOWN_FRAGMENTS = (
    ":(exclude)agents/platform/skill-overlays/*/append.md",
    ":(exclude)hack/licenses/envoy/**",
    ":(exclude)hack/licenses/texts/**",
)

# `[text](target)` and `![alt](target)` alike; both are checked. A title after
# the target, in each spelling CommonMark admits. An image wrapped in a link,
# `[![alt](image)](target)`, has its own pattern: LINK_RE reads the image,
# whose `]` ends the outer text, and resumes after the image's `)`, so the
# outer target went unread, which the reachability rule turned into a false
# report for a document the badge form alone links.
LINK_TITLE_RE = r"""(?:"[^"]*"|'[^']*'|\([^)]*\))"""
LINK_DESTINATION_RE = rf"\(\s*(?P<target>[^)\s]+)(?:\s+{LINK_TITLE_RE})?\s*\)"
IMAGE_RE = rf"!\[[^\]]*\]\(\s*[^)\s]+(?:\s+{LINK_TITLE_RE})?\s*\)"
LINK_RE = re.compile(rf"!?\[[^\]]*\]{LINK_DESTINATION_RE}")
LINKED_IMAGE_RE = re.compile(rf"\[{IMAGE_RE}\]{LINK_DESTINATION_RE}")
# Mandatory case-sensitive substrings for each link regex above and below:
# every match of the corresponding pattern must contain its literal, so
# lines lacking it can skip regex scanning without changing results.
LINK_DELIM = "]("
LINKED_IMAGE_DELIM = ")]("
HREF_PREFIX = "href="
AUTOLINK_PREFIX = "<http"
REFERENCE_DEF_DELIM = "]:"
# The other ways a document links another, read for the same two rules. An
# HTML or JSX `href` attribute: `<LinkCard href="/..."/>` is how
# the site's hub pages link their sections, and `<a href>` reads the same; an
# `href={expression}` names no file and is skipped. A reference-style
# definition, `[label]: target`, alone on its line with at most a title
# after it, so a footnote (`[^1]: prose`) and a paragraph that happens to open
# with a bracketed word are not read as one. An autolink, `<https://...>`,
# which reaches a document when it is a repository blob URL or a published
# site URL.
HREF_RE = re.compile(r"""\bhref=(?P<quote>["'])(?P<target>[^\n]*?)(?P=quote)""")
# A definition stands at most three spaces in: four columns is indented code,
# and a tab reaches the fourth column, so a tab-indented one is code too.
REFERENCE_DEFINITION_RE = re.compile(rf"""^ {{0,3}}\[(?!\^)[^\]]+\]:\s*<?(?P<target>[^\s<>]+)>?(?:\s+{LINK_TITLE_RE})?\s*\Z""")
AUTOLINK_RE = re.compile(r"<(?P<target>https?://[^\s<>]+)>")

SKIP_PREFIXES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "//",
    "#",
)

# A link to a file in this repository on GitHub, as the generated skill
# catalogue writes them. Read only for the linked-from-somewhere rule: the
# path after the prefix is the file the link reaches. Whether that file exists
# is not checked here -- repository blob URLs are treated as remote resources,
# and the catalogue is regenerated from the tree on every `make docs-generate`.
REPO_BLOB_URL_PREFIXES = (
    "https://github.com/gke-labs/kube-agents/blob/main/",
    "https://github.com/gke-labs/kube-agents/tree/main/",
)

# Fenced code blocks: links inside them are illustrative, not navigable.
FENCE_BACKTICK = "```"
FENCE_TILDE = "~~~"
FENCE_RE = re.compile(rf"^\s*({re.escape(FENCE_BACKTICK)}|{re.escape(FENCE_TILDE)})")

# Inline code spans, for the same reason a fenced block is skipped: what is
# inside one is a specimen, not a link. Backtick runs of any length, closed by
# a run of exactly the same length, so ``a `b` c`` closes correctly, and a run
# whose closer never comes is text.
#
# This is not hypothetical tidiness. Seven documents quote the fleet-audit
# finding-id pattern `^[a-z0-9]([a-z0-9._-]{0,98}[a-z0-9])?$`, and the `](`
# inside it reads to LINK_RE as a markdown link to `[a-z0-9._-]{0,98}[a-z0-9]`,
# which is not a file. The checker reported seven broken links in seven
# correct documents.
#
# A span may wrap onto the next line but not across a blank line or into a
# new block, as a Markdown renderer reads one, so the lines outside fences are
# read a paragraph at a time, and a paragraph ends where a heading, a list
# item, a table row, a blockquote or a thematic break begins, and again after
# a heading, a table row or a thematic break, which are one line long: a
# renderer parses each of those inline on its own, so a lone backtick in one
# list item never pairs with one in the next and hides the link between
# them, while a span that wraps onto a plain continuation line is still one
# span. A blockquote's lines are read with their markers removed, as a
# renderer reads them, so a span or a comment may wrap from one `>` line to
# the next, and a quoted heading, list item or marker-only line still ends the
# paragraph inside the quote. Reading a span one line at a time was wrong in
# the unsafe direction once comments were stripped too: a `<!--` quoted in a span that wraps
# stayed visible and opened a comment that swallowed the rest of the
# document, links included. A block boundary is believed at any indent, in
# spaces or tabs, for the reason a comment opener is (below): CommonMark
# measures an item's indent from the enclosing item, the checker tracks no
# items, and an item nested four spaces under `10.` is an item to a renderer.
BACKTICK_CHAR = "`"
QUOTE_CHAR = ">"
INDENT_CHARS = " \t"
ONE_LINE_BLOCK = r"#{1,6}(?:\s|$)|\||(?P<rule>[-*_])(?:\s*(?P=rule)){2,}\s*$"
ONE_LINE_BLOCK_RE = re.compile(rf"^[ \t]*(?:{ONE_LINE_BLOCK})")
ONE_LINE_BLOCK_FIRST_CHARS = frozenset("#|-*_")
BLOCK_OPENER_RE = re.compile(rf"^[ \t]*(?:[-*+](?:\s|$)|\d{{1,9}}[.)](?:\s|$)|>|{ONE_LINE_BLOCK})")
# First non-indent characters that can start BLOCK_OPENER_RE (Unicode decimal
# digits for `\d` are checked via `str.isdigit()` alongside this set).
BLOCK_OPENER_FIRST_CHARS = frozenset("-*+>#|_")
QUOTE_MARKER_RE = re.compile(r"^[ \t]*>[ \t]?")

# HTML and MDX comments, for the same reason again: a link an author commented
# out instead of deleting renders nowhere, so it reaches no document -- the
# rule the sidebar read applies to a JavaScript comment, one file over -- and
# it is not a broken link either. A comment may span lines and paragraphs; the
# lines inside one are dropped and the report's line numbers keep meaning what
# they say. An MDX comment is one only in an `.mdx` file; in a `.md` file the
# same characters render as text. Spans and comments are read in one pass,
# left to right, and whichever opens first wins, as a renderer decides it: a
# `<!--` quoted inside a span is a specimen, and a backtick inside a comment
# is part of the comment. An opener with no closer is text, as an unclosed
# backtick run is, and where the closer may be depends on where the opener
# stands, as a renderer decides it: an opener that is the first content of its
# line (CommonMark's HTML block) may close in any later paragraph; one in the
# middle of a prose line is inline HTML, which cannot cross a blank line, so
# it is a comment only when its closer is in the same paragraph. The block
# form is believed at any indent, in spaces or tabs, and behind the markers
# that open a container block, a blockquote's `>` and a list item's bullet or
# number: CommonMark allows three spaces measured from the enclosing item, the
# item's or quote's content is a block sequence of its own, and the checker
# tracks neither, so an opener alone on its line four spaces in under a
# numbered item, or opening an item or a quote, is the block it renders as,
# not inline HTML that keeps the links it hides. An HTML block runs to the end
# of the line its closer is on, so what follows the closer there is raw HTML
# and not a link, while inline HTML ends at its closer and the rest of its
# line is prose; an MDX comment is an expression, which ends at its closer
# either way. Otherwise a bare `<!--` in prose, or one whose closer an edit
# lost, blanked the rest of the document up to the next comment, which most
# documents hold (a prettier-ignore, a generated-region marker), and the
# broken-link check went green over links it never read. (CommonMark reads an
# unclosed opener at the start of a line as an HTML block that runs to the
# end of the document; the checker does not, because that is the quiet
# failure, and a link the renderer would hide is reported rather than missed.)
HTML_COMMENT = ("<!--", "-->")
MDX_COMMENT = ("{/*", "*/}")
MDX_SUFFIX = ".mdx"
# What may stand before an opener on its line for it to open a block rather
# than inline HTML: indentation and any sequence of container markers, a
# blockquote's `>` or a list marker with the whitespace that makes it one, in
# any order, since an item may open a quote and items nest.
BLOCK_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]*|(?:[-*+]|\d{1,9}[.)])[ \t]+)*$")
# What a span or a comment leaves behind: a space, not "", so what stood
# either side of it cannot be glued into a link that was never written, plus
# every line break it covered, so line numbers hold.
SPECIMEN_REPLACEMENT = " "

# A design or architecture document named from code. The match ends at `.md`,
# so a trailing `)`, `.`, `,`, `:12`, `#anchor`, a closing backtick or a
# following ` §4` is never part of the path, and the lookahead keeps `.mdx`
# from matching as `.md`. A glob (`*.md`) or an f-string (`{name}.md`) contains
# a character outside the class and is skipped, which is the safe direction.
# `CITATION_RE` is built from `CITATION_DIR_PREFIX` and `CITATION_SUBDIRS` so
# the case-sensitive literal prefilter on `CITATION_PREFIXES` is guaranteed
# sound by construction while keeping `"docs/"` as a fixed prefix for `re`.
CITATION_DIR_PREFIX = "docs/"
CITATION_SUBDIRS = ("designs", "architecture")
CITATION_PREFIXES = tuple(f"{CITATION_DIR_PREFIX}{subdir}{POSIX_SEPARATOR}" for subdir in CITATION_SUBDIRS)
CITATION_RE = re.compile(
    rf"{re.escape(CITATION_DIR_PREFIX)}(?:{'|'.join(re.escape(subdir) for subdir in CITATION_SUBDIRS)})/[A-Za-z0-9_./-]+?\.md(?![A-Za-z0-9_])"
)

# --- The linked-from-somewhere rule ----------------------------------------- #

# A README is reached by the directory it sits in: GitHub renders it when the
# directory is browsed, and every other tool that shows a tree does the same.
README_NAME = "README.md"

# The published site. Starlight's sidebar is what reaches a page there, and
# the sidebar is hand-written in the site config: a group is either a list of
# entries, one per page, or `autogenerate`d from a directory, which lists
# every page under it. Both forms are read from the config, so a page added
# to a hand-listed group without a sidebar entry is reported, not exempted:
# it would publish with no navigation to it. The `404` page is served by name
# and listed nowhere.
SITE_CONTENT_DIR = "docs/site/src/content/docs/"
SITE_PUBLIC_DIR = "docs/site/public/"
SITE_PUBLIC_INDEX = "index.html"
SITE_CONFIG = "docs/site/astro.config.mjs"
# The config is JavaScript, and an entry commented out is an entry gone: a
# `// { label: ..., link: ... }` line or a `/* ... */` group is not
# navigation, so comments are removed before the sidebar patterns run.
# String literals are matched first and kept whole, so the `//` inside a
# quoted URL is never read as a comment. A line comment leaves its newline;
# a block comment becomes one space, so what it separated stays separate.
JS_STRING_RE = r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`"""
JS_STRING_OR_COMMENT_RE = re.compile(
    rf"""(?P<string>{JS_STRING_RE})|(?P<block>/\*.*?\*/)|(?P<line>//[^\n]*)""",
    re.DOTALL,
)
JS_BLOCK_COMMENT_REPLACEMENT = " "
# The sidebar is the `sidebar: [...]` array, cut at its matching bracket so
# that a bare string elsewhere in the config (`customCss`, a theme list) is
# never read as an entry. Brackets inside string literals do not count.
SITE_SIDEBAR_START_RE = re.compile(r"\bsidebar:\s*\[")
SIDEBAR_TOKEN_RE = re.compile(rf"{JS_STRING_RE}|[\[\]]", re.DOTALL)
SIDEBAR_OPEN, SIDEBAR_CLOSE = "[", "]"
# Configured Astro redirects (`redirects: { '/feedback': ... }`) are served
# routes with no file under content/ or public/. Read with the same comment
# stripping and brace matching as the sidebar; only depth-1 keys count so
# object-form values (`{ status: 302, destination: ... }`) are not read as
# routes.
SITE_REDIRECTS_START_RE = re.compile(r"\bredirects:\s*\{")
REDIRECTS_TOKEN_RE = re.compile(rf"{JS_STRING_RE}|[{{}}]", re.DOTALL)
REDIRECTS_OPEN, REDIRECTS_CLOSE = "{", "}"
# Starlight's grammar for an entry that names a page, each read after comment
# stripping: `link: '/route/'` (a site route; an `https://` link is not a
# page), `slug: 'dir/page'` (the content slug), the bare-string shorthand for
# a slug (an array element that is a string), and an `autogenerate` object
# whose `directory` key sits anywhere inside it (`collapsed` may come first).
# A value is quoted with any of JavaScript's three quote characters; a
# template literal that interpolates names no page and is skipped.
JS_QUOTED_VALUE_RE = r"""(?P<quote>['"`])(?P<value>[^'"`\n]*)(?P=quote)"""
JS_INTERPOLATION = "${"
SITE_REDIRECT_TOKEN_RE = re.compile(
    rf"(?P<key>{JS_QUOTED_VALUE_RE})\s*:|(?P<string>{JS_STRING_RE})|(?P<brace>[{{}}])",
    re.DOTALL,
)
SITE_AUTOGENERATE_RE = re.compile(rf"autogenerate:\s*\{{[^}}]*?\bdirectory:\s*{JS_QUOTED_VALUE_RE}")
SITE_SIDEBAR_LINK_RE = re.compile(rf"\blink:\s*{JS_QUOTED_VALUE_RE}")
SITE_SIDEBAR_SLUG_RE = re.compile(rf"\bslug:\s*{JS_QUOTED_VALUE_RE}")
SITE_SIDEBAR_SHORTHAND_RE = re.compile(rf"(?<=[\[,])\s*{JS_QUOTED_VALUE_RE}\s*(?=[,\]])")
SITE_ROUTE_BASE = "/"  # the Astro `base` (root custom domain)
SITE_ROUTE_PREFIX = "/"  # site-absolute routes start with `/`
SITE_PUBLISHED_URL = "https://kubeagents.dev"  # `site` + `base` in astro.config.mjs
SITE_PUBLISHED_URL_PREFIX = f"{SITE_PUBLISHED_URL}/"
SITE_ROUTE_SEPARATOR = "/"  # a `link:` value starts with it; a slug is wrapped in it to make a route
SITE_ROUTE_BOUNDARIES = (SITE_ROUTE_SEPARATOR, "#", "?")
SITE_PAGE_SUFFIXES = MARKDOWN_SUFFIXES
SITE_INDEX_STEM = "index"
SITE_PARENT_SEGMENT = ".."
SITE_INVALID_STEM = "__invalid_site_route__"  # guaranteed untracked sentinel for escaping routes
SITE_CONVENTION_PAGES = frozenset({"404.md"})
# Static root files staged into `docs/site/public/` by `.github/workflows/docs-deploy.yml`
# rather than tracked in Git. Only `install.sh` is listed because `upgrade.sh` and
# `uninstall.sh` stay pinned to explicit release tags (`tests/test_release_pinned_entrypoints.py`).
SITE_STAGED_PUBLIC_FILES = frozenset({"install.sh"})
SITE_STAGED_PUBLIC_URLS = frozenset(f"{SITE_PUBLISHED_URL_PREFIX}{name}" for name in SITE_STAGED_PUBLIC_FILES)
# A published site URL held in code or configuration (e.g. help links in the
# installer or Go error messages). Stops before whitespace, quotes, delimiters,
# and backslashes (e.g. `\n` in string literals); trailing sentence punctuation
# is trimmed and URLs with template, glob, ellipsis, angle-bracket, or
# printf-style format placeholders are skipped.
SITE_PUBLISHED_URL_RE = re.compile(
    rf"{re.escape(SITE_PUBLISHED_URL)}(?![A-Za-z0-9_-])(?:[/?#][^\s\"'`<>)\]}}\\]*)?"
)
SITE_URL_TRAILING_PUNCTUATION = ".,;:"
SITE_URL_ELLIPSIS = "..."
SITE_URL_TEMPLATE_CHARS = ("{", "$", "*")
SITE_URL_ANGLE_PLACEHOLDER_RE = re.compile(r"<[A-Za-z0-9_.-]+>")
SITE_URL_FORMAT_RE = re.compile(r"%[^0-9A-Fa-f]|%[0-9A-Fa-f](?![0-9A-Fa-f])|%\Z")

# Uniform families a reader reaches by browsing the directory and that no page
# links member by member: the agents' runtime material (personas, SOPs, skills
# and their references, the onboarding templates), the upstream skill copies
# under third_party/google-skills/, the persona format's test fixture and
# adapter goldens under a2a/lib/persona/, and the GitOps template's
# per-directory documents, named file by file so a note of another kind there
# still owes a link. `*`
# stays inside one path segment; `**` crosses segments; neither matches a
# segment that starts with a dot, so a nested dot-directory
# (`examples/gitops-repo/.github/`) is content a family does not cover. A new
# document in one of these directories needs no link; a new family needs a line
# here, argued in the pull request.
LINK_EXEMPT_FAMILY_GLOBS = (
    # Persona fixtures and adapter goldens: test inputs and outputs a test reads, named
    # as a harness names them (CLAUDE.md, SKILL.md); a reader reaches the package README.
    "a2a/lib/persona/testdata/example/**",
    "agents/chat/*.md",
    "agents/chat/defaults/onboarding/*.md",
    "agents/cluster/*.md",
    "agents/cluster/skills/*/SKILL.md",
    "agents/platform/governance/*.md",
    "agents/platform/skills/*/SKILL.md",
    "agents/platform/skills/*/references/*.md",
    "agents/tse/*.md",
    "agents/tse/skills/*/SKILL.md",
    "examples/gitops-repo/*/**",
    # Byte-identical copies of google/skills that scripts/skill_overlay.py maintains beside the
    # shipped skills above; a reader reaches the shipped skill, never the copy.
    "third_party/google-skills/*/SKILL.md",
    "third_party/google-skills/*/references/*.md",
)

# What the family globs' wildcards compile to. A segment is what sits between
# slashes; `(?!\.)` at its start is the shell rule that a wildcard skips a
# dot-entry.
GLOB_STAR_RE = r"(?!\.)[^/]*"
GLOB_DOUBLE_STAR_RE = r"(?:(?!\.)[^/]*/)*(?!\.)[^/]*"

# Documents no reader reached when the rule arrived. Each stays here until it
# is linked from the page that owns its topic or deleted; the check fails on
# an entry that is either, or that a shape now exempts, so the list can only
# shrink. The list is now empty; do not add to it: a new document is linked
# from where its readers start.
UNLINKED_ALLOWLIST: frozenset[str] = frozenset()

# This script names the allowlist's paths as literals, which the citation scan
# above reads as citations. They are the list, not a reader's path to the
# document, so this file is not a source for the linked-from-somewhere rule.
# Its citations are still checked for existence like any other file's, so a
# deleted design document is reported here as a broken citation as well.
SELF = Path(__file__).resolve()

# What a link target loses before it names a file: a `#fragment`, and the
# `?plain=1` GitHub appends when a Markdown file's URL is copied from its
# rendered view.
LINK_SUFFIX_RE = re.compile(r"[#?].*\Z")

# --- The anchor rule -------------------------------------------------------- #

# What a link's fragment names on its target page. An ATX heading: up to three
# spaces, one to six `#`, a space, the text, and an optional closing run of
# `#` after a space; a setext heading is not read, prettier rewrites them. The
# text is slugged the way `github-slugger` does, which is what GitHub and
# Astro's heading ids (Starlight's pages) both use: lowercased; every
# character dropped except a letter, a mark, a decimal digit, a connector
# punctuation (`_`), a space or a hyphen; spaces to hyphens; a repeated slug
# suffixed `-1`, `-2`, in order of appearance. Astro then trims one trailing
# hyphen from the result (`## What next ?` is `#what-next` on the site) and
# GitHub does not, so a page read on the site has its slugs trimmed
# (`page_anchors()` keeps both readers' sets). The slugger reads the rendered
# text, so what Markdown syntax removes is removed first: a code span's
# backticks (its content stays), an HTML tag outside a code span, a link's
# destination (`[text](url)` and `[text][ref]` render `text`), and the pair of
# underscore runs that opens and closes one emphasis (`_is_`, `__init__`). An
# underscore is emphasis only in a pair, as CommonMark reads `_`: an opener
# not preceded by a word character, a closer of the same length not followed
# by one, neither escaped. One inside a word (`snake_case`), one with no
# partner (`FOO_`, `__dirname`) or an escaped one (`\_private`) is text, and
# GitHub keeps it in the slug.
HEADING_CHAR = "#"
HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(?P<text>.*?))?(?:[ \t]+#+)?[ \t]*$")
HEADING_SYNTAX_RE = re.compile(
    r"(?P<run>`+)(?P<code>.+?)(?P=run)"
    r"|<[^<>]+>"
    r"|(?P<bracket>\])(?:\([^)]*\)|\[[^\]]*\])"
    r"|(?<![^\W_])(?<!\\)(?P<emphasis>_+)(?=\S)(?P<emphasized>.+?)(?<=\S)(?<!\\)(?P=emphasis)(?![^\W_])"
)
SLUG_CATEGORY_PREFIXES = ("L", "M")  # Unicode letters and marks
SLUG_CATEGORIES = ("Nd", "Pc")  # decimal digits and connector punctuation
SLUG_SPACE, SLUG_HYPHEN = " ", "-"
SLUG_REPEAT_SEPARATOR = "-"
# An explicit anchor: an `id` attribute on any HTML tag, or `name` on an `<a>`.
# Each attribute name is preceded by whitespace, so `data-id` and `data-name`
# are not read as one.
HTML_TAG_OPEN = "<"
HTML_ANCHOR_ATTRS = ("id=", "name=")
HTML_ANCHOR_RE = re.compile(
    r"""<(?:[A-Za-z][^<>]*?\sid|a\s(?:[^<>]*?\s)?name)=(?P<quote>["'])(?P<anchor>[^"'<>]*)(?P=quote)"""
)
# YAML frontmatter, which a `#` comment line inside would otherwise read as a
# heading; it is the lines between a `---` on the first line and the next. A
# first `---` with no second is a thematic break, and the whole text is body.
FRONTMATTER_FENCE = "---"
# Starlight renders the frontmatter title as the page's `<h1 id="_top">`.
SITE_TITLE_ANCHOR = "_top"
SITE_SLUG_TRAILING = "-"
FRAGMENT_MARK = "#"

# Section links broken on `main` that a pull request has to stage rather than
# fix, each written `<source path> -> <target as written>`. The two the rule
# found when it arrived were fixed with it, so the list starts empty. An entry
# stays here until the link is fixed or removed; the check fails on an entry
# whose link is no longer written in its source, whose target is no longer a
# page the rule reads, or whose anchor now resolves, so the list can only
# shrink. The fix is the link, never a new entry.
BROKEN_ANCHOR_ALLOWLIST: frozenset[str] = frozenset()
ANCHOR_ALLOWLIST_SEPARATOR = " -> "
# A run's cache of each page's anchors, by resolved path and reader: False for
# GitHub's anchors, True for the site's (`page_anchors()`).
AnchorCache = dict[tuple[Path, bool], frozenset[str]]

UNLINKED_MESSAGE = "no reader reaches it -- link it from the page that owns its topic"
ALLOWLIST_LINKED_MESSAGE = "in UNLINKED_ALLOWLIST but is now reachable -- drop the entry"
ALLOWLIST_EXEMPT_MESSAGE = "in UNLINKED_ALLOWLIST but is now exempt by shape -- drop the entry"
ALLOWLIST_UNTRACKED_MESSAGE = "in UNLINKED_ALLOWLIST but is not tracked -- drop the entry"
ANCHOR_ALLOWLIST_GONE_MESSAGE = "in BROKEN_ANCHOR_ALLOWLIST but the link is no longer written there -- drop the entry"
ANCHOR_ALLOWLIST_RESOLVES_MESSAGE = "in BROKEN_ANCHOR_ALLOWLIST but the anchor now resolves -- drop the entry"
ANCHOR_ALLOWLIST_UNREAD_MESSAGE = "in BROKEN_ANCHOR_ALLOWLIST but its target is no longer a page the rule reads -- drop the entry"


class PathCache:
    """Per-run cache of filesystem resolutions, stat predicates, relative paths, and site routes.

    Scoped to a single checker invocation (never stored globally) so repeated
    in-process calls after mutating files on disk never observe stale state.
    """

    def __init__(self) -> None:
        self._resolved: dict[str, Path] = {}
        self._is_file: dict[str, bool] = {}
        self._is_dir: dict[str, bool] = {}
        self._site_routes: dict[tuple[str, str, bool], Path] = {}
        self._rel_posix: dict[tuple[str, str], str] = {}
        self._repo_prefixes: dict[str, str] = {}

    def repo_prefix(self, repo: Path) -> str:
        repo_key = os.fspath(repo)
        prefix = self._repo_prefixes.get(repo_key)
        if prefix is None:
            repo_posix = repo.as_posix()
            prefix = repo_posix if repo_posix.endswith(POSIX_SEPARATOR) else f"{repo_posix}{POSIX_SEPARATOR}"
            self._repo_prefixes[repo_key] = prefix
        return prefix

    def resolve_str(self, raw: str, original: Path | None = None) -> Path:
        cached = self._resolved.get(raw)
        if cached is not None:
            return cached
        # Fast path for single-root POSIX paths without `..`: resolve the
        # parent recursively so shared directories are resolved once per run,
        # then lstat only the leaf. Symlinks and unexpected OS errors fall back
        # to Path.resolve() so symlink semantics match stdlib exactly.
        if (
            raw.startswith(POSIX_SEPARATOR)
            and DOUBLE_SLASH not in raw
            and CURRENT_SEGMENT_INFIX not in raw
            and not raw.endswith(CURRENT_SEGMENT_SUFFIX)
            and PARENT_SEGMENT_INFIX not in raw
            and not raw.endswith(PARENT_SEGMENT_SUFFIX)
        ):
            if raw == POSIX_SEPARATOR:
                resolved = Path(POSIX_SEPARATOR) if original is None else original
            else:
                parent_str, _, name = raw.rpartition(POSIX_SEPARATOR)
                parent_str = parent_str or POSIX_SEPARATOR
                resolved_parent = self.resolve_str(parent_str)
                resolved_parent_str = os.fspath(resolved_parent)
                if resolved_parent_str == parent_str:
                    cand_str = raw
                elif resolved_parent_str == POSIX_SEPARATOR:
                    cand_str = f"{POSIX_SEPARATOR}{name}"
                else:
                    cand_str = f"{resolved_parent_str}{POSIX_SEPARATOR}{name}"
                try:
                    mode = os.lstat(cand_str).st_mode
                except (FileNotFoundError, NotADirectoryError):
                    resolved = original if (original is not None and cand_str == raw) else Path(cand_str)
                    self._is_file[cand_str] = False
                    self._is_dir[cand_str] = False
                    self._is_file[raw] = False
                    self._is_dir[raw] = False
                except OSError:
                    resolved = (Path(raw) if original is None else original).resolve()
                else:
                    if stat.S_ISLNK(mode):
                        resolved = Path(cand_str).resolve()
                    else:
                        resolved = original if (original is not None and cand_str == raw) else Path(cand_str)
                        is_reg = stat.S_ISREG(mode)
                        is_directory = stat.S_ISDIR(mode)
                        self._is_file[cand_str] = is_reg
                        self._is_dir[cand_str] = is_directory
                        self._is_file[raw] = is_reg
                        self._is_dir[raw] = is_directory
        else:
            resolved = (Path(raw) if original is None else original).resolve()
        resolved_str = os.fspath(resolved)
        self._resolved[raw] = resolved
        if resolved_str != raw:
            self._resolved[resolved_str] = resolved
        return resolved

    def resolve(self, path: Path) -> Path:
        return self.resolve_str(os.fspath(path), path)

    def is_file_str(self, raw: str, path: Path | None = None) -> bool:
        cached = self._is_file.get(raw)
        if cached is not None:
            return cached
        result = (Path(raw) if path is None else path).is_file()
        self._is_file[raw] = result
        return result

    def is_file(self, path: Path) -> bool:
        return self.is_file_str(os.fspath(path), path)

    def is_dir(self, path: Path) -> bool:
        raw = os.fspath(path)
        cached = self._is_dir.get(raw)
        if cached is not None:
            return cached
        result = path.is_dir()
        self._is_dir[raw] = result
        return result

    def rel_posix(self, path: Path) -> str:
        repo_key = os.fspath(REPO)
        path_key = os.fspath(path)
        key = (repo_key, path_key)
        cached = self._rel_posix.get(key)
        if cached is not None:
            return cached
        repo_prefix = self.repo_prefix(REPO)
        path_str = path.as_posix()
        if path_str.startswith(repo_prefix):
            rel = path_str[len(repo_prefix) :]
        else:
            rel = path.relative_to(REPO).as_posix()
        self._rel_posix[key] = rel
        return rel

    def get_site_route(self, repo: Path, stem: str, trailing_slash: bool) -> Path | None:
        return self._site_routes.get((os.fspath(repo), stem, trailing_slash))

    def set_site_route(self, repo: Path, stem: str, trailing_slash: bool, target: Path) -> None:
        self._site_routes[(os.fspath(repo), stem, trailing_slash)] = target


def tracked_paths(path_cache: PathCache | None = None) -> set[Path]:
    cache = PathCache() if path_cache is None else path_cache
    repo_prefix = cache.repo_prefix(REPO)
    out = subprocess.run(
        GIT_LS_FILES_CMD,
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split(NUL_SEPARATOR)
    paths: set[Path] = set()
    for p in out:
        if not p:
            continue
        resolved = cache.resolve_str(f"{repo_prefix}{p}")
        if cache.is_file_str(os.fspath(resolved), resolved):
            paths.add(resolved)
    return paths


def tracked_files(patterns: tuple[str, ...], path_cache: PathCache | None = None) -> list[Path]:
    cache = PathCache() if path_cache is None else path_cache
    repo_prefix = cache.repo_prefix(REPO)
    out = subprocess.run(
        (*GIT_LS_FILES_CMD, *patterns),
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split(NUL_SEPARATOR)
    files: list[Path] = []
    for p in out:
        if not p or VENDORED_DIR in p:
            continue
        raw = f"{repo_prefix}{p}"
        if cache.is_file_str(raw):
            files.append(Path(raw))
    return files


def tracked_markdown(path_cache: PathCache | None = None) -> list[Path]:
    return tracked_files(MARKDOWN_GLOBS + MARKDOWN_FRAGMENTS, path_cache)


def tracked_code(path_cache: PathCache | None = None) -> list[Path]:
    return tracked_files(CODE_GLOBS, path_cache)


def strip_code_fences(text: str) -> list[tuple[int, str]]:
    """Return (line_number, line) for lines outside fenced code blocks."""
    lines = text.splitlines()
    if FENCE_BACKTICK not in text and FENCE_TILDE not in text:
        return list(enumerate(lines, start=1))
    kept: list[tuple[int, str]] = []
    fence: str | None = None
    for n, line in enumerate(lines, start=1):
        if FENCE_BACKTICK in line or FENCE_TILDE in line:
            m = FENCE_RE.match(line)
            if m:
                token = m.group(1)
                if fence is None:
                    fence = token
                elif token == fence:
                    fence = None
                continue
        if fence is None:
            kept.append((n, line))
    return kept


def unquoted(line: str) -> tuple[int, str]:
    """A line's blockquote depth and its content with the quote markers removed."""
    if not line.lstrip(INDENT_CHARS).startswith(QUOTE_CHAR):
        return 0, line
    depth = 0
    while m := QUOTE_MARKER_RE.match(line):
        line = line[m.end() :]
        depth += 1
    return depth, line


def paragraphs(lines: list[tuple[int, str]]) -> Iterator[tuple[list[int], str]]:
    """Group the lines into paragraphs: runs of adjacent non-blank lines, joined by newlines.

    A blank line, a line a fence removed, a line that opens a new block (a
    heading, a list item, a table row, a blockquote, a thematic break) or the
    line after a one-line block (a heading, a table row, a thematic break)
    ends one; a blank line is a paragraph of its own so that a comment still
    runs across it. Two lines of one blockquote are read with their markers
    removed, as a renderer reads a quote's content, so the next `>` line
    continues the paragraph unless what follows its marker would end one.
    """
    numbers: list[int] = []
    body: list[str] = []
    previous_depth = 0
    previous_raw_blank = True
    previous_content_blank = True
    previous_one_line_block = False
    for lineno, line in lines:
        raw_stripped = line.lstrip(INDENT_CHARS)
        if raw_stripped.startswith(QUOTE_CHAR):
            depth, content = unquoted(line)
            content_stripped = content.lstrip(INDENT_CHARS)
            raw_blank = False
            content_blank = not content_stripped or content_stripped.isspace()
        else:
            depth, content, content_stripped = 0, line, raw_stripped
            raw_blank = not raw_stripped or raw_stripped.isspace()
            content_blank = raw_blank
        if depth and depth == previous_depth:
            this_text, this_stripped, this_blank = content, content_stripped, content_blank
            previous_blank = previous_content_blank
        else:
            this_text, this_stripped, this_blank = line, raw_stripped, raw_blank
            previous_blank = previous_raw_blank
        if numbers:
            if this_blank or previous_blank or lineno != numbers[-1] + 1 or previous_one_line_block:
                ends = True
            else:
                first = this_stripped[0]
                ends = (
                    (first in BLOCK_OPENER_FIRST_CHARS or first.isdigit())
                    and BLOCK_OPENER_RE.match(this_text) is not None
                )
            if ends:
                yield numbers, body[0] if len(body) == 1 else NEWLINE_CHAR.join(body)
                numbers, body = [], []
        numbers.append(lineno)
        body.append(line)
        previous_depth = depth
        previous_raw_blank = raw_blank
        previous_content_blank = content_blank
        previous_one_line_block = (
            bool(content_stripped)
            and content_stripped[0] in ONE_LINE_BLOCK_FIRST_CHARS
            and ONE_LINE_BLOCK_RE.match(content) is not None
        )
    if numbers:
        yield numbers, body[0] if len(body) == 1 else NEWLINE_CHAR.join(body)


def blanked(text: str) -> str:
    """The replacement for a dropped span or comment: a space and the line breaks it covered."""
    return SPECIMEN_REPLACEMENT + NEWLINE_CHAR * text.count(NEWLINE_CHAR)


def closing_run(text: str, run: str, start: int) -> int:
    """Where a backtick run of exactly `run`'s length closes the span, or -1."""
    run_len = len(run)
    text_len = len(text)
    position = text.find(run, start)
    while position >= 0:
        end_pos = position + run_len
        if (not position or text[position - 1] != BACKTICK_CHAR) and (
            end_pos == text_len or text[end_pos] != BACKTICK_CHAR
        ):
            return position
        position = text.find(run, end_pos)
    return -1


def opens_a_block(text: str, position: int) -> bool:
    """Whether only indentation and container markers stand between the line's start and `position`."""
    return BLOCK_PREFIX_RE.match(text[text.rfind("\n", 0, position) + 1 : position]) is not None


def comment_end(text: str, position: int, to_line_end: bool) -> int:
    """Where the comment whose closer ends at `position` ends: there, or at the end of that line."""
    if not to_line_end:
        return position
    newline = text.find("\n", position)
    return len(text) if newline < 0 else newline


def strip_specimens(lines: list[tuple[int, str]], comments: tuple[tuple[str, str], ...]) -> Iterator[tuple[int, str]]:
    """The lines with every inline code span and every comment removed.

    A comment opener is believed only where its closer can be: in this
    paragraph or a later one for an opener that opens a block, in this
    paragraph alone for one in the middle of a line. An opener nothing there
    closes is text. An HTML comment that opens a block takes the rest of its
    closer's line with it. The paragraphs are held as a list so the remainder
    of the document can be searched before a block opener is believed.
    """
    closer: str | None = None
    to_line_end = False
    single_comment = comments[0] if len(comments) == 1 else None
    grouped = list(paragraphs(lines))
    for index, (numbers, text) in enumerate(grouped):
        if single_comment is not None:
            active_comments: tuple[tuple[str, str], ...] = (single_comment,) if single_comment[0] in text else ()
        else:
            active_comments = tuple(pair for pair in comments if pair[0] in text)
        has_backtick = BACKTICK_CHAR in text
        if closer is None and not has_backtick and not active_comments:
            if len(numbers) == 1 and NEWLINE_CHAR not in text:
                yield numbers[0], text
            else:
                yield from zip(numbers, text.split(NEWLINE_CHAR))
            continue
        kept: list[str] = []
        at = 0
        text_len = len(text)
        while at < text_len:
            if closer is not None:
                end = text.find(closer, at)
                if end < 0:
                    kept.append(blanked(text[at:]))
                    break
                stop = comment_end(text, end + len(closer), to_line_end)
                kept.append(blanked(text[at:stop]))
                at = stop
                closer = None
                continue
            tick = text.find(BACKTICK_CHAR, at) if has_backtick else -1
            first_opener: tuple[int, str, str] | None = None
            for opener, close in active_comments:
                pos = text.find(opener, at)
                if pos >= 0 and (first_opener is None or pos < first_opener[0]):
                    first_opener = (pos, opener, close)
            if tick < 0 and first_opener is None:
                kept.append(text[at:])
                break
            if tick >= 0 and (first_opener is None or tick < first_opener[0]):
                kept.append(text[at:tick])
                tick_end = tick + 1
                while tick_end < text_len and text[tick_end] == BACKTICK_CHAR:
                    tick_end += 1
                run_text = text[tick:tick_end]
                end = closing_run(text, run_text, tick_end)
                if end < 0:
                    kept.append(run_text)
                    at = tick_end
                else:
                    kept.append(blanked(text[tick : end + len(run_text)]))
                    at = end + len(run_text)
                continue
            assert first_opener is not None
            start, opener, close = first_opener
            after = start + len(opener)
            block = opens_a_block(text, start)
            closed_here = close in text[after:]
            closed_later = block and any(close in later for _, later in islice(grouped, index + 1, None))
            if not closed_here and not closed_later:
                kept.append(text[at:after])  # an opener nothing closes is text
                at = after
                continue
            closer = close
            to_line_end = block and (opener, close) == HTML_COMMENT
            kept.append(text[at:start] + SPECIMEN_REPLACEMENT)
            at = after
        yield from zip(numbers, "".join(kept).split(NEWLINE_CHAR))


def line_links(line: str) -> Iterator[str]:
    """Every link target written on one line, in each form a document links another."""
    if LINK_DELIM in line:
        for match in LINK_RE.finditer(line):
            yield match.group("target")
        if LINKED_IMAGE_DELIM in line:
            for match in LINKED_IMAGE_RE.finditer(line):
                yield match.group("target")
    if HREF_PREFIX in line:
        for match in HREF_RE.finditer(line):
            yield match.group("target")
    if AUTOLINK_PREFIX in line:
        for match in AUTOLINK_RE.finditer(line):
            yield match.group("target")
    if REFERENCE_DEF_DELIM in line:
        definition = REFERENCE_DEFINITION_RE.match(line)
        if definition:
            yield definition.group("target")


def markdown_links(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (line number, link target) for every navigable link in a document."""
    comments = (HTML_COMMENT, MDX_COMMENT) if path.suffix == MDX_SUFFIX else (HTML_COMMENT,)
    for lineno, line in strip_specimens(strip_code_fences(path.read_text(encoding="utf-8")), comments):
        for raw in line_links(line):
            target = raw.strip()
            if target:
                yield lineno, target


def file_part(target: str) -> str:
    """A link target without its fragment or query, percent-decoded."""
    return unquote(LINK_SUFFIX_RE.sub("", target))


def fragment_part(target: str) -> str:
    """A link target's fragment, percent-decoded, or "" when it carries none."""
    _, mark, fragment = target.partition(FRAGMENT_MARK)
    return unquote(fragment) if mark else ""


def heading_slug(text: str) -> str:
    """The anchor GitHub and Starlight give a heading whose Markdown source text is ``text``."""

    def rendered(match: re.Match[str]) -> str:
        if match.group("code") is not None:
            return match.group("code")
        if match.group("emphasized") is not None:
            return HEADING_SYNTAX_RE.sub(rendered, match.group("emphasized"))
        return match.group("bracket") or ""

    out: list[str] = []
    for char in HEADING_SYNTAX_RE.sub(rendered, text).strip().lower():
        category = unicodedata.category(char)
        if category.startswith(SLUG_CATEGORY_PREFIXES) or category in SLUG_CATEGORIES or char == SLUG_HYPHEN:
            out.append(char)
        elif char == SLUG_SPACE:
            out.append(SLUG_HYPHEN)
    return "".join(out)


def unique_slug(slug: str, occurrences: dict[str, int]) -> str:
    """``slug``, or the ``-n`` suffixed form a repeat takes; ``occurrences`` is the page's count so far."""
    original = slug
    while slug in occurrences:
        occurrences[original] += 1
        slug = f"{original}{SLUG_REPEAT_SEPARATOR}{occurrences[original]}"
    occurrences[slug] = 0
    return slug


def body_text(path: Path) -> str:
    """The document's text after its frontmatter, if it has one.

    Frontmatter is closed by definition, so a first ``---`` with no second is
    a thematic break and the whole text is the body.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != FRONTMATTER_FENCE:
        return "\n".join(lines)
    close = next((i for i in range(1, len(lines)) if lines[i].strip() == FRONTMATTER_FENCE), None)
    return "\n".join(lines if close is None else lines[close + 1 :])


def site_page(path: Path, path_cache: PathCache | None = None) -> bool:
    """Whether ``path`` is a page under the site's content root."""
    rel = path.relative_to(REPO).as_posix() if path_cache is None else path_cache.rel_posix(path)
    return rel.startswith(SITE_CONTENT_DIR)


def is_site_target(target: str) -> bool:
    """Whether ``target`` names a route on the published docs site (site-absolute or full URL)."""
    if target.startswith(SITE_ROUTE_PREFIX) and not target.startswith("//"):
        return True
    return target == SITE_PUBLISHED_URL or (
        target.startswith(SITE_PUBLISHED_URL)
        and target[len(SITE_PUBLISHED_URL)] in SITE_ROUTE_BOUNDARIES
    )


def site_route_stem(route: str) -> str:
    """The normalized route path under the site root (``""`` for the home page)."""
    stem = file_part(route)
    if stem == SITE_PUBLISHED_URL:
        stem = ""
    elif stem.startswith(SITE_PUBLISHED_URL_PREFIX):
        stem = stem[len(SITE_PUBLISHED_URL_PREFIX) :]
    return stem.strip(SITE_ROUTE_SEPARATOR)


def read_on_site(path: Path, target: str, page: Path, path_cache: PathCache | None = None) -> bool:
    """Whether the fragment of ``target``, linked from ``path`` to ``page``, is read on the site.

    A site page is served by Starlight when it is named by its route, by its
    published site URL, or linked from another site page, and that reader finds
    Astro's anchors. A relative path to it from any other document is followed
    on GitHub, which gives it GitHub's, as it does every page outside the
    content root.
    """
    return site_page(page, path_cache) and (is_site_target(target) or site_page(path, path_cache))


def page_anchors(path: Path, cache: AnchorCache | None = None, site: bool = False) -> frozenset[str]:
    """Every anchor a fragment may name on a page, as GitHub gives them or, with ``site``, as Astro does.

    Headings and explicit ``id``/``name`` attributes are read outside fenced
    blocks, code spans and comments, so a generated region's headings count
    and a quoted specimen does not; a heading's own code spans are read from
    the unstripped line, since their content is part of its text. On the
    site the page carries ``_top`` as well, and its slugs lose a trailing
    hyphen, as Astro trims them. ``cache``, by resolved path and reader, is
    shared across a run; one read fills both readers' entries, so a page
    linked from many is read once.
    """
    if cache is not None and (path, site) in cache:
        return cache[(path, site)]
    comments = (HTML_COMMENT, MDX_COMMENT) if path.suffix == MDX_SUFFIX else (HTML_COMMENT,)
    kept = strip_code_fences(body_text(path))
    original = dict(kept)
    slugs: list[str] = []
    explicit: set[str] = set()
    occurrences: dict[str, int] = {}
    for lineno, visible in strip_specimens(kept, comments):
        if HEADING_CHAR in visible and HEADING_RE.match(visible) and (heading := HEADING_RE.match(original[lineno])):
            slugs.append(unique_slug(heading_slug(heading.group("text") or ""), occurrences))
        if HTML_TAG_OPEN in visible and any(attr in visible for attr in HTML_ANCHOR_ATTRS):
            for match in HTML_ANCHOR_RE.finditer(visible):
                explicit.add(match.group("anchor"))
    found = {
        False: frozenset(slugs) | explicit,
        True: frozenset(slug.removesuffix(SITE_SLUG_TRAILING) for slug in slugs) | explicit | {SITE_TITLE_ANCHOR},
    }
    if cache is not None:
        cache.update(((path, reader), anchors) for reader, anchors in found.items())
    return found[site]


def is_staged_site_file(route: str) -> bool:
    """Whether ``route`` is the exact published URL of a deploy-staged root file."""
    return route in SITE_STAGED_PUBLIC_URLS


def site_route_page(route: str, path_cache: PathCache | None = None) -> Path:
    """The content page or static public asset a site route denotes.

    ``/overview/architecture/`` is ``overview/architecture.mdx`` or ``.md``
    under the content root, or ``overview/architecture/index.*``; ``/`` is
    the root ``index.*``; explicit ``/index/`` routes are rejected because
    Starlight serves index files at their parent route. A non-empty stem also
    checks ``docs/site/public/`` for static assets (exact file only without a
    trailing slash, or ``<dir>/index.html`` with or without one). Any ``..``
    segment or candidate that escapes its owning site root is rejected. The
    first matching file on disk wins; when none exists, an untracked candidate
    path is returned so the route fails existence checks.
    """
    raw_part = file_part(route)
    raw_stem = site_route_stem(route)
    trailing_slash = raw_part.endswith(SITE_ROUTE_SEPARATOR)
    if path_cache is not None:
        cached = path_cache.get_site_route(REPO, raw_stem, trailing_slash)
        if cached is not None:
            return cached
    cache = PathCache() if path_cache is None else path_cache
    content = cache.resolve(REPO / SITE_CONTENT_DIR)
    invalid = content / f"{SITE_INVALID_STEM}{SITE_PAGE_SUFFIXES[0]}"
    if SITE_PARENT_SEGMENT in raw_stem.split(SITE_ROUTE_SEPARATOR):
        result = invalid
    else:
        public = cache.resolve(REPO / SITE_PUBLIC_DIR)
        candidates: list[tuple[Path, Path]] = []
        if not raw_stem:
            candidates.extend((content / f"{SITE_INDEX_STEM}{suffix}", content) for suffix in SITE_PAGE_SUFFIXES)
        else:
            if raw_stem.rsplit(SITE_ROUTE_SEPARATOR, 1)[-1] != SITE_INDEX_STEM:
                candidates.extend((content / f"{raw_stem}{suffix}", content) for suffix in SITE_PAGE_SUFFIXES)
            candidates.extend((content / raw_stem / f"{SITE_INDEX_STEM}{suffix}", content) for suffix in SITE_PAGE_SUFFIXES)
            if not trailing_slash:
                candidates.append((public / raw_stem, public))
            candidates.append((public / raw_stem / SITE_PUBLIC_INDEX, public))

        result = invalid
        for candidate, root in candidates:
            if cache.resolve(candidate).is_relative_to(root) and cache.is_file(candidate):
                result = candidate
                break
        else:
            fallback, root = candidates[0]
            if cache.resolve(fallback).is_relative_to(root):
                result = fallback
    if path_cache is not None:
        path_cache.set_site_route(REPO, raw_stem, trailing_slash, result)
    return result


def link_target(path: Path, target: str, path_cache: PathCache | None = None) -> Path | None:
    """The file a link denotes, unresolved, or None when it names no file here.

    A repository blob URL denotes the path after its prefix and a site route
    (site-absolute or published site URL) denotes a page or static asset under
    the site root; any other absolute URL, a mail or phone link and a bare
    anchor denote nothing on disk. A leading ``/`` is repository-root-relative;
    anything else is relative to the linking document.
    """
    for prefix in REPO_BLOB_URL_PREFIXES:
        if target.startswith(prefix):
            return REPO / file_part(target[len(prefix) :])
    if is_site_target(target):
        return site_route_page(target, path_cache)
    if target.startswith(SKIP_PREFIXES):
        return None
    part = file_part(target)
    if not part:
        return None
    if part.startswith(POSIX_SEPARATOR):
        return REPO / part.lstrip(POSIX_SEPARATOR)
    return path.parent / part


def code_citations(
    path: Path,
    lines: Sequence[str] | None = None,
    *,
    text: str | None = None,
) -> Iterator[tuple[int, str]]:
    """Yield (line number, cited path) for every design-document path in a code file.

    Citations are repository-root paths by convention, so nothing is resolved
    relative to the citing file. Code fences and inline code are not stripped
    here: in a comment, backticks are how a path is quoted, not a sign that it
    is a specimen. ``lines`` or ``text`` avoids re-reading ``path`` when the
    caller has already read it.
    """
    if lines is None:
        raw = path.read_text(encoding=UTF8_ENCODING) if text is None else text
        if not any(prefix in raw for prefix in CITATION_PREFIXES):
            return
        # Matches cannot cross a line break and their lookahead ignores line
        # breaks, so scanning the whole text yields the exact same matches as
        # scanning line-by-line while avoiding splitting all lines up front.
        lineno = 1
        prev_pos = 0
        for m in CITATION_RE.finditer(raw):
            pos = m.start()
            lineno += len(raw[prev_pos : pos + 1].splitlines()) - 1
            prev_pos = pos
            yield lineno, m.group(0)
        return
    for lineno, line in enumerate(lines, start=1):
        if any(prefix in line for prefix in CITATION_PREFIXES):
            for m in CITATION_RE.finditer(line):
                yield lineno, m.group(0)


def code_site_urls(
    path: Path,
    lines: Sequence[str] | None = None,
    *,
    text: str | None = None,
) -> Iterator[tuple[int, str]]:
    """Yield (line number, url) for every literal published site URL in a code file.

    URLs containing template, glob, ellipsis, angle-bracket, or printf-style
    format placeholders are skipped so specimen or interpolated strings are not
    misread as literal routes. ``lines`` or ``text`` avoids re-reading ``path``
    when the caller has already read it.
    """
    if lines is None:
        raw = path.read_text(encoding=UTF8_ENCODING) if text is None else text
        if SITE_PUBLISHED_URL not in raw:
            return
        source: Sequence[str] = raw.splitlines()
    else:
        source = lines
    for lineno, line in enumerate(source, start=1):
        if SITE_PUBLISHED_URL not in line:
            continue
        for m in SITE_PUBLISHED_URL_RE.finditer(line):
            raw = m.group(0)
            if (
                SITE_URL_ELLIPSIS in raw
                or any(ch in raw for ch in SITE_URL_TEMPLATE_CHARS)
                or SITE_URL_FORMAT_RE.search(raw)
            ):
                continue
            trailing = line[m.end() : m.end() + 1]
            if trailing in SITE_URL_TEMPLATE_CHARS or SITE_URL_ANGLE_PLACEHOLDER_RE.match(line, m.end()):
                continue
            url = raw.rstrip(SITE_URL_TRAILING_PUNCTUATION)
            if url:
                yield lineno, url


def anchor_page(
    path: Path,
    target: str,
    tracked: set[Path],
    path_cache: PathCache | None = None,
) -> Path | None:
    """The tracked Markdown page whose anchors a link's fragment names, resolved, or None.

    None for a target with no fragment, a repository blob URL (a remote
    resource here), a target that is not a tracked ``.md``/``.mdx`` (a
    directory, an image, a missing file, which the link rule reports), and
    any other link that names no file here. A bare ``#anchor`` names the
    linking document itself.
    """
    if FRAGMENT_MARK not in target or target.startswith(REPO_BLOB_URL_PREFIXES):
        return None
    page = path if target.startswith(FRAGMENT_MARK) else link_target(path, target, path_cache)
    if page is None:
        return None
    page = page.resolve() if path_cache is None else path_cache.resolve(page)
    if page not in tracked or page.suffix not in MARKDOWN_SUFFIXES:
        return None
    return page


def missing_anchor(
    path: Path,
    target: str,
    tracked: set[Path],
    anchors: AnchorCache,
    path_cache: PathCache | None = None,
) -> bool:
    """Whether ``target``, linked from ``path``, carries a fragment its page does not have for the reader who follows it."""
    page = anchor_page(path, target, tracked, path_cache)
    if page is None:
        return False
    fragment = fragment_part(target)
    return bool(fragment) and fragment not in page_anchors(page, anchors, read_on_site(path, target, page, path_cache))


def check_file(
    path: Path,
    tracked: set[Path],
    links: Iterable[tuple[int, str]] | None = None,
    anchors: AnchorCache | None = None,
    redirects: frozenset[str] | None = None,
    path_cache: PathCache | None = None,
) -> list[str]:
    """Report every broken relative link, site route, published site URL, and section anchor in a document.

    ``links`` is the document's links when the caller has read them already;
    ``main()`` reads each document once and hands the same links here and to
    ``reached_files()``. ``anchors`` is the run's cache of each page's anchors,
    shared the same way, and ``redirects`` is the site's configured redirects
    from ``astro.config.mjs``. A break in ``BROKEN_ANCHOR_ALLOWLIST`` is not
    reported; ``check_anchor_allowlist()`` reports the entry once it is stale.
    """
    problems: list[str] = []
    anchors = {} if anchors is None else anchors
    redirects = site_redirects() if redirects is None else redirects
    cache = PathCache() if path_cache is None else path_cache
    rel = cache.rel_posix(path)
    for lineno, target in markdown_links(path) if links is None else links:
        if is_site_target(target):
            if site_route_stem(target) in redirects or is_staged_site_file(target):
                continue
            resolved = cache.resolve(site_route_page(target, cache))
            if resolved not in tracked:
                problems.append(f"{rel}:{lineno}: broken link -> {target}")
                continue
        elif not target.startswith(REPO_BLOB_URL_PREFIXES) and not target.startswith(SKIP_PREFIXES):
            target_path = link_target(path, target, cache)
            if target_path is not None and cache.resolve(target_path) not in tracked and not cache.is_dir(target_path):
                problems.append(f"{rel}:{lineno}: broken link -> {target}")
                continue
        if missing_anchor(path, target, tracked, anchors, cache):
            if f"{rel}{ANCHOR_ALLOWLIST_SEPARATOR}{target}" in BROKEN_ANCHOR_ALLOWLIST:
                continue
            problems.append(f"{rel}:{lineno}: broken anchor -> {target}")
    return problems


def check_anchor_allowlist(
    tracked: set[Path],
    links: Mapping[Path, Sequence[tuple[int, str]]],
    anchors: AnchorCache | None = None,
    path_cache: PathCache | None = None,
) -> list[str]:
    """Report every ``BROKEN_ANCHOR_ALLOWLIST`` entry that is stale.

    Stale: its link is no longer written in its source, its target is no
    longer a page the rule reads (untracked, or not Markdown), or its anchor
    now resolves. ``links`` is every tracked document's links by resolved
    path, as ``main()`` read them; ``anchors`` is the run's cache.
    """
    problems: list[str] = []
    anchors = {} if anchors is None else anchors
    cache = PathCache() if path_cache is None else path_cache
    for entry in sorted(BROKEN_ANCHOR_ALLOWLIST):
        rel, _, target = entry.partition(ANCHOR_ALLOWLIST_SEPARATOR)
        path = cache.resolve(REPO / rel)
        if target not in {written for _, written in links.get(path, ())}:
            problems.append(f"{entry}: {ANCHOR_ALLOWLIST_GONE_MESSAGE}")
        elif anchor_page(path, target, tracked, cache) is None:
            problems.append(f"{entry}: {ANCHOR_ALLOWLIST_UNREAD_MESSAGE}")
        elif not missing_anchor(path, target, tracked, anchors, cache):
            problems.append(f"{entry}: {ANCHOR_ALLOWLIST_RESOLVES_MESSAGE}")
    return problems


def check_code_file(
    path: Path,
    tracked: set[Path],
    citations: Iterable[tuple[int, str]] | None = None,
    site_urls: Iterable[tuple[int, str]] | None = None,
    anchors: AnchorCache | None = None,
    redirects: frozenset[str] | None = None,
    path_cache: PathCache | None = None,
) -> list[str]:
    """Report every broken design-document citation or published site URL in a code file.

    ``citations`` and ``site_urls`` are what the caller has read already;
    ``anchors`` and ``redirects`` are shared across the run.
    """
    problems: list[str] = []
    anchors = {} if anchors is None else anchors
    redirects = site_redirects() if redirects is None else redirects
    cache = PathCache() if path_cache is None else path_cache
    rel = cache.rel_posix(path)
    for lineno, cited in code_citations(path) if citations is None else citations:
        if cache.resolve(REPO / cited) not in tracked:
            problems.append(f"{rel}:{lineno}: broken citation -> {cited}")
    for lineno, url in code_site_urls(path) if site_urls is None else site_urls:
        if site_route_stem(url) in redirects or is_staged_site_file(url):
            continue
        resolved = cache.resolve(site_route_page(url, cache))
        if resolved not in tracked:
            problems.append(f"{rel}:{lineno}: broken link -> {url}")
            continue
        if FRAGMENT_MARK in url and resolved.suffix in MARKDOWN_SUFFIXES:
            fragment = fragment_part(url)
            if fragment and fragment not in page_anchors(resolved, anchors, site=True):
                problems.append(f"{rel}:{lineno}: broken anchor -> {url}")
    return problems


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a family glob to a regex.

    `**` crosses slashes and `*` does not; like a shell glob, neither matches
    a segment that starts with a dot, so a wildcard never reaches into a
    nested dot-directory.
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(GLOB_DOUBLE_STAR_RE)
            i += 2
        elif pattern[i] == "*":
            out.append(GLOB_STAR_RE)
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


FAMILY_PATTERNS = tuple(glob_to_regex(glob) for glob in LINK_EXEMPT_FAMILY_GLOBS)


def strip_js_comments(text: str) -> str:
    """``text`` with its JavaScript line and block comments removed, string literals intact."""

    def keep_or_drop(match: re.Match[str]) -> str:
        if match.group("string") is not None:
            return match.group("string")
        if match.group("block") is not None:
            return JS_BLOCK_COMMENT_REPLACEMENT
        return ""

    return JS_STRING_OR_COMMENT_RE.sub(keep_or_drop, text)


def js_balanced_block(
    text: str,
    start_re: re.Pattern[str],
    token_re: re.Pattern[str],
    open_char: str,
    close_char: str,
) -> str:
    """The balanced ``open_char``..``close_char`` block opened by ``start_re``, or "" when absent."""
    start = start_re.search(text)
    if start is None:
        return ""
    opened = start.end() - 1
    depth = 0
    for token in token_re.finditer(text, opened):
        if token.group() == open_char:
            depth += 1
        elif token.group() == close_char:
            depth -= 1
            if depth == 0:
                return text[opened : token.end()]
    return text[opened:]


def sidebar_array(text: str) -> str:
    """The ``sidebar: [...]`` array in comment-stripped config text, or "" when there is none.

    A sidebar assembled elsewhere and passed in by name is not an array here
    and reads as empty, which reports every hand-listed page: the loud
    direction, and the signal to teach this function the new shape.
    """
    return js_balanced_block(text, SITE_SIDEBAR_START_RE, SIDEBAR_TOKEN_RE, SIDEBAR_OPEN, SIDEBAR_CLOSE)


def sidebar_values(pattern: re.Pattern[str], text: str) -> Iterator[str]:
    """The quoted values ``pattern`` finds in ``text``, skipping template literals that interpolate."""
    for match in pattern.finditer(text):
        value = match.group("value")
        if JS_INTERPOLATION not in value:
            yield value


def redirects_object(text: str) -> str:
    """The ``redirects: {...}`` object in comment-stripped config text, or "" when there is none."""
    return js_balanced_block(text, SITE_REDIRECTS_START_RE, REDIRECTS_TOKEN_RE, REDIRECTS_OPEN, REDIRECTS_CLOSE)


def site_config_text() -> str:
    """The site config with JavaScript comments removed, or "" when no config exists."""
    config = REPO / SITE_CONFIG
    if not config.is_file():
        return ""
    return strip_js_comments(config.read_text(encoding=UTF8_ENCODING))


def site_redirects(config_text: str | None = None) -> frozenset[str]:
    """The normalized route stems configured under ``redirects:`` in the site config."""
    text = redirects_object(site_config_text() if config_text is None else config_text)
    if not text:
        return frozenset()
    routes: set[str] = set()
    depth = 0
    for match in SITE_REDIRECT_TOKEN_RE.finditer(text):
        brace = match.group("brace")
        if brace == REDIRECTS_OPEN:
            depth += 1
        elif brace == REDIRECTS_CLOSE:
            depth -= 1
        elif match.group("key") is not None and depth == 1:
            value = match.group("value")
            if JS_INTERPOLATION not in value:
                routes.add(value.strip(SITE_ROUTE_SEPARATOR))
    return frozenset(routes)


def site_sidebar(
    config_text: str | None = None,
    path_cache: PathCache | None = None,
) -> tuple[frozenset[str], frozenset[Path]]:
    """The autogenerated directories and the pages the sidebar lists, from the site config.

    Both are empty when there is no site config, which leaves every site page
    but the convention ones to be reached by a link like any other document.
    A commented-out entry or group is read as absent. A page is listed by a
    ``link:`` route, a ``slug:``, or the bare-string shorthand for one.
    """
    stripped = site_config_text() if config_text is None else config_text
    if not stripped:
        return frozenset(), frozenset()
    cache = PathCache() if path_cache is None else path_cache
    text = sidebar_array(stripped)
    directories = frozenset(
        SITE_CONTENT_DIR + d.strip(SITE_ROUTE_SEPARATOR) + SITE_ROUTE_SEPARATOR
        for d in sidebar_values(SITE_AUTOGENERATE_RE, text)
    )
    routes = [r for r in sidebar_values(SITE_SIDEBAR_LINK_RE, text) if r.startswith(SITE_ROUTE_SEPARATOR)]
    index_suffix = f"{SITE_ROUTE_SEPARATOR}{SITE_INDEX_STEM}"
    for pattern in (SITE_SIDEBAR_SLUG_RE, SITE_SIDEBAR_SHORTHAND_RE):
        for slug in sidebar_values(pattern, text):
            stripped_slug = slug.strip(SITE_ROUTE_SEPARATOR)
            if stripped_slug == SITE_INDEX_STEM:
                routes.append(SITE_ROUTE_SEPARATOR)
            elif stripped_slug.endswith(index_suffix):
                routes.append(SITE_ROUTE_SEPARATOR + stripped_slug[: -len(index_suffix)] + SITE_ROUTE_SEPARATOR)
            else:
                routes.append(SITE_ROUTE_SEPARATOR + stripped_slug + SITE_ROUTE_SEPARATOR)
    pages = frozenset(cache.resolve(site_route_page(route, cache)) for route in routes)
    return directories, pages


def reached_by_shape(rel: str, site_directories: frozenset[str]) -> bool:
    """True for a document a reader reaches without anyone linking it.

    ``rel`` is repository-relative with forward slashes. Root-level
    dot-directories are tooling, not documentation, and are out of scope by
    the same rule as before; a dot-directory nested inside a documented area
    (``examples/gitops-repo/.github/``) is content and stays in scope, which
    ``glob_to_regex`` keeps true for the families: a wildcard does not match
    a segment that starts with a dot.
    """
    if "/" not in rel or rel.startswith("."):
        return True
    if rel.rsplit("/", 1)[1] == README_NAME:
        return True
    if rel.startswith(SITE_CONTENT_DIR):
        return rel.startswith(tuple(site_directories)) or rel[len(SITE_CONTENT_DIR) :] in SITE_CONVENTION_PAGES
    return any(pattern.match(rel) for pattern in FAMILY_PATTERNS)


def reached_files(
    markdown: list[Path],
    code: list[Path],
    links: Mapping[Path, Sequence[tuple[int, str]]] | None = None,
    citations: Mapping[Path, Sequence[tuple[int, str]]] | None = None,
    sidebar: tuple[frozenset[str], frozenset[Path]] | None = None,
    path_cache: PathCache | None = None,
) -> set[Path]:
    """Every document a reader reaches, resolved.

    Reach starts at the documents a reader arrives at without a link -- the
    shapes above, the sidebar's pages, and every design document a code file
    cites -- and follows links from there. An allowlisted document is a dead
    end: nothing is reached through it, so a document linked only from one is
    reported rather than hidden behind the entry. ``links`` (by resolved
    document), ``citations`` (by code file) and ``sidebar`` are what the
    caller has read already; each is read here when it is not given.
    """
    cache = PathCache() if path_cache is None else path_cache
    site_directories, sidebar_pages = site_sidebar(path_cache=cache) if sidebar is None else sidebar
    tracked = {cache.resolve(path): cache.rel_posix(path) for path in markdown}
    reached: set[Path] = set(sidebar_pages)
    for resolved, rel in tracked.items():
        if rel not in UNLINKED_ALLOWLIST and reached_by_shape(rel, site_directories):
            reached.add(resolved)
    for path in code:
        if citations is not None:
            file_citations: Iterable[tuple[int, str]] = citations[path]
            if not file_citations or cache.resolve(path) == SELF:
                continue
        else:
            if cache.resolve(path) == SELF:
                continue
            file_citations = code_citations(path)
        for _, cited in file_citations:
            reached.add(cache.resolve(REPO / cited))
    queue = [p for p in reached if p in tracked and tracked[p] not in UNLINKED_ALLOWLIST]
    while queue:
        source = queue.pop()
        for _, target in markdown_links(source) if links is None else links[source]:
            resolved = link_target(source, target, cache)
            if resolved is None:
                continue
            resolved = cache.resolve(resolved)
            if resolved in reached:
                continue
            reached.add(resolved)
            if resolved in tracked and tracked[resolved] not in UNLINKED_ALLOWLIST:
                queue.append(resolved)
    return reached


def check_unlinked(
    markdown: list[Path],
    reached: set[Path],
    site_directories: frozenset[str] | None = None,
    path_cache: PathCache | None = None,
) -> list[str]:
    """Report every document no reader reaches, and every allowlist entry that is stale.

    ``site_directories`` is the sidebar's autogenerated set when the caller has
    read the site config already.
    """
    cache = PathCache() if path_cache is None else path_cache
    if site_directories is None:
        site_directories, _ = site_sidebar(path_cache=cache)
    problems: list[str] = []
    tracked_rel = {cache.rel_posix(path) for path in markdown}
    for rel in sorted(UNLINKED_ALLOWLIST - tracked_rel):
        problems.append(f"{rel}: {ALLOWLIST_UNTRACKED_MESSAGE}")
    for path in markdown:
        rel = cache.rel_posix(path)
        linked = cache.resolve(path) in reached
        if rel in UNLINKED_ALLOWLIST:
            if linked:
                problems.append(f"{rel}: {ALLOWLIST_LINKED_MESSAGE}")
            elif reached_by_shape(rel, site_directories):
                problems.append(f"{rel}: {ALLOWLIST_EXEMPT_MESSAGE}")
            continue
        if not linked:
            problems.append(f"{rel}: {UNLINKED_MESSAGE}")
    return problems


def main() -> int:
    path_cache = PathCache()
    files = tracked_markdown(path_cache)
    if not files:
        print("ERROR: no Markdown files found.", file=sys.stderr)
        return 1

    # Each document, code file, and the site config is read once; the
    # broken-link checks and the reachability walk share those reads.
    tracked = tracked_paths(path_cache)
    problems: list[str] = []
    links = {path_cache.resolve(f): tuple(markdown_links(f)) for f in files}
    anchors: AnchorCache = {}
    config_text = site_config_text()
    redirects = site_redirects(config_text)
    for f in files:
        problems.extend(check_file(f, tracked, links[path_cache.resolve(f)], anchors, redirects, path_cache))
    problems.extend(check_anchor_allowlist(tracked, links, anchors, path_cache))

    code = tracked_code(path_cache)
    citations: dict[Path, tuple[tuple[int, str], ...]] = {}
    for f in code:
        text = f.read_text(encoding=UTF8_ENCODING)
        file_citations = tuple(code_citations(f, text=text))
        file_urls = tuple(code_site_urls(f, text=text))
        citations[f] = file_citations
        if file_citations or file_urls:
            problems.extend(
                check_code_file(f, tracked, file_citations, file_urls, anchors, redirects, path_cache)
            )

    sidebar = site_sidebar(config_text, path_cache)
    problems.extend(
        check_unlinked(
            files,
            reached_files(files, code, links, citations, sidebar, path_cache),
            sidebar[0],
            path_cache,
        )
    )

    print(
        f"Checked links, site routes and section anchors in {len(files)} Markdown files "
        f"and design-doc citations and published site URLs in {len(code)} code files, "
        f"and that a reader reaches every document "
        f"({len(BROKEN_ANCHOR_ALLOWLIST)} broken anchors and {len(UNLINKED_ALLOWLIST)} unreachable documents allowlisted)."
    )
    if problems:
        print(
            f"\n{len(problems)} broken link(s), anchor(s), citation(s) or unreachable document(s):\n",
            file=sys.stderr,
        )
        for p in problems:
            print(f"    {p}", file=sys.stderr)
        return 1
    print(
        "All relative links, site routes, section anchors, design-doc citations and published site URLs resolve, "
        "and a reader reaches every document."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
