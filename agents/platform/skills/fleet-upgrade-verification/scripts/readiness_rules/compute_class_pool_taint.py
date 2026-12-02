"""
Entry 12 of docs/designs/upgrade-failure-catalogue.md (node labels and taints): a node pool
carries the `cloud.google.com/compute-class` label without a matching `NoSchedule` or
`NoExecute` taint across the GKE 1.35 Cluster Autoscaler pre-filtering boundary.

On GKE 1.35 (tested on 1.34.13-gke.1051000, 1.35.8-gke.1796000, and 1.36.4-gke.2377000),
 the scheduler places untargeted pods onto an untainted compute-class node pool while it has
room, and once the pool is full Cluster Autoscaler pre-filtering skips the pool for pods that
do not select the class in `nodeSelector` or required `nodeAffinity`, leaving those pods
Pending with no scale-up. A pool with the matching `cloud.google.com/compute-class=<class>`
`NoSchedule` or `NoExecute` taint repels pods that do not tolerate and select the class, and a
target on 1.34 or 1.36 is outside the affected boundary. The rule emits a per-pool risk with
taint and selector remediation; `CAN_BLOCK` is False because the upgrade itself completes and
the failure affects autoscaler scale-up for untargeted pods.

Source: https://docs.cloud.google.com/kubernetes-engine/docs/how-to/about-custom-compute-classes
"""

import readiness_rules as rules
import upgrade_shape_tables as tables

RULE_ID = "compute-class-pool-taint"
ENTRY = 12
CAN_BLOCK = False

KIND_NODE_POOL = "NodePool"
NODE_POOL_OBJECT_FORMAT = "NodePool/{name}"
NODE_POOLS_KEY = "nodePools"
POOL_NAME_KEY = "name"
POOL_VERSION_KEY = "version"
POOL_PARSED_KEY = "parsed"
POOL_LABELS_KEY = "labels"
POOL_TAINTS_KEY = "taints"
TAINT_KEY_FIELD = "key"
TAINT_VALUE_FIELD = "value"
TAINT_EFFECT_FIELD = "effect"
AUTOPILOT_KEY = "autopilot"
AUTOPILOT_ENABLED_KEY = "enabled"
MASTER_VERSION_KEY = "currentMasterVersion"
MEMBER_MASTER_VERSION_KEY = "control_plane_version"
MEMBER_TARGET_VERSION_KEY = "target_version"
MINOR_PARTS = 2

FINDING_TEXT = (
    "pool {pool} carries label {label}={compute_class} without a matching "
    "{taint_key}={compute_class}:NoSchedule (or NoExecute) taint; on GKE 1.35 Cluster "
    "Autoscaler pre-filtering skips untainted compute-class pools for pods that do not select "
    "the class in nodeSelector or required nodeAffinity, blocking scale-up; add taint "
    "{taint_key}={compute_class}:NoSchedule to the node pool and select "
    "{label}: {compute_class} in workload nodeSelector or required nodeAffinity, or remove "
    "the {label} label from the pool"
)


def _to_minor(version) -> tuple[int, int] | None:
    """Extracts `(major, minor)` from a version tuple or string, or None."""
    if isinstance(version, (tuple, list)) and len(version) >= MINOR_PARTS:
        first, second = version[0], version[1]
        if isinstance(first, int) and not isinstance(first, bool) and isinstance(second, int) and not isinstance(second, bool):
            return first, second
    if isinstance(version, str):
        return tables.parse_minor(version)
    return None


def _is_autopilot(cluster: dict | None, context: dict | None) -> bool:
    if isinstance(context, dict) and rules.CONTEXT_AUTOPILOT in context:
        return bool(context[rules.CONTEXT_AUTOPILOT])
    if isinstance(cluster, dict):
        return bool((cluster.get(AUTOPILOT_KEY) or {}).get(AUTOPILOT_ENABLED_KEY))
    return False


def _resolve_target_minor(cluster: dict | None, member: dict | None, target, context: dict | None) -> tuple[int, int] | None:
    minor = _to_minor(target)
    if minor is not None:
        return minor
    if isinstance(context, dict):
        minor = _to_minor(context.get(rules.CONTEXT_TARGET_TEXT))
        if minor is not None:
            return minor
    if isinstance(member, dict):
        minor = _to_minor(member.get(MEMBER_TARGET_VERSION_KEY))
        if minor is not None:
            return minor
    if isinstance(cluster, dict):
        return _to_minor(cluster.get(MEMBER_TARGET_VERSION_KEY))
    return None


