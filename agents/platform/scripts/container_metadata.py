"""Keep node metadata values out of the broker's GKE cluster and node-pool reads.

A node pool's config carries `metadata`, a map of key to value its creator
set, and a cluster carries its default node config and every pool's. These
reads return those values, for every caller, unless the broker takes them out:

  - `container clusters describe` and `container clusters list`;
  - `container node-pools describe` and `container node-pools list`;
  - the gke MCP server's get_cluster, list_clusters, get_node_pool,
    list_node_pools and run_preflight_check (MCP_TOOLS, redact_mcp_reply).

The keys stay, so a read can still tell which keys are set. For the gcloud
reads the broker:

  - passes a JSON format (`json`, or `json(<keys>)` with plain keys, below)
    as the caller wrote it, then parses the output and replaces the value of
    every entry of every map under a `metadata` key, at any depth, booleans
    and nulls kept (redact_output). Output it can't parse, or that the
    output cap or a timeout cut, is withheld whole.
  - rewrites a YAML format (`yaml`, `yaml(<keys>)`), and describe's default
    output, which is YAML, to the same JSON format (forced_json), so the
    output can be read.
  - passes a `value`, `table` or `csv` format unchanged only when every key
    is on ALLOWED_KEYS, matched exactly after folding (check_argv): keys the
    shipped call sites use, none of which is or holds node metadata. Any
    other key is refused, whatever gcloud's grammar would read it as. A bare
    `value`, `table` or `csv` is refused. A key is a plain dotted name with
    `[]` or `[<n>]` indexes and nothing else; any other format, attribute,
    transform or key is refused. A list's default table passes: its columns
    carry no metadata.
  - holds every key of a `--filter`, `--sort-by` or `--flatten` to the same
    list, and refuses a filter it can't parse, since gcloud filters and sorts
    on the real values.

A `--help` query reads nothing and passes. Every other command is unchanged.
"""

from __future__ import annotations

import json
import re
import string
from typing import Any

import cluster_metadata_scope
import instance_metadata

RULE_NODE_METADATA_FORMAT = "gcp.node-metadata-format"

CLUSTER_DESCRIBE = ("container", "clusters", "describe")
CLUSTER_LIST = ("container", "clusters", "list")
NODE_POOL_DESCRIBE = ("container", "node-pools", "describe")
NODE_POOL_LIST = ("container", "node-pools", "list")
METADATA_READS = (CLUSTER_DESCRIBE, CLUSTER_LIST, NODE_POOL_DESCRIBE, NODE_POOL_LIST)
# A list's default output is a table of fixed columns (name, location,
# version, status and the like), none of them metadata, so it passes as it
# is. A describe's default is the whole resource in YAML, so it gets JSON.
DEFAULT_TABLE_READS = (CLUSTER_LIST, NODE_POOL_LIST)

FORMAT_FLAG = instance_metadata.FORMAT_FLAG
FILTER_FLAG = instance_metadata.FILTER_FLAG
SORT_BY_FLAG = instance_metadata.SORT_BY_FLAG
FLATTEN_FLAG = instance_metadata.FLATTEN_FLAG
FORMAT_JSON = "json"
FORMAT_YAML = "yaml"
# The formats whose output the broker parses, and those it passes unparsed
# when every key misses metadata.
PARSED_FORMATS = frozenset({FORMAT_JSON})
REWRITTEN_FORMATS = frozenset({FORMAT_YAML})
KEYED_FORMATS = frozenset({"value", "table", "csv"})

