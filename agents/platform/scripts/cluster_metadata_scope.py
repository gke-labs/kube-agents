"""Hold GCP metadata reads about a cluster to spec.scope.exclude.clusters.

The broker refuses an excluded cluster on every path to its Kubernetes
API (scope_exclude). A gcloud read about a cluster through the GKE or Logging
API is a separate path, and before this it was held to the install's scope only
by a profile task's single-cluster confinement. Here the reads that name a
cluster are held for every caller, and the project-wide listings for sessions
and profile tasks. spec.hold is not consulted: a hold pauses the agents' reach into a
cluster and leaves its metadata readable (scope_exclude.Exclusions.check's
include_holds).

  - `container clusters describe NAME` and `container node-pools list|describe
    --cluster NAME` name one cluster. An excluded one is refused. One
    named without its location (gcloud's default fills it in) is refused when
    any excluded cluster has that name in that project.
  - `logging read [FILTER]` gets a clause ANDed onto its filter that drops every
    excluded cluster's entries (scope_exclude.Exclusions.
    log_exclusion_clause, one regex term on the cluster name and two on its
    nodes' names (below), since Cloud
    Logging refuses a filter with too many AND/OR terms), so the result can't
    include them whatever the filter says. A node's own entries (resource type
    gce_instance) carry no cluster name, so the clause also drops a serial
    console entry by the node's instance name label, and an audit entry by the
    node's name in its resource name (scope_exclude._log_clause). An entry
    that names the node by instance id alone stays in. The filter isn't parsed for cluster names, which would be a
    denylist on free text. A filter the clause can't be appended to safely
    (an open string, a single quote, a `--` comment or unbalanced parentheses,
    any of which could swallow the clause) is refused while anything is
    excluded.

  - `compute instances get-serial-port-output NAME` is refused when NAME, or
    the last segment of an instance URL or resource name, is named as an
    excluded cluster's node: the port's text is the node's serial console log.
    A NAME the broker can't read as an instance name (a numeric instance id
    among them) is refused while anything is excluded, and every serial port
    read while the scope file can't be read.

  - `compute instances describe`, `compute disks describe` and `compute
    instance-groups managed describe` are refused, for every caller, when the
    name (or the last segment of a URL or resource name) is named as an
    excluded cluster's node: GKE names a node's boot disk and its pool's
    instance group as it names the node. A numeric id names no node to
    check and passes (#8391). Another spelling the broker can't read, or a
    describe naming more than one resource, is refused while anything is
    excluded.

  - `container clusters list` and `container operations list`, for the callers
    credential_proxy.LISTING_FILTERED_ROLES names (sessions and profile tasks),
    get a `--filter` clause that drops excluded clusters by name, in any
    project and location (scoped_listing_argv). So do the project-wide reads
    that show a cluster's nodes or the cluster itself (#7066): `compute
    instances list`, `compute disks list` and `compute instance-groups managed
    list` drop names that start like an excluded cluster's node's (a disk also
    when it is attached to such a node), `compute snapshots list` drops
    snapshots of such a disk, `compute sole-tenancy node-groups list-nodes`
    drops a sole-tenant node that hosts such an instance, and `asset
    search-all-resources` drops the cluster (the gate admits only the Cluster
    asset type today). A filter the clause can't be ANDed onto safely is
    refused. A describe by name of an excluded cluster's node, its boot disk or
    its instance group is refused (NODE_DESCRIBES). The other Compute reads
    stay unfiltered; the security page names each one that can name a cluster
    or its nodes, and a test holds that list to the command list. The relay's
    cluster list has a matching hook (filtered_cluster_list), unused while the
    shell isn't a filtered caller.

Every other command, and every command on an install that excludes
nothing, is returned unchanged.

One rule here does not depend on an exclusion. A `logging read` of the profile
role gets a clause that leaves out the container logs of the namespaces the
broker names (without_namespace_logs): the profile namespace and the platform
namespace. The clause goes on with the same guards as the exclusion clause. A
read whose filter can't take it, or whose flags can't be walked, is refused.
A release track that this module does not know is not a `logging read` here;
task confinement refuses it, as it refuses each track.

The Logging body of the Cloud API relay gets the same clause for a profile
caller (filter_without_namespace_logs), joined with the exclusion clause when
the install excludes a cluster.
"""

