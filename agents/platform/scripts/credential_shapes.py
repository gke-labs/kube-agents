"""The token shapes the platform scripts refuse to publish and redact before logging.

One list, read by two callers in two pods: `feedback_broker.validate` refuses a
report that carries any of them (a submission becomes a public issue), and
`credential_proxy.redact_credentials` blanks them out of a line the broker is
about to log (everything the broker writes leaves the cluster). Both used to
keep a list of their own, and the two had already diverged in grammar for the
same shape; this module is the one copy. It is seeded from the chart's
`AuditRedactor` (`charts/kube-agents/files/redactor.py`), which covers the
Hermes side and cannot be imported from here.

The sandbox image stages this file beside `feedback_broker.py`
(`deploy/sandbox/Dockerfile`), and the agent and broker images copy the whole
scripts tree, so each caller imports the same module wherever it runs.
"""

from __future__ import annotations

import bisect
import re
from typing import Any

REDACTED = "[REDACTED]"

# The header value has two forms. The redactor masks any twelve letters after
# "bearer" or "basic", which costs a blanked word in a log line. The refusing
# gate requires a digit or a =, + or / in the value and sixteen characters,
# because "the basic troubleshooting steps" and "Bearer authentication returns
# 401" are the vocabulary of an auth bug report, and a refusal costs a person
# their report.
HEADER_VALUE_REDACT = re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9_.=+/-]{12,}")
HEADER_VALUE_REFUSE = re.compile(r"(?i)\b(?:bearer|basic)\s+(?=[A-Za-z0-9_.=+/-]*[0-9=+/])[A-Za-z0-9_.=+/-]{16,}")

# A password in a URL, as the chart's `AuditRedactor` reads one (#7101): the
# user and the password hold what RFC 3986 lets into userinfo, less `,`, `;`
# and `'`, or a JSON escape kept whole. Go's encoder writes `&`, `<` and `>`
# as `\u0026`, `\u003c` and `\u003e`, and any encoder writes a `"` or a `\`
# in a password as `\"` or `\\`, so a password printed inside JSON is still
# a password. `\uXXXX`, `\\` and `\/` may sit in either part, and `\"` in the
# password only, so a match can't run across a closing quote and a key's `:`.
# The control escapes (`\n`, `\t` and the rest) stop a match, as the
# whitespace they stand for does. `worker_transcript.URL_USERINFO_RE` holds a
# copy (it ships without this module beside it), pinned to these.
URL_USER_GRAMMAR = r"(?:[^\s:/?#@\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\\/]))*"
URL_PASSWORD_GRAMMAR = r"(?:[^\s/?#\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\"\\/]))+"

# A JWT's first segment as the shape below reads it: `eyJ` and the segment's
# alphabet, up to the first `.` or other character outside it.
_JWT_FIRST_SEGMENT = re.compile(r"eyJ[A-Za-z0-9_-]*")
_JWT_PREFIX = "eyJ"


class _JwtShape:
    """The JWT shape, searched in time linear in the text (#8322).

    A compiled pattern's search tries every `eyJ` in turn, and each try reads
    the rest of its run before it fails, so a long run of `eyJ-eyJ-...` with
    no `.` took quadratic time. This answers `search`, `match`, `sub` and
    `subn` as the compiled `regex` does, with the same matches (`subn`'s mask
    runs on through overlapping JWTs, `end_through_overlap`), but a start
    that fails past its leading boundary skips the rest of its first segment:
    every later `eyJ` in that segment reaches the same `.` with a shorter
    first segment and the same segments after it, so it fails too. A start
    whose boundary doesn't hold skips nothing, since the next one's may.
    """

    def __init__(self, regex: re.Pattern[str]) -> None:
        self.regex = regex
        self.pattern = regex.pattern
        lead, prefix, _ = regex.pattern.partition(_JWT_PREFIX)
        if not prefix:
            raise ValueError(f"a JWT shape must start with {_JWT_PREFIX!r}: {regex.pattern!r}")
        self._lead = re.compile(lead + _JWT_PREFIX)
        # The shape without its leading boundary, for a JWT that starts inside
        # an earlier match's middle or last part, where an alphabet character
        # always precedes it and no boundary can hold (`end_through_overlap`).
        self._inside = re.compile(_JWT_PREFIX + regex.pattern[len(lead) + len(_JWT_PREFIX):], regex.flags)

    def search(self, text: str, pos: int = 0) -> re.Match[str] | None:
        # A negative `pos` is 0, as `re` reads it; `str.find` would count it
        # from the end.
        at = text.find(_JWT_PREFIX, max(pos, 0))
        while at != -1:
            if self._lead.match(text, at) is None:
                at = text.find(_JWT_PREFIX, at + 1)
                continue
            match = self.regex.match(text, at)
            if match is not None:
                return match
            at = text.find(_JWT_PREFIX, _JWT_FIRST_SEGMENT.match(text, at).end())
        return None

    def match(self, text: str, pos: int = 0) -> re.Match[str] | None:
        return self.regex.match(text, pos)

    def end_through_overlap(self, text: str, match: re.Match[str]) -> int:
        """Where a match's mask ends: past any JWT that starts inside its middle or last part and runs on past it.

        A part's alphabet takes in an `eyJ` and what follows it up to the next
        `.`, so a JWT that starts in the match's middle or last part would
        otherwise end at the match and keep its later parts. Every `eyJ` from
        the end of the match's first part up to the end so far is tried, the
        end moving out as each one reaches past it, so a JWT that starts in a
        joined one's parts goes too. One that starts in the first part reads
        the match's own later parts, so it ends where the match does.
        A start that doesn't reach past the end skips the rest of its first
        segment, as `search` does: every `eyJ` in that segment reaches the
        same `.` with a shorter first part. Linear in what it reads.
        """
        end = match.end()
        at = text.find(_JWT_PREFIX, match.start() + match.group(0).find(".") + 1, end)
        while at != -1:
            joined = self._inside.match(text, at)
            if joined is not None and joined.end() > end:
                end = joined.end()
            at = text.find(_JWT_PREFIX, _JWT_FIRST_SEGMENT.match(text, at).end(), end)
        return end

    def subn(self, replacement: Any, text: str) -> tuple[str, int]:
        pieces: list[str] = []
        kept_from = count = 0
        match = self.search(text)
        while match is not None:
            pieces.append(text[kept_from:match.start()])
            pieces.append(replacement(match) if callable(replacement) else match.expand(replacement))
            count += 1
            kept_from = self.end_through_overlap(text, match)
            match = self.search(text, max(kept_from, match.start() + 1))
        if not count:
            return text, 0
        pieces.append(text[kept_from:])
        return "".join(pieces), count

    def sub(self, replacement: Any, text: str) -> str:
        return self.subn(replacement, text)[0]


