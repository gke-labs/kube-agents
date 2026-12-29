#!/usr/bin/env python3
"""One private git clone per concurrent operation, so agents stop stomping.

The pod does not run in a checkout. `hermes run` starts an agent in its profile
directory, and nothing clones the GitOps repository — so every `git` the skills
issued was landing outside a working tree. This module establishes the clone
lazily, on the first run that needs it.

Why the clone is *leased*
-------------------------
The first version of this file put every repository at one flat path, a pure
function of `owner/name`. That is exactly one working tree for the whole pod,
and the pod runs many agents at once: the audit crons, plus every kanban worker
the dispatcher spawns, plus whatever the operator is doing interactively. In the
incident that prompted this design, the `submit-suggestion` skill ran
`git checkout -b …` and `git push -f` inside the tree a fleet audit was midway
through using, because neither skill named a directory and both defaulted to the
same one.

Serialising that with a lock cannot work, for two independent reasons:

* The window that needs protecting spans processes. A fleet audit writes its
  remediation manifests into the tree *between* `audit_report.py start` and
  `audit_report.py finish` — minutes apart, two separate invocations. An
  `fcntl.flock` fd dies with the process that opened it, so it cannot span them.
* Even if it could, serialising is the wrong answer. Concurrent work by
  different agents is the steady state here, not an anomaly; a ten-minute audit
  must not block an interactive provisioning request.

So each concurrent operation takes a **lease** and gets its own clone under it:

    <root>/<lease>/<owner>__<name>

The lease is a caller-chosen, stable string — the audit id for a fleet audit
stream, the kanban task id for a dispatcher-spawned worker. Being stable is what
lets `start` and `finish` find the same tree with no lookup state; being
per-operation is what keeps two operations out of each other's way. Nobody
waits on anybody.

`<root>/<lease>/.lease` records who holds it. It is the reaper's TTL anchor (its
mtime is refreshed on every `ensure_workspace`), the marker the credential proxy
looks for before it will run a tree-mutating `git`, and the record a client
checks before writing in a tree that might not be its own.

Everything here runs through an injected `runner` so the caller's logging, error
handling and credential proxying apply unchanged, and so the existing test
harness sees these calls like any other.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Iterator

import repo_ref

DEFAULT_AGENT_HOME = "/opt/data"

# The repository-list keys of the `<agent>-gitops-state` ConfigMap this module reads.
#
# `managed_repos` is the list the agent may *write* to: the credential
# broker's push gate (`credential_proxy.repository_is_managed`), `resolve_repo`
# below, and the operator's token-minter policy all read it, so an entry there
# is a repository the harness can open pull requests against.
#
# `context_repos` is the list the agent may only *read* — Terraform or GitOps
# repositories consulted for declared intent before an audit reports a
# finding. It is a separate key, and nothing in this module merges it into the
# managed list, which is what makes a context repository read-only by
# construction: the push gate and the resolver never see it. It has three
# readers. Two read it for a read-only grant — the operator renders a
# `contents: read` minter policy per entry, and the broker's content-mode clone
# presents the token minted from it (`repository_role` in credential_proxy.py,
# consulted by no write path) — and the fleet-audit helper (`audit_report.py
# start`) reads it to tell the SOP which repositories to search. A `role: context` marker
# inside `managed_repos` would instead be flattened by `_parse_repos_json` into
# a writable entry. The operator's reconcile leaves keys it does not own alone,
# so a hand-added `context_repos` survives it.
MANAGED_REPOS_KEY = "managed_repos"
CONTEXT_REPOS_KEY = "context_repos"
# `project_repos`: repositories that hold one project's planner records. Never
# folded into either list above. The broker opens one only to the install's
# named planner profile's clone and the curator's snapshot (`project_read_refusal` in
# credential_proxy.py); with no planner named, to nobody.
PROJECT_REPOS_KEY = "project_repos"


#: The gitops-state ConfigMap key that names the repository with role gitops,
#: as one `managed_repos` entry (`{"type", "url"}`). The operator writes it
#: only when exactly one repository has that role, and removes it when none
#: has or when two have it (`gitopsStateGitOpsRepoKey` in
#: `platformagent_controller.go`).
GITOPS_REPO_KEY = "gitops_repo"


def agent_home() -> str:
    """The agent's data root — which is not always `/opt/data`.

    `PlatformAgent.spec.harness.hermes.agentHome` moves it, and the operator
    then writes that same value into two places: `PLATFORM_AGENT_HOME` on the
    agent container and `CREDENTIAL_PROXY_WORKSPACE_ROOT` on the sidecar
    (`platformagent_manifests.go`). Reading the environment is what keeps this
    module's idea of the root and the proxy's containment check the same string.
    A clone under a hardcoded `/opt/data` on a deployment whose home is
    elsewhere is *outside* the sidecar's workspace root, and every `git` in it
    is refused — the whole skill fails, with an error about containment rather
    than about the constant that drifted.

    Deliberately not `HERMES_HOME`. In the agent container that names the
    *profile* home — `<agent home>/profiles/platform` for a platform worker —
    so it points a level or two too deep.
    """
    return (os.environ.get("PLATFORM_AGENT_HOME") or DEFAULT_AGENT_HOME).rstrip(
        "/"
    ) or "/"


BOARD_DB_NAME = "kanban.db"


def board_path() -> Path:
    """The board the Planning Agent files on: Hermes' own resolution when the
    API is importable, else the agent home's kanban.db."""
    try:
        from hermes_cli.kanban_db import kanban_db_path  # lazy: the gateway venv's, not a test's

        return Path(str(kanban_db_path()))
    except Exception:  # noqa: BLE001 - outside the gateway venv the default board is the only one
        return Path(agent_home()) / BOARD_DB_NAME


def default_root() -> str:
    """Where leased clones live: `<agent home>/gitops`.

    Must be under the credential proxy's workspace root (the shared PVC). The
    sidecar executes `git` and `gh` in *its own* filesystem at the cwd the
    client reports, and refuses any path outside that root — so a clone in
    /tmp, which is a per-container emptyDir, is invisible to the process that
    would have to run git in it.
    """
    return str(Path(agent_home()) / "gitops")

# The name the credential proxy also looks for. Changing it here without
# changing `credential_proxy._GIT_LEASE_MARKER` locks every skill out of git.
LEASE_FILENAME = ".lease"

# How long a lease directory may go untouched before the next caller reclaims
# its disk. Generous on purpose: `ensure_workspace` refreshes the marker on
# every call, so the only trees this reaps are ones whose owner died. A run that
# somehow straddles the TTL loses its untracked manifests and re-clones, which
# is the same outcome a crashed run already had.
DEFAULT_LEASE_TTL_HOURS = 24.0
# The branch a pull request targets when nothing better can be determined —
# which is only when there is no clone to ask yet. See `resolve_base_branch`.
DEFAULT_BASE_BRANCH = "main"


class GitOpsRepoEmpty(RuntimeError):
    """Raised when a GitOps repository has no commits on any branch."""


_LEASE_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_LEASE_CHARS = 64

LOGGER = logging.getLogger(__name__)

#: The `type` on a `managed_repos` entry that this agent has a provider for.
#: The operator only ever authors this value, but `parseManagedRepoEntries`
#: round-trips whatever it finds, so an administrator editing the ConfigMap by
#: hand — the unregistration path, described in the comment on
#: `platformagent_controller.go`'s repository reconcile — can put another one
#: there.
GITHUB_REPO_TYPE = "github"
AZURE_DEVOPS_REPO_TYPE = "azure-devops"

#: The `type` of a self-managed Gitea forge's `managed_repos` entries.
GITEA_REPO_TYPE = "gitea"

#: The `type` of the entries of the three forges `managed_repo_key` reads a
#: clone spelling for by a rule of their own.
GITLAB_REPO_TYPE = "gitlab"
BITBUCKET_REPO_TYPE = "bitbucket"
BITBUCKET_DATACENTER_REPO_TYPE = "bitbucket-datacenter"

#: What a forge with no noun of its own calls a change proposal, and what every
#: name that is not a managed repository on another forge is spoken of as.
DEFAULT_PROPOSAL_NOUN = "pull request"

#: The managed-entry types a forge in this image serves, and what each calls a
#: change proposal. A table rather than a read of `providers.AVAILABLE`: this
#: module runs in the sandbox, whose image ships neither `providers/` nor the
#: broker's dependencies, and an import there would fail every consumer on
#: every install. Kept in step with the forge classes by
#: `test_gitops_workspace.TestForgeTable`, which runs where `providers` is.
FORGE_PROPOSAL_NOUNS = {
    GITHUB_REPO_TYPE: "pull request",
    "gitlab": "merge request",
    GITEA_REPO_TYPE: "pull request",
    "bitbucket": "pull request",
    "bitbucket-datacenter": "pull request",
    "azure-devops": "pull request",
}

#: How a host-qualified name's `/` is spelt in its workspace directory name.
ENCODED_SEPARATOR = "%2F"

#: The first segment of a host-qualified repository name: a hostname, which has
#: a dot in it. A GitHub owner cannot contain one, so a name whose first segment
#: has a dot is never a GitHub `owner/name` read the wrong way round.
HOSTNAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")

#: The optional `ref` on a `context_repos` entry: the branch the declared-intent
#: search reads instead of the remote's HEAD. Held to the shape of a git branch
#: name and, above all, never allowed to begin with `-`, because the value is
#: handed to `inspect_repository.py clone --ref` and from there to `git`, where
#: a leading dash is an option. An entry whose `ref` fails the shape keeps its
#: URL and carries the refused value under `refused_ref` instead, with a
#: warning; the declared-intent search then skips the repository rather than
#: reading its default branch, because the pin exists so that a curated branch
#: is what silences a posture, and the default branch is where anyone with
#: ordinary write access lands a note. The slug stays in every list, so the
#: ledger names the repository as one not searched until the entry is fixed.
CONTEXT_REF_KEY = "ref"
CONTEXT_REF_REFUSED_KEY = "refused_ref"
_REF_SHAPE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/@-]{0,254}\Z")
# `@` is admitted after the first character: `release@2026` is a branch name
# git accepts, and a lone `@`, which it does not, fails the first class.
# `git check-ref-format`'s rules, the ones the shape regex above leaves open:
# no `..`, no component starting with `.`, no empty component, no `@{`, and
# no component ending in `.lock` — `.lock/` catches one in the middle, the
# suffix below one at the end; `git clone --branch foo.lock/bar` exits 128,
# so refusing it here names the reason on the entry instead of at the clone.
_REF_FORBIDDEN_SUBSTRINGS = ("..", "/.", "//", "@{", ".lock/")
_REF_FORBIDDEN_SUFFIXES = ("/", ".", ".lock")

Runner = Callable[..., object]
# One `git symbolic-ref` per clone per process, keyed by workspace path. The
# answer cannot change while a process runs, and the call is not free: `git`
# here is a shim that POSTs to the sidecar, so every repeat is an HTTP round
# trip and a line of log noise. Tests that switch repositories clear it.
_BASE_BRANCH_CACHE: dict[str, str] = {}
# The broker's pinned base, once per repository per process, None included: it
# is one `capabilities` round trip, and the answer is the operator's
# configuration, which does not change under a running process.
_PINNED_BASE_CACHE: dict[str, str | None] = {}


def forget_base_branch(workspace: str | Path | None = None) -> None:
    """Drop the cached default branch for `workspace`, or every cached answer."""
    if workspace is None:
        _BASE_BRANCH_CACHE.clear()
        _PINNED_BASE_CACHE.clear()
    else:
        _BASE_BRANCH_CACHE.pop(str(Path(workspace)), None)