from __future__ import annotations

import json
import os
import re

import command_policy
import scope_exclude

# The flags that name a gcloud command's location and project. A repeated flag
# keeps its last value, as gcloud's own parser does.
LOCATION_FLAGS = frozenset({"--location", "--region", "--zone"})
# gcloud's short aliases, read as the flag they stand for (task_confinement's
# GCLOUD_LONG_NAMES), so `--zone a -z b` is one flag whose last value wins, as
# gcloud reads it.
FLAG_ALIASES = {"-z": "--zone"}
PROJECT_FLAG = "--project"
CLUSTER_FLAG = "--cluster"
# The bootstrap sets gcloud's default project to this, so it is the project a
# command that names none reads.
DEFAULT_PROJECT_ENV = "GKE_PROJECT_ID"

CLUSTERS_DESCRIBE = ("container", "clusters", "describe")
NODE_POOL_COMMANDS = frozenset({("container", "node-pools", "list"), ("container", "node-pools", "describe")})
_NODE_POOL_WORDS = 3
LOGGING_READ = ("logging", "read")
# A read of an instance's serial port: an excluded cluster's node is refused,
# since its console is the same text as its serial console log entries.
SERIAL_PORT_READ = ("compute", "instances", "get-serial-port-output")
CLUSTERS_LIST = ("container", "clusters", "list")
OPERATIONS_LIST = ("container", "operations", "list")
# The project-wide Compute listings that show an excluded cluster's nodes by
# name (#7066): its node VMs, their boot disks and its node pools' managed
# instance groups, each named gke-<cluster>- or gk3-<cluster>-
# (scope_exclude.NODE_NAME_START).
NODE_LISTINGS = (
    ("compute", "instances", "list"),
    ("compute", "instance-groups", "managed", "list"),
)
# A disk is dropped by its own name (a node's boot disk) or by the instances
# it is attached to (a data disk, a PersistentVolume's among them, on a node).
# A detached data disk names no node and stays.
DISKS_LIST = ("compute", "disks", "list")
# A snapshot's own name is the caller's choice; its source disk names the node.
SNAPSHOTS_LIST = ("compute", "snapshots", "list")
# A sole-tenant node lists the instances it hosts by URL; one hosting an
# excluded cluster's node is dropped whole, more than the exclusion, never less.
SOLE_TENANT_NODES_LIST = ("compute", "sole-tenancy", "node-groups", "list-nodes")
# Cloud Asset's search names a cluster, its node pools and Kubernetes objects
# by the cluster's resource name, and its nodes' Compute resources by their own.
# The policy gate admits it for the Cluster asset type alone today, so only the
# cluster term can match a row; the node term is there for a wider type list.
ASSET_SEARCH = ("asset", "search-all-resources")
FILTER_FLAG = "--filter"
# A projected clusters.list answer's keys (api_policy.project_gke_cluster_list).
_CLUSTER_LIST_KEY = "clusters"
_ROW_NAME = "name"
_ROW_LOCATION = "location"
# The gcloud filter terms that drop excluded clusters from a project-wide
# listing, around scope_exclude.Exclusions.excluded_names_pattern: a cluster by
# its name, an operation by the cluster its target link names.
LISTING_NAME_CLAUSE = 'NOT name~"{pattern}"'
LISTING_OPERATION_CLAUSE = 'NOT targetLink~"/clusters/({names})(/|$)"'
# Around scope_exclude.Exclusions.node_name_pattern: a node resource by its
# name, a snapshot by its source disk's, and an asset by its cluster's resource
# name or its node resource's (scope_exclude.NODE_SEGMENT_START). No term reads
# a label, which many rows lack. gcloud warns on stderr when no row carries a
# key the filter names; a disk listing with no attached disk, or a sole-tenant
# group with no instance, gets that warning, and stdout is unchanged.
LISTING_NODE_CLAUSE = 'NOT name~"{node}"'
LISTING_DISK_CLAUSE = 'NOT name~"{node}" AND NOT users~"/instances/{node_tail}"'
LISTING_SNAPSHOT_CLAUSE = 'NOT sourceDisk~"/disks/{node_tail}"'
LISTING_SOLE_TENANT_CLAUSE = 'NOT instances~"/instances/{node_tail}"'
LISTING_ASSET_CLAUSE = 'NOT name~"/clusters/({names})(/|$)" AND NOT name~"{segment}"'
LISTING_FILTER_JOIN = " AND "
# The start anchor node_name_pattern opens with, dropped where the name is a
# path segment.
_REGEX_ANCHOR = "^"