# The key the metadata maps sit under, for redact_tree.
METADATA_KEY = "metadata"
# The keys a `value`, `table` or `csv` format, a filter, a sort or a flatten
# may name, and nothing else: the keys the shipped call sites use, the list
# default columns, and `name` for the broker's own exclusion clause. None of
# them is, or holds, a node config's metadata. A key matches one exactly after
# both are folded (_key_shape): an unknown key, whatever gcloud's grammar
# would make of it, is refused. A test reads the shipped call sites and
# checks every key they use is here, so a new one is added on purpose.
ALLOWED_KEYS = (
    "name", "location", "locations", "zone", "status", "statusMessage", "version",
    "currentMasterVersion", "currentNodeVersion", "currentNodeCount", "releaseChannel.channel",
    "resourceLabels", "autopilot.enabled", "selfLink", "createTime",
    "autoscaling.enabled", "autoscaling.minNodeCount", "autoscaling.maxNodeCount",
    "autoscaling.enableNodeAutoprovisioning",
    "config.machineType", "config.imageType", "config.diskSizeGb", "config.workloadMetadataConfig.mode",
    "management.autoRepair", "management.autoUpgrade",
    "networkConfig.datapathProvider", "networkPolicy.enabled", "shieldedNodes.enabled",
    "workloadIdentityConfig.workloadPool", "databaseEncryption.currentState",
    "secretManagerConfig.enabled", "costManagementConfig.enabled", "maintenancePolicy.window",
    "monitoringConfig.componentConfig.enableComponents",
    "controlPlaneEndpointsConfig.dnsEndpointConfig.endpoint",
    "controlPlaneEndpointsConfig.dnsEndpointConfig.allowExternalTraffic",
    "nodePools[].name", "nodePools[].version", "nodePools[].status", "nodePools[].config.machineType",
)
REDACTED = instance_metadata.REDACTED

# A format: its name, then optionally its keys in parentheses, and nothing
# else (no `[attributes]`, no second format).
FORMAT_SPEC = re.compile(r"(?P<name>[a-z]+)(?:\((?P<keys>[^()]*)\))?")
# One key: dotted words, each with an optional `[]` or `[<n>]`. No transform,
# attribute, quote, escape or slice.
KEY_WORD = r"[A-Za-z_][A-Za-z0-9_]*(?:\[\d*\])?"
PLAIN_KEY = re.compile(rf"{KEY_WORD}(?:\.{KEY_WORD})*")
INDEX = re.compile(r"\[\d*\]")
# A sort key may start with `~` (descending).
SORT_DESCENDING = "~"
# How check_argv reads a filter: tokens, then terms `[NOT|-] key op value`
# joined by AND, OR or nothing, with parentheses. Anything else is refused.
FILTER_TOKEN = re.compile(
    r'\s*(?:(?P<string>"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')'
    r"|(?P<op>!=|<=|>=|!~|=~|=|:|<|>|~)"
    r"|(?P<paren>[()])"
    r"|(?P<minus>-)(?=[A-Za-z_(])"
    r"|(?P<word>[^\s()=:<>!~\"']+))"
)
# The only characters a filter may hold: letters, digits, space, and the
# operators and punctuation of `key op value` terms (`*` for a value glob). No
# quote and no backslash, which gcloud reads as an escape inside and outside
# quotes: a filter is held to what this reader and gcloud read the same way.
# No shipped call site passes a filter to these reads (ShippedCallSitesTest).
# check_filter_characters applies it to the caller's filter.
FILTER_CHARS = frozenset(string.ascii_letters + string.digits + " ._-:=~(),<>!*")
FILTER_JOINS = frozenset({"AND", "OR"})
FILTER_NOT = "NOT"

REFUSED_FORMAT = (
    "this read returns GKE cluster or node-pool settings, and the broker leaves node metadata values"
    " out of them; this --format, --filter, --sort-by or --flatten names a key it doesn't know is clear"
    " of them. Use --format=json (or json(<plain dotted keys>)) and filter or sort the JSON yourself"
)
WITHHELD_OUTPUT = (
    "[the broker withheld this output: it returns GKE node settings, whose metadata values are left out,"
    " and the broker could not parse it to take them out ({why}); narrow the read]\n"
)
WITHHELD_STDERR = (
    "[the broker withheld this command's stderr: it returns GKE node settings, whose metadata values are"
    " left out, and this stderr may carry the API's answer; exit code and stdout are as gcloud gave them]\n"
)


def _refusal() -> instance_metadata.MetadataRefusal:
    refusal = instance_metadata.MetadataRefusal(REFUSED_FORMAT)
    refusal.rule = RULE_NODE_METADATA_FORMAT
    return refusal