def resolve_base_branch(
    workspace: str | Path | None = None,
    runner: Runner | None = None,
    repository: str | None = None,
) -> str:
    """The branch a pull request should target, for *this* repository.

    Hardcoding `main` was wrong in a quiet way. This harness clones the target
    GitOps repository, and a fleet whose GitOps repo still calls
    its trunk `master` got `origin/main` — a ref that does not resolve. Every
    remediation branch then failed at checkout, and the audit reported the fix
    it could not push as a fix the model never wrote.

    Resolution order:

    1. The base the credential broker pins `repository` to. For a GitOps or
       managed repository whose default branch is not the branch the fleet
       deploys from — a `release` line, say. Nothing this function can observe
       would tell it that, so the operator configures it on the repository's
       PlatformAgent entry, and the broker refuses a pull request onto any
       other branch. Asked only when the caller names the repository, and
       answered per repository, so one repository is never put on another's
       branch.
    2. `origin/HEAD` in the clone. `git clone` sets it from the default the
       remote advertises, which is the right answer for every ordinary
       repository, and it costs one `symbolic-ref`.
    3. `main`, when there is no clone to ask yet.

    The environment is not consulted. It belongs to the agent, which can set
    any variable in it, so a base read from there is the agent's choice rather
    than the operator's.
    """
    pinned = _pinned_base(repository) if repository else None
    if pinned:
        return pinned
    if workspace is None:
        return DEFAULT_BASE_BRANCH
    key = str(Path(workspace))
    cached = _BASE_BRANCH_CACHE.get(key)
    if cached:
        return cached
    resolved = _detect_base_branch(workspace, runner) or DEFAULT_BASE_BRANCH
    _BASE_BRANCH_CACHE[key] = resolved
    return resolved


def _pinned_base(repository: str) -> str | None:
    if repository not in _PINNED_BASE_CACHE:
        # Here rather than at the top: the broker process imports this module
        # too, and has no business importing the sandbox's broker client.
        import vcs_client

        _PINNED_BASE_CACHE[repository] = vcs_client.base_branch(repository)
    return _PINNED_BASE_CACHE[repository]


def _detect_base_branch(workspace: str | Path, runner: Runner | None) -> str | None:
    run = runner or _plain_runner
    head = _origin_head(run, workspace)
    if head:
        return head
    # `git clone` sets origin/HEAD, but a clone this module made before it
    # started asking, or a remote that changed its default afterwards, leaves
    # the ref absent or stale. `set-head --auto` re-asks the remote. Not fatal
    # if it fails: a repository with no reachable remote is a reason to fall
    # back to the default, not to abort the run.
    run(["git", "remote", "set-head", "origin", "--auto"], cwd=str(workspace), check=False)
    return _origin_head(run, workspace)


def _origin_head(run: Runner, workspace: str | Path) -> str | None:
    result = run(
        ["git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        cwd=str(workspace),
        check=False,
    )
    if getattr(result, "returncode", 1) != 0:
        return None
    ref = (getattr(result, "stdout", "") or "").strip()
    # `--short` renders the ref as `origin/main`; callers want the branch name
    # on its own, because they compose both `origin/<branch>` and a bare
    # `--base <branch>` from it.
    name = ref.split("/", 1)[1] if ref.startswith("origin/") else ref
    return name.strip() or None


def _plain_runner(cmd: list[str], *, cwd: str | Path | None = None, check: bool = True):
    return subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, check=check, capture_output=True, text=True
    )


def lease_ttl_hours() -> float:
    raw = os.environ.get("GITOPS_LEASE_TTL_HOURS", "").strip()
    if not raw:
        return DEFAULT_LEASE_TTL_HOURS
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_LEASE_TTL_HOURS


def sanitize_lease(lease: str) -> str:
    """A lease id reduced to something safe to use as one path segment.

    The lease reaches this module from an environment variable and, for
    `submit-suggestion`, from an agent-supplied flag. It becomes a directory
    name directly under the shared root, so `../../etc` or a bare `..` has to
    be impossible rather than merely unlikely.
    """
    cleaned = _LEASE_SAFE_RE.sub("-", str(lease or "").strip()).strip("-.")[
        :_MAX_LEASE_CHARS
    ]
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"unusable lease id {lease!r}")
    return cleaned


def session_lease() -> str | None:
    """The lease this session is identified by, or None if it has no identity.

    Separate from `lease_id` because the difference matters to a caller that
    runs *second*. `lease_id` always answers, minting `adhoc-<random>` when
    there is nothing to key off — correct for the process that takes the lease,
    and a trap for the process that has to find it again. A `submit` that
    minted its own would compare two unrelated random strings and refuse the
    tree `prepare` had just handed it, identically on every retry.
    """
    for candidate in (
        os.environ.get("HERMES_KANBAN_TASK"),
        os.environ.get("HERMES_SESSION_ID"),
    ):
        if candidate and str(candidate).strip():
            return sanitize_lease(candidate)
    return None


def lease_id(explicit: str | None = None) -> str:
    """Resolve the lease this process should work under.

    The identifier has to be stable across invocations, because the agent runs
    each shell command in a fresh process: a pid would hand `git commit` and the
    `submit` that follows it two different clones. `HERMES_KANBAN_TASK` is
    pinned into every dispatcher-spawned worker and is exactly the granularity
    wanted — one card, one unit of work, one tree.
    """
    if explicit and str(explicit).strip():
        return sanitize_lease(explicit)
    inherited = session_lease()
    if inherited:
        return inherited
    # No session identity to key off. A fresh lease is still correct — it is
    # isolated from everyone else, which is the point — it just is not
    # recoverable by a later process that did not keep the path. Callers that
    # run second must use `session_lease` and say so, rather than mint one here.
    return f"adhoc-{os.urandom(4).hex()}"


def lease_dir(root: str | Path, lease: str) -> Path:
    return Path(root) / sanitize_lease(lease)


def workspace_path(
    repo: str, root: str | Path | None = None, *, lease: str
) -> Path:
    """Where a repository is cloned for `lease`. One clone per lease, per repo.

    `owner/name` lands at `owner__name`, as it always has, and so does
    `github.com/owner/name`: one repository, one tree, however it is named. A
    host-qualified name on another forge, at any depth, is one directory with
    every `/` written as `%2F` -- `gitlab.com%2Facme%2Fplatform%2Finfra`.
    Joining on `__` would not do: a segment may contain `__`, so `a/b__c` and
    `a__b/c` would share a tree. `%` is in no segment's charset, so this
    spelling is injective, never collides with a GitHub `owner__name`, and
    `resolve_repo` can read the name back off it.
    """
    host, path = split_host(str(repo))
    if host == repo_ref.GITHUB_CANONICAL_HOST:
        host, repo = "", path
    segments = str(path if host else repo).split("/")
    if len(segments) < 2 or not all(segments):
        raise ValueError(f"expected a repository as owner/name, got {repo!r}")
    holder = lease_dir(root if root is not None else default_root(), lease)
    if host:
        return holder / f"{host}/{path}".replace("/", ENCODED_SEPARATOR)
    return holder / "__".join(segments)


@contextmanager
def workspace_lock(root: str | Path | None = None) -> Iterator[None]:
    """Serialise the shared *bookkeeping* under the root — nothing more.

    An advisory `flock` on a file beside the lease directories. What it guards
    is small and fast by design: reaping expired leases, creating a lease
    directory, and writing its marker. It deliberately does **not** span the
    clone, the fetch, or the caller's work — those happen inside a lease nobody
    else can name, so there is nothing left to serialise, and holding a lock
    across them would reintroduce the queueing this layout exists to avoid.

    Best-effort: if the lock file cannot be created — a read-only or absent PVC
    — the caller proceeds unserialised rather than refusing to run. A missed
    lock costs a retry; a refused run costs the day's audit.
    """
    root = Path(root if root is not None else default_root())
    handle = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        handle = open(root / ".lock", "a+")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError:
        if handle is not None:
            handle.close()
            handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


def read_lease(holder: str | Path) -> dict | None:
    """The lease record in `holder`, or None if there is not a readable one."""
    try:
        text = (Path(holder) / LEASE_FILENAME).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def write_lease(
    holder: str | Path,
    lease: str,
    repo: str | None = None,
    *,
    owner: str | None = None,
) -> dict:
    """Stamp (or refresh) the lease marker in `holder`.

    Refreshing keeps the original `created_at` so the record still says when the
    work started, and rewrites the file so its mtime — which is what the reaper
    reads — moves forward.
    """
    holder = Path(holder)
    previous = read_lease(holder) or {}
    record = {
        "lease": sanitize_lease(lease),
        "owner": owner or previous.get("owner") or "unknown",
        "repo": repo or previous.get("repo"),
        "created_at": previous.get("created_at") or _now_iso(),
        "refreshed_at": _now_iso(),
        "pid": os.getpid(),
    }
    holder.mkdir(parents=True, exist_ok=True)
    (holder / LEASE_FILENAME).write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )
    return record


def lease_holder(path: str | Path) -> Path | None:
    """The nearest ancestor of `path` carrying a lease marker, or None.

    Mirrors `credential_proxy._lease_holder`, which walks the ancestors rather
    than looking only one level up — and has to, because the working directory
    it is handed is whatever the caller reported. So does this: `submit` takes
    `--workspace`, defaulting to `os.getcwd()`, and an agent that has `cd`'d
    into `manifests/` to write a file is two levels below the tree the marker
    sits beside. Checking only the immediate parent would refuse exactly the
    calls the proxy lets through, and the skill would be the thing that broke.

    The walk stops at the filesystem root. A marker anywhere above the path is
    a real lease over it — that is the same rule the proxy applies, bounded
    there by its workspace root rather than by `/`, and reaching `/` here means
    the caller was outside any workspace at all.
    """
    start = Path(path).resolve()
    for directory in (start, *start.parents):
        try:
            if (directory / LEASE_FILENAME).is_file():
                return directory
        except OSError:
            break
    return None


def assert_lease_owner(workspace: str | Path, lease: str) -> dict:
    """Refuse to act inside a working tree this lease does not hold.

    The credential proxy can tell that a `git push` is happening inside *some*
    lease, but not whose — the shim reports argv and a working directory, not a
    caller identity. That last mile is here: a skill that was handed a path
    checks the marker above it before it writes, which is the check that would
    have stopped `submit-suggestion` from branching inside a running audit's
    tree.
    """
    holder = lease_holder(workspace)
    record = read_lease(holder) if holder is not None else None
    if record is None:
        raise PermissionError(
            f"{workspace} is not inside a leased GitOps workspace (no "
            f"{LEASE_FILENAME} in it or in any directory above it). Run the "
            "skill's `prepare` step to get a workspace of your own instead of "
            "writing in a shared clone."
        )
    held = str(record.get("lease", ""))
    if held != sanitize_lease(lease):
        raise PermissionError(
            f"{workspace} belongs to lease {held!r} (owner {record.get('owner')!r}), "
            f"not to {sanitize_lease(lease)!r}. Another agent is working in that "
            "tree; run the skill's `prepare` step to get your own."
        )
    return record


