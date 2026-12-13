"""Config Connector node metadata in the gke MCP server's Kubernetes reads.

The rule is written once, in docs/designs/config-connector-node-metadata.md:
a read of a Config Connector ``ContainerCluster`` or ``ContainerNodePool``
returns each ``spec.nodeConfig.metadata`` value as ``[REDACTED]`` with its key
kept, and every annotation value replaced, keys kept, except Config
Connector's settings and the watch-list bookmark marker. kube-proxy applies it
to ``kubectl``; this module applies it to the broker's MCP relay, for the gke
server's ``get_k8s_resource`` and ``describe_k8s_resource``, for every caller.

A call reaches the two kinds when its ``resourceType`` is any spelling the
server could resolve to them (`reaches_by_arguments`). For such a call:

- ``describe_k8s_resource`` is refused: its answer is free text.
- ``get_k8s_resource`` with ``customColumns`` is refused: a column can name a
  spec field.
- a YAML or JSON ``output`` is parsed, and each object of the two kinds is
  redacted. Output that can't be parsed is refused.
- a table ``output`` passes when each section that may list the two kinds has
  only the Namespace and Name columns and the CRDs' printer columns, and each
  row's cells sit under them. A section whose rows name another kind passes as
  it came.
- an error's message is withheld. A JSON-RPC error and a response's
  ``errors`` keep their codes; an error result's text is withheld whole.

Argument names are read as the server may read them, in any letter case and
with or without underscores (``resourceType``, ``ResourceType``,
``resource_type``); a call that names one argument twice that way, or names
one with a character outside ASCII, is refused. A ``resourceType`` with a
character outside ASCII reaches the two kinds, since Go folds some of those
characters onto ASCII letters,
and so is a ``get_k8s_resource`` call with an ``outputFormat`` outside table,
wide, yaml and json, whatever its kind.

A reply that names the two kinds' API group (`names_the_group`) is read too,
for a spelling the first test misses. Such a reply may as well be about
something else that names the group (the CRDs themselves, a role's rules), so
only what can be about the two kinds is judged: a YAML or JSON object of the
two kinds is redacted, a describe whose object is one of them is refused, and
so is a table read with ``customColumns``.

Output with no object of the two kinds passes as it came. In a reply that
reaches the two kinds, keys this module doesn't know are dropped, a JSON-RPC
error keeps only its code, and any shape it can't read is refused.

Every check returns None, or a refusal the relay answers with.
"""

from __future__ import annotations

import json
import re
from typing import Any

SERVER = "gke"
GET_TOOL = "get_k8s_resource"
DESCRIBE_TOOL = "describe_k8s_resource"
TOOLS = frozenset({GET_TOOL, DESCRIBE_TOOL})

RULE = "gcp.config-connector-node-metadata"

GROUP = "container.cnrm.cloud.google.com"
KINDS = frozenset({"ContainerCluster", "ContainerNodePool"})
LIST_KINDS = frozenset(kind + "List" for kind in KINDS)
LIST_KIND = "List"

# Every `resourceType` word that resolves to one of the two CRDs: the singular,
# plural and short names in their `spec.names` (Config Connector v1.158.0),
# their category, and `all`. Matched case-folded, before any `.group` suffix.
RESOURCE_TYPES = frozenset({
    "containercluster", "containerclusters", "gcpcontainercluster", "gcpcontainerclusters",
    "containernodepool", "containernodepools", "gcpcontainernodepool", "gcpcontainernodepools",
    "gcp", "all",
})
# The words a table row of the two kinds starts with (`containercluster.<group>/name`,
# with or without a version).
ROW_WORDS = frozenset({"containercluster", "containernodepool"})
# The keys a reply may carry; others are dropped from a reply that reaches the two kinds.
REPLY_KEYS = frozenset({"jsonrpc", "id", "result", "error"})
RESULT_KEYS = frozenset({"content", "structuredContent", "isError"})
RESPONSE_KEYS = {GET_TOOL: frozenset({"output", "errors"}), DESCRIBE_TOOL: frozenset({"description", "errors"})}

