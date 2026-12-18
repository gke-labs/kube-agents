"""Keep Compute Engine metadata values out of the broker's compute reads.

An instance's metadata holds whatever its creator put there, and so can a
project's common metadata or a group's instance properties. The reads below
return those values, for every caller, unless the broker takes them out:

  - `compute instances describe` and `compute instances list` (an Instance's
    `metadata.items`);
  - `compute project-info describe` (the project's `commonInstanceMetadata`);
  - `compute instance-groups managed describe` and `list` (a group's
    `allInstancesConfig.properties.metadata`);
  - `compute instance-templates list` (a template's `properties.metadata`).

An instance's, a project's and a template's metadata keys stay, so a read can still tell
which keys are set (the GCE audit reads names only). A group's
`allInstancesConfig` is outside the broker's projection, so its metadata
doesn't come back at all; if gcloud returns it anyway, its values go too. For these reads the broker:

  - refuses a `--filter` other than the GCE audit's own pinned filters,
    matched whole, or, on `instance-templates list` only, a test of the
    template's network tags (TEMPLATE_TAG_FILTER), and any `--sort-by` or
    `--flatten` (check_argv). gcloud
    filters and sorts on the real values, so either answers a value row by
    row without printing it.
  - drops the caller's `--format` and runs the read with its own JSON
    projection, the fields on FORCED_FIELDS and the metadata keys, and no
    other field (forced_json, FORCED_FORMAT). No projection, transform or
    format of the caller's reaches gcloud, except one of the GCE audit's
    PINNED_FORMATS, passed whole; so the broker never has to read one, and the
    values never leave gcloud.
  - still parses that JSON and replaces every value under a `metadata` or
    `commonInstanceMetadata` field, at any depth (redact_output). An
    item-list block keeps its `kind`, its `fingerprint` and each item's `key`;
    any other block keeps only its dict keys. None and booleans stay. Output
    it can't parse, or that the output cap or a timeout cut, is withheld whole.

A `--help` query reads nothing and passes.

Every caller's `logging read`, and every Logging read through the broker's
relay, also gets COMPUTE_AUDIT_CLAUSE: Compute Engine audit entries come back
only for KEPT_COMPUTE_METHODS, and GKE audit entries only for
KEPT_CONTAINER_METHODS, whose requests carry no metadata
(without_compute_audit_entries, filter_without_compute_audit_entries,
with_compute_audit_clause). A filter the clause can't go on safely is refused
with RULE_METADATA_LOG_READ. Every other command is unchanged.
"""

from __future__ import annotations

import json
import re
from typing import Any

import cluster_metadata_scope

RULE_METADATA_FORMAT = "gcp.instance-metadata-format"

# The reads whose answer carries metadata values (their surface words, after
# any release track).
INSTANCE_DESCRIBE = ("compute", "instances", "describe")
INSTANCE_LIST = ("compute", "instances", "list")
PROJECT_INFO_DESCRIBE = ("compute", "project-info", "describe")
# A managed instance group's allInstancesConfig.properties.metadata, and
# per-instance preservedStateFromConfig/preservedStateFromPolicy metadata.
MIG_DESCRIBE = ("compute", "instance-groups", "managed", "describe")
MIG_LIST = ("compute", "instance-groups", "managed", "list")
MIG_LIST_INSTANCES = ("compute", "instance-groups", "managed", "list-instances")
# An instance template's properties.metadata: the networking audit's §2.9
# names this read for a dead cluster's node tag.
TEMPLATE_LIST = ("compute", "instance-templates", "list")
METADATA_READS = (
    INSTANCE_DESCRIBE,
    INSTANCE_LIST,
    PROJECT_INFO_DESCRIBE,
    MIG_DESCRIBE,
    MIG_LIST,
    MIG_LIST_INSTANCES,
    TEMPLATE_LIST,
)