# A cluster's full resource name, which gcloud also takes in place of a bare
# name: projects/P/locations/L/clusters/C (zones/ for the zonal form).
_RESOURCE_SEPARATOR = "/"
_RESOURCE_PROJECTS = "projects"
_RESOURCE_LOCATION_KEYS = frozenset({"locations", "zones"})
_RESOURCE_CLUSTERS = "clusters"
_RESOURCE_NODE_POOLS = "nodePools"
_RESOURCE_PARTS = 6
GCLOUD = "gcloud"
# The words that mark an argv this module would act on, for an argv whose flags
# can't be walked (_names_target_command).
_TARGET_WORD_SETS = (
    frozenset({"clusters", "describe"}),
    frozenset({"node-pools"}),
    frozenset({"logging", "read"}),
    frozenset({"get-serial-port-output"}),
    frozenset({"instances", "describe"}),
    frozenset({"disks", "describe"}),
    frozenset({"instance-groups", "describe"}),
)

# The Logging query language's string quote, escape and grouping characters.
_QUOTE = '"'
_ESCAPE = "\\"
_OPEN = "("
_CLOSE = ")"
_SINGLE_QUOTE = "'"
# The Logging query language's comment marker: the rest of the line is ignored.
_COMMENT = "--"
_NEWLINE = "\n"

UNREADABLE_FILTER = (
    "this install excludes clusters, and the broker can't add its exclusion to this"
    " logging filter safely (an open string, a single quote, a -- comment or unbalanced parentheses);"
    " fix the filter"
)
UNREADABLE_LISTING_FILTER = (
    "this install excludes clusters, and the broker can't add its exclusion to this listing's --filter"
    " safely (an open string or unbalanced parentheses); fix the filter"
)
UNREADABLE_COMMAND = (
    "this install excludes clusters, and the broker can't read this command's flags"
    " to tell which cluster it names"
)
UNREADABLE_INSTANCE = (
    "this install excludes clusters, and the broker can't read this serial port read's instance as an"
    " instance name (an id, or a spelling it doesn't know) to tell whether it is an excluded cluster's node;"
    " name the instance"
)
EXCLUDED_NODE_SERIAL_PORT = (
    "instance {name} is named as a node of a cluster this install excludes, so its serial port is not read"
)
# The reads that name one node resource (#8391).
NODE_DESCRIBES = (
    ("compute", "instances", "describe"),
    ("compute", "disks", "describe"),
    ("compute", "instance-groups", "managed", "describe"),
)
# A Compute resource's numeric id, which a describe also takes.
RESOURCE_ID = re.compile(r"^[0-9]{1,20}$")
UNREADABLE_NODE_RESOURCE = (
    "this install excludes clusters, and the broker can't read this describe's name as a Compute"
    " resource name or id to tell whether it is an excluded cluster's node, boot disk or node group;"
    " name the resource"
)
EXCLUDED_NODE_RESOURCE = (
    "{name} is named as a node, boot disk or node group of a cluster this install excludes, so it is"
    " not described"
)

# Cloud Logging's resource type for a container's log entries, and its label
# for the namespace (without_namespace_logs).
LOG_CONTAINER_TYPE = 'resource.type="k8s_container"'
LOG_NAMESPACE_LABEL = "resource.labels.namespace_name"
LOG_CLAUSE_AND = " AND "
WITHHELD_FILTER = (
    "a profile task's logging read leaves out the container logs of the profile namespace and of"
    " the platform namespace, and the broker can't add that clause to this filter safely (an open"
    " string, a single quote, a -- comment, unbalanced parentheses or a second filter); fix the filter"
)
WITHHELD_COMMAND = (
    "a profile task's logging read leaves out the container logs of the profile namespace and of"
    " the platform namespace, and the broker can't read this command's flags to add that clause"
)
WITHHELD_NAMESPACES_UNKNOWN = (
    "a profile task's logging read leaves out the container logs of the profile namespace and of"
    " the platform namespace, and the broker can't name those namespaces on this install"
)