def reap_stale_leases(
    root: str | Path,
    *,
    ttl_hours: float | None = None,
    keep: Iterable[str] = (),
) -> list[str]:
    """Delete lease directories nobody has touched inside the TTL.

    Only directories holding a `.lease` marker are ever considered, which is
    what makes this safe to run under a root shared with anything else: the
    legacy flat `<root>/<owner>__<name>` clone from before leases existed, the
    lock file, and any directory a human made are all invisible to it.
    """
    root = Path(root)
    ttl = lease_ttl_hours() if ttl_hours is None else ttl_hours
    if ttl <= 0:
        return []
    spared = {sanitize_lease(name) for name in keep if name}
    cutoff = time.time() - ttl * 3600.0
    removed: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.name in spared or not entry.is_dir() or entry.is_symlink():
            continue
        marker = entry / LEASE_FILENAME
        try:
            if not marker.is_file() or marker.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        _remove_tree(entry)
        if not entry.exists():
            removed.append(entry.name)
    return removed


def _is_clone(path: Path) -> bool:
    return (path / ".git").exists()


def ensure_workspace(
    repo: str,
    runner: Runner,
    *,
    lease: str,
    root: str | Path | None = None,
    base_branch: str | None = None,
    remote_url: str | None = None,
    reset: bool = True,
    owner: str | None = None,
) -> Path:
    """Return this lease's clone of `repo`, creating it if it is not there yet.

    With `reset=True` the working tree is returned scrubbed and positioned on
    `base_branch` at the remote's tip, which is what an audit wants before it
    starts: a leftover branch or a dirty tree from a run that crashed is not
    authored by a human and there is nothing in it to preserve. `base_branch`
    defaults to the base the broker pins `repo` to, else whatever the remote
    says its default branch is, resolved after the clone by
    `resolve_base_branch` — a repository whose trunk is `master` used to fail
    here on a `origin/main` that does not exist.

    With `reset=False` the tree is left exactly as the caller found it and only
    `origin` is fetched. This is not a nicety — it is the difference between a
    working Tier 2 and a dead one. The agent writes its remediation manifests
    into this tree *between* `start` and `finish`, and those files are untracked
    until the remediation branch stages them, so a `git clean -fd` on the way
    into `finish` deletes every fix the audit just produced and the run reports
    them all as "the file was never written".

    Raises `GitOpsRepoEmpty` if the target repository has zero commits on any
    branch, preventing dispatch runs from crashing on raw git fatal errors.
    """
    root = Path(root if root is not None else default_root())
    lease = sanitize_lease(lease)
    holder = lease_dir(root, lease)
    target = workspace_path(repo, root, lease=lease)
    host = split_host(repo)[0]
    if not remote_url and host and host != repo_ref.GITHUB_CANONICAL_HOST:
        # Directory mode clones with the credential the GitHub CLI installed in
        # this container, which no other forge's host answers to; a private
        # project would fail mid-clone as an authentication error naming
        # nothing. Said up front instead.
        raise RuntimeError(
            f"{repo} is on {host}, and a local clone reaches GitHub only: this "
            "container holds no credential for another forge. Repositories on "
            "other forges are reached through the broker's verbs."
        )
    url = remote_url or clone_url(repo)

    # Short and shared: everything after it happens inside a directory no other
    # caller will name.
    with workspace_lock(root):
        root.mkdir(parents=True, exist_ok=True)
        reap_stale_leases(root, keep={lease})
        write_lease(holder, lease, repo, owner=owner)

    if not _is_clone(target):
        # A partial directory from a clone that died mid-transfer is not a
        # working tree and will never become one; clear it rather than letting
        # `git clone` refuse a non-empty destination forever.
        if target.exists():
            _remove_tree(target)
        runner(["git", "clone", "--quiet", url, str(target)], cwd=str(holder))
        if not _is_clone(target):
            raise RuntimeError(f"clone of {repo} into {target} produced no working tree")

    runner(["git", "remote", "set-url", "origin", url], cwd=str(target), check=False)
    runner(["git", "fetch", "--quiet", "--prune", "origin"], cwd=str(target))
    if not reset:
        return target

    # Resolved here rather than defaulted in the signature: it takes a `git` in
    # the clone, and the clone is what the lines above just established.
    base_branch = base_branch or resolve_base_branch(target, runner, repo)

    # An empty repository has no commits on any branch, so origin/<base_branch>
    # cannot exist. Probe before checkout rather than dying on raw git fatal output.
    ref_check = runner(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base_branch}"],
        cwd=str(target),
        check=False,
    )
    if getattr(ref_check, "returncode", 1) != 0:
        all_commits = runner(
            ["git", "rev-list", "-n", "1", "--all"],
            cwd=str(target),
            check=False,
        )
        if (
            getattr(all_commits, "returncode", 1) != 0
            or not (getattr(all_commits, "stdout", "") or "").strip()
        ):
            raise GitOpsRepoEmpty(
                f"{repo} has no commits on any branch; the audit cannot open a remediation branch"
            )
        raise RuntimeError(f"{repo} has no remote branch origin/{base_branch}")

    runner(["git", "reset", "--hard", "--quiet"], cwd=str(target), check=False)
    runner(["git", "clean", "-fdq"], cwd=str(target), check=False)
    runner(
        ["git", "checkout", "-B", base_branch, f"origin/{base_branch}"],
        cwd=str(target),
    )
    return target


def ensure_scratch_workspace(
    repo: str,
    *,
    lease: str,
    root: str | Path | None = None,
    reset: bool = False,
    owner: str | None = None,
) -> Path:
    """The same leased path as `ensure_workspace`, with no clone in it.

    What a caller gets is a directory and nothing else: no `.git`, no remote, no
    checkout. It is for the broker paths, where the repository lives in the
    broker and the agent's side of the exchange is a pile of files it wrote.
    Removing the clone is the point — a `.git` the agent can write is where a
    filter driver, an alias or a hook path would have to be defined for the
    known code-execution routes through the credential container to work, and
    an agent that never has one cannot define any of them.

    Everything else about the lease is unchanged, deliberately. The path is the
    same function of repository and lease, so `start` and `finish` still find
    each other with no lookup state; the marker is still written, so the reaper
    still collects the directory when the stream stops running; and the reap
    still happens here, so a fleet that migrates does not leave its old clones
    behind forever.

    `reset` empties the directory. Same rule as the clone path: only the command
    that runs *before* the agent writes anything may ask for it.
    """
    root = Path(root if root is not None else default_root())
    lease = sanitize_lease(lease)
    holder = lease_dir(root, lease)
    target = workspace_path(repo, root, lease=lease)

    with workspace_lock(root):
        root.mkdir(parents=True, exist_ok=True)
        reap_stale_leases(root, keep={lease})
        write_lease(holder, lease, repo, owner=owner)

    # `reset` is the only thing that deletes, including when what is there is a
    # clone left by the directory path. Clearing it on a later call would
    # delete the manifests the agent wrote in between — the same data loss
    # `reset=False` exists to prevent on the clone path. Nothing runs `git` here, so an
    # unwanted `.git` sitting in the directory for one run is inert; the next
    # `start` takes it away.
    if reset and target.exists():
        _remove_tree(target)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _now_iso() -> str:
    # The argument is deliberate. `time.gmtime()` with none reads the C
    # `time()` call, the coarse clock on Linux, which trails `time.time()`
    # by a second for a moment after each second boundary. The fleet audit's
    # in-flight note stamps `started_at` from `time.time()` and accepts a
    # lease only if `refreshed_at` is not older than that, so the two stamps
    # have to come from one clock or the run disowns the lease it just wrote.
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()))


def _remove_tree(path: Path) -> None:
    """Delete a directory tree without importing shutil's whole surface.

    Scoped deliberately: only ever called on a path this module composed under
    its own root, and only on a lease directory or a destination that is not a
    git working tree.
    """
    for entry in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if entry.is_dir() and not entry.is_symlink():
                entry.rmdir()
            else:
                entry.unlink()
        except OSError:
            pass
    try:
        path.rmdir()
    except OSError:
        pass


def clone_url(repo: str) -> str:
    """The HTTPS remote for a repository name this module hands out.

    A bare `owner/name` is GitHub's, as it always was. A host-qualified name
    carries its own host -- a self-managed instance has no canonical one to
    fall back to -- so its remote is that host.
    """
    host, path = split_host(repo)
    return f"https://{host or repo_ref.GITHUB_CANONICAL_HOST}/{path}.git"


def qualify(repo: str, managed: list[str] | None = None) -> str:
    """`repo` as the managed list and the broker spell it on this install.

    GitHub's repositories have two spellings. The list names one bare
    (`owner/name`) unless the sandbox client could not send that name to a
    broker serving two forges, and then as `github.com/owner/name` (see
    `get_managed_repos`). A name from
    somewhere that used the other spelling -- a cron's `--repo`, a lease
    record, a workspace directory, the list's output copied while it spelt
    the repository the other way, including from a release that qualified
    every GitHub name once a second forge was listed -- is turned into the
    spelling the list uses, so every gate can compare it with the list as
    written. A repository on another forge is returned unchanged.

    On a GitHub Enterprise Server install the list names each GitHub
    repository `<host>/owner/name`. A bare `owner/name` then resolves to the
    entry on the install's GitHub host, as the install has one GitHub forge.
    The name stays bare when an entry of another forge has the same path,
    because the name does not tell which forge it is on: the caller's gate
    then refuses it, and the caller must name the host. A
    `github.com/owner/name` is never moved to the install's host.

    `managed` is the list when the caller has read it already; otherwise it is
    read here, and a list that cannot be read leaves the name as it was for the
    caller's own read to fail on.
    """
    if not isinstance(repo, str):
        return repo
    host, path = split_host(repo)
    if repo_ref.is_github_slug(repo):
        bare = repo
    elif host == repo_ref.GITHUB_CANONICAL_HOST and repo_ref.is_github_slug(path):
        bare = path
    else:
        return repo
    if managed is None:
        try:
            managed = get_managed_repos()
        except Exception:
            return repo
    if not host:
        install_host = github_host()
        if install_host != repo_ref.GITHUB_CANONICAL_HOST:
            return _qualify_on_enterprise_host(bare, managed, install_host)
    qualified = f"{repo_ref.GITHUB_CANONICAL_HOST}/{bare}"
    if any(isinstance(name, str) and name.lower() == qualified.lower() for name in managed):
        return qualified
    return bare


def _qualify_on_enterprise_host(bare: str, managed: list[str], install_host: str) -> str:
    """The managed entry that a bare `owner/name` names on a GitHub Enterprise Server install.

    The entry as the list spells it, so the caller's gate finds it. `bare`
    when the list has no such entry, or when an entry on another host has the
    same path.
    """
    want = bare.lower()
    match = None
    for name in managed:
        if not isinstance(name, str):
            continue
        host, path = split_host(name)
        if path.lower() != want:
            continue
        if host.lower() != install_host:
            return bare
        match = name
    return match or bare


def split_host(repo: str) -> tuple[str, str]:
    """`(host, path)` for a host-qualified name, `("", repo)` for a bare one.

    Host-qualified means a hostname followed by at least two more segments.
    Two segments are always a bare GitHub slug, dotted owner or not:
    `repo_ref` admits `my.org/repo` as an owner and a name, and reading its
    first segment as a host would move the org binding, the clone host and the
    committer address for a name that is still GitHub's. Every forge path this
    module hands out under a host has at least two segments, so nothing
    host-qualified is two segments long.
    """
    first, _, rest = str(repo).partition("/")
    if "/" in rest and HOSTNAME_RE.fullmatch(first):
        return first, rest
    return "", str(repo)