def _metadata_read(argv: list[str]) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """(the read's words, its flags) for a cluster or node-pool read; None for
    another command, a help query, or an argv whose flags can't be walked."""
    walked = cluster_metadata_scope._gcloud_walk(argv)
    if walked is None or cluster_metadata_scope._is_help(argv):
        return None
    flags, _, words = walked
    for read in METADATA_READS:
        if words[:len(read)] == read:
            return read, flags
    return None


def _folded(word: str) -> str:
    """A key word as gcloud may match it: when a key isn't found as written,
    gcloud retries it camelCased (each `_` dropped, the next part
    title-cased) and snake_cased (lowercased), so `node_config`,
    `node__Config`, `NODECONFIG` and `metadata_` all reach a field. Every `_`
    is dropped and the word lowercased, which covers both, and more."""
    return word.replace("_", "").lower()


def _key_shape(key: str) -> tuple[str, ...]:
    """A plain key's words, folded (_folded), each index written `[]`."""
    return tuple(_folded(INDEX.sub("", word)) + ("[]" if INDEX.search(word) else "") for word in key.split("."))


ALLOWED_SHAPES = frozenset(_key_shape(key) for key in ALLOWED_KEYS)


def _checked_key(key: str) -> None:
    if not PLAIN_KEY.fullmatch(key) or _key_shape(key) not in ALLOWED_SHAPES:
        raise _refusal()


def _format(spec: str) -> tuple[str, list[str] | None]:
    """(name, keys) of a format the broker can read; keys is None for a bare
    name. Raises the refusal for any other."""
    match = FORMAT_SPEC.fullmatch(spec.strip())
    if match is None:
        raise _refusal()
    keys = match.group("keys")
    if keys is None:
        return match.group("name"), None
    parts = [part.strip() for part in keys.split(",")]
    if not all(PLAIN_KEY.fullmatch(part) for part in parts):
        raise _refusal()
    return match.group("name"), parts


def _filter_keys(text: str) -> list[str]:
    """Every key a filter tests, or the refusal for a filter whose shape isn't
    terms of `key op value` joined by AND, OR or nothing, in parentheses or not.
    A bare word, which gcloud matches against every field, is refused."""
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(text):
        if text[position:].strip() == "":
            break
        match = FILTER_TOKEN.match(text, position)
        if match is None or match.end() == position:
            raise _refusal()
        kind = match.lastgroup
        tokens.append((kind, match.group(kind)))
        position = match.end()
    keys: list[str] = []
    depth, index, expect_term = 0, 0, True
    while index < len(tokens):
        kind, value = tokens[index]
        if expect_term:
            if kind == "paren" and value == "(":
                depth, index = depth + 1, index + 1
                continue
            if kind == "minus" or (kind == "word" and value == FILTER_NOT):
                index += 1
                continue
            if kind != "word" or index + 1 >= len(tokens) or tokens[index + 1][0] != "op":
                raise _refusal()
            keys.append(value)
            index += 2
            if index >= len(tokens):
                raise _refusal()
            value_kind, value_text = tokens[index]
            if value_kind == "paren" and value_text == "(":
                index += 1
                while index < len(tokens) and tokens[index][0] in ("word", "string"):
                    index += 1
                if index >= len(tokens) or tokens[index] != ("paren", ")"):
                    raise _refusal()
            elif value_kind not in ("word", "string"):
                raise _refusal()
            index += 1
            expect_term = False
            continue
        if kind == "paren" and value == ")":
            if depth == 0:
                raise _refusal()
            depth, index = depth - 1, index + 1
            continue
        if kind == "word" and value in FILTER_JOINS:
            index += 1
        expect_term = True
    if expect_term or depth:
        raise _refusal()
    return keys