def _walk(argv: list[str]) -> tuple[dict[str, str], list[tuple[int, str]]] | None:
    """gcloud's flags (last value wins, booleans as "") and positionals with their
    argv index, using command_policy's arity; None when a flag's arity is unknown."""
    flags: dict[str, str] = {}
    positionals: list[tuple[int, str]] = []
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-") and len(token) > 1:
            name, separator, value = token.partition("=")
            canonical = FLAG_ALIASES.get(name, name)
            if name in command_policy._GCLOUD_BOOLEAN_FLAGS:
                flags[canonical] = ""
                index += 1
                continue
            if name in command_policy._GCLOUD_FLAGS_WITH_VALUE:
                if not separator:
                    value = argv[index + 1] if index + 1 < len(argv) else ""
                    index += 1
                flags[canonical] = value
                index += 1
                continue
            return None
        positionals.append((index, token))
        index += 1
    return flags, positionals


def _surface(positionals: list[tuple[int, str]]) -> list[tuple[int, str]]:
    start = 0
    while start < len(positionals) and positionals[start][1] in command_policy._GCLOUD_RELEASE_TRACKS:
        start += 1
    return positionals[start:]


def _flag(flags: dict[str, str], names: frozenset[str] | tuple[str, ...]) -> str:
    for name in names:
        if flags.get(name):
            return flags[name]
    return ""


def _resource_cluster(value: str) -> tuple[str, str, str] | None:
    """(project, location, cluster) from a full resource name, else None."""
    parts = value.split(_RESOURCE_SEPARATOR)
    if (len(parts) == _RESOURCE_PARTS and parts[0] == _RESOURCE_PROJECTS
            and parts[2] in _RESOURCE_LOCATION_KEYS and parts[4] == _RESOURCE_CLUSTERS
            and all(scope_exclude.NAME_PART.match(parts[index]) for index in (1, 3, 5))):
        return parts[1], parts[3], parts[5]
    return None


def _resource_node_pool(value: str) -> tuple[str, str, str] | None:
    """(project, location, cluster) from a node pool's full resource name, else None."""
    head, separator, pool = value.rpartition(_RESOURCE_SEPARATOR)
    head, separator2, key = head.rpartition(_RESOURCE_SEPARATOR)
    if not (separator and separator2 and key == _RESOURCE_NODE_POOLS and scope_exclude.NAME_PART.match(pool)):
        return None
    return _resource_cluster(head)


def _check_cluster(exclusions: scope_exclude.Exclusions, named: str, flags: dict[str, str]) -> None:
    resource = _resource_cluster(named)
    if resource is not None:
        exclusions.check(*resource, include_holds=False)
        return
    if not scope_exclude.NAME_PART.match(named):
        # Neither a bare name nor the canonical resource name (a selfLink URL,
        # a `..` path, an escape): one the broker can't tie to a cluster.
        exclusions.check_unnamed(include_holds=False)
        return
    project = _flag(flags, (PROJECT_FLAG,)) or os.environ.get(DEFAULT_PROJECT_ENV, "")
    given = [name for name in LOCATION_FLAGS if flags.get(name)]
    if len(given) > 1:
        # gcloud takes one of these per command; with two, which it reads isn't
        # something to guess at while a cluster is excluded.
        exclusions.check_unnamed(include_holds=False)
        return
    location = flags[given[0]] if given else ""
    if location:
        exclusions.check(project, location, named, include_holds=False)
    else:
        exclusions.check_name(project, named)


def filter_is_appendable(text: str) -> bool:
    """Whether a Logging filter is safe to wrap in parentheses and AND onto: every
    double-quoted string closed, no single quote or `--` comment outside one,
    and parentheses outside strings balanced and never closing below zero. A
    comment would swallow the closing parenthesis and the clause after it."""
    depth = 0
    in_string = False
    escaped = False
    for position, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == _ESCAPE:
                escaped = True
            elif char == _QUOTE:
                in_string = False
            continue
        if char == _QUOTE:
            in_string = True
        elif char == _SINGLE_QUOTE or text.startswith(_COMMENT, position):
            return False
        elif char == _OPEN:
            depth += 1
        elif char == _CLOSE:
            depth -= 1
            if depth < 0:
                return False
    return not in_string and depth == 0