def configure_identity(
    target: Path,
    runner: Runner,
    *,
    name: str | None = None,
    email: str | None = None,
    repo: str | None = None,
) -> None:
    """Give the clone a committer identity.

    `git commit` fails outright with "Please tell me who you are" when neither
    `user.name` nor an env fallback is set, and the container image sets
    neither. The failure surfaces as a non-zero commit that the caller has to
    tell apart from "nothing staged" — so the cheaper fix is to make it
    impossible. Repository-local, never `--global`: the clone is disposable and
    the agent should not be rewriting a shared gitconfig.

    The fallback address is on the forge's own noreply domain, so a commit
    to a GitLab repository does not claim a GitHub address: `repo` names the
    repository, and a bare `owner/name` or none at all is GitHub's.
    """
    name = name or os.environ.get("GIT_AUTHOR_NAME") or "Platform Agent"
    host = split_host(repo)[0] if repo else ""
    email = (
        email
        or os.environ.get("GIT_AUTHOR_EMAIL")
        or f"platform-agent@users.noreply.{host or repo_ref.GITHUB_CANONICAL_HOST}"
    )
    runner(["git", "config", "user.name", name], cwd=str(target))
    runner(["git", "config", "user.email", email], cwd=str(target))


def is_valid_repo_slug(repo: str) -> bool:
    """Whether `repo` is a repository name safe to hand to a verb or a CLI.

    Two shapes. A bare GitHub `owner/name`, exactly as before. Or a
    host-qualified `host/namespace/.../name` -- what `get_managed_repos` hands
    out for a repository on another forge, at any depth, since GitLab nests
    groups -- and, on an install that manages repositories on more than one
    forge, `github.com/owner/name`. Either way the value must already *be* the
    name rather than merely normalise to one, for the reason
    `repo_ref.is_github_slug` gives: every caller checks the string and then
    uses it.
    """
    if repo_ref.is_github_slug(repo):
        return True
    if not isinstance(repo, str):
        return False
    host, path = split_host(repo)
    if not host:
        return False
    ref = repo_ref.try_parse(path)
    if ref is None or ref.host or ref.path != path:
        return False
    if host in repo_ref.GITHUB_HOSTS:
        return host == repo_ref.GITHUB_CANONICAL_HOST and len(ref.segments) == repo_ref.GITHUB_PATH_DEPTH
    return len(ref.segments) >= 2


def validate_repo_org(repo: str) -> str:
    """Validate that a repository sits under the configured primary namespace, if set.

    `GITOPS_ORG` is compared against the namespace segment by segment, so it
    may name a GitLab subgroup (`acme/platform`) and `acme/platform-x/infra`
    is still outside it. `GITHUB_ORG` is the GitHub minter's binding and
    applies to GitHub repositories only.
    """
    host, path = split_host(repo) if repo else ("", "")
    # github.com, as before, or the install's GitHub Enterprise Server host;
    # the other spellings of github.com keep the answer they had.
    github = (
        not host
        or host == repo_ref.GITHUB_CANONICAL_HOST
        or (host not in repo_ref.GITHUB_HOSTS and host == github_host())
    )
    primary_org = os.environ.get("GITOPS_ORG") or (
        os.environ.get("GITHUB_ORG") if github else None
    )
    if primary_org and path and "/" in path:
        want = [part.lower() for part in primary_org.strip("/").split("/")]
        have = [part.lower() for part in path.split("/")[:-1]]
        if have[: len(want)] != want:
            raise ValueError(
                f"Repository {repo!r} is outside the namespace {primary_org!r} this "
                "Platform Agent is bound to."
                if not github
                else f"Cross-org repository {repo!r} is not supported. Platform Agent minter is bound to organization {primary_org!r}."
            )
    return repo


def extract_github_slug(entry: str) -> str | None:
    """Extracts 'owner/repo' slug from a raw URL or shorthand if it refers to GitHub.

    The host set is narrowed to `GITHUB_CANONICAL_HOST` rather than every
    spelling a git remote can carry, because this reads a *registered*
    repository URL rather than a clone URL.

    The accepted *syntax* is wider than the four literal prefixes this
    replaced, and deliberately so: `ssh://`, `git://` and any other scheme,
    userinfo, a `?query` or `#fragment`, and `GitHub.com` in any casing all now
    resolve. Each of them still names `github.com/owner/name` — the host is
    parsed, so a scheme cannot redirect it elsewhere — so the widening changes
    the spellings an administrator may write, not which repository an entry
    resolves to.
    """
    return repo_ref.try_github_slug(
        entry, hosts=frozenset({repo_ref.GITHUB_CANONICAL_HOST})
    )


#: The gitops-state ConfigMap key that names the install's GitHub host. The
#: operator writes it only for a GitHub Enterprise Server host, so a github.com
#: install has no such key and reads as github.com.
GITHUB_HOST_KEY = "github_host"


def github_host() -> str:
    """The install's one GitHub host: github.com, or its GitHub Enterprise Server host.

    Read from the operator's `github_host` key in the mounted gitops-state
    ConfigMap, and never inferred from a repository entry: an entry is
    administrator-writable, and one hand-added URL must not move the host
    every refresh and publish goes to. github.com when the key is absent,
    unreadable, or not a fully qualified hostname. No kubectl fallback, so a
    hot path such as a chat message parser can ask.
    """
    try:
        value = _state_key_path(GITHUB_HOST_KEY).read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return repo_ref.GITHUB_CANONICAL_HOST
    if not HOSTNAME_RE.fullmatch(value) or value in repo_ref.GITHUB_HOSTS:
        return repo_ref.GITHUB_CANONICAL_HOST
    return value


def is_github_host(host: str) -> bool:
    """Whether `host` is github.com in a spelling, or the install's GitHub Enterprise Server host."""
    folded = str(host or "").strip().lower()
    return folded in repo_ref.GITHUB_HOSTS or (bool(folded) and folded == github_host())


def _warn_not_on_install_host(key: str, url: str, install_host: str) -> None:
    """Say why a github.com or bare GitHub entry is skipped on a GitHub Enterprise Server install."""
    LOGGER.warning(
        "Skipping %s repository %r: it names github.com or no host, and this "
        "install's GitHub host is %s; register the repository by its URL on %s.",
        key, url, install_host, install_host,
    )


def github_enterprise_ref(entry: str, host: str | None = None) -> tuple[str, str] | None:
    """`(host, owner/name)` for a GitHub entry URL on the install's GitHub Enterprise Server host.

    None for any other URL: a github.com one (`extract_github_slug` reads
    those), a bare name, a URL on another host, a port, or a path that is not
    `owner/name`. `host` is the install's GitHub host, read with
    `github_host` when not given; on a github.com install nothing matches.
    """
    host = (github_host() if host is None else host).lower()
    if host == repo_ref.GITHUB_CANONICAL_HOST or _names_a_port(entry):
        return None
    ref = repo_ref.try_parse(str(entry or ""))
    if ref is None or not ref.host or ref.host.lower() != host:
        return None
    if len(ref.segments) != repo_ref.GITHUB_PATH_DEPTH or not repo_ref.is_github_slug(ref.path):
        return None
    return host, ref.path


# The operator's read-only projection of the gitops-state ConfigMap
# (`gitopsStateDir` in `platformagent_manifests.go`). The agent container, the
# shell sandbox and the credential proxy all mount it here, and AgentProfile
# workers mount the operator's copy of it (`copyProfileGitopsState` in
# `agentprofile_pool.go`), which holds only managed_repos, context_repos,
# gitops_repo and github_host.
GITOPS_STATE_DIR = "/etc/gitops"
DEFAULT_GITOPS_STATE_PATH = GITOPS_STATE_DIR + "/managed_repos"
# How long `_read_state_key`'s ConfigMap fallback read waits on the API server
# before giving up.
# One namespaced GET against an in-cluster endpoint, so this is not a budget so
# much as a ceiling on a call that has no other one: unbounded, an API server
# that accepts the connection and then stops talking hangs the caller forever
# rather than failing it, and nothing between this call and whatever deadline
# encloses the run would report that as a read failure.
GITOPS_STATE_READ_TIMEOUT_SECONDS = 30


def _parse_repos_json(repos_str: str, key: str = MANAGED_REPOS_KEY) -> list[dict[str, str]]:
    """Parse a JSON list of `{type, url}` repository entries under ConfigMap key `key`.

    Both keys share one shape and one parser. What they do not share is a
    caller: nothing hands a `context_repos` list to anything that gates a
    write, and keeping the parser ignorant of which list it is parsing is
    what keeps that true — there is no field it could read to promote one.
    """
    repos_str = repos_str.strip()
    if not repos_str:
        return []
    entries: list[dict[str, str]] = []
    if repos_str.startswith("["):
        try:
            parsed = json.loads(repos_str)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        url = str(item.get("url", "")).strip()
                        repo_type = str(item.get("type", "")).strip()
                        if url and repo_type:
                            entry = {"type": repo_type, "url": url}
                            ref, refused = _context_ref(item, url, key)
                            if ref:
                                entry[CONTEXT_REF_KEY] = ref
                            elif refused is not None:
                                entry[CONTEXT_REF_REFUSED_KEY] = refused
                            entries.append(entry)
        except json.JSONDecodeError as err:
            LOGGER.warning("Failed to decode %s JSON: %s", key, err)
            return []
    else:
        LOGGER.warning("%s JSON does not start with '[': %r", key, repos_str)
        return []
    return entries


def is_valid_ref(ref: object) -> bool:
    """True for a value shaped like a git branch name that cannot read as a flag."""
    if not isinstance(ref, str) or not _REF_SHAPE_RE.match(ref):
        return False
    if any(part in ref for part in _REF_FORBIDDEN_SUBSTRINGS):
        return False
    return not ref.endswith(_REF_FORBIDDEN_SUFFIXES)


def _context_ref(item: dict, url: str, key: str) -> tuple[str | None, str | None]:
    """`(ref, refused)`: the entry's `ref` when it is a branch name, else the value refused.

    Only a `context_repos` entry may carry one: the managed list is what the
    push gate and the resolver read, and a branch pin there would be a claim
    about where fixes land that nothing downstream honours. A refused value
    is returned rather than dropped, with a warning naming it, so the caller
    can mark the entry and the declared-intent search can skip the repository
    instead of reading its default branch in the pin's place.
    """
    if CONTEXT_REF_KEY not in item or key != CONTEXT_REPOS_KEY:
        return None, None
    # Only an absent key means "no pin". A `null`, empty or blank value is
    # refused with the rest: each is what a template with an unset variable
    # emits, and the pin it lost is the one the default branch must not
    # stand in for. Only a string is a candidate at all: `123` or `false` is
    # a template that emitted the wrong type, not a branch named `123` or
    # `False`, which `str()` would have made of it. A refused value that is
    # not a string is named by its JSON spelling, `null` and `false` rather
    # than `None` and `False`, because JSON is what the administrator wrote.
    raw = item[CONTEXT_REF_KEY]
    if isinstance(raw, str) and is_valid_ref(raw.strip()):
        return raw.strip(), None
    refused = raw if isinstance(raw, str) else json.dumps(raw)
    LOGGER.warning(
        "Refusing ref %r on %s repository %r: not a git branch name; the "
        "declared-intent search skips this repository rather than reading "
        "its default branch.",
        refused,
        key,
        url,
    )
    return None, refused


_IGNORED_STATE_PATHS: set[str] = set()


def in_operator_pod() -> bool:
    """Whether this runs in a pod the operator built, which mounts the state dir.

    The mount rather than an environment variable, because the shell sandbox
    forwards only an allowlist of the pod's environment into sessions, and the
    mount is there in every container that reads the list.
    """
    return Path(GITOPS_STATE_DIR).is_dir()


