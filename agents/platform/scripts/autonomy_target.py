"""Shared cluster/environment target resolution and pre-merge reconciler safety guard.

Resolves a pull request's changed paths to a verified GKE cluster/environment
(either via ``clusters/<name>/`` + live GKE cluster labels across ``GKE_PROJECTS``,
or via declared ``environments:`` path/branch bindings in
``.kube-agents/automation.yaml``), and verifies pre-merge that no GitOps
reconciler (Argo CD ``Application``, Flux ``Kustomization``, Config Sync
``RootSync``/``RepoSync``) outside the resolved cluster/environment syncs any
of the changed paths.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import automation_rules
import automerge_edit
import clean_merges
import scope_exclude

LOGGER = logging.getLogger("autonomy_target")

GKE_PROJECTS_ENV = "GKE_PROJECTS"
GKE_PROJECT_ID_ENV = "GKE_PROJECT_ID"
GKE_CLUSTER_COORD_RE = re.compile(
    r"^([a-z][a-z0-9-]{4,28}[a-z0-9])/([a-z][a-z0-9-]{0,62})/([a-z][a-z0-9-]{0,39})$"
)
GKE_CLUSTER_SHORT_NAME_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?$")
GKE_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
GKE_SELF_LINK_RE = re.compile(r"/projects/([^/]+)/(?:locations|zones)/([^/]+)/clusters/([^/?#]+)")

GCLOUD_CLUSTER_LIST_PREFIX = ("gcloud", "container", "clusters", "list")
GCLOUD_CLUSTER_LIST_FORMAT = "--format=json(name,location,selfLink,resourceLabels)"
GCLOUD_FILTER_PREFIX = "--filter=name="
GCLOUD_PROJECT_FLAG = "--project"
PROJECT_SEPARATOR = ","
GKE_CONTEXT_PREFIX = "gke_"
GKE_CONTEXT_SEP = "_"
PATH_SEP = "/"
PARENT_DIR_SEGMENT = ".."
CURRENT_DIR_SEGMENT = "."
REFS_HEADS_PREFIX = "refs/heads/"

SOURCE_CLUSTER_TREE = "cluster_tree"
SOURCE_DECLARED_ENV = "declared_environment"

ARGO_APPLICATIONS = "applications.argoproj.io"
FLUX_KUSTOMIZATIONS = "kustomizations.kustomize.toolkit.fluxcd.io"
FLUX_GIT_REPOSITORIES = "gitrepositories.source.toolkit.fluxcd.io"
CONFIGSYNC_ROOTSYNCS = "rootsyncs.configsync.gke.io"
CONFIGSYNC_REPOSYNCS = "reposyncs.configsync.gke.io"
RECONCILER_RESOURCES = (
    ARGO_APPLICATIONS,
    FLUX_KUSTOMIZATIONS,
    FLUX_GIT_REPOSITORIES,
    CONFIGSYNC_ROOTSYNCS,
    CONFIGSYNC_REPOSYNCS,
)
CONFIGSYNC_RESOURCES = (CONFIGSYNC_ROOTSYNCS, CONFIGSYNC_REPOSYNCS)

KUBECTL_CMD = "kubectl"
KUBECTL_GET = "get"
KUBECTL_ALL_NS = "-A"
KUBECTL_OUTPUT_FLAG = "-o"
KUBECTL_OUTPUT_JSON = "json"
RECONCILER_CHUNK_SIZE = 100
KUBECTL_CHUNK_SIZE_FLAG = f"--chunk-size={RECONCILER_CHUNK_SIZE}"

ARGO_IN_CLUSTER_SERVERS = frozenset(
    {
        "",
        "https://kubernetes.default.svc",
        "https://kubernetes.default.svc.cluster.local",
    }
)
ARGO_IN_CLUSTER_NAMES = frozenset({"", "in-cluster"})
EXTERNAL_REF_FILENAMES = frozenset(
    {
        "kustomization.yaml",
        "kustomization.yml",
        "Kustomization",
        "Chart.yaml",
    }
)
DEFAULT_BRANCH_REFS = frozenset({"", "HEAD"})
NOT_SERVED_MARKERS = ("doesn't have a resource type",)
GIT_SOURCE_TYPE = "git"
FLUX_GIT_REPO_KIND = "GitRepository"
FLUX_NON_BRANCH_REF_KEYS = ("tag", "semver", "commit")
KIND_APPLICATION = "Application"
KIND_KUSTOMIZATION = "Kustomization"
KIND_ROOTSYNC = "RootSync"
KIND_REPOSYNC = "RepoSync"
UNLABELLED_ENV = "unlabelled"
LOG_ERR_LIMIT = 400

ERR_NO_FILES = "no changed files to bind to a cluster"
ERR_INVALID_COORD = "invalid cluster coordinate"
ERR_COORD_MISMATCH = "cluster coordinate does not match changed paths"
ERR_NOT_SINGLE_TREE = "changed files do not all belong to a single cluster's tree (`clusters/<name>/`)"
ERR_INVALID_DIR = "invalid cluster directory name"
ERR_NO_READER = "this broker has no cluster reader"
ERR_LABELS_UNREAD = "the cluster's labels could not be read"
ERR_NO_ENV_LABEL = "the cluster declares no environment label"
ERR_RECONCILER_REPO_UNKNOWN = "reconciler safety check failed: repository URL could not be resolved"
ERR_RECONCILER_FLEET_UNREAD = "reconciler safety check failed: fleet clusters could not be listed"
ERR_RECONCILER_NO_CLUSTERS = "reconciler safety check failed: no fleet clusters found to verify reconciler scope"
ERR_RECONCILER_COORD_INCOMPLETE = "reconciler safety check failed: cluster coordinate is incomplete"
ERR_RECONCILER_READ_FAILED = "reconciler safety check failed: cluster reconcilers could not be read"
ERR_RECONCILER_EXCLUDED_CLUSTER = "reconciler safety check failed: an excluded cluster cannot be inspected"
ERR_RECONCILER_EXTERNAL_DEST = "changed paths are synced by a reconciler targeting an external cluster"
ERR_RECONCILER_OTHER_CLUSTER = "changed paths are also synced by a reconciler on another cluster"
ERR_RECONCILER_OTHER_ENV = "changed paths are synced by a reconciler in another environment"

ClusterReader = Callable[[list[str], str], tuple[int, str, str]]


@dataclass(frozen=True)
class ClusterRef:
    """Verified GKE cluster coordinate and environment label."""

    project: str
    location: str
    name: str
    environment: str

    @property
    def coordinate(self) -> str:
        return f"{self.project}{PATH_SEP}{self.location}{PATH_SEP}{self.name}"

    @property
    def context(self) -> str:
        return f"{GKE_CONTEXT_PREFIX}{self.project}{GKE_CONTEXT_SEP}{self.location}{GKE_CONTEXT_SEP}{self.name}"


@dataclass(frozen=True)
class ResolvedTarget:
    """Result of resolving changed paths to a target cluster and/or environment."""

    environment: str = automation_rules.UNKNOWN_ENVIRONMENT
    cluster: ClusterRef | None = None
    source: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.environment != automation_rules.UNKNOWN_ENVIRONMENT


@dataclass(frozen=True)
class ReconcilerMatch:
    """One GitOps reconciler on a cluster that syncs at least one changed path."""

    kind: str
    namespace: str
    name: str
    external_destination: bool = False


@dataclass(frozen=True)
class ReconcilerCheckResult:
    """Verdict from pre-merge fleet reconciler-to-cluster verification."""

    allowed: bool
    reason: str = ""
    checked_clusters: int = 0
    matching_clusters: tuple[str, ...] = ()


def parse_gke_cluster(value: str) -> tuple[str, str, str] | None:
    """Parse ``<project>/<location>/<name>`` into a 3-tuple, or None if invalid."""
    match = GKE_CLUSTER_COORD_RE.fullmatch(value)
    return (match.group(1), match.group(2), match.group(3)) if match else None


def configured_gke_projects() -> tuple[list[str], bool]:
    """Return ``(project_ids, valid)`` from ``GKE_PROJECTS`` or ``GKE_PROJECT_ID``."""
    raw = os.environ.get(GKE_PROJECTS_ENV, "").strip() or os.environ.get(GKE_PROJECT_ID_ENV, "").strip()
    project_ids: list[str] = []
    if not raw:
        return project_ids, True
    for part in raw.split(PROJECT_SEPARATOR):
        cand = part.strip()
        if not cand:
            continue
        if not GKE_PROJECT_ID_RE.fullmatch(cand):
            return [], False
        if cand not in project_ids:
            project_ids.append(cand)
    return project_ids, True


def _parse_cluster_item(item: dict[str, Any], queried_project: str) -> ClusterRef | None:
    raw_name = item.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    name = raw_name.strip()
    raw_loc = item.get("location")
    location = raw_loc.strip() if isinstance(raw_loc, str) else ""
    project = queried_project
    raw_link = item.get("selfLink")
    if isinstance(raw_link, str):
        m_link = GKE_SELF_LINK_RE.search(raw_link)
        if m_link:
            project = m_link.group(1)
            if not location:
                location = m_link.group(2)
    labels = item.get("resourceLabels") or {}
    env = automation_rules.cluster_environment(labels) if isinstance(labels, dict) else ""
    return ClusterRef(project=project, location=location, name=name, environment=env)


def _list_clusters(
    cluster_read: ClusterReader,
    *,
    name_filter: str = "",
) -> tuple[list[ClusterRef], str]:
    project_ids, valid = configured_gke_projects()
    if not valid:
        return [], ERR_LABELS_UNREAD
    query_projects = project_ids if project_ids else [""]
    found: list[ClusterRef] = []
    seen_coords: set[tuple[str, str, str]] = set()
    for proj in query_projects:
        argv = [*GCLOUD_CLUSTER_LIST_PREFIX]
        if name_filter:
            argv.append(f"{GCLOUD_FILTER_PREFIX}{name_filter}")
        argv.append(GCLOUD_CLUSTER_LIST_FORMAT)
        if proj:
            argv.extend([GCLOUD_PROJECT_FLAG, proj])
        code, out, err = cluster_read(argv, "")
        if code != 0:
            LOGGER.info(
                "target resolve: cluster list failed filter=%s project=%s exit=%s: %s",
                name_filter,
                proj,
                code,
                err[:LOG_ERR_LIMIT],
            )
            return [], ERR_LABELS_UNREAD
        try:
            items = json.loads(out or "[]")
        except json.JSONDecodeError:
            return [], ERR_LABELS_UNREAD
        if not isinstance(items, list):
            return [], ERR_LABELS_UNREAD
        for item in items:
            if not isinstance(item, dict):
                continue
            if name_filter and item.get("name") != name_filter:
                continue
            ref = _parse_cluster_item(item, proj)
            if ref is None:
                continue
            coord_key = (ref.project, ref.location, ref.name)
            if coord_key in seen_coords and ref.project and ref.location:
                continue
            seen_coords.add(coord_key)
            found.append(ref)
    return found, ""


def resolve_target(
    changed_paths: Sequence[str],
    *,
    explicit_cluster: Any = None,
    rules: automation_rules.Rules | None = None,
    base: str = "",
    cluster_read: ClusterReader | None = None,
    cluster_exclusions: Any = None,
) -> ResolvedTarget:
    """Resolve verified target cluster and environment from ``changed_paths``.

    Matches ``clusters/<name>/`` against live GKE cluster labels across
    ``GKE_PROJECTS``/``GKE_PROJECT_ID``, or falls back to declared
    ``rules.environments`` path/branch bindings. Fails closed when paths span
    multiple clusters or environments, touch an excluded cluster, or cluster
    labels cannot be uniquely verified.
    """
    if not changed_paths:
        return ResolvedTarget(error=ERR_NO_FILES)

    explicit_target: tuple[str, str, str] | None = None
    if explicit_cluster is not None:
        if not isinstance(explicit_cluster, str) or not explicit_cluster.strip():
            return ResolvedTarget(error=ERR_INVALID_COORD)
        explicit_target = parse_gke_cluster(explicit_cluster.strip())
        if explicit_target is None:
            return ResolvedTarget(error=ERR_INVALID_COORD)

    clusters = {automerge_edit.cluster_of(p) for p in changed_paths}
    if None in clusters or len(clusters) != 1:
        if explicit_target is not None:
            return ResolvedTarget(error=ERR_COORD_MISMATCH)
        if rules is not None and rules.environments:
            decl_env, decl_err = automation_rules.resolve_declared_environment(rules, changed_paths, base)
            if decl_err:
                return ResolvedTarget(error=decl_err)
            if decl_env:
                if cluster_exclusions is not None:
                    try:
                        cluster_exclusions.check_unnamed(include_holds=False)
                    except scope_exclude.ExcludedCluster as exc:
                        LOGGER.info("target resolve: unnamed scope exclusion active for declared env=%s: %s", decl_env, exc)
                        return ResolvedTarget(error=ERR_LABELS_UNREAD)
                return ResolvedTarget(environment=decl_env, cluster=None, source=SOURCE_DECLARED_ENV)
        return ResolvedTarget(error=ERR_NOT_SINGLE_TREE)

    short_name = next(iter(clusters))
    assert short_name is not None
    if not GKE_CLUSTER_SHORT_NAME_RE.fullmatch(short_name):
        return ResolvedTarget(error=ERR_INVALID_DIR)
    if explicit_target is not None and explicit_target[2] != short_name:
        return ResolvedTarget(error=ERR_COORD_MISMATCH)
    if cluster_read is None:
        return ResolvedTarget(error=ERR_NO_READER)

    matches, list_err = _list_clusters(cluster_read, name_filter=short_name)
    if list_err:
        return ResolvedTarget(error=list_err)
    if len(matches) != 1:
        LOGGER.info("target resolve: expected 1 cluster named %r, found %s", short_name, len(matches))
        return ResolvedTarget(error=ERR_LABELS_UNREAD)

    match = matches[0]
    if cluster_exclusions is not None:
        try:
            if match.project and match.location:
                cluster_exclusions.check(match.project, match.location, match.name, include_holds=False)
            else:
                cluster_exclusions.check_unnamed(include_holds=False)
        except scope_exclude.ExcludedCluster as exc:
            LOGGER.info("target resolve: excluded cluster %s: %s", short_name, exc)
            return ResolvedTarget(error=ERR_LABELS_UNREAD)

    if explicit_target is not None:
        exp_proj, exp_loc, _ = explicit_target
        if not match.project or not match.location or exp_proj != match.project or exp_loc != match.location:
            LOGGER.info(
                "target resolve: caller cluster coordinate %s/%s/%s disagreed with resolved %s/%s/%s",
                exp_proj,
                exp_loc,
                short_name,
                match.project,
                match.location,
                short_name,
            )
            return ResolvedTarget(error=ERR_LABELS_UNREAD)

    if not match.environment:
        LOGGER.info("target resolve: cluster %s declares no environment label", short_name)
        return ResolvedTarget(error=ERR_NO_ENV_LABEL)
    return ResolvedTarget(environment=match.environment, cluster=match, source=SOURCE_CLUSTER_TREE)


def _dir_key(value: object) -> tuple[str, bool]:
    """Normalize a repository directory prefix; returns ``(prefix, has_traversal)``."""
    parts: list[str] = []
    for part in str(value or "").strip().split(PATH_SEP):
        if part == PARENT_DIR_SEGMENT:
            return "", True
        if part not in ("", CURRENT_DIR_SEGMENT):
            parts.append(part)
    return PATH_SEP.join(parts), False


def _holds(directory: object, norm_paths: Sequence[str]) -> bool:
    """Whether any normalized path in ``norm_paths`` lies within ``directory``."""
    prefix, has_traversal = _dir_key(directory)
    if has_traversal or not prefix or any(not path for path in norm_paths):
        return True
    prefix_slash = prefix + PATH_SEP
    return any(path == prefix or path.startswith(prefix_slash) for path in norm_paths)


def _branch_matches(ref_value: object, base: str) -> bool:
    ref = str(ref_value or "").strip()
    if not base or ref in DEFAULT_BRANCH_REFS:
        return True
    if ref.startswith(REFS_HEADS_PREFIX):
        ref = ref[len(REFS_HEADS_PREFIX):]
    return ref == base


def _flux_ref_matches(spec_ref: Any, base: str) -> bool:
    if not isinstance(spec_ref, dict) or not spec_ref:
        return True
    if spec_ref.get("name"):
        return _branch_matches(spec_ref.get("name"), base)
    if any(spec_ref.get(k) for k in FLUX_NON_BRANCH_REF_KEYS):
        return False
    if spec_ref.get("branch"):
        return _branch_matches(spec_ref.get("branch"), base)
    return True


def _directory_covers(
    directory: object,
    norm_paths: Sequence[str],
    norm_external_refs: Sequence[str] | None,
) -> bool:
    """Whether a reconciler at ``directory`` covers ``norm_paths`` directly or via external-ref files."""
    if _holds(directory, norm_paths):
        return True
    if norm_external_refs is None:
        return True
    return bool(norm_external_refs) and _holds(directory, norm_external_refs)


def _argo_helm_has_parent_ref(src: Mapping[str, Any]) -> bool:
    helm = src.get("helm")
    if not isinstance(helm, dict):
        return False
    value_files = helm.get("valueFiles")
    if not isinstance(value_files, list):
        return False
    return any(_dir_key(vf)[1] for vf in value_files)


def _configsync_ref_matches(git: Mapping[str, Any], base: str) -> bool:
    revision = str(git.get("revision") or "").strip()
    if revision and revision not in DEFAULT_BRANCH_REFS:
        return _branch_matches(revision, base)
    return _branch_matches(git.get("branch"), base)


def _repo_keys(repo_urls: str | Sequence[str]) -> set[str]:
    urls = [repo_urls] if isinstance(repo_urls, str) else list(repo_urls)
    keys: set[str] = set()
    for url in urls:
        key = clean_merges.repo_key(url)
        if key:
            keys.add(key)
    return keys


def matching_reconcilers(
    repo_url: str | Sequence[str],
    base: str,
    changed_paths: Sequence[str],
    lists: Mapping[str, Mapping[str, Any]],
    *,
    external_ref_paths: Sequence[str] | None = (),
) -> list[ReconcilerMatch]:
    """Return every GitOps reconciler in ``lists`` syncing ``repo_url`` at ``base`` over ``changed_paths``.

    When ``external_ref_paths`` is provided (paths in ``base`` of Kustomize
    files, Helm ``Chart.yaml`` files, or symlinks), a same-repo, same-branch
    reconciler whose directory contains any such file also counts because it
    can pull in shared files outside its own directory via ``../``. Passing
    ``external_ref_paths=None`` fails closed on every same-repo, same-branch
    reconciler.
    """
    keys = _repo_keys(repo_url)
    if not keys or not changed_paths:
        return []
    norm_paths: list[str] = []
    for raw_path in changed_paths:
        norm, has_traversal = _dir_key(raw_path)
        norm_paths.append("" if has_traversal else norm)
    norm_ext_refs: list[str] | None = None
    if external_ref_paths is not None:
        norm_ext_refs = []
        for raw_ref in external_ref_paths:
            norm_ref, ref_traversal = _dir_key(raw_ref)
            norm_ext_refs.append("" if ref_traversal else norm_ref)

    matches: list[ReconcilerMatch] = []

    for app in lists.get(ARGO_APPLICATIONS, {}).get("items", []):
        if not isinstance(app, dict):
            continue
        meta = app.get("metadata") or {}
        spec = app.get("spec") or {}
        extra_sources = spec.get("sources") if isinstance(spec.get("sources"), list) else []
        sources = ([spec["source"]] if isinstance(spec.get("source"), dict) else []) + extra_sources
        hit = any(
            isinstance(src, dict)
            and clean_merges.repo_key(src.get("repoURL")) in keys
            and _branch_matches(src.get("targetRevision"), base)
            and (
                _directory_covers(src.get("path"), norm_paths, norm_ext_refs)
                or _argo_helm_has_parent_ref(src)
            )
            for src in sources
        )
        if not hit:
            continue
        dest = spec.get("destination") or {}
        server = str(dest.get("server") or "").strip().rstrip(PATH_SEP)
        dest_name = str(dest.get("name") or "").strip()
        external = (server not in ARGO_IN_CLUSTER_SERVERS) or (dest_name not in ARGO_IN_CLUSTER_NAMES)
        matches.append(
            ReconcilerMatch(
                kind=KIND_APPLICATION,
                namespace=str(meta.get("namespace") or ""),
                name=str(meta.get("name") or ""),
                external_destination=external,
            )
        )

    git_repos = {
        ((r.get("metadata") or {}).get("namespace"), (r.get("metadata") or {}).get("name")): r
        for r in lists.get(FLUX_GIT_REPOSITORIES, {}).get("items", [])
        if isinstance(r, dict)
    }
    for kust in lists.get(FLUX_KUSTOMIZATIONS, {}).get("items", []):
        if not isinstance(kust, dict):
            continue
        meta = kust.get("metadata") or {}
        spec = kust.get("spec") or {}
        ref = spec.get("sourceRef") or {}
        if ref.get("kind") != FLUX_GIT_REPO_KIND:
            continue
        source = git_repos.get((ref.get("namespace") or meta.get("namespace"), ref.get("name")))
        if not isinstance(source, dict):
            continue
        git_spec = source.get("spec") or {}
        if clean_merges.repo_key(git_spec.get("url")) not in keys:
            continue
        if not _flux_ref_matches(git_spec.get("ref"), base):
            continue
        if not _directory_covers(spec.get("path"), norm_paths, norm_ext_refs):
            continue
        matches.append(
            ReconcilerMatch(
                kind=KIND_KUSTOMIZATION,
                namespace=str(meta.get("namespace") or ""),
                name=str(meta.get("name") or ""),
                external_destination=bool(spec.get("kubeConfig")),
            )
        )

    for resource in CONFIGSYNC_RESOURCES:
        default_kind = KIND_ROOTSYNC if resource == CONFIGSYNC_ROOTSYNCS else KIND_REPOSYNC
        for sync in lists.get(resource, {}).get("items", []):
            if not isinstance(sync, dict):
                continue
            meta = sync.get("metadata") or {}
            spec = sync.get("spec") or {}
            if str(spec.get("sourceType") or GIT_SOURCE_TYPE) != GIT_SOURCE_TYPE:
                continue
            git = spec.get("git") or {}
            if clean_merges.repo_key(git.get("repo")) not in keys:
                continue
            if not _configsync_ref_matches(git, base):
                continue
            if not _directory_covers(git.get("dir"), norm_paths, norm_ext_refs):
                continue
            matches.append(
                ReconcilerMatch(
                    kind=str(sync.get("kind") or default_kind),
                    namespace=str(meta.get("namespace") or ""),
                    name=str(meta.get("name") or ""),
                    external_destination=False,
                )
            )

    return matches


def _read_cluster_reconcilers(
    cluster_read: ClusterReader,
    context: str,
) -> tuple[dict[str, dict[str, Any]] | None, str]:
    lists: dict[str, dict[str, Any]] = {}
    for resource in RECONCILER_RESOURCES:
        argv = [
            KUBECTL_CMD,
            KUBECTL_GET,
            resource,
            KUBECTL_ALL_NS,
            KUBECTL_CHUNK_SIZE_FLAG,
            KUBECTL_OUTPUT_FLAG,
            KUBECTL_OUTPUT_JSON,
        ]
        code, out, err = cluster_read(argv, context)
        if code != 0:
            if any(marker in err for marker in NOT_SERVED_MARKERS):
                lists[resource] = {"items": []}
                continue
            LOGGER.info(
                "reconciler guard: kubectl get %s failed context=%s exit=%s: %s",
                resource,
                context,
                code,
                err[:LOG_ERR_LIMIT],
            )
            return None, ERR_RECONCILER_READ_FAILED
        try:
            data = json.loads(out or "{}")
        except json.JSONDecodeError:
            return None, ERR_RECONCILER_READ_FAILED
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return None, ERR_RECONCILER_READ_FAILED
        lists[resource] = data
    return lists, ""


def verify_reconciler_scope(
    target: ResolvedTarget,
    *,
    repo_url: str | Sequence[str],
    base: str,
    changed_paths: Sequence[str],
    cluster_read: ClusterReader | None,
    cluster_exclusions: Any = None,
    external_ref_paths: Sequence[str] | None = (),
) -> ReconcilerCheckResult:
    """Verify pre-merge that every GitOps reconciler syncing ``changed_paths`` belongs to ``target``.

    Fails closed when repository resolution or fleet/reconciler discovery fails,
    when a matching reconciler targets an external cluster, or when another
    cluster (for ``clusters/<name>/``) or another environment (for declared
    ``environments:`` bindings) also syncs any of ``changed_paths``.
    """
    if not target.ok:
        return ReconcilerCheckResult(allowed=False, reason=target.error or ERR_LABELS_UNREAD)
    if not changed_paths:
        return ReconcilerCheckResult(allowed=False, reason=ERR_NO_FILES)
    if cluster_read is None:
        return ReconcilerCheckResult(allowed=False, reason=ERR_NO_READER)
    if not _repo_keys(repo_url):
        return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_REPO_UNKNOWN)

    fleet_clusters, list_err = _list_clusters(cluster_read)
    if list_err:
        return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_FLEET_UNREAD)
    if not fleet_clusters:
        return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_NO_CLUSTERS)

    checked = 0
    matching_clusters: list[str] = []
    for cluster in fleet_clusters:
        if not cluster.project or not cluster.location or not cluster.name:
            LOGGER.info("reconciler guard: incomplete cluster coordinate for %r", cluster.name)
            return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_COORD_INCOMPLETE)
        if cluster_exclusions is not None:
            try:
                cluster_exclusions.check(cluster.project, cluster.location, cluster.name, include_holds=False)
            except scope_exclude.ExcludedCluster as exc:
                if getattr(exc, "rule", "") == scope_exclude.RULE_EXCLUDE_UNREADABLE:
                    LOGGER.info("reconciler guard: scope exclusions unreadable: %s", exc)
                    return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_READ_FAILED)
                LOGGER.info(
                    "reconciler guard: refusing because excluded cluster %s cannot be inspected",
                    cluster.coordinate,
                )
                return ReconcilerCheckResult(
                    allowed=False,
                    reason=ERR_RECONCILER_EXCLUDED_CLUSTER,
                    checked_clusters=checked,
                    matching_clusters=tuple(matching_clusters),
                )
        lists, read_err = _read_cluster_reconcilers(cluster_read, cluster.context)
        if read_err or lists is None:
            return ReconcilerCheckResult(allowed=False, reason=read_err or ERR_RECONCILER_READ_FAILED)
        checked += 1
        matches = matching_reconcilers(
            repo_url,
            base,
            changed_paths,
            lists,
            external_ref_paths=external_ref_paths,
        )
        if not matches:
            continue
        matching_clusters.append(cluster.coordinate)
        for match in matches:
            if match.external_destination:
                LOGGER.info(
                    "reconciler guard: external destination on %s %s/%s in cluster %s",
                    match.kind,
                    match.namespace,
                    match.name,
                    cluster.coordinate,
                )
                return ReconcilerCheckResult(
                    allowed=False,
                    reason=ERR_RECONCILER_EXTERNAL_DEST,
                    checked_clusters=checked,
                    matching_clusters=tuple(matching_clusters),
                )
        if target.source == SOURCE_CLUSTER_TREE and target.cluster is not None:
            if (cluster.project, cluster.location, cluster.name) != (
                target.cluster.project,
                target.cluster.location,
                target.cluster.name,
            ):
                LOGGER.info(
                    "reconciler guard: changed paths for %s also synced by cluster %s (%s)",
                    target.cluster.coordinate,
                    cluster.coordinate,
                    cluster.environment or UNLABELLED_ENV,
                )
                return ReconcilerCheckResult(
                    allowed=False,
                    reason=ERR_RECONCILER_OTHER_CLUSTER,
                    checked_clusters=checked,
                    matching_clusters=tuple(matching_clusters),
                )
        elif cluster.environment != target.environment:
            LOGGER.info(
                "reconciler guard: changed paths for env=%s synced by cluster %s (env=%s)",
                target.environment,
                cluster.coordinate,
                cluster.environment or UNLABELLED_ENV,
            )
            return ReconcilerCheckResult(
                allowed=False,
                reason=ERR_RECONCILER_OTHER_ENV,
                checked_clusters=checked,
                matching_clusters=tuple(matching_clusters),
            )

    if checked == 0:
        return ReconcilerCheckResult(allowed=False, reason=ERR_RECONCILER_NO_CLUSTERS)
    return ReconcilerCheckResult(
        allowed=True,
        checked_clusters=checked,
        matching_clusters=tuple(matching_clusters),
    )