def _resolve_target_text(cluster: dict | None, member: dict | None, target, context: dict | None) -> str | None:
    if isinstance(target, str) and target.strip():
        return target.strip()
    if isinstance(context, dict) and isinstance(context.get(rules.CONTEXT_TARGET_TEXT), str):
        return context[rules.CONTEXT_TARGET_TEXT]
    if isinstance(member, dict) and isinstance(member.get(MEMBER_TARGET_VERSION_KEY), str):
        return member[MEMBER_TARGET_VERSION_KEY]
    if isinstance(cluster, dict) and isinstance(cluster.get(MEMBER_TARGET_VERSION_KEY), str):
        return cluster[MEMBER_TARGET_VERSION_KEY]
    minor = _to_minor(target)
    return tables.format_minor(minor) if minor is not None else None


def _resolve_master_minor(cluster: dict | None, member: dict | None, context: dict | None) -> tuple[int, int] | None:
    if isinstance(context, dict):
        minor = _to_minor(context.get(rules.CONTEXT_MASTER))
        if minor is not None:
            return minor
    if isinstance(cluster, dict):
        minor = _to_minor(cluster.get(MASTER_VERSION_KEY))
        if minor is not None:
            return minor
    if isinstance(member, dict):
        return _to_minor(member.get(MEMBER_MASTER_VERSION_KEY))
    return None


def _pool_records(cluster: dict | None, context: dict | None) -> list[dict]:
    """Combines `cluster.nodePools` and `context['pools']` in pool order."""
    raw_pools = (cluster.get(NODE_POOLS_KEY) or []) if isinstance(cluster, dict) else []
    ctx_pools = (context.get(rules.CONTEXT_POOLS) or []) if isinstance(context, dict) else []
    raw_by_name = {
        str(p.get(POOL_NAME_KEY) or ""): p
        for p in raw_pools
        if isinstance(p, dict) and p.get(POOL_NAME_KEY)
    }
    if ctx_pools:
        merged = []
        seen = set()
        for p in ctx_pools:
            if not isinstance(p, dict):
                continue
            name = str(p.get(POOL_NAME_KEY) or "")
            raw = raw_by_name.get(name, {})
            combined = {**raw, **p}
            if not combined.get("config") and isinstance(raw.get("config"), dict):
                combined["config"] = raw["config"]
            merged.append(combined)
            seen.add(name)
        for p in raw_pools:
            if isinstance(p, dict) and str(p.get(POOL_NAME_KEY) or "") not in seen:
                merged.append(p)
        return merged
    return [p for p in raw_pools if isinstance(p, dict)]


def _nodes_by_pool(read) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for item in rules.items_of_kind(rules.read_items(read), rules.KIND_NODE):
        pool_name = rules.node_pool(item)
        if pool_name:
            grouped.setdefault(pool_name, []).append(item)
    return grouped


def _pool_compute_class(pool: dict, pool_nodes: list[dict] | None = None) -> str:
    config = rules.pool_config(pool)
    labels = config.get(POOL_LABELS_KEY)
    if not isinstance(labels, dict):
        labels = pool.get(POOL_LABELS_KEY)
    if isinstance(labels, dict):
        value = labels.get(tables.COMPUTE_CLASS_LABEL)
        if value is not None and str(value).strip():
            return str(value).strip()
    for node_obj in pool_nodes or []:
        node_labels = (node_obj.get("metadata") or {}).get(POOL_LABELS_KEY)
        if isinstance(node_labels, dict):
            value = node_labels.get(tables.COMPUTE_CLASS_LABEL)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def _taints_carry_compute_class(taints, compute_class: str) -> bool:
    for taint in taints or []:
        if not isinstance(taint, dict):
            continue
        if (
            taint.get(TAINT_KEY_FIELD) == tables.COMPUTE_CLASS_TAINT_KEY
            and str(taint.get(TAINT_VALUE_FIELD) or "") == compute_class
            and taint.get(TAINT_EFFECT_FIELD) in tables.COMPUTE_CLASS_TAINT_EFFECTS
        ):
            return True
    return False


def has_matching_compute_class_taint(pool: dict, compute_class: str, pool_nodes: list[dict] | None = None) -> bool:
    """Whether `pool` carries a `NoSchedule` or `NoExecute` taint for `compute_class`."""
    if not compute_class:
        return False
    config = rules.pool_config(pool)
    taints = config.get(POOL_TAINTS_KEY)
    if not isinstance(taints, list):
        taints = pool.get(POOL_TAINTS_KEY)
    if _taints_carry_compute_class(taints, compute_class):
        return True
    if pool_nodes:
        return all(_taints_carry_compute_class((n.get("spec") or {}).get(POOL_TAINTS_KEY), compute_class) for n in pool_nodes)
    return False