FORMAT_FLAG = "--format"
FLATTEN_FLAG = "--flatten"
FILTER_FLAG = "--filter"
SORT_BY_FLAG = "--sort-by"
FORMAT_JSON = "json"
# The fields a metadata read returns: this allowlist of an Instance's, a
# project's and a group's fields, and the metadata keys; any other field is
# left out. The broker's own projection, so
# the values never leave gcloud and a node list stays well under the output
# cap; gcloud leaves out a field the resource doesn't have. redact_output
# still runs on the answer, in case gcloud returns more than was asked.
FORCED_FIELDS = (
    # Instance.
    "name", "id", "kind", "zone", "status", "statusMessage", "machineType", "labels",
    "networkInterfaces", "creationTimestamp", "lastStartTimestamp", "lastStopTimestamp",
    "selfLink", "description", "tags", "disks", "serviceAccounts", "scheduling", "cpuPlatform",
    "minCpuPlatform", "deletionProtection", "guestAccelerators", "hostname",
    "reservationAffinity", "resourceStatus", "metadata.items[].key",
    # Project.
    "quotas", "defaultServiceAccount", "defaultNetworkTier", "xpnProjectStatus",
    "commonInstanceMetadata.items[].key",
    # Managed instance group (not allInstancesConfig, which holds metadata).
    "region", "baseInstanceName", "instanceTemplate", "instanceGroup", "targetSize",
    "currentActions", "versions", "autoscaler", "updatePolicy", "namedPorts",
    # Managed instance (not preservedStateFromConfig/Policy, which hold metadata).
    "instance", "instanceStatus", "currentAction", "instanceHealth", "version", "lastAttempt",
    # Instance template (not properties.metadata values).
    "properties.machineType", "properties.tags", "properties.metadata.items[].key",
)
FORCED_PROJECTION = f"{FORMAT_JSON}({','.join(FORCED_FIELDS)})"
FORCED_FORMAT = f"{FORMAT_FLAG}={FORCED_PROJECTION}"
# The resource fields that hold metadata: an Instance's, and a project's
# common metadata.
METADATA_FIELDS = ("metadata", "commonInstanceMetadata")
# The GCE audit's own filters (compute_fleet_audit GKE_NODES_FILTER and
# SERIAL_LOGGING_FILTER), allowed as whole strings, never parsed. The second
# tests one value, the serial port logging switch, a setting.
PINNED_FILTERS = frozenset({
    "status=RUNNING AND labels.goog-k8s-cluster-name:*",
    "status=RUNNING AND labels.goog-k8s-cluster-name:* AND "
    "metadata.items.key['serial-port-logging-enable']['value']='true'",
})
# The one filter `instance-templates list` takes besides those: a test of the
# template's network tags, one tag or gcloud's `=(a,b)` any-of list, matched
# whole (networking_audit templates_clause). A tag is a network tag name
# (RFC 1035 label), never a metadata value, and the projection returns the
# tags anyway, so the filter answers nothing the output doesn't show.
_NETWORK_TAG = r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?"
TEMPLATE_TAG_FILTER = re.compile(
    rf"properties\.tags\.items=(?:{_NETWORK_TAG}|\({_NETWORK_TAG}(?:,{_NETWORK_TAG})*\))"
)
# The shipped skills' own instance formats, kept as whole strings, never
# parsed: JSON projections of fields other than metadata, and metadata keys.
# The GCE audit's (compute_fleet_audit INSTANCES_FORMAT, GKE_NODES_FORMAT,
# SERIAL_LOGGING_FORMAT and MIGS_FORMAT), the fleet upgrade report's
# (fleet_upgrade_report INSTANCES_FORMAT_FLAG) and the networking audit's
# (networking_audit FIREWALL_INSTANCES_FORMAT). The broker's projection of a
# large project's instances can pass the output cap, so these readers keep
# their narrow reads; any other format gets the broker's projection.
PINNED_FORMATS = frozenset({
    "json(name,status,zone,metadata.items[].key)",
    "json(name,status,zone,labels.goog-k8s-cluster-name,labels.goog-k8s-cluster-location,"
    "labels.goog-k8s-node-pool-name)",
    "json(name,zone)",
    "json(name,size,targetSize,status,currentActions,zone,region)",
    "json(name,zone,status)",
    "json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)",
})
# How forced_json walks the caller's argv: a flag and its value are one token
# (`--zone=z`) or two (`--zone z`).
FLAG_PREFIX = "-"
FLAG_VALUE_SEPARATOR = "="
JOINED_FLAG_WIDTH = 1
SEPARATE_FLAG_WIDTH = 2
# The item-list shape of an Instance's or a project's metadata block:
# {"kind": ..., "fingerprint": ..., "items": [{"key": ..., "value": ...}]}.
# Only these schema positions keep their scalar: the block's kind and
# fingerprint, and each item's key. Every other leaf is a value, a map-shaped
# block's (a group's {"<key>": "<value>"}) included, whatever its key is named.
METADATA_ITEMS = "items"
BLOCK_KEPT_FIELDS = frozenset({"kind", "fingerprint"})
ITEM_KEPT_FIELDS = frozenset({"key"})
REDACTED = "[REDACTED]"

