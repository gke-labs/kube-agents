"""The rules that read a worker's Hermes transcript back out of its session store.

Two readers walk the same transcript: the session-kv feed
(`session_kv_server.py`, `GET /v1/tasks/{id}` and `GET /v1/sessions/{id}/tasks`)
serves a card's live worker steps to the chat surfaces, and the bench's in-pod
trajectory read (`bench/kube_agents_bench/worker_trajectory.py`) appends the
worker's tool calls to a run record. Each scrubs the text with the install's
`AuditRedactor` and then with a supplement for the shapes the redactor leaves:
block scalars under `data:`/`stringData:`, a `data`/`stringData` object in
JSON text or in a parsed manifest (by shape, whatever the kind: a ConfigMap's
is blanked as a Secret's, and kubectl's key-sorted JSON cut short before its
`kind` is text), URL userinfo,
`NAME: value` and `NAME=value` lines, the CLI credential flags (`-u user:pass`,
`-p pass`, `--password pass`), the bearer-scheme pair, and the secret-read
command detector that withholds a result instead of scrubbing it, and fails
closed: a `kubectl get` is served when its resource is another kind by
name or the command is provably the bare list of secrets, and withheld when
the resource is a secret in any other form or cannot be told; a secret
store's command is served only as one of its named lists. Each reader
used to keep its own copy of the supplement and of the card-to-session mapping
(`task_runs.metadata.worker_session_id`, the dispatcher's prompt), and a fix
landed in one of them: `curl -u admin:hunter2` was masked in the feed and kept
in a bench trajectory. This module is the one copy, as `credential_shapes.py`
is for the credential proxy and the feedback broker. A new shape lands here
and nowhere else.

The module is stdlib only and never loads the redactor itself: every rule
takes it as an argument, so the server passes the one it loaded lazily and
the bench's in-pod script passes the one it loaded by path. The agent image
copies the scripts tree whole, so it ships at
`/opt/defaults/scripts/worker_transcript.py`; the server imports it as a
sibling module and the in-pod script loads it from that path. The one file it
loads is the bench's shell reader (`SHELL_READER` below), which each image
copies beside it.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

# The shell command-line reader of the bench's verifiers. Its one source is
# `bench/kube_agents_bench/shell_words.py`, which is stdlib only. An image
# copies that file beside this one. A repository checkout has it only in the
# bench's package, so that path is the second place to look. The reader is
# loaded by path because this module is itself loaded by path, with its folder
# not on `sys.path`. An image that ships this module without the reader fails
# at import, not at the first command it reads.
SHELL_READER_FILENAME = "shell_words.py"
SHELL_READER_REPOSITORY_PARTS = ("..", "..", "..", "bench", "kube_agents_bench", SHELL_READER_FILENAME)
SHELL_READER_MODULE_NAME = "kube_agents_shell_words"

# The markers the redactor leaves, spelled once so a reader grepping a
# transcript finds one marker whichever rule masked the value.
REDACTED_SECRET_MARKER = "[REDACTED_SECRET]"
REDACTED_PRIVATE_KEY_MARKER = "[REDACTED_PRIVATE_KEY]"
# Every marker the redactor and this module write starts with this; a block
# whose every line already carries one is not masked again.
REDACTED_MARKER_PREFIX = "[REDACTED_"
# A marker as a value token: the `NAME: value` rules read it so that a line
# the redactor already masked the first word of is masked to its end.
REDACTED_MARKER_TOKEN_RE_SRC = r"\[REDACTED_[A-Z_]+\]"
# The step kinds whose text takes a rule of its own: a `tool_call` carries a
# shell command the continuation fold applies to, a `tool_result` the
# inline-object rule.
STEP_KIND_TOOL_CALL = "tool_call"
STEP_KIND_TOOL_RESULT = "tool_result"
# The first character of a string that may be a JSON document.
JSON_STRUCTURE_OPENERS = "{["
# The manifest keys whose mapping is blanked wholesale, and the keys that
# mark a document as a Kubernetes manifest. A `data` mapping is blanked by
# shape under any manifest kind (a ConfigMap's as a Secret's): in a parsed
# document when the object holds a marker, in text when the text does
# (kubectl's JSON is key-sorted, so `apiVersion` precedes a `data` the
# output was cut short inside). A `data` map of base64 strings is blanked
# with or without a marker: a Secret filtered to `{"data": {...}}` by `jq`.
# An API response's `data` (`{"status": "success", "data": {"resultType":
# "vector"}}`) and a JSON log line's are neither, and are kept.
MANIFEST_DATA_KEY = "data"
MANIFEST_STRING_DATA_KEY = "stringData"
MANIFEST_MARKER_KEYS = ("apiVersion", "kind")
JSON_MANIFEST_MARKER_RE = re.compile('"(?:' + "|".join(re.escape(k) for k in MANIFEST_MARKER_KEYS) + r')"\s*:')
JSON_STRING_DATA_KEY_QUOTED = '"' + MANIFEST_STRING_DATA_KEY + '"'
# How far the unquoted value after a credential-named key reaches, by what is
# being read. `shell`: a command's word ends at whitespace (`--set
# db.password=x --namespace prod` keeps its flags) and the marker the redactor
# left is not a scheme that takes the next word. `line`: a text line's value
# is the rest of the line (`DB_PASSWORD:  my secret phrase` leaves no word).
# `token`: prose keeps the first-token mask (`Secret: db-credentials is
# missing the key 'password'` is a diagnosis). `scrub_step_text` picks by
# step kind and argument key: `shell` for the first line of a tool call's
# command (every later line, a heredoc body among them, is `line`), `line`
# for a tool result and for a tool call's file-content arguments
# (`TEXT_ARG_KEYS`), `token` for a reply and for a tool call's other
# arguments (a worker reports through `kanban_complete(result=...)`, which
# is prose).
VALUE_SPAN_SHELL = "shell"
VALUE_SPAN_LINE = "line"
VALUE_SPAN_TOKEN = "token"
TEXT_ARG_KEYS = ("content",)
# A backslash-escaped space continues a shell word (`password=my\ secret\
# phrase` is one value). `scrub_step_text` folds each to a character the
# value rules do not read as whitespace before the redactor runs, so the
# redactor and the supplement see one token, and the supplement unfolds what
# survives.
# Every `\ ` folds, also after an even backslash run, where bash ends the word
# (`a\\ b` is `a\` and `b`): `eval`, `ssh host …`, `watch` and a nested
# `bash -c "…"` read the words again and halve the run, so there the space
# does not split, and a value rule reading one word masks the value either
# way. The CLI flag rules also read a flag right after the mark as a new
# word, in a second pass after every other supplement rule (the
# `*_AT_FOLD_RE` rules), which covers the plain reading; the values they would
# mask are also read before the redactor runs (`at_fold_flag_secrets`), since
# its key-value rule can take the flag word first. A last pass, not a
# wider first one: a match that started at the mark could take the text a
# real flag's match needs (`my\ -prod.cnf -p S`), or a command word a later
# rule reads. Masking a value too many is harmless, and
# missing one is not.
SHELL_ESCAPED_SPACE = "\\ "
SHELL_ESCAPED_SPACE_FOLD = "\ue000"
# A served value ends a word: the next character is whitespace, a quote, a
# shell operator, a closing parenthesis or the end. A value that ends with
# its own closing quote has ended there (`mask_served_values`).
SERVED_VALUE_END_RE = re.compile(r"[\s\"';|&)]|\Z")
# A spelling can be found again inside its own last place (`-ua:S-ua:S` in a
# run of `-ua:S`), and each such place costs a new search of about the
# spelling's length. `mask_served_values` follows such places for this many
# spelling characters per character of the text, and for the fixed count
# below in a short text; past that it looks for the spelling only after the
# end of its last place.
SERVED_OVERLAP_SEARCH_CHARS_PER_TEXT_CHAR = 4
SERVED_OVERLAP_SEARCH_MIN_CHARS = 65536
# The length of a short credential flag word (`-p`, `-a`).
SHORT_P_FLAG_WORD_LEN = 2
# Where the redactor's bare key-value value ends (the `bare` branch of
# `SECRET_KV_PATTERN` in `agents/chat/defaults/plugins/common/redactor.py`):
# whitespace, a quote, one of `,{}]`, or a backslash escape. A value that
# took a flag word runs on through `=` and `user:` up to the first of these,
# and its marker stands in front of what follows (`at_fold_flag_secrets`).
# The redactor's key/value rule also ends an unquoted value at a credential
# key glued onto it when that key's own value is unquoted (#9277), and then
# masks that value itself.
REDACTOR_BARE_VALUE_END_RE = re.compile(r"[\s\"',{}\]]|\\[nrt\"/]")
# The longest text one end of that rule spans, a backslash escape.
REDACTOR_BARE_VALUE_END_MAX_LEN = 2
# Closing punctuation: the ends above, a closing parenthesis and `;`. The
# spelling after the redactor's marker is kept only for a value with some
# other character in it: a value made of closing punctuation alone (`",`,
# `}`, `")`, `\n'`) would match what follows other markers in the command.
VALUE_CLOSING_PUNCTUATION_RE = re.compile(r"[\s\"',{}\]);]|\\[nrt\"/]")
# Words a flag rule may read as a value that are shell operators, not
# values; the after-pipeline mask leaves them alone.
SHELL_OPERATOR_WORDS = frozenset({"&&", "||", "&", "|", ";"})
# The most values one step's command keeps for the after-pipeline mask: past
# it, a command full of escaped flags would cost time quadratic in its length,
# and a value left out is served as it was before #5535.
MAX_AT_FOLD_FLAG_VALUES = 32
# A line that opens a JSON document; the manifest marker that licenses the
# text-form `data` rule is looked for from the nearest such line before the
# object, so a `"kind":` on an earlier log line says nothing about a later one.
JSON_DOCUMENT_OPENER_LINE_RE = re.compile(r"(?m)^[ \t]*\{")
ENV_NAME_KEY = "name"
ENV_VALUE_KEY = "value"
# The redactor's own list of key suffixes that name no credential (`name`,
# `path`, ...), read from the module it was loaded from under this attribute;
# a redactor that predates the list falls back to the same words.
REDACTOR_NON_CREDENTIAL_SUFFIXES_ATTR = "NON_CREDENTIAL_KEY_SUFFIXES"
NON_CREDENTIAL_KEY_SUFFIXES_FALLBACK = frozenset({"name", "names", "path", "file", "mode", "ref", "type", "kind"})
# A flat base64 map (a Secret's `data` with the envelope cut off) is masked
# when one value is at least this long or sits under a credential-named key.
FLAT_BASE64_LONG_VALUE_MIN_CHARS = 16
BASE64_SECRET_VALUE_MIN_CHARS = 4
BASE64_QUANTUM_CHARS = 4
BASE64_PADDING_CHAR = "="
BASE64_DECODED_TEXT_WHITESPACE = "\n\r\t"
BASE64_DECODED_TEXT_ENCODING = "utf-8"
# The separator a `NAME=value` token is rescanned on, the blank the masking
# fold joins an even backslash run's lines with, and the whitespace an indent
# or a line's tail is made of.
EQUALS_SEPARATOR = "="
SHELL_MASK_JOIN = " "
INDENT_CHAR = " "
INLINE_WHITESPACE = " \t"
LINE_BREAK = "\n"
LINE_TAIL_WHITESPACE = " \t\r"
# The one text line the rest-of-line mask keeps whole: kubectl's `describe
# pod` env row names where a value comes from and holds none of it, `<set to
# the key 'password' in secret 'db'>  Optional: false` (a ConfigMap-backed one
# reads `of config map`). The redactor runs first and has masked `<set` by
# then, so the marker is accepted in its place; the row is kept as it stands,
# in every rule that would read it.
KUBECTL_ENV_SOURCE_REF_RE = re.compile(
    r"(?:<set|" + REDACTED_MARKER_TOKEN_RE_SRC + r") to the key '[^'\r\n]*' (?:in|of) (?:secret|config ?map) '[^'\r\n]*'>"
    r"(?:[ \t]+Optional:[ \t]+(?:true|false))?[ \t]*(?=\r?$|\n)",
    re.MULTILINE,
)
# A CLI value that starts with this is the next flag, not a credential.
CLI_FLAG_LEAD_CHAR = "-"
CLI_FLAG_WORD_SEPARATOR = "_"
CLI_FLAG_NORMALISED_SEPARATOR = "-"
# The user prompt the kanban dispatcher starts a worker session with
# (`hermes -p <profile> chat -q "work kanban task <id>"`). Both readers map a
# card to its worker session through it when `task_runs.metadata` does not
# record `worker_session_id`.
WORKER_PROMPT_PREFIX = "work kanban task "
# The id ends where the prompt's does: a card whose id merely starts with
# another's is not that card.
WORKER_PROMPT_TASK_ID_RE = r"([\w-]+)"
WORKER_PROMPT_TASK_ID_BOUNDARY_RE = r"(?![\w-])"
WORKER_PROMPT_TASK_RE = re.compile(re.escape(WORKER_PROMPT_PREFIX) + WORKER_PROMPT_TASK_ID_RE + WORKER_PROMPT_TASK_ID_BOUNDARY_RE)
# Where a profile's Hermes session store sits under the data root: the
# default profile's in the root itself, every other profile's under
# `profiles/<name>/`.
DEFAULT_PROFILE = "default"
PROFILES_DIR = "profiles"
HERMES_STATE_DB_FILENAME = "state.db"
# The `task_runs` columns the stamped-session walk reads, and the metadata
# key Hermes writes when the worker ran with `HERMES_SESSION_ID` set.
TASK_RUN_METADATA_FIELD = "metadata"
TASK_RUN_PROFILE_FIELD = "profile"
WORKER_SESSION_ID_METADATA_KEY = "worker_session_id"
# The block rules below run only on text that can hold a `data:` block;
# `stringData` carries its only "data" capitalised.
SECRET_BLOCK_FAST_PATH_WORDS = ("data", "Data")
JSON_OBJECT_OPEN = "{"
JSON_OBJECT_CLOSE = "}"
YAML_SECRET_BLOCK_RE = re.compile(r"^(\s*)(data|stringData)\s*:\s*$")
YAML_PAIR_RE = re.compile(r"^(\s*)([^\s:]+)\s*:\s*(.*)$")
JSON_SECRET_BLOCK_RE = re.compile(r'("(?:data|stringData)"\s*:\s*\{)([^{}]*)(\}|\Z)')
# A `"key": "value"` pair (groups 1 to 3; a value the block body cuts short
# ends at the body's end), or a string that opens no pair, up to its closing
# quote or to where it stops when it does not close (no group). Without the
# second branch such a string was read again from each escaped quote in it,
# which costs quadratic time; each of those reads ends where the first one
# ended and meets the same text after it, so none of them finds a pair. A
# match with no group 1 is left as it is, and the next read starts at the
# closing quote, as before.
JSON_PAIR_RE = re.compile(r'("(?:[^"\\]|\\.)*"\s*:\s*")((?:[^"\\]|\\.)*)("|\Z)|"(?:[^"\\]|\\.)*')
# URL userinfo: the user and the password in `credential_shapes`' grammar
# (`URL_USER_GRAMMAR`, `URL_PASSWORD_GRAMMAR`; a test pins the copies equal),
# so a password holding a JSON escape (`\u0026`, `\\`, `\"`) is masked whole.
# This file ships alone in the replay proxy's image, so it can't import them.
URL_USERINFO_RE = re.compile(
    r"(://(?:[^\s:/?#@\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\\/]))*:)"
    r"(?:[^\s/?#\[\]\"'<>{}\\|^`,;]|\\(?:u[0-9a-fA-F]{4}|[\"\\/]))+(?=@)"
)
UNTERMINATED_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----[ \t]*\r?\n[A-Za-z0-9+/=\s]*\Z",
    re.IGNORECASE,
)
CLI_LONG_FLAG_RE = re.compile(
    r"(?P<prefix>(?:^|\s)--)(?P<flag>[A-Za-z0-9][A-Za-z0-9_-]*)(?P<sep>[ \t=]+)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|\S+)"
)
CLI_EXTRA_SECRET_FLAGS = frozenset(
    {
        "docker-password",
        "admin-password",
        "auth-token",
        "authtoken",
        "bearer-token",
        "passphrase",
    }
)
CLI_NON_SECRET_FLAGS = frozenset({"with-token"})
CLI_USERPASS_FLAG_RE = re.compile(
    r"\b(?:curl|wget|mysql|mysqldump|mariadb|mysqladmin|(?:docker|helm(?:\s+registry)?)\s+login)\b[^\r\n;|&]*"
)
# The user part does not start with `=`, but for the user `=` itself
# (`-u=:pass`): the separator before it takes every `=`, and a user that
# could start at each of them would read the rest of a run of `=` again from
# each one, which costs quadratic time.
CLI_USERPASS_ARG_RE = re.compile(
    r"(?P<prefix>\s(?:-u|--user)[ \t=]*)"
    r"(?:(?P<quote>[\"'])(?P<quser>[^:\s\"']+:)(?P<qval>(?:(?!(?P=quote))[^\r\n])+)(?P=quote)"
    r"|(?P<user>(?:=|[^:\s\"'=][^:\s\"']*):)(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s\"']+))"
)
CLI_SHORT_P_RE = re.compile(
    r"(?P<prefix>\b(?:mysql|mysqldump|mariadb|mysqladmin|sshpass|mongosh|mongo|redis-cli|az\s+login|(?:docker|helm(?:\s+registry)?)\s+login)\b"
    r"[^\r\n;|&]{0,512}?\s-(?:p|a)[ \t=]*)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s\"']+)"
)
# The three rules above, for a flag that starts right after the escaped-space
# mark, run as a second pass (see `SHELL_ESCAPED_SPACE`). The user part of
# `user:pass` stops at the mark, so a run of `\ -u` costs linear time.
CLI_LONG_FLAG_AT_FOLD_RE = re.compile(
    r"(?P<prefix>" + SHELL_ESCAPED_SPACE_FOLD + r"--)(?P<flag>[A-Za-z0-9][A-Za-z0-9_-]*)(?P<sep>[ \t=]+)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|\S+)"
)
CLI_USERPASS_ARG_AT_FOLD_RE = re.compile(
    r"(?P<prefix>" + SHELL_ESCAPED_SPACE_FOLD + r"(?:-u|--user)[ \t=]*)"
    r"(?:(?P<quote>[\"'])(?P<quser>[^:\s\"'" + SHELL_ESCAPED_SPACE_FOLD + r"]+:)(?P<qval>(?:(?!(?P=quote))[^\r\n])+)(?P=quote)"
    r"|(?P<user>(?:=|[^:\s\"'=" + SHELL_ESCAPED_SPACE_FOLD + r"][^:\s\"'" + SHELL_ESCAPED_SPACE_FOLD + r"]*):)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s\"']+))"
)
CLI_SHORT_P_AT_FOLD_RE = re.compile(
    r"(?P<prefix>\b(?:mysql|mysqldump|mariadb|mysqladmin|sshpass|mongosh|mongo|redis-cli|az\s+login|(?:docker|helm(?:\s+registry)?)\s+login)\b"
    r"[^\r\n;|&]{0,512}?" + SHELL_ESCAPED_SPACE_FOLD + r"-(?:p|a)[ \t=]*)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s\"']+)"
)
# The two rules above end a command's segment at `;`, `|` or `&`, but a
# shell operator inside a quoted argument (`?query=x&type=dash-db`,
# `-e "select 1 | 2"`) is data. `sub_shell_segments` therefore finds the
# segment on a copy of the text whose quoted interiors are blanked to spaces
# (same length, so every offset holds) and reads the flag and its value out
# of the original at that span. A quote that does not close on its own line
# is left as written, which is how a shell would reject it.
SHELL_SINGLE_QUOTE = "'"
SHELL_QUOTE_CHARS = (SHELL_SINGLE_QUOTE, '"')
SHELL_QUOTE_BLANK_CHAR = " "
SHELL_SINGLE_QUOTED_SPAN_RE = re.compile(r"'[^'\r\n]*'")
# A quoted span, or a double quote that does not close on its line with the
# rest of that line (group `open`). No later double quote on that line can
# close either: each one is the second character of an escape pair in the
# walk from the first. Taking the rest of the line once keeps the scan
# linear; tried again from each later quote, it costs quadratic time. The
# single-quoted spans in that rest are still blanked (`blank_quoted_spans`).
# So a match is not always a span to blank: read the group.
SHELL_OPEN_QUOTE_GROUP = "open"
SHELL_QUOTED_SPAN_RE = re.compile(
    r"'[^'\r\n]*'|\"(?:[^\"\\\r\n]|\\[^\r\n])*\"|(?P<" + SHELL_OPEN_QUOTE_GROUP + r">\"[^\r\n]*)"
)
# A scheme-led value (`Bearer <token>`) after any credential-named key, with
# `:` or `=` as the separator: the redactor's own bearer rule needs twelve
# token characters from its alphabet, so a short or `~`-bearing token after
# `auth:`, `token:` or `AUTH_HEADER=` would otherwise outlive the marker.
# The redactor runs first and, for a key its own key rule knows (`token:`),
# masks the scheme word as the value; the marker it leaves there counts as
# the scheme so the token after it is still taken. A shell operator is not a
# token: `GH_TOKEN=[REDACTED_SECRET] && gh auth status` keeps its tail.
# The key is read only from the first word character of its run of key
# characters (once, or twice when a quote stands in front of the run): a key
# always ends where its run ends, so a later start in the same run meets the
# same text after it. Read again from each word start of a run (`-u-u-u`,
# `a.b.c`), a long run costs quadratic time. The match now starts at the
# run's start: the dots and hyphens in front of the first word character,
# and a quote in front of them, are part of the prefix, which the rule
# writes back unchanged. The key, the scheme and the value are the same.
AUTH_SCHEME_HEADER_RE = re.compile(
    r"(?i)(?P<prefix>[\"']?(?<![\w.\-])[.\-]*\b(?P<key>[\w.\-]+)[\"']?[ \t]*[:=][ \t]*"
    r"(?P<scheme>bearer|basic|token|apikey|api-key|digest|negotiate|aws4-hmac-sha256|mutual|"
    + re.escape(REDACTED_SECRET_MARKER)
    + r")[ \t]+)"
    r"(?P<val>[^\s\"',}{\[\]\\&|;]+)"
)
TEXT_COLON_KV_RE = re.compile(
    r"(?m)^(?P<prefix>[ \t]*(?:-[ \t]+)?[\"']?)(?P<key>[\w.\-]+)(?P<sep>[\"']?[ \t]*:[ \t]*)"
    r"(?P<val>" + REDACTED_MARKER_TOKEN_RE_SRC + r"|\"(?:[^\"\\\r\n]|\\.)*(?:\"|\Z)|'[^'\r\n]*(?:'|\Z)|[^\s\"',}{\[\]]+)"
)
QUOTED_COLON_KV_RE = re.compile(
    r"(?P<prefix>[\"'])(?P<key>[\w.\-]+)(?P<sep>(?P=prefix)[ \t]*:[ \t]*)"
    r"(?P<val>\"(?:[^\"\\\r\n]|\\.)*(?:\"|\Z)|'[^'\r\n]*(?:'|\Z)|[^\s\"',}{\[\]]+)"
)
TEXT_EQUALS_KV_RE = re.compile(
    r"(?<![\w.\-/\"])(?P<prefix>)(?P<key>[\w.\-]+)(?P<sep>[ \t]*=[ \t]*)"
    r"(?P<val>" + REDACTED_MARKER_TOKEN_RE_SRC + r"|\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s\"',}{\[\]]+)"
)
SUPPLEMENT_BLOCK_SCALAR_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)(?:-[ \t]+)?[\"']?(?P<key>[\w.\-]+)[\"']?[ \t]*:[ \t]*[|>][+-]?[0-9]?[+-]?[ \t]*\r?\n"
    r"(?P<body>(?:(?:[ \t]*\r?\n)*(?P=indent)[ \t]+[^\r\n]*(?:\r?\n|$))+)"
)
SUPPLEMENT_ENV_BLOCK_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)(?:-[ \t]+)?name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)"
    r"[ \t]*\r?\n(?P=indent)(?P<keyindent>[ \t]*)value:[ \t]*[|>][+-]?[0-9]?[+-]?[ \t]*\r?\n"
    r"(?P<body>(?:(?:[ \t]*\r?\n)*(?P=indent)(?P=keyindent)[ \t]+[^\r\n]*(?:\r?\n|$))+)"
)
SUPPLEMENT_ENV_YAML_PATTERNS = (
    re.compile(
        r"(?m)^(?P<indent>[ \t]*)(?:-[ \t]+)?name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)"
        r"[ \t]*\r?\n(?P=indent)[ \t]*value:[ \t]*(?P<value>(?:\S[^\r\n]*)?)(?=\r?$)"
    ),
    re.compile(
        r"(?m)^(?P<indent>[ \t]*)(?:-[ \t]+)?value:[ \t]*(?P<value>(?:\S[^\r\n]*)?)\r?\n"
        r"(?P=indent)[ \t]*name:[ \t]*(?P<nq>[\"']?)(?P<name>[\w.\-]+)(?P=nq)[ \t]*(?=\r?$)"
    ),
)
KEY_DATA_WORDS = ({"key", "data"}, {"certificate", "data"})
# A key that is a file name (`tls.crt`, `cert.pem`) opens ordinary diagnostic
# lines: `kubectl describe secret` rows (`tls.crt:  1679 bytes`), `openssl
# verify` (`cert.pem: OK`), `file` (`cert.pem: PEM certificate`), `grep -n`
# (`cert.pem:1:-----BEGIN`, `cert.pem:28:-----END`). The value there is a
# byte count followed by the word `bytes`, a line number with at most a PEM
# marker after it, or one of the words those tools print, never key
# material, so the name alone does not mask it. A `grep -n` body line
# (`tls.key:2:MIIEvQ...`), a bare number (`api.key: 1234567890123456`) and a
# describe row of a non-file key (`token:  1234 bytes`) stay masked: the
# first two can be a credential, the third is over-masking that is safe.
FILE_NAME_KEY_SUFFIXES = (".key", ".pem", ".crt", ".p12", ".pfx")
FILE_KEY_LINE_NUMBER_RE = re.compile(r"^\d+:(?:-----[A-Za-z]*)?$")
FILE_KEY_BYTE_COUNT_RE = re.compile(r"^\d+$")
FILE_KEY_BYTES_WORD_RE = re.compile(r"^[ \t]+bytes\b")
FILE_KEY_BENIGN_WORDS = frozenset(
    {"ok", "pem", "openssh", "data", "ascii", "certificate", "verification", "error", "cannot", "unable", "bytes"}
)
SENSITIVE_KEY_SUFFIXES = (
    *FILE_NAME_KEY_SUFFIXES,
    ".dockercfg",
    ".dockerconfigjson",
    "privatekey",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
)
BASE64_SECRET_VALUE_RE = re.compile(r"^[A-Za-z0-9+/]{4,}={0,2}$")
INLINE_JSON_OBJECT_RE = re.compile(r"\{[^{}]+\}")
# A shell removes a backslash-newline before it parses, joining the two lines
# with nothing between them, so the detector removes it first; every rule below
# is segment-bounded and would otherwise see two commands. Only an odd run of
# backslashes ends in a continuation: in an even run each pair is one literal
# backslash, and the newline still ends the command. A backslash before a CR
# escapes the CR, and the LF after it still ends the command, so CRLF is no
# continuation either. The masking path (`fold_shell_command`) also joins an
# even run, or a run before CRLF, as this file did before it counted
# backslashes: the last backslash, the break and the indentation become a
# space. Bash ends the command there, but a nested `bash -c "…"` halves the
# run inside double quotes and continues the line, so the credential rules
# read it joined: masking a value too many is harmless, and missing one is not.
# Both folds are one pass over the command (`_fold_line_breaks`).
SHELL_CRLF = "\r\n"
SHELL_INDENT_CHARS = " \t"
# The tool-call argument keys that carry a shell command, in the order
# `is_secret_read_tool_call` and `scrub_step_text` read them.
COMMAND_ARG_KEYS = ("command", "cmd")
# The secret-read detector decides whether a `tool_result` is served or
# withheld. It fails closed where the spelling space is open. A command is
# cut into its simple commands first (`split_shell_commands`), and each is
# read on its own: the bare list piped anywhere is still the bare list, and
# the command that consumes it (`xargs kubectl get -o yaml`) is read as its
# own command. A `kubectl` command is read by its tokens
# (`kubectl_command_reads_a_secret`): the resource is the first positional
# after the verb; when it is a secret, the whole command must be provably
# the bare list (`is_kubectl_bare_secret_list`: names, types and ages,
# nothing shaped, substituted or expanded); when the resource cannot be
# told (none on the line, so it comes from stdin or a file; a variable; a
# second `kubectl` or a substitution on the same command; a flag the reader
# does not know before it; a quoting error) the result is withheld as if it
# were one; when it is another kind by name, the command is not a secret
# read. A command that names a secret store's family is withheld unless its
# subcommand is one of the store's named lists (`SECRET_STORE_FAMILIES`).
# Output flags, formatters and pipes are not enumerated: a form the rules do
# not name is withheld, where a list of unsafe spellings served it until
# someone added the spelling. The file reads under a credential path stay a
# list (`SECRET_READ_COMMAND_RE`): the paths that hold a credential are not
# enumerable, so that rule names the well-known mounts and the directory
# names that announce one.
# A credential read from the metadata server is a list too
# (`METADATA_CREDENTIAL_PATH_RE`, and `METADATA_CREDENTIAL_PATH_VARIABLE_RE`
# for a last path part that is one shell variable): it reads the whole text
# of the command, not each simple command.
#
# The shell's escape and the separators `split_shell_commands` reads; the
# quotes are `SHELL_QUOTE_CHARS` above.
SHELL_ESCAPE = "\\"
SHELL_DOUBLE_QUOTE = '"'
SHELL_TWO_CHAR_SEPARATORS = ("&&", "||")
SHELL_ONE_CHAR_SEPARATORS = ";|\n\r"
SHELL_BACKGROUND = "&"
SHELL_REDIRECT_CHARS = "<>"
KUBECTL_BINARY = "kubectl"
# The binary as a word: at the start of a token or after a path separator,
# whitespace, a quote, `=`, `{`, `$`, `$(` or a backtick, and followed by
# whitespace, a closing quote, brace, parenthesis or backtick, or the end,
# in any case (a variable is often `$KUBECTL` or `${KUBECTL}`). A name or
# label that merely contains the letters (`kubectl-proxy`,
# `app=kubectl-runner`) is not it.
KUBECTL_WORD_RE = re.compile(r"(?i)(?:^|[\s/`(${='\"])kubectl(?=[\s'\"})`]|$)")
# A shell assignment token (`KUBECTL=/usr/bin/kubectl`, `k=kubectl`), one
# word with no whitespace, ahead of the binary: the word in its value names
# a binary a later `$KUBECTL` runs, which cannot be read, so a command that
# makes one is withheld. The same shape after the binary (`-l app=kubectl`)
# is an argument; a quoted script that starts with an assignment
# (`'KUBECONFIG=/tmp/k kubectl get pods'`) holds whitespace and is read as
# a line of its own.
SHELL_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")
# The words that may stand ahead of the binary on a command that lists
# secrets: a shell keyword, a wrapper that runs the command as given, a flag
# or a number for such a wrapper (`nice -n 10`, `timeout 30`), and an
# assignment (`SHELL_ASSIGNMENT_RE`). Any other word (`xargs`, its `-I`
# placeholder, `echo`) may supply arguments the line does not show, so a
# `kubectl get` after one is withheld.
HARMLESS_COMMAND_PREFIX_WORDS = frozenset(
    ("do", "then", "else", "elif", "if", "while", "until", "!", "{", "(", "sudo", "time", "nohup", "command", "exec", "nice", "timeout", "env")
)
# A quoted script (`sh -c '...'`, one token that holds whitespace) is read
# as a shell line of its own, to this depth of nesting.
MAX_NESTED_COMMAND_DEPTH = 4
KUBECTL_GET_VERB = "get"
# The kubectl verbs besides `get` that print a secret's values (`view-secret`
# is the krew plugin that decodes them); a command with one is withheld.
KUBECTL_SECRET_PRINTING_VERBS = frozenset(("view-secret",))
PATH_SEPARATOR = "/"
# A flag token starts with `CLI_FLAG_LEAD_CHAR` and carries an inline value
# after `EQUALS_SEPARATOR`; `--` ends the flags.
END_OF_FLAGS = "--"
# A short flag is the prefix and one letter; a longer token that starts with
# a short value flag carries the value attached (`-nprod`, `-ojson`).
SHORT_FLAG_LENGTH = 2
# The kubectl flags the resource reader knows. A value flag consumes the next
# token when it carries no inline value; a boolean flag consumes nothing; a
# flag the reader does not know, with no inline value, may take the next
# token, so the resource cannot be told. The file flags read the objects
# from a file, stdin or a raw API path, so the resource is not on the line.
KUBECTL_VALUE_FLAGS = frozenset(
    (
        "-n", "--namespace", "-l", "--selector", "--field-selector", "-o", "--output", "--template",
        "--sort-by", "-L", "--label-columns", "--chunk-size", "--context", "--kubeconfig", "--cluster",
        "--user", "--token", "-s", "--server", "--as", "--as-group", "--request-timeout",
        "--certificate-authority", "--client-certificate", "--client-key", "--tls-server-name",
        "-v", "--v", "--field-manager", "--subresource", "--cache-dir", "--profile", "--profile-output",
        "--proxy-url",
    )
)
KUBECTL_FILE_FLAGS = frozenset(("-f", "--filename", "-k", "--kustomize", "--raw"))
KUBECTL_BOOLEAN_FLAGS = frozenset(
    (
        "-A", "--all-namespaces", "--show-labels", "--no-headers", "--ignore-not-found", "--show-kind",
        "--show-managed-fields", "-w", "--watch", "--watch-only", "--output-watch-events",
        "--insecure-skip-tls-verify", "-R", "--recursive", "--allow-missing-template-keys",
        "--warnings-as-errors", "--match-server-version", "--disable-compression",
    )
)
KUBECTL_SHORT_VALUE_FLAGS = frozenset(
    flag for flag in KUBECTL_VALUE_FLAGS | KUBECTL_FILE_FLAGS if len(flag) == SHORT_FLAG_LENGTH
)
# The bare-list grammar admits these flags and no others: the list's own
# flags and the connection flags, which choose the cluster and the rows and
# never the columns, and never an output flag in any spelling. Verbosity
# (`-v`, `--v`) is not among them: at 8 and above client-go logs every
# response body, and a secrets listing's body carries the values.
KUBECTL_LIST_VALUE_FLAGS = frozenset(
    (
        "-n", "--namespace", "-l", "--selector", "--field-selector", "--sort-by", "-L", "--label-columns",
        "--chunk-size", "--context", "--kubeconfig", "--cluster", "--user", "--token", "-s", "--server",
        "--as", "--as-group", "--request-timeout", "--certificate-authority", "--client-certificate",
        "--client-key", "--tls-server-name",
    )
)
KUBECTL_LIST_BOOLEAN_FLAGS = frozenset(
    (
        "-A", "--all-namespaces", "--show-labels", "--no-headers", "--ignore-not-found", "--show-kind",
        "-w", "--watch", "--watch-only", "--insecure-skip-tls-verify",
    )
)
KUBECTL_LIST_SHORT_VALUE_FLAGS = frozenset(flag for flag in KUBECTL_LIST_VALUE_FLAGS if len(flag) == SHORT_FLAG_LENGTH)
BOOLEAN_FLAG_VALUES = frozenset(("true", "false"))
# A resource token: a kind, with an optional `.version.group` and `/name`; a
# comma joins several. The secret kind in that shape (`secret`, `secrets`,
# `secrets.v1.`, `secret/db`).
KUBECTL_RESOURCE_SEPARATOR = ","
KUBECTL_RESOURCE_TOKEN_RE = re.compile(r"(?i)^[a-z][a-z0-9.-]*(?:/[a-z0-9][a-z0-9.-]*)?$")
KUBECTL_SECRET_RESOURCE_RE = re.compile(r"(?i)^secrets?(?:\.[a-z0-9.-]*)?(?:/[a-z0-9][a-z0-9.-]*)?$")
KUBECTL_RESOURCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
# A token the shell would still expand or route: a command substitution, a
# variable (it expands to words, flags included), a redirect, a separator,
# a subshell or a glob. The redirects that print nothing are admitted by
# name.
SHELL_UNSAFE_TOKEN_RE = re.compile(r"[`$|<>;&()*?]")
# The word `kubectl` inside one token that is not the binary: a substitution
# (`$(kubectl …`, a backtick) is withheld; any other, a quoted script
# (`sh -c 'kubectl …'`), is read as a command of its own.
SHELL_SUBSTITUTION_RE = re.compile(r"[`$]")
HARMLESS_REDIRECT_TOKENS = frozenset(("2>/dev/null", "2>&1", ">/dev/null", "&>/dev/null"))
# The secret stores: for each, the parts that name its family on a command,
# the subcommand words after it (group 1 is read), and the pattern of the
# named lists those words may be. Every mention on the command is read, so
# a list and a value read on one line (`echo $(gcloud secrets list)
# $(gcloud secrets versions access latest --secret=db)`) withhold. gcloud
# and aws take global flags and a release track before the subcommand, and
# a flag may sit between the family and its subcommand (`aws ssm --region r
# get-parameter`, `vault -namespace=p kv get`), so the family and the
# subcommand are each matched anywhere after the one before. The capture is
# one word, or two after `versions`, so a `list` at the end of a
# substitution does not take the next binary as its argument. `vault` and
# `sops` are read only as command words (after a space, a quote, a backtick,
# a parenthesis or a path separator), since each is also a name elsewhere
# (a namespace, `--vault-name`, a config file), and `vault` only with `kv`
# or `read` as a word after its flags.
#
# A family is read in one pass over the command
# (`_simple_command_reads_a_secret`), so the time is linear in the command:
# a pattern of the form `tool[^|&;]*?family words` read the command again
# from each tool name. The pass meets, in the command's order:
# - a separator (`|`, `&`, `;`): a tool name ahead of it no longer counts;
# - the tool name (`gcloud`, `aws`, `az`), as a word;
# - the gate, for the two families whose words may stand anywhere behind
#   it, past separators too: `ssm` behind the tool name, and `vault` as a
#   command word, each with a blank behind it;
# - the start of the subcommand words. Where the parts ahead of it were met,
#   the words pattern is matched at that place; where it matches, the words
#   are read and the pass goes on behind them, with no part met.
# The words start holds no character that another part can start on, so the
# pass skips nothing when the words do not count.
STORE_SEPARATOR_PATTERN = r"[|&;]"
# Every part is read in any case.
STORE_PATTERN_FLAGS = "(?i)"
STORE_SEPARATOR_GROUP = "separator"
STORE_TOOL_GROUP = "tool"
STORE_GATE_GROUP = "gate"
STORE_WORDS_GROUP = "words"
# Per family: the tool name, the gate, the start of the subcommand words, the
# words (matched at that start), the named lists. None where a family has no
# such part.
STORE_FAMILY_PARTS = (
    (r"\bgcloud\b", None, r"\bsecrets", r"secrets\s+((?:versions\s+)?\S+)", r"^(?:list|describe|versions\s+(?:list|describe))\b"),
    (
        r"\baws\b",
        None,
        r"\bsecretsmanager",
        r"secretsmanager\s+(\S+)",
        r"^(?:list-secrets|describe-secret|list-secret-version-ids|get-resource-policy)\b",
    ),
    (r"\baws\b", r"\bssm(?=\s)", r"(?<=\s)(?:get|describe)-parameter", r"((?:get|describe)-parameters?\S*)", r"^describe-parameters\b"),
    (r"\baz\b", None, r"\bkeyvault", r"keyvault\s+secret\s+(\S+)", r"^(?:list|list-versions|list-deleted)\b"),
    (None, r"(?:^|[\s('\"`/])vault(?=\s)", r"(?<=\s)(?:kv|read)\b", r"((?:kv|read)\b(?:\s+\S+)?)", r"^kv\s+(?:list|metadata)\b"),
    (None, None, r"(?:^|[\s('\"`/])sops", r"(?:^|[\s('\"`/])sops\s+(\S+)", r"^(?:-e|--encrypt|encrypt|updatekeys|-v|--version)\b"),
)
# Per family, six items: the pattern of the start of the words alone, the
# pattern of the pass (one named group per part the family has; a separator
# only matters to a tool name), the words pattern, the named-lists pattern,
# whether the family has no tool name, and whether it has no gate.
SECRET_STORE_FAMILIES = tuple(
    (
        re.compile(STORE_PATTERN_FLAGS + words_start),
        re.compile(
            STORE_PATTERN_FLAGS
            + "|".join(
                "(?P<%s>%s)" % (group, part)
                for group, part in (
                    (STORE_SEPARATOR_GROUP, STORE_SEPARATOR_PATTERN if tool else None),
                    (STORE_TOOL_GROUP, tool),
                    (STORE_GATE_GROUP, gate),
                    (STORE_WORDS_GROUP, words_start),
                )
                if part
            )
        ),
        re.compile(STORE_PATTERN_FLAGS + words),
        re.compile(STORE_PATTERN_FLAGS + named_lists),
        tool is None,
        gate is None,
    )
    for tool, gate, words_start, words, named_lists in STORE_FAMILY_PARTS
)
# The reads that stay a list: a jsonpath into a secret's data, and a file
# read (also after `kubectl exec ... --`) under a well-known secret mount or
# under a directory component that is, or ends in `-`, `secret(s)`, `creds`
# or `credentials` (`/etc/db-creds/password`).
SECRET_READ_COMMAND_RE = re.compile(
    r"(?i)(?:"
    r"\bjsonpath\s*=\s*['\"]?[^'\"]*\.(?:data|stringData)\b"
    r"|\b(?:cat|head|tail|less|more|base64)\b[^\r\n]*/"
    r"(?:var/run/secrets|etc/kubernetes/pki|etc/ssl/private|\.ssh/id_|(?:[^\s/]*-)?(?:secrets?|creds|credentials)/)[^\r\n]*"
    r")"
)
# A read of a credential from the metadata server: the path of a service
# account's `token` or `identity`, in a command that also holds a sign of the
# metadata server (one of its hosts or addresses, or the header that a request
# to it carries). The path is read from `instance/` on, because the part ahead
# of it is often in a variable (`"$MD/instance/service-accounts/default/token"`),
# so the path of each version of the server's tree counts. The last part can
# hold other text ahead of the word, as a brace list does
# (`default/{email,token}`). The sign can stand anywhere in the command, on
# another of its lines too: a command often assigns the host in one place and
# reads the path in another. The rule reads the text and not the command word,
# so any client withholds (`curl`, `wget`, a script in a quoted argument), and
# so does a command that only prints such a read. A path with no sign is text
# about the server (`grep -rn instance/service-accounts/default/token docs/`),
# and an account's other paths (`email`, `scopes`) hold no credential; both
# are served. The path pattern starts from fixed text and reads to the next
# `/` or blank, and the sign pattern is fixed text, so a run of either costs
# linear time.
METADATA_CREDENTIAL_PATH_RE = re.compile(r"(?i)instance/service-accounts/[^/\s]+/[^/\s]*\b(?:token|identity)\b")
# The same path with one shell variable as its whole last part
# (`default/$T`, `default/${FIELD}`, `default/$1`, `default/$@`): the value
# can be `token`, and the text cannot tell, so the rule decides closed. A
# brace form counts with text in it that holds no blank and no brace
# (`${T:-email}`, `${!T}`), and so do quotes and backslashes between the `/`
# and the `$` (`default/"$T"`, `"…/default/"$T`, `default/\$T` in a script in
# double quotes). The variable must end the path: the end of the text, a
# blank, a quote, a backtick, a backslash or one of `? # ; | & ) < > } ]`
# follows it. A variable with more text in its part (`$NAME.txt`, `x$T`), one
# that is not the last part (`$DIR/`), and a variable for the account alone
# (`service-accounts/$SA`) do not count. The account part holds no `>`, so a
# redirect behind a list of the accounts (`service-accounts/>$DIR/$OUT`) does
# not count. The pattern starts from fixed text, and neither the account part
# nor the brace form can read past the next start (a `/` and a `{` stop
# them), so a run of them costs linear time.
METADATA_CREDENTIAL_PATH_VARIABLE_RE = re.compile(
    r"(?i)instance/service-accounts/[^/\s>]+/[\"'\\]*\$(?:\{[^{}\s]*\}|[a-z0-9_]+|[@*])(?=$|[\s\"'`?#;|&)<>\\}\]])"
)
METADATA_FLAVOR_HEADER = "metadata-flavor"
METADATA_SERVER_HOSTS = ("metadata.google.internal", "metadata.goog", "169.254.169.254", "169.254.169.252", "fd20:ce::254")
# `metadata.goog` also matches the longer host name, which is in the list for the reader. The short
# host name `metadata` counts only behind `//` (`//metadata/`, `//metadata:80`).
METADATA_SERVER_SIGN_RE = re.compile(
    r"(?i)" + "|".join(re.escape(sign) for sign in (METADATA_FLAVOR_HEADER, *METADATA_SERVER_HOSTS)) + r"|//metadata(?![\w.-])"
)
# A command that prints the caller's own token or its environment, which holds
# whatever credentials the process was started with
# (`script_prints_token_or_environment`). One simple command is read as shell
# words and operators, without its comments. A redirection goes off with its
# target. Each `;`, `|`, `&` and `)` ends a command, and so does a `(` that is
# first on a command or opens a substitution. A backtick pair is read as
# `$(...)`, and each substitution outside single quotes is also read by
# itself, since it runs inside double quotes too. A `gcloud` or environment
# word counts where it is the command word:
# - first on the command, behind assignments;
# - behind a prefix word (`COMMAND_PREFIX_WORDS`), as the first word that is no
#   option, number or assignment; a word right after an option may be that
#   option's value, so the word behind it is read as the command too;
# - as the word after a `-c` or the value of `--command` of a shell, `su`,
#   `script` and the like (`SCRIPT_FLAG_WORDS`), read as a script;
# - behind a word that runs a command elsewhere (`REMOTE_COMMAND_WORDS`,
#   `OPERAND_COMMAND_WORDS`): after `--` when the command has one, else as any
#   later word that names a command.
# A quoted argument is read as a script of its own when a word on its command
# runs one (`SCRIPT_RUNNING_WORDS`) and the argument holds a blank, a shell
# operator or a backtick (`ssh host 'env|sort'`), or when it spans lines;
# elsewhere it is prose or another language (`git commit -m "..."`,
# `python3 -c "..."`, `jq '...'`).
# Where the rule cannot read, it decides on less. Text with an unclosed quote
# is read line by line; one such line, such text of many lines, a long
# substitution and a line of many substitutions withhold when a dump starts a
# line or a command, or when a `gcloud` token printer, another tool's name
# with its printer path, or a language's use of its whole environment (by
# the word walk's own patterns) stands anywhere (`_unsplit_text_prints`). A
# command that costs more than
# `MAX_READ_STEPS` to walk withholds when any of its words names a dump word,
# `gcloud`, another tool with a token printer or an interpreter
# (`WALK_LIMIT_COMMAND_WORDS`), and a call past its read budget
# (`MAX_READ_CHARS_FACTOR`) withholds.
# That is the first read (`_first_read_prints`). A second read
# (`_read_script_prints`) takes the script's words, operators and substitutions
# from the shell reader, which keeps one quote model and reads each
# substitution whole, and gives each simple command to the same word walk. The
# rule withholds when either read withholds, so the second read can only add a
# withhold. It reads only text that the reader gives words for: text with an
# unclosed quote or a redirect with no target has no words, and text with the
# reader's mark character is kept away from the reader, so each of them is the
# first read's alone.
#
# `gcloud auth`, as the first group behind `gcloud`: every subcommand withholds
# but the ones named here, which print no token, and a flag right behind
# `auth` withholds, since it may take the subcommand's place as its value. A
# token printer withholds on any command where its group word (`auth`,
# `config`) stands ahead of it, whatever the command word is (`sudo "$GCLOUD"
# auth print-access-token`).
GCLOUD_BINARY = "gcloud"
GCLOUD_AUTH_GROUP = "auth"
GCLOUD_RELEASE_TRACKS = frozenset(("alpha", "beta"))
GCLOUD_AUTH_SERVED = frozenset(("list", "login", "revoke", "activate-service-account", "configure-docker"))
GCLOUD_AUTH_SCOPE = "application-default"
GCLOUD_AUTH_SCOPE_SERVED = frozenset(("login", "revoke", "set-quota-project"))
GCLOUD_CONFIG_GROUP = "config"
# Each token printer with the group word that stands ahead of it.
GCLOUD_TOKEN_PRINTER_GROUPS = {
    "print-access-token": GCLOUD_AUTH_GROUP,
    "print-identity-token": GCLOUD_AUTH_GROUP,
    "config-helper": GCLOUD_CONFIG_GROUP,
}
GCLOUD_TOKEN_PRINTERS = frozenset(GCLOUD_TOKEN_PRINTER_GROUPS)
GCLOUD_TOKEN_PRINTER_GROUP_WORDS = frozenset(GCLOUD_TOKEN_PRINTER_GROUPS.values())
# `gcloud compute ssh`: the remote command is behind `--`, or is the value of `--command`.
GCLOUD_SSH_COMMAND = "ssh"
SCRIPT_LONG_FLAG = "--command"
# Other tools' token printers: for each binary, the subcommand paths that
# print a token. A path counts where the tool's subcommand can start, behind
# the tool's own flags and their values (`_first_operands`), and its words
# stand together (`kubectl -n ci create token builder`). The same words
# behind another subcommand are arguments (`gh search issues auth token`),
# and so is a path word behind a flag (`kubectl create -f token`).
TOKEN_PRINTER_PATHS = {
    "gh": (("auth", "token"),),
    "az": (("account", "get-access-token"),),
    "aws": (("sts", "get-session-token"),),
    "kubectl": (("create", "token"),),
    "oc": (("create", "token"),),
}
# Another language's print of its whole environment, as inline code
# (`python3 -c '...os.environ...'`, `node -e '...process.env...'`, the code
# behind the flag or in one word with it), also behind a tool that runs the
# interpreter (`uv run python -c ...`). Served, because they print no value
# of the whole: a read of one variable by a whole literal name
# (`os.environ["HOME"]`, `os.environ.get("HOME")`, `process.env.HOME`),
# `.update(`, `.keys()` and `Object.keys(...)`, a membership test of a
# literal name (`"X" in os.environ`), the environment as a call's `env`
# argument (`run(..., env=os.environ)`, `env={**os.environ, ...}`), a
# destructuring of named variables (`const { NAME } = process.env`), and the
# import itself (`from os import environ`). A subscript or a `.get(` by a
# variable withholds (`os.environ[k]` in a loop over the names), and so does
# an assignment of the whole to a variable (`env = os.environ.copy()`): the
# rule cannot follow the variable to a print, so it decides closed. A code
# file and code on standard input are not read.
PYTHON_BINARY_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|pypy3?)$")
PYTHON_CODE_FLAG_RE = re.compile(r"^-[A-Za-z]*?c")
_ENVIRONMENT_LITERAL = r"""(?:'[^']*'|"[^"]*")"""
_ENVIRONMENT_LITERAL_KEY = r"\[\s*" + _ENVIRONMENT_LITERAL + r"\s*\]"
# A method that reads or sets one variable: its first argument is a whole literal, closed by `,` or `)`.
_PYTHON_ENVIRONMENT_ONE_VARIABLE = (
    r"(?!\s*(?:" + _ENVIRONMENT_LITERAL_KEY + r"|\.(?:get|setdefault|pop)\s*\(\s*" + _ENVIRONMENT_LITERAL + r"\s*[,)]|\.(?:update|keys)\s*\())"
)
PYTHON_ENVIRONMENT_RE = re.compile(r"""(?:(?<!\w)os|__import__\(\s*['"]os['"]\s*\))\.environb?\b""" + _PYTHON_ENVIRONMENT_ONE_VARIABLE)
# `from os import environ` makes the bare name the environment.
PYTHON_ENVIRONMENT_IMPORT_RE = re.compile(r"\bfrom\s+os\s+import\b[^;\n]*\benvironb?\b")
PYTHON_IMPORTED_ENVIRONMENT_RE = re.compile(r"(?<![\w.])environb?\b" + _PYTHON_ENVIRONMENT_ONE_VARIABLE)
PYTHON_ENVIRONMENT_SERVED_BEFORE_RE = re.compile(
    r"""(?:[(,]\s*env\s*=\s*(?:\{\*\*|dict\()?|['"]\s+(?:not\s+)?in\s+|\bimport\s+(?:\w+\s*,\s*)*)$"""
)
NODE_BINARIES = frozenset(("node", "nodejs"))
NODE_CODE_FLAG_RE = re.compile(r"^-[A-Za-z]*?[ep]")
NODE_CODE_LONG_FLAGS = frozenset(("--eval", "--print"))
NODE_ENVIRONMENT_RE = re.compile(r"(?<!\w)process\.env\b(?!\s*(?:\.[A-Za-z_$]|" + _ENVIRONMENT_LITERAL_KEY + r"))")
NODE_ENVIRONMENT_SERVED_BEFORE_RE = re.compile(r"""(?:\{[^{}.]*\}\s*=\s*|Object\.keys\(|['"]\s+in\s+)$""")
# How much text ahead of the environment's name the served forms are read in.
CODE_LOOKBACK_CHARS = 32
# Tools that run a command in a project's environment. `npx` runs its
# operand; `uv`, `poetry` and `pipenv` run one behind `run`, as `docker`
# does (`uv venv env` names a folder).
PACKAGE_RUNNER_WORDS = frozenset(("npx",))
PACKAGE_RUN_VERB_WORDS = frozenset(("uv", "poetry", "pipenv"))
# The environment: `env` with no command behind its options, and `printenv`,
# `export`, `declare`, `typeset` or `readonly` with no name, print all of it;
# bare `set` prints every variable. With a name, `printenv` and a declaring
# builtin with `-p` withhold when the name is credential-shaped or is itself
# an expansion (`ENV_NAME_WITHHELD_RE`). `env` ahead of a command is a wrapper.
ENV_BINARY = "env"
ENV_VALUE_FLAGS = frozenset(("-u", "--unset", "-C", "--chdir"))
PRINTENV_BINARY = "printenv"
SET_BUILTIN = "set"
DECLARING_BUILTINS = frozenset(("export", "declare", "typeset", "readonly"))
DECLARATION_PRINT_FLAG = "p"
ENVIRONMENT_DUMP_WORDS = frozenset((ENV_BINARY, PRINTENV_BINARY, SET_BUILTIN)) | DECLARING_BUILTINS
TOKEN_OR_ENVIRONMENT_COMMAND_WORDS = ENVIRONMENT_DUMP_WORDS | frozenset((GCLOUD_BINARY,))
ENV_NAME_WITHHELD_RE = re.compile(r"(?i)token|secret|pass|_pwd$|key|cred|auth|cookie|(?:^|_)pat(?:$|_)|url|dsn|\$")
# A shell word that starts `NAME=` is an assignment, whatever its value holds (`FOO="a b" env`).
WORD_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# A cluster of short flags (`-p`, `-px`, `-lc`); a long option (`--project`) is another command's.
SHORT_FLAG_CLUSTER_RE = re.compile(r"^-[A-Za-z]+$")
# A process's environment is the file `environ` under `/proc/<pid>`. A path
# under `/proc` withholds, quoted as a whole or not and for any reader, when
# it names `environ` or when its file part, below the process's directory, is
# a glob or an expansion (`/proc/self/e*`, `/proc/1/$F`; `/proc/sys/vm/*` is
# no process's). A quote inside the path ends it for the first read; the
# second read tests each word with its quotes off (`/proc/"self"/e*`). A word
# that ends in `/environ` withholds
# too (`/proc/$(pgrep x)/environ`, `./environ`), and so does a file named
# `environ` behind a file reader or as a command's input, since the shell may
# stand in the process's directory.
PROC_PATH_RE = re.compile(r"(?<![\w.-])/proc/[^\s'\"`;|&<>()]*")
PROC_PROCESS_DEPTH = 2
PROC_PROCESS_INDEX = 1
PROC_PROCESS_NAME_RE = re.compile(r"^(?:\d+|self|thread-self)$")
PROC_UNREADABLE_NAME_CHARS = frozenset("*?[{$")
ENVIRON_FILE = "environ"
ENVIRON_PATH_SUFFIX = PATH_SEPARATOR + ENVIRON_FILE
FILE_READER_WORDS = frozenset(("cat", "head", "tail", "less", "more", "base64", "strings", "xxd", "od"))
# Words that run the words after them as a command, here: the prefix words
# above, a shell, and other wrappers. `command -v` and `command -V` only look
# a name up. `xargs` and `parallel` hand `printenv` names nobody can read.
SHELL_BINARIES = frozenset(("sh", "bash", "zsh", "dash", "ksh"))
SHELL_SCRIPT_FLAG = "c"
SCRIPT_FLAG_WORDS = SHELL_BINARIES | frozenset(("su", "runuser", "script", "flock"))
STDIN_ARGUMENT_WORDS = frozenset(("xargs", "parallel"))
COMMAND_PREFIX_WORDS = (
    HARMLESS_COMMAND_PREFIX_WORDS
    | SHELL_BINARIES
    | STDIN_ARGUMENT_WORDS
    | frozenset(("builtin", "ionice", "stdbuf", "setsid", "watch", "strace", "unshare", "doas", "busybox"))
)
COMMAND_BUILTIN = "command"
COMMAND_LOOKUP_FLAGS = frozenset(("-v", "-V"))
PREFIX_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
# `function NAME` opens a body, and the first word behind `trap` is a whole
# script. `eval` joins its words with a blank and runs the line they make, so
# an empty word among them is gone (`eval '' declare -p`).
FUNCTION_KEYWORD = "function"
FUNCTION_HEAD_WIDTH = 2
TRAP_BUILTIN = "trap"
EVAL_BUILTIN = "eval"
EVAL_WORD_JOIN = " "
# Words that run a command elsewhere. Behind `REMOTE_COMMAND_WORDS` a command
# follows only a verb that runs one; behind `OPERAND_COMMAND_WORDS` it follows
# an operand (a host, a directory, a lock file). With a `--` the command
# starts behind it, or one word on when the operand stands there too (`ssh --
# host env`); ahead of the `--` a later word that names a command still
# counts, since the `--` may be the inner command's (`ssh host printenv --
# NAME`).
REMOTE_COMMAND_WORDS = frozenset(("kubectl", "oc", "docker", "docker-compose", "podman", "nerdctl", "crictl")) | PACKAGE_RUN_VERB_WORDS
REMOTE_COMMAND_VERBS = frozenset(("exec", "run"))
OPERAND_COMMAND_WORDS = frozenset(("ssh", "nsenter", "chroot", "runuser", "flock")) | PACKAGE_RUNNER_WORDS
OPERAND_AND_COMMAND_WIDTH = 2
# A walk past its step limit withholds on one of these words, or an interpreter's name, anywhere on the command.
WALK_LIMIT_COMMAND_WORDS = TOKEN_OR_ENVIRONMENT_COMMAND_WORDS | NODE_BINARIES | frozenset(TOKEN_PRINTER_PATHS)
REMOTE_NAMED_COMMAND_WORDS = WALK_LIMIT_COMMAND_WORDS | SHELL_BINARIES
# A word that may be an argument names a command by its bare name or by a path into a `bin` directory.
BINARY_DIRECTORY_SUFFIX = "bin"
FIND_BINARY = "find"
FIND_COMMAND_FLAGS = frozenset(("-exec", "-execdir", "-ok", "-okdir"))
# The word that ends the command of one of these flags.
FIND_COMMAND_END = ";"
# The words that take a quoted argument as a script.
SCRIPT_RUNNING_WORDS = SHELL_BINARIES | frozenset(("ssh", "su", "watch", "trap", "parallel", "script", "flock", "runuser"))
# Every word the walk has a rule for; a command that starts with another word costs nothing to read.
COMMAND_READING_WORDS = (
    TOKEN_OR_ENVIRONMENT_COMMAND_WORDS
    | FILE_READER_WORDS
    | COMMAND_PREFIX_WORDS
    | REMOTE_COMMAND_WORDS
    | OPERAND_COMMAND_WORDS
    | SCRIPT_FLAG_WORDS
    | NODE_BINARIES
    | frozenset(TOKEN_PRINTER_PATHS)
    | frozenset((TRAP_BUILTIN, EVAL_BUILTIN, FIND_BINARY))
)
OPTION_PREFIXES = ("-", "+")
FLAG_AND_VALUE_WIDTH = 2
# The walk of one command stops after this many word steps, a line reads this
# many substitutions, a substitution is read as words up to this length, and
# text with an unclosed quote is read line by line up to this many lines.
MAX_READ_STEPS = 4096
MAX_READ_SUBSTITUTIONS = 16
MAX_READ_SUBSTITUTION_CHARS = 4096
MAX_READ_LINES = 256
# One call reads at most this many characters, counted for each line it reads
# with `READ_COST_CHARS` on top: nested substitutions and scripts can make the
# same text read many times over. A call past its budget withholds.
MAX_READ_CHARS_FACTOR = 6
MAX_READ_CHARS_FLOOR = 65536
READ_COST_CHARS = 16
# A line that holds a simple command longer than this is withheld with no
# read. The readers take a command's words from `shlex`, which builds a word
# one character at a time and copies it each time, so one very long word (a
# file body in one quoted argument, an unclosed quote over many lines) costs
# each reader quadratic time. A simple command is at least as long as its
# longest word, so the limit bounds that cost for the pieces that the cut
# gives, with the line's comments and without them. The readers of the token
# and environment rule cut a line with a quote model of their own, so a quote
# in a quoted substitution, or a blank that only `str.strip` takes as one, can
# still give them a longer word. The limit is the floor of the read budget
# above, and a line with a simple command past it is decided as a call past
# its budget is.
MAX_SIMPLE_COMMAND_CHARS = MAX_READ_CHARS_FLOOR
# A script that stood in double quotes keeps the backslash ahead of a `$` or a
# backtick; the shell that runs the script reads them as a substitution's
# start. A backslash that another backslash escapes is no such backslash: in
# `"\\$(env)"` the pair is one literal backslash and the `$(` is live.
SCRIPT_ESCAPED_SUBSTITUTION_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\([$`])")
SCRIPT_ESCAPED_SUBSTITUTION_REPLACEMENT = r"\1\2"
SHELL_BACKTICK = "`"
SUBSHELL_OPEN = "("
SUBSHELL_CLOSE = ")"
SHELL_COMMAND_END = ";"
SHELL_EXPANSION = "$"
SUBSTITUTION_OPEN = SHELL_EXPANSION + SUBSHELL_OPEN
PARENTHESIS_RE = re.compile(r"[()]")
# A call's read budget is a list with a slot for each of the rule's two reads. The first read and
# the word walk count against the first slot, also when the second read calls the walk.
MARKS_BUDGET = 0
SHELL_READER_BUDGET = 1
READ_COUNT = 2
# The openers of a substitution in a word (`$(`, `<(`, `>(`, a backtick).
SPAN_OPENERS = (SUBSTITUTION_OPEN, "<(", ">(", SHELL_BACKTICK)
# The second read reads substitutions inside substitutions to this depth, and withholds past it.
MAX_SUBSTITUTION_NESTING = 16
# The shell reader marks operators and substitutions in its text with this character.
SHELL_READER_MARK_CHAR = "\x00"
# Behind these words a word that is only a substitution gives names in the usual case
# (`export $(cat .env | xargs)`), so it stays a word when the words are read without their substitutions.
NAME_TAKING_BUILTINS = DECLARING_BUILTINS | frozenset((SET_BUILTIN,))
# A backtick pair, written as the substitution it is.
BACKTICK_OPENS = f" {SUBSTITUTION_OPEN} "
BACKTICK_CLOSES = f" {SUBSHELL_CLOSE} "
SHELL_PUNCTUATION_CHARS = frozenset("();<>|&")
REDIRECT_OPERATOR_CHARS = frozenset("<>")
SHELL_INPUT_REDIRECT_CHAR = "<"
HERE_STRING_OPERATOR = "<<<"
# What a scan of shell text stops at: an escaped character, a quote, a comment
# mark, a backtick and a substitution's start. A `#` starts a comment as the
# first character of a word, outside quotes.
SHELL_MARK_RE = re.compile(r"\\.|['\"#`]|\$\(", re.DOTALL)
SHELL_ESCAPE_CHAR = "\\"
SHELL_COMMENT_CHAR = "#"
COMMENT_LEAD_CHARS = frozenset(" \t\n;|&()")
# No script without one of these fragments, or `/proc/`, is withheld by this
# rule. Quotes, backslashes and a continuation's line break can stand inside
# a shell word (`e"n"v`), so the fragments are looked for in the text without
# them.
TOKEN_OR_ENVIRONMENT_FRAGMENTS = tuple(
    sorted(
        TOKEN_OR_ENVIRONMENT_COMMAND_WORDS
        | GCLOUD_TOKEN_PRINTERS
        | frozenset((ENVIRON_FILE,))
        | frozenset(path[-1] for paths in TOKEN_PRINTER_PATHS.values() for path in paths)
    )
)
SHELL_QUOTING_CHARS_REMOVED = str.maketrans("", "", "\"'\\\n")
PROC_DIRECTORY = "/proc/"
# A line that cannot be read as words withholds on this much: a token printer
# anywhere, or a dump at the start of a line, of a command or of a
# substitution. There a dump is `printenv`, bare `set`, or `env` or a
# declaring builtin with nothing but options behind it (`export PATH=...` sets
# a variable).
_UNSPLIT_DUMP = (
    "(?:"
    + PRINTENV_BINARY
    + r"(?![\w-])[^\n;|&()]*|(?:"
    + "|".join(sorted(DECLARING_BUILTINS | {ENV_BINARY}))
    + r")(?:[ \t]+-[\w-]*)*[ \t]*|"
    + SET_BUILTIN
    + r"[ \t]*)"
)
# Another tool's printer there: the tool's name as a word, and its path's
# words together, each anywhere in the text (two searches, each linear).
UNSPLIT_PRINTER_RES = tuple(
    (
        re.compile(rf"(?<![\w-]){re.escape(tool)}(?![\w-])"),
        re.compile(r"(?<![\w-])" + r"\s+".join(re.escape(word) for word in path) + r"(?![\w-])"),
    )
    for tool, paths in sorted(TOKEN_PRINTER_PATHS.items())
    for path in paths
)
UNSPLIT_LINE_RE = re.compile(
    r"(?:^|[\n;&|])[ \t]*" + _UNSPLIT_DUMP + r"(?=[\n;|&<>#]|$)"
    r"|\$\([ \t]*" + _UNSPLIT_DUMP + r"(?=[;|&<>)])"
    r"|(?<![\w-])(?:" + "|".join(sorted(GCLOUD_TOKEN_PRINTERS)) + r")(?![\w-])"
)


def _load_shell_reader() -> Tuple[Any, str]:
    """The reader module and the path it came from."""
    own_folder = Path(__file__).resolve().parent
    paths = (own_folder / SHELL_READER_FILENAME, own_folder.joinpath(*SHELL_READER_REPOSITORY_PARTS))
    for path in paths:
        if path.is_file():
            spec = importlib.util.spec_from_file_location(SHELL_READER_MODULE_NAME, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module, str(path)
    raise ImportError("no shell reader at " + " or ".join(str(path) for path in paths))


SHELL_READER, SHELL_READER_PATH = _load_shell_reader()


def scrub_secret_blocks(redactor: Any, text: str) -> str:
    # `stringData` carries its only "data" capitalised; the fast path must
    # let it through to the block rules below.
    if not any(word in text for word in SECRET_BLOCK_FAST_PATH_WORDS):
        return text
    lines = text.split(LINE_BREAK)
    block: Optional[int] = None
    for i, line in enumerate(lines):
        opener = YAML_SECRET_BLOCK_RE.match(line)
        if opener:
            block = len(opener.group(1))
            continue
        if block is None or not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= block:
            block = None
            continue
        pair = YAML_PAIR_RE.match(line)
        if pair is None:
            lines[i] = INDENT_CHAR * indent + REDACTED_SECRET_MARKER
        elif pair.group(3):
            lines[i] = f"{pair.group(1)}{pair.group(2)}: {REDACTED_SECRET_MARKER}"
    joined = LINE_BREAK.join(lines)

    # By shape under a manifest marker in the object's own document (from the
    # nearest line that opens one), not by kind: a ConfigMap's `data` is
    # blanked as the YAML line scan blanks it (the redactor's safe direction),
    # and kubectl's key-sorted JSON cut short inside `data` still carries
    # `apiVersion`. A `stringData` object is a Secret's wherever it sits. A
    # log line's or an API envelope's `data` is kept, whatever an earlier
    # line said.
    # The nearest opener line before a block and the first marker at or after
    # that line are followed with two iterators over the text, each read once.
    # Before, the opener line was looked for again from the text's start for
    # each block (quadratic on JSON lines), and the marker from the opener
    # line (quadratic on many blocks with no opener line before them). Two
    # facts make one read enough: `re.sub` calls `_mask_json_block` for the
    # blocks in the text's order, so both places only move forward; and two
    # marker matches never overlap (a marker is a quoted key, blanks and a
    # colon), so the first marker at or after the opener line is the one a
    # search from there finds, and when it ends after the block's start, no
    # marker stands between the two.
    openers = JSON_DOCUMENT_OPENER_LINE_RE.finditer(joined)
    markers = JSON_MANIFEST_MARKER_RE.finditer(joined)
    next_opener = next(openers, None)
    document_start = 0
    next_marker = next(markers, None)

    def _mask_json_pair(pair: "re.Match[str]") -> str:
        return pair.group(1) + REDACTED_SECRET_MARKER + pair.group(3)

    def _mask_json_block(m: "re.Match[str]") -> str:
        nonlocal next_opener, document_start, next_marker
        if JSON_STRING_DATA_KEY_QUOTED not in m.group(1):
            # An opener line counts when its `{` stands before the block.
            while next_opener is not None and next_opener.end() <= m.start() + 1:
                document_start = next_opener.start()
                next_opener = next(openers, None)
            while next_marker is not None and next_marker.start() < document_start:
                next_marker = next(markers, None)
            if next_marker is None or next_marker.end() > m.start():
                return m.group(0)
        # `_mask_json_pair` is called for a pair only, as the pattern's `sub`
        # called its function before: a call for each string that opens no
        # pair would be one Python frame more than before at that place, and
        # a deeply nested step would reach the recursion limit sooner.
        body = m.group(2)
        pieces: list[str] = []
        done = 0
        for pair in JSON_PAIR_RE.finditer(body):
            if pair.group(1) is not None:
                pieces.append(body[done : pair.start()])
                pieces.append(_mask_json_pair(pair))
                done = pair.end()
        pieces.append(body[done:])
        return m.group(1) + "".join(pieces) + m.group(3)

    return JSON_SECRET_BLOCK_RE.sub(_mask_json_block, joined)


def is_non_credential_key_suffix(redactor: Any, name: str) -> bool:
    last_word = redactor._last_key_word(name)
    # The list lives beside the class in the module it was loaded from,
    # under whatever name the caller registered that module.
    non_cred_suffixes = getattr(
        sys.modules.get(getattr(redactor, "__module__", "")),
        REDACTOR_NON_CREDENTIAL_SUFFIXES_ATTR,
        NON_CREDENTIAL_KEY_SUFFIXES_FALLBACK,
    )
    return last_word in non_cred_suffixes


def cli_flag_is_sensitive(redactor: Any, flag: str) -> bool:
    norm_flag = flag.lower().replace(CLI_FLAG_WORD_SEPARATOR, CLI_FLAG_NORMALISED_SEPARATOR)
    if norm_flag in CLI_NON_SECRET_FLAGS or is_non_credential_key_suffix(redactor, norm_flag):
        return False
    return norm_flag in CLI_EXTRA_SECRET_FLAGS or bool(redactor.CREDENTIAL_NAME_PATTERN.match(norm_flag))


def dict_key_needs_supplement(redactor: Any, name: str) -> bool:
    """Supplemental dictionary key check for keys `AuditRedactor.SENSITIVE_KEYS`
    does not cover (`client-key-data`, `client-certificate-data`, and `.key`/`.crt`
    file-name keys)."""
    if is_non_credential_key_suffix(redactor, name):
        return False
    words = redactor._get_key_words(name)
    return (
        any(w <= words for w in KEY_DATA_WORDS)
        or name.lower().endswith(SENSITIVE_KEY_SUFFIXES)
    )


def named_value_is_sensitive(redactor: Any, name: str) -> bool:
    if is_non_credential_key_suffix(redactor, name):
        return False
    words = redactor._get_key_words(name)
    return (
        bool(words & redactor.SENSITIVE_KEYS)
        or any(w <= words for w in KEY_DATA_WORDS)
        or name.lower().endswith(SENSITIVE_KEY_SUFFIXES)
    )


def blank_quoted_spans(text: str) -> str:
    """Return `text` with the interior of every single- or double-quoted span
    replaced by spaces, keeping the quotes and the length."""
    if not any(q in text for q in SHELL_QUOTE_CHARS):
        return text

    def blank(match: "re.Match[str]") -> str:
        # One Python frame per span, and no call below it: a deeper call here
        # would make a deeply nested command reach the recursion limit sooner.
        span = match.group(0)
        if match.group(SHELL_OPEN_QUOTE_GROUP) is None:
            return span[0] + SHELL_QUOTE_BLANK_CHAR * len(span[1:-1]) + span[-1]
        if SHELL_SINGLE_QUOTE not in span:
            return span
        pieces: list[str] = []
        done = 0
        for single in SHELL_SINGLE_QUOTED_SPAN_RE.finditer(span, len(SHELL_DOUBLE_QUOTE)):
            pieces.append(span[done : single.start()])
            pieces.append(SHELL_SINGLE_QUOTE + SHELL_QUOTE_BLANK_CHAR * len(single.group(0)[1:-1]) + SHELL_SINGLE_QUOTE)
            done = single.end()
        pieces.append(span[done:])
        return "".join(pieces)

    return SHELL_QUOTED_SPAN_RE.sub(blank, text)


def sub_shell_segments(
    segment_re: "re.Pattern[str]",
    text: str,
    mask: "Callable[[re.Match[str], str], str]",
) -> str:
    """Find each `segment_re` match on the quote-blanked copy of `text` and
    replace that span of the original with `mask(match, text)`."""
    blanked = blank_quoted_spans(text)
    out: list[str] = []
    pos = 0
    for match in segment_re.finditer(blanked):
        out.append(text[pos : match.start()])
        out.append(mask(match, text))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def unquote_token(raw: str) -> str:
    stripped = raw.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in SHELL_QUOTE_CHARS:
        return stripped[1:-1]
    if len(stripped) >= 1 and stripped[0] in SHELL_QUOTE_CHARS:
        return stripped[1:]
    return stripped


def scrub_supplement_env_pairs(redactor: Any, text: str) -> str:
    if ENV_NAME_KEY not in text or ENV_VALUE_KEY not in text:
        return text

    def _mask_env_block(match: "re.Match[str]") -> str:
        if not named_value_is_sensitive(redactor, match.group("name")):
            return match.group(0)
        body = match.group("body")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if lines and all(line.startswith(REDACTED_MARKER_PREFIX) for line in lines):
            return match.group(0)
        body_indent = body[: len(body) - len(body.lstrip(INLINE_WHITESPACE))]
        ending = LINE_BREAK if body.endswith(LINE_BREAK) else ""
        return f"{match.group(0)[: match.start('body') - match.start()]}{body_indent}{REDACTED_SECRET_MARKER}{ending}"

    def _mask_env_span(match: "re.Match[str]", start: int, end: int) -> str:
        value = match.string[start:end]
        if not redactor._is_credential_value(value) or not named_value_is_sensitive(
            redactor, match.group("name")
        ):
            return match.group(0)
        whole = match.group(0)
        return f"{whole[:start - match.start()]}{REDACTED_SECRET_MARKER}{whole[end - match.start():]}"

    def _mask_env_yaml(match: "re.Match[str]") -> str:
        raw = match.group("value").rstrip()
        start = match.start("value")
        if len(raw) > 1 and raw[0] in SHELL_QUOTE_CHARS and raw[-1] == raw[0]:
            return _mask_env_span(match, start + 1, start + len(raw) - 1)
        return _mask_env_span(match, start, start + len(raw))

    def _mask_env_json(match: "re.Match[str]") -> str:
        return _mask_env_span(match, match.start("value"), match.end("value"))

    text = SUPPLEMENT_ENV_BLOCK_RE.sub(_mask_env_block, text)
    for pattern in SUPPLEMENT_ENV_YAML_PATTERNS:
        text = pattern.sub(_mask_env_yaml, text)
    for pattern in getattr(redactor, "ENV_PAIR_JSON_PATTERNS", ()):
        text = pattern.sub(_mask_env_json, text)
    return text


def is_quoted_token(raw: str) -> bool:
    """Whether `raw` is one quoted span: a value its quotes delimit."""
    stripped = raw.strip()
    return len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in SHELL_QUOTE_CHARS


def line_tail_end(text: str, pos: int) -> int:
    """The offset where the line holding `pos` ends, trailing whitespace excluded."""
    end = text.find(LINE_BREAK, pos)
    if end < 0:
        end = len(text)
    while end > pos and text[end - 1] in LINE_TAIL_WHITESPACE:
        end -= 1
    return end


def is_env_source_ref(text: str, pos: int) -> bool:
    """Whether the value at `pos` is kubectl's env-source row (`KUBECTL_ENV_SOURCE_REF_RE`)."""
    return KUBECTL_ENV_SOURCE_REF_RE.match(text, pos) is not None


def sub_named_pairs(
    pattern: "re.Pattern[str]",
    text: str,
    mask: "Callable[[re.Match[str]], tuple[str, bool]]",
    extend: bool,
) -> str:
    """`pattern.sub` whose `mask` returns `(replacement, to_line_end)`: when
    `extend` and the second are true the replacement also stands for the rest
    of the line (`line_tail_end`, trailing whitespace excluded), and no later
    match on that line is read.

    With `extend` (a text line, `VALUE_SPAN_LINE`) an unquoted value after a
    credential-named key is the rest of the line (`DB_PASSWORD:  my secret
    phrase`), not its first word; without it (a shell command, prose) the
    value is its token. A quoted value ends at its quote either way.
    """
    out: list[str] = []
    pos = 0
    for match in pattern.finditer(text):
        if match.start() < pos:
            continue
        replacement, to_line_end = mask(match)
        out.append(text[pos : match.start()])
        out.append(replacement)
        pos = max(match.end(), line_tail_end(text, match.end())) if extend and to_line_end else match.end()
    out.append(text[pos:])
    return "".join(out)


def file_key_value_is_benign(value: str, tail: str) -> bool:
    """True for what a file-named key holds on a diagnostic line and never as
    key material: a line number, a byte count that the word `bytes` follows
    (tail is the text after the value), or one of the words the tools print."""
    if FILE_KEY_LINE_NUMBER_RE.match(value):
        return True
    if FILE_KEY_BYTE_COUNT_RE.match(value):
        return bool(FILE_KEY_BYTES_WORD_RE.match(tail))
    return value.lower() in FILE_KEY_BENIGN_WORDS


def blank_named_values(redactor: Any, text: str, value_span: str = VALUE_SPAN_TOKEN) -> str:
    """The `NAME: value` / `NAME=value` / CLI / bearer rules on `text`; `value_span`
    says how far an unquoted value reaches (`VALUE_SPAN_SHELL`, `_LINE`, `_TOKEN`).

    A shell command is shell on its first line only (a folded continuation is
    part of it); every later line, a heredoc body among them, is text.
    """
    if value_span == VALUE_SPAN_SHELL and LINE_BREAK in text:
        command_line, body = text.split(LINE_BREAK, 1)
        return (
            blank_named_values(redactor, command_line, VALUE_SPAN_SHELL)
            + LINE_BREAK
            + blank_named_values(redactor, body, VALUE_SPAN_LINE)
        )
    extend = value_span == VALUE_SPAN_LINE

    def _mask_block(match: "re.Match[str]") -> str:
        if not named_value_is_sensitive(redactor, match.group("key")):
            return match.group(0)
        body = match.group("body")
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        if lines and all(line.startswith(REDACTED_MARKER_PREFIX) for line in lines):
            return match.group(0)
        body_indent = body[: len(body) - len(body.lstrip(INLINE_WHITESPACE))]
        ending = LINE_BREAK if body.endswith(LINE_BREAK) else ""
        head = match.group(0)[: match.start("body") - match.start()]
        return f"{head}{body_indent}{REDACTED_SECRET_MARKER}{ending}"

    def _mask_colon_kv(match: "re.Match[str]") -> tuple[str, bool]:
        key = match.group("key")
        raw_val = match.group("val")
        unquoted = unquote_token(raw_val)
        # A file-name key opens diagnostic lines; its value is masked by the
        # token, never to the line's end.
        is_file_key = key.lower().endswith(FILE_NAME_KEY_SUFFIXES)
        if is_file_key and file_key_value_is_benign(unquoted, match.string[match.end() :]):
            return match.group(0), False
        if not named_value_is_sensitive(redactor, key) or is_env_source_ref(match.string, match.start("val")):
            return match.group(0), False
        to_line_end = not is_file_key and not is_quoted_token(raw_val)
        if unquoted.startswith(REDACTED_MARKER_PREFIX):
            # The redactor masked the first word, quotes and marker as it
            # wrote them; the rest of the value goes with it.
            return match.group(0), to_line_end
        if redactor._is_credential_value(unquoted):
            return f"{match.group('prefix')}{key}{match.group('sep')}{REDACTED_SECRET_MARKER}", to_line_end
        return match.group(0), False

    def _mask_equals_kv(match: "re.Match[str]") -> tuple[str, bool]:
        key = match.group("key")
        raw_val = match.group("val")
        unquoted = unquote_token(raw_val)
        if named_value_is_sensitive(redactor, key) and not is_env_source_ref(match.string, match.start("val")):
            to_line_end = not is_quoted_token(raw_val)
            if unquoted.startswith(REDACTED_MARKER_PREFIX):
                return match.group(0), to_line_end
            if redactor._is_credential_value(unquoted):
                return f"{match.group('prefix')}{key}{match.group('sep')}{REDACTED_SECRET_MARKER}", to_line_end
        if EQUALS_SEPARATOR in unquoted:
            # A token that holds pairs of its own (`--from-literal=password=x`)
            # is rescanned as a token: a pair inside it ends where it does.
            rescanned = sub_named_pairs(TEXT_EQUALS_KV_RE, unquoted, _mask_equals_token, False)
            if rescanned != unquoted:
                if is_quoted_token(raw_val):
                    return f"{match.group('prefix')}{key}{match.group('sep')}{raw_val[0]}{rescanned}{raw_val[0]}", False
                return f"{match.group('prefix')}{key}{match.group('sep')}{rescanned}", False
        return match.group(0), False

    def _mask_equals_token(match: "re.Match[str]") -> tuple[str, bool]:
        return _mask_equals_kv(match)[0], False

    def _mask_quoted_colon_kv(match: "re.Match[str]") -> str:
        # Inline pairs (`"password": "x", "user": "y"`): one token each.
        return _mask_colon_kv(match)[0]

    def _mask_long_flag(match: "re.Match[str]") -> str:
        flag = match.group("flag")
        raw_val = match.group("val")
        unquoted = unquote_token(raw_val)
        if unquoted.startswith(CLI_FLAG_LEAD_CHAR):
            return match.group(0)
        if cli_flag_is_sensitive(redactor, flag) and redactor._is_credential_value(unquoted):
            return f"{match.group('prefix')}{flag}{match.group('sep')}{REDACTED_SECRET_MARKER}"
        return match.group(0)

    def _mask_short_p(match: "re.Match[str]", source: str) -> str:
        # `match` comes from the quote-blanked copy; the value is read from `source`.
        unquoted = unquote_token(source[match.start("val") : match.end("val")])
        if unquoted.startswith(CLI_FLAG_LEAD_CHAR) or not redactor._is_credential_value(unquoted):
            return source[match.start() : match.end()]
        return f"{source[match.start() : match.start('val')]}{REDACTED_SECRET_MARKER}"

    def _mask_userpass_segment(match: "re.Match[str]", source: str) -> str:
        return CLI_USERPASS_ARG_RE.sub(_mask_userpass, source[match.start() : match.end()])

    def _mask_userpass_segment_at_fold(match: "re.Match[str]", source: str) -> str:
        return CLI_USERPASS_ARG_AT_FOLD_RE.sub(_mask_userpass, source[match.start() : match.end()])

    def _mask_userpass(match: "re.Match[str]") -> str:
        quote = match.group("quote") or ""
        user = match.group("quser") if quote else match.group("user")
        val = match.group("qval") if quote else unquote_token(match.group("val"))
        if val.startswith(CLI_FLAG_LEAD_CHAR) or not redactor._is_credential_value(val):
            return match.group(0)
        return f"{match.group('prefix')}{quote}{user}{REDACTED_SECRET_MARKER}{quote}"

    def _mask_auth_scheme(match: "re.Match[str]") -> str:
        val = unquote_token(match.group("val"))
        if (
            not named_value_is_sensitive(redactor, match.group("key"))
            or not redactor._is_credential_value(val)
            or is_env_source_ref(match.string, match.start("scheme"))
            # In a shell command the word after a masked assignment is the
            # next argument (`DB_PASSWORD=[REDACTED_SECRET] LOG_LEVEL=debug`),
            # not a token after a scheme.
            or (value_span == VALUE_SPAN_SHELL and match.group("scheme").startswith(REDACTED_MARKER_PREFIX))
        ):
            return match.group(0)
        return f"{match.group('prefix')}{REDACTED_SECRET_MARKER}"

    text = scrub_supplement_env_pairs(redactor, text)
    text = SUPPLEMENT_BLOCK_SCALAR_RE.sub(_mask_block, text)
    text = AUTH_SCHEME_HEADER_RE.sub(_mask_auth_scheme, text)
    text = CLI_LONG_FLAG_RE.sub(_mask_long_flag, text)
    text = sub_shell_segments(CLI_USERPASS_FLAG_RE, text, _mask_userpass_segment)
    text = sub_shell_segments(CLI_SHORT_P_RE, text, _mask_short_p)
    text = sub_named_pairs(TEXT_COLON_KV_RE, text, _mask_colon_kv, extend)
    text = QUOTED_COLON_KV_RE.sub(_mask_quoted_colon_kv, text)
    text = sub_named_pairs(TEXT_EQUALS_KV_RE, text, _mask_equals_kv, extend)
    # The second pass, last: every rule above has read the text as before, so
    # these only add masks (`SHELL_ESCAPED_SPACE`).
    if SHELL_ESCAPED_SPACE_FOLD in text:
        text = CLI_LONG_FLAG_AT_FOLD_RE.sub(_mask_long_flag, text)
        text = sub_shell_segments(CLI_USERPASS_FLAG_RE, text, _mask_userpass_segment_at_fold)
        text = sub_shell_segments(CLI_SHORT_P_AT_FOLD_RE, text, _mask_short_p)
        return text.replace(SHELL_ESCAPED_SPACE_FOLD, SHELL_ESCAPED_SPACE)
    return text


def at_fold_flag_secrets(redactor: Any, folded: str) -> list[tuple[tuple[str, int], ...]]:
    """The values the CLI flag rules would mask after the escaped-space mark
    in `folded`, one entry per value: the spellings it may have in the served
    text, each with the offset where the value starts in it. A spelling is a
    lead and the value: the value's own flag and separator (`--password `,
    `-p`, `-u admin:`), or the secret marker in front of what the redactor
    left of them, for when the redactor masked the flag word with the value
    before it. Spelled as the served text spells them (the mark given back
    as `\\ `).

    The redactor runs before the flag rules and its key-value rule reads a
    bare value up to whitespace, which the mark is not: in
    `DB_PASSWORD=x\\ --password S` it masks `x\\<mark>--password` and leaves
    `S`; in `--password="S"` and `--user=admin:"S"` it runs on to the quote
    (`REDACTOR_BARE_VALUE_END_RE`) and leaves `"S"` (a glued credential flag
    with an unquoted value, `--password=S`, it ends at and masks itself,
    #9277). Read before the
    redactor, these values are masked after the whole pipeline where they
    still follow one of their leads, in each command argument they were read
    from (`mask_served_values`). Nothing here changes the text the redactor
    and the other rules read, so no mask is lost.
    """
    found: list[tuple[tuple[str, int], ...]] = []
    if SHELL_ESCAPED_SPACE_FOLD not in folded:
        # Each rule below needs the mark: a command without an escaped space
        # costs nothing here.
        return found

    def unfold(text: str) -> str:
        return text.replace(SHELL_ESCAPED_SPACE_FOLD, SHELL_ESCAPED_SPACE)

    def keep(value: str, lead: str, after_flag: str, raw: str = "") -> None:
        # `value` is the value as its rule reads it; `raw` is the value as the
        # command spells it, given where the rule read it without its quotes.
        if len(found) >= MAX_AT_FOLD_FLAG_VALUES:
            return
        read = unfold(value)
        if not read or read.startswith(REDACTED_MARKER_PREFIX) or read in SHELL_OPERATOR_WORDS:
            return
        raw = raw or value
        leads = (unfold(lead), REDACTED_SECRET_MARKER + unfold(after_flag))
        spellings = [(one + spelled, len(one)) for spelled in dict.fromkeys((read, unfold(raw))) for one in leads]
        # The redactor's value ends at the first such place in the lead, or
        # where the value starts with one; its marker stands in front of the rest.
        end = REDACTOR_BARE_VALUE_END_RE.search(lead + raw[:REDACTOR_BARE_VALUE_END_MAX_LEN])
        if end and end.start() <= len(lead) and VALUE_CLOSING_PUNCTUATION_RE.sub("", raw):
            rest = REDACTED_SECRET_MARKER + unfold(lead[end.start() :])
            spellings.append((rest + unfold(raw), len(rest)))
        found.append(tuple(spellings))

    for match in CLI_LONG_FLAG_AT_FOLD_RE.finditer(folded):
        unquoted = unquote_token(match.group("val"))
        if (
            not unquoted.startswith(CLI_FLAG_LEAD_CHAR)
            and cli_flag_is_sensitive(redactor, match.group("flag"))
            and redactor._is_credential_value(unquoted)
        ):
            flag_word = match.group("prefix")[len(SHELL_ESCAPED_SPACE_FOLD) :] + match.group("flag")
            keep(match.group("val"), flag_word + match.group("sep"), match.group("sep"))

    def read_userpass(segment: "re.Match[str]", source: str) -> str:
        for match in CLI_USERPASS_ARG_AT_FOLD_RE.finditer(source[segment.start() : segment.end()]):
            quote = match.group("quote") or ""
            raw = match.group("qval") if quote else match.group("val")
            val = raw if quote else unquote_token(raw)
            if not val.startswith(CLI_FLAG_LEAD_CHAR) and redactor._is_credential_value(val):
                prefix = match.group("prefix")[len(SHELL_ESCAPED_SPACE_FOLD) :]
                flag_word = prefix.rstrip(INLINE_WHITESPACE + EQUALS_SEPARATOR)
                user = quote + (match.group("quser") if quote else match.group("user"))
                keep(val, prefix + user, prefix[len(flag_word) :] + user, raw)
        return source[segment.start() : segment.end()]

    def read_short_p(match: "re.Match[str]", source: str) -> str:
        raw = source[match.start("val") : match.end("val")]
        unquoted = unquote_token(raw)
        if not unquoted.startswith(CLI_FLAG_LEAD_CHAR) and redactor._is_credential_value(unquoted):
            mark = source.rfind(SHELL_ESCAPED_SPACE_FOLD, match.start(), match.start("val"))
            lead = source[mark + len(SHELL_ESCAPED_SPACE_FOLD) : match.start("val")]
            keep(raw, lead, lead[SHORT_P_FLAG_WORD_LEN:])
        return source[match.start() : match.end()]

    sub_shell_segments(CLI_USERPASS_FLAG_RE, folded, read_userpass)
    sub_shell_segments(CLI_SHORT_P_AT_FOLD_RE, folded, read_short_p)
    return found


def mask_served_values(text: str, values: Sequence[tuple[tuple[str, int], ...]]) -> str:
    """`text` with the value of each spelling in `values` (see
    `at_fold_flag_secrets`) replaced by the secret marker where the spelling
    ends a word: the value after its flag, not the same string elsewhere in
    the command; more masks only. Where places overlap (a value that holds
    the flag word of the next value), one marker stands for all of them,
    from the first value's start to the last place's end. Each spelling is
    searched for as plain text, in one pass, so the cost is linear in
    `text` (see `SERVED_OVERLAP_SEARCH_CHARS_PER_TEXT_CHAR`)."""
    value_at_by_spelling: dict[str, int] = {}
    for spellings in values[:MAX_AT_FOLD_FLAG_VALUES]:
        for served, value_at in spellings:
            # Two values with one served spelling: the one that masks more.
            value_at_by_spelling[served] = min(value_at, value_at_by_spelling.get(served, value_at))
    places: list[tuple[int, int, int]] = []
    overlap_chars = SERVED_OVERLAP_SEARCH_MIN_CHARS + SERVED_OVERLAP_SEARCH_CHARS_PER_TEXT_CHAR * len(text)
    for served, value_at in value_at_by_spelling.items():
        quoted = served.endswith(SHELL_QUOTE_CHARS)
        start = text.find(served)
        while start >= 0:
            end = start + len(served)
            if quoted or SERVED_VALUE_END_RE.match(text, end):
                places.append((start, end, start + value_at))
            following = text.find(served, start + 1)
            if 0 <= following < end:
                if overlap_chars >= len(served):
                    overlap_chars -= len(served)
                else:
                    following = text.find(served, end)
            start = following
    if not places:
        return text
    places.sort()
    pieces: list[str] = []
    done = 0
    _, end, value_at = places[0]
    for next_start, next_end, next_value_at in places[1:]:
        if next_start < end:
            end = max(end, next_end)
            value_at = min(value_at, next_value_at)
            continue
        pieces += (text[done:value_at], REDACTED_SECRET_MARKER)
        done = end
        end, value_at = next_end, next_value_at
    pieces += (text[done:value_at], REDACTED_SECRET_MARKER, text[end:])
    return "".join(pieces)


def as_json_structure(text: str) -> Any:
    """The JSON object or array that `text` is, or `None` for text that is not one.

    Raises `RecursionError` where the parser gives up for the depth. A caller
    must not read that as "not a document": the text rules alone are a weaker
    rule than a less deep document gets, which is withheld when the walk over
    it reaches the recursion limit. `scrub_step_text` withholds the step on
    the error, and `is_secret_read_tool_call` counts it as a secret read.
    """
    if text.lstrip()[:1] not in JSON_STRUCTURE_OPENERS:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def is_base64_encoded_secret_value(v: str) -> bool:
    if len(v) < BASE64_SECRET_VALUE_MIN_CHARS or len(v) % BASE64_QUANTUM_CHARS != 0 or BASE64_SECRET_VALUE_RE.fullmatch(v) is None:
        return False
    try:
        raw = base64.b64decode(v, validate=True)
    except ValueError:
        return False
    if not raw:
        return False
    try:
        decoded_text = raw.decode(BASE64_DECODED_TEXT_ENCODING)
    except UnicodeDecodeError:
        return v.endswith(BASE64_PADDING_CHAR)
    return all(ch.isprintable() or ch in BASE64_DECODED_TEXT_WHITESPACE for ch in decoded_text)


def is_flat_base64_secret_map(redactor: Any, value: Dict[Any, Any]) -> bool:
    if not value:
        return False
    has_long_or_sensitive = False
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            return False
        if not is_base64_encoded_secret_value(v):
            return False
        if len(v) >= FLAT_BASE64_LONG_VALUE_MIN_CHARS or named_value_is_sensitive(redactor, k):
            has_long_or_sensitive = True
    return has_long_or_sensitive


def supplement_redact(
    redactor: Any,
    value: Any,
    key: Optional[str] = None,
    *,
    is_tool_result: bool = False,
    parent_is_manifest: bool = False,
    value_span: str = VALUE_SPAN_TOKEN,
    shell_keys: Sequence[str] = (),
    line_keys: Sequence[str] = (),
) -> Any:
    """The supplement over a value: text rules on a string, by-shape blanking on a
    mapping, recursion through the rest. `value_span` is how far an unquoted
    value reaches in a string (`VALUE_SPAN_*`); a string under a key in
    `shell_keys` is a shell command and one under a key in `line_keys` is a
    text file, whatever `value_span` says."""
    if isinstance(value, str):
        if key in shell_keys:
            span = VALUE_SPAN_SHELL
        elif key in line_keys:
            span = VALUE_SPAN_LINE
        else:
            span = value_span
        nested = as_json_structure(value)
        if nested is not None:
            return json.dumps(
                supplement_redact(
                    redactor,
                    nested,
                    key=None,
                    is_tool_result=is_tool_result,
                    value_span=span,
                    shell_keys=shell_keys,
                    line_keys=line_keys,
                )
            )
        if is_tool_result and JSON_OBJECT_OPEN in value and JSON_OBJECT_CLOSE in value:

            def _scrub_inline_obj(m: "re.Match[str]") -> str:
                obj = as_json_structure(m.group(0))
                if isinstance(obj, dict) and is_flat_base64_secret_map(redactor, obj):
                    return json.dumps(
                        {
                            k: REDACTED_SECRET_MARKER if isinstance(v, str) else v
                            for k, v in obj.items()
                        }
                    )
                return m.group(0)

            value = INLINE_JSON_OBJECT_RE.sub(_scrub_inline_obj, value)
        text = redactor.mask_private_keys(value)
        text = UNTERMINATED_PRIVATE_KEY_RE.sub(REDACTED_PRIVATE_KEY_MARKER, text)
        text = URL_USERINFO_RE.sub(lambda m: m.group(1) + REDACTED_SECRET_MARKER, text)
        return blank_named_values(redactor, scrub_secret_blocks(redactor, text), span)
    if isinstance(value, dict):
        # A manifest's `data`/`stringData` mapping is blanked by shape,
        # whatever its kind, as the text forms are; so is a `data` map of
        # base64 strings with no manifest round it.
        if (
            key == MANIFEST_STRING_DATA_KEY
            or (key == MANIFEST_DATA_KEY and parent_is_manifest)
            or (key in (MANIFEST_DATA_KEY, MANIFEST_STRING_DATA_KEY) and is_flat_base64_secret_map(redactor, value))
            or (is_tool_result and key is None and is_flat_base64_secret_map(redactor, value))
        ):
            return {
                k: REDACTED_SECRET_MARKER
                if isinstance(v, str)
                else supplement_redact(
                    redactor,
                    v,
                    str(k),
                    is_tool_result=is_tool_result,
                    value_span=value_span,
                    shell_keys=shell_keys,
                    line_keys=line_keys,
                )
                for k, v in value.items()
            }
        is_manifest = any(marker in value for marker in MANIFEST_MARKER_KEYS)
        env_name = value.get(ENV_NAME_KEY)
        is_cred_env = isinstance(env_name, str) and named_value_is_sensitive(redactor, env_name)
        return {
            k: (
                REDACTED_SECRET_MARKER
                if isinstance(v, str)
                and ((is_cred_env and k == ENV_VALUE_KEY) or dict_key_needs_supplement(redactor, str(k)))
                and redactor._is_credential_value(v.strip())
                else supplement_redact(
                    redactor,
                    v,
                    str(k),
                    is_tool_result=is_tool_result,
                    parent_is_manifest=is_manifest,
                    value_span=value_span,
                    shell_keys=shell_keys,
                    line_keys=line_keys,
                )
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            supplement_redact(
                redactor,
                v,
                is_tool_result=is_tool_result,
                value_span=value_span,
                shell_keys=shell_keys,
                line_keys=line_keys,
            )
            for v in value
        ]
    return value


def _fold_line_breaks(command: str, masking: bool) -> str:
    """``command`` with each backslash run before a line break folded, in one pass: an odd run
    before an LF loses its last backslash and the LF, and the indentation after it stays as the
    blank between words; with ``masking``, an even run or a run before CRLF also loses its last
    backslash, the break and the indentation, which become ``SHELL_MASK_JOIN``."""
    if SHELL_ESCAPE not in command or LINE_BREAK not in command:
        return command
    out: list[str] = []
    i, n = 0, len(command)
    while i < n:
        slash = command.find(SHELL_ESCAPE, i)
        if slash < 0:
            out.append(command[i:])
            break
        if slash > i:
            out.append(command[i:slash])
        j = slash
        while j < n and command[j] == SHELL_ESCAPE:
            j += 1
        run = j - slash
        if command.startswith(LINE_BREAK, j) and run % 2:
            out.append(SHELL_ESCAPE * (run - 1))
            i = j + len(LINE_BREAK)
        elif masking and (command.startswith(LINE_BREAK, j) or command.startswith(SHELL_CRLF, j)):
            k = j + (len(LINE_BREAK) if command.startswith(LINE_BREAK, j) else len(SHELL_CRLF))
            while k < n and command[k] in SHELL_INDENT_CHARS:
                k += 1
            out.append(SHELL_ESCAPE * (run - 1) + SHELL_MASK_JOIN)
            i = k
        else:
            out.append(SHELL_ESCAPE * run)
            i = j
    return "".join(out)


def fold_shell_continuations(command: str) -> str:
    """``command`` with each backslash-newline continuation removed, as the shell
    removes it: ``kube\\<newline>ctl`` is one word, and the indentation after a
    continuation stays as the blank between words. An escaped backslash before
    a newline is not a continuation."""
    return _fold_line_breaks(command, masking=False)


def fold_shell_command(command: str) -> str:
    """A command as the credential rules read it: a backslash-newline
    continuation joined to its line (an even run or a CRLF joined with a space,
    see `_fold_line_breaks`), and every escaped space folded to one token
    character (`SHELL_ESCAPED_SPACE_FOLD`, unfolded by `blank_named_values`),
    also after an even backslash run; the CLI flag rules read a flag after
    the mark as a new word in a second pass (`SHELL_ESCAPED_SPACE`)."""
    return _fold_line_breaks(command, masking=True).replace(SHELL_ESCAPED_SPACE, SHELL_ESCAPED_SPACE_FOLD)


def scrub_step_text(redactor: Any, kind: str, text: str, withheld: str) -> str:
    """Scrub one worker step's text: `redactor.redact` first, then the supplement
    (and, for a tool call, the flag values read before the redactor, masked last).

    `kind` is the step kind (`thinking`, `tool_call`, `tool_result`, `reply`);
    a `tool_call` has its command's shell continuations and escaped spaces
    folded first and the command read as a shell line (`VALUE_SPAN_SHELL`,
    its later lines as text), its file-content arguments (`TEXT_ARG_KEYS`)
    read as text and its other arguments as prose; a `tool_result` takes the
    inline-object rule and the rest-of-line mask (`VALUE_SPAN_LINE`); a reply
    keeps the first-token mask. Returns `withheld` for every kind when
    `redactor` is `None`, or when the text, or a string value in it that the
    walk parses, is a JSON document too deep to parse or too deep to walk, or
    when an inline object in a tool result's line is too deep to parse. (A
    string value that a rule masks whole is masked, not parsed.) Text that
    the parser gives up on for its depth is withheld too, document or not. So
    an unscrubbable step is never served as written.
    """
    if redactor is None:
        return withheld
    is_call = kind == STEP_KIND_TOOL_CALL
    is_result = kind == STEP_KIND_TOOL_RESULT
    value_span = VALUE_SPAN_LINE if is_result else VALUE_SPAN_TOKEN
    shell_keys = COMMAND_ARG_KEYS if is_call else ()
    line_keys = TEXT_ARG_KEYS if is_call else ()
    flag_secrets: list[tuple[tuple[str, int], ...]] = []
    try:
        parsed = as_json_structure(text)
        if is_call:
            # Fold a shell line continuation and an escaped space once, here,
            # so every line-bounded CLI rule below (`-u user:pass`, `-p pass`,
            # `--password pass`) reads the command the shell would run and an
            # escaped-space value is one token; `as_json_structure` returns a
            # fresh object, so the fold does not touch the row.
            # The values a flag after the escaped-space mark carries are
            # read here (`at_fold_flag_secrets`), before the redactor can take
            # the flag into a key-value value, and masked after the pipeline
            # where they still follow their flag (`mask_served_values`).
            if isinstance(parsed, dict):
                for arg_key in COMMAND_ARG_KEYS:
                    if isinstance(parsed.get(arg_key), str):
                        parsed[arg_key] = fold_shell_command(parsed[arg_key])
                        flag_secrets += at_fold_flag_secrets(redactor, parsed[arg_key])
            elif parsed is None:
                text = fold_shell_command(text)
                flag_secrets += at_fold_flag_secrets(redactor, text)
        if parsed is not None:
            served = supplement_redact(
                redactor,
                redactor.redact(parsed),
                is_tool_result=is_result,
                value_span=value_span,
                shell_keys=shell_keys,
                line_keys=line_keys,
            )
            if flag_secrets and isinstance(served, dict):
                for arg_key in COMMAND_ARG_KEYS:
                    if isinstance(served.get(arg_key), str):
                        served[arg_key] = mask_served_values(served[arg_key], flag_secrets)
            return json.dumps(served)
        # A bare-string tool call is the shell line itself.
        return mask_served_values(
            str(
                supplement_redact(
                    redactor,
                    redactor.redact(text),
                    is_tool_result=is_result,
                    value_span=VALUE_SPAN_SHELL if is_call else value_span,
                )
            ),
            flag_secrets,
        )
    except RecursionError:
        return withheld

def split_shell_commands(command: str) -> List[str]:
    """Cut a shell line into its simple commands at an unquoted `;`, `&&`, `||`, `|`, `&` or newline.

    Quotes and backslash escapes are kept as written, so each command parses
    with `shlex` as the shell would parse it; a quote left open runs to the
    end and is the last command's to refuse. A `&` beside `<` or `>` is a
    redirect, not a separator.
    """
    commands: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == SHELL_ESCAPE and quote == SHELL_DOUBLE_QUOTE and i + 1 < len(command):
                current.append(command[i : i + 2])
                i += 2
                continue
            if ch == quote:
                quote = None
            current.append(ch)
            i += 1
            continue
        if ch == SHELL_ESCAPE and i + 1 < len(command):
            current.append(command[i : i + 2])
            i += 2
            continue
        if ch in SHELL_QUOTE_CHARS:
            quote = ch
            current.append(ch)
            i += 1
            continue
        if command[i : i + 2] in SHELL_TWO_CHAR_SEPARATORS:
            commands.append("".join(current))
            current = []
            i += 2
            continue
        beside_redirect = (i > 0 and command[i - 1] in SHELL_REDIRECT_CHARS) or command[i + 1 : i + 2] in SHELL_REDIRECT_CHARS
        if ch in SHELL_ONE_CHAR_SEPARATORS or (ch == SHELL_BACKGROUND and not beside_redirect):
            commands.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    commands.append("".join(current))
    return [c.strip() for c in commands if c.strip()]


def _is_kubectl_binary(token: str) -> bool:
    """Whether `token` is the binary itself (`kubectl`, `/usr/bin/kubectl`) rather than a word inside a script, a substitution or an assignment."""
    lowered = token.lower()
    if SHELL_ASSIGNMENT_RE.match(token):
        return False
    return lowered == KUBECTL_BINARY or lowered.endswith(PATH_SEPARATOR + KUBECTL_BINARY)


def _prefix_runs_the_command_as_given(tokens: Sequence[str]) -> bool:
    """Whether every token ahead of the binary is an assignment, a shell keyword, a plain wrapper, its flag or a number."""
    return all(
        SHELL_ASSIGNMENT_RE.match(token)
        or token in HARMLESS_COMMAND_PREFIX_WORDS
        or token.startswith(CLI_FLAG_LEAD_CHAR)
        or token.isdigit()
        for token in tokens
    )


def _holds_whitespace(token: str) -> bool:
    """Whether `token` was a quoted script: a shell word the parser kept whole around whitespace."""
    return any(ch.isspace() for ch in token)


def _kubectl_word_elsewhere_withholds(tokens: Sequence[str], start: int) -> bool:
    """Whether a token other than the binary at `start` carries the kubectl word in a form that withholds.

    A substitution (`$(kubectl …`, a backtick, `$KUBECTL`, `${KUBECTL}`) runs
    the binary where it cannot be read, anywhere on the command. Ahead of
    the binary, or when there is none, an assignment that stores the word
    (`k=kubectl`, `KUBECTL=/usr/bin/kubectl`) or any other one-word form
    withholds too. After the binary an assignment-shaped word is an argument
    (`-l app=kubectl`). A quoted script is not read here: the caller reads
    it as a line of its own.
    """
    for index, token in enumerate(tokens):
        if index == start or not KUBECTL_WORD_RE.search(token) or _holds_whitespace(token):
            continue
        if SHELL_SUBSTITUTION_RE.search(token):
            return True
        if index < start:
            return True
    return False


def is_kubectl_bare_secret_list(command: str) -> bool:
    """Whether `command` is provably a `kubectl get` of secrets that prints names, types and ages only.

    The grammar admits the verb, the secret resource, resource names, the
    list flags and the connection flags with their values, the boolean list
    flags and a redirect that prints nothing. Everything else, including an
    output flag in any spelling, a variable, a substitution, a second
    `kubectl` and a quoting error, is not the bare list, so an output form
    nobody named fails closed.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    binaries = [i for i, token in enumerate(tokens) if _is_kubectl_binary(token)]
    if len(binaries) != 1:
        return False
    start = binaries[0]
    if not _prefix_runs_the_command_as_given(tokens[:start]):
        return False
    if any(KUBECTL_WORD_RE.search(token) for i, token in enumerate(tokens) if i != start):
        return False
    if any(SHELL_UNSAFE_TOKEN_RE.search(token) for token in tokens if token not in HARMLESS_REDIRECT_TOKENS):
        return False
    saw_verb = saw_resource = expect_value = False
    for token in tokens[start + 1 :]:
        if token in HARMLESS_REDIRECT_TOKENS:
            continue
        if expect_value:
            expect_value = False
            continue
        flag, separator, value = token.partition(EQUALS_SEPARATOR)
        if flag in KUBECTL_LIST_VALUE_FLAGS:
            expect_value = not separator
            continue
        if flag in KUBECTL_LIST_BOOLEAN_FLAGS:
            if separator and value.lower() not in BOOLEAN_FLAG_VALUES:
                return False
            continue
        if len(token) > SHORT_FLAG_LENGTH and token[:SHORT_FLAG_LENGTH] in KUBECTL_LIST_SHORT_VALUE_FLAGS:
            continue
        if not saw_verb:
            if token != KUBECTL_GET_VERB:
                return False
            saw_verb = True
        elif not saw_resource:
            if not KUBECTL_SECRET_RESOURCE_RE.match(token):
                return False
            saw_resource = True
        elif not KUBECTL_RESOURCE_NAME_RE.match(token):
            return False
    return saw_verb and saw_resource and not expect_value


def kubectl_command_reads_a_secret(command: str) -> bool:
    """Whether one simple command that runs kubectl prints a secret's values, deciding closed where the resource cannot be told.

    The resources are the positionals after the verb: the first, and any
    later one in `TYPE/NAME` or comma-joined form (a plain later word is a
    name). A secret among them puts the whole command to the bare-list
    grammar; other kinds by name are not a secret read; no resource on the
    line (a file flag, stdin, a raw API path), a variable or substitution in
    a positional, a flag the reader does not know, a second `kubectl`, the
    word stored in a variable or run through one, a word ahead of the binary
    that may supply arguments (`xargs`), or a quoting error withholds. A
    quoted script on the command is not read here; the caller reads it as a
    line of its own.
    """
    if not KUBECTL_WORD_RE.search(command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return True
    binaries = [i for i, token in enumerate(tokens) if _is_kubectl_binary(token)]
    if len(binaries) > 1:
        return True
    start = binaries[0] if binaries else len(tokens)
    if _kubectl_word_elsewhere_withholds(tokens, start):
        return True
    if not binaries:
        return False
    verb: Optional[str] = None
    positionals: List[str] = []
    file_flag = flags_ended = False
    index = start + 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token in HARMLESS_REDIRECT_TOKENS:
            continue
        if token == END_OF_FLAGS and not flags_ended:
            flags_ended = True
            continue
        if not flags_ended and token.startswith(CLI_FLAG_LEAD_CHAR) and token != CLI_FLAG_LEAD_CHAR:
            flag, separator, _ = token.partition(EQUALS_SEPARATOR)
            short = token[:SHORT_FLAG_LENGTH]
            if flag in KUBECTL_FILE_FLAGS:
                file_flag = True
            if flag in KUBECTL_VALUE_FLAGS or flag in KUBECTL_FILE_FLAGS:
                if not separator:
                    index += 1
            elif flag in KUBECTL_BOOLEAN_FLAGS:
                pass
            elif len(token) > SHORT_FLAG_LENGTH and short in KUBECTL_SHORT_VALUE_FLAGS:
                file_flag = file_flag or short in KUBECTL_FILE_FLAGS
            else:
                return True
            continue
        if SHELL_UNSAFE_TOKEN_RE.search(token):
            return True
        if verb is None:
            verb = token
            if verb in KUBECTL_SECRET_PRINTING_VERBS:
                return True
            if verb != KUBECTL_GET_VERB:
                return False
            if not _prefix_runs_the_command_as_given(tokens[:start]):
                return True
            continue
        positionals.append(token)
    if verb != KUBECTL_GET_VERB:
        return False
    if not positionals or file_flag:
        return True
    kinds = positionals[0].split(KUBECTL_RESOURCE_SEPARATOR)
    for later in positionals[1:]:
        if PATH_SEPARATOR in later or KUBECTL_RESOURCE_SEPARATOR in later:
            kinds.extend(later.split(KUBECTL_RESOURCE_SEPARATOR))
    if not all(KUBECTL_RESOURCE_TOKEN_RE.match(kind) for kind in kinds):
        return True
    if not any(KUBECTL_SECRET_RESOURCE_RE.match(kind) for kind in kinds):
        return False
    return not is_kubectl_bare_secret_list(command)


def _quoted_scripts(command: str) -> List[str]:
    """The quoted scripts on one simple command: each shell word that holds whitespace (`sh -c '...'`, `--command 'kubectl ...'`)."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    return [token for token in tokens if _holds_whitespace(token)]


def _base_word(token: str) -> str:
    """A command word without its directory (`/usr/bin/env` is `env`)."""
    return token.rsplit(PATH_SEPARATOR, 1)[-1]


def _is_named_word(token: str, names: frozenset) -> bool:
    """Whether a word that may be an argument names one of `names`: the bare name, or a path to it in a `bin` directory."""
    if token in names:
        return True
    directory, separator, base = token.rpartition(PATH_SEPARATOR)
    return bool(separator) and base in names and directory.endswith(BINARY_DIRECTORY_SUFFIX)


def _is_flag_cluster_with(token: str, flag: str) -> bool:
    """Whether `token` is a cluster of short flags that holds `flag` (`-p`, `-px`)."""
    return bool(SHORT_FLAG_CLUSTER_RE.match(token)) and flag in token


def _is_environ_file(token: str) -> bool:
    """Whether a word names a file `environ`: bare, or as the end of a path."""
    return token == ENVIRON_FILE or token.endswith(ENVIRON_PATH_SUFFIX)


def _reads_process_environment(text: str) -> bool:
    """Whether `text` holds a path under `/proc` to a process's environment (see `PROC_PATH_RE`)."""
    for path in PROC_PATH_RE.finditer(text):
        if ENVIRON_FILE in path.group():
            return True
        names = [name for name in path.group().split(PATH_SEPARATOR) if name]
        if len(names) <= PROC_PROCESS_DEPTH or PROC_UNREADABLE_NAME_CHARS.isdisjoint(names[-1]):
            continue
        process = names[PROC_PROCESS_INDEX]
        if PROC_PROCESS_NAME_RE.match(process) or not PROC_UNREADABLE_NAME_CHARS.isdisjoint(process):
            return True
    return False


def _env_command_index(rest: Sequence[str]) -> Optional[int]:
    """Where the command behind `env` starts in the words after it; None when `env` has none and prints the environment."""
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in ENV_VALUE_FLAGS:
            index += FLAG_AND_VALUE_WIDTH
        elif token.startswith(OPTION_PREFIXES) or WORD_ASSIGNMENT_RE.match(token):
            index += 1
        else:
            return index
    return None


def _prints_variables(word: str, rest: Sequence[str]) -> bool:
    """Whether `printenv`, a declaring builtin or `set` with these words prints the environment or a credential-shaped variable."""
    names = [token for token in rest if not token.startswith(OPTION_PREFIXES)]
    # An assignment (`export NAME=value`) sets a variable and prints none.
    withheld_name = any(ENV_NAME_WITHHELD_RE.search(name) for name in names if EQUALS_SEPARATOR not in name)
    if word == PRINTENV_BINARY:
        return not names or withheld_name
    if word in DECLARING_BUILTINS:
        return not names or (withheld_name and any(_is_flag_cluster_with(token, DECLARATION_PRINT_FLAG) for token in rest))
    return word == SET_BUILTIN and not rest


def _gcloud_auth_is_served(after: Sequence[str]) -> bool:
    """Whether the words after `gcloud auth` name a subcommand that prints no token."""
    # A flag with no `=` may take the next word as its value, so the subcommand cannot be told.
    if after[:1] and after[0].startswith(OPTION_PREFIXES) and EQUALS_SEPARATOR not in after[0]:
        return False
    subcommand = [token for token in after if not token.startswith(OPTION_PREFIXES)]
    if subcommand[:1] == [GCLOUD_AUTH_SCOPE]:
        return bool(subcommand[1:2]) and subcommand[1] in GCLOUD_AUTH_SCOPE_SERVED
    return bool(subcommand[:1]) and subcommand[0] in GCLOUD_AUTH_SERVED


def _gcloud_prints_token(rest: Sequence[str]) -> bool:
    """Whether the words after `gcloud` run an `auth` subcommand not named as served.

    `auth` is the group only as the first word behind `gcloud`'s own flags,
    their values and a release track; behind another group's words it is a
    resource's name (`gcloud run services describe auth`).
    """
    after_flag = False
    for index, word in enumerate(rest):
        if word.startswith(OPTION_PREFIXES):
            after_flag = EQUALS_SEPARATOR not in word
        elif word == GCLOUD_AUTH_GROUP:
            return not _gcloud_auth_is_served(rest[index + 1 :])
        elif after_flag or word in GCLOUD_RELEASE_TRACKS:
            after_flag = False
        else:
            return False
    return False


def _runs_token_printer(paths: Sequence[Sequence[str]], words: Sequence[str], behind: int) -> bool:
    """Whether the words from `behind` on run one of a tool's token-printer paths (see `TOKEN_PRINTER_PATHS`)."""
    return any(tuple(words[start : start + len(path)]) == tuple(path) for start in _first_operands(words, behind) for path in paths)


def _code_prints_environment(code: str, environment_re: "re.Pattern[str]", served_before_re: "re.Pattern[str]") -> bool:
    """Whether inline code uses a language's whole environment (see `PYTHON_BINARY_RE`)."""
    for found in environment_re.finditer(code):
        if not served_before_re.search(code[max(0, found.start() - CODE_LOOKBACK_CHARS) : found.start()]):
            return True
    return False


def _python_code_prints_environment(code: str) -> bool:
    """Whether inline Python code uses its whole environment, under `os.environ` or under the name it imports from `os`."""
    if _code_prints_environment(code, PYTHON_ENVIRONMENT_RE, PYTHON_ENVIRONMENT_SERVED_BEFORE_RE):
        return True
    return bool(PYTHON_ENVIRONMENT_IMPORT_RE.search(code)) and _code_prints_environment(
        code, PYTHON_IMPORTED_ENVIRONMENT_RE, PYTHON_ENVIRONMENT_SERVED_BEFORE_RE
    )


def _inline_codes(rest: Sequence[str], flag_re: "re.Pattern[str]", long_flags: frozenset) -> List[str]:
    """The words after an interpreter that may be its inline code; none when no word is a code flag.

    Every word may be the code, and so may the text behind a code flag in one
    word with it (`-c'print(1)'` is the word `-cprint(1)`).
    """
    flags = [flag_re.match(word) for word in rest]
    if not any(flags) and not any(word.partition(EQUALS_SEPARATOR)[0] in long_flags for word in rest):
        return []
    return [*rest, *(word[flag.end() :] for word, flag in zip(rest, flags) if flag)]


def _interpreter_prints_environment(base: str, rest: Sequence[str]) -> bool:
    """Whether an interpreter's inline code, among the words after it, prints its whole environment."""
    if PYTHON_BINARY_RE.match(base):
        return any(_python_code_prints_environment(code) for code in _inline_codes(rest, PYTHON_CODE_FLAG_RE, frozenset()))
    if base in NODE_BINARIES:
        return any(
            _code_prints_environment(code, NODE_ENVIRONMENT_RE, NODE_ENVIRONMENT_SERVED_BEFORE_RE)
            for code in _inline_codes(rest, NODE_CODE_FLAG_RE, NODE_CODE_LONG_FLAGS)
        )
    return False


def _flag_values(words: Sequence[str], flag: str) -> List[str]:
    """The values of `flag` among `words`: `flag=value`, and the word behind a bare `flag`."""
    joined = flag + EQUALS_SEPARATOR
    values = [word[len(joined) :] for word in words if word.startswith(joined)]
    return values + [words[index + 1] for index, word in enumerate(words[:-1]) if word == flag]


def _first_operands(words: Sequence[str], start: int) -> List[int]:
    """Where the first operand at or after `start` may stand: the first word that is no option, number or assignment.

    A word right after an option may be that option's value, so it is one
    place and the scan goes on to the word behind it.
    """
    found: List[int] = []
    after_option = False
    for index in range(start, len(words)):
        token = words[index]
        if token.startswith(OPTION_PREFIXES):
            after_option = True
        elif WORD_ASSIGNMENT_RE.match(token) or PREFIX_NUMBER_RE.match(token):
            after_option = False
        else:
            found.append(index)
            if not after_option:
                break
            after_option = False
    return found


def _token_printer_behind_its_group(words: Sequence[str]) -> bool:
    """Whether a gcloud token printer stands behind its group word.

    One pass: it keeps the group words met so far. A copy of the words
    ahead of each printer made the read quadratic on a command that repeats
    a printer word.
    """
    groups_ahead = set()
    for word in words:
        if word in GCLOUD_TOKEN_PRINTERS and GCLOUD_TOKEN_PRINTER_GROUPS[word] in groups_ahead:
            return True
        if word in GCLOUD_TOKEN_PRINTER_GROUP_WORDS:
            groups_ahead.add(word)
    return False


def _words_print_token_or_environment(words: Sequence[str], depth: int, budget: List[int]) -> bool:
    """Whether one command's words print a token or the environment."""
    words = list(words)
    if words[:1] == [FUNCTION_KEYWORD]:
        words = words[FUNCTION_HEAD_WIDTH:]
    if not words:
        return False
    if any(word.endswith(ENVIRON_PATH_SUFFIX) for word in words):
        return True
    if _token_printer_behind_its_group(words):
        return True
    steps = 0
    starts, read = [(0, False)], set()
    while starts:
        start, stdin_arguments = starts.pop()
        while start < len(words) and WORD_ASSIGNMENT_RE.match(words[start]):
            start += 1
        if start >= len(words) or start in read:
            continue
        read.add(start)
        base = _base_word(words[start])
        if base not in COMMAND_READING_WORDS and not PYTHON_BINARY_RE.match(base):
            continue
        steps += len(words) - start
        if steps > MAX_READ_STEPS:
            return any(_is_named_word(word, WALK_LIMIT_COMMAND_WORDS) or PYTHON_BINARY_RE.match(_base_word(word)) for word in words)
        behind = start + 1
        rest = words[behind:]
        if base in TOKEN_PRINTER_PATHS and _runs_token_printer(TOKEN_PRINTER_PATHS[base], words, behind):
            return True
        if _interpreter_prints_environment(base, rest):
            return True
        if base in SCRIPT_FLAG_WORDS:
            script_flag = next((index for index, word in enumerate(rest) if _is_flag_cluster_with(word, SHELL_SCRIPT_FLAG)), None)
            if script_flag is not None:
                if any(_script_word_prints(words[index], depth, budget) for index in _first_operands(words, behind + script_flag + 1)):
                    return True
                if base in SHELL_BINARIES:
                    continue
            if any(_script_value_prints(script, depth, budget) for script in _flag_values(rest, SCRIPT_LONG_FLAG)):
                return True
        if base == GCLOUD_BINARY:
            if _gcloud_prints_token(rest):
                return True
            if GCLOUD_SSH_COMMAND in rest:
                if END_OF_FLAGS in rest:
                    starts.append((behind + rest.index(END_OF_FLAGS) + 1, False))
                if any(_script_value_prints(script, depth, budget) for script in _flag_values(rest, SCRIPT_LONG_FLAG)):
                    return True
        elif base == ENV_BINARY:
            command = _env_command_index(rest)
            if command is None:
                return True
            starts.append((behind + command, stdin_arguments))
        elif base in ENVIRONMENT_DUMP_WORDS:
            if (stdin_arguments and base == PRINTENV_BINARY) or _prints_variables(base, rest):
                return True
        elif base in FILE_READER_WORDS:
            if any(_is_environ_file(word) for word in rest):
                return True
        elif base in REMOTE_COMMAND_WORDS or base in OPERAND_COMMAND_WORDS:
            named_among = rest
            if END_OF_FLAGS in rest:
                dashes = rest.index(END_OF_FLAGS)
                starts.append((behind + dashes + 1, False))
                if base in OPERAND_COMMAND_WORDS and all(word.startswith(OPTION_PREFIXES) for word in rest[:dashes]):
                    starts.append((behind + dashes + OPERAND_AND_COMMAND_WIDTH, False))
                named_among = rest[:dashes]
            if base in OPERAND_COMMAND_WORDS or not REMOTE_COMMAND_VERBS.isdisjoint(rest):
                starts.extend(
                    (behind + index, False)
                    for index, word in enumerate(named_among)
                    if _is_named_word(word, REMOTE_NAMED_COMMAND_WORDS) or PYTHON_BINARY_RE.match(_base_word(word))
                )
        elif base == EVAL_BUILTIN:
            if _quoted_script_prints(EVAL_WORD_JOIN.join(rest), depth, budget):
                return True
        elif base == TRAP_BUILTIN:
            if any(_script_word_prints(words[index], depth, budget) for index in _first_operands(words, behind)):
                return True
        elif base == FIND_BINARY:
            starts.extend((behind + index + 1, False) for index, word in enumerate(rest) if word in FIND_COMMAND_FLAGS)
            # The command behind `-exec` ends at the `;` word (`find . -exec env \;` runs a bare `env`),
            # so each command is also read by itself. The shell reader gives that word; the first read never does.
            for index, word in enumerate(rest):
                if word in FIND_COMMAND_FLAGS and FIND_COMMAND_END in rest[index + 1 :]:
                    command = rest[index + 1 : rest.index(FIND_COMMAND_END, index + 1)]
                    budget[MARKS_BUDGET] -= READ_COST_CHARS * len(command)
                    if budget[MARKS_BUDGET] < 0 or _words_print_token_or_environment(command, depth, budget):
                        return True
        elif base == COMMAND_BUILTIN and rest[:1] and rest[0] in COMMAND_LOOKUP_FLAGS:
            continue
        elif base in COMMAND_PREFIX_WORDS:
            stdin_next = stdin_arguments or base in STDIN_ARGUMENT_WORDS
            starts.extend((index, stdin_next) for index in _first_operands(words, behind))
    return False


def _holds_print_fragment(text: str) -> bool:
    """Whether `text` holds a fragment of a word this rule withholds on (see `TOKEN_OR_ENVIRONMENT_FRAGMENTS`)."""
    unquoted = text.translate(SHELL_QUOTING_CHARS_REMOVED)
    return any(fragment in unquoted for fragment in TOKEN_OR_ENVIRONMENT_FRAGMENTS)


def _script_word_prints(script: str, depth: int, budget: List[int]) -> bool:
    """Whether a script given as one word prints a token or the environment.

    A script of several words is a quoted script, which its command's words
    hand to `_quoted_script_prints`. Past the nesting limit a script is not
    read, and it withholds.
    """
    if _holds_whitespace(script):
        return False
    script = SCRIPT_ESCAPED_SUBSTITUTION_RE.sub(SCRIPT_ESCAPED_SUBSTITUTION_REPLACEMENT, script)
    return depth >= MAX_NESTED_COMMAND_DEPTH or _text_prints_token_or_environment(script, depth + 1, budget)


def _quoted_script_prints(script: str, depth: int, budget: List[int]) -> bool:
    """Whether a quoted script of several words, read as a script of its own, prints a token or the environment."""
    script = SCRIPT_ESCAPED_SUBSTITUTION_RE.sub(SCRIPT_ESCAPED_SUBSTITUTION_REPLACEMENT, script)
    return depth >= MAX_NESTED_COMMAND_DEPTH or script_prints_token_or_environment(script, depth + 1, budget)


def _is_quoted_script(word: str) -> bool:
    """Whether a shell word can be a quoted script: it holds a blank, a shell operator or a backtick, which only quotes keep in one word."""
    return _holds_whitespace(word) or SHELL_BACKTICK in word or not SHELL_PUNCTUATION_CHARS.isdisjoint(word)


def _script_value_prints(script: str, depth: int, budget: List[int]) -> bool:
    """Whether a script that is one argument, of one word or several, prints a token or the environment."""
    return _quoted_script_prints(script, depth, budget) if _holds_whitespace(script) else _script_word_prints(script, depth, budget)


def _shell_marks(text: str) -> Iterator[Tuple[int, int, str, Optional[str]]]:
    """Each comment, backtick and `$(` of `text`: its start, its end, its mark, and the quote it stands in (None, `'` or `"`).

    A comment runs to the end of its line, continuation or not, and nothing
    inside one is a mark: an apostrophe in a comment opens no quote. `text`
    is the line before its continuations are folded; a continuation joins
    the characters on its two sides, so a `#` behind one starts a word only
    when the character ahead of the continuation ends one.
    """
    quote: Optional[str] = None
    comment_end = 0
    # The last continuation (a backslash and a line break): where it, or the run of them it ends, starts, and where it ends.
    continuation_start = continuation_end = -1
    for found in SHELL_MARK_RE.finditer(text):
        start, mark = found.start(), found.group()
        if start < comment_end:
            continue
        if mark[0] == SHELL_ESCAPE_CHAR:
            # Inside single quotes a backslash is a plain character, so the quote behind it closes them.
            if quote == SHELL_SINGLE_QUOTE:
                if mark[-1] == SHELL_SINGLE_QUOTE:
                    quote = None
            elif mark[-1] == LINE_BREAK:
                continuation_start = continuation_start if start == continuation_end else start
                continuation_end = found.end()
        elif mark in SHELL_QUOTE_CHARS:
            if quote is None:
                quote = mark
            elif quote == mark:
                quote = None
        elif mark != SHELL_COMMENT_CHAR:
            yield start, found.end(), mark, quote
        elif quote is None and _starts_a_word(text, continuation_start if start == continuation_end else start):
            line_end = text.find(LINE_BREAK, start)
            comment_end = len(text) if line_end < 0 else line_end
            yield start, comment_end, mark, quote


def _starts_a_word(text: str, index: int) -> bool:
    """Whether the character at `index` is the first of a shell word: the text starts there, or a blank or an operator stands ahead of it."""
    return index == 0 or text[index - 1] in COMMENT_LEAD_CHARS


def _rewritten(text: str, replaced: Sequence[Tuple[int, int, str]]) -> str:
    """`text` with each (start, end, replacement) of `replaced`, in order, written in."""
    pieces: List[str] = []
    kept = 0
    for start, end, replacement in replaced:
        pieces.extend((text[kept:start], replacement))
        kept = end
    pieces.append(text[kept:])
    return "".join(pieces) if replaced else text


def strip_shell_comments(text: str) -> str:
    """`text` without its shell comments: a `#` that starts a word outside quotes, to the end of its line."""
    return _rewritten(text, [(start, end, "") for start, end, mark, _ in _shell_marks(text) if mark == SHELL_COMMENT_CHAR])


def _backticks_as_substitutions(text: str) -> str:
    """`text` with each backtick pair outside single quotes written as `$( ... )`."""
    replaced: List[Tuple[int, int, str]] = []
    for start, end, mark, quote in _shell_marks(text):
        if mark == SHELL_BACKTICK and quote != SHELL_SINGLE_QUOTE:
            replaced.append((start, end, BACKTICK_CLOSES if len(replaced) % 2 else BACKTICK_OPENS))
    return _rewritten(text, replaced)


def _substitution_texts(text: str) -> Optional[List[str]]:
    """The text inside each `$(` outside single quotes, to the `)` that closes it; None when the line holds more than the limit.

    The `)` is the one that balances the parentheses behind the `$(`
    (`$(gcloud --format='value(token)' auth print-access-token)`); with none,
    the text runs to the end.
    """
    texts: List[str] = []
    for _, end, mark, quote in _shell_marks(text):
        if mark != SUBSTITUTION_OPEN or quote == SHELL_SINGLE_QUOTE:
            continue
        if len(texts) >= MAX_READ_SUBSTITUTIONS:
            return None
        close, depth = len(text), 1
        for paren in PARENTHESIS_RE.finditer(text, end):
            depth += 1 if paren.group() == SUBSHELL_OPEN else -1
            if not depth:
                close = paren.start()
                break
        texts.append(text[end:close])
    return texts


def _unsplit_text_prints(text: str) -> bool:
    """Whether text the rule cannot read as words holds a dump, a token printer or an environment name (see `UNSPLIT_LINE_RE`)."""
    if UNSPLIT_LINE_RE.search(text):
        return True
    if any(tool_re.search(text) and path_re.search(text) for tool_re, path_re in UNSPLIT_PRINTER_RES):
        return True
    # The same patterns as the word walk's, so that the two cannot know different spellings.
    return _python_code_prints_environment(text) or _code_prints_environment(text, NODE_ENVIRONMENT_RE, NODE_ENVIRONMENT_SERVED_BEFORE_RE)


def _line_prints_token_or_environment(text: str, depth: int, budget: List[int]) -> bool:
    """Whether a shell line, read as words and operators, holds a command that prints a token or the environment."""
    budget[0] -= len(text) + READ_COST_CHARS
    if budget[0] < 0:
        return True
    # A backslash that ends the text escapes nothing the lexer can read: the split took the blank behind it off.
    if (len(text) - len(text.rstrip(SHELL_ESCAPE_CHAR))) % 2:
        text = text[: -len(SHELL_ESCAPE_CHAR)]
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # A `#` inside a word is no comment; the caller took the comments off.
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        # An unclosed quote, as an apostrophe in a heredoc's prose leaves one: each line is read by itself.
        lines = [line for line in text.split(LINE_BREAK) if _holds_print_fragment(line)] if LINE_BREAK in text else []
        if lines and len(lines) <= MAX_READ_LINES:
            return any(_text_prints_token_or_environment(line, depth, budget) for line in lines)
        return _unsplit_text_prints(text)
    segment: List[str] = []
    here_strings: List[str] = []
    foreign = False
    prefix_only = True
    # The redirection operator whose target the next word is.
    redirect: Optional[str] = None
    for token in [*tokens, SHELL_COMMAND_END]:
        if not token or not SHELL_PUNCTUATION_CHARS.issuperset(token):
            # A word that spans lines is read as a script of its own, whatever its command: an
            # apostrophe in a heredoc's prose can pair with a later quote and make commands one word.
            if LINE_BREAK in token and depth < MAX_NESTED_COMMAND_DEPTH and script_prints_token_or_environment(token, depth + 1, budget):
                return True
            if redirect is None:
                segment.append(token)
                prefix_only = prefix_only and token in HARMLESS_COMMAND_PREFIX_WORDS
            elif redirect.endswith(HERE_STRING_OPERATOR):
                here_strings.append(token)
            elif SHELL_INPUT_REDIRECT_CHAR in redirect and _is_environ_file(token):
                return True
            redirect = None
            continue
        if token.startswith(SUBSHELL_OPEN) and segment and not segment[-1].endswith(SHELL_EXPANSION):
            # A `(` behind a word opens no command. Behind shell keywords the words go on (`if (env); then`);
            # behind another word this is no shell command but another language's call, a function's
            # head or prose (`print(set())`, `seen | set()`, `f() { ...; }`), and its words are not read.
            foreign = foreign or not prefix_only
            if token == SUBSHELL_OPEN:
                continue
        redirects = SUBSHELL_OPEN not in token and not REDIRECT_OPERATOR_CHARS.isdisjoint(token)
        if redirects:
            # A redirection goes off with its file descriptor and its target.
            if segment and segment[-1].isdigit():
                segment.pop()
            redirect = token
            if SHELL_COMMAND_END not in token:
                continue
        if not foreign:
            if _words_print_token_or_environment(segment, depth, budget):
                return True
            # A shell reads a here-string as its script (`bash <<< env`).
            if any(_base_word(word) in SHELL_BINARIES for word in segment) and any(_script_word_prints(script, depth, budget) for script in here_strings):
                return True
            # A quoted argument on one line is a script where a word on the command runs one.
            if any(_base_word(word) in SCRIPT_RUNNING_WORDS for word in segment):
                if any(_script_value_prints(word, depth, budget) for word in (*segment, *here_strings) if _is_quoted_script(word) and LINE_BREAK not in word):
                    return True
        foreign, prefix_only, segment, here_strings = False, True, [], []
        redirect = token if redirects else None
    return False


def _text_prints_token_or_environment(text: str, depth: int, budget: List[int]) -> bool:
    """Whether one command's text prints a token or the environment: its words, then each substitution by itself."""
    text = _backticks_as_substitutions(text)
    if _line_prints_token_or_environment(text, depth, budget):
        return True
    # A `$(...)` runs inside double quotes too, where the line's words do not show it.
    substitutions = _substitution_texts(text)
    if substitutions is None:
        return _unsplit_text_prints(text)
    for inner in substitutions:
        if len(inner) > MAX_READ_SUBSTITUTION_CHARS:
            if _unsplit_text_prints(inner):
                return True
        elif _line_prints_token_or_environment(inner, depth, budget):
            return True
    return False


def _first_read_prints(script: str, depth: int, budget: Optional[List[int]] = None) -> bool:
    """Whether a shell script holds a command that prints the caller's token or its environment (see `GCLOUD_BINARY`).

    The script is a tool call's line, or a quoted argument that a word on
    its command runs as a script. It is read without its comments: a comment
    hides no command (`env # all of it`), and an apostrophe in one would
    join the lines behind it into one quoted word.
    """
    may_print = _holds_print_fragment(script)
    if not may_print and PROC_DIRECTORY not in script.translate(SHELL_QUOTING_CHARS_REMOVED):
        return False
    if budget is None:
        budget = [MAX_READ_CHARS_FACTOR * len(script) + MAX_READ_CHARS_FLOOR]
    budget[0] -= len(script)
    if budget[0] < 0:
        return True
    # A comment ends at its line's end even behind a backslash, so the comments go off before the continuations fold.
    folded = fold_shell_continuations(strip_shell_comments(script))
    if _reads_process_environment(folded):
        return True
    return may_print and any(_text_prints_token_or_environment(simple, depth, budget) for simple in split_shell_commands(folded) if _holds_print_fragment(simple))


def _without_substitutions(words: Sequence[str], spans: Sequence[str], budget: List[int]) -> Optional[List[str]]:
    """The words as they are when each substitution prints nothing; None when the read budget ends first.

    A word is then what stands beside its substitution (`env$(true)` runs
    `env`), and a word that is only a substitution is no word (`env $(true)`
    runs a bare `env`). Behind a builtin that takes names such a word stays
    (`NAME_TAKING_BUILTINS`).
    """
    # The longest first: one substitution's text can stand inside another's.
    texts = sorted(set(spans), key=len, reverse=True)
    bare: List[str] = []
    for word in words:
        if isinstance(word, SHELL_READER._ShellOperator) or not any(opener in word for opener in SPAN_OPENERS):
            bare.append(word)
            continue
        budget[SHELL_READER_BUDGET] -= len(texts)
        if budget[SHELL_READER_BUDGET] < 0:
            return None
        without = word
        for text in texts:
            without = without.replace(text, "")
        if without or (bare and _base_word(bare[-1]) in NAME_TAKING_BUILTINS):
            bare.append(without or word)
    return bare


def _script_part_prints(script: str, depth: int, budget: List[int]) -> bool:
    """Whether a quoted argument that a word on its command runs as a script prints a token or the environment, by either read."""
    if _script_value_prints(script, depth, budget):
        return True
    # A script of several words went to both reads there. A script of one word went to the first read alone.
    if _holds_whitespace(script) or depth >= MAX_NESTED_COMMAND_DEPTH:
        return False
    return _read_script_prints(SCRIPT_ESCAPED_SUBSTITUTION_RE.sub(SCRIPT_ESCAPED_SUBSTITUTION_REPLACEMENT, script), depth + 1, budget)


def _commands_print(words: Sequence[str], depth: int, budget: List[int]) -> bool:
    """Whether a command among the shell reader's words and operators prints a token or the environment."""
    segment: List[str] = []
    here_strings: List[str] = []
    foreign = False
    prefix_only = True
    # The redirection operator whose target the next word is.
    redirect: Optional[str] = None
    for word in [*words, SHELL_READER._ShellOperator(SHELL_COMMAND_END)]:
        if not isinstance(word, SHELL_READER._ShellOperator):
            if _reads_process_environment(word):
                return True
            if redirect is None:
                # A flag of a prefix word keeps the prefix (`time -p (env)`).
                prefix_only = prefix_only and (word in HARMLESS_COMMAND_PREFIX_WORDS or word.startswith(OPTION_PREFIXES))
                segment.append(word)
            elif redirect.endswith(HERE_STRING_OPERATOR):
                here_strings.append(word)
            elif SHELL_INPUT_REDIRECT_CHAR in redirect and _is_environ_file(word):
                return True
            redirect = None
            continue
        if word == SUBSHELL_OPEN:
            # A `(` behind a word opens no command. Behind shell keywords the words go on (`if (env); then`);
            # behind another word this is no shell command but another language's call, a function's
            # head or prose (`print(set())`, `seen | set()`, `f() { ...; }`), and its words are not read.
            foreign = foreign or not prefix_only
            continue
        if SHELL_READER._is_redirect(word):
            # A redirection goes off with its file descriptor and its target.
            if segment and segment[-1].isdigit():
                segment.pop()
            redirect = word
            continue
        if not foreign:
            if _words_print_token_or_environment(segment, depth, budget):
                return True
            # A shell reads a here-string as its script (`bash <<< env`).
            if any(_base_word(part) in SHELL_BINARIES for part in segment) and any(_script_word_prints(script, depth, budget) for script in here_strings):
                return True
            # A quoted argument is a script where a word on the command runs one.
            if any(_base_word(part) in SCRIPT_RUNNING_WORDS for part in segment):
                if any(_script_part_prints(part, depth, budget) for part in (*segment, *here_strings) if _is_quoted_script(part)):
                    return True
        foreign, prefix_only, segment, here_strings = False, True, [], []
        redirect = None
    return False


def _read_script_prints(text: str, depth: int, budget: List[int], nesting: int = 0) -> bool:
    """Whether a shell script, read as the shell reader's words and operators, holds a command that prints a token or the environment.

    This is the rule's second read. It decides only on text that the reader
    gives words for. It serves the rest, which the first read decides: text
    with an unclosed quote or a redirect with no target, for which the reader
    gives no words, and text that holds the reader's mark character, which
    this read keeps away from the reader. The reader has words for such text
    too, so that guard is a choice of this rule and not a limit of the reader.
    """
    if len(budget) < READ_COUNT:
        # The first read made this budget, in a call by its own name.
        budget.append(MAX_READ_CHARS_FACTOR * len(text) + MAX_READ_CHARS_FLOOR)
    budget[SHELL_READER_BUDGET] -= len(text) + READ_COST_CHARS
    if budget[SHELL_READER_BUDGET] < 0:
        return True
    if SHELL_READER_MARK_CHAR in text:
        return False
    words, spans = SHELL_READER._shell_words_and_spans(text)
    if _commands_print(words, depth, budget):
        return True
    if not spans:
        return False
    if nesting >= MAX_SUBSTITUTION_NESTING:
        return True
    bare = _without_substitutions(words, spans, budget)
    if bare is None or (bare != words and _commands_print(bare, depth, budget)):
        return True
    # The shell runs each substitution of the line, inside double quotes too.
    for span in spans:
        inner = SHELL_READER._substitution_commands(span)
        if inner is not None and _read_script_prints(inner, depth, budget, nesting + 1):
            return True
    return False


def script_prints_token_or_environment(script: str, depth: int, budget: Optional[List[int]] = None) -> bool:
    """Whether either read of a shell script finds a command that prints the caller's token or its environment.

    The first read (`_first_read_prints`) finds comments, backticks and `$(`
    with marks of its own. The second (`_read_script_prints`) takes words,
    operators and substitutions from the shell reader. Each read knows
    spellings the other does not, so the script is withheld when either
    withholds it.
    """
    if not _holds_print_fragment(script) and PROC_DIRECTORY not in script.translate(SHELL_QUOTING_CHARS_REMOVED):
        return False
    if budget is None:
        budget = [MAX_READ_CHARS_FACTOR * len(script) + MAX_READ_CHARS_FLOOR] * READ_COUNT
    return _first_read_prints(script, depth, budget) or _read_script_prints(script, depth, budget)


def _simple_command_reads_a_secret(command: str, depth: int) -> bool:
    """Whether one simple command prints a secret's value: a store's family not in its named lists, a kubectl read, or a quoted script that does."""
    for words_start_re, parts_re, words_re, named_lists_re, no_tool, no_gate in SECRET_STORE_FAMILIES:
        # A command with no start of the family's words holds nothing to read. Most commands stop here, at the cost of one search.
        if not words_start_re.search(command):
            continue
        # The loop is written here, not in a function of its own, so that the read is no deeper in Python frames.
        tool, gate, read_to = no_tool, no_gate, 0
        for part in parts_re.finditer(command):
            if part.start() < read_to:
                continue
            kind = part.lastgroup
            if kind == STORE_SEPARATOR_GROUP:
                tool = False
            elif kind == STORE_TOOL_GROUP:
                tool = True
            elif kind == STORE_GATE_GROUP:
                gate = gate or tool
            elif (tool if no_gate else gate):
                words = words_re.match(command, part.start())
                if words:
                    if not named_lists_re.match(words.group(1)):
                        return True
                    tool, gate, read_to = no_tool, no_gate, words.end()
    if kubectl_command_reads_a_secret(command):
        return True
    if depth < MAX_NESTED_COMMAND_DEPTH:
        for script in _quoted_scripts(command):
            if _command_reads_a_secret(script, depth + 1):
                return True
    return False


def _command_reads_a_secret(command: str, depth: int) -> bool:
    folded = fold_shell_continuations(command)
    if SECRET_READ_COMMAND_RE.search(folded):
        return True
    names_a_credential_path = METADATA_CREDENTIAL_PATH_RE.search(folded) or METADATA_CREDENTIAL_PATH_VARIABLE_RE.search(folded)
    if names_a_credential_path and METADATA_SERVER_SIGN_RE.search(folded):
        return True
    return any(_simple_command_reads_a_secret(simple, depth) for simple in split_shell_commands(folded))


def _holds_a_long_simple_command(command: str) -> bool:
    """Whether a simple command of the line is longer than `MAX_SIMPLE_COMMAND_CHARS`.

    The line is cut two times, as it is and with its comments off, because
    the first read takes the comments off before it cuts: a quote character
    in a comment moves the cut.
    """
    if len(command) <= MAX_SIMPLE_COMMAND_CHARS:
        return False
    return any(
        len(simple) > MAX_SIMPLE_COMMAND_CHARS
        for text in (command, strip_shell_comments(command))
        for simple in split_shell_commands(fold_shell_continuations(text))
    )


def command_reads_a_secret(command: str) -> bool:
    """Whether the shell line `command` prints a secret's value, deciding closed where it cannot tell."""
    if _holds_a_long_simple_command(command):
        return True
    return _command_reads_a_secret(command, 0) or script_prints_token_or_environment(command, 0)


def is_secret_read_tool_call(raw_args: Any) -> bool:
    """Whether a tool call's arguments run a command that prints a secret's value.

    `raw_args` is the arguments as Hermes stores them: a JSON string or an
    object whose `command`/`cmd` carries the shell line, or the bare line.
    Arguments too deep to parse count as a secret read: nothing shows that
    they are not one, and `scrub_step_text` withholds them too.
    """
    try:
        parsed = as_json_structure(raw_args) if isinstance(raw_args, str) else raw_args
    except RecursionError:
        return True
    if isinstance(parsed, dict):
        cmd = next((parsed.get(k) for k in COMMAND_ARG_KEYS if parsed.get(k)), "")
        return isinstance(cmd, str) and command_reads_a_secret(cmd)
    return isinstance(raw_args, str) and command_reads_a_secret(raw_args)


def worker_prompt_exact_re(task_id: str) -> "re.Pattern[str]":
    """The pattern that matches the dispatcher's prompt for `task_id` and no longer id.

    A `LIKE '%work kanban task <id>%'` scan also takes a card whose id merely
    starts with this one; the id has to end where the prompt's does.
    """
    return re.compile(re.escape(WORKER_PROMPT_PREFIX + task_id) + WORKER_PROMPT_TASK_ID_BOUNDARY_RE)


def profile_state_db_path(data_root: Path, profile: Optional[str]) -> Path:
    """Where `profile`'s Hermes session store sits under `data_root`.

    The default profile (or none) keeps its store in the root; every other
    profile's is under `profiles/<name>/`. The layout only: the server
    validates the profile name before it opens the path.
    """
    if not profile or profile == DEFAULT_PROFILE:
        return Path(data_root) / HERMES_STATE_DB_FILENAME
    return Path(data_root) / PROFILES_DIR / profile / HERMES_STATE_DB_FILENAME


def _run_field(run: Any, field: str) -> Any:
    # A `task_runs` row as `sqlite3.Row` (the bench) or as a dict (the feed):
    # both index by column name, and neither has every column on every read.
    try:
        return run[field]
    except (KeyError, IndexError, TypeError):
        return None


def run_worker_session_id(run: Any) -> Optional[str]:
    """The session id a `task_runs` row's metadata stamps, or `None`."""
    raw_meta = _run_field(run, TASK_RUN_METADATA_FIELD)
    try:
        meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else {}
    except ValueError:
        meta = {}
    sid = meta.get(WORKER_SESSION_ID_METADATA_KEY) if isinstance(meta, dict) else None
    return sid if isinstance(sid, str) and sid else None


def stamped_worker_sessions(
    runs: Sequence[Any], assignee: Optional[str]
) -> tuple[list[tuple[str, str]], bool]:
    """The `(session_id, profile)` pairs `task_runs.metadata.worker_session_id`
    stamps, and whether any run carried no stamp.

    In run order, each session once; the profile is the run's, or the card's
    assignee when the run records none. One walk: the second value is what
    sends the feed to its prompt index for the runs the first does not cover.
    """
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    unstamped = False
    for run in runs:
        sid = run_worker_session_id(run)
        if sid is None:
            unstamped = True
            continue
        if sid in seen:
            continue
        seen.add(sid)
        found.append((sid, str(_run_field(run, TASK_RUN_PROFILE_FIELD) or assignee or "")))
    return found, unstamped