class _UrlShape:
    """The URL-password shape, whose mask never opens inside a JWT-shaped run.

    The URL is read before the JWT (see CREDENTIAL_SHAPES), and its scheme may
    hold `.` and `-` and run to 32 characters, so a match could open inside a
    JWT's middle or last part that runs straight on into the scheme. Its mask
    would then take the JWT's tail and leave the rest, its first two parts,
    too short to read as a JWT. So a match whose start falls inside a run
    `jwt` matches (`end_through_overlap` included) is masked from the run's
    start instead: the run goes with the URL. `search` and `match` answer as
    the compiled pattern does, since where a match opens doesn't change
    whether a text holds one; `subn` and `sub` mask as above. Linear: one
    pass of each shape and a bisection per match.
    """

    def __init__(self, regex: re.Pattern[str], jwt: _JwtShape) -> None:
        self.regex = regex
        self.pattern = regex.pattern
        self._jwt = jwt

    def search(self, text: str, pos: int = 0) -> re.Match[str] | None:
        return self.regex.search(text, pos)

    def match(self, text: str, pos: int = 0) -> re.Match[str] | None:
        return self.regex.match(text, pos)

    def _runs(self, text: str) -> tuple[list[int], list[int]]:
        starts: list[int] = []
        ends: list[int] = []
        match = self._jwt.search(text)
        while match is not None:
            end = self._jwt.end_through_overlap(text, match)
            starts.append(match.start())
            ends.append(end)
            match = self._jwt.search(text, max(end, match.start() + 1))
        return starts, ends

    def subn(self, replacement: Any, text: str) -> tuple[str, int]:
        pieces: list[str] = []
        kept_from = count = 0
        runs: tuple[list[int], list[int]] | None = None
        for match in self.regex.finditer(text):
            if runs is None:
                runs = self._runs(text)
            start = match.start()
            at = bisect.bisect_left(runs[0], start) - 1
            if at >= 0 and runs[1][at] > start:
                start = max(runs[0][at], kept_from)
            pieces.append(text[kept_from:start])
            pieces.append(replacement(match) if callable(replacement) else match.expand(replacement))
            count += 1
            kept_from = match.end()
        if not count:
            return text, 0
        pieces.append(text[kept_from:])
        return "".join(pieces), count

    def sub(self, replacement: Any, text: str) -> str:
        return self.subn(replacement, text)[0]