def _state_key_path(key: str) -> Path:
    """Where ConfigMap key `key` lands on disk.

    `GITOPS_STATE_PATH` names the `managed_repos` file. The operator projects
    the whole ConfigMap as a directory (`gitopsStateDir` in
    `platformagent_manifests.go`), so every other key is a sibling file under
    the same parent — `/etc/gitops/context_repos` beside
    `/etc/gitops/managed_repos` — and one environment variable locates both.
    """
    if in_operator_pod():
        # gke-labs/kube-agents#2989: in the pod the variable can come from the
        # model's own shell, so it is not read at all. Honouring it even under
        # the mount would let it name a sibling key (context_repos as the
        # managed list) or a path that does not exist, which falls through to
        # a kubectl read whose ConfigMap, namespace and context are all
        # environment too. The operator only ever sets the default.
        configured = os.environ.get("GITOPS_STATE_PATH")
        if configured and configured != DEFAULT_GITOPS_STATE_PATH and configured not in _IGNORED_STATE_PATHS:
            # Once per value: one list read asks for the path several times.
            _IGNORED_STATE_PATHS.add(configured)
            LOGGER.warning("ignoring GITOPS_STATE_PATH=%s in the pod; reading %s", configured, GITOPS_STATE_DIR)
        return Path(GITOPS_STATE_DIR) / key
    state_file = Path(os.environ.get("GITOPS_STATE_PATH", DEFAULT_GITOPS_STATE_PATH))
    if key == MANAGED_REPOS_KEY:
        return state_file
    return state_file.parent / key


def _read_state_key(key: str) -> list[dict[str, str]]:
    """Read one repository list from the mounted state file, else from the ConfigMap via kubectl."""
    return _parse_repos_json(_read_state_text(key), key)


def _read_state_text(key: str) -> str:
    """One key's raw value: the mounted state file, else the ConfigMap via kubectl."""
    state_file = _state_key_path(key)
    if state_file.is_file():
        try:
            return state_file.read_text(encoding="utf-8")
        except Exception as err:
            if in_operator_pod():
                # The mount is the only source in the pod: the kubectl read
                # below takes its ConfigMap, namespace and context from an
                # environment the model can set (gke-labs/kube-agents#2989).
                raise RuntimeError(f"Could not read the repository list from {state_file}: {err}") from err
    elif state_file.parent.is_dir():
        # The mount is there and the key is not, which is what kubelet projects
        # for a ConfigMap with no data: an install with nothing registered. That
        # is a known-empty list, not an unreadable one, and the two get
        # different answers from callers that gate on the list. Falling through
        # to kubectl here would turn it into the unreadable one -- the broker
        # pod has no context of its own to pass, so the fallback fails and every
        # gated call answers 503 instead of refusing the repository.
        return ""
    cfg_name = os.environ.get("GITOPS_STATE_CONFIGMAP", "platform-agent-gitops-state")
    ns = os.environ.get("KUBE_DEFAULT_NAMESPACE", "kubeagents-system")
    cmd = ["kubectl", "get", "configmap", cfg_name, "-n", ns, "-o", "json"]
    context = os.environ.get("KUBE_CONTEXT_NAME", "").strip()
    if context:
        cmd.extend(["--context", context])
    cwd = agent_home() if Path(agent_home()).is_dir() else None
    try:
        cm_res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=GITOPS_STATE_READ_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as e:
        raise RuntimeError("kubectl binary not found in PATH") from e
    except subprocess.TimeoutExpired as e:
        # Same RuntimeError as every other failure here, because every caller
        # already handles one and none of them can do anything with a distinct
        # type: a list that cannot be read is a list that cannot be read.
        raise RuntimeError(
            f"Timed out after {GITOPS_STATE_READ_TIMEOUT_SECONDS}s reading ConfigMap "
            f"{cfg_name} in namespace {ns}"
        ) from e
    except subprocess.CalledProcessError as e:
        err_msg = (e.stderr or e.stdout or "").strip()
        raise RuntimeError(
            f"Failed to read ConfigMap {cfg_name} in namespace {ns}: {err_msg} (exit code {e.returncode})"
        ) from e

    try:
        raw_stdout = cm_res.stdout if isinstance(cm_res.stdout, (str, bytes, bytearray)) else "{}"
        cm = json.loads(raw_stdout)
        if not isinstance(cm, dict):
            raise RuntimeError(f"ConfigMap JSON is not an object: {cm}")
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"Failed to parse ConfigMap {cfg_name} JSON output: {e}"
        ) from e

    return str((cm.get("data") or {}).get(key, ""))


def managed_repos_registered() -> bool:
    """Whether `managed_repos` holds anything but an empty list, readable or not.

    `get_managed_repos` answers `[]` for a value it could not parse and for
    entries it skips (an unserved forge type, no type at all), and neither is
    an install with nothing registered. Raises like `get_managed_repos` when
    the value cannot be read at all.
    """
    text = _read_state_text(MANAGED_REPOS_KEY).strip()
    if not text:
        return False
    try:
        return json.loads(text) != []
    except json.JSONDecodeError:
        return True


def mounted_repo_entries(key: str) -> list[dict[str, str]]:
    """One repository list from the mounted state file only; [] without one.

    For a caller on a hot path that must not shell out: no kubectl fallback,
    and an unreadable or absent file answers empty rather than raising.
    """
    state_file = _state_key_path(key)
    if not state_file.is_file():
        return []
    try:
        return _parse_repos_json(state_file.read_text(encoding="utf-8"), key)
    except Exception:  # noqa: BLE001 - empty is the documented answer
        return []


def get_managed_repo_entries() -> list[dict[str, str]]:
    """Reads managed repos from the mounted state file or falls back to ConfigMap via kubectl."""
    return _read_state_key(MANAGED_REPOS_KEY)


def get_context_repo_entries() -> list[dict[str, str]]:
    """The `context_repos` list: repositories read for declared intent, never written.

    Same file-then-kubectl resolution as `get_managed_repo_entries`, and the
    same known-empty answer when the mount is present without the key. The
    result is *not* folded into the managed list anywhere — see the key
    constants at the top of the file for why that separation is the whole
    safety property.
    """
    return _read_state_key(CONTEXT_REPOS_KEY)


def get_project_repo_entries() -> list[dict[str, str]]:
    """The `project_repos` list, with the same resolution as the other two."""
    return _read_state_key(PROJECT_REPOS_KEY)


def _github_entries(
    entries: list[dict[str, str]], key: str, *, fold_case: bool, enterprise: bool = False
) -> list[dict]:
    """The GitHub entries in `entries` as `{repo, ref}`, in order, one per slug.

    An entry naming a forge this agent cannot drive is logged rather than
    dropped in silence. It is still skipped — there is one provider — but this
    is the point at which a `type` becomes a choice of provider rather than a
    filter, and the silent version made a registered repository the agent will
    never touch indistinguishable from one that was never registered. `key`
    names the list in the warning, because both ConfigMap keys come through
    here and an administrator fixing the entry needs to know which one.

    `ref` is the entry's branch pin or None. The first entry for a slug wins,
    ref included: two entries for one repository on two branches is one
    repository read once, at the branch the first names. With `fold_case`
    the slugs are compared case-folded, as GitHub compares them, so
    `Acme/Live` and `acme/live` are one entry too: the context list's readers
    key on the lowercased slug, and a second entry that survived here would
    hand them the last ref, not the first. The managed list passes False and
    dedups on the spelling, because its readers compare the spelling exactly
    (the `--repo` allowlists, the token scope): folding it would refuse a
    `--repo` spelt the way an entry it dropped was.
    """
    res: list[dict] = []
    seen: set[str] = set()
    install_host = github_host()
    for entry in entries:
        url = entry.get("url", "")
        if entry.get("type") != GITHUB_REPO_TYPE:
            LOGGER.warning(
                "Skipping %s repository %r: no provider for type %r.",
                key,
                url,
                entry.get("type"),
            )
            continue
        slug = extract_github_slug(url)
        found = None if slug else github_enterprise_ref(url, install_host)
        if found is not None:
            # A GitHub Enterprise Server repository: never a bare slug, which
            # reads as github.com everywhere a link or a CLI call is built
            # from it. A reader that asks for `enterprise` gets it named with
            # its host, `<host>/owner/name`, as the verbs take it; the
            # bare-slug readers (the `--repo` allowlists, the token scope)
            # leave it to `get_managed_repos`.
            if not enterprise:
                continue
            slug = "/".join(found)
        elif slug and install_host != repo_ref.GITHUB_CANONICAL_HOST:
            _warn_not_on_install_host(key, url, install_host)
            continue
        if not slug:
            LOGGER.warning(
                "Skipping %s repository %r: not a GitHub repository URL.", key, url
            )
            continue
        seen_as = slug.lower() if fold_case else slug
        if seen_as not in seen:
            seen.add(seen_as)
            out = {"repo": slug, CONTEXT_REF_KEY: entry.get(CONTEXT_REF_KEY)}
            if entry.get(CONTEXT_REF_REFUSED_KEY) is not None:
                out[CONTEXT_REF_REFUSED_KEY] = entry[CONTEXT_REF_REFUSED_KEY]
            res.append(out)
    return res


def _github_slugs(
    entries: list[dict[str, str]], key: str, *, fold_case: bool, enterprise: bool = False
) -> list[str]:
    """The GitHub `owner/name` slugs in `entries`, in order, without duplicates.

    With `enterprise`, a repository on the install's GitHub Enterprise Server
    host is included as `<host>/owner/name`."""
    return [
        entry["repo"]
        for entry in _github_entries(entries, key, fold_case=fold_case, enterprise=enterprise)
    ]


def _repo_segments_for_kind(ref: repo_ref.RepoRef, kind: str) -> tuple[str, ...]:
    """Path segments for `ref`, collapsing `/_git/` for `azure-devops` entries."""
    if kind == AZURE_DEVOPS_REPO_TYPE and ref.host and ref.host != repo_ref.AZURE_DEVOPS_CANONICAL_HOST:
        return repo_ref.normalize_azure_devops_git_path(ref.segments)
    return ref.segments