def check_filter_characters(argv: list[str]) -> None:
    """Raise MetadataRefusal (RULE_NODE_METADATA_FORMAT) for a cluster or
    node-pool read whose --filter holds a character outside FILTER_CHARS. The
    route runs it on the caller's argv, before the broker adds its own scope
    clause (cluster_metadata_scope), whose quoted names this set leaves out."""
    read = _metadata_read(argv)
    if read is None:
        return
    _, flags = read
    if FILTER_FLAG in flags and not set(flags[FILTER_FLAG]) <= FILTER_CHARS:
        raise _refusal()


def check_argv(argv: list[str]) -> None:
    """Raise MetadataRefusal (RULE_NODE_METADATA_FORMAT) for a cluster or
    node-pool read with a format, filter, sort or flatten that may reach node
    metadata, or that the broker can't read."""
    read = _metadata_read(argv)
    if read is None:
        return
    _, flags = read
    if FORMAT_FLAG in flags:
        name, keys = _format(flags[FORMAT_FLAG])
        if name in KEYED_FORMATS:
            if keys is None:
                raise _refusal()
            for key in keys:
                _checked_key(key)
        elif name not in PARSED_FORMATS and name not in REWRITTEN_FORMATS:
            raise _refusal()
    if FILTER_FLAG in flags:
        for key in _filter_keys(flags[FILTER_FLAG]):
            _checked_key(key)
    if SORT_BY_FLAG in flags:
        for key in flags[SORT_BY_FLAG].split(","):
            _checked_key(key.strip().removeprefix(SORT_DESCENDING))
    if FLATTEN_FLAG in flags:
        for key in flags[FLATTEN_FLAG].split(","):
            _checked_key(key.strip())


def _parsed_format(argv: list[str]) -> str | None:
    """The JSON format a cluster or node-pool read runs with after
    forced_json, or None when its output isn't parsed (a keyed format, a
    list's default table, another command)."""
    read = _metadata_read(argv)
    if read is None:
        return None
    words, flags = read
    spec = flags.get(FORMAT_FLAG)
    if spec is None:
        return None if words in DEFAULT_TABLE_READS else FORMAT_JSON
    match = FORMAT_SPEC.fullmatch(spec.strip())
    if match is None:
        return None
    name = match.group("name")
    if name in PARSED_FORMATS:
        return spec
    if name in REWRITTEN_FORMATS:
        keys = match.group("keys")
        return FORMAT_JSON if keys is None else f"{FORMAT_JSON}({keys})"
    return None


def output_format(argv: list[str]) -> str | None:
    """json for a read whose output redact_output parses; None otherwise."""
    return FORMAT_JSON if _parsed_format(argv) is not None else None


def forced_json(argv: list[str]) -> list[str]:
    """argv with a YAML format, or a describe's missing one, rewritten to JSON
    (`--format=json` or `--format=json(<the same keys>)`), right after the
    executable, every --format of the caller's dropped; argv itself for any
    other command or format."""
    read = _metadata_read(argv)
    if read is None:
        return argv
    asked = read[1].get(FORMAT_FLAG)
    wanted = _parsed_format(argv)
    if wanted is None or wanted == asked:
        return argv
    kept, index = [argv[0], f"{FORMAT_FLAG}={wanted}"], 1
    while index < len(argv):
        token = argv[index]
        name, separator, _ = token.partition(instance_metadata.FLAG_VALUE_SEPARATOR)
        canonical = cluster_metadata_scope.FLAG_ALIASES.get(name, name)
        takes_value = (
            token.startswith(instance_metadata.FLAG_PREFIX)
            and name in cluster_metadata_scope.command_policy._GCLOUD_FLAGS_WITH_VALUE
        )
        width = (
            instance_metadata.SEPARATE_FLAG_WIDTH if takes_value and not separator
            else instance_metadata.JOINED_FLAG_WIDTH
        )
        if canonical != FORMAT_FLAG:
            kept.extend(argv[index:index + width])
        index += width
    return kept


def _redact_map(value: Any) -> tuple[Any, int]:
    """A metadata map with its keys kept and every value replaced; any other
    shape loses every leaf."""
    if isinstance(value, dict):
        out, count = {}, 0
        for key, item in value.items():
            if item is None or isinstance(item, bool):
                out[key] = item
                continue
            out[key], item_count = instance_metadata._redact_all(item) if isinstance(item, (dict, list)) else (REDACTED, 1)
            count += item_count
        return out, count
    return instance_metadata._redact_all(value)