# The proxy's grammar (8+ per segment) rather than the chart's (10+): the
# looser one matches everything the stricter one does.
_SIGNED_JWT = _JwtShape(re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"))


# (what the shape is, the pattern). The name is what a refusal says; it never
# echoes the match. Patterns apply to raw text: a caller that lowercases first
# loses the case-sensitive shapes (AKIA, the prefixed sk- tokens), so none does.
CREDENTIAL_SHAPES: tuple[tuple[str, Any], ...] = (
    ("private key material", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # No leading word boundary on the GitHub shapes, as in the chart's list and
    # the proxy's before it: a token glued to the text before it, as a log line
    # truncated mid-word leaves it, is still a token.
    ("a GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("a fine-grained GitHub token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("a Google OAuth token", re.compile(r"\bya29\.[0-9A-Za-z_.-]{20,}")),
    ("an AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[A-Z2-7]{16}\b")),
    # The provider keys this install holds itself (LiteLLM's ANTHROPIC_API_KEY
    # and OPENAI_API_KEY): the bare sk- form and the prefixed one.
    ("a provider API key", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
    (
        "a provider API key",
        re.compile(r"(?<![\w-])sk-(?:ant|proj|svcacct|admin)-(?=[A-Za-z0-9_-]*[A-Z])[A-Za-z0-9_-]{32,}"),
    ),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("an authorization header value", HEADER_VALUE_REDACT),
    # Before the JWT, as in the gateway's redactor (`_redact_credentials`): a
    # password that holds a JWT-shaped run goes whole with its scheme and user,
    # where the JWT's mask first would leave the URL grammar nothing to match.
    (
        "a password in a URL",
        _UrlShape(
            re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}://" + URL_USER_GRAMMAR + ":" + URL_PASSWORD_GRAMMAR + "@"),
            _SIGNED_JWT,
        ),
    ),
    ("a signed JWT", _SIGNED_JWT),
)


# What the gate refuses: the redactor's list with the header value in its
# narrow form.
REFUSAL_SHAPES: tuple[tuple[str, Any], ...] = tuple(
    (name, HEADER_VALUE_REFUSE if pattern is HEADER_VALUE_REDACT else pattern)
    for name, pattern in CREDENTIAL_SHAPES
)


def find_credential_shape(text: str) -> str | None:
    """The name of the first shape text carries that a public filing must refuse, or None."""
    for name, pattern in REFUSAL_SHAPES:
        if pattern.search(text):
            return name
    return None


# Tool output is redacted with the shapes above in forms of their own
# (`redact_tool_output_counted`), because what a command prints is often JSON
# text (`kubectl -o json`) and what a log line holds is not:
#
# - The leading boundary also accepts a preceding JSON escape. `\n` before
#   `ya29.` leaves the escape's `n`, a word character, in front of the token,
#   where `\b` does not hold. The plain boundary stays an alternative, so
#   whatever the log form matches (a token right after any backslash, as in
#   a Windows path) the tool-output form matches too, with one exception: the
#   plain boundary never opens a match on the letter of a JSON escape (the `n`
#   of `\n`, the `u` of `\u0041`). A match opened there would take the letter
#   and leave its backslash alone in front of REDACTED, and JSON text with a
#   lone backslash no longer parses. The match opens after the escape instead.
# - A password in a URL may hold JSON escapes in its user and its password:
#   Go's encoder writes `&`, `<` and `>` as `\u0026`, `\u003c` and `\u003e`, and
#   any JSON encoder writes a `"` or a `\` in a password as `\"` or `\\`. As in
#   the log form, the match runs from the scheme to the `@` and all of it goes.
# - An authorization header value needs a header's context: `Authorization:`
#   or `authorization=` (any case, and the `[`, `map[` or quote that Go's and
#   kubectl's printing of a header map puts after it), or a curl `-H`, before
#   `bearer` or `basic`; or `bearer` or `basic` (any case) whose value holds a
#   digit, one of `+/=_-`, or a `.` with more of the value after it. Prose ("the basic troubleshooting steps") is what the model
#   reads, and the log form's any twelve letters would blank words in it. The
#   header's name is kept; `bearer` or `basic` and the value go.
# - Private key material is the whole PEM block, armour to armour, not the
#   armour line alone: in tool output the key body is what is read. It runs
#   to the END line when one starts within 16 KiB; otherwise to the `"`
#   closing its JSON string, 16 KiB, or the end of the text
#   (`_PrivateKeyBlocks`). It fails closed: other text up to 16 KiB after a
#   BEGIN line may go with the key.
_JSON_ESCAPE_BEFORE = r'(?<=\\[ntrbf"/\\])|(?<=\\u[0-9a-fA-F]{4})'
# Not on the letter of a JSON escape: one backslash, not itself escaped, then
# an escape's letter.
_NOT_ON_AN_ESCAPE_LETTER = r"(?!(?<=(?<!\\)\\)[bfnrtu])"
JSON_ESCAPE_BOUNDARY = r"(?:" + _JSON_ESCAPE_BEFORE + r"|\b" + _NOT_ON_AN_ESCAPE_LETTER + r")"
JSON_ESCAPE_OR_NO_WORD_BEFORE = r"(?:" + _JSON_ESCAPE_BEFORE + r"|(?<![\w-])" + _NOT_ON_AN_ESCAPE_LETTER + r")"
_WORD_BOUNDARY = r"\b"
_NO_WORD_BEFORE = r"(?<![\w-])"
_CASE_INSENSITIVE = "(?i)"
PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# How far after a BEGIN line its END line is looked for, and how much text a
# BEGIN with none takes. An RSA-8192 key in PEM is under 7 KiB.
PRIVATE_KEY_MAX_SPAN_CHARS = 16 * 1024


# Room past a block's end for a BEGIN line that starts inside the block to
# finish, so that one is found too.
_PRIVATE_KEY_ARMOUR_SLACK = 64


def _unescaped_quote(text: str, start: int) -> int:
    """The first `"` at or after `start` that no backslash escapes, or len(text)."""
    at = text.find('"', start)
    while at != -1:
        backslashes = 0
        while at - backslashes - 1 >= start and text[at - backslashes - 1] == "\\":
            backslashes += 1
        if backslashes % 2 == 0:
            return at
        at = text.find('"', at + 1)
    return len(text)


class _PrivateKeyBlocks:
    """The private-key shape's tool-output form: each PEM block, failing closed.

    Answers `subn` as a compiled pattern does, so it sits in TOOL_OUTPUT_SHAPES
    beside them. For each BEGIN line, in order: when an END line starts within
    PRIVATE_KEY_MAX_SPAN_CHARS of it, the block runs through that END line;
    otherwise it runs to the first unescaped `"` (the end of the JSON string
    it sits in), PRIVATE_KEY_MAX_SPAN_CHARS, or the end of the text, whichever
    comes first. Nothing between is checked against a key's grammar, so up to
    PRIVATE_KEY_MAX_SPAN_CHARS of other text after a BEGIN line may go with it:
    a key header in tool output is rare, and taking too much is the safe side.

    A block that ended without an END line may hold another BEGIN line (a
    stray header, then the real key): the block is extended by that BEGIN's
    own block, and so on until none is left inside, so the real key's body
    goes even past the first BEGIN's span. A block that ended at an END line
    skips the BEGIN lines inside it. The next END line and the next unescaped
    quote are searched for forward only, from where the last search stopped,
    and every step moves forward, so the pass is linear in the text.
    """

    pattern = PRIVATE_KEY_BEGIN.pattern

    def subn(self, replacement: Any, text: str) -> tuple[str, int]:
        begin = PRIVATE_KEY_BEGIN.search(text)
        if begin is None:
            return text, 0
        pieces: list[str] = []
        kept_from = count = 0
        # The next END line and unescaped quote at or after the last place
        # looked from, kept across BEGIN lines.
        end = PRIVATE_KEY_END.search(text, begin.end())
        quote = -1
        while begin is not None:
            first, start, block_end = begin, begin.start(), begin.end()
            while begin is not None:
                limit = min(len(text), begin.start() + PRIVATE_KEY_MAX_SPAN_CHARS)
                if end is not None and end.start() < begin.end():
                    end = PRIVATE_KEY_END.search(text, begin.end())
                if end is not None and end.start() < limit:
                    block_end = max(block_end, end.end())
                    break
                if quote < begin.end():
                    quote = _unescaped_quote(text, begin.end())
                block_end = max(block_end, min(quote, limit))
                begin = PRIVATE_KEY_BEGIN.search(text, begin.end(), min(len(text), block_end + _PRIVATE_KEY_ARMOUR_SLACK))
                if begin is not None and begin.start() >= block_end:
                    begin = None
            pieces.append(text[kept_from:start])
            pieces.append(replacement(first) if callable(replacement) else replacement)
            count += 1
            kept_from = block_end
            begin = PRIVATE_KEY_BEGIN.search(text, block_end)
        pieces.append(text[kept_from:])
        return "".join(pieces), count


PRIVATE_KEY_BLOCK = _PrivateKeyBlocks()


def redact_cut_private_key(text: str) -> tuple[str, int]:
    """A text a byte cap cut, with everything from its last BEGIN line on replaced when no END line follows it.

    Run on the cut text before `redact_tool_output_counted`: the key the cap
    cut has lost its END line, so what follows its BEGIN line, however long,
    goes. Returns the text and 1 when it replaced a key, else 0.
    """
    last = None
    for last in PRIVATE_KEY_BEGIN.finditer(text):
        pass
    if last is None or PRIVATE_KEY_END.search(text, last.end()) is not None:
        return text, 0
    return text[: last.start()] + REDACTED, 1
PRIVATE_KEY_SHAPE_NAME = "private key material"
HEADER_VALUE_SHAPE_NAME = "an authorization header value"
URL_PASSWORD_SHAPE_NAME = "a password in a URL"

# One JSON escape, whole: what the URL shape's user and password may hold in
# tool output beside their log-form characters.
_JSON_ESCAPE = r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])'
_URL_SCHEME = r"[a-zA-Z][a-zA-Z0-9+.-]{0,31}://"
_URL_USER = r"(?:[^\s:/?#@\[\]\"'<>{}\\|^`,;]|" + _JSON_ESCAPE + r")*"
_URL_PASSWORD_CHAR = r"(?:[^\s/?#\[\]\"'<>{}\\|^`,;]|" + _JSON_ESCAPE + r")"
URL_PASSWORD_TOOL_FORM = re.compile(JSON_ESCAPE_BOUNDARY + _URL_SCHEME + _URL_USER + ":" + _URL_PASSWORD_CHAR + "+@")