def gcloud_filter_is_appendable(text: str) -> bool:
    """Whether a gcloud `--filter` is safe to wrap in parentheses and AND onto:
    every string closed (gcloud takes double and single quotes alike) and
    parentheses outside strings balanced and never closing below zero. gcloud's
    filter language has no comments, so `--` (as in a cluster name) is
    ordinary text here."""
    depth = 0
    quote = ""
    escaped = False
    for char in text:
        if quote:
            if escaped:
                escaped = False
            elif char == _ESCAPE:
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in (_QUOTE, _SINGLE_QUOTE):
            quote = char
        elif char == _OPEN:
            depth += 1
        elif char == _CLOSE:
            depth -= 1
            if depth < 0:
                return False
    return not quote and depth == 0


def _combine(text: str, clause: str) -> str:
    """clause ANDed onto a filter, or the clause alone for an empty filter; a
    filter that could swallow the clause is refused."""
    if not text.strip():
        return clause
    if not filter_is_appendable(text):
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, UNREADABLE_FILTER)
    # Each on its own line as well, so nothing on the filter's last line can
    # reach the clause.
    return f"({_NEWLINE}{text}{_NEWLINE}) AND {clause}"


def filter_with_exclusion(text: str, exclusions: scope_exclude.Exclusions) -> str:
    """A Logging filter with the install's exclusion clause ANDed on (the relay's
    `entries:list` body); the filter itself when nothing is excluded."""
    clause = exclusions.log_exclusion_clause()
    return text if clause is None else _combine(text, clause)


def _with_log_exclusion(argv: list[str], surface: list[tuple[int, str]], clause: str) -> list[str]:
    """argv with clause ANDed onto its filter, the one positional after the verb."""
    filters = surface[len(LOGGING_READ):]
    if len(filters) > 1:
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, UNREADABLE_FILTER)
    if not filters:
        verb_index = surface[len(LOGGING_READ) - 1][0]
        return [*argv[:verb_index + 1], clause, *argv[verb_index + 1:]]
    index, text = filters[0]
    return [*argv[:index], _combine(text, clause), *argv[index + 1:]]


def scoped_argv(argv: list[str], exclusions: scope_exclude.Exclusions) -> list[str]:
    """argv with a `logging read` filter scoped to the install's exclusions.

    Called before task confinement and policy, so each judges the command that
    will run. Raises scope_exclude.ExcludedCluster when the filter can't be
    scoped while any cluster is excluded. Returns argv itself when nothing
    applies, an argv whose flags can't be walked included: the gates after
    refuse it with their own rule, and check_cluster_reads refuses it as
    unreadable if it gets that far.
    """
    walked = _gcloud_walk(argv)
    if walked is None:
        return argv
    _, surface, words = walked
    if words[:len(LOGGING_READ)] != LOGGING_READ or _is_help(argv):
        return argv
    clause = exclusions.log_exclusion_clause()
    if clause is None:
        return argv
    return _with_log_exclusion(argv, surface, clause)


class WithheldLogs(Exception):
    """A `logging read` the broker can't hold to the namespace clause."""


def namespace_log_clause(namespaces: frozenset[str]) -> str:
    """One Logging query term that drops the container log entries of every
    namespace in namespaces: a single anchored regex on the namespace label, as
    the exclusion clause is one on the cluster label. It names no cluster, so
    the entries of a namespace with one of these names are dropped on each
    cluster of the project: more than the rule, never less. The caller holds
    each name to the DNS label grammar, so it needs no escaping in the regex
    or the quotes. Each name is written by scope_exclude.spelled, so the clause
    never holds the word that takes gcloud's `--freshness` bound off."""
    names = scope_exclude.LOG_REGEX_OR.join(sorted(scope_exclude.spelled(name) for name in namespaces))
    match = (
        f"{LOG_NAMESPACE_LABEL}{scope_exclude.LOG_REGEX_MATCH}"
        f"{_QUOTE}{scope_exclude.LOG_REGEX_OPEN}{names}{scope_exclude.LOG_REGEX_CLOSE}{_QUOTE}"
    )
    return f"{scope_exclude.LOG_CLAUSE_NOT}{_OPEN}{LOG_CONTAINER_TYPE}{LOG_CLAUSE_AND}{match}{_CLOSE}"