# A table section of the two kinds may carry only these columns: the API
# server's Name and the CRDs' printer columns, none of which reads spec.
TABLE_COLUMNS = frozenset({"NAMESPACE", "NAME", "AGE", "READY", "STATUS", "STATUS AGE"})
TABLE_FORMATS = frozenset({"", "table", "wide"})
PARSED_FORMATS = frozenset({"json", "yaml"})
NO_RESOURCES = re.compile(r"^No resources found( in \S+ namespace)?\.?$")
COLUMN_GAP = re.compile(r" {2,}")
# A table cell: words joined by single spaces (a header such as STATUS AGE is one).
TABLE_CELL = re.compile(r"\S+(?: \S+)*")
OTHER_WHITESPACE = re.compile(r"[^\S ]")

REDACTED = "[REDACTED]"
REDACTED_ANNOTATION = "kubeagents.x-k8s.io/redacted"
REDACTED_ANNOTATION_TEXT = "true (node metadata values are redacted by the credential proxy)"
# The annotations whose values a read keeps (docs/designs/config-connector-node-metadata.md).
SETTING_ANNOTATIONS = frozenset(
    "cnrm.cloud.google.com/" + key
    for key in (
        "project-id", "folder-id", "organization-id", "deletion-policy", "state-into-spec",
        "management-conflict-prevention-policy", "reconcile-interval-in-seconds",
        "remove-default-node-pool",
    )
)
INITIAL_EVENTS_END = "k8s.io/initial-events-end"
# A describe's own object is named on a top-level `Kind:` line; a nested one
# (a CRD's `Names:` block) is indented.
DESCRIBED_KIND = re.compile(r"^Kind:\s+(?:" + "|".join(sorted(KINDS)) + r")\s*$", re.MULTILINE)

WITHHELD_ERROR = "The error's message is withheld: the call reads Config Connector clusters or node pools."

REFUSED_DESCRIBE = (
    RULE,
    "describe_k8s_resource is refused for Config Connector clusters and node pools, since its "
    "free text can carry node metadata values. Use get_k8s_resource with outputFormat json or "
    "yaml, which returns them with those values redacted.",
)
REFUSED_COLUMNS = (
    RULE,
    "get_k8s_resource with customColumns is refused for Config Connector clusters and node pools, "
    "since a column can name a node metadata value. Leave customColumns out, or use outputFormat "
    "json or yaml.",
)
REFUSED_ARGUMENTS = (
    RULE,
    "get_k8s_resource and describe_k8s_resource are refused when two arguments name the same "
    "field in different spellings. Send each argument once.",
)
REFUSED_FORMAT = (
    RULE,
    "get_k8s_resource is refused with an outputFormat other than table, wide, yaml or json.",
)
REFUSED_REPLY = (
    "UPSTREAM_UNREADABLE",
    "the upstream reply for Config Connector clusters or node pools could not be read",
)


class Unreadable(Exception):
    """A reply, or a part of one, this module can't redact."""


class Ambiguous(Exception):
    """Two argument names that the server may read as one field."""


def _canonical(key: str) -> str:
    # Go's encoding/json matches a field name in any case (its folding agrees
    # with casefold on the ASCII letters' look-alikes), and protojson also
    # takes the snake_case name.
    return key.casefold().replace("_", "")


def _arguments(arguments: Any) -> dict[str, Any]:
    """The arguments keyed by canonical name; Ambiguous if two keys collide."""
    if not isinstance(arguments, dict):
        return {}
    canonical: dict[str, Any] = {}
    for key, value in arguments.items():
        if not isinstance(key, str) or not key.isascii():
            raise Ambiguous(repr(key))
        name = _canonical(key)
        if name in canonical:
            raise Ambiguous(name)
        canonical[name] = value
    return canonical


def _call(server_name: str, message: Any) -> tuple[str, dict[str, Any]] | None:
    """The tool and canonical arguments of a gke tools/call this module reads, or None.

    Raises Ambiguous for arguments that name one field twice.
    """
    if server_name != SERVER or not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in TOOLS:
        return None
    return params["name"], _arguments(params.get("arguments"))


def _output_format(arguments: dict[str, Any]) -> str | None:
    """The canonical outputFormat, or None if it isn't a string."""
    value = arguments.get("outputformat") or ""
    return value.strip().casefold() if isinstance(value, str) else None


def _custom_columns(arguments: dict[str, Any]) -> bool:
    return arguments.get("customcolumns") not in (None, "")


