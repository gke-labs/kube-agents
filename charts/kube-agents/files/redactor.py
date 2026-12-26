"""Centralised redaction and pseudonymisation for audit logs and session metadata.

Two independent jobs live here because both are needed by the same four call
sites (the two audit hooks, the session store, and the OTel bridge):

* :meth:`AuditRedactor.redact` / :meth:`AuditRedactor.redact_text` strip
  credentials and e-mail addresses out of anything on its way to the audit
  file or a log.
* :meth:`AuditRedactor.hmac_hash` turns a user identity into a stable
  pseudonym, so session rows and span attributes carry a hash rather than the
  address itself.

A third, optional layer sits on top of the first: :class:`RedactionRule`
objects an operator configures -- IP literals, a cluster name, a project id --
each masked or pseudonymised after the built-in credential patterns have run.
:meth:`AuditRedactor.rules_from_config` builds them from the plain mapping the
chart renders, and the LiteLLM gateway hook is the consumer today. A caller
that passes no rules sees exactly what it saw before the layer existed.

The canonical copy is `agents/chat/defaults/plugins/common/redactor.py`;
`charts/kube-agents/files/redactor.py` is a byte-identical mirror the chart
mounts into the stock LiteLLM image, because Helm cannot read outside the chart.
`tests/test_litellm_redaction.py` fails when the two drift: edit the plugin copy
and copy it over.

Deliberately *not* here: raising on a match. These helpers are called from
`pre_gateway_dispatch` and from `start_span`, so an exception — including one
from a regex false positive — would land in the message-dispatch path or in
every span the agent opens. Redaction fails open by design; the enforcement
boundary is Kubernetes RBAC and the credential proxy, not a logging hook.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger("hermes.plugin.common.redactor")

SALT_ENV_VAR = "SESSION_KV_SALT"
RULE_FILE_ENCODING = "utf-8"

# The two things a configured rule may do to a match. `mask` replaces it with
# a fixed marker; `pseudonym` replaces it with a salted HMAC prefix, so the
# same value maps to the same token within one salt and nothing maps back.
RULE_ACTION_MASK = "mask"
RULE_ACTION_PSEUDONYM = "pseudonym"
RULE_ACTIONS = frozenset({RULE_ACTION_MASK, RULE_ACTION_PSEUDONYM})
# The built-in IP rule accepts one more: `off` leaves IP literals alone while
# the credential patterns and any custom rules still run.
IP_RULE_ACTION_OFF = "off"
IP_RULE_ACTIONS = RULE_ACTIONS | {IP_RULE_ACTION_OFF}
IP_RULE_NAME = "ip"
# Twelve hex characters (48 bits) of the HMAC: enough that two identifiers in
# one estate do not collide, short enough to read in a prompt or a log line.
PSEUDONYM_HEX_LENGTH = 12
# A rule name ends up inside the replacement token and in a log line keyed by
# it, so it is kept to the characters that survive both unambiguously.
RULE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
# A mask marker is the rule name upper-cased with every run of characters
# outside [A-Za-z0-9] folded to one underscore: `cluster-name` masks as
# `[REDACTED_CLUSTER_NAME]`. Names that differ only in punctuation share a
# marker, though their counts stay distinct.
MASK_MARKER_FORMAT = "[REDACTED_{}]"
MASK_NAME_FOLD_PATTERN = re.compile(r"[^A-Za-z0-9]+")
# The keys a configured rule may carry. `pattern` is a regular expression,
# `literal` an exact string; a rule names exactly one of the two.
RULE_CONFIG_KEYS = frozenset({"name", "pattern", "literal", "action"})
RULE_CONFIG_KEY_NAME = "name"
RULE_CONFIG_KEY_PATTERN = "pattern"
RULE_CONFIG_KEY_LITERAL = "literal"
RULE_CONFIG_KEY_ACTION = "action"
CONFIG_KEY_IP = "ip"
CONFIG_KEY_IP_ACTION = "action"
CONFIG_KEY_IP_ALLOW_CIDRS = "allowCidrs"
CONFIG_KEY_RULES = "rules"
# Candidates only: both are validated with the ipaddress module before they
# are touched, which is what keeps `999.1.1.1`, a `12:30:45` timestamp and a
# six-group MAC address out. The IPv4 lookarounds refuse to take the tail of a
# longer dotted run such as `1.2.3.4.5`; the IPv6 ones refuse to start or end
# inside a word or a longer colon run.
IPV4_CANDIDATE_PATTERN = re.compile(r"(?<!\d\.)\b(?:\d{1,3}\.){3}\d{1,3}\b(?!\.\d)")
IPV6_CANDIDATE_PATTERN = re.compile(
    r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])"
)
# Counter names for the two built-in layers when a caller asks for counts.
COUNT_NAME_CREDENTIAL = "credential"
COUNT_NAME_EMAIL = "email"
REDACTED_SECRET_MARKER = "[REDACTED_SECRET]"
REDACTED_PRIVATE_KEY_MARKER = "[REDACTED_PRIVATE_KEY]"
CREDENTIAL_MARKERS = (REDACTED_SECRET_MARKER, REDACTED_PRIVATE_KEY_MARKER)
EMAIL_MARKER = "[REDACTED_EMAIL]"
# Every built-in and rule mask marker starts with this. A value that already
# holds one is left alone rather than masked again, which is what used to turn
# a blanked `password: [REDACTED_SECRET]` line into `[REDACTED_SECRET]]`.
REDACTED_MARKER_PREFIX = "[REDACTED_"


class _TokenSpan:
    """Where a token's mask starts and ends, read as a match's `start()` and `end()`."""

    __slots__ = ("_start", "_end")

    def __init__(self, start: int, end: int) -> None:
        self._start, self._end = start, end

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end
# A value that is nothing but redaction markers is already masked. One that
# starts with a marker and holds more is not: an earlier pass masked a token
# at its start (a glued-key head, #9136) and the rest may be a secret.
ALREADY_MASKED_VALUE_PATTERN = re.compile(r"(?:\[REDACTED_[A-Z0-9_]*\]\s*)+")
WHOLE_MARKER_PATTERN = re.compile(r"^\[REDACTED_[A-Z0-9_]+\]$")
#: A marker this module writes, wherever it sits in a text: a mask ``[REDACTED_<NAME>]``
#: or a pseudonym ``[<name>:<hex>]``. ``apply_rules`` never rewrites one, so a second
#: pass over redacted text, at the gateway after the image or the other way round,
#: is a no-op and both layers hold the same token.
MARKER_SPAN_PATTERN = re.compile(r"\[(?:REDACTED_[A-Z0-9_]+|[A-Za-z0-9][A-Za-z0-9_.\-]*:[0-9a-f]{%d})\]" % PSEUDONYM_HEX_LENGTH)
# Values a credential-named key can hold that are not credentials:
# `automountServiceAccountToken: false` is a switch, `value: none` a
# placeholder, and masking either puts a marker where a manifest needs the
# literal.
NON_CREDENTIAL_VALUES = frozenset({"true", "false", "null", "none"})
# An env value that only references another variable (`$(DB_PASSWORD)`) names
# a credential rather than holding one.
ENV_REFERENCE_PATTERN = re.compile(r"^\$\([A-Za-z_][A-Za-z0-9_]*\)$")
# A YAML block scalar indicator (`|`, `>-`, `|2+`): the value is on the lines
# below, not on this one.
BLOCK_SCALAR_PATTERN = re.compile(r"^[|>][+-]?[0-9]?[+-]?$")
YAML_QUOTES = ("'", '"')
# The key names the key/value and env-pair patterns treat as credentials. The
# secret half of an AWS key pair has no shape of its own, so it is caught here
# by name (`aws_secret_access_key`), as is a `SECRET_KEY` setting. `secret_key`
# needs its separator: camel-case `secretKey` is how an ExternalSecret names a
# key inside a Secret, which is not a credential.
CREDENTIAL_NAME_WORDS = (
    r"(?:password|passwd|secret|token|api[_-]?key|apikey"
    r"|access[_-]?token|access[_-]?key|secret[_-]key|client[_-]?secret)"
)
# A Kubernetes Secret as a parsed object: the fields whose every value is
# credential material, whatever the keys under them are called.
CREDENTIAL_OBJECT_KIND = "Secret"
CREDENTIAL_OBJECT_FIELDS = frozenset({"data", "stringData"})
KIND_KEY = "kind"
# A parsed env entry: `{"name": "DB_PASSWORD", "value": "…"}`.
ENV_NAME_KEY = "name"
ENV_VALUE_KEY = "value"
# A mapping key that names or points at a credential rather than holding one:
# `secretName`, `tokenPath`, `passwordFile`, `authMode`. Its last word decides,
# so `api_key` and `client_secret` still mask. The text patterns reach the
# same answer by requiring the credential word at the end of the name.
NON_CREDENTIAL_KEY_SUFFIXES = frozenset({"name", "names", "path", "file", "mode", "ref", "type", "kind"})
KEY_WORD_SPLIT_PATTERN = re.compile(r"[^a-z0-9]+")
CAMEL_CASE_BOUNDARY_PATTERN = re.compile(r"([a-z0-9])([A-Z])")
# Mandatory verbatim substrings for AuditRedactor pre-checks. Lower-case
# entries for case-insensitive regexes are tested against `text.lower()` only
# when `text.isascii()`, because `re.IGNORECASE` without `re.ASCII` folds
# non-ASCII letters (U+0130, U+0131, U+017F, U+212A) to ASCII and `str.lower()`
# expands U+0130 to two characters, shifting offsets.
PEM_BOUNDARY_LITERAL = "-----"
NEWLINE_LITERAL = "\n"
DOUBLE_QUOTE_LITERAL = '"'
BACKSLASH_LITERAL = "\\"
COLON_LITERAL = ":"
EQUALS_LITERAL = "="
DOT_LITERAL = "."
AT_SIGN_LITERAL = "@"
HYPHEN_LITERAL = "-"
BLOCK_SCALAR_INDICATORS = ("|", ">")
URL_SCHEME_LITERAL = "://"
AIZA_PREFIX = "AIza"
YA29_PREFIX = "ya29."
GITHUB_CLASSIC_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")
GITHUB_PAT_PREFIX = "github_pat_"
SLACK_PREFIX = "xox"
JWT_PREFIX = "eyJ"
SK_PREFIX = "sk-"
PREFIXED_SK_PREFIXES = ("sk-ant-", "sk-proj-", "sk-svcacct-", "sk-admin-")
AWS_KEY_ID_PREFIXES = ("AKIA", "ASIA")
WRAPPED_DIRECT_PREFIXES = (
    AIZA_PREFIX,
    YA29_PREFIX,
    GITHUB_PAT_PREFIX,
    SLACK_PREFIX,
    JWT_PREFIX,
)
BEARER_SCHEME_LITERALS = ("bearer", "basic")
JSON_KIND_KEY_LITERAL = '"kind"'
JSON_CREDENTIAL_KIND_LITERAL = '"Secret"'
DATA_BLOCK_KEY_LITERALS = ("data", "stringData")
# Preserves _redact_secret_blocks's pre-existing fast-path guard (stricter than
# SECRET_BLOCK_PATTERN's `\s*` before `:`).
DATA_BLOCK_OPEN_LITERALS = ("data:", "stringData:")
YAML_ENV_NAME_LITERAL = "name:"
YAML_ENV_VALUE_LITERAL = "value:"
JSON_ENV_NAME_LITERAL = '"name"'
JSON_ENV_VALUE_LITERAL = '"value"'
# Every branch of CREDENTIAL_NAME_WORDS contains one of these five stems, none
# of which overlaps itself (each begins with a character it contains once).
# Each stem maps to every lower-case prefix (including "" when the bare stem is
# a branch) that can precede it in a branch, longest first; `secret_key` /
# `secret-key` share the `secret` start.
CREDENTIAL_NAME_STEM_PREFIXES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("password", ("",)),
    ("passwd", ("",)),
    ("secret", ("client_", "client-", "client", "")),
    ("token", ("access_", "access-", "access", "")),
    ("key", ("access_", "access-", "access", "api_", "api-", "api")),
)
CREDENTIAL_NAME_STEMS: Tuple[str, ...] = tuple(
    stem for stem, _ in CREDENTIAL_NAME_STEM_PREFIXES
)
# Replacement template for BEARER_TOKEN_PATTERN (preserves the scheme word).
BEARER_REDACTED_REPLACEMENT = r"\1 " + REDACTED_SECRET_MARKER

_fallback_salt: Optional[bytes] = None
_fallback_salt_lock = threading.Lock()


def _resolve_salt() -> bytes:
    """Return the HMAC salt, generating a per-process one if none is configured.

    Failing closed here was tried and is wrong: ``hmac_hash`` is called
    unconditionally for any Google Chat user id, from ``SessionMetadata``'s
    constructor, and the caller swallows the exception — so a missing salt took
    out session metadata entirely (no session_id, chat_id or thread_id row ever
    written) and with it thread resolution, incident lookup and span identity.

    The salt is optional in every install path, so "absent" is the common case
    on upgrade rather than a misconfiguration. Degrade loudly instead: hashes
    stay correct and unlinkable, they simply stop being comparable across a pod
    restart.
    """
    configured = (os.getenv(SALT_ENV_VAR) or "").strip()
    if configured:
        return configured.encode("utf-8")

    global _fallback_salt
    with _fallback_salt_lock:
        if _fallback_salt is None:
            _fallback_salt = secrets.token_bytes(32)
            logger.warning(
                "%s is not configured; falling back to a per-process random salt. "
                "Identity pseudonyms remain safe but will not be stable across pod "
                "restarts. Set %s in the agent Secret to make them stable.",
                SALT_ENV_VAR,
                SALT_ENV_VAR,
            )
        return _fallback_salt


@dataclass(frozen=True)
class RedactionRule:
    """One operator-configured substitution, applied after the credential patterns.

    ``canonical`` is the hook the IP rules use: given the matched text it
    returns the value to act on, or ``None`` to leave the match untouched (an
    invalid address, or one inside an allowlisted CIDR). A pseudonym is taken
    over the canonical form, so ``::1`` and ``0:0:0:0:0:0:0:1`` share a token.
    """

    name: str
    pattern: "re.Pattern[str]"
    action: str = RULE_ACTION_MASK
    canonical: Optional[Callable[[str], Optional[str]]] = None

    def __post_init__(self) -> None:
        if not RULE_NAME_PATTERN.match(self.name or ""):
            raise ValueError(
                f"redaction rule name {self.name!r} must match {RULE_NAME_PATTERN.pattern}"
            )
        if self.action not in RULE_ACTIONS:
            raise ValueError(
                f"redaction rule {self.name!r}: action {self.action!r} is not one of "
                f"{sorted(RULE_ACTIONS)}"
            )

    @property
    def mask(self) -> str:
        return MASK_MARKER_FORMAT.format(MASK_NAME_FOLD_PATTERN.sub("_", self.name).upper())


class AuditRedactor:
    """Stateless regex and dictionary redactor for secrets and PII."""

    # A private key block: its BEGIN line, any text, its END line. The END
    # line names nothing of the BEGIN line: no group of one is read in the
    # other, and the key kinds may differ. `mask_private_keys` relies on
    # that. It masks with the two halves in one pass. The whole pattern takes
    # its text from the halves, so the three texts cannot drift; the three
    # must also keep the same flags, which the tests hold. The whole pattern
    # stays a compiled pattern for the code that searches with it; a search
    # with it has the quadratic cost that `mask_private_keys` avoids.
    PRIVATE_KEY_LINE_REST = r"(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----"
    PRIVATE_KEY_BEGIN_PATTERN = re.compile(r"-----BEGIN\s+" + PRIVATE_KEY_LINE_REST, re.IGNORECASE)
    PRIVATE_KEY_END_PATTERN = re.compile(r"-----END\s+" + PRIVATE_KEY_LINE_REST, re.IGNORECASE)
    PRIVATE_KEY_PATTERN = re.compile(
        PRIVATE_KEY_BEGIN_PATTERN.pattern + r"[\s\S]*?" + PRIVATE_KEY_END_PATTERN.pattern,
        re.IGNORECASE,
    )
    GCP_API_KEY_PATTERN = re.compile(r"AIza[0-9A-Za-z\-_]{35}")
    GCP_OAUTH_TOKEN_PATTERN = re.compile(r"ya29\.[0-9A-Za-z\-_.]{20,}")
    # A credential key glued to an open-ended token's end (#8714, #8828): the
    # token's body takes the key's letters, so its mask leaves the key/value
    # rule no key. GLUED_TOKEN_PATTERNS, below, lists those tokens; a JWT is
    # read the same way (`_glued_token_matches`, #9136).
    # The sign after a token match, as the key/value rule's separator allows
    # it, and the credential name word that ends the match.
    GLUED_KEY_SIGN_PATTERN = re.compile(r"[\"']?[ \t]*[:=]")
    GLUED_KEY_NAME_PATTERN = re.compile(r"(?i)" + CREDENTIAL_NAME_WORDS + r"$")
    # The rest of a key whose first part a token's body took, up to the sign:
    # a `ghp_`, `sk-` or `xoxb-` body stops at `_` or `-`, so in
    # `sk-<body>api_key=v` the match ends at `api` and `_key` is left. Bounded,
    # so reading it after every match stays linear.
    GLUED_KEY_TAIL_PATTERN = re.compile(r"[A-Za-z0-9_\-]{0,64}")
    # `basic` as well as `bearer`, and the base64 alphabet in the value: a
    # `Authorization: Basic <b64>` header is a credential in exactly the way a
    # bearer token is. The scheme is preserved so the record still says which.
    BEARER_TOKEN_PATTERN = re.compile(r"(?i)\b(bearer|basic)\s+([a-zA-Z0-9_\-.=+/]{12,})")
    # On a glued line, a bearer value that runs into a glued token's head mask
    # (`Bearer Zk9-[REDACTED_SECRET]token=v`): the mask cut it short of the
    # bearer rule's 12 characters, so its start is masked with the head.
    BEARER_INTO_GLUED_HEAD_PATTERN = re.compile(
        r"(?i)\b(bearer|basic)\s+[a-zA-Z0-9_\-.=+/]*" + re.escape(REDACTED_SECRET_MARKER)
    )
    GITHUB_TOKEN_PATTERN = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")
    OPENAI_TOKEN_PATTERN = re.compile(r"sk-[A-Za-z0-9]{20,}")
    # `sk-` keys with a hyphenated family segment -- Anthropic (`sk-ant-api03-…`)
    # and OpenAI project, service-account and admin keys -- which
    # OPENAI_TOKEN_PATTERN misses because it stops at the first hyphen. Real
    # ones are long and mixed-case; a Kubernetes name is lower-case by rule, so
    # the upper-case lookahead keeps `deploy/sk-proj-ingest-worker` readable,
    # and the lookbehind a name that merely contains `sk-proj-`.
    PREFIXED_SK_TOKEN_PATTERN = re.compile(
        r"(?<![\w-])sk-(?:ant|proj|svcacct|admin)-(?=[A-Za-z0-9_\-]*[A-Z])[A-Za-z0-9_\-]{32,}"
    )
    # An AWS access key id: `AKIA` for a long-term key, `ASIA` for an STS
    # session credential, then sixteen base32 characters.
    AWS_ACCESS_KEY_ID_PATTERN = re.compile(r"\b(?:AKIA|ASIA)[A-Z2-7]{16}\b")
    # The password in a URL's userinfo, `scheme://user:password@host`. Only the
    # password is masked, so the record still names the user and the host. It
    # runs before EMAIL_PATTERN, which would otherwise read `password@host` as
    # an address and take the host with it, and before the IP rules, which
    # would otherwise leave the password beside a pseudonymised host.
    # - The password runs to the last `@` before the host, as URL parsers read
    #   it, so a raw `@` inside it is masked too.
    # - Neither part may hold a character RFC 3986 keeps out of userinfo, nor
    #   `,`, `;` or `'`, so the match cannot run across the fields of compact JSON
    #   or a CSV line to the next `@`, and `<password>` / `${VAR}` placeholders
    #   stay readable.
    # - The scheme is capped so a long alphanumeric run is not rescanned from
    #   every position.
    # - Either part may also hold a JSON escape, whole: `\uXXXX`, `\\` and
    #   `\/` in either, and `\"` in the password only. Go's encoder writes
    #   `&`, `<` and `>` as `\u0026`, `\u003c` and `\u003e`, and any encoder
    #   a `"` or a `\` in a password as `\"` or `\\`, so a password printed
    #   inside JSON is still matched. The control escapes (`\n`, `\t` and the
    #   rest) stop the match, as the whitespace they stand for does, so it
    #   can't run from a `host:port` across a line to a later `@`; and a `\"`
    #   can't sit in the user, so it can't run across a closing quote and a
    #   key's `:` in escaped JSON.
    #   The scheme may also start right after an escape: `\b` already holds
    #   there, but it would count the escape's letters into the capped scheme
    #   (`\u0026` plus a long scheme), so the escape itself is a boundary too.
    #   This only widens the match; nothing the pattern took before is left.
    URL_PASSWORD_PATTERN = re.compile(
        r"(?:\b|(?<=\\[ntrbf\"/\\])|(?<=\\u[0-9a-fA-F]{4}))"
        r"([a-zA-Z][a-zA-Z0-9+.\-]{0,31}://"
        r"(?:[^\s:/?#@\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\\/]))*:)"
        r"((?:[^\s/?#\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\"\\/]))+)@"
    )
    # The three token shapes this redactor was missing that `redact_secrets` in
    # agents/platform/skills/fleet-audit/scripts/audit_report.py already had.
    # The JWT shape is what a projected ServiceAccount token looks like, so it
    # is the one most likely to reach a tool result in this deployment.
    GITHUB_PAT_PATTERN = re.compile(r"github_pat_[A-Za-z0-9_]{20,}")
    SLACK_TOKEN_PATTERN = re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}")
    # The token patterns whose open-ended body takes a glued key's letters
    # (#8714, #8828): `_redact_glued_kv_pairs` masks each such token up to the
    # key first, and a JWT too (`_glued_token_matches`, #9136), whose last
    # part takes a glued key's letters the same way. Not covered: a key glued
    # to a bearer or basic value with no listed token in it
    # (`Bearer <value>token: v`), whose mask takes the key with the value, so
    # the value after the sign stays. Nor is an AWS access key
    # id with a key glued on (`AKIA<16>token=v`): its pattern's `\b` refuses
    # the match, so the id stays and only the value is masked.
    GLUED_TOKEN_PATTERNS = (
        GCP_OAUTH_TOKEN_PATTERN,
        GITHUB_TOKEN_PATTERN,
        GITHUB_PAT_PATTERN,
        SLACK_TOKEN_PATTERN,
        PREFIXED_SK_TOKEN_PATTERN,
        OPENAI_TOKEN_PATTERN,
    )
    GLUED_PATTERN_PREFIXES = {
        GCP_OAUTH_TOKEN_PATTERN: (YA29_PREFIX,),
        GITHUB_TOKEN_PATTERN: GITHUB_CLASSIC_PREFIXES,
        GITHUB_PAT_PATTERN: (GITHUB_PAT_PREFIX,),
        SLACK_TOKEN_PATTERN: (SLACK_PREFIX,),
        OPENAI_TOKEN_PATTERN: (SK_PREFIX,),
    }
    JWT_PATTERN = re.compile(
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
    )
    # A token wrapped past a line break (#8296; the answer scrubber's rule
    # from #8092, which the credential broker's tool-output redactor follows
    # too). The head is a token's prefix and as much of the joiner alphabet
    # as follows it (WRAPPED_TOKEN_HEAD_PATTERN), ending in one of
    # WRAPPED_TOKEN_JOINERS; then any spaces or tabs, a line break, the next
    # line's indent, and the run that starts that line. The head, the blanks,
    # the break and the run become one marker when:
    # - the run is all its line holds up to the line's end (trailing spaces or
    #   tabs allowed), or up to closing brackets (WRAPPED_TOKEN_ENDS) that
    #   blanks and then a `:` or `=` don't follow. Anything else after the
    #   run is the text's own next line, and keeps it: a key and its
    #   separator, a quoted value, a sentence, a command, a URL;
    # - and the head and the run, joined, are one of WRAPPED_TOKEN_SHAPES that
    #   runs on into the run. So a head shorter than its shape's minimum length
    #   still goes, a token already whole on its line keeps the next line, and
    #   a prefix with a word after it ("ya29." then "Thanks") is not a token.
    # A token wrapped more than once goes on past its rest
    # (`_wrapped_chain_end`): while the last run ends in a joiner and is alone
    # on its line, the next line's run is more of the token when it is a rest
    # by the same rule, with no cap on the number of lines.
    # A token that ends in a letter or digit before the break isn't read as
    # wrapped, since a whole token may end there. The shapes whose alphabet
    # holds no joiner (GitHub's classic tokens, the bare sk- key, an AWS key
    # id) can't be read as wrapped.
    WRAPPED_TOKEN_JOINERS = "-_."
    WRAPPED_TOKEN_ENDS = ")]}>"
    WRAPPED_TOKEN_SHAPES = (
        GCP_API_KEY_PATTERN,
        GCP_OAUTH_TOKEN_PATTERN,
        GITHUB_PAT_PATTERN,
        SLACK_TOKEN_PATTERN,
        JWT_PATTERN,
        PREFIXED_SK_TOKEN_PATTERN,
    )
    # The head is found by itself and the line after it is read from where
    # the head ends, so a head with no wrap after it costs no backtracking:
    # many heads with no line break between them are read once.
    # Every head runs on through the whole joiner alphabet: the head finds
    # candidates, and `_start_across` checks each shape from where its token
    # starts, so a token glued after a prefix whose own alphabet stops short
    # of it (`AIza-` before a JWT's `.`) is still inside the head.
    WRAPPED_TOKEN_HEAD_PATTERN = re.compile(
        r"(?:AIza|ya29\.|github_pat_|xox[baprs]-|eyJ|(?<![\w-])sk-(?:ant|proj|svcacct|admin)-)[A-Za-z0-9_.\-]*"
    )
    WRAPPED_TOKEN_REST_PATTERN = re.compile(r"\r?\n[ \t]*([A-Za-z0-9][A-Za-z0-9_.\-]*)")
    # A JWT's first segment as JWT_PATTERN reads it, up to its first `.` or
    # other character outside the segment's alphabet (`_mask_jwts`).
    JWT_FIRST_SEGMENT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_\-]*")
    # The key name may carry a prefix — `SESSION_KV_API_KEY` and
    # `ANTHROPIC_API_KEY` are the two this repository writes most often, and a
    # bare `\b` before `api_key` matches neither, because `_` is a word
    # character. The trailing `\b` still does the work that matters:
    # `TOKENIZER_PATH` does not match, since `token` is not followed by one.
    # The separator stays on one line: a key that ends its line
    # (`serviceAccountToken:`, `secret:` in every pod spec) opens a nested
    # mapping, and the next line's key is not its value.
    # The value is one of three shapes. A double-quoted value may hold escapes
    # (`"a\"b"`); a single-quoted one runs to its quote. An unquoted value
    # stops at a JSON escape (`\n`, `\"`), so YAML kept inside a JSON string
    # does not lose its line break to the mask, and never starts with `[`, so
    # a list under the key (`"tokens": [`) and an existing marker are left
    # alone. The name's prefix is capped so a long hyphenated run is not
    # rescanned from every word boundary in it. `_redact_kv_pairs` also ends
    # an unquoted value at a credential key glued onto it (`_glued_next_key`,
    # #9277).
    SECRET_KV_PATTERN = re.compile(
        r"(?i)\b([\w.\-]{0,64}?" + CREDENTIAL_NAME_WORDS + r")\b"
        r"([\"']?[ \t]*[:=][ \t]*)"
        r"(?:\"(?P<dq>(?:[^\"\\\r\n]|\\.)*)\"|'(?P<sq>[^'\r\n]*)'"
        r"|(?P<bare>(?:[^\"'\s,}{\[\]\\]|\\(?![nrt\"/]))(?:[^\"'\s,}{\]\\]|\\(?![nrt\"/]))*))"
    )
    # SECRET_KV_PATTERN's lazy prefix is tried at every word boundary, which
    # on text full of boundaries and no credential word costs far more than
    # one scan (#8467). _redact_kv_pairs finds the credential-name words
    # first — via _find_kv_name_starts on ASCII text and
    # SECRET_KV_NAME_START_PATTERN on non-ASCII text (while _glued_next_key
    # uses SECRET_KV_NAME_START_PATTERN directly) — and runs SECRET_KV_PATTERN
    # only near one:
    # - every position a credential-name word starts at, overlapping;
    # - the word, its boundary and the separator after it, as the pattern
    #   reads them, with no value: reading the value here would read it
    #   again from every word inside it, which is quadratic on a long one;
    # - one character of the prefix's alphabet, for the walk back.
    # SECRET_KV_PATTERN read from a key glued straight onto the value before
    # it (#9277): the same grammar without the leading `\b`, which a glued key
    # has no word boundary for. Used only where `_glued_next_key` split a value.
    SECRET_KV_GLUED_PATTERN = re.compile(SECRET_KV_PATTERN.pattern.replace(r"(?i)\b(", "(?i)(", 1))
    SECRET_KV_NAME_START_PATTERN = re.compile(r"(?i)(?=" + CREDENTIAL_NAME_WORDS + r")")
    SECRET_KV_SEPARATOR_PATTERN = re.compile(r"(?i)" + CREDENTIAL_NAME_WORDS + r"\b[\"']?[ \t]*[:=]")
    SECRET_KV_NAME_CHAR_PATTERN = re.compile(r"[\w.\-]")
    SECRET_KV_PREFIX_MAX = 64
    WORD_BOUNDARY_PATTERN = re.compile(r"\b")
    # A container env entry. Its value is a credential when its name is one,
    # but kubectl prints the two on separate lines (YAML) or as sibling fields
    # (JSON), where neither SECRET_KV_PATTERN nor a token shape sees them.
    # Both orders, because only kubectl is guaranteed to print `name` first.
    # A YAML value is captured to the end of its line and unquoted in code: it
    # has to start with a non-space so the split between the separator and the
    # value is fixed, which keeps a long run of spaces from being rescanned.
    CREDENTIAL_NAME_PATTERN = re.compile(r"(?i)^[\w.\-]*?" + CREDENTIAL_NAME_WORDS + r"$")
    ENV_PAIR_YAML_PATTERNS = (
        re.compile(
            r"(?m)^(?P<indent>[ \t]*)-[ \t]+name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)"
            r"[ \t]*\r?\n(?P=indent)[ \t]+value:[ \t]*(?P<value>(?:\S[^\r\n]*)?)(?=\r?$)"
        ),
        re.compile(
            r"(?m)^(?P<indent>[ \t]*)-[ \t]+value:[ \t]*(?P<value>(?:\S[^\r\n]*)?)\r?\n"
            r"(?P=indent)[ \t]+name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)[ \t]*(?=\r?$)"
        ),
    )
    ENV_PAIR_JSON_PATTERNS = (
        re.compile(
            r"\"name\"\s*:\s*\"(?P<name>[\w.\-]+)\"\s*,\s*"
            r"\"value\"\s*:\s*\"(?P<value>(?:[^\"\\]|\\.)*)\""
        ),
        re.compile(
            r"\"value\"\s*:\s*\"(?P<value>(?:[^\"\\]|\\.)*)\"\s*,\s*"
            r"\"name\"\s*:\s*\"(?P<name>[\w.\-]+)\""
        ),
    )
    # An env entry whose value is a YAML block scalar (kubectl prints a
    # multi-line value as `value: |`): the lines indented under `value:` are
    # the value. They are replaced by one marker line, which keeps the block
    # a valid scalar.
    ENV_BLOCK_PATTERN = re.compile(
        r"(?m)^(?P<indent>[ \t]*)-[ \t]+name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)"
        r"[ \t]*\r?\n(?P=indent)(?P<keyindent>[ \t]+)value:[ \t]*[|>][+-]?[0-9]?[+-]?[ \t]*\r?\n"
        r"(?P<body>(?:(?:[ \t]*\r?\n)*(?P=indent)(?P=keyindent)[ \t]+[^\r\n]*(?:\r?\n|$))+)"
    )
    # A credential-named key whose value is a YAML block scalar
    # (`password: |`): the lines indented under it are the value, so they are
    # replaced by one marker line and the indicator stays.
    CREDENTIAL_BLOCK_SCALAR_PATTERN = re.compile(
        r"(?im)^(?P<indent>[ \t]*)(?:-[ \t]+)?[\w.\-]{0,64}?" + CREDENTIAL_NAME_WORDS
        + r"[\"']?[ \t]*:[ \t]*[|>][+-]?[0-9]?[+-]?[ \t]*\r?\n"
        r"(?P<body>(?:(?:[ \t]*\r?\n)*(?P=indent)[ \t]+[^\r\n]*(?:\r?\n|$))+)"
    )
    # A JSON string that itself holds JSON or multi-line text, such as the
    # `kubectl.kubernetes.io/last-applied-configuration` annotation in
    # `kubectl get -o json`, or YAML kept in a ConfigMap. Its contents are
    # escaped, so no pattern above sees them until the string is decoded.
    # A string never starts at an escaped quote: on text cut off inside an
    # escaped string, every `\"` would otherwise start a scan to the end.
    JSON_STRING_PATTERN = re.compile(r"(?<!\\)\"(?:[^\"\\]|\\.)*\"")
    JSON_NESTED_ESCAPES = ('\\"', "\\n")
    # The JSON twin of SECRET_BLOCK_PATTERN, for `kubectl get secret -o json`.
    # It runs only on text that carries a Secret, because `data` is also the
    # envelope of ordinary JSON such as a Prometheus query result; within such
    # text it blanks every `data` object, a ConfigMap's included, as the YAML
    # rule does. A string value may itself hold braces, so the object body is
    # matched string by string rather than up to the first `}`.
    JSON_CREDENTIAL_KIND_PATTERN = re.compile(r"\"kind\"\s*:\s*\"Secret\"")
    JSON_DATA_OBJECT_PATTERN = re.compile(
        r"(\"(?:data|stringData)\"\s*:\s*\{)((?:[^{}\"]|\"(?:[^\"\\]|\\.)*\")*)(\})"
    )
    JSON_STRING_MEMBER_PATTERN = re.compile(r"(\"(?:[^\"\\]|\\.)*\"\s*:\s*)\"(?:[^\"\\]|\\.)*\"")
    # The opener of a Kubernetes Secret payload, and a key/value pair indented
    # under it. Everything in that block is credential material whatever the
    # individual keys are called, which is the one thing neither the key-name
    # heuristic nor a token shape can see. Ported from `_redact_secret_blocks`
    # in audit_report.py; a ConfigMap's `data:` is blanked too, which costs an
    # audit record some readability and is the safe direction to err in.
    SECRET_BLOCK_PATTERN = re.compile(r"^(\s*)(data|stringData)\s*:\s*$")
    INDENTED_PAIR_PATTERN = re.compile(r"^(\s*)([\w.\-/]+)\s*:\s*(\S.*)$")
    # The negative lookahead exempts GCP service-account addresses. They are not
    # personal data, and in this repository the principal is the one thing an
    # operator greps an IAM audit record for — redacting it leaves a record that
    # says which role was granted on which resource but not to whom, which is
    # the over-eager-redactor failure mode that gets redaction switched off.
    #
    # Both edges of the exemption are anchored. On the left, whole labels, so
    # `a@notgserviceaccount.com` is still redacted. On the right, `(?!\.?[\w\-])`
    # rather than `\b`, so a domain that merely *contains* the label sequence —
    # `victim@corp.gserviceaccount.com.attacker.io` — is redacted too, while an
    # address that simply ends a sentence still is not.
    #
    # EMAIL_PATTERN is the complete shape, and `.sub` over it is quadratic on
    # a long run of local-part characters with no `@` after it -- a base64url
    # blob, `a-a-a-…` -- because the unanchored local part is rescanned from
    # every position (an 80 KB run took six seconds). EMAIL_RUN_START_PATTERN
    # is the same shape behind a negative lookbehind, so a match is tried only
    # where such a run starts. A run that fails from its first character fails
    # from every later one, since each reaches the same `@` and the same
    # domain, so the guard changes nothing except at one position `re.sub` of
    # the complete shape would have started from: the end of an address just
    # matched, where a second address glued to the first begins
    # (`alice@example.com-bob@example.org`). `_redact_emails` scans with the
    # guarded pattern and tries EMAIL_PATTERN anchored at each match's end, so
    # the addresses redacted are the same as `EMAIL_PATTERN.sub` would give.
    EMAIL_LOCAL_PART_CLASS = r"[a-zA-Z0-9._%+\-]"
    EMAIL_PATTERN = re.compile(
        EMAIL_LOCAL_PART_CLASS
        + r"+@(?!(?:[a-zA-Z0-9\-]+\.)*gserviceaccount\.com(?!\.?[\w\-]))"
        r"[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
    )
    EMAIL_RUN_START_PATTERN = re.compile(
        r"(?<!" + EMAIL_LOCAL_PART_CLASS + r")" + EMAIL_PATTERN.pattern
    )

    SENSITIVE_KEYS = {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "access_token",
        "client_secret",
        "authorization",
        "auth",
        "private_key",
        "credential",
        "credentials",
    }

    @staticmethod
    def _get_key_words(key: Any) -> Set[str]:
        """Split a mapping key into lowercase words, camelCase included.

        ``clientSecret`` and ``client_secret`` must both match, while
        ``tokenizer`` and ``author`` must not — hence whole-word matching
        against :attr:`SENSITIVE_KEYS` rather than a substring test.
        """
        text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower()
        words = set(re.split(r"[^a-z0-9]+", text))
        words.add(text)
        return {word for word in words if word}

    @staticmethod
    def _has_prefixed_sk_prefix(text: str) -> bool:
        return SK_PREFIX in text and any(prefix in text for prefix in PREFIXED_SK_PREFIXES)

    @staticmethod
    def _has_url_userinfo_markers(text: str) -> bool:
        scheme_at = text.find(URL_SCHEME_LITERAL)
        return (
            scheme_at != -1
            and text.find(AT_SIGN_LITERAL, scheme_at + len(URL_SCHEME_LITERAL)) != -1
        )

    @classmethod
    def _has_data_block_opener(cls, text: str) -> bool:
        for needle in DATA_BLOCK_KEY_LITERALS:
            needle_len = len(needle)
            pos = text.find(needle)
            while pos != -1:
                if pos == 0 or text[pos - 1].isspace():
                    line_start = text.rfind(NEWLINE_LITERAL, 0, pos) + 1
                    line_end = text.find(NEWLINE_LITERAL, pos)
                    line = text[line_start:] if line_end == -1 else text[line_start:line_end]
                    if cls.SECRET_BLOCK_PATTERN.match(line):
                        return True
                    if line_end == -1:
                        break
                    pos = text.find(needle, line_end + 1)
                    continue
                pos = text.find(needle, pos + needle_len)
        return False

    @classmethod
    def _redact_secret_blocks(cls, text: str) -> str:
        """Blank every value indented under a `data:` / `stringData:` key.

        A line scan rather than a YAML parse, because what reaches here is a
        tool result — a fragment as often as a document — and indentation is
        the only structure a fragment reliably carries.
        """
        if not any(marker in text for marker in DATA_BLOCK_OPEN_LITERALS) or not (
            cls._has_data_block_opener(text)
        ):
            return text
        out = []
        block_indent: Optional[int] = None
        # A pair whose value is a block scalar (`tls.key: |`) keeps its
        # indicator; the lines indented under it become one marker line.
        scalar_indent: Optional[int] = None
        scalar_marked = False
        for line in text.split("\n"):
            indent = len(line) - len(line.lstrip())
            if scalar_indent is not None:
                if not line.strip() or indent > scalar_indent:
                    if line.strip() and not scalar_marked:
                        out.append(f"{line[:indent]}{REDACTED_SECRET_MARKER}")
                        scalar_marked = True
                    continue
                scalar_indent = None
            opener = cls.SECRET_BLOCK_PATTERN.match(line)
            if opener:
                block_indent = len(opener.group(1))
                out.append(line)
                continue
            if block_indent is not None:
                pair = cls.INDENTED_PAIR_PATTERN.match(line)
                if pair and len(pair.group(1)) > block_indent:
                    if BLOCK_SCALAR_PATTERN.match(pair.group(3).strip()):
                        out.append(line)
                        scalar_indent = len(pair.group(1))
                        scalar_marked = False
                    else:
                        out.append(f"{pair.group(1)}{pair.group(2)}: [REDACTED_SECRET]")
                    continue
                if line.strip() and indent <= block_indent:
                    block_indent = None
            out.append(line)
        return "\n".join(out)

    @classmethod
    def _mask_credential_block(cls, match: "re.Match[str]") -> str:
        body = match.group("body")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if all(line.startswith(REDACTED_MARKER_PREFIX) for line in lines):
            return match.group(0)
        body_indent = body[: len(body) - len(body.lstrip(" \t"))]
        ending = "\n" if body.endswith("\n") else ""
        head = match.group(0)[: match.start("body") - match.start()]
        return f"{head}{body_indent}{REDACTED_SECRET_MARKER}{ending}"

    @classmethod
    def _redact_json_credential_data(cls, text: str) -> str:
        """Blank every string value in a `data` / `stringData` object of JSON that holds a Secret."""
        if (
            JSON_CREDENTIAL_KIND_LITERAL not in text
            or JSON_KIND_KEY_LITERAL not in text
            or not cls.JSON_CREDENTIAL_KIND_PATTERN.search(text)
        ):
            return text

        def blank(match: "re.Match[str]") -> str:
            body = cls.JSON_STRING_MEMBER_PATTERN.sub(
                lambda member: f'{member.group(1)}"{REDACTED_SECRET_MARKER}"', match.group(2)
            )
            return f"{match.group(1)}{body}{match.group(3)}"

        return cls.JSON_DATA_OBJECT_PATTERN.sub(blank, text)

    @staticmethod
    def _is_credential_value(value: str) -> bool:
        """False for what a credential-named field can hold that is not one.

        A block scalar indicator is one of those: the value is on the lines
        below it, which the block rules mask. So is a value that is only
        redaction markers (ALREADY_MASKED_VALUE_PATTERN); one that only starts
        with a marker is still masked whole.
        """
        return bool(value) and not (
            ALREADY_MASKED_VALUE_PATTERN.fullmatch(value)
            or value.lower() in NON_CREDENTIAL_VALUES
            or ENV_REFERENCE_PATTERN.match(value)
            or BLOCK_SCALAR_PATTERN.match(value)
        )

    @staticmethod
    def _last_key_word(key: Any) -> str:
        words = KEY_WORD_SPLIT_PATTERN.split(CAMEL_CASE_BOUNDARY_PATTERN.sub(r"\1_\2", str(key)).lower())
        return next((word for word in reversed(words) if word), "")

    @classmethod
    def _mask_env_span(cls, match: "re.Match[str]", start: int, end: int) -> str:
        """Mask `[start, end)` of the match -- offsets into the whole text -- if the entry is a credential."""
        value = match.string[start:end]
        if not cls._is_credential_value(value) or not cls.CREDENTIAL_NAME_PATTERN.match(
            match.group("name")
        ):
            return match.group(0)
        whole = match.group(0)
        return (
            f"{whole[:start - match.start()]}{REDACTED_SECRET_MARKER}{whole[end - match.start():]}"
        )

    @classmethod
    def _mask_env_value_yaml(cls, match: "re.Match[str]") -> str:
        raw = match.group("value").rstrip()
        start = match.start("value")
        if len(raw) > 1 and raw[0] in YAML_QUOTES and raw[-1] == raw[0]:
            return cls._mask_env_span(match, start + 1, start + len(raw) - 1)
        return cls._mask_env_span(match, start, start + len(raw))

    @classmethod
    def _mask_env_value_json(cls, match: "re.Match[str]") -> str:
        return cls._mask_env_span(match, match.start("value"), match.end("value"))

    @classmethod
    def _mask_env_block(cls, match: "re.Match[str]") -> str:
        if not cls.CREDENTIAL_NAME_PATTERN.match(match.group("name")):
            return match.group(0)
        body = match.group("body")
        body_indent = body[: len(body) - len(body.lstrip(" \t"))]
        ending = "\n" if body.endswith("\n") else ""
        return f"{match.group(0)[: match.start('body') - match.start()]}{body_indent}{REDACTED_SECRET_MARKER}{ending}"

    @classmethod
    def _redact_env_pairs(cls, text: str) -> str:
        if ENV_NAME_KEY not in text or ENV_VALUE_KEY not in text:
            return text
        if (
            NEWLINE_LITERAL in text
            and HYPHEN_LITERAL in text
            and YAML_ENV_NAME_LITERAL in text
            and YAML_ENV_VALUE_LITERAL in text
        ):
            if any(indicator in text for indicator in BLOCK_SCALAR_INDICATORS):
                text = cls.ENV_BLOCK_PATTERN.sub(cls._mask_env_block, text)
            for pattern in cls.ENV_PAIR_YAML_PATTERNS:
                text = pattern.sub(cls._mask_env_value_yaml, text)
        if JSON_ENV_NAME_LITERAL in text and JSON_ENV_VALUE_LITERAL in text:
            for pattern in cls.ENV_PAIR_JSON_PATTERNS:
                text = pattern.sub(cls._mask_env_value_json, text)
        return text

    @classmethod
    def _redact_nested_json_strings(cls, text: str) -> str:
        """Decode each JSON string that holds escaped JSON or lines, redact it, and re-encode it.

        Re-encoded only when something inside changed, so an untouched string
        keeps its exact escapes. A string that does not decode is left alone.
        """
        if BACKSLASH_LITERAL not in text or DOUBLE_QUOTE_LITERAL not in text:
            return text
        has_url = cls._has_url_userinfo_markers(text)
        if not has_url and not any(escape in text for escape in cls.JSON_NESTED_ESCAPES):
            return text

        def redact_string(match: "re.Match[str]") -> str:
            # A URL password first, on the literal itself, where it is still
            # escaped: decoded, a `\"` in it is a raw quote the URL shape
            # stops at, and the rest of the line would then read as an email
            # address with part of the password left before it.
            literal = match.group(0)
            if has_url and cls._has_url_userinfo_markers(literal):
                literal = cls.URL_PASSWORD_PATTERN.sub(cls._mask_url_password, literal)
            if not any(escape in literal for escape in cls.JSON_NESTED_ESCAPES):
                return literal
            try:
                decoded = json.loads(literal)
            except ValueError:
                return literal
            if not isinstance(decoded, str):
                return literal
            redacted = cls._redact_credentials(decoded)
            if redacted == decoded:
                return literal
            return json.dumps(redacted, ensure_ascii=False)

        return cls.JSON_STRING_PATTERN.sub(redact_string, text)

    @staticmethod
    def _mask_url_password(match: "re.Match[str]") -> str:
        if match.group(2).startswith(REDACTED_MARKER_PREFIX):
            return match.group(0)
        return f"{match.group(1)}{REDACTED_SECRET_MARKER}@"

    @classmethod
    def _mask_kv_value(cls, match: "re.Match[str]") -> str:
        """Mask the value of a credential-named key, unless it is not a credential or already masked."""
        for group, quote in (("dq", '"'), ("sq", "'"), ("bare", "")):
            value = match.group(group)
            if value is not None:
                break
        if not cls._is_credential_value(value):
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{quote}{REDACTED_SECRET_MARKER}{quote}"

    @classmethod
    def redact_text(cls, text: str, rules: Optional[Sequence[RedactionRule]] = None) -> str:
        if not text:
            return text
        text = cls._redact_credentials(text)
        if rules:
            text, _ = cls.apply_rules(text, rules)
        return text

    @classmethod
    def redact_text_counted(
        cls, text: str, rules: Optional[Sequence[RedactionRule]] = None
    ) -> Tuple[str, Dict[str, int]]:
        """:meth:`redact_text`, plus how many substitutions each layer made.

        The built-in layer is counted by the markers it adds rather than by
        instrumenting each pattern, which keeps that chain untouched; a
        credential that already arrived masked is therefore not counted, which
        is the right answer for a log line that says what this call did.
        """
        counts: Dict[str, int] = {}
        if not text:
            return text, counts
        before_credential = sum(text.count(marker) for marker in CREDENTIAL_MARKERS)
        before_email = text.count(EMAIL_MARKER)
        text = cls._redact_credentials(text)
        credential = sum(text.count(marker) for marker in CREDENTIAL_MARKERS) - before_credential
        email = text.count(EMAIL_MARKER) - before_email
        if credential > 0:
            counts[COUNT_NAME_CREDENTIAL] = credential
        if email > 0:
            counts[COUNT_NAME_EMAIL] = email
        if rules:
            text, rule_counts = cls.apply_rules(text, rules)
            counts.update(rule_counts)
        return text, counts

    @classmethod
    def apply_rules(
        cls, text: str, rules: Sequence[RedactionRule]
    ) -> Tuple[str, Dict[str, int]]:
        """Apply configured rules in order; return the text and a count per rule name.

        ``rules`` is a sequence, not a one-shot iterable: :meth:`redact` hands
        the same object to this method once per string it finds, so a
        generator would be spent after the first one and the rest of the
        structure would go out unredacted. ``redact`` materialises what it is
        given for that reason; this method reads ``rules`` once and trusts it.
        """
        counts: Dict[str, int] = {}
        if not text or not rules:
            return text, counts
        # Rules run over the gaps between markers already in the text, never over
        # a marker: a pattern loose enough to match a rule name or a hex run would
        # otherwise nest a marker inside the one a previous pass wrote.
        pieces: List[str] = []
        position = 0
        for marker in MARKER_SPAN_PATTERN.finditer(text):
            pieces.append(cls._apply_rules_to_gap(text[position:marker.start()], rules, counts))
            pieces.append(marker.group(0))
            position = marker.end()
        pieces.append(cls._apply_rules_to_gap(text[position:], rules, counts))
        return "".join(pieces), counts

    @classmethod
    def _apply_rules_to_gap(cls, text: str, rules: Sequence[RedactionRule], counts: Dict[str, int]) -> str:
        if not text:
            return text
        for rule in rules:

            def substitute(match: "re.Match[str]", rule: RedactionRule = rule) -> str:
                matched = match.group(0)
                value: Optional[str] = matched
                if rule.canonical is not None:
                    value = rule.canonical(matched)
                    if value is None:
                        return matched
                counts[rule.name] = counts.get(rule.name, 0) + 1
                if rule.action == RULE_ACTION_PSEUDONYM:
                    return f"[{rule.name}:{cls.hmac_hash(value)[:PSEUDONYM_HEX_LENGTH]}]"
                return rule.mask

            text = rule.pattern.sub(substitute, text)
        return text
        for rule in rules:

            def substitute(match: "re.Match[str]", rule: RedactionRule = rule) -> str:
                matched = match.group(0)
                value: Optional[str] = matched
                if rule.canonical is not None:
                    value = rule.canonical(matched)
                    if value is None:
                        return matched
                counts[rule.name] = counts.get(rule.name, 0) + 1
                if rule.action == RULE_ACTION_PSEUDONYM:
                    return f"[{rule.name}:{cls.hmac_hash(value)[:PSEUDONYM_HEX_LENGTH]}]"
                return rule.mask

            text = rule.pattern.sub(substitute, text)
        return text, counts

    @staticmethod
    def ip_rules(
        action: str = RULE_ACTION_PSEUDONYM, allow_cidrs: Iterable[str] = ()
    ) -> List[RedactionRule]:
        """The built-in IPv4 and IPv6 literal rules, minus the allowlisted networks.

        ``allow_cidrs`` is where an operator keeps the addresses the model must
        still see -- loopback, a well-known service range. A network that does
        not parse raises here, at load time, rather than silently allowing
        nothing.
        """
        if action == IP_RULE_ACTION_OFF:
            return []
        if action not in RULE_ACTIONS:
            raise ValueError(
                f"ip redaction action {action!r} is not one of {sorted(IP_RULE_ACTIONS)}"
            )
        networks = [ipaddress.ip_network(cidr, strict=False) for cidr in allow_cidrs]

        def canonical(candidate: str) -> Optional[str]:
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                return None
            if any(address.version == n.version and address in n for n in networks):
                return None
            return str(address)

        return [
            RedactionRule(IP_RULE_NAME, IPV4_CANDIDATE_PATTERN, action, canonical),
            RedactionRule(IP_RULE_NAME, IPV6_CANDIDATE_PATTERN, action, canonical),
        ]

    @classmethod
    def rules_from_file(cls, path: str) -> List[RedactionRule]:
        """Read the rendered ``redaction.yaml`` and build the rule list; raise ``ValueError`` on any defect.

        The one loader for the gateway's pre-call hook and the agent image's
        on-disk redaction, so the two cannot drift on an edge case: an empty or
        falsy document is the empty mapping (the default IP rules), anything
        else that is not a mapping is refused by name, and a file that cannot
        be read or parsed is refused with the reason.
        """
        import yaml  # every caller runs where PyYAML is installed; not needed by the string paths

        try:
            with open(path, "r", encoding=RULE_FILE_ENCODING) as handle:
                config = yaml.safe_load(handle) or {}
        except OSError as error:
            raise ValueError(f"cannot read {path}: {error}") from error
        except yaml.YAMLError as error:
            raise ValueError(f"{path} is not valid YAML: {error}") from error
        if not isinstance(config, dict):
            raise ValueError(f"{path} must hold a mapping, not {type(config).__name__}")
        try:
            return cls.rules_from_config(config)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error

    @classmethod
    def rules_from_config(cls, config: Optional[Mapping[str, Any]]) -> List[RedactionRule]:
        """Build the rule list from the mapping the chart renders as ``redaction.yaml``.

        Shape::

            ip:
              action: pseudonym        # mask | pseudonym | off
              allowCidrs: [127.0.0.0/8]
            rules:
              - name: cluster-name
                literal: prod-eu-1     # or `pattern: <regex>`
                action: pseudonym

        Raises ``ValueError`` on anything it does not understand. The gateway
        hook constructs its rules at import, so a bad rule stops the pod at
        startup rather than forwarding requests unredacted.
        """
        config = config or {}
        unknown = set(config) - {CONFIG_KEY_IP, CONFIG_KEY_RULES}
        if unknown:
            raise ValueError(f"unknown redaction config keys: {sorted(unknown)}")
        ip_config = config.get(CONFIG_KEY_IP) or {}
        unknown = set(ip_config) - {CONFIG_KEY_IP_ACTION, CONFIG_KEY_IP_ALLOW_CIDRS}
        if unknown:
            raise ValueError(f"unknown redaction ip keys: {sorted(unknown)}")
        rules = cls.ip_rules(
            ip_config.get(CONFIG_KEY_IP_ACTION, RULE_ACTION_PSEUDONYM),
            ip_config.get(CONFIG_KEY_IP_ALLOW_CIDRS) or (),
        )
        for index, entry in enumerate(config.get(CONFIG_KEY_RULES) or []):
            if not isinstance(entry, Mapping):
                raise ValueError(f"redaction rule #{index} is not a mapping")
            unknown = set(entry) - RULE_CONFIG_KEYS
            if unknown:
                raise ValueError(f"redaction rule #{index}: unknown keys {sorted(unknown)}")
            has_pattern = RULE_CONFIG_KEY_PATTERN in entry
            if has_pattern == (RULE_CONFIG_KEY_LITERAL in entry):
                raise ValueError(
                    f"redaction rule #{index}: give exactly one of `pattern` or `literal`"
                )
            # Strings only, and never empty. YAML turns a bare `yes`, a blank
            # value or `1.10` into something else, and `str()` of that would
            # quietly build a rule for a value the operator never wrote; an
            # empty source, or a pattern that matches the empty string, would
            # put a marker between every character of every request.
            source_key = RULE_CONFIG_KEY_PATTERN if has_pattern else RULE_CONFIG_KEY_LITERAL
            source = entry[source_key]
            if not isinstance(source, str) or not source:
                raise ValueError(
                    f"redaction rule #{index}: `{source_key}` must be a non-empty string, "
                    f"got {source!r}"
                )
            try:
                pattern = re.compile(source if has_pattern else re.escape(source))
            except re.error as error:
                raise ValueError(f"redaction rule #{index}: bad pattern: {error}") from error
            if pattern.match(""):
                raise ValueError(
                    f"redaction rule #{index}: `{source_key}` {source!r} matches the empty "
                    f"string, which would mark every position of every request"
                )
            name = entry.get(RULE_CONFIG_KEY_NAME)
            action = entry.get(RULE_CONFIG_KEY_ACTION, RULE_ACTION_MASK)
            for key, value in ((RULE_CONFIG_KEY_NAME, name), (RULE_CONFIG_KEY_ACTION, action)):
                if not isinstance(value, str):
                    raise ValueError(
                        f"redaction rule #{index}: `{key}` must be a string, got {value!r}"
                    )
            rules.append(RedactionRule(name, pattern, action))
        return rules

    @classmethod
    def mask_private_keys(cls, text: str) -> str:
        """`text` with each private key block masked, as `PRIVATE_KEY_PATTERN.sub` masks it, in one pass.

        The pattern's `sub` reads to the end of the text from each BEGIN line
        that no END line follows, so its time is quadratic on a text that
        repeats a key header. Here the END line is looked for once, from the
        first BEGIN line behind the last masked block. With none, no later
        BEGIN line has one either: an END line behind a later BEGIN line is
        also behind this one, and the END pattern does not depend on what a
        BEGIN line held. This function calls no Python function, so a caller
        is one Python frame deeper than with `sub` and no more.
        """
        if PEM_BOUNDARY_LITERAL not in text:
            return text
        pieces: List[str] = []
        done = 0
        while True:
            begin = cls.PRIVATE_KEY_BEGIN_PATTERN.search(text, done)
            if begin is None:
                break
            end = cls.PRIVATE_KEY_END_PATTERN.search(text, begin.end())
            if end is None:
                break
            pieces.append(text[done : begin.start()])
            pieces.append(REDACTED_PRIVATE_KEY_MARKER)
            done = end.end()
        pieces.append(text[done:])
        return "".join(pieces)

    @classmethod
    def _wrapped_rest_ends_its_line(cls, text: str, at: int) -> bool:
        """Whether what follows a wrapped token's rest, from `at`, lets the rest be taken.

        Blanks then the line's end, or closing brackets (WRAPPED_TOKEN_ENDS)
        that blanks and then a `:` or `=` don't follow.
        """
        end = len(text)
        i = at
        while i < end and text[i] in " \t":
            i += 1
        if i == end or text[i] in "\r\n":
            return True
        if text[at] not in cls.WRAPPED_TOKEN_ENDS:
            return False
        i = at
        while i < end and text[i] in cls.WRAPPED_TOKEN_ENDS:
            i += 1
        while i < end and text[i] in " \t":
            i += 1
        return i == end or text[i] not in ":="

    @classmethod
    def _wrapped_token_span(cls, text: str, head: "re.Match[str]") -> Optional[Tuple[int, int]]:
        """Where the wrapped token in `head` starts and ends, or None when it isn't wrapped (see WRAPPED_TOKEN_JOINERS).

        The head and its first rest decide whether it is a token; the lines
        it was wrapped across after that are taken by `_wrapped_chain_end`.
        The token may start after the head does: an earlier prefix glued to it
        by a joiner (`eyJAAAA.` before a JWT, `AIza-` before a Slack token)
        starts the head too, and fails its own shape.
        """
        if head.end() == head.start() or text[head.end() - 1] not in cls.WRAPPED_TOKEN_JOINERS:
            return None
        # Blanks between the joiner and the break are still the line's end,
        # as `_wrapped_chain_end` reads them on every later line (#9003).
        at = head.end()
        while at < len(text) and text[at] in " \t":
            at += 1
        rest = cls.WRAPPED_TOKEN_REST_PATTERN.match(text, at)
        if rest is None or not cls._wrapped_rest_ends_its_line(text, rest.end()):
            return None
        joined = head.group(0) + rest.group(1)
        starts = [
            start
            for start in (cls._start_across(shape, joined, len(head.group(0))) for shape in cls.WRAPPED_TOKEN_SHAPES)
            if start is not None
        ]
        if not starts:
            return None
        return head.start() + min(starts), cls._wrapped_chain_end(text, rest.end())

    @classmethod
    def _wrapped_chain_end(cls, text: str, end: int) -> int:
        """Where a wrapped token whose rest ends at `end` ends, past any further lines it was wrapped across.

        While the run before `end` ends in a joiner and only blanks follow it
        to its line's end, the next line's run is taken too if it is a rest by
        the same rule (WRAPPED_TOKEN_REST_PATTERN, `_wrapped_rest_ends_its_line`).
        No cap: each line taken is consumed, so the work is linear in what is
        taken. A line that is one word ending in a joiner after a wrapped
        token ("pre-", "v1.") is read as more of it, and so is the lone run on
        the line after; a false positive redacts text rather than leaking a
        credential. A value folded at a fixed width usually breaks after a
        letter or digit, so it isn't joined.
        """
        while text[end - 1] in cls.WRAPPED_TOKEN_JOINERS:
            at = end
            while at < len(text) and text[at] in " \t":
                at += 1
            rest = cls.WRAPPED_TOKEN_REST_PATTERN.match(text, at)
            if rest is None or not cls._wrapped_rest_ends_its_line(text, rest.end()):
                break
            end = rest.end()
        return end

    @classmethod
    def _start_across(cls, shape: "re.Pattern[str]", joined: str, split: int) -> Optional[int]:
        """Where the first match of `shape` in `joined` that runs from before `split` to past it starts, or None.

        Matches are taken left to right without overlap, as `sub` takes them,
        so a token whole before `split` is passed over and the search goes on
        after it. A JWT match ends where its mask does
        (`_jwt_end_through_overlap`), so one whose run of overlapping JWTs
        crosses `split` starts the wrapped token. Linear in `joined`: each
        search starts where the last match ended, and JWT_PATTERN is searched
        as `_mask_jwts` searches it.
        """
        position = 0
        while position < split:
            is_jwt = shape is cls.JWT_PATTERN
            match = cls._search_jwt(joined, position) if is_jwt else shape.search(joined, position)
            if match is None or match.start() >= split:
                return None
            end = cls._jwt_end_through_overlap(joined, match) if is_jwt else match.end()
            if end > split:
                return match.start()
            position = max(end, match.start() + 1)
        return None

    @classmethod
    def _search_jwt(cls, text: str, position: int) -> "Optional[re.Match[str]]":
        """JWT_PATTERN's first match in `text` from `position`, in time linear in the text (see `_mask_jwts`)."""
        at = text.find("eyJ", position)
        while at != -1:
            match = cls.JWT_PATTERN.match(text, at)
            if match is not None:
                return match
            at = text.find("eyJ", cls.JWT_FIRST_SEGMENT_PATTERN.match(text, at).end())
        return None

    @classmethod
    def _redact_gcp_oauth_tokens(cls, text: str) -> str:
        """Mask GCP OAuth `ya29.` tokens, skipping the regex when absent."""
        if YA29_PREFIX not in text:
            return text
        # Keep the literal marker at 8-space indent for hack/conformance-mutations.py (C1-gateway-oauth-shape).
        text = cls.GCP_OAUTH_TOKEN_PATTERN.sub("[REDACTED_SECRET]", text)
        return text

    @classmethod
    def _redact_wrapped_tokens(cls, text: str) -> str:
        """`text` with each wrapped token replaced whole by REDACTED_SECRET_MARKER.

        Runs before the single-line token shapes, so none of them takes a
        wrapped token's head and leaves its rest behind. A head that isn't
        wrapped is left, and the search resumes at its end: the run after it
        may start the next token.
        """
        if not (
            any(prefix in text for prefix in WRAPPED_DIRECT_PREFIXES)
            or cls._has_prefixed_sk_prefix(text)
        ):
            return text
        pieces: List[str] = []
        last = position = 0
        while True:
            head = cls.WRAPPED_TOKEN_HEAD_PATTERN.search(text, position)
            if head is None:
                break
            span = cls._wrapped_token_span(text, head)
            if span is None:
                position = max(head.end(), head.start() + 1)
                continue
            start, end = span
            pieces.append(text[last:start])
            pieces.append(REDACTED_SECRET_MARKER)
            last = position = end
        if not pieces:
            return text
        pieces.append(text[last:])
        return "".join(pieces)

    @classmethod
    def _jwt_end_through_overlap(cls, text: str, match: "re.Match[str]") -> int:
        """Where a JWT match's mask ends: past any JWT that starts inside its middle or last part and runs on past it.

        A part's alphabet takes in an `eyJ` and what follows it up to the next
        `.`, so a JWT that starts in the match's middle or last part would
        otherwise end at the match and keep its later parts. Every `eyJ` from
        the end of the match's first part up to the end so far is tried, the
        end moving out as each one reaches past it, so a JWT that starts in a
        joined one's parts goes too. One that starts in the first part reads
        the match's own later parts, so it ends where the match does.
        A start that doesn't reach past the end skips the rest of its first
        segment, as `_search_jwt` does: every `eyJ` in that segment reaches the
        same `.` with a shorter first part. Linear in what it reads.
        """
        end = match.end()
        at = text.find("eyJ", match.start() + match.group(0).find(".") + 1, end)
        while at != -1:
            joined = cls.JWT_PATTERN.match(text, at)
            if joined is not None and joined.end() > end:
                end = joined.end()
            at = text.find("eyJ", cls.JWT_FIRST_SEGMENT_PATTERN.match(text, at).end(), end)
        return end

    @classmethod
    def _mask_jwts(cls, text: str) -> str:
        """`text` with each JWT_PATTERN match masked, as `JWT_PATTERN.sub` masks it, in time linear in the text (#8322).

        `sub` tries every `eyJ` in turn, and each try reads the rest of its
        run before it fails, so a long run of `eyJ-eyJ-...` with no `.` took
        quadratic time. Here a start that fails skips the rest of its first
        segment: every later `eyJ` in that segment reaches the same `.` with a
        shorter first segment and the same segments after it, so it fails
        too. The matches are the ones `sub` makes.
        """
        pieces: List[str] = []
        kept_from = 0
        at = text.find("eyJ")
        while at != -1:
            match = cls.JWT_PATTERN.match(text, at)
            if match is None:
                at = text.find("eyJ", cls.JWT_FIRST_SEGMENT_PATTERN.match(text, at).end())
                continue
            pieces.append(text[kept_from : match.start()])
            pieces.append(REDACTED_SECRET_MARKER)
            kept_from = cls._jwt_end_through_overlap(text, match)
            at = text.find("eyJ", kept_from)
        if not pieces:
            return text
        pieces.append(text[kept_from:])
        return "".join(pieces)

    @classmethod
    def _redact_credentials(cls, text: str) -> str:
        lower: Optional[str] = None
        is_ascii: Optional[bool] = None
        stem_present: Optional[bool] = None

        def ascii_lower() -> Optional[str]:
            nonlocal lower, is_ascii
            if is_ascii is None:
                is_ascii = text.isascii()
            if not is_ascii:
                return None
            if lower is None:
                lower = text.lower()
            return lower

        def has_credential_stem() -> bool:
            nonlocal stem_present
            if stem_present is None:
                folded = ascii_lower()
                stem_present = folded is None or any(
                    stem in folded for stem in CREDENTIAL_NAME_STEMS
                )
            return stem_present

        def update(updated: str) -> None:
            nonlocal text, lower, is_ascii, stem_present
            if updated is not text:
                text = updated
                lower = None
                is_ascii = None
                stem_present = None

        update(cls._redact_nested_json_strings(text))
        update(cls.mask_private_keys(text))
        update(cls._redact_wrapped_tokens(text))
        update(cls._redact_secret_blocks(text))
        update(cls._redact_json_credential_data(text))
        if ENV_NAME_KEY in text and ENV_VALUE_KEY in text and has_credential_stem():
            update(cls._redact_env_pairs(text))
        if (
            COLON_LITERAL in text
            and NEWLINE_LITERAL in text
            and any(indicator in text for indicator in BLOCK_SCALAR_INDICATORS)
            and has_credential_stem()
        ):
            update(cls.CREDENTIAL_BLOCK_SCALAR_PATTERN.sub(cls._mask_credential_block, text))
        if cls._has_url_userinfo_markers(text):
            update(cls.URL_PASSWORD_PATTERN.sub(cls._mask_url_password, text))
        if AIZA_PREFIX in text:
            update(cls.GCP_API_KEY_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        update(cls._redact_glued_kv_pairs(text))
        update(cls._redact_gcp_oauth_tokens(text))
        folded = ascii_lower()
        if folded is None or any(scheme in folded for scheme in BEARER_SCHEME_LITERALS):
            update(cls.BEARER_TOKEN_PATTERN.sub(BEARER_REDACTED_REPLACEMENT, text))
        if any(prefix in text for prefix in GITHUB_CLASSIC_PREFIXES):
            update(cls.GITHUB_TOKEN_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        if GITHUB_PAT_PREFIX in text:
            update(cls.GITHUB_PAT_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        if SLACK_PREFIX in text:
            update(cls.SLACK_TOKEN_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        update(cls._mask_jwts(text))
        if cls._has_prefixed_sk_prefix(text):
            update(cls.PREFIXED_SK_TOKEN_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        if SK_PREFIX in text:
            update(cls.OPENAI_TOKEN_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        if any(prefix in text for prefix in AWS_KEY_ID_PREFIXES):
            update(cls.AWS_ACCESS_KEY_ID_PATTERN.sub(REDACTED_SECRET_MARKER, text))
        if (COLON_LITERAL in text or EQUALS_LITERAL in text) and has_credential_stem():
            update(cls._redact_kv_pairs(text))
        return cls._redact_emails(text)

    @classmethod
    def _has_glued_key(cls, text: str) -> bool:
        """True when a token of ``GLUED_TOKEN_PATTERNS``, or a JWT, runs
        straight into ``=`` or ``:`` (`_glued_token_matches`).

        Linear in the text for each pattern: one pattern's matches don't
        overlap (JWTs are found by `_search_jwt`, linear itself), and each
        sign match reads only the whitespace after one of them. A regex with the sign after the token would rescan the rest of a
        long run from every token start inside it.
        """
        if COLON_LITERAL not in text and EQUALS_LITERAL not in text:
            return False
        return any(
            cls.GLUED_KEY_SIGN_PATTERN.match(text, cls.GLUED_KEY_TAIL_PATTERN.match(text, found.end()).end())
            for found in cls._glued_token_matches(text)
        )

    @classmethod
    def _glued_token_matches(cls, text: str) -> Iterator[Any]:
        """Each match of a token a glued key may end: every pattern of
        ``GLUED_TOKEN_PATTERNS``, then each JWT (#9136).

        A JWT's last part takes a glued key's letters as the open-ended token
        bodies do, so its mask took the key and the value after the sign stayed.
        JWTs are found by `_search_jwt`, not JWT_PATTERN.finditer, so the search
        stays linear in a long run of `eyJ` with no `.`; one pattern's matches
        don't overlap, as `finditer`'s don't.
        """
        for pattern in cls.GLUED_TOKEN_PATTERNS:
            if pattern is cls.PREFIXED_SK_TOKEN_PATTERN:
                if not cls._has_prefixed_sk_prefix(text):
                    continue
            else:
                prefixes = cls.GLUED_PATTERN_PREFIXES.get(pattern)
                if prefixes is not None and not any(prefix in text for prefix in prefixes):
                    continue
            yield from pattern.finditer(text)
        position = 0
        while True:
            found = cls._search_jwt(text, position)
            if found is None:
                return
            # A JWT that starts in this one's middle or last part and runs on
            # past it is masked with it (`_jwt_end_through_overlap`), so a key
            # glued to the end of that run is the one this pass must find.
            end = cls._jwt_end_through_overlap(text, found)
            yield _TokenSpan(found.start(), end)
            position = end

    @classmethod
    def _mask_glued_token_heads(cls, line: str) -> str:
        """Each token of ``GLUED_TOKEN_PATTERNS``, and each JWT, that a
        credential key is glued to, masked up to the key, which stays: ``ya29.<body>token=v``
        becomes ``[REDACTED_SECRET]token=v``. The key/value rule can then find
        the key whatever the token's length; its walk back from the key's name
        stops after SECRET_KV_PREFIX_MAX characters, short of a real token's
        start. Spans from different patterns are taken in order of their
        start; one that starts inside a span already taken extends it, so a
        token starting inside another and running past it (`ghp_<body>`
        followed by `github_pat_<body>`) is masked to its own key too.
        """
        spans = []
        for found in cls._glued_token_matches(line):
            key_end = cls.GLUED_KEY_TAIL_PATTERN.match(line, found.end()).end()
            if not cls.GLUED_KEY_SIGN_PATTERN.match(line, key_end):
                continue
            name = cls.GLUED_KEY_NAME_PATTERN.search(line, found.start(), key_end)
            if name is not None:
                # Masked up to the key's name. Text between the token's end
                # and the name (`ghp_<body>-<more>_token=v`) goes with the
                # mask: left, inside a bearer value it stayed, since
                # BEARER_INTO_GLUED_HEAD_PATTERN takes the value only up to
                # the mask. A gap of only `_` and `-` (`ghp_<body>_token=v`)
                # stays, as before.
                kept_from = name.start()
                if kept_from > found.end() and not line[found.end():kept_from].strip("_-"):
                    kept_from = found.end()
                spans.append((found.start(), kept_from))
        spans.sort()
        out: List[str] = []
        last = 0
        for start, kept_from in spans:
            if start < last:
                last = max(last, kept_from)
                continue
            out.append(line[last:start])
            out.append(REDACTED_SECRET_MARKER)
            last = kept_from
        if not out:
            return line
        out.append(line[last:])
        return "".join(out)

    @classmethod
    def _redact_glued_kv_pairs(cls, text: str) -> str:
        """The key/value rule, ahead of the token masks, on each line where a
        credential key is glued to the end of a token of
        ``GLUED_TOKEN_PATTERNS`` (#8714, #8828) or of a JWT (#9136).

        The token's body takes the key's letters, so masking the token first
        leaves the key/value rule no key, and the value after the sign would
        stay. On that line the token is masked up to the key, which stays, and
        the key/value rule then masks the value. The bearer rule runs on that
        line just before it, as it does before the key/value rule everywhere:
        run first, the key/value rule would take only the scheme word of a
        ``token: Bearer <value>`` on the same line, and the bearer rule would
        then find no scheme. It runs after the head mask, so a glued key after
        a bearer token keeps its key (the bearer value takes `=` but no other
        sign, and would take the key with it); a bearer value the head mask
        cut short is masked with the head instead. Every other line is left to
        the passes in their usual order.
        """
        if not cls._has_glued_key(text):
            return text
        return "".join(
            cls._redact_kv_pairs(
                cls.BEARER_TOKEN_PATTERN.sub(
                    r"\1 [REDACTED_SECRET]",
                    cls.BEARER_INTO_GLUED_HEAD_PATTERN.sub(r"\1 [REDACTED_SECRET]", cls._mask_glued_token_heads(line)),
                )
            )
            if cls._has_glued_key(line)
            else line
            for line in text.splitlines(keepends=True)
        )

    @staticmethod
    def _find_kv_name_starts(lower: str) -> List[int]:
        """Sorted start offsets of every `CREDENTIAL_NAME_WORDS` match in an ASCII lower-case string."""
        starts: List[int] = []
        for stem, prefixes in CREDENTIAL_NAME_STEM_PREFIXES:
            stem_len = len(stem)
            pos = lower.find(stem)
            while pos != -1:
                for prefix in prefixes:
                    prefix_len = len(prefix)
                    if prefix_len == 0:
                        starts.append(pos)
                    elif pos >= prefix_len and lower.startswith(prefix, pos - prefix_len):
                        starts.append(pos - prefix_len)
                pos = lower.find(stem, pos + stem_len)
        starts.sort()
        return starts

    @classmethod
    def _redact_kv_pairs(cls, text: str) -> str:
        """``SECRET_KV_PATTERN.sub(cls._mask_kv_value, text)``, the same result
        in time near one scan of the text (#8467), except where a credential
        key is glued onto an unquoted value (#9277): there the value ends at
        that key (`_glued_next_key`) and the key's pair is read from it
        (SECRET_KV_GLUED_PATTERN).

        A match needs a credential-name word followed by its separator
        (SECRET_KV_SEPARATOR_PATTERN), and starts at the leftmost word boundary
        at most SECRET_KV_PREFIX_MAX name characters before that word. The
        words are visited in order, and SECRET_KV_PATTERN itself is matched at
        that boundary, so the first match found is the leftmost, and the
        groups, and what _mask_kv_value is handed, are its own. A word whose
        separator follows it ends in a character outside the prefix's
        alphabet, so no later word's walk back crosses it. ASCII text locates
        candidate starts with five-stem `str.find` on `text.lower()`; non-ASCII
        text falls back to `SECRET_KV_NAME_START_PATTERN.finditer` so Unicode
        case-folding and offsets stay untouched.
        """
        if COLON_LITERAL not in text and EQUALS_LITERAL not in text:
            return text
        if text.isascii():
            starts: Iterable[int] = cls._find_kv_name_starts(text.lower())
            if not starts:
                return text
        else:
            starts = (found.start() for found in cls.SECRET_KV_NAME_START_PATTERN.finditer(text))
        out: List[str] = []
        last = 0
        glued_at = -1
        for word in starts:
            if word < last or cls.SECRET_KV_SEPARATOR_PATTERN.match(text, word) is None:
                continue
            if word == glued_at:
                # The key a split left glued to the value before it.
                match = cls.SECRET_KV_GLUED_PATTERN.match(text, word)
            else:
                floor, start = max(last, word - cls.SECRET_KV_PREFIX_MAX), word
                while start > floor and cls.SECRET_KV_NAME_CHAR_PATTERN.match(text, start - 1):
                    start -= 1
                while start <= word and not cls.WORD_BOUNDARY_PATTERN.match(text, start):
                    start += 1
                match = cls.SECRET_KV_PATTERN.match(text, start) if start <= word else None
            if match is None:
                continue
            out.append(text[last:match.start()])
            split = cls._glued_next_key(text, match) if match.group("bare") is not None else None
            if split is None:
                out.append(cls._mask_kv_value(match))
                last = match.end()
                continue
            # The bare value runs into the next credential key (#9277): mask
            # it up to that key, and read the key and its value from there.
            value_start = match.start("bare")
            value = text[value_start:split]
            out.append(text[match.start():value_start])
            # Masked whenever the whole value would have been, so a split
            # never leaves in the clear what one mask covered.
            masked = cls._is_credential_value(value) or cls._is_credential_value(match.group("bare"))
            out.append(REDACTED_SECRET_MARKER if masked else value)
            last = glued_at = split
        if not out:
            return text
        out.append(text[last:])
        return "".join(out)

    @classmethod
    def _glued_next_key(cls, text: str, match: "re.Match[str]") -> Optional[int]:
        """Where a credential key glued onto a bare value's end starts, or None (#9277).

        A bare value runs to whitespace, a quote, `,{}]` or a JSON escape, so a
        key glued straight onto it with no separator between them
        (`v1token = v2`) is read as part of the value, and the next pair has
        no key left. The
        value ends at the rightmost credential-name word inside it, after at
        least one value character, that the key separator follows
        (SECRET_KV_SEPARATOR_PATTERN, read past the value's end), and only
        when that key reads as a pair of its own with an unquoted value
        (SECRET_KV_GLUED_PATTERN) that takes in no further credential key.
        Nothing masked as one value is left in the clear: the first part keeps
        its mask, and the second is masked by the key/value rule as any value
        is. The value is read once, and the loop
        resumes forward from the split, so the pass stays linear.
        """
        value_start, value_end = match.start("bare"), match.end("bare")
        split = None
        for found in cls.SECRET_KV_NAME_START_PATTERN.finditer(text, value_start + 1, value_end):
            if cls.SECRET_KV_SEPARATOR_PATTERN.match(text, found.start()) is not None:
                split = found.start()
        if split is None:
            return None
        # Only where the glued key reads as a pair of its own, and its value
        # takes in no further credential key (a quote paired with a later
        # key's opening quote would hide that key's value): otherwise the
        # value is masked whole, as before.
        glued = cls.SECRET_KV_GLUED_PATTERN.match(text, split)
        # Only an unquoted value: a quote opened after a glued key may pair
        # with one the text meant for something else (a later key, a later
        # command-line flag), and the mask between them would hide what the
        # rules after this one read there.
        if glued is None or glued.group("bare") is None:
            return None
        # A glued value the key/value rule leaves (an env reference, `true`,
        # `none`) would stay in the clear after a split, where the whole value
        # was masked: no split then.
        if not cls._is_credential_value(glued.group("bare")):
            return None
        for found in cls.SECRET_KV_NAME_START_PATTERN.finditer(text, glued.start("bare"), glued.end("bare")):
            if cls.SECRET_KV_SEPARATOR_PATTERN.match(text, found.start()) is not None:
                return None
        return split

    @classmethod
    def _redact_emails(cls, text: str) -> str:
        """Replace every address with EMAIL_MARKER in one pass over the text.

        EMAIL_RUN_START_PATTERN's lookbehind keeps the scan linear but forbids
        the one start ``EMAIL_PATTERN.sub`` would take and it would not: the
        end of the address just matched. EMAIL_PATTERN is tried there,
        anchored, before the guarded search resumes.
        """
        at = text.find(AT_SIGN_LITERAL)
        if at == -1 or text.find(DOT_LITERAL, at + 1) == -1:
            return text
        pieces = []
        end = 0
        match = cls.EMAIL_RUN_START_PATTERN.search(text)
        while match:
            pieces.append(text[end : match.start()])
            pieces.append(EMAIL_MARKER)
            end = match.end()
            match = cls.EMAIL_PATTERN.match(text, end) or cls.EMAIL_RUN_START_PATTERN.search(
                text, end
            )
        pieces.append(text[end:])
        return "".join(pieces)

    @classmethod
    def redact(cls, value: Any, rules: Optional[Iterable[RedactionRule]] = None) -> Any:
        """Recursively redact a value, keying off mapping keys where present."""
        return cls._redact_structure(value, cls._materialise(rules), None)

    @classmethod
    def redact_counted(
        cls, value: Any, rules: Optional[Iterable[RedactionRule]] = None
    ) -> Tuple[Any, Dict[str, int]]:
        """:meth:`redact`, plus how many substitutions each layer made.

        A value masked because of its key counts as one `credential` (or
        `email`); strings are counted as :meth:`redact_text_counted` counts
        them.
        """
        counts: Dict[str, int] = {}
        return cls._redact_structure(value, cls._materialise(rules), counts), counts

    @staticmethod
    def _materialise(
        rules: Optional[Iterable[RedactionRule]],
    ) -> Optional[Sequence[RedactionRule]]:
        # Materialised once here, because every string below receives the same
        # object and a generator would be spent after the first.
        if rules is not None and not isinstance(rules, (list, tuple)):
            return tuple(rules)
        return rules

    @classmethod
    def _redact_string(
        cls, text: str, rules: Optional[Sequence[RedactionRule]], counts: Optional[Dict[str, int]]
    ) -> str:
        if counts is None:
            return cls.redact_text(text, rules)
        redacted, made = cls.redact_text_counted(text, rules)
        for name, count in made.items():
            counts[name] = counts.get(name, 0) + count
        return redacted

    @classmethod
    def _mask_field(
        cls,
        item: Any,
        marker: str,
        count_name: str,
        rules: Optional[Sequence[RedactionRule]],
        counts: Optional[Dict[str, int]],
    ) -> Any:
        """A string under a sensitive key becomes the marker; a container is walked."""
        if isinstance(item, bytes):
            text = item.decode("utf-8", errors="replace")
        elif isinstance(item, str):
            text = item
        else:
            return cls._redact_structure(item, rules, counts)
        # Only a value that is one marker, whole, is already masked here: text
        # that merely starts with one can carry a real credential after it.
        already_masked = bool(WHOLE_MARKER_PATTERN.match(text))
        if already_masked or (
            marker == REDACTED_SECRET_MARKER
            and not text.startswith(REDACTED_MARKER_PREFIX)
            and not cls._is_credential_value(text)
        ):
            return item
        if counts is not None:
            counts[count_name] = counts.get(count_name, 0) + 1
        return marker

    @classmethod
    def _redact_structure(
        cls, value: Any, rules: Optional[Sequence[RedactionRule]], counts: Optional[Dict[str, int]]
    ) -> Any:
        if isinstance(value, bytes):
            decoded = value.decode("utf-8", errors="replace")
            return cls._redact_string(decoded, rules, counts).encode("utf-8")
        if isinstance(value, str):
            return cls._redact_string(value, rules, counts)
        if isinstance(value, dict):
            redacted: Dict[Any, Any] = {}
            credential_object = value.get(KIND_KEY) == CREDENTIAL_OBJECT_KIND
            env_name = value.get(ENV_NAME_KEY)
            credential_env = isinstance(env_name, str) and bool(
                cls.CREDENTIAL_NAME_PATTERN.match(env_name)
            )
            for key, item in value.items():
                words = cls._get_key_words(key)
                if credential_object and key in CREDENTIAL_OBJECT_FIELDS and isinstance(item, dict):
                    redacted[key] = {
                        field: cls._mask_field(
                            payload, REDACTED_SECRET_MARKER, COUNT_NAME_CREDENTIAL, rules, counts
                        )
                        for field, payload in item.items()
                    }
                elif (
                    (credential_env and key == ENV_VALUE_KEY)
                    or (
                        words & cls.SENSITIVE_KEYS
                        and cls._last_key_word(key) not in NON_CREDENTIAL_KEY_SUFFIXES
                    )
                    or (isinstance(key, str) and cls.CREDENTIAL_NAME_PATTERN.match(key))
                ):
                    redacted[key] = cls._mask_field(
                        item, REDACTED_SECRET_MARKER, COUNT_NAME_CREDENTIAL, rules, counts
                    )
                elif "email" in words or "mail" in words:
                    redacted[key] = cls._mask_field(
                        item, EMAIL_MARKER, COUNT_NAME_EMAIL, rules, counts
                    )
                else:
                    redacted[key] = cls._redact_structure(item, rules, counts)
            return redacted
        if isinstance(value, list):
            return [cls._redact_structure(item, rules, counts) for item in value]
        if isinstance(value, tuple):
            return tuple(cls._redact_structure(item, rules, counts) for item in value)
        return value

    @staticmethod
    def hmac_hash(value: str, salt: Optional[bytes] = None) -> str:
        """Pseudonymise ``value`` as a hex HMAC-SHA256 digest.

        Never raises: an unconfigured salt yields a per-process one (see
        :func:`_resolve_salt`) rather than taking the caller down.
        """
        if not value:
            return ""
        return hmac.new(
            salt if salt is not None else _resolve_salt(),
            str(value).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @classmethod
    def pseudonymise_identity(cls, value: Any) -> str:
        """Hash ``value`` when it looks like an e-mail address, else pass it through.

        Google Chat reports the user's address as the user id; Slack reports an
        opaque member id, which is already a pseudonym and stays readable.
        """
        text = str(value or "")
        if "@" not in text:
            return text
        return cls.hmac_hash(text)