def without_namespace_logs(argv: list[str], namespaces: frozenset[str] | None) -> list[str]:
    """argv with a `logging read` filter that leaves out the container logs of
    namespaces; argv itself for another command.

    For the profile role (credential_proxy), after scoped_argv and before task
    confinement and policy, so each judges the command that will run. Unlike
    scoped_argv it never passes a `logging read` it can't hold: one whose flags
    can't be walked, one whose filter can't take the clause, and any at all
    when namespaces is None or empty (the broker can't name them) raise
    WithheldLogs. A help query gets the clause as each other read does, in
    each spelling of the flag: a clause on a help query changes nothing.
    """
    if not argv or os.path.basename(argv[0]) != GCLOUD:
        return argv
    walked = _gcloud_walk(argv)
    if walked is None:
        if frozenset(LOGGING_READ) <= set(argv):
            raise WithheldLogs(WITHHELD_COMMAND)
        return argv
    _, surface, words = walked
    if words[:len(LOGGING_READ)] != LOGGING_READ:
        return argv
    if not namespaces:
        raise WithheldLogs(WITHHELD_NAMESPACES_UNKNOWN)
    try:
        return _with_log_exclusion(argv, surface, namespace_log_clause(namespaces))
    except scope_exclude.ExcludedCluster as exc:
        raise WithheldLogs(WITHHELD_FILTER) from exc


def filter_without_namespace_logs(
    text: str, exclusions: scope_exclude.Exclusions | None, namespaces: frozenset[str] | None
) -> str:
    """A profile caller's Logging filter (the relay's `entries:list` body) with
    the install's exclusion clause, when it excludes a cluster, and the
    namespace clause (namespace_log_clause) ANDed on, the two as one clause.

    Unlike filter_with_exclusion it returns no filter that it did not check,
    also on an install that excludes nothing and for a caller with no
    exclusions: a filter that could swallow the clause, and each filter when
    namespaces is None or empty (the broker can't name them), raise
    WithheldLogs. A scope file the broker can't read raises
    scope_exclude.ExcludedCluster, as it does for filter_with_exclusion.
    """
    if not namespaces:
        raise WithheldLogs(WITHHELD_NAMESPACES_UNKNOWN)
    excluded = exclusions.log_exclusion_clause() if exclusions is not None else None
    clauses = [clause for clause in (excluded, namespace_log_clause(namespaces)) if clause is not None]
    try:
        return _combine(text, LOG_CLAUSE_AND.join(clauses))
    except scope_exclude.ExcludedCluster as exc:
        raise WithheldLogs(WITHHELD_FILTER) from exc


def check_cluster_reads(argv: list[str], exclusions: scope_exclude.Exclusions) -> None:
    """Raise scope_exclude.ExcludedCluster when a describe or node-pool read names
    an excluded cluster, a serial port read or a node resource describe names
    one's node, boot disk or node group, names it in a spelling the broker can't
    read while any is excluded, or leaves it to gcloud's default while any is.

    Called after task confinement and the policy gates, on the argv that will
    run: a profile caller's then carries its target's project, location and
    cluster, and a command a gate refuses has had its own rule first. A
    `--help` query reads nothing and passes.
    """
    if not argv or os.path.basename(argv[0]) != GCLOUD:
        return
    walked = _gcloud_walk(argv)
    if walked is None:
        if _names_target_command(argv) and _anything_excluded(exclusions):
            raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, UNREADABLE_COMMAND)
        return
    flags, surface, words = walked
    if _is_help(argv):
        return
    if words[:len(SERIAL_PORT_READ)] == SERIAL_PORT_READ:
        _check_node_name(
            exclusions, words[len(SERIAL_PORT_READ):], UNREADABLE_INSTANCE, EXCLUDED_NODE_SERIAL_PORT,
            ids_pass=False,
        )
        return
    for describe in NODE_DESCRIBES:
        if words[:len(describe)] == describe:
            _check_node_name(
                exclusions, words[len(describe):], UNREADABLE_NODE_RESOURCE, EXCLUDED_NODE_RESOURCE,
                ids_pass=True,
            )
            return
    if words[:len(CLUSTERS_DESCRIBE)] == CLUSTERS_DESCRIBE:
        names = words[len(CLUSTERS_DESCRIBE):]
        if names:
            _check_cluster(exclusions, names[0], flags)
        else:
            exclusions.check_unnamed(include_holds=False)
        return
    if words[:_NODE_POOL_WORDS] in NODE_POOL_COMMANDS:
        cluster = flags.get(CLUSTER_FLAG, "")
        pools = words[_NODE_POOL_WORDS:]
        named_pool = pools[0] if pools else ""
        if _RESOURCE_SEPARATOR in named_pool:
            # A positional node pool's full name carries its own cluster.
            resource = _resource_node_pool(named_pool)
            if resource is None:
                exclusions.check_unnamed(include_holds=False)
            else:
                exclusions.check(*resource, include_holds=False)
        if cluster:
            _check_cluster(exclusions, cluster, flags)
        elif _RESOURCE_SEPARATOR not in named_pool:
            # gcloud's container/cluster default, which the broker can't see.
            exclusions.check_unnamed(include_holds=False)
        return