def reaches_by_arguments(arguments: dict[str, Any]) -> bool:
    """Whether `resourceType` (canonical arguments, `_arguments`) may resolve to either kind.

    Each comma-separated part, before any ``/name``, is case-folded and cut at
    its first dot (``containercluster.container.cnrm.cloud.google.com`` and
    ``containercluster.v1beta1.container...`` both fold to the word). A value
    that isn't a string reaches them: the server's reading of it is unknown.
    """
    value = arguments.get("resourcetype")
    if not isinstance(value, str) or not value.isascii():
        return True
    for part in value.split(","):
        word = part.split("/", 1)[0].strip().casefold().split(".", 1)[0]
        if word in RESOURCE_TYPES:
            return True
    return False


def names_the_group(body: bytes) -> bool:
    """Whether a reply names the two kinds' API group anywhere."""
    return GROUP.encode() in body


def check_call(server_name: str, message: Any) -> tuple[str, str] | None:
    """The refusal for a call that reaches the two kinds in a form that can't be redacted."""
    try:
        call = _call(server_name, message)
    except Ambiguous:
        return REFUSED_ARGUMENTS
    if call is None:
        return None
    tool, arguments = call
    if tool == GET_TOOL and _output_format(arguments) not in PARSED_FORMATS | TABLE_FORMATS:
        return REFUSED_FORMAT
    if not reaches_by_arguments(arguments):
        return None
    if tool == DESCRIBE_TOOL:
        return REFUSED_DESCRIBE
    if _custom_columns(arguments):
        return REFUSED_COLUMNS
    return None


def _redact_annotations(obj: dict[str, Any]) -> bool:
    meta = obj.get("metadata")
    annotations = meta.get("annotations") if isinstance(meta, dict) else None
    if annotations is None:
        return False
    if not isinstance(annotations, dict):
        raise Unreadable("metadata.annotations is not a map")
    redacted = False
    for key, value in list(annotations.items()):
        if key == INITIAL_EVENTS_END and value == "true":
            continue
        if key not in SETTING_ANNOTATIONS:
            annotations[key] = REDACTED
            redacted = True
    return redacted


def redact_object(obj: dict[str, Any]) -> None:
    """Redact one ContainerCluster or ContainerNodePool in place."""
    redacted = _redact_annotations(obj)
    spec = obj.get("spec")
    if spec is not None and not isinstance(spec, dict):
        raise Unreadable("spec is not an object")
    node_config = spec.get("nodeConfig") if isinstance(spec, dict) else None
    if node_config is not None and not isinstance(node_config, dict):
        raise Unreadable("spec.nodeConfig is not an object")
    metadata = node_config.get("metadata") if isinstance(node_config, dict) else None
    if metadata is not None and not isinstance(metadata, dict):
        raise Unreadable("spec.nodeConfig.metadata is not a map")
    for key in metadata or {}:
        metadata[key] = REDACTED
        redacted = True
    if redacted:
        meta = obj.setdefault("metadata", {})
        if not isinstance(meta, dict):
            raise Unreadable("metadata is not an object")
        annotations = meta.get("annotations")
        if not isinstance(annotations, dict):
            annotations = meta["annotations"] = {}
        annotations[REDACTED_ANNOTATION] = REDACTED_ANNOTATION_TEXT


def _is_kind(obj: dict[str, Any], kinds: frozenset[str]) -> bool:
    api_version = obj.get("apiVersion")
    group = api_version.split("/", 1)[0] if isinstance(api_version, str) else None
    return group == GROUP and obj.get("kind") in kinds


def redact_document(doc: Any) -> int:
    """Redact every object of the two kinds in one parsed document, in place.

    An object of the two kinds, their lists, and a generic List's items are
    walked. Any other object passes as it came; one that names the two kinds'
    group as its own but isn't a kind this reads is unreadable. Returns how
    many objects of the two kinds it read.
    """
    if not isinstance(doc, dict):
        raise Unreadable("the document is not an object")
    if _is_kind(doc, KINDS):
        redact_object(doc)
        return 1
    if _is_kind(doc, LIST_KINDS) or doc.get("kind") == LIST_KIND:
        items = doc.get("items")
        if items is None:
            return 0
        if not isinstance(items, list):
            raise Unreadable("items is not a list")
        return sum(redact_document(item) for item in items)
    api_version = doc.get("apiVersion")
    if isinstance(api_version, str) and api_version.split("/", 1)[0] == GROUP:
        raise Unreadable(f"unexpected kind {doc.get('kind')!r} in {api_version!r}")
    return 0