def _repository_keys(entries: list[dict[str, str]], key: str) -> list[str]:
    """Every typed entry in `entries` as `type:host/path`, in order.

    The forge-neutral reading of a list, for the broker's managed-repository
    gate: one key per registered repository, whatever its forge. The entry's
    `type` leads the key exactly as written, because the gate matches it
    against the provider of the forge a request resolved to -- an entry counts
    for the provider it was registered as and no other, so one typed `GitHub`,
    or typed for another forge while naming github.com, admits nothing, as it
    did when only `type: github` entries were read. The host and path are
    lowercased, since both forges this is written for compare names that way.

    A GitHub entry may be written as a bare `owner/name`, as it always could,
    and is keyed under its canonical host. A GitHub entry on the install's
    GitHub Enterprise Server host (`github_host`) is keyed under that host;
    one on any other host is skipped. Any other forge's entry must name
    its host -- a self-managed instance has no canonical one -- and one that
    does not is skipped with a warning, as an unreadable GitHub URL is.
    """
    keys: list[str] = []
    install_host = github_host()
    for entry in entries:
        url = entry.get("url", "")
        kind = str(entry.get("type") or "")
        if not kind:
            LOGGER.warning("Skipping %s repository %r: no type.", key, url)
            continue
        if kind == GITHUB_REPO_TYPE:
            slug = extract_github_slug(url)
            if slug and install_host != repo_ref.GITHUB_CANONICAL_HOST:
                _warn_not_on_install_host(key, url, install_host)
                continue
            item = f"{repo_ref.GITHUB_CANONICAL_HOST}/{slug}" if slug else None
            enterprise = None if slug else github_enterprise_ref(url, install_host)
            if enterprise is not None:
                # Keyed under its own host: the broker's GitHub forge at that
                # host asks `github:<host>/owner/name`, and a github.com forge
                # never does, so the entry admits nothing on github.com.
                item = "/".join(enterprise)
        else:
            ref = repo_ref.try_parse(url)
            segments = _repo_segments_for_kind(ref, kind) if ref else ()
            item = f"{ref.host}/{'/'.join(segments)}" if ref and ref.host else None
            if item and len(segments) < MIN_REPOSITORY_DEPTH:
                # A group, not a project: no forge's `parse` answers with fewer
                # than two segments, so the key could never be asked for and
                # every project under it would be refused with nothing pointing
                # here. The GitHub branch refuses the same shape above.
                LOGGER.warning(
                    "Skipping %s repository %r: it names a group or namespace, not a "
                    "repository; register each repository by its own URL.",
                    key, url,
                )
                continue
        if not item and kind == GITHUB_REPO_TYPE:
            # The URL may well have a host and a path; what it lacks is being
            # a two-segment github.com repository -- most often another
            # forge's URL typed `github` from habit.
            LOGGER.warning(
                "Skipping %s repository %r: it is typed github but is not a "
                "github.com owner/name repository; correct its type or its URL.",
                key, url,
            )
            continue
        if not item:
            LOGGER.warning(
                "Skipping %s repository %r: no host and path to key it by. "
                "Register a %s repository by its URL (https://<host>/<path>).",
                key, url, kind,
            )
            continue
        item = f"{kind}:{item.lower()}"
        if item not in keys:
            keys.append(item)
    return keys


#: The fewest path segments any forge's repository has: `owner/name` on
#: GitHub, `group/project` on GitLab.
MIN_REPOSITORY_DEPTH = 2


def get_managed_repo_keys() -> list[str]:
    """The `managed_repos` entries of every forge, as `host/path` keys."""
    return _repository_keys(get_managed_repo_entries(), MANAGED_REPOS_KEY)


#: The scheme of the URL `managed_repo_key` rewrites a spelling to before it
#: keys it.
CLONE_SPELLING_SCHEME = "https://"


def _clone_host_and_segments(ref: repo_ref.RepoRef | None) -> tuple[str, tuple[str, ...]]:
    """The host and the path segments of a clone spelling; no host when it names none.

    The host and the path are the ones the broker's registry resolves a
    request by (`providers.registry.resolve`): `repo_ref.parse`'s, so a port,
    a user, a query and a fragment of a URL are in neither, an scp remote is
    `[user@]host:path`, and a trailing `.git` is dropped. A schemeless
    `host/path` on a host `repo_ref` does not know, which is the list's own
    name of a repository on a self-managed host (`get_managed_repos`), has
    its first segment as the host, as the registry lifts it. An alias of
    GitHub's host (`repo_ref.GITHUB_HOSTS`) is github.com.
    """
    if ref is None:
        return "", ()
    host, segments = ref.host, ref.segments
    if not host and len(segments) > MIN_REPOSITORY_DEPTH:
        host, segments = segments[0].lower(), segments[1:]
    if host in repo_ref.GITHUB_HOSTS:
        host = repo_ref.GITHUB_CANONICAL_HOST
    return host, tuple(segments)


def _registered_url(host: str, segments: tuple[str, ...]) -> str:
    """`https://<host>/<path>`, the URL a registration of the repository would be.

    A registration is read more strictly than a clone spelling
    (`extract_github_slug`, `github_enterprise_ref`); this form is what lets
    a clone spelling of the same repository meet those rules.
    """
    return f"{CLONE_SPELLING_SCHEME}{host}{repo_ref.PATH_SEPARATOR}{repo_ref.PATH_SEPARATOR.join(segments)}"


#: The hosts a forge type's broker forge answers for besides the one a
#: registration names, as its `hosts` lists them (`providers.gitlab.forge`,
#: `providers.bitbucket.forge`): alias, then the registration's host.
FORGE_HOST_ALIASES = {
    GITLAB_REPO_TYPE: {"www.gitlab.com": repo_ref.GITLAB_CANONICAL_HOST},
    BITBUCKET_REPO_TYPE: {"www.bitbucket.org": repo_ref.BITBUCKET_CANONICAL_HOST},
}

#: A Bitbucket Data Center project key, and the path segments its clone and
#: web URLs carry around `KEY/slug`, as
#: `providers.bitbucket_datacenter.forge` reads them.
DATACENTER_PROJECT_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
DATACENTER_SCM = "scm"
DATACENTER_PROJECTS = "projects"
DATACENTER_USERS = "users"
DATACENTER_REPOS = "repos"
DATACENTER_PERSONAL_MARK = "~"
#: Segments in `scm/KEY/slug`, and the fewest in `projects/KEY/repos/slug`.
DATACENTER_SCM_DEPTH = 3
DATACENTER_PROJECTS_DEPTH = 4


def _datacenter_segments(repo: object, segments: tuple[str, ...]) -> tuple[str, ...] | None:
    """`(KEY, slug)` for a Bitbucket Data Center path, else None.

    The reading of `BitbucketDataCenterForge.parse`: `scm/KEY/slug` is the
    clone URL's path and `projects/KEY/repos/slug[/...]` the web page's, and
    both name `KEY/slug`. A personal repository (`~user/...`, `users/...`),
    any other path that leads with `scm` or `projects`, and a path that is
    not a project key and one slug name nothing, as that `parse` refuses
    them.
    """
    text = str(repo).strip()
    if text.startswith(DATACENTER_PERSONAL_MARK) or repo_ref.PATH_SEPARATOR + DATACENTER_PERSONAL_MARK in text:
        return None
    lowered = [segment.lower() for segment in segments]
    if lowered and lowered[0] == DATACENTER_USERS:
        return None
    if len(segments) == DATACENTER_SCM_DEPTH and lowered[0] == DATACENTER_SCM:
        segments = segments[1:]
    elif len(segments) >= DATACENTER_PROJECTS_DEPTH and lowered[0] == DATACENTER_PROJECTS and lowered[2] == DATACENTER_REPOS:
        segments = (segments[1], segments[3])
    elif lowered and lowered[0] in (DATACENTER_SCM, DATACENTER_PROJECTS):
        return None
    if len(segments) != MIN_REPOSITORY_DEPTH or not DATACENTER_PROJECT_KEY_RE.fullmatch(segments[0]):
        return None
    return tuple(segments)


def _spellings_as_type(repo: object, kind: str) -> list[object]:
    """The spellings of `repo` to key as an entry of type `kind`, in order.

    The spelling as written, which is how a bare GitHub `owner/name` keys,
    and as the URL a registration of the same repository would be
    (`_registered_url`), on the host the type's forge keys an
    alias under. A Bitbucket Data Center spelling is read by that forge's
    path layout alone, so one it refuses has no spelling here.
    """
    ref = repo_ref.try_parse(repo)
    host, segments = _clone_host_and_segments(ref)
    if kind == BITBUCKET_DATACENTER_REPO_TYPE:
        named = _datacenter_segments(repo, segments) if host else None
        return [_registered_url(host, named)] if named else []
    spellings = [repo]
    if host:
        host = FORGE_HOST_ALIASES.get(kind, {}).get(host, host)
        spellings.append(_registered_url(host, segments))
    return spellings


def managed_repo_key(repo: str, entries: list[dict[str, str]] | None = None) -> str | None:
    """The `get_managed_repo_keys` key of the managed repository `repo` names, else None.

    `repo` is a name or a URL in any spelling `_repository_keys` reads: the
    list's own name, a bare GitHub `owner/name`, `host/path`, a clone URL. It
    does not say which forge it is on, so it is keyed once as each type the
    list registers, and the key that the list holds is the answer. Two
    spellings name one managed repository when their keys are equal. `entries`
    is `get_managed_repo_entries` when the caller has read it already; a list
    that cannot be read raises as that read does.
    """
    if entries is None:
        entries = get_managed_repo_entries()
    managed = _repository_keys(entries, MANAGED_REPOS_KEY)
    kinds = dict.fromkeys(str(entry.get("type") or "") for entry in entries)
    # `_repository_keys` warns about an entry it skips. Here the entry is the
    # caller's spelling tried as a type, not a registration, so a skip is
    # only "not this type" and the warning would name a registration fault.
    was_disabled, LOGGER.disabled = LOGGER.disabled, True
    try:
        for kind in kinds:
            if not kind:
                continue
            candidates = [{"url": spelling, "type": kind} for spelling in _spellings_as_type(repo, kind)]
            for key in _repository_keys(candidates, MANAGED_REPOS_KEY):
                if key in managed:
                    return key
    finally:
        LOGGER.disabled = was_disabled
    return None


#: What separates a URL's user and password from its host.
USERINFO_SEPARATOR = "@"


def repository_display_name(repo: object) -> str:
    """`host/path` for a repository as a caller spelled it, to print: never the raw string.

    A URL may carry a user and a token before its host, and a query after its
    path; neither is printed. The reading is `repo_ref`'s, as
    `gitops_preflight._display_name` prints a registered URL. A string
    `repo_ref` refuses is printed on one line, from after its scheme and its
    last `@`, and without a query or a fragment.
    """
    ref = repo_ref.try_parse(repo)
    if ref is not None:
        return str(ref)
    text = str(repo or "").split(repo_ref.SCHEME_SEPARATOR, 1)[-1].rsplit(USERINFO_SEPARATOR, 1)[-1]
    return " ".join(re.split(r"[?#]", text, maxsplit=1)[0].split())


def managed_repo_display_name(repo: object, entries: list[dict[str, str]] | None = None) -> str:
    """The managed list's own name of the repository `repo` names, else `repository_display_name`.

    For a message about a repository a caller spelled: the name the list
    gives it is the one the verbs accept and the one a reader knows, and it
    never holds what the caller's spelling carried besides the name.
    """
    if entries is None:
        entries = get_managed_repo_entries()
    key = managed_repo_key(repo, entries)
    if key is not None:
        for name in _forge_repo_names(entries, MANAGED_REPOS_KEY, mounted_repo_entries(CONTEXT_REPOS_KEY)):
            if managed_repo_key(name, entries) == key:
                return name
    return repository_display_name(repo)


def get_context_repo_keys() -> list[str]:
    """The `context_repos` entries of every forge, as `host/path` keys."""
    return _repository_keys(get_context_repo_entries(), CONTEXT_REPOS_KEY)


def get_project_repo_keys() -> list[str]:
    """The `project_repos` entries of every forge, as `host/path` keys."""
    return _repository_keys(get_project_repo_entries(), PROJECT_REPOS_KEY)