def _check_node_name(
    exclusions: scope_exclude.Exclusions, names: tuple[str, ...], unreadable: str, excluded: str,
    *, ids_pass: bool,
) -> None:
    """Refuse a read of one Compute resource whose name starts like an excluded
    cluster's node's (its instance, boot disk or instance group, which GKE names
    alike). A name the broker can't read as one, or more than one name, is
    refused while anything is excluded; a numeric id passes when `ids_pass`
    says so."""
    pattern = exclusions.node_name_pattern()
    if not names or pattern is None:
        return
    if len(names) > 1:
        # Each of these reads takes one resource; the check reads one.
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, unreadable)
    # gcloud also takes the resource's URL or relative resource name; its last
    # segment is the name.
    name = names[0].rstrip(_RESOURCE_SEPARATOR).rsplit(_RESOURCE_SEPARATOR, 1)[-1]
    if ids_pass and RESOURCE_ID.fullmatch(name):
        return
    if not scope_exclude.INSTANCE_NAME.fullmatch(name):
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, unreadable)
    if re.match(pattern, name):
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, excluded.format(name=name))


def _gcloud_walk(argv: list[str]) -> tuple[dict[str, str], list[tuple[int, str]], tuple[str, ...]] | None:
    """(flags, surface positionals, surface words) of a gcloud argv, or None for
    another executable or an argv whose flags can't be walked."""
    if not argv or os.path.basename(argv[0]) != GCLOUD:
        return None
    walked = _walk(argv)
    if walked is None:
        return None
    flags, positionals = walked
    surface = _surface(positionals)
    return flags, surface, tuple(word for _, word in surface)


def _is_help(argv: list[str]) -> bool:
    """Whether argv is a help query as the policy gate reads one
    (command_policy._gcloud_asks_for_help): a bare `--help` or `-h`, or one
    valued true. Another value (`--help=false`, `--help=`) is a read for the
    policy gate, so it is a read here."""
    return command_policy._gcloud_asks_for_help(argv)


def _names_target_command(argv: list[str]) -> bool:
    present = set(argv)
    return any(words <= present for words in _TARGET_WORD_SETS)


def _anything_excluded(exclusions: scope_exclude.Exclusions) -> bool:
    try:
        return exclusions.log_exclusion_clause() is not None
    except scope_exclude.ExcludedCluster:
        return True


def scoped_listing_argv(argv: list[str], exclusions: scope_exclude.Exclusions) -> list[str]:
    """argv with a project-wide listing's `--filter` scoped to the install's
    exclusions: `container clusters list` drops excluded clusters by name,
    `container operations list` drops operations on them, the Compute node
    listings drop their nodes' resources, and the asset search drops the
    cluster (_listing_clause). gcloud
    applies `--filter` before any `--format`, so every output format is covered.
    The names match in any project and location, more than the exclusion,
    never less. A caller's filter the clause can't be ANDed onto safely is
    refused while any cluster is excluded; a repeated `--filter` keeps its last
    value, as gcloud reads it. Returns argv itself when nothing applies.
    """
    clause = listing_clause(argv, exclusions)
    if clause is None:
        return argv
    flags, _, _ = _gcloud_walk(argv)
    caller_filter = flags.get(FILTER_FLAG, "")
    if caller_filter.strip() and not gcloud_filter_is_appendable(caller_filter):
        raise scope_exclude.ExcludedCluster(scope_exclude.RULE_EXCLUDED_CLUSTER, UNREADABLE_LISTING_FILTER)
    combined = f"({caller_filter}){LISTING_FILTER_JOIN}{clause}" if caller_filter.strip() else clause
    return [*_without_flag(argv, FILTER_FLAG), f"{FILTER_FLAG}={combined}"]