def redact_tree(value: Any) -> tuple[Any, int]:
    """value with every map under a `metadata` key redacted, at any depth
    (booleans and nulls kept), and how many values went. A string that holds
    a JSON object or list is read, redacted and written back the same way."""
    if isinstance(value, dict):
        out, count = {}, 0
        for key, item in value.items():
            if key == METADATA_KEY:
                out[key], item_count = _redact_map(_decoded(item))
            else:
                out[key], item_count = redact_tree(item)
            count += item_count
        return out, count
    if isinstance(value, list):
        out_list, count = [], 0
        for item in value:
            redacted, item_count = redact_tree(item)
            out_list.append(redacted)
            count += item_count
        return out_list, count
    if isinstance(value, str):
        return _redact_string(value)
    return value, 0


# A YAML rendering's `metadata:` line, which opens a map the way `{` does.
YAML_METADATA_LINE = re.compile(r"^\s*metadata\s*:", re.IGNORECASE | re.MULTILINE)


def opens_object(value: str) -> bool:
    """Whether value may hold an object: a `{`, a `{` written as a JSON escape
    (it opens one for a reader that unescapes the string), or a YAML
    `metadata:` line."""
    return "{" in value or "\\u007b" in value.lower() or YAML_METADATA_LINE.search(value) is not None


def _redact_string(value: str) -> tuple[str, int]:
    """A string that holds JSON (an object, a list, or a string literal
    wrapping either) read, redacted and written back. One that holds a `{`
    but isn't JSON this walk can read, or that has a repeated key, goes whole
    as REDACTED, counted as one: free text can quote an object."""
    opens = opens_object(value)
    try:
        decoded = json.loads(value, object_pairs_hook=_unique_keys)
    except ValueError:
        return (REDACTED, 1) if opens else (value, 0)
    if isinstance(decoded, str):
        inner, count = _redact_string(decoded)
        return (json.dumps(inner, ensure_ascii=False), count) if count else (value, 0)
    if not isinstance(decoded, (dict, list)):
        return value, 0
    redacted, count = redact_tree(decoded)
    return (json.dumps(redacted, separators=(",", ":"), ensure_ascii=False), count) if count else (value, 0)