# The group a tool-output match keeps: the header's name before its value.
KEPT_LEAD_GROUP = "lead"
_HEADER_VALUE_CHAR = r"[A-Za-z0-9_.=+/-]"
_HEADER_LEAD = (
    r"(?P<" + KEPT_LEAD_GROUP + r">" + JSON_ESCAPE_BOUNDARY
    + r"(?i:authorization)(?:\\?[\"'])?\s*[:=]\s*(?:map\[|\[)?\s*(?:\\?[\"'])?|(?<![\w-])-H\s+(?:\\?[\"'])?)"
)
_HEADER_SCHEME_IN_CONTEXT = _HEADER_LEAD + r"(?i:bearer|basic)\s+"
_HEADER_SCHEME_BARE = JSON_ESCAPE_BOUNDARY + r"(?i:bearer|basic)\s+"
# A value's mark of a token rather than a word: a digit, one of `+/=_-`, or a
# `.` with more of the value after it (a sentence's full stop is not one).
_HEADER_TOKEN_MARK = "(?=" + _HEADER_VALUE_CHAR + r"*(?:[0-9+/=_-]|\.[A-Za-z0-9_=+/-]))"
HEADER_VALUE_TOOL_FORM = re.compile(
    _HEADER_SCHEME_IN_CONTEXT + _HEADER_VALUE_CHAR + "{12,}"
    + "|" + _HEADER_SCHEME_BARE + _HEADER_TOKEN_MARK + _HEADER_VALUE_CHAR + "{12,}"
)