def registered_github_names(*lists: str) -> dict[str, str]:
    """Each GitHub entry's key, as `get_managed_repo_keys` writes it, to its `owner/name` as registered.

    For the lists named (`MANAGED_REPOS_KEY`, `CONTEXT_REPOS_KEY`,
    `PROJECT_REPOS_KEY`), each read as its own getter reads it. The value is
    the name the operator writes the minter's policy for, and the broker names
    a repository to the minter with it (`credential_proxy.minter_repository_name`).
    The first entry wins. An entry of another forge, or one the key reader
    skips, has no value. An owner the minter is bound to (`GITHUB_ORG`, which
    the operator renders onto the broker from the organization its policy
    sync reads) is named as bound, since that names the directory the minter
    reads its policies from. Any other owner is kept as registered.
    """
    names: dict[str, str] = {}
    install_host = github_host()
    bound_org = (os.environ.get("GITHUB_ORG") or "").strip("/")
    readers = {
        MANAGED_REPOS_KEY: get_managed_repo_entries,
        CONTEXT_REPOS_KEY: get_context_repo_entries,
        PROJECT_REPOS_KEY: get_project_repo_entries,
    }
    for entries in (readers[name]() for name in lists):
        for entry in entries:
            if str(entry.get("type") or "") != GITHUB_REPO_TYPE:
                continue
            url = entry.get("url", "")
            slug = extract_github_slug(url)
            if slug:
                if install_host != repo_ref.GITHUB_CANONICAL_HOST:
                    continue
                item, path = f"{repo_ref.GITHUB_CANONICAL_HOST}/{slug}", slug
            else:
                enterprise = github_enterprise_ref(url, install_host)
                if enterprise is None:
                    continue
                item, path = "/".join(enterprise), enterprise[1]
            owner, sep, name = path.partition("/")
            if sep and bound_org and "/" not in bound_org and owner.lower() == bound_org.lower():
                path = f"{bound_org}/{name}"
            names.setdefault(f"{GITHUB_REPO_TYPE}:{item.lower()}", path)
    return names


def get_managed_repos() -> list[str]:
    """Every managed repository, with the name that the verbs accept.

    A GitHub entry has its bare `owner/name`, with the spelling of its
    registration. This is the value that `get_managed_github_repos` returns.
    The name stays bare when the list names other forges. Thus the name of a
    repository does not change when an administrator adds a second forge.
    The entry of each other forge has the form `host/path`, because that
    forge has no canonical host to remove: `gitlab.com/acme/infra`, or the
    host of a self-managed instance. A GitHub entry on a GitHub Enterprise
    Server host has that form too: `ghe.example.com/acme/infra`.

    A broker that serves more than one forge refuses a name without a host.
    The sandbox client sends a bare GitHub name as its registered URL
    (`vcs_client._on_the_wire`) when `sendable_github_slugs` permits it. Some
    GitHub names are not in that rule. When the managed list or the context
    list holds an entry of another forge, each of these names has the form
    `github.com/owner/name`:

    - a slug that an entry of another forge in one of the two lists also
      spells;
    - an entry that an administrator registered by hand without a URL.

    The first case can occur on an install that the operator seeded. An
    example is a GitLab context repository with the same path as a managed
    GitHub repository, such as the upstream of a mirror.

    The list logs and skips an entry of a type that no forge in this image
    serves. It also logs and skips an entry that names no host. It does the
    same for an unreadable GitHub URL.
    """
    # Read the context list only from the mounted file, as the client does.
    # The list and the client must agree on the names that they send bare.
    # This read does not raise and does not start a subprocess. Thus it
    # cannot prevent an answer from this list.
    return _forge_repo_names(
        get_managed_repo_entries(), MANAGED_REPOS_KEY, mounted_repo_entries(CONTEXT_REPOS_KEY)
    )


def sendable_github_slugs(entries: list[dict[str, str]]) -> dict[str, str]:
    """Map each bare `owner/name` (lower case) to the registered URL of its GitHub entry.

    This function holds the one rule for the GitHub names that the client
    can send bare to a broker with more than one forge.
    `vcs_client._on_the_wire` sends a name in this map as its URL.
    `get_managed_repos` adds the host to a GitHub name that is not in this
    map. Only an entry with a registered URL counts, because the client does
    not make a forge URL. Only a slug that no entry of another forge spells
    counts. The type of that entry does not matter. It also does not matter
    if the list skips that entry. The client does not decide which forge an
    ambiguous name identifies.
    """
    github: dict[str, str] = {}
    other: set[str] = set()
    for entry in entries:
        url = str(entry.get("url") or "").strip()
        if str(entry.get("type") or "") == GITHUB_REPO_TYPE:
            slug = extract_github_slug(url)
            if slug and "://" in url:
                github.setdefault(slug.lower(), url)
        else:
            # Use the one repository parser, not a manual split. An scp
            # remote (`git@host:group/name.git`) has no `/` after the host. A
            # manual split read it as `name` and did not find the collision.
            ref = repo_ref.try_parse(url)
            if ref is not None:
                segments = _repo_segments_for_kind(ref, str(entry.get("type") or ""))
                other.add("/".join(segments).lower())
    return {slug: url for slug, url in github.items() if slug not in other}


def _forge_repo_names(
    entries: list[dict[str, str]], key: str, context: list[dict[str, str]] = ()
) -> list[str]:
    served = set(FORGE_PROPOSAL_NOUNS)
    github = [entry["repo"] for entry in _github_entries(
        [e for e in entries if e.get("type") == GITHUB_REPO_TYPE], key, fold_case=False
    )]
    others: list[str] = []
    install_host = github_host()
    for entry in entries:
        kind, url = entry.get("type"), entry.get("url", "")
        if kind == GITHUB_REPO_TYPE:
            # A GitHub Enterprise Server repository is named with its host, as
            # another forge's is: the links and the broker read the host from
            # the name.
            enterprise = None if extract_github_slug(url) else github_enterprise_ref(url, install_host)
            if enterprise is not None:
                name = "/".join(enterprise)
                if name not in others:
                    others.append(name)
            continue
        if kind not in served:
            LOGGER.warning("Skipping %s repository %r: no provider for type %r.", key, url, kind)
            continue
        if _names_a_port(url) and (kind != GITEA_REPO_TYPE or "://" not in str(url)):
            # Before parsing: the parser reads a URL's host without its port
            # and a bare `host:8443/path` as an scp remote, so either would
            # come back named on another endpoint than the one registered.
            # Self-managed Gitea URLs seeded by the operator carry `://` and
            # an explicit port (`http://gitea:3000/owner/repo`), which the
            # broker's GiteaForge matches by host and reaches on its
            # configured port.
            if kind == GITEA_REPO_TYPE:
                LOGGER.warning(
                    "Skipping %s repository %r: write a Gitea repository with a port "
                    "as a full URL (scheme://host:port/owner/repo), or omit the port.",
                    key, url,
                )
            else:
                LOGGER.warning(
                    "Skipping %s repository %r: a host with a port is not supported; "
                    "the broker serves a forge on its standard HTTPS port only.",
                    key, url,
                )
            continue
        ref = repo_ref.try_parse(url)
        if ref is None or not ref.host or not HOSTNAME_RE.fullmatch(ref.host):
            LOGGER.warning(
                "Skipping %s repository %r: no host and path to name it by. "
                "Register a %s repository by its URL (https://<host>/<path>), "
                "with a fully qualified hostname.",
                key, url, kind,
            )
            continue
        segments = _repo_segments_for_kind(ref, str(kind or ""))
        if len(segments) < MIN_REPOSITORY_DEPTH:
            # As `_repository_keys` skips it on the broker side: one segment
            # below the host is a group or namespace, and `host/group` would
            # read downstream as a bare GitHub `owner/name`.
            LOGGER.warning(
                "Skipping %s repository %r: it names a group or namespace, not a "
                "repository; register each repository in it by its own URL.",
                key, url,
            )
            continue
        name = f"{ref.host}/{'/'.join(segments)}"
        if name not in others:
            others.append(name)
    # A GitHub name stays bare when the lists name other forges, but only if
    # the sandbox client can send it bare. This code uses the same
    # `sendable_github_slugs` rule on the same entries as the client. These
    # entries include the skipped entries and the context entries. Thus the
    # two do not disagree. If no entry of another forge exists, every name
    # stays bare. A broker that serves only GitHub accepts a name without a
    # host.
    pool = list(entries) + list(context)
    if any(str(e.get("type") or "") != GITHUB_REPO_TYPE for e in pool):
        sendable = sendable_github_slugs(pool)
        github = [
            slug if slug.lower() in sendable else f"{repo_ref.GITHUB_CANONICAL_HOST}/{slug}"
            for slug in github
        ]
    return github + others


_PORT_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://(?:[^/@]+@)?[^/:]+:\d+(?:/|$)|[^/@:]+:\d+(?:/|$)|[^/@]+@[^/:]+:\d+/[^/]+/)",
    re.I,
)


def _names_a_port(url: str) -> bool:
    """Whether a registered URL, or a bare `host:port/path`, names a port."""
    return bool(_PORT_RE.match(str(url).strip()))


def proposal_noun(repo: str) -> str:
    """What the forge holding `repo` calls a change proposal.

    Read off the type the managed entry was registered as, so a GitLab
    repository's ledger says "merge request" while every GitHub one, and
    anything this cannot place, keeps saying "pull request".
    """
    host, _ = split_host(repo) if repo else ("", "")
    if not host or host == repo_ref.GITHUB_CANONICAL_HOST:
        kind = GITHUB_REPO_TYPE
    else:
        kind = None
        try:
            entries = get_managed_repo_entries()
        except Exception:
            entries = []
        for entry in entries:
            ref = repo_ref.try_parse(entry.get("url", ""))
            if ref is not None:
                segments = _repo_segments_for_kind(ref, str(entry.get("type") or ""))
                if f"{ref.host}/{'/'.join(segments)}".lower() == repo.lower():
                    kind = entry.get("type")
                    break
    return FORGE_PROPOSAL_NOUNS.get(kind or "", DEFAULT_PROPOSAL_NOUN)


def get_managed_github_repos() -> list[str]:
    """Extracts managed GitHub repositories ('owner/name' slugs) from the state ConfigMap.

    Two spellings of one slug are two entries here, as they were before the
    context list existed: every reader of this list compares the spelling.
    """
    return _github_slugs(get_managed_repo_entries(), MANAGED_REPOS_KEY, fold_case=False)


def get_managed_github_repo_names() -> list[str]:
    """The managed GitHub repositories, named as the verbs take them.

    `owner/name` on github.com, and `<host>/owner/name` on the install's
    GitHub Enterprise Server host. For a reader that picks a repository to act
    on (the delivery ledger), not for a reader that
    compares a bare slug: `get_managed_github_repos` stays bare, and on a GitHub
    Enterprise Server install it is empty.
    """
    return _github_slugs(get_managed_repo_entries(), MANAGED_REPOS_KEY, fold_case=False, enterprise=True)


def get_context_github_repos() -> list[str]:
    """The GitHub `owner/name` slugs under `context_repos`, in ConfigMap order.

    A slug that also appears in `managed_repos` is returned here too: the
    caller asked which repositories to read for intent, and the GitOps repo
    is one of them. Nothing goes the other way — this list never reaches
    `resolve_repo` or `get_managed_github_repos`.
    """
    return _github_slugs(get_context_repo_entries(), CONTEXT_REPOS_KEY, fold_case=True)


def get_context_github_repo_entries() -> list[dict]:
    """The `context_repos` GitHub entries as `[{repo, ref}]`, in ConfigMap order.

    The same list as `get_context_github_repos` with each slug's branch pin
    beside it (None when the entry has none), for the one caller that passes
    the pin on to a clone. An entry whose pin was refused carries it under
    `refused_ref` instead, and that caller skips the repository. Same skip
    rule, same warning, same one-way relationship to the managed list.
    """
    return _github_entries(get_context_repo_entries(), CONTEXT_REPOS_KEY, fold_case=True, enterprise=True)


def _canonical_repo_id(repo: str) -> str:
    """Return a lowercase host-qualified repository identifier for deduplication."""
    host, path = split_host(repo) if repo else ("", "")
    if not host:
        return f"{repo_ref.GITHUB_CANONICAL_HOST}/{repo}".lower()
    return f"{host}/{path}".lower()