UNREADABLE_FILTER = (
    "this read returns Compute Engine metadata, whose values the broker leaves out; gcloud filters"
    " and sorts on the real values, so --filter, --sort-by and --flatten are refused on it."
    " The broker always returns JSON for this command, whatever --format asked for:"
    " run it without them and filter or sort the JSON yourself"
)
WITHHELD_OUTPUT = (
    "[the broker withheld this output: it returns Compute Engine metadata, whose values are left out,"
    " and the broker could not parse it to take them out ({why}); narrow the read]\n"
)
WITHHELD_STDERR = (
    "[the broker withheld this command's stderr: it returns Compute Engine metadata, whose values are"
    " left out, and this stderr may carry the API's answer; exit code and stdout are as gcloud gave them]\n"
)
# The stderr a metadata read keeps: gcloud's own error head
# (`ERROR: (gcloud.<command>) ...`) or its partly-failed list head
# (STDERR_PARTIAL_HEAD) first, then more error heads, empty lines, or ` - `
# detail lines of at most STDERR_DETAIL_MAX characters each, none with a `{`,
# the whole under STDERR_KEPT_MAX characters. Any other stderr, a response
# gcloud could not decode printed whole included, is replaced by
# WITHHELD_STDERR.
STDERR_ERROR_HEAD = re.compile(r"ERROR: \(gcloud[.\w-]*\) [^{\n]*")
STDERR_PARTIAL_HEAD = re.compile(r"WARNING: Some requests did not succeed[.:]")
STDERR_DETAIL_MAX = 200
STDERR_DETAIL = re.compile(r" - [^{\n]{1,%d}" % STDERR_DETAIL_MAX)
STDERR_KEPT_MAX = 1024
WHY_CUT = "the output cap or a timeout cut it"
WHY_UNPARSED = "it is not the JSON the broker asked for"


class MetadataRefusal(Exception):
    """A metadata read with a filter, sort or flatten the broker refuses."""

    def __init__(self, message: str):
        super().__init__(message)
        self.rule = RULE_METADATA_FORMAT


def _metadata_read(argv: list[str]) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """(the read's words, its flags) when argv is a metadata read to rewrite;
    None for another command, a help query, or an argv whose flags can't be
    walked (the policy gate refuses an unknown flag)."""
    walked = cluster_metadata_scope._gcloud_walk(argv)
    if walked is None or cluster_metadata_scope._is_help(argv):
        return None
    flags, _, words = walked
    for read in METADATA_READS:
        if words[:len(read)] == read:
            return read, flags
    return None


def output_format(argv: list[str]) -> str | None:
    """json for a metadata read, whose output forced_json made JSON; None for
    every other command."""
    return FORMAT_JSON if _metadata_read(argv) is not None else None


def check_argv(argv: list[str], listing_clause: str | None = None) -> None:
    """Raise MetadataRefusal for a metadata read with a --filter other than a
    pinned one (or a TEMPLATE_TAG_FILTER on `instance-templates list`), or any
    --sort-by or --flatten.

    `listing_clause` is the clause the proxy itself ANDed onto the filter for
    an excluded cluster (cluster_metadata_scope.listing_clause), which names
    node names only. Only that exact text is set aside, and the caller's part
    is judged as above; a caller who writes the same words gets no pass."""
    read = _metadata_read(argv)
    if read is None:
        return
    words, flags = read
    if SORT_BY_FLAG in flags or FLATTEN_FLAG in flags:
        raise MetadataRefusal(UNREADABLE_FILTER)
    asked = flags.get(FILTER_FLAG)
    if asked is not None and listing_clause:
        asked = cluster_metadata_scope.caller_part_of_filter(asked, listing_clause)
    if asked is None:
        return
    if words == TEMPLATE_LIST and TEMPLATE_TAG_FILTER.fullmatch(asked):
        return
    if asked not in PINNED_FILTERS:
        raise MetadataRefusal(UNREADABLE_FILTER)