def _in_prefilter_boundary(minor: tuple[int, int] | None) -> bool:
    return (
        minor is not None
        and tables.COMPUTE_CLASS_PREFILTER_MIN_MINOR <= minor <= tables.COMPUTE_CLASS_PREFILTER_MAX_MINOR
    )


def _version_affected(
    pool_minor: tuple[int, int] | None,
    master_minor: tuple[int, int] | None,
    target_minor: tuple[int, int] | None,
) -> bool:
    """Whether the upgrade target (or running minor when no target is given) lands in the GKE 1.35 boundary."""
    if target_minor is not None:
        return _in_prefilter_boundary(target_minor)
    current_minor = pool_minor if pool_minor is not None else master_minor
    return _in_prefilter_boundary(current_minor)


def _transition_label(
    pool_minor: tuple[int, int] | None,
    master_minor: tuple[int, int] | None,
    target_minor: tuple[int, int] | None,
) -> str:
    current = pool_minor if pool_minor is not None else master_minor
    effective_target = target_minor if target_minor is not None else current
    if current is not None and effective_target is not None and current != effective_target:
        return f"{tables.format_minor(current)} -> {tables.format_minor(effective_target)}"
    if effective_target is not None:
        return f"on {tables.format_minor(effective_target)}"
    return "on 1.35"


def check_compute_class_pool_taint(
    cluster: dict,
    member: dict | None = None,
    read=None,
    target=None,
    context: dict | None = None,
) -> dict:
    """Grades every node pool in `cluster` for an untainted `cloud.google.com/compute-class` label across GKE 1.35."""
    out = rules.new_result()
    if _is_autopilot(cluster, context):
        return out
    target_minor = _resolve_target_minor(cluster, member, target, context)
    target_text = _resolve_target_text(cluster, member, target, context)
    master_minor = _resolve_master_minor(cluster, member, context)
    nodes_by_pool = _nodes_by_pool(read)
    for pool in _pool_records(cluster, context):
        pool_name = str(pool.get(POOL_NAME_KEY) or "")
        pool_nodes = nodes_by_pool.get(pool_name, [])
        compute_class = _pool_compute_class(pool, pool_nodes)
        if not compute_class:
            continue
        if has_matching_compute_class_taint(pool, compute_class, pool_nodes):
            continue
        pool_minor = _to_minor(pool.get(POOL_PARSED_KEY)) or _to_minor(pool.get(POOL_VERSION_KEY))
        if not _version_affected(pool_minor, master_minor, target_minor):
            continue
        transition = _transition_label(pool_minor, master_minor, target_minor)
        detail = FINDING_TEXT.format(
            pool=pool_name,
            label=tables.COMPUTE_CLASS_LABEL,
            compute_class=compute_class,
            taint_key=tables.COMPUTE_CLASS_TAINT_KEY,
        )
        out["risks"].append(
            {
                "rule": RULE_ID,
                "entry": ENTRY,
                "grade": rules.GRADE_RISK,
                "kind": KIND_NODE_POOL,
                "namespace": "",
                "name": pool_name,
                "object": NODE_POOL_OBJECT_FORMAT.format(name=pool_name),
                "pool": pool_name,
                "compute_class": compute_class,
                "transition": transition,
                "pool_version": pool.get(POOL_VERSION_KEY),
                "target_version": target_text,
                "detail": detail,
            }
        )
    return out


def evaluate(cluster: dict, member: dict, read, target, context: dict) -> dict:
    return check_compute_class_pool_taint(cluster, member, read, target, context)


def describe(finding: dict) -> str:
    detail = finding.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail
    return FINDING_TEXT.format(
        pool=finding.get("pool", ""),
        label=tables.COMPUTE_CLASS_LABEL,
        compute_class=finding.get("compute_class", ""),
        taint_key=tables.COMPUTE_CLASS_TAINT_KEY,
    )


check_compute_class_pool_taint.RULE_ID = RULE_ID
check_compute_class_pool_taint.ENTRY = ENTRY
check_compute_class_pool_taint.CAN_BLOCK = CAN_BLOCK
check_compute_class_pool_taint.evaluate = evaluate
check_compute_class_pool_taint.describe = describe