def _tool_output_form(pattern: Any) -> Any:
    """`pattern` with its leading boundary widened to accept a preceding JSON escape.

    A `_JwtShape` comes back as one, around its widened pattern.
    """
    if isinstance(pattern, _JwtShape):
        return _JwtShape(_tool_output_form(pattern.regex))
    source, flags = pattern.pattern, ""
    if source.startswith(_CASE_INSENSITIVE):
        flags, source = _CASE_INSENSITIVE, source[len(_CASE_INSENSITIVE):]
    if source.startswith(_WORD_BOUNDARY):
        source = JSON_ESCAPE_BOUNDARY + source[len(_WORD_BOUNDARY):]
    elif source.startswith(_NO_WORD_BEFORE):
        source = JSON_ESCAPE_OR_NO_WORD_BEFORE + source[len(_NO_WORD_BEFORE):]
    return re.compile(flags + source)


# The shapes whose tool-output form is a pattern of its own rather than the
# log form with the widened boundary.
_TOOL_OUTPUT_OWN_FORMS: dict[str, Any] = {
    PRIVATE_KEY_SHAPE_NAME: PRIVATE_KEY_BLOCK,
    HEADER_VALUE_SHAPE_NAME: HEADER_VALUE_TOOL_FORM,
    URL_PASSWORD_SHAPE_NAME: _UrlShape(URL_PASSWORD_TOOL_FORM, _tool_output_form(_SIGNED_JWT)),
}
TOOL_OUTPUT_SHAPES: tuple[Any, ...] = tuple(
    _TOOL_OUTPUT_OWN_FORMS.get(name) or _tool_output_form(pattern) for name, pattern in CREDENTIAL_SHAPES
)


# What each shape's start looks like when a byte cap cut the text inside it:
# the shape's leading literal and at least CUT_BODY_MIN_CHARS of its body, at
# the very end of the text. The whole-shape patterns above need a minimum body
# length, so a token cut short of it would pass them; these match a cut text's
# last characters only (`redact_cut_tail`), never the middle of a text. Each
# carries its whole shape's leading boundary (none for the GitHub shapes, as
# there), and a lead with fewer body characters after it is kept: a word that
# happens to end in `ghs_`, `ASIA` or `github_` is not a token, and three
# characters of a body are not enough of one to use. The PEM armour line is
# absent: it is a label, not key material.
# They are run over the text's last CUT_TAIL_WINDOW_CHARS characters, which
# holds every shape above at the lengths its issuer mints (a JWT, the longest,
# runs to a few hundred bytes per segment) and bounds the work on a cut text
# of any size.
CUT_TAIL_WINDOW_CHARS = 4096
CUT_BODY_MIN_CHARS = 4
_CUT_BODY = "{" + str(CUT_BODY_MIN_CHARS) + ",}"
CUT_PREFIX_SHAPES: tuple[re.Pattern[str], ...] = (
    # A URL's scheme with a mask in it or before it: a JWT-shaped run just
    # before the scheme, or on it, is masked whole by the tool-output pass and
    # may take the scheme's first characters, which leaves the scheme grammar
    # nothing to read. So the scheme is read through the mask, with the user
    # (through any mask in it too) and the cut password after it. The
    # characters on each side of a mask are bounded as the scheme is; with
    # none before it, the match opens on the mask itself, which no word
    # boundary precedes. First, as the earliest start: a shape later in this
    # list can only match inside its span.
    re.compile(
        "(?:" + JSON_ESCAPE_BOUNDARY + r"[a-zA-Z][a-zA-Z0-9+.-]{0,30}|(?=" + re.escape(REDACTED) + "))"
        + "(?:" + re.escape(REDACTED) + r"[a-zA-Z0-9+.-]{0,31})+" + "://"
        + _URL_USER + "(?:" + re.escape(REDACTED) + _URL_USER + ")*"
        + ":" + "(?:" + _URL_PASSWORD_CHAR + "|" + re.escape(REDACTED) + ")*"
        + r"(?:\\(?:u[0-9a-fA-F]{0,3})?)?\Z"
    ),
) + tuple(
    _tool_output_form(re.compile(source))
    for source in (
        r"gh[pousr]_[A-Za-z0-9]" + _CUT_BODY + r"\Z",
        r"github_pat_[A-Za-z0-9_]" + _CUT_BODY + r"\Z",
        r"\bAIza[0-9A-Za-z_-]" + _CUT_BODY + r"\Z",
        r"\bya29\.[0-9A-Za-z_.-]" + _CUT_BODY + r"\Z",
        r"\b(?:AKIA|ASIA)[A-Z2-7]" + _CUT_BODY + r"\Z",
        r"\bsk-[A-Za-z0-9_-]" + _CUT_BODY + r"\Z",
        r"\bxox[abprs]-[A-Za-z0-9-]" + _CUT_BODY + r"\Z",
        r"\beyJ[A-Za-z0-9_-]" + _CUT_BODY + r"(?:\.[A-Za-z0-9_-]*){0,2}\Z",
    )
) + (
    # The header value's two contexts, as in its tool-output form; a cut value
    # may stop before its digit, so the bare form's mark is not required, and
    # prose that a cut ends four letters after `basic` or `bearer` goes.
    re.compile("(?:" + _HEADER_SCHEME_IN_CONTEXT + "|" + _HEADER_SCHEME_BARE + ")" + _HEADER_VALUE_CHAR + _CUT_BODY + r"\Z"),
    # The password, with the start of a JSON escape the cut fell inside.
    re.compile(
        JSON_ESCAPE_BOUNDARY + _URL_SCHEME + _URL_USER + ":" + _URL_PASSWORD_CHAR + _CUT_BODY
        + r"(?:\\(?:u[0-9a-fA-F]{0,3})?)?\Z"
    ),
)