def forced_json(argv: list[str]) -> list[str]:
    """A metadata read's argv with every --format of the caller's dropped and
    FORCED_FORMAT (`--format=json(<FORCED_FIELDS>)`) put right after the
    executable (the caller's own format when it is one of PINNED_FORMATS,
    whole); argv itself for another command.
    Walks the flags with the policy gate's arity, as _metadata_read does, so a
    value is never read as a flag."""
    read = _metadata_read(argv)
    if read is None:
        return argv
    asked = read[1].get(FORMAT_FLAG)
    forced = f"{FORMAT_FLAG}={asked}" if asked in PINNED_FORMATS else FORCED_FORMAT
    kept, index = [argv[0], forced], 1
    while index < len(argv):
        token = argv[index]
        name, separator, _ = token.partition(FLAG_VALUE_SEPARATOR)
        canonical = cluster_metadata_scope.FLAG_ALIASES.get(name, name)
        takes_value = token.startswith(FLAG_PREFIX) and name in cluster_metadata_scope.command_policy._GCLOUD_FLAGS_WITH_VALUE
        width = SEPARATE_FLAG_WIDTH if takes_value and not separator else JOINED_FLAG_WIDTH
        if canonical != FORMAT_FLAG:
            kept.extend(argv[index:index + width])
        index += width
    return kept


def _redact_all(value: Any) -> tuple[Any, int]:
    """value with every leaf replaced but None and booleans; dict keys and
    the structure stay."""
    if isinstance(value, dict):
        out, count = {}, 0
        for key, item in value.items():
            out[key], item_count = _redact_all(item)
            count += item_count
        return out, count
    if isinstance(value, list):
        out_list, count = [], 0
        for item in value:
            redacted, item_count = _redact_all(item)
            out_list.append(redacted)
            count += item_count
        return out_list, count
    if value is None or isinstance(value, bool):
        return value, 0
    return REDACTED, 1


def _kept_scalars(value: dict, kept: frozenset[str], descend: dict[str, Any]) -> tuple[dict, int]:
    """value with each scalar field in kept left as it is, each field in
    descend redacted by its function, and every other field redacted whole."""
    out, count = {}, 0
    for key, item in value.items():
        if key in kept and not isinstance(item, (dict, list)):
            out[key] = item
            continue
        out[key], item_count = descend.get(key, _redact_all)(item)
        count += item_count
    return out, count


def _redact_item(item: Any) -> tuple[Any, int]:
    """One entry of an item-list block: its key stays, the rest goes."""
    if isinstance(item, dict):
        return _kept_scalars(item, ITEM_KEPT_FIELDS, {})
    return _redact_all(item)


def _redact_items(items: Any) -> tuple[Any, int]:
    if not isinstance(items, list):
        return _redact_all(items)
    out_list, count = [], 0
    for item in items:
        redacted, item_count = _redact_item(item)
        out_list.append(redacted)
        count += item_count
    return out_list, count


def _redact_block(value: Any) -> tuple[Any, int]:
    """A metadata block with every value replaced. Only an item-list block
    (one with an `items` list) keeps its kind, fingerprint and item keys;
    any other shape, a map of key to value included, keeps its dict keys and
    loses every leaf."""
    if isinstance(value, dict) and isinstance(value.get(METADATA_ITEMS), list):
        return _kept_scalars(value, BLOCK_KEPT_FIELDS, {METADATA_ITEMS: _redact_items})
    return _redact_all(value)


def _redact_resource(value: Any) -> tuple[Any, int]:
    """value with each metadata block in it redacted, at any depth."""
    if isinstance(value, dict):
        out, count = {}, 0
        for key, item in value.items():
            if key in METADATA_FIELDS:
                out[key], item_count = _redact_block(item)
            else:
                out[key], item_count = _redact_resource(item)
            count += item_count
        return out, count
    if isinstance(value, list):
        out_list, count = [], 0
        for item in value:
            redacted, item_count = _redact_resource(item)
            out_list.append(redacted)
            count += item_count
        return out_list, count
    return value, 0


def redact_stderr(argv: list[str], stderr: str) -> tuple[str, int]:
    """argv's stderr, or WITHHELD_STDERR in its place (counted as one) when
    argv is a metadata read and the stderr isn't gcloud's error lines
    (STDERR_ERROR_HEAD or STDERR_PARTIAL_HEAD first, then error heads, empty
    lines or STDERR_DETAIL lines) under STDERR_KEPT_MAX. Unchanged for another
    command or an empty stderr."""
    if not stderr or output_format(argv) is None:
        return stderr, 0
    if kept_stderr(stderr):
        return stderr, 0
    return WITHHELD_STDERR, 1