def _no_duplicates(pairs: list[tuple[Any, Any]]) -> dict[Any, Any]:
    obj: dict[Any, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise Unreadable("a key is repeated")
        obj[key] = value
    return obj


def _yaml_loader() -> Any:
    import yaml  # lazy: keeps the module importable without pyyaml, as elsewhere in this directory

    class Loader(yaml.SafeLoader):
        """SafeLoader that refuses a repeated mapping key, which it would otherwise read last-wins."""

    def mapping(loader: Any, node: Any, deep: bool = False) -> Any:
        loader.flatten_mapping(node)
        return _no_duplicates(
            [(loader.construct_object(k, deep=deep), loader.construct_object(v, deep=deep)) for k, v in node.value]
        )

    Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    return Loader


def _redact_parsed(output: str, output_format: str) -> str:
    if NO_RESOURCES.match(output.strip()):
        return output
    if output_format == "json":
        try:
            doc = json.loads(output, object_pairs_hook=_no_duplicates)
        except ValueError as exc:
            raise Unreadable("the output is not JSON") from exc
        if not redact_document(doc):
            return output
        return json.dumps(doc, indent=4)
    import yaml  # lazy: keeps the module importable without pyyaml, as elsewhere in this directory

    try:
        docs = [doc for doc in yaml.load_all(output, Loader=_yaml_loader()) if doc is not None]  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise Unreadable("the output is not YAML") from exc
    if not sum(redact_document(doc) for doc in docs):
        return output
    return yaml.safe_dump_all(docs, sort_keys=False)


def _cells_under(row: str, header: str) -> bool:
    """Whether each of a table row's cells sits under one of the header's columns."""
    if OTHER_WHITESPACE.search(row):
        return False
    starts = [cell.start() for cell in TABLE_CELL.finditer(header)]
    ends = {start: following - len("  ") for start, following in zip(starts, starts[1:])}
    for cell in TABLE_CELL.finditer(row):
        # Every column judged here holds one word (a name, an age, a
        # condition, a label value); only a header such as STATUS AGE has two.
        if " " in cell.group() or cell.start() not in starts:
            return False
        if cell.start() in ends and cell.end() > ends[cell.start()]:
            return False
    return True


def check_table(output: str) -> None:
    """Refuse a table with a section of the two kinds whose columns aren't all TABLE_COLUMNS.

    Sections are separated by blank lines. A section passes as it came only
    when every row names another kind (`kind/name`, as the server writes rows
    when it lists more than one type); any other section's header is judged,
    and each of its rows must have its cells under the header's columns.
    """
    for section in re.split(r"\n\s*\n", output.strip("\n")):
        lines = [line for line in section.split("\n") if line.strip()]
        if not lines or (len(lines) == 1 and NO_RESOURCES.match(lines[0].strip())):
            continue
        rows = [line.split(None, 1)[0] for line in lines[1:]]
        if rows and all("/" in row and row.casefold().split(".", 1)[0].split("/", 1)[0] not in ROW_WORDS for row in rows):
            continue
        columns = [column.strip() for column in COLUMN_GAP.split(lines[0].strip())]
        unexpected = [column for column in columns if column not in TABLE_COLUMNS]
        if unexpected:
            raise Unreadable(f"unexpected table columns {unexpected!r}")
        # The printer starts each cell where its column's header starts and
        # pads every column but the last to its widest cell, so a cell that
        # starts anywhere else, runs up to the next column, or holds more than
        # one word, has no header to judge it by. An empty cell is simply absent. Whitespace other than
        # spaces would move cells, so it is refused too.
        if any(not _cells_under(line, lines[0]) for line in lines[1:]):
            raise Unreadable("a table row has a cell outside the columns")


def _redact_response(tool: str, response: Any, output_format: str, by_arguments: bool, custom_columns: bool) -> Any:
    """One carrier's response document, redacted.

    `by_arguments` is whether the call's resourceType reaches the two kinds;
    when it doesn't, the reply only names their group, and a describe or a
    table is judged by the narrower test the module docstring gives.
    """
    if not isinstance(response, dict):
        raise Unreadable("the response is not an object")
    for key in set(response) - RESPONSE_KEYS[tool]:
        del response[key]
    errors = response.get("errors")
    if errors is not None:
        if not isinstance(errors, list):
            raise Unreadable("errors is not a list")
        response["errors"] = [
            {"code": error.get("code"), "message": WITHHELD_ERROR} if isinstance(error, dict)
            else {"message": WITHHELD_ERROR}
            for error in errors
        ]
    if tool == DESCRIBE_TOOL:
        description = response.get("description")
        if description in (None, ""):
            return response
        if not isinstance(description, str):
            raise Unreadable("description is not a string")
        if by_arguments or DESCRIBED_KIND.search(description):
            raise Unreadable("describe output can't be redacted")
        return response
    output = response.get("output")
    if output in (None, ""):
        return response
    if not isinstance(output, str):
        raise Unreadable("output is not a string")
    if output_format in PARSED_FORMATS:
        response["output"] = _redact_parsed(output, output_format)
    elif output_format in TABLE_FORMATS:
        if by_arguments:
            check_table(output)
        elif custom_columns:
            raise Unreadable("a custom-columns table can't be judged")
    else:
        raise Unreadable(f"unexpected output format {output_format!r}")
    return response


def redact_reply(server_name: str, message: Any, body: bytes) -> tuple[bytes, bool] | None:
    """A gke k8s-resource reply with the rule applied, and whether the call reached the two kinds.

    Returns the body unchanged for a call this module doesn't read or that
    doesn't reach the two kinds. None means the reply can't be redacted and
    the relay refuses it. Both carriers are redacted and written back in the
    form they came in: ``content[].text`` holding the response as a JSON
    document, and ``structuredContent``. An error result (``isError``) has its
    text withheld.
    """
    try:
        call = _call(server_name, message)
    except Ambiguous:
        return None
    if call is None:
        return body, False
    tool, arguments = call
    by_arguments = reaches_by_arguments(arguments)
    if not (by_arguments or names_the_group(body)):
        return body, False
    custom_columns = _custom_columns(arguments)
    output_format = _output_format(arguments)
    if output_format is None:
        return None
    try:
        reply = json.loads(body, object_pairs_hook=_no_duplicates)
        if not isinstance(reply, dict):
            raise Unreadable("the reply is not one JSON-RPC message")
        for key in set(reply) - REPLY_KEYS:
            del reply[key]
        if "error" in reply:
            # The server's own error: its code alone, since its message or
            # data can quote the object.
            error = reply["error"]
            reply["error"] = {"code": error.get("code") if isinstance(error, dict) else None, "message": WITHHELD_ERROR}
            reply.pop("result", None)
            return json.dumps(reply).encode(), True
        result = reply.get("result")
        if not isinstance(result, dict):
            raise Unreadable("result is not an object")
        for key in set(result) - RESULT_KEYS:
            del result[key]
        content = result.get("content") or []
        if not isinstance(content, list):
            raise Unreadable("content is not a list")
        for entry in content:
            if not isinstance(entry, dict) or entry.get("type") != "text":
                raise Unreadable("a content entry is not text")
            if result.get("isError"):
                entry.clear()
                entry.update(type="text", text=WITHHELD_ERROR)
                continue
            text = entry.get("text", "")
            if not isinstance(text, str):
                raise Unreadable("a text entry is not a string")
            document = json.loads(text, object_pairs_hook=_no_duplicates)
            entry.clear()
            entry.update(type="text", text=json.dumps(_redact_response(tool, document, output_format, by_arguments, custom_columns)))
        if "structuredContent" in result:
            if result.get("isError"):
                result["structuredContent"] = {"errors": [{"message": WITHHELD_ERROR}]}
            else:
                result["structuredContent"] = _redact_response(
                    tool, result["structuredContent"], output_format, by_arguments, custom_columns,
                )
        if not content and "structuredContent" not in result:
            raise Unreadable("the reply has neither carrier")
    except Exception:  # noqa: BLE001 - every failure is the one answer, a refusal
        # Unreadable, a parse error, a repeated key, or input nested too deep.
        return None
    return json.dumps(reply).encode(), True