# A token a tool wrapped across a line break (#8296, the tool-output side of
# #8092, under the same rule the answer scrubber takes). The head is a
# token's prefix and as much of the joiner alphabet as follows it
# (WRAPPED_TOKEN_HEAD), ending in one of WRAPPED_TOKEN_JOINERS; then any spaces
# or tabs, a line break, the next line's indent, and the run that starts that
# line. The head, the blanks, the break and the run become one REDACTED when:
# - the run is all its line holds up to the line's end (trailing spaces or
#   tabs allowed), or up to closing brackets (WRAPPED_TOKEN_ENDS) that blanks
#   and then a `:` or `=` don't follow. Anything else after the run is the
#   output's own next line and keeps it: a key and its separator, a quoted
#   value, a sentence, a command, a URL;
# - and the head and the run, joined, are one of WRAPPED_TOKEN_SHAPES that runs
#   on into the run. So a head shorter than its shape's minimum length still
#   goes, a token already whole on its line keeps the next line, and a prefix
#   with a word after it ("ya29." then "Thanks") is not a token.
# A token wrapped more than once goes on past its rest (`_wrapped_chain_end`):
# while the last run ends in a joiner and is alone on its line, the next line's
# run is more of the token when it is a rest by the same rule. There is no cap
# on the number of lines.
# A token that ends in a letter or digit before the break isn't read as
# wrapped, since a whole token may end there. The shapes whose alphabet holds
# no joiner (GitHub's classic tokens, the bare sk- key, an AWS key id) can't
# be read as wrapped; the header value, a URL's password and the PEM block
# have forms of their own.
WRAPPED_TOKEN_JOINERS = "-_."
WRAPPED_TOKEN_ENDS = ")]}>"
_WRAPPED_TOKEN_SHAPE_NAMES = (
    "a fine-grained GitHub token",
    "a Google API key",
    "a Google OAuth token",
    "a provider API key",
    "a Slack token",
    "a signed JWT",
)
WRAPPED_TOKEN_SHAPES: tuple[re.Pattern[str], ...] = tuple(
    pattern for name, pattern in CREDENTIAL_SHAPES if name in _WRAPPED_TOKEN_SHAPE_NAMES
)
# The head is found by itself and the line after it is read from where the
# head ends, so a head that isn't followed by a wrap costs no backtracking:
# a text of many heads with no line break between them is read once. Each
# head keeps its shape's leading boundary, in the tool-output form.
# Each head is a lead (the token's prefix, with its shape's leading boundary)
# and the alphabet that follows it.
_WRAPPED_TOKEN_LEADS: tuple[tuple[str, str], ...] = (
    (r"github_pat_", "A-Za-z0-9_"),
    (r"\bAIza", "0-9A-Za-z_-"),
    (r"\bya29\.", "0-9A-Za-z_.-"),
    (r"(?<![\w-])sk-(?:ant|proj|svcacct|admin)-", "A-Za-z0-9_-"),
    (r"\bxox[abprs]-", "A-Za-z0-9-"),
    (r"\beyJ", "A-Za-z0-9_.-"),
)
# Every head runs on through the whole joiner alphabet, not only its own
# shape's: the head finds candidates, and `_start_across` checks each shape
# from where its token starts, so a token glued after a prefix whose own
# alphabet stops short of it (`AIza-` before a JWT's `.`) is still inside the
# head that reaches the break.
_WRAPPED_HEAD_ALPHABET = "A-Za-z0-9_.-"
WRAPPED_TOKEN_HEAD = re.compile(
    "|".join(
        "(?:" + _tool_output_form(re.compile(lead + "[" + _WRAPPED_HEAD_ALPHABET + "]*")).pattern + ")"
        for lead, _ in _WRAPPED_TOKEN_LEADS
    )
)
WRAPPED_TOKEN_REST = re.compile(r"\r?\n[ \t]*([A-Za-z0-9][A-Za-z0-9_.-]*)")
_BLANKS = " \t"


def _wrapped_rest_ends_its_line(text: str, at: int) -> bool:
    """Whether what follows a wrapped token's rest, from `at`, lets the rest be taken (see WRAPPED_TOKEN_JOINERS)."""
    end = len(text)
    i = at
    while i < end and text[i] in _BLANKS:
        i += 1
    if i == end or text[i] in "\r\n":
        return True
    if text[at] not in WRAPPED_TOKEN_ENDS:
        return False
    i = at
    while i < end and text[i] in WRAPPED_TOKEN_ENDS:
        i += 1
    while i < end and text[i] in _BLANKS:
        i += 1
    return i == end or text[i] not in ":="