def kept_stderr(stderr: str) -> bool:
    """Whether stderr is gcloud's own error lines: STDERR_ERROR_HEAD or
    STDERR_PARTIAL_HEAD first, then error heads, empty lines or STDERR_DETAIL
    lines, the whole under STDERR_KEPT_MAX."""
    head, *rest = stderr.split("\n")
    kept_head = STDERR_ERROR_HEAD.fullmatch(head) or STDERR_PARTIAL_HEAD.fullmatch(head)
    if len(stderr) <= STDERR_KEPT_MAX and kept_head and all(
        not line or STDERR_ERROR_HEAD.fullmatch(line) or STDERR_DETAIL.fullmatch(line) for line in rest
    ):
        return True
    return False


def redact_output(argv: list[str], stdout: str, cut: bool) -> tuple[str, int]:
    """argv's stdout with every metadata value replaced, and how many went.

    Unchanged for a command output_format names no format for. Output the cap
    or a timeout cut, or that doesn't parse as the format, is replaced whole by
    a note, counted as one."""
    fmt = output_format(argv)
    if fmt is None or not stdout.strip():
        return stdout, 0
    if cut:
        return WITHHELD_OUTPUT.format(why=WHY_CUT), 1
    try:
        parsed = json.loads(stdout)
    except ValueError:
        return WITHHELD_OUTPUT.format(why=WHY_UNPARSED), 1
    redacted, count = _redact_resource(parsed)
    return json.dumps(redacted, indent=2, sort_keys=True, ensure_ascii=False) + "\n", count


# A `logging read` by a session or profile task keeps a Compute Engine audit
# entry only when its method is on KEPT_COMPUTE_METHODS, a positive list of
# methods whose request body carries no metadata. Every other compute.googleapis.com
# entry is left out, an entry with no method name too; entries of other services
# are untouched. Each method's request, from the Compute Engine REST reference
# (v1): instances.start, .stop, .reset and .delete say "The request body must
# be empty"; instances.setLabels takes only labels and labelFingerprint, and
# instances.setTags only items and fingerprint; instances.hostError,
# .preempted, .automaticRestart, .guestTerminate and
# .terminateOnHostMaintenance are GCE system events with no caller request;
# and instances.reportHostAsFaulty takes only disruptionSchedule and
# faultReasons (no metadata). Matched on the
# method's last two segments ([.] rather than an escape, which the filter
# string would also read). An empty list leaves out every compute entry.
RULE_METADATA_LOG_READ = "gcp.instance-metadata-log-read"
KEPT_COMPUTE_METHODS = (
    "instances.start",
    "instances.stop",
    "instances.reset",
    "instances.delete",
    "instances.setLabels",
    "instances.setTags",
    "instances.hostError",
    "instances.preempted",
    "instances.automaticRestart",
    "instances.guestTerminate",
    "instances.terminateOnHostMaintenance",
    "instances.reportHostAsFaulty",
)
COMPUTE_SERVICE_TERM = 'protoPayload.serviceName="compute.googleapis.com"'


def _compute_audit_clause(kept: tuple[str, ...]) -> str:
    """The clause that leaves out every compute audit entry whose method isn't kept."""
    if not kept:
        return f"NOT {COMPUTE_SERVICE_TERM}"
    methods = "|".join(method.replace(".", "[.]") for method in kept)
    return f'NOT ({COMPUTE_SERVICE_TERM} AND NOT protoPayload.methodName=~"[.]({methods})$")'


# GKE's audit entries (protoPayload.serviceName "container.googleapis.com")
# carry a cluster's or a node pool's create or update request, whose node
# config holds the node metadata container_metadata takes out of reads. They
# are left out the same way, but for KEPT_CONTAINER_METHODS. From the GKE REST
# reference (v1): clusters.delete, nodePools.delete and
# nodePools.completeUpgrade say "The request body must be empty";
# nodePools.setSize takes only nodeCount, and nodePools.rollback only
# respectPdb, beside the deprecated project, zone, cluster and pool names.
# The audit log names them by their RPC (`google.container.v1.ClusterManager.
# DeleteCluster`), matched on the last segment. Kubernetes API audit entries
# (serviceName "k8s.io") and GKE's own non-audit logs are untouched.
KEPT_CONTAINER_METHODS = (
    "DeleteCluster",
    "DeleteNodePool",
    "CompleteNodePoolUpgrade",
    "SetNodePoolSize",
    "RollbackNodePoolUpgrade",
)
CONTAINER_SERVICE_TERM = 'protoPayload.serviceName="container.googleapis.com"'