def _decoded(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip()[:1] == "{":
        try:
            return json.loads(value, object_pairs_hook=_unique_keys)
        except ValueError:
            return value
    return value


def redact_output(argv: list[str], stdout: str, cut: bool) -> tuple[str, int]:
    """argv's stdout with every node metadata value replaced, and how many
    went. Unchanged for a command whose output isn't parsed. Output the cap
    or a timeout cut, or that doesn't parse, is replaced whole by a note,
    counted as one."""
    if output_format(argv) is None or not stdout.strip():
        return stdout, 0
    if cut:
        return WITHHELD_OUTPUT.format(why=instance_metadata.WHY_CUT), 1
    try:
        parsed = json.loads(stdout, object_pairs_hook=_unique_keys)
    except ValueError:
        return WITHHELD_OUTPUT.format(why=instance_metadata.WHY_UNPARSED), 1
    redacted, count = redact_tree(parsed)
    if not count:
        return stdout, 0
    return json.dumps(redacted, indent=2, sort_keys=True, ensure_ascii=False) + "\n", count


# gcloud's stderr line for a list with no rows.
LISTED_NONE = "Listed 0 items."


def redact_stderr(argv: list[str], stderr: str) -> tuple[str, int]:
    """argv's stderr, or WITHHELD_STDERR in its place (counted as one) for a
    cluster or node-pool read whose stderr isn't gcloud's own error lines
    (instance_metadata.kept_stderr). Unchanged for another command or an
    empty stderr."""
    if not stderr or _metadata_read(argv) is None:
        return stderr, 0
    if instance_metadata.kept_stderr(stderr) or stderr.strip() == LISTED_NONE:
        return stderr, 0
    return WITHHELD_STDERR, 1


# The gke MCP server's tools whose reply carries a cluster or a node pool, and
# so node metadata. Its other read tools (mcp_policy.GKE_READ_TOOLS) answer
# with operations, Kubernetes objects, logs and events, cluster info, API
# lists, versions or auth state, and no node config.
MCP_SERVER = "gke"
MCP_CONTENT = "content"
# An error result's entry that isn't plain text, or whose text holds an
# object the broker can't read, is replaced by this.
MCP_WITHHELD_ENTRY = {
    "type": "text",
    "text": "[the broker withheld part of this error: it may carry GKE node settings it could not read]",
}


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's dict, or ValueError for one with a repeated key, which
    a reader other than this one may resolve differently."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"repeated key {key!r}")
        out[key] = value
    return out
MCP_TOOLS = frozenset({"get_cluster", "list_clusters", "get_node_pool", "list_node_pools", "run_preflight_check"})


def mcp_tool(server_name: str, message: Any) -> str | None:
    """The gke tool a tools/call names when its reply carries node config
    (MCP_TOOLS), or None."""
    if server_name != MCP_SERVER or not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return name if name in MCP_TOOLS else None


def redact_mcp_reply(body: bytes) -> tuple[bytes, int] | None:
    """A gke JSON-RPC reply with every node metadata value replaced, and how
    many went; None when the reply isn't a shape the broker can read, which
    the caller refuses. Both carriers are redacted: each `content[]` text
    entry, a JSON document, and `structuredContent`. Any content entry that
    isn't a JSON text document is unreadable. Every other result field is
    walked whole. A repeated key anywhere makes the reply unreadable. An error
    result (`isError` true), or a JSON-RPC error, is walked where it parses
    and is never refused: an entry of it that isn't text, or whose text holds
    an object that doesn't parse, is replaced by MCP_WITHHELD_ENTRY. Anywhere
    else, a string holding an object the walk can't read goes as REDACTED."""
    try:
        message = json.loads(body, object_pairs_hook=_unique_keys)
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    result = message.get("result")
    if result is None:
        # A JSON-RPC error: it is walked, and nothing is refused; a string in
        # it that holds an object the walk can't read goes whole.
        redacted, total = redact_tree(message)
        if not total:
            return body, 0
        return json.dumps(redacted, separators=(",", ":")).encode(), total
    if not isinstance(result, dict):
        return None
    # An error result's text is the server's message, often not JSON: what
    # parses is walked, and the rest passes rather than being refused.
    failed = result.get("isError") is True
    total = 0
    content = result.get(MCP_CONTENT)
    if content is not None:
        if not isinstance(content, list):
            return None
        for index, entry in enumerate(content):
            if not isinstance(entry, dict) or entry.get("type") != "text" or not isinstance(entry.get("text"), str):
                if failed:
                    content[index], total = dict(MCP_WITHHELD_ENTRY), total + 1
                    continue
                return None
            # The entry's other fields (annotations, _meta) are walked first,
            # whatever its text turns out to be.
            for field in [name for name in entry if name not in ("type", "text")]:
                entry[field], count = redact_tree(entry[field])
                total += count
            try:
                document = json.loads(entry["text"], object_pairs_hook=_unique_keys)
            except ValueError:
                if failed and not opens_object(entry["text"]):
                    continue
                if failed:
                    content[index], total = dict(MCP_WITHHELD_ENTRY), total + 1
                    continue
                return None
            redacted, count = redact_tree(document)
            if count:
                entry["text"] = json.dumps(redacted, separators=(",", ":"), ensure_ascii=False)
                total += count
    # structuredContent, and any other result field, is walked whole.
    for field in [name for name in result if name != MCP_CONTENT]:
        result[field], count = redact_tree(result[field])
        total += count
    # And the message's own fields beside `result`.
    for field in [name for name in message if name != "result"]:
        message[field], count = redact_tree(message[field])
        total += count
    if not total:
        return body, 0
    return json.dumps(message, separators=(",", ":")).encode(), total