def _wrapped_chain_end(text: str, end: int) -> int:
    """Where a wrapped token whose rest ends at `end` ends, past any further lines it was wrapped across.

    While the run before `end` ends in a joiner and only blanks follow it to
    its line's end, the next line's run is taken too if it is a rest by the
    same rule (`WRAPPED_TOKEN_REST`, `_wrapped_rest_ends_its_line`). No cap:
    each line taken is consumed, so the work is linear in what is taken.

    What this may swallow: after a wrapped token, a line that is one word
    ending in a joiner ("pre-", "v1.") is read as more of it, and so is the
    line after by the same rule, up to the first line that is not one run
    alone or doesn't end in a joiner; that line, if it is a lone run (a word,
    a bare key whose separator is on the next line), goes as the token's last
    part. A false positive redacts text rather than leaking a credential.
    A value folded at a fixed width (base64 at 64 or 76 characters) breaks
    wherever the width falls, usually not after a joiner, so it isn't joined.
    Whether it is a token is decided by the head and its first rest alone
    (`_wrapped_token_span`), so a token wrapped so narrowly that those two
    fall short of its shape isn't taken.
    """
    while text[end - 1] in WRAPPED_TOKEN_JOINERS:
        at = end
        while at < len(text) and text[at] in _BLANKS:
            at += 1
        rest = WRAPPED_TOKEN_REST.match(text, at)
        if rest is None or not _wrapped_rest_ends_its_line(text, rest.end()):
            break
        end = rest.end()
    return end


def _start_across(shape: Any, joined: str, split: int) -> int | None:
    """Where the first match of `shape` in `joined` that runs from before `split` to past it starts, or None.

    Matches are taken left to right without overlap, as `subn` takes them, so
    a token whole before `split` is passed over and the search goes on after
    it. A JWT match ends where its mask does (`end_through_overlap`), so one
    whose run of overlapping JWTs crosses `split` starts the wrapped token.
    Linear in `joined`: each search starts where the last match ended, and
    the JWT shape searches in linear time itself (`_JwtShape`).
    """
    pos = 0
    while pos < split:
        match = shape.search(joined, pos)
        if match is None or match.start() >= split:
            return None
        end = shape.end_through_overlap(joined, match) if isinstance(shape, _JwtShape) else match.end()
        if end > split:
            return match.start()
        pos = max(end, match.start() + 1)
    return None


def _wrapped_token_span(text: str, head: re.Match[str]) -> tuple[int, int] | None:
    """Where the wrapped token in `head` starts and ends, or None when it isn't wrapped (see WRAPPED_TOKEN_JOINERS).

    The head and its first rest decide whether it is a token; the lines it
    was wrapped across after that are taken by `_wrapped_chain_end`.
    The token may start after the head does: an earlier prefix glued to it by
    a joiner (`eyJAAAA.` before a JWT, `AIza-` before a Slack token) starts
    the head too, and fails its own shape.
    """
    if head.end() == head.start() or text[head.end() - 1] not in WRAPPED_TOKEN_JOINERS:
        return None
    # Blanks between the joiner and the break are still the line's end, as
    # `_wrapped_chain_end` reads them on every later line (#9003).
    at = head.end()
    while at < len(text) and text[at] in _BLANKS:
        at += 1
    rest = WRAPPED_TOKEN_REST.match(text, at)
    if rest is None or not _wrapped_rest_ends_its_line(text, rest.end()):
        return None
    joined = head.group(0) + rest.group(1)
    starts = [
        start for start in (_start_across(shape, joined, len(head.group(0))) for shape in WRAPPED_TOKEN_SHAPES)
        if start is not None
    ]
    if not starts:
        return None
    return head.start() + min(starts), _wrapped_chain_end(text, rest.end())


def redact_wrapped_tokens(text: str) -> tuple[str, int]:
    """Tool output with each wrapped token replaced whole by REDACTED, and the count.

    A head that isn't wrapped leaves its text alone, and the search resumes
    at its end: the run after it may start the next token.
    """
    parts, last, pos, count = [], 0, 0, 0
    while True:
        head = WRAPPED_TOKEN_HEAD.search(text, pos)
        if head is None:
            break
        span = _wrapped_token_span(text, head)
        if span is None:
            pos = max(head.end(), head.start() + 1)
            continue
        start, end = span
        parts.append(text[last:start])
        parts.append(REDACTED)
        last = pos = end
        count += 1
    if not count:
        return text, 0
    parts.append(text[last:])
    return "".join(parts), count


def _kept_lead(match: re.Match[str]) -> str:
    """The part of a tool-output match that stays: a header's name, or nothing."""
    return match.groupdict().get(KEPT_LEAD_GROUP) or ""


def _tool_output_replacement(match: re.Match[str]) -> str:
    return _kept_lead(match) + REDACTED


def redact_counted(text: str) -> tuple[str, int]:
    """text with every shape replaced by REDACTED, and how many replacements were made."""
    total = 0
    for _, pattern in CREDENTIAL_SHAPES:
        text, replaced = pattern.subn(REDACTED, text)
        total += replaced
    return text, total


def redact_tool_output_counted(text: str) -> tuple[str, int]:
    """Tool output with every shape, in its tool-output form, replaced by REDACTED, and the count.

    Wrapped tokens go first, so the single-line shapes don't take a wrapped
    token's head and leave its rest behind.
    """
    text, total = redact_wrapped_tokens(text)
    for pattern in TOOL_OUTPUT_SHAPES:
        text, replaced = pattern.subn(_tool_output_replacement, text)
        total += replaced
    return text, total


def redact(text: str) -> str:
    """text with every shape replaced by REDACTED."""
    return redact_counted(text)[0]


# A cut inside a wrapped token's rest (or right after its line break): the
# text ends in a line break, the next line's indent and the start of a run,
# and the line before the break ends in a joiner.
# A cut between a `\r` and its `\n` ends in the `\r`; a bare `\r` is no line
# break, as for `WRAPPED_TOKEN_REST`.
_CUT_WRAPPED_REST = re.compile(r"(?:\r?\n[ \t]*(?:[A-Za-z0-9][A-Za-z0-9_.-]*)?|\r)\Z")