def get_context_repo_specs() -> list[dict[str, str | None]]:
    """Return `context_repos` across all supported VCS providers in ConfigMap order.

    Each item has the shape `{"repo": <verb_name>, "ref": <optional_ref>}`.
    This function skips entries with `refused_ref` and excludes repositories
    that appear in `get_managed_repos()`. It raises `RuntimeError` if the
    state file cannot be read.
    """
    entries = get_context_repo_entries()
    if not entries:
        return []
    managed = get_managed_repos()
    try:
        managed_entries = get_managed_repo_entries()
    except Exception:  # noqa: BLE001 - `get_managed_repos` already succeeded
        managed_entries = mounted_repo_entries(MANAGED_REPOS_KEY)

    pool = list(entries) + list(managed_entries)
    multi_vcs = any(str(e.get("type") or "") != GITHUB_REPO_TYPE for e in pool) or any(
        split_host(m)[0] not in ("", repo_ref.GITHUB_CANONICAL_HOST) for m in managed
    )
    sendable = sendable_github_slugs(pool) if multi_vcs else {}
    served = set(FORGE_PROPOSAL_NOUNS)
    install_host = github_host()
    managed_ids = {_canonical_repo_id(m) for m in managed}

    specs: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for entry in entries:
        kind = str(entry.get("type") or "")
        url = entry.get("url", "")
        if kind not in served:
            LOGGER.warning(
                "Skipping %s repository %r: no provider for type %r.",
                CONTEXT_REPOS_KEY,
                url,
                entry.get("type"),
            )
            continue
        if kind == GITHUB_REPO_TYPE:
            slug = extract_github_slug(url)
            enterprise = None if slug else github_enterprise_ref(url, install_host)
            if enterprise is not None:
                name = "/".join(enterprise)
            elif slug and install_host != repo_ref.GITHUB_CANONICAL_HOST:
                _warn_not_on_install_host(CONTEXT_REPOS_KEY, url, install_host)
                continue
            elif slug:
                name = (
                    slug
                    if (not multi_vcs or slug.lower() in sendable)
                    else f"{repo_ref.GITHUB_CANONICAL_HOST}/{slug}"
                )
            else:
                LOGGER.warning(
                    "Skipping %s repository %r: not a GitHub repository URL.",
                    CONTEXT_REPOS_KEY,
                    url,
                )
                continue
        else:
            if _names_a_port(url) and (kind != GITEA_REPO_TYPE or "://" not in str(url)):
                if kind == GITEA_REPO_TYPE:
                    LOGGER.warning(
                        "Skipping %s repository %r: write a Gitea repository with a port "
                        "as a full URL (scheme://host:port/owner/repo), or omit the port.",
                        CONTEXT_REPOS_KEY,
                        url,
                    )
                else:
                    LOGGER.warning(
                        "Skipping %s repository %r: a host with a port is not supported; "
                        "the broker serves a forge on its standard HTTPS port only.",
                        CONTEXT_REPOS_KEY,
                        url,
                    )
                continue
            parsed = repo_ref.try_parse(url)
            if parsed is None or not parsed.host or not HOSTNAME_RE.fullmatch(parsed.host):
                LOGGER.warning(
                    "Skipping %s repository %r: no host and path to name it by. "
                    "Register a %s repository by its URL (https://<host>/<path>), "
                    "with a fully qualified hostname.",
                    CONTEXT_REPOS_KEY,
                    url,
                    kind,
                )
                continue
            segments = _repo_segments_for_kind(parsed, kind)
            if len(segments) < MIN_REPOSITORY_DEPTH:
                LOGGER.warning(
                    "Skipping %s repository %r: it names a group or namespace, not a "
                    "repository; register each repository in it by its own URL.",
                    CONTEXT_REPOS_KEY,
                    url,
                )
                continue
            name = f"{parsed.host}/{'/'.join(segments)}"

        canon = _canonical_repo_id(name)
        if canon in seen:
            continue
        seen.add(canon)
        if entry.get(CONTEXT_REF_REFUSED_KEY) is not None:
            continue
        if canon in managed_ids:
            continue
        specs.append({"repo": name, CONTEXT_REF_KEY: entry.get(CONTEXT_REF_KEY)})
    return specs


def gitops_repo_key_text() -> str:
    """The raw value of the `gitops_repo` key, stripped; "" when the key is absent.

    Raises `RuntimeError` when the value cannot be read, as `get_managed_repos`
    does, so that a caller can tell "no key" from "could not read the key".
    """
    return _read_state_text(GITOPS_REPO_KEY).strip()


def get_gitops_repo(managed: list[str] | None = None) -> str | None:
    """The repository with role gitops, with the name that `get_managed_repos` gives it.

    That is the bare `owner/name` on github.com, and `<host>/<path>` on GitLab
    and on a GitHub Enterprise Server host. The value is read from the
    operator's `gitops_repo` key and matched against `managed_repos`, so the
    name is always a name that the verbs accept. `managed` is the result of
    `get_managed_repos` when the caller has read it already.

    None when the key is absent, empty, cannot be read or parsed, or names a
    repository that is not in `managed_repos`. The ConfigMap is
    administrator-writable, and an administrator can remove the repository
    from the list and keep the key: a stale key must not choose a repository
    that the install does not manage.
    """
    try:
        text = gitops_repo_key_text()
    except Exception:  # noqa: BLE001 - None is the documented answer
        return None
    if not text:
        return None
    try:
        item = json.loads(text)
    except json.JSONDecodeError as err:
        LOGGER.warning("Ignoring %s: it is not a JSON {type, url} entry: %s", GITOPS_REPO_KEY, err)
        return None
    if not isinstance(item, dict):
        LOGGER.warning("Ignoring %s: it is not a JSON {type, url} entry: %r", GITOPS_REPO_KEY, text)
        return None
    wanted = _parse_repos_json(json.dumps([item]), GITOPS_REPO_KEY)
    wanted_keys = _repository_keys(wanted, GITOPS_REPO_KEY) if wanted else []
    if not wanted_keys:
        return None
    try:
        entries = get_managed_repo_entries()
        if managed is None:
            managed = get_managed_repos()
    except Exception:  # noqa: BLE001 - the resolver's own read reports it
        return None
    # The entry as the list spells it: the same URL first, then the same
    # repository in another spelling.
    exact = [entry for entry in entries if entry == wanted[0]]
    same = exact or [
        entry for entry in entries
        if _repository_keys([entry], MANAGED_REPOS_KEY) == wanted_keys
    ]
    if not same:
        LOGGER.warning(
            "Ignoring %s %r: it names a repository that is not in %s.",
            GITOPS_REPO_KEY, wanted[0].get("url"), MANAGED_REPOS_KEY,
        )
        return None
    context = mounted_repo_entries(CONTEXT_REPOS_KEY)
    for name in _forge_repo_names(same[:1], MANAGED_REPOS_KEY, list(entries) + list(context)):
        if name in managed:
            return name
    LOGGER.warning(
        "Ignoring %s %r: its %s entry is one that this image skips (the warning "
        "above for that entry says why), so it names no repository the verbs accept.",
        GITOPS_REPO_KEY, wanted[0].get("url"), MANAGED_REPOS_KEY,
    )
    return None


def report_publish_repository() -> str | None:
    """The repository an install's report store key is made of; None for no_forge.

    The broker's rule (credential_proxy.report_publish_repository_for): none
    registered is no_forge, one is that one, several are the `gitops_repo`
    key's repository when it names one of them, else no_forge. Raises
    `RuntimeError` instead of answering no_forge when `managed_repos` holds a
    value this image cannot use (`managed_repos_registered`), and when the
    `gitops_repo` key cannot be read on an install with several, as the
    broker's own read refuses then.
    """
    managed = get_managed_repos()
    if not managed:
        if managed_repos_registered():
            raise RuntimeError(
                "managed_repos in $GITOPS_STATE_CONFIGMAP holds a value this image cannot "
                "use (it does not parse as a list of {type, url} entries, or names a forge "
                "type this image does not serve), so the report store key is not known"
            )
        return None
    if len(managed) == 1:
        return managed[0]
    if not gitops_repo_key_text():
        return None
    return get_gitops_repo(managed)


def resolve_repo(workspace: str | Path | None = None) -> str:
    """Resolve the GitOps repository as `owner/name`.

    Order:
    1. Workspace path clone decoding (if a leased workspace directory is provided).
    2. Workspace lease record (fallback if workspace is the lease holder directory).
    3. Git remote origin of workspace (if workspace is provided).
    4. ConfigMap state ($GITOPS_STATE_CONFIGMAP).
    5. Local git remote origin fallback, for local development only. In the
       pod the cwd is wherever the model put it, so its origin says nothing
       about what the install manages (gke-labs/kube-agents#2989).
    """
    if workspace is not None:
        try:
            workspace_p = Path(workspace).resolve()
            holder = lease_holder(workspace_p)
            if holder is not None:
                try:
                    rel = workspace_p.relative_to(holder.resolve())
                    if rel.parts:
                        clone_segment = rel.parts[0]
                        if ENCODED_SEPARATOR in clone_segment:
                            return clone_segment.replace(ENCODED_SEPARATOR, "/")
                        if "__" in clone_segment:
                            owner, sep, name = clone_segment.partition("__")
                            if owner and name:
                                return qualify(f"{owner}/{name}")
                except ValueError:
                    pass
                record = read_lease(holder)
                if record and record.get("repo"):
                    return qualify(record["repo"])
        except Exception:
            pass

        try:
            from github_token_refresh import get_current_git_repo

            repo = get_current_git_repo(cwd=str(workspace))
            if repo and "/" in repo:
                return repo
        except Exception:
            pass

    managed = get_managed_repos()
    if len(managed) == 1:
        return managed[0]
    elif len(managed) > 1:
        raise RuntimeError(
            f"Multiple repositories configured in ConfigMap ({', '.join(managed)}): "
            "please specify the target repository explicitly (e.g. via --repo <owner/repo>)."
        )

    if in_operator_pod():
        if managed_repos_registered():
            raise RuntimeError(
                "Could not resolve the target repository as owner/name: managed_repos in "
                "the GitOps state ConfigMap ($GITOPS_STATE_CONFIGMAP) holds a value this "
                "image cannot use: it does not parse as a list of {type, url} entries, or "
                "an entry names a forge type this image does not serve or a URL that is not "
                "a repository. Fixing the entry is the user's call; report that."
            )
        raise RuntimeError(
            "Could not resolve the target repository as owner/name: no repository "
            "is registered in the GitOps state ConfigMap ($GITOPS_STATE_CONFIGMAP). "
            "Registering one is the user's call; report that, or pass --repo <owner/repo> "
            "for a repository that is registered."
        )

    from github_token_refresh import get_current_git_repo

    repo = get_current_git_repo()
    if not repo or "/" not in repo:
        raise RuntimeError(
            f"Could not resolve the target repository as owner/name: "
            f"no repos in ConfigMap ($GITOPS_STATE_CONFIGMAP), "
            f"and no origin remote in {Path.cwd()}"
        )
    return repo


def run_git(argv: list[str], cwd: str | Path, *, check: bool = True):
    """A plain `git` runner for callers with no logging seam of their own.

    `submit_suggestion.py` uses this; `audit_report.py` injects its own recorded
    runner instead. `cwd` is mandatory rather than defaulted — a git command
    with no stated working directory is the bug this whole module exists to fix.
    """
    return subprocess.run(
        ["git", *argv], cwd=str(cwd), check=check, capture_output=True, text=True
    )