def listing_clause(argv: list[str], exclusions: scope_exclude.Exclusions) -> str | None:
    """The clause scoped_listing_argv ANDs onto argv's `--filter`, or None
    when it leaves argv as it is. The proxy keeps it so the compute metadata
    rule can tell the broker's clause from the caller's filter
    (instance_metadata.check_argv)."""
    walked = _gcloud_walk(argv)
    if walked is None or _is_help(argv):
        return None
    return _listing_clause(walked[2], exclusions)


def caller_part_of_filter(value: str, clause: str) -> str | None:
    """The caller's part of a `--filter` value that scoped_listing_argv built
    with exactly `clause`: None when the caller passed no filter, the caller's
    text when the value is `(<text>) AND <clause>`, and the value itself
    otherwise, so a filter the broker didn't build is judged whole."""
    if value == clause:
        return None
    suffix = f"){LISTING_FILTER_JOIN}{clause}"
    if value.startswith("(") and value.endswith(suffix):
        return value[1:-len(suffix)]
    return value


def _listing_clause(words: tuple[str, ...], exclusions: scope_exclude.Exclusions) -> str | None:
    """The clause that drops excluded clusters from the listing `words` name,
    or None for another command or an install that excludes nothing."""
    if words[:len(CLUSTERS_LIST)] == CLUSTERS_LIST:
        template = LISTING_NAME_CLAUSE
    elif words[:len(OPERATIONS_LIST)] == OPERATIONS_LIST:
        template = LISTING_OPERATION_CLAUSE
    elif words[:len(ASSET_SEARCH)] == ASSET_SEARCH:
        template = LISTING_ASSET_CLAUSE
    elif words[:len(DISKS_LIST)] == DISKS_LIST:
        template = LISTING_DISK_CLAUSE
    elif words[:len(SNAPSHOTS_LIST)] == SNAPSHOTS_LIST:
        template = LISTING_SNAPSHOT_CLAUSE
    elif words[:len(SOLE_TENANT_NODES_LIST)] == SOLE_TENANT_NODES_LIST:
        template = LISTING_SOLE_TENANT_CLAUSE
    elif any(words[:len(listing)] == listing for listing in NODE_LISTINGS):
        template = LISTING_NODE_CLAUSE
    else:
        return None
    pattern = exclusions.excluded_names_pattern()
    if pattern is None:
        return None
    node = exclusions.node_name_pattern()
    if node is None:
        return None
    names = pattern[len(scope_exclude.LOG_REGEX_OPEN):-len(scope_exclude.LOG_REGEX_CLOSE)]
    prefixes = node[len(scope_exclude.NODE_NAME_START):-len(scope_exclude.NODE_NAME_END)]
    return template.format(
        pattern=pattern,
        names=names,
        node=node,
        node_tail=node[len(_REGEX_ANCHOR):],
        segment=f"{scope_exclude.NODE_SEGMENT_START}{prefixes}{scope_exclude.NODE_NAME_END}",
    )


def _without_flag(argv: list[str], name: str) -> list[str]:
    """argv less every `name=value` and `name value` occurrence."""
    out: list[str] = []
    skip = False
    for token in argv:
        if skip:
            skip = False
            continue
        if token == name:
            skip = True
            continue
        if token.startswith(name + "="):
            continue
        out.append(token)
    return out


def filtered_cluster_list(body: bytes, project: str, exclusions: scope_exclude.Exclusions) -> bytes:
    """A projected `clusters.list` answer (api_policy.project_gke_cluster_list)
    less the clusters the install excludes, judged by their own project, location
    and name. Raises ExcludedCluster when the scope file can't be read."""
    answer = json.loads(body)
    kept = []
    for row in answer.get(_CLUSTER_LIST_KEY, []):
        try:
            exclusions.check(project, row.get(_ROW_LOCATION, ""), row.get(_ROW_NAME, ""), include_holds=False)
        except scope_exclude.ExcludedCluster as exc:
            if exc.rule == scope_exclude.RULE_EXCLUDE_UNREADABLE:
                raise
            continue
        kept.append(row)
    return json.dumps({**answer, _CLUSTER_LIST_KEY: kept}, separators=(",", ":")).encode()