def _character_set(ranges: str) -> frozenset[str]:
    """The characters a regex class body such as `A-Za-z0-9_.-` names (a `-` last or first is itself)."""
    chars: set[str] = set()
    i = 0
    while i < len(ranges):
        if i + 2 < len(ranges) and ranges[i + 1] == "-":
            chars.update(chr(c) for c in range(ord(ranges[i]), ord(ranges[i + 2]) + 1))
            i += 3
        else:
            chars.add(ranges[i])
            i += 1
    return frozenset(chars)


_WRAPPED_HEAD_CHARS = _character_set(_WRAPPED_HEAD_ALPHABET)
_CUT_WRAPPED_LEADS: tuple[tuple[re.Pattern[str], frozenset[str]], ...] = tuple(
    (_tool_output_form(re.compile(lead)), _character_set(alphabet)) for lead, alphabet in _WRAPPED_TOKEN_LEADS
)


def _cut_wrapped_start(text: str) -> int | None:
    """Where a wrapped token that a cut left at the end of `text` starts, or None.

    The cut kept the head, its line break and part of the run after it, which
    `redact_wrapped_tokens` can't read as wrapped (the run doesn't end its
    line, and the joined value may be short of its shape's minimum) and the
    single-line `CUT_PREFIX_SHAPES` can't reach (they stop at the break). What
    goes starts at the earliest lead whose alphabet runs from it to the joiner
    before the break, so a prefix glued to the token goes with it here, which
    the uncut pass keeps: a cut text is redacted failing closed, and it goes when the head and the kept run hold at least
    CUT_BODY_MIN_CHARS characters after the lead. Each lead's run is read back
    from the break once, so the work is linear in the last line.
    """
    tail = _CUT_WRAPPED_REST.search(text, max(0, len(text) - CUT_TAIL_WINDOW_CHARS))
    if tail is None:
        return None
    # Blanks between the joiner and the break are still the line's end, as
    # the uncut pass reads them (`_wrapped_token_span`, #9003). Walked back
    # from the break, so a long run of blanks is read once.
    brk = tail.start()
    while brk > 0 and text[brk - 1] in _BLANKS:
        brk -= 1
    if brk == 0 or text[brk - 1] not in WRAPPED_TOKEN_JOINERS:
        return None
    run = len(tail.group(0).lstrip("\r\n \t"))
    line_start = max(text.rfind("\n", 0, brk) + 1, brk - CUT_TAIL_WINDOW_CHARS)
    # A run that starts with a JWT's `.` straight after a mask is the rest of
    # a JWT whose start, and whose lead, the mask already took
    # (`_JwtShape.end_through_overlap`): it goes from the mask on.
    head_start = brk
    while head_start > line_start and text[head_start - 1] in _WRAPPED_HEAD_CHARS:
        head_start -= 1
    if text.startswith(".", head_start) and text.endswith(REDACTED, 0, head_start):
        return head_start - len(REDACTED)
    best = None
    for lead, alphabet in _CUT_WRAPPED_LEADS:
        run_start = brk
        while run_start > line_start and text[run_start - 1] in alphabet:
            run_start -= 1
        found = lead.search(text, run_start, brk)
        if found is None or (best is not None and found.start() >= best):
            continue
        if brk - found.end() + run >= CUT_BODY_MIN_CHARS:
            best = found.start()
    return best


_CUT_PARTS_AFTER_MASK = re.compile(re.escape(REDACTED) + r"(?:\.[A-Za-z0-9_-]*){1,2}\Z")


def redact_cut_tail(text: str) -> tuple[str, int]:
    """A text a byte cap cut, with a shape's partial start at its end replaced by REDACTED.

    Run after `redact_tool_output_counted`, which has already taken every whole shape, so
    what is left at the end is a token the cap cut short of its minimum
    length, or one the cap cut inside its wrapped rest (`_cut_wrapped_start`).
    Returns the text and 1 when it replaced a tail, else 0.
    """
    start = _cut_wrapped_start(text)
    if start is not None:
        return text[:start] + REDACTED, 1
    # A mask then one or two dotted parts at the cut: a JWT whose mask ran
    # into the start of the next one (`_JwtShape.end_through_overlap`), or
    # one masked whole with a cut JWT glued to it, so the next one's `eyJ`
    # is under the mask and the prefix shapes below can't see it. Masked to
    # the end, failing closed.
    after_mask = _CUT_PARTS_AFTER_MASK.search(text, max(0, len(text) - CUT_TAIL_WINDOW_CHARS))
    if after_mask is not None:
        return text[: after_mask.start()] + REDACTED, 1
    offset = max(0, len(text) - CUT_TAIL_WINDOW_CHARS)
    window = text[offset:]
    # The match that starts first, whichever shape it is (list order breaks a
    # tie): a later shape's start inside an earlier one's span (a JWT's lead in
    # a URL's password) would otherwise leave the earlier one's start in place.
    matches = [match for match in (pattern.search(window) for pattern in CUT_PREFIX_SHAPES) if match is not None]
    if matches:
        match = min(matches, key=lambda m: m.start())
        return text[: offset + match.start()] + _kept_lead(match) + REDACTED, 1
    return text, 0