def _container_audit_clause(kept: tuple[str, ...]) -> str:
    """The clause that leaves out every GKE audit entry whose method isn't kept."""
    if not kept:
        return f"NOT {CONTAINER_SERVICE_TERM}"
    methods = "|".join(kept)
    return f'NOT ({CONTAINER_SERVICE_TERM} AND NOT protoPayload.methodName=~"[.]({methods})$")'


# Both services' clauses, ANDed: what every logging read gets. The name is
# the one #8496 gave it, kept for its callers; it covers GKE too.
COMPUTE_AUDIT_CLAUSE = (
    f"{_compute_audit_clause(KEPT_COMPUTE_METHODS)} AND {_container_audit_clause(KEPT_CONTAINER_METHODS)}"
)
UNREADABLE_LOG_COMMAND = (
    "a logging read leaves out Compute Engine and GKE audit entries other than"
    " a short list of methods whose request carries no metadata, and the broker can't read this command's flags to"
    " add that clause"
)
UNREADABLE_LOG_FILTER = (
    "a logging read leaves out Compute Engine and GKE audit entries other than"
    " a short list of methods whose request carries no metadata, and the broker can't add that clause to this filter"
    " safely (an open string, a single quote, a -- comment, unbalanced parentheses or a second filter);"
    " fix the filter"
)


def without_compute_audit_entries(argv: list[str]) -> list[str]:
    """argv with a `logging read` filter that leaves out every compute audit
    entry whose method isn't kept (COMPUTE_AUDIT_CLAUSE); argv itself for
    another command.

    For every caller (credential_proxy), before confinement and
    policy read the argv. A `logging read` whose filter can't take the clause
    raises MetadataRefusal with RULE_METADATA_LOG_READ. One whose flags can't
    be walked comes back as it is: the gates after refuse it with their own
    rule, and check_log_read refuses it if it gets that far. A help query gets
    the clause as each other read does: it changes nothing there."""
    if not argv or argv[0].rsplit("/", 1)[-1] != cluster_metadata_scope.GCLOUD:
        return argv
    walked = cluster_metadata_scope._gcloud_walk(argv)
    if walked is None:
        return argv
    _, surface, words = walked
    if words[:len(cluster_metadata_scope.LOGGING_READ)] != cluster_metadata_scope.LOGGING_READ:
        return argv
    try:
        return cluster_metadata_scope._with_log_exclusion(argv, surface, COMPUTE_AUDIT_CLAUSE)
    except cluster_metadata_scope.scope_exclude.ExcludedCluster as exc:
        raise _log_refusal(UNREADABLE_LOG_FILTER) from exc


def check_log_read(argv: list[str]) -> None:
    """Raise MetadataRefusal with RULE_METADATA_LOG_READ for a gcloud argv that
    may be a `logging read` and whose flags can't be walked, so
    without_compute_audit_entries left it without the clause.

    Called after confinement and the policy gates, on the argv that will run,
    so a flag a gate refuses has had that gate's rule first."""
    if not argv or argv[0].rsplit("/", 1)[-1] != cluster_metadata_scope.GCLOUD:
        return
    if cluster_metadata_scope._gcloud_walk(argv) is not None:
        return
    if frozenset(cluster_metadata_scope.LOGGING_READ) <= set(argv):
        raise _log_refusal(UNREADABLE_LOG_COMMAND)


def filter_without_compute_audit_entries(text: str) -> str:
    """A caller's Logging filter (the Cloud API relay's `entries:list` body)
    with COMPUTE_AUDIT_CLAUSE ANDed on, or the clause alone for an empty one.
    A filter that could swallow the clause raises MetadataRefusal with
    RULE_METADATA_LOG_READ."""
    try:
        return cluster_metadata_scope._combine(text, COMPUTE_AUDIT_CLAUSE)
    except cluster_metadata_scope.scope_exclude.ExcludedCluster as exc:
        raise _log_refusal(UNREADABLE_LOG_FILTER) from exc


def with_compute_audit_clause(checked: str) -> str:
    """A Logging filter the broker already built and checked, with
    COMPUTE_AUDIT_CLAUSE ANDed on last (the Cloud API relay's `entries:list`
    body for a profile caller, or for any caller whose filter took the
    exclusion clause, after cluster_metadata_scope's clauses). The
    input ends in the broker's own clause, so nothing in it can reach this one."""
    return f"{checked}{cluster_metadata_scope.LOG_CLAUSE_AND}{COMPUTE_AUDIT_CLAUSE}"


def _log_refusal(message: str) -> MetadataRefusal:
    refusal = MetadataRefusal(message)
    refusal.rule = RULE_METADATA_LOG_READ
    return refusal
