#!/usr/bin/env python3
"""vcs_client.py — the version-control verbs, as a library the sandbox's Python can import.

`vcs.py` is the command line the model drives; this is the same thing for the
scripts that used to shell `gh` and the credential shim -- the issue resolver,
the suggestion submitter, the pull-request scan gate -- so that a consumer
reaches a forge the way the skill does: one broker call per verb, a working copy
with no remote and no credential for everything local. Extracted rather than
reimplemented, so the callers cannot drift.

Everything that spends a credential goes through `call()`, which is
`POST /v1/vcs/<verb>` on the credential broker. Everything else runs the
sandbox's own git, by absolute path, against a copy `clone()` unpacked from a
bundle. The session store under `ROOT/.sessions` remembers, per working copy,
which branch the copy was cloned from and what each branch last published --
the two facts `publish()` proves its revisions against.

The operations mirror the command line: `capabilities`, `clone`, `branch`,
`commit`, `publish`, `discard`, `forge(verb, payload)` for the collaboration
verbs, and `local(session, args, verb)` for a read. `snapshot` is the one that
is not a working copy: one revision's files, with no history. Each returns the JSON the
command line would have printed and raises `VcsError` where it would have
printed one.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
from pathlib import Path

# `/opt/defaults/scripts` and `/opt/data/scripts` are how a script in the agent
# pod finds its siblings. They are left off when this file *is* the trusted copy
# the sandbox runs as `hermes`: the entrypoint chowns both to `agent`, and a
# root-owned process must not carry a directory uid 1000 can write on its import
# path at all, even behind site-packages. Nothing is lost by dropping them there
# -- `sys.path[0]` is the trusted directory itself, the closure staged in it is
# complete, and deploy/sandbox/trusted-closure-guard.py fails the build if it
# ever stops being.
TRUSTED_CLOSURE = "/opt/vcs/libexec/platform"
if not str(Path(__file__).resolve()).startswith(TRUSTED_CLOSURE + "/"):
    sys.path.append("/opt/defaults/scripts")
    sys.path.append("/opt/data/scripts")
sys.path.append(str(Path(__file__).resolve().parent))

import credential_proxy_client  # noqa: E402

# The sandbox's own git, by its real path. `git` on PATH is the hardened
# wrapper around this same binary (/opt/vcs/bin/git); the verbs call it
# directly and apply their own hardening. Either way it runs here, against a
# working copy with no remote, and is never given a URL or a credential.
# deploy/sandbox/Dockerfile says how the two are laid out.
LOCAL_GIT = os.environ.get("KUBE_AGENTS_LOCAL_GIT", "/opt/vcs/libexec/git")

ROOT = Path(os.environ.get("KUBE_AGENTS_VCS_ROOT", "/opt/data/scratch/vcs"))
SESSIONS = ROOT / ".sessions"

# How long a working copy nobody has touched is kept. The scratch root sits on
# the sandbox's `/opt/data` claim beside sshd, the shell's scratch and the
# profile mirror, and a copy stays until the same branch is cloned again or
# `discard` is called -- which a landed `submit`, an abandoned card and a plain
# read all never do. Without a bound, a year of remediation branches fills that
# claim, and a full disk is a broken sandbox. 24 hours is what the lease reaper this replaces used; 0 turns it off.
COPY_TTL_HOURS = float(os.environ.get("KUBE_AGENTS_VCS_TTL_HOURS", "24"))

# Who the local revisions are authored by. Overridable, but it needs a value:
# git refuses to commit without one and the resulting error talks about
# `git config --global`, which is a file this container deliberately has none of.
AUTHOR_NAME = os.environ.get("KUBE_AGENTS_VCS_AUTHOR_NAME", "kube-agents")
AUTHOR_EMAIL = os.environ.get(
    "KUBE_AGENTS_VCS_AUTHOR_EMAIL", "kube-agents@users.noreply.invalid"
)

# A change is manifests, not a build output. The broker enforces its own
# ceilings and would refuse a larger payload anyway; refusing here means the
# caller is told before anything is sent.
MAX_BUNDLE_BYTES = 64 << 20

# The most a `snapshot` may unpack to, summed over its regular files. The
# broker caps the tar it sends (32 MiB by default) and an uncompressed tar is
# no smaller than its files, so this is the second bound and not the first:
# it holds if the broker's ceiling is raised, or the tar is not the broker's.
SNAPSHOT_MAX_UNPACKED_BYTES = 64 << 20

# The codes `snapshot` refuses with on this side: a tar member it will not
# write, a tree over the unpacked ceiling, a tree with more files than the
# caller allows, a destination that is not empty.
SNAPSHOT_MEMBER_REFUSED = "SNAPSHOT_MEMBER_REFUSED"
SNAPSHOT_TOO_LARGE = "SNAPSHOT_TOO_LARGE"
SNAPSHOT_TOO_MANY_FILES = "SNAPSHOT_TOO_MANY_FILES"
DESTINATION_NOT_EMPTY = "DESTINATION_NOT_EMPTY"

# The name a path component must never fold to: a `.git` written into the
# sandbox is a repository config some later git would read.
DOTGIT = ".git"
# What Windows strips from the end of a name before it opens it; folded away
# before the `.git` comparison, as git's own NTFS check does.
DOTGIT_TRAILING = ". "
# The names git's discovery (`is_git_directory`) reads a directory as a bare
# repository by: `HEAD`, with `objects` and `refs` beside it or a `commondir`
# that names where they are. git run in such a directory reads its `config`,
# so a snapshot directory that holds them is one some later git would obey.
# Folded as `.git` is.
GIT_DIR_HEAD = "head"
GIT_DIR_OBJECTS = "objects"
GIT_DIR_REFS = "refs"
GIT_DIR_COMMONDIR = "commondir"
BARE_LAYOUT_SKIPPED = (
    "a directory laid out as a bare repository (HEAD, objects, refs), whose config git would read"
)
# git opens a bare repository only when it is named (`--git-dir`, GIT_DIR),
# never by discovery from the working directory. `-c` outranks every config
# file, so a repository cannot turn this off. deploy/sandbox/vcs-git.sh gives
# the agent's own git the same pin.
SAFE_BARE_REPOSITORY = "safe.bareRepository=explicit"
SAFE_FSMONITOR = "core.fsmonitor=false"

# How many untracked files the refusal below names before it counts the rest.
# Enough that the caller can see what it is being asked about -- a stray report
# beside two manifests -- and few enough that a copy someone ran a build in
# does not answer with a screenful and bury the instruction under it.
UNTRACKED_FILES_NAMED = 10

DECISION_MEMORY_DIRS = (
    "knowledge/decision",
    "knowledge/lesson",
    "knowledge/decisions",
    "knowledge/lessons",
)
DECISION_MEMORY_SCRIPT_REL = Path("decision-memory/scripts/decision_memory.py")
DECISION_MEMORY_HEADING = "### Prior decisions and lessons"
DECISION_MEMORY_VALID_EXIT_CODES = (0, 2)
DECISION_MEMORY_BLOCKED = "DECISION_MEMORY_BLOCKED"
DECISION_MEMORY_CHECK_FAILED = "DECISION_MEMORY_CHECK_FAILED"


class VcsError(RuntimeError):
    """A refusal the caller is meant to read, as JSON on stdout.

    `code` and `detail` are the broker's, when the refusal was the broker's:
    SKILL.md's rules are written against the codes -- `BASE_MOVED` means clone
    again, `FORGE_RATE_LIMITED` means wait, `FORGE_REJECTED` means read the
    detail -- so a client that reduced the answer to its message would be
    handing the agent a decision keyed on a field it never receives.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: str | None = None,
        revision: str | None = None,
        entries: list | None = None,
        ceiling: int | None = None,
        retry_at: int | None = None,
    ):
        super().__init__(message)
        # The far side composes a refusal: a `code` that is not a text is no
        # code. The callers look a code up in a set, which a list cannot enter.
        self.code = code if isinstance(code, str) and code else None
        self.detail = detail or None
        # The commit the broker read, on a refusal that has one (`PATH_NOT_FOUND`).
        self.revision = revision or None
        # On `SNAPSHOT_TOO_LARGE`: the entries one level down, each with what a
        # snapshot of it alone measures, and the ceiling, for a caller that
        # asks again with `paths`. Not printed: a listing is for a script, and
        # it can name thousands of entries.
        self.entries = entries if isinstance(entries, list) else None
        self.ceiling = ceiling if isinstance(ceiling, int) and not isinstance(ceiling, bool) else None
        # On `FORGE_RATE_LIMITED`, when the refusal names one: the time to try
        # again, in epoch seconds (`forge_budget.RETRY_AT_FIELD`). Not printed.
        self.retry_at = retry_at if isinstance(retry_at, int) and not isinstance(retry_at, bool) else None

    def as_json(self) -> dict:
        answer = {"error": str(self)}
        if self.code:
            answer["code"] = self.code
        if self.detail:
            answer["detail"] = self.detail
        if self.revision:
            answer["revision"] = self.revision
        return answer


class DecisionMemoryBlockedError(VcsError, PermissionError):
    """Raise when an active Decision Memory guard blocks a change."""

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message, code=DECISION_MEMORY_BLOCKED, detail=detail)


# ---- the broker -----------------------------------------------------------

#: The broker answered and does not route this verb -- an install whose
#: credential-proxy image predates the verb, or the whole `/v1/vcs/*` namespace.
#: Its own code because the codeless fallback every consumer applies is
#: `BROKER_UNREACHABLE`, which names a broker that is down; this one is up.
#: Recognised from a 404 that carries no code of the broker's, which is the
#: shape a missing route has and the shape nothing else on these routes wears.
BROKER_ROUTE_UNSUPPORTED = "BROKER_ROUTE_UNSUPPORTED"

#: The field of a refusal that names the time to try again (`forge_budget.RETRY_AT_FIELD`).
RETRY_AT_FIELD = "retry_at"

#: Where the broker listens. Unset outside the shell sandbox, which is how a
#: caller that only wants a hint from the broker tells "no broker here" from a
#: broker that refused.
BROKER_ENDPOINT_VAR = "CREDENTIAL_PROXY_URL"
# The field in which the batch listing names its repositories, where every
# other verb has `repository` (`vcs_broker.BATCH_REPOSITORIES_FIELD`).
BATCH_REPOSITORIES_FIELD = "repositories"

#: What a caller reads for a 2xx answer that nests deeper than the broker
#: client's bound (`credential_proxy_client.VcsAnswerTooDeep`). The verb's
#: request reached the broker, so the text does not say "retry": a caller does
#: not send a write again without a look.
ANSWER_TOO_DEEP_TEXT = (
    "the broker's answer is nested too deep to read; the request reached the broker and may have taken effect"
)

#: The values of a `publish` answer that must be a text with characters in
#: it, because they are a key and a value of the working copy's record, and
#: what a caller reads when one of them is not. The publish was done, so the
#: text does not say "retry".
PUBLISH_ANSWER_TEXT_FIELDS = ("branch", "revision")
PUBLISH_ANSWER_UNUSABLE_TEXT = (
    "the broker's answer has no usable `{field}`; the request reached the broker and may have taken effect"
)

#: The values of a `clone` answer that are checked before an existing copy is
#: removed, and what a caller reads when one of them is not a text with
#: characters in it, or when the bundle's text does not decode. Each of them
#: is used after the removal, where a failure leaves a record with no tree.
CLONE_VERB = "clone"
CLONE_REPOSITORY_FIELD = "repository"
CLONE_FORGE_FIELD = "forge"
CLONE_REPO_FIELD = "repo"
CLONE_BRANCH_FIELD = "branch"
CLONE_BASE_BRANCH_FIELD = "baseBranch"
CLONE_REVISION_FIELD = "revision"
CLONE_SIZE_FIELD = "size"
CLONE_FILES_FIELD = "files"
CLONE_BUNDLE_BYTES_FIELD = "bundleBytes"
CLONE_HISTORY_FIELD = "history"
CLONE_HISTORY_COMPLETE = "complete"
CLONE_REMOTES_FIELD = "remotes"
CLONE_ANSWER_BUNDLE_FIELD = "bundleBase64"
CLONE_ANSWER_TEXT_FIELDS = (CLONE_BRANCH_FIELD, CLONE_REVISION_FIELD, CLONE_ANSWER_BUNDLE_FIELD)
CLONE_UP_TO_DATE_TEXT_FIELDS = (
    CLONE_FORGE_FIELD,
    CLONE_REPO_FIELD,
    CLONE_BRANCH_FIELD,
    CLONE_REVISION_FIELD,
)
CLONE_ANSWER_UNUSABLE_TEXT = "the broker's answer has no usable `{field}`; the working copy is as it was"
CLONE_HAVE_REVISION_FIELD = "haveRevision"
CLONE_HAVE_BRANCH_FIELD = "haveBranch"
CLONE_UP_TO_DATE_FIELD = "upToDate"
CLONE_REUSED_FIELD = "reused"
SESSION_SPEC_FIELD = "spec"
SESSION_KEY_FIELD = "key"
SESSION_BASE_REVISION_FIELD = "baseRevision"
SESSION_PATH_FIELD = "path"
SESSION_FILE_FIELD = "_file"
SESSION_DEFAULT_BRANCH_FIELD = "defaultBranch"
URL_SCHEME_SEP = "://"
URL_PATH_SEP = "/"
URL_USER_SEP = "@"
SCP_HOST_SEP = ":"
HOST_DOT = "."
GIT_SUFFIX = ".git"
GIT_STATUS_PORCELAIN_IGNORED_ARGS = ("status", "--porcelain", "--ignored", "--untracked-files=all")
GIT_REMOTE_CMD = "remote"
GIT_ALL_REFS_ARGS = ("for-each-ref", "--format=%(refname)", "refs/")
REFS_HEADS_PREFIX = "refs/heads/"
GIT_REV_PARSE_BRANCH_ARGS = ("rev-parse", "--abbrev-ref", "HEAD")
GIT_REV_PARSE_HEAD_ARGS = ("rev-parse", "HEAD")
GIT_CONFIG_CMD = "config"
GIT_CONFIG_LOCAL_LIST_ARGS = (GIT_CONFIG_CMD, "--local", "--no-includes", "--list", "--null")
GIT_CONFIG_NULL_SEP = "\x00"
GIT_CONFIG_KV_SEP = "\n"
GIT_CONFIG_USER_NAME = "user.name"
GIT_CONFIG_USER_EMAIL = "user.email"
GIT_CONFIG_CORE_BARE = "core.bare"
GIT_CONFIG_FALSE = "false"
GIT_CONFIG_FRESH_CLONE_KEYS = frozenset(
    {
        "core.repositoryformatversion",
        "core.filemode",
        GIT_CONFIG_CORE_BARE,
        "core.logallrefupdates",
        "core.ignorecase",
        "core.precomposeunicode",
        "extensions.refstorage",
        "extensions.objectformat",
        GIT_CONFIG_USER_NAME,
        GIT_CONFIG_USER_EMAIL,
    }
)
GIT_LS_FILES_CMD = "ls-files"
GIT_CLONE_QUIET_ARGS = ("clone", "--quiet", "--no-recurse-submodules", "--branch")
GIT_REMOTE_REMOVE_ORIGIN_ARGS = ("remote", "remove", "origin")
BUNDLE_TEMP_SUFFIX = ".bundle"

#: The verb that opens a change proposal, and the record `call()` writes to stderr
#: when the broker answers it with one: a single compact JSON object on its own
#: line, `{"kube-agents.event": "proposal-opened", "proposal": {url, number,
#: title, claim, repo}}`. Every caller that opens a pull request or merge request -- `vcs.py`,
#: submit-suggestion, the fleet audit -- reaches the broker through `call()`, so
#: this is the one place that knows a proposal was opened, with the forge's own
#: url. The agent pod's `pr_opened` plugin (agents/platform/plugins/pr_opened)
#: presents the line's claim to the broker's `proposal-claim` verb, and the
#: broker checks the proposal with the forge. A worker then records the claimed
#: proposal on its card and takes the line out of the terminal output, which is
#: how the thread's PR message is posted without reading the worker's words;
#: every other process keeps the line without its claim. The line proves nothing
#: alone -- any text in the output can take its shape -- which is why the claim
#: is checked. A JSON value rather than a prefixed line, so a pipeline that
#: merges stderr into `jq` reads one more document instead of failing.
#: The claim is the one-time token the broker issues with each proposal it opens
#: for a caller outside the profile role (`CLAIM_TOKEN_FIELD`), which the hook
#: presents back to the broker: `call()`
#: takes it out of the answer, so it never reaches what a caller prints, and a
#: line without a valid claim counts nothing. The plugin holds the same names;
#: its test reads these to keep them equal.
PROPOSAL_CREATE_VERB = "proposal-create"
PROPOSAL_OPENED_KEY = "kube-agents.event"
PROPOSAL_OPENED_EVENT = "proposal-opened"
#: The top-level key of a `proposal-create` answer that holds the claim token
#: (credential_proxy.py `CLAIM_TOKEN_FIELD`), and its field on the record.
CLAIM_TOKEN_FIELD = "claim"
#: The top-level key of a `proposal-create` answer that names the managed
#: repository as the broker resolved it (`vcs_broker.Binding.stamp`), and its
#: field on the record. The hook sends it back with the claim, so it needs no
#: per-forge grammar for the proposal's url.
REPO_FIELD = "repo"
#: The record's field for what the proposal fixes: the fleet audit's finding
#: (`finding_id`, `cluster`, `namespace`, `object`), set by the caller that
#: opened it and never sent to the broker. The hook records the proposal for the
#: post-merge check only when it has one; Session KV derives the kind of fix
#: from the finding id, and the check verifies the fix itself.
TARGET_FIELD = "target"
PROPOSAL_OPENED_FIELDS = ("url", "number", "title", CLAIM_TOKEN_FIELD, REPO_FIELD, TARGET_FIELD)


@functools.lru_cache(maxsize=1)
def _registered_urls() -> dict[str, str]:
    """Map each bare `owner/name` to the URL of its GitHub registration.

    The function reads the managed list and the context list from the
    mounted state file, one time for each process. It applies
    `gitops_workspace.sendable_github_slugs`. `get_managed_repos` applies the
    same rule. Thus the client can send each name that the list keeps bare.
    If the file is missing or unreadable, the map is empty. Then the client
    sends every name as written, and the refusal of the broker is the
    answer. The URL is the text of the registration. This client does not
    make a forge URL, because the allowlist of the broker controls that.
    """
    import gitops_workspace

    # The mounted file only: this runs on every verb, and the kubectl fallback
    # the full readers have would put a subprocess on each one.
    return gitops_workspace.sendable_github_slugs(
        gitops_workspace.mounted_repo_entries(gitops_workspace.MANAGED_REPOS_KEY)
        + gitops_workspace.mounted_repo_entries(gitops_workspace.CONTEXT_REPOS_KEY)
    )


def _on_the_wire(repository: object) -> object:
    """A bare name registered as GitHub, sent as the URL it was registered by.

    The broker refuses a hostless name whenever it is configured with more
    than one forge, and the sandbox cannot see that configuration: a second
    forge can be declared before any repository on it is registered. A name
    the install registered as GitHub is GitHub's either way, so it travels as
    its registration spells it; with one forge the broker resolves both alike.
    """
    if not isinstance(repository, str) or "://" in repository or repository.count("/") != 1:
        return repository
    return _registered_urls().get(repository.lower(), repository)


def call(verb: str, payload: dict, target: dict | None = None, job: str = "") -> dict:
    """`POST /v1/vcs/<verb>`, and the stderr record of a proposal it opened (`PROPOSAL_OPENED_KEY`).

    `target` goes on that record only (`TARGET_FIELD`), never to the broker.
    `job` names the caller's job to the broker's forge-call budget
    (`credential_proxy_client.FORGE_JOB_HEADER`): a job that walks the
    repository list passes its name, and everything else passes none.
    An answer that the broker client refuses as nested too deep raises before
    the record: the proposal can be open with no record line.
    """
    # Positional and unchanged when no job is named, as every caller's was.
    answer = _call(verb, payload, job) if job else _call(verb, payload)
    if verb.replace("_", "-") == PROPOSAL_CREATE_VERB:
        claim = None
        if isinstance(answer, dict) and CLAIM_TOKEN_FIELD in answer:
            answer = dict(answer)
            claim = answer.pop(CLAIM_TOKEN_FIELD)
        _say_opened(answer, claim, target)
    return answer


def _say_opened(answer: object, claim: object = None, target: dict | None = None) -> None:
    """Write the `PROPOSAL_OPENED_KEY` record for the proposal in `answer`, if it names one.

    `claim` is the token `call()` took from the answer's top level. An answer
    with none -- a broker older than the token, or an answer to the profile
    role -- still records the proposal,
    with the `claim` field absent rather than null. `repo` comes from the
    answer's top level too (`REPO_FIELD`), and is absent when the answer has
    no such string.

    Never raises: the proposal is open whatever happens to this line, and a
    caller told otherwise would try to open it again.
    """
    proposal = answer.get("proposal") if isinstance(answer, dict) else None
    if not isinstance(proposal, dict) or not proposal.get("url"):
        return
    fields = {
        field: proposal.get(field)
        for field in PROPOSAL_OPENED_FIELDS
        if field not in (CLAIM_TOKEN_FIELD, REPO_FIELD, TARGET_FIELD)
    }
    if claim is not None:
        fields[CLAIM_TOKEN_FIELD] = claim
    repo = answer.get(REPO_FIELD)
    if isinstance(repo, str) and repo:
        fields[REPO_FIELD] = repo
    if isinstance(target, dict) and target:
        fields[TARGET_FIELD] = target
    record = {PROPOSAL_OPENED_KEY: PROPOSAL_OPENED_EVENT, "proposal": fields}
    # A process started with fd 2 closed has no `sys.stderr`, and `print` would then
    # write to stdout, ahead of the one JSON document the callers print there.
    stream = sys.stderr
    if stream is None:
        return
    try:
        print(json.dumps(record, separators=(",", ":")), file=stream, flush=True)
    except (OSError, TypeError, ValueError, RecursionError):
        # RecursionError: a `target` of the caller that the encoder cannot take.
        pass


def _call(verb: str, payload: dict, job: str = "") -> dict:
    if "repository" in payload:
        payload = {**payload, "repository": _on_the_wire(payload["repository"])}
    if isinstance(payload.get(BATCH_REPOSITORIES_FIELD), list):
        # The batch listing names several, and each travels as one name does.
        payload = {**payload, BATCH_REPOSITORIES_FIELD: [_on_the_wire(name) for name in payload[BATCH_REPOSITORIES_FIELD]]}
    endpoint = os.environ.get(BROKER_ENDPOINT_VAR, "").strip()
    if not endpoint:
        raise VcsError(
            "CREDENTIAL_PROXY_URL is not set, so there is no broker to ask. "
            "This skill runs in the shell sandbox."
        )
    try:
        if job:
            return credential_proxy_client.vcs_call(endpoint, verb, payload, job=job)
        return credential_proxy_client.vcs_call(endpoint, verb, payload)
    except credential_proxy_client.WorkspaceUnavailable as exc:
        # The broker served `/v1/vcs/` and answered that version control is not
        # built on it -- `_handle_vcs_post` with `self.vcs is None`. That is the
        # only place the `VCS_UNAVAILABLE` code comes from, and on a broker that
        # is serving requests at all it should be unreachable: `build_vcs_broker`
        # is "Always built; there is no switch". So this arm is a contradiction
        # made legible rather than a version skew -- kept because an answer
        # nothing is supposed to send is worth naming when it arrives, not
        # collapsed into the codeless fallback where it would read as a broker
        # that is down.
        #
        # The version-skew case does *not* arrive here. It arrives as a codeless
        # 404, immediately below.
        raise VcsError(
            f"this broker says version control is not available on it: {exc}. "
            "That should not be reachable on a running broker; report it.",
            code=BROKER_ROUTE_UNSUPPORTED,
        ) from exc
    except credential_proxy_client.WorkspaceRequestError as exc:
        payload = exc.payload or {}
        code = payload.get("code")
        if not isinstance(code, str) or not code:
            code = None
        if code is None and exc.status == 404:
            # This is the version skew, and it is the shape an older broker
            # actually answers with. A credential-proxy that has the `/v1/vcs/`
            # namespace but no route for a verb this skill calls answers
            # `{"status": "not_found"}` with no code; one older than the
            # namespace falls through to the same codeless 404 from the generic
            # handler. Both used to land on `payload.get("code")` being None and
            # be reported by every consumer as `BROKER_UNREACHABLE` -- an
            # operator sent to look for a broker that is down, finding one that
            # is up and old.
            #
            # Safe to read a bare 404 this way because no other refusal on these
            # routes wears it: a forge 404 is coded `FORGE_NOT_FOUND` by
            # `providers.errors`, the managed-repository check answers 403 with
            # `REPOSITORY_NOT_MANAGED`, the registry's refusals are 400s, and
            # `vcs_broker` raises no 404 of its own. A 404 whose body is not
            # even JSON -- an ingress or a Service in front of the wrong pod --
            # lands here too, and that is the right answer for it as well: it
            # says this endpoint does not serve this route, which is true, and
            # it is never "the broker did not answer".
            raise VcsError(
                f"this broker does not serve `{verb}`: {exc}. Its image is "
                "older than this skill; roll the credential-proxy image "
                "forward with the agent and sandbox images.",
                code=BROKER_ROUTE_UNSUPPORTED,
            ) from exc
        raise VcsError(
            payload.get("error", str(exc)),
            code=code,
            detail=payload.get("detail"),
            revision=payload.get("revision"),
            entries=payload.get("entries"),
            ceiling=payload.get("ceiling"),
            retry_at=payload.get(RETRY_AT_FIELD),
        ) from exc
    except credential_proxy_client.TokenUnavailable as exc:
        # The projected token is missing or empty -- the kubelet mid-rewrite,
        # or a volume that was never projected. Nothing the caller can do from
        # here except retry; saying so as JSON keeps the contract every other
        # failure keeps.
        raise VcsError(
            f"the broker credential is not readable: {exc}. Retry shortly; "
            "if it persists the sandbox's token volume is not projected."
        ) from exc
    except urllib.error.URLError as exc:
        # Connection refused or dropped: a restarting broker, or a policy in
        # the way. HTTP errors never reach here -- vcs_call turns them into
        # WorkspaceRequestError above -- so this is the transport failing.
        raise VcsError(
            f"the broker at {endpoint} could not be reached: {exc.reason}. "
            "Retry shortly."
        ) from exc
    except credential_proxy_client.BrokerDisconnected as exc:
        # The connection broke after the request was on the wire -- a broker
        # evicted or rolled mid-answer. `urllib` wraps only the send in
        # `URLError`, so this never reached the arm above; the transport module
        # names it, because nothing in this file may import a network client.
        #
        # Its own arm and not folded into the "not JSON" one below: that
        # sentence says the broker answered when in fact it stopped, and a
        # truncated answer may have been acted on at the far end. They are
        # separate types as well as separate stories -- an `IncompleteRead` is
        # an `HTTPException` and a `RemoteDisconnected` is an `OSError`, so
        # neither would land on `ValueError` even if that reading were wanted.
        #
        # Everything downstream is built on the one exception type this
        # function promises: `sweep_stale_issues` says "nothing here raises",
        # `_fetch_comments` says it returns `[]` rather than raising, and
        # `github_scan_gate.run_resolver_poll` would turn the traceback into a
        # `RuntimeError` where the SKILL promises a reason code -- losing every
        # managed repository's poll to one broken read.
        raise VcsError(
            f"the connection to the broker at {endpoint} broke before the "
            f"answer was complete ({exc}). Retry shortly; if it persists the "
            "broker is restarting under load."
        ) from exc
    except credential_proxy_client.VcsAnswerTooDeep as exc:
        raise VcsError(ANSWER_TOO_DEEP_TEXT) from exc
    except ValueError as exc:
        raise VcsError(
            "the broker answered with something that is not JSON; retry, and "
            "if it persists the broker is unhealthy."
        ) from exc


# ---- the local working copy ----------------------------------------------


def local_git(cwd: Path, *args: str, check: bool = True, text: bool = True) -> subprocess.CompletedProcess:
    """git, in this container, on a repository with no remote.

    `text=False` returns stdout and stderr as bytes, for a caller whose
    output holds file content: text mode's universal newlines would turn a
    lone carriage return in it into a line break.

    The environment is the argument that this cannot execute anything the
    repository supplied. A bundle carries objects and refs and no config, so the
    only config this copy has is the one git just wrote — which means a
    `.gitattributes` naming `filter.foo.clean` finds no `foo` defined and is
    inert. `core.hooksPath` is pointed at an empty directory rather than left to
    default, because a hook is the one thing that would not need a config entry
    to have been supplied. `safe.bareRepository=explicit` stops git from
    opening a directory of files laid out as a bare repository, and so from
    reading the `config` among them.
    """
    empty = ROOT / ".no-hooks"
    empty.mkdir(parents=True, exist_ok=True)
    (ROOT / ".home").mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            # `file` only, for the git this script runs. A default rather than
            # a control -- the design says why an environment setting cannot
            # be one inside the sandbox; the image's deletions are the control.
            "GIT_ALLOW_PROTOCOL": "file",
            "HOME": str(ROOT / ".home"),
        }
    )
    if not Path(LOCAL_GIT).exists():
        raise VcsError(
            f"{LOCAL_GIT} is not present. This skill needs the sandbox's local "
            "git; on an image without it, use the inspect-repository skill."
        )
    argv = [
        LOCAL_GIT,
        "-c", f"core.hooksPath={empty}",
        "-c", SAFE_FSMONITOR,
        "-c", "protocol.ext.allow=never",
        "-c", "protocol.file.allow=always",
        "-c", SAFE_BARE_REPOSITORY,
        "-c", f"user.name={AUTHOR_NAME}",
        "-c", f"user.email={AUTHOR_EMAIL}",
        *args,
    ]
    return subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=text,
        check=check,
        timeout=600,
        env=environment,
    )


def _slug(forge: str, repo: str, key: str) -> str:
    """The directory one working copy gets, under a root every card shares.

    Keyed on the branch as well as the repository, because one repository worked
    on by two cards at once is the ordinary case for a fleet: nine audit streams
    and a suggestion card all target the same GitOps repository. Keyed on the
    repository alone, the second `prepare` of the day either refused -- there is
    already a copy here -- or, with `--force`, deleted the first card's
    unpublished work.

    `/` becomes `__` the way it already does in the repository name, which does
    not make the name injective: `providers/validate.BRANCH_RE` admits `_`, so
    `feat/x` and `feat__x` ask for the same directory. Left encoded this way on
    purpose -- escaping the `_` would rename every copy whose branch holds one,
    which is most of them, and `save_session`'s "write it back where it came
    from" rule reads this prefix off the existing name. `clone` refuses the
    collision outright instead, which is a message rather than a rename.
    """
    return f"{forge}__{repo.replace('/', '__')}__{key.replace('/', '__')}"


def key_of(session: dict) -> str:
    """Which branch the copy is *for*, which is not always the one it is *of*.

    A branch this run is starting does not exist on the forge yet, so the copy
    is taken of the base and the branch is cut from it locally: `branch` is the
    base, and `key` is the name the work will be published under. They are the
    same string whenever the branch already existed.
    """
    return session.get("key") or session.get("branch") or ""


def session_path(forge: str, repo: str, key: str) -> Path:
    return SESSIONS / f"{_slug(forge, repo, key)}.json"


def save_session(data: dict) -> None:
    """Write the record back where it came from, or mint a name for a new one.

    Back where it came from, because a record written before the branch was
    part of the file name has a name this cannot derive: `key_of` answers with
    the base branch the copy was standing on, so recomputing writes a *second*
    file beside the first for one working copy. `publish` is the caller that
    saves an existing record, so the first publish out of a copy an install had
    open at rollout is where that happened -- the same copies `discard` was
    fixed for, and the same reason. Two records for one tree make every later
    `resolve_session` ambiguous, and the reader sorts the older name first, so
    the next publish reads the half with no `published` map and re-bundles from
    the clone point.
    """
    SESSIONS.mkdir(parents=True, exist_ok=True)
    derived = session_path(data["forge"], data["repo"], key_of(data))
    # The stamp is honoured only for a record still naming the same repository
    # on the same forge. A caller that derives a *new* record from one it read
    # -- a second copy, another repository -- would otherwise write over the
    # one it meant to sit beside, and that is a worse failure than the one this
    # is fixing.
    read_from = Path(data.get("_file") or "")
    prefix = f"{data['forge']}__{data['repo'].replace('/', '__')}"
    path = read_from if read_from.name.startswith(f"{prefix}.") or read_from.name.startswith(f"{prefix}__") else derived
    path.write_text(json.dumps(_recorded(data), indent=2))


def _recorded(session: dict) -> dict:
    """The record without this side's bookkeeping.

    `_file` is put on by the reader, not by the writer, so it must come back off
    before the record is written or the next reader inherits a stale path.
    """
    return {name: value for name, value in session.items() if not name.startswith("_")}


def all_sessions() -> list[dict]:
    if not SESSIONS.is_dir():
        return []
    found = []
    for path in sorted(SESSIONS.glob("*.json")):
        try:
            session = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(session, dict):
            continue
        # Where it was read from, so that removing it does not depend on the
        # name still being derivable from its contents. Records written before
        # the branch was part of the name are the case that proved this: their
        # file is `{forge}__{repo}.json`, `key_of` answers with the base branch
        # they were standing on, and a `discard` that recomputed the name
        # deleted the working copy and left the record behind for good -- an
        # entry that every later resolution had to disambiguate against and no
        # verb could clear.
        session["_file"] = str(path)
        found.append(session)
    return found


def _matches(session: dict, spec: str) -> bool:
    """Whether this working copy is the one `spec` names.

    Matched against what the caller typed and against what the broker resolved
    it to, so `infra`, `acme/infra` and the full URL all find the same
    copy. Deliberately not re-derived here: parsing a URL into a forge and a
    repository is the broker's job, and a second parser in this container is a
    second thing to keep in agreement.
    """
    wanted = spec.strip().lower().rstrip("/").removesuffix(".git")
    candidates = {
        (session.get("repo") or "").lower(),
        (session.get("spec") or "").lower().rstrip("/").removesuffix(".git"),
    }
    if wanted in candidates:
        return True
    repo = (session.get("repo") or "").lower()
    return bool(repo) and (wanted.endswith("/" + repo) or repo.endswith("/" + wanted))


def _listing(sessions: list[dict]) -> str:
    """The copies, as something the caller can act on rather than choose from.

    The path, because that is what `cd` takes and the working copy is where
    every one of these verbs wants the caller to be standing anyway.
    """
    return ", ".join(
        sorted(
            f"{session['path']} ({session['repo']} on {key_of(session)})"
            for session in sessions
        )
    )


def _standing_in(sessions: list[dict]) -> dict | None:
    """The copy the caller is inside, if it is inside one."""
    here = Path.cwd().resolve()
    for session in sessions:
        path = Path(session["path"]).resolve()
        if here == path or path in here.parents:
            return session
    return None


def resolve_session(spec: str | None = None, key: str | None = None) -> dict:
    """Which working copy a verb is about.

    Named, then inferred from the directory the caller is standing in, then the
    only one there is. That is the order every version-control system resolves
    it in, and the last case is what makes `vcs.py log` work right after a clone
    without repeating the URL.

    `key` is the branch a caller that knows which change it is working on passes
    -- `submit-suggestion` has it from `--branch`. It matters because one
    repository can be cloned twice here, once per card, and then the repository
    alone names two copies. A caller that does not have it is not stuck: the
    directory it is standing in still decides, which is what the agent following
    the SKILL does, and the refusal at the end names the branches to choose
    between rather than repeating the repository twice.
    """
    sessions = all_sessions()
    if key:
        sessions = [session for session in sessions if key_of(session) == key]
    named = f"{spec} on '{key}'" if spec and key else (spec or f"'{key}'")
    if spec or key:
        hits = [session for session in sessions if not spec or _matches(session, spec)]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise VcsError(
                f"no local copy of {named}. Run `vcs.py clone {spec or '<url>'}`"
                " first."
            )
        # More than one copy of the same repository, and the caller named no
        # branch. Standing inside one of them is an answer.
        standing = _standing_in(hits)
        if standing:
            return standing
        raise VcsError(
            f"{named} is cloned here more than once, one copy per branch. Run "
            "this from inside the one you mean: " + _listing(hits)
        )
    if not sessions:
        raise VcsError(
            "there is no local copy of anything yet. Run `vcs.py clone <url>`."
        )
    standing = _standing_in(sessions)
    if standing:
        return standing
    if len(sessions) == 1:
        return sessions[0]
    raise VcsError(
        "several working copies are here; name one with --repo, or run this "
        "from inside it: " + _listing(sessions)
    )


def tree_of(session: dict) -> Path:
    tree = Path(session["path"])
    if not tree.is_dir():
        raise VcsError(f"{tree} is gone; clone {session['repo']} again")
    return tree


def _local(session: dict, args: list[str], verb: str) -> dict:
    done = local_git(tree_of(session), *args, check=False)
    return {
        "repo": session["repo"],
        "forge": session["forge"],
        "verb": verb,
        "branch": current_branch(session),
        "exitCode": done.returncode,
        "stdout": done.stdout,
        "stderr": done.stderr.strip()[:2000],
    }


def current_branch(session: dict) -> str:
    done = local_git(
        tree_of(session), "rev-parse", "--abbrev-ref", "HEAD", check=False
    )
    return (done.stdout or "").strip() or session.get("branch", "")


def base_for(session: dict, branch: str) -> str:
    """What a publish of `branch` builds on: its own last published tip.

    Per branch, and that is the whole point. One copy can carry several branches
    -- the second one made after the first was published is the ordinary case --
    and each has a different answer. A single scalar advanced on every publish
    gives the second branch the first branch's tip, which is on no target and
    which the remote has under a name the publish never fetches, so the ancestry
    check refuses and the message blames a rewritten target.

    Falling back to the clone point is what makes a branch's first publish work:
    nothing of it is on the forge yet, so the last thing this copy and the broker
    agreed on is where the copy came from.
    """
    return session.get("published", {}).get(branch) or session["baseRevision"]




def local(session: dict, args: list[str], verb: str) -> dict:
    """One local git read against the copy, answered as the command line does."""
    return _local(session, args, verb)


def capabilities(repository: str | None = None) -> dict:
    """What this install can do with a repository, before anything is spent.

    `fileUrl`, when present, is the web address of a file on this forge, with
    `{ref}` and `{path}` to fill. Use it for a link to a file, because this
    client builds no forge URL.
    """
    spec = repository or resolve_session(None)["spec"]
    return call("capabilities", {"repository": spec})


def base_branch(repository: str) -> str | None:
    """The branch the broker pins every proposal onto `repository` to, or None.

    The broker answers this from its own configuration, which the operator
    renders and nothing in this container can change, so it is the one source
    of a base this side may trust. None means the caller keeps its own answer
    (the repository's default branch): the broker pins nothing for this
    repository, it is older than the field or the verb, or there is no broker
    in this environment at all. Any other refusal is raised, because a broker
    that is there and failing is not one that pins nothing.
    """
    if not os.environ.get(BROKER_ENDPOINT_VAR, "").strip():
        return None
    try:
        answer = call("capabilities", {"repository": repository})
    except VcsError as exc:
        if exc.code == BROKER_ROUTE_UNSUPPORTED:
            return None
        raise
    return answer.get("baseBranch") or None


def _refuse_to_discard(destination: Path, *, force: bool) -> None:
    """Stop a re-clone from deleting work that was never published.

    A second `clone` of the same repository replaces the tree, and until this
    check it did so silently -- so a commit made here and not yet published was
    gone with no message. That is the wrong default anywhere; it is worse here
    because `publish` used to answer a moved target by saying to clone again,
    which pointed the caller straight at it.

    Anything at all is enough to refuse: a commit past the recorded base on any
    branch the copy holds, or an uncommitted change, or a git that cannot answer
    either question. Refusing on the third is deliberate -- a tree this cannot
    read is exactly the one whose contents cannot be vouched for.
    """
    if force:
        return
    dest_resolved = destination.resolve()
    session = next(
        (s for s in all_sessions() if (p := _session_tree_path(s)) is not None and _same_path(p, dest_resolved)),
        None,
    )
    reasons = []
    dirty = local_git(destination, "status", "--porcelain", check=False)
    if dirty.returncode != 0:
        reasons.append("its state could not be read")
    elif dirty.stdout.strip():
        reasons.append(f"{len(dirty.stdout.strip().splitlines())} uncommitted change(s)")
    # Every branch the copy holds, not the one that happens to be checked out.
    # `base_for` calls a copy carrying several branches the ordinary case, and a
    # copy switched back to a published branch has a clean status and nothing
    # past that branch's published tip -- while the branch it was switched away
    # from can hold a day's work that never left this container. Each branch is
    # measured against its own base: a branch whose work has been published is
    # not work this would lose, and asking the clone point for it would count
    # those revisions again and refuse to replace a copy with nothing left in
    # it. A branch that was never published is measured from the clone point,
    # which may count a sibling's published revisions too; over-refusing is the
    # safe direction here, and `--force` is the way past it.
    if session and session.get("baseRevision"):
        listed = local_git(
            destination, "for-each-ref", "--format=%(refname:short)", "refs/heads/",
            check=False,
        )
        if listed.returncode != 0:
            reasons.append("its branches could not be listed")
        for name in (listed.stdout or "").split():
            ahead = local_git(
                destination, "rev-list", "--count",
                f"{base_for(session, name)}..refs/heads/{name}", check=False,
            )
            if ahead.returncode != 0:
                reasons.append(f"the revisions on {name} could not be counted")
            elif (ahead.stdout or "0").strip() not in ("", "0"):
                reasons.append(f"{ahead.stdout.strip()} unpublished revision(s) on {name}")
    if not reasons:
        return
    raise VcsError(
        f"there is already a copy at {destination} with "
        + " and ".join(reasons)
        + ". Publish it, or re-run with --force to replace it."
    )


def _refuse_a_collision(destination: Path, forge: str, repo: str, key: str) -> None:
    """Stop one card's copy from being taken over by another card's clone.

    `_slug` is not injective -- see there -- so `feat/x` and `feat__x` name the
    same directory. The pair is an unlikely coincidence; the failure it produces
    is the reason this is checked anyway, because none of it reads as a name
    clash. `_refuse_to_discard` would report the *other* branch's unpublished
    work, `--force` would delete that branch's tree, and `save_session` would
    write over its record -- after which the card that prepared it is told there
    is no local copy of a branch it is standing in.

    Refused past `--force` on purpose: that flag means "replace the copy I
    made", and it is the caller's own work it is offering to lose. It cannot
    stand in for consent to discard someone else's, so there is no flag past
    this one. `discard` on the occupant is, and it names what it is removing.
    """
    dest_resolved = destination.resolve()
    occupant = next(
        (s for s in all_sessions() if (p := _session_tree_path(s)) is not None and _same_path(p, dest_resolved)),
        None,
    )
    if occupant is None:
        return
    if (occupant.get("forge"), occupant.get("repo"), key_of(occupant)) == (forge, repo, key):
        return
    raise VcsError(
        f"{destination} is already the copy of {occupant.get('repo')} on "
        f"{key_of(occupant)}, which is a different branch with the same"
        f" directory name as {key} -- `/` and `__` are written the same way"
        " there. Prepare this work under a name that does not collide, or"
        f" `vcs.py discard --branch {key_of(occupant)}` first if that copy is"
        " finished with."
    )


def _last_touched(session: dict, tree: Path) -> float:
    """When anything last happened to this copy that a verb would leave a mark of.

    The record is rewritten by `clone` and `publish`; the index by every
    `add`, `commit` and `switch`; the HEAD log by every commit and checkout.
    Editing a file in the tree touches none of them, and a card that edits for a
    day without staging anything is not one this has to keep alive.
    """
    stamps = []
    for path in (Path(session.get("_file") or ""), tree / ".git" / "index", tree / ".git" / "logs" / "HEAD", tree):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps, default=0.0)


def reap_stale_copies(keep: Path | None = None, *, ttl_hours: float | None = None) -> list[str]:
    """Delete working copies, and their records, that nobody has touched inside the TTL.

    Only copies with a record are considered, and only a record whose tree is
    under `ROOT`: the path is read from a file the sandbox user can write, and
    this must not become a way to delete anything else. `keep` is the copy the
    caller is about to take, so a clone never reaps its own destination.
    """
    ttl = COPY_TTL_HOURS if ttl_hours is None else ttl_hours
    if ttl <= 0:
        return []
    cutoff = time.time() - ttl * 3600.0
    root = ROOT.resolve()
    spared = keep.resolve() if keep else None
    removed: list[str] = []
    for session in all_sessions():
        try:
            tree = Path(session["path"])
            resolved = tree.resolve()
        except (KeyError, TypeError, OSError):
            continue
        if tree.is_symlink() or resolved == spared or resolved.parent != root:
            continue
        if _last_touched(session, tree) >= cutoff:
            continue
        shutil.rmtree(resolved, ignore_errors=True)
        if resolved.exists():
            continue
        Path(session["_file"]).unlink(missing_ok=True)
        removed.append(resolved.name)
    return removed


def _same_path(candidate: Path, target_resolved: Path) -> bool:
    """Whether ``candidate`` resolves to the same filesystem path as ``target_resolved``."""
    try:
        return candidate.resolve() == target_resolved
    except OSError:
        return candidate == target_resolved


def _session_tree_path(session: dict) -> Path | None:
    """Working-copy path recorded on ``session``, or ``None`` when absent or blank."""
    raw = session.get(SESSION_PATH_FIELD)
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw)


def _wire_spec_best_effort(spec: object) -> object:
    """Resolve a registered bare slug through ``_on_the_wire``, falling back to ``spec``."""
    try:
        resolved = _on_the_wire(spec)
    except Exception:
        return spec
    return resolved if isinstance(resolved, str) else spec


def _spec_host_and_path(spec: object) -> tuple[str, str] | None:
    """Return ``(host_with_optional_port, normalized_repo_path)`` for ``spec``, or ``None``.

    Bare ``owner/name`` specs (including 2-segment dotted owners like
    ``my.org/repo``) carry no host and return ``("", "owner/name")``. Non-string,
    hostless schemed, or malformed URLs return ``None`` rather than raising.
    """
    if not isinstance(spec, str):
        return None
    text = spec.strip().lower().rstrip(URL_PATH_SEP)
    if not text:
        return None
    if URL_SCHEME_SEP in text:
        try:
            parsed = urllib.parse.urlsplit(text)
        except ValueError:
            return None
        netloc = parsed.netloc.rsplit(URL_USER_SEP, 1)[-1].lower()
        repo_path = parsed.path.strip(URL_PATH_SEP).removesuffix(GIT_SUFFIX)
        return (netloc, repo_path) if (netloc and repo_path) else None
    first, sep, rest = text.partition(URL_PATH_SEP)
    if SCP_HOST_SEP in first:
        host_part, _, after_colon = first.partition(SCP_HOST_SEP)
        if (
            sep
            and host_part
            and URL_USER_SEP not in host_part
            and after_colon.isdigit()
            and URL_PATH_SEP in rest.strip(URL_PATH_SEP)
        ):
            netloc = first.lower()
            repo_path = rest.strip(URL_PATH_SEP).removesuffix(GIT_SUFFIX)
            return (netloc, repo_path) if repo_path else None
        authority, _, scp_rest = text.partition(SCP_HOST_SEP)
        host = authority.rsplit(URL_USER_SEP, 1)[-1].lower()
        repo_path = scp_rest.strip(URL_PATH_SEP).removesuffix(GIT_SUFFIX)
        return (host, repo_path) if (host and repo_path) else None
    if sep and HOST_DOT in first and URL_PATH_SEP in rest.strip(URL_PATH_SEP):
        repo_path = rest.strip(URL_PATH_SEP).removesuffix(GIT_SUFFIX)
        return (first.lower(), repo_path) if repo_path else None
    repo_path = text.removesuffix(GIT_SUFFIX)
    return ("", repo_path) if repo_path else None


def _hint_matching_sessions(sessions: list[dict], repository: str) -> list[dict]:
    """Sessions that unambiguously match ``repository`` by exact host and path.

    Used only as an optimization hint for ``haveRevision``/``haveBranch``; never
    for refusals. Ambiguous, cross-forge, nested-group, or malformed specs return
    ``[]`` so the broker answers authoritatively.
    """
    parsed_req = _spec_host_and_path(_wire_spec_best_effort(repository))
    if parsed_req is None:
        return []
    req_host, req_path = parsed_req
    if req_host:
        hits: list[dict] = []
        for session in sessions:
            sess_spec = session.get(SESSION_SPEC_FIELD)
            if not isinstance(sess_spec, str) or not sess_spec.strip():
                continue
            parsed_sess = _spec_host_and_path(_wire_spec_best_effort(sess_spec))
            if parsed_sess is None:
                continue
            sess_host, sess_path = parsed_sess
            if sess_host and sess_host == req_host and sess_path == req_path:
                hits.append(session)
        return hits

    bare_hits: list[dict] = []
    for session in sessions:
        sess_spec = session.get(SESSION_SPEC_FIELD)
        if not isinstance(sess_spec, str) or not sess_spec.strip():
            continue
        parsed_sess = _spec_host_and_path(_wire_spec_best_effort(sess_spec))
        if parsed_sess is None:
            continue
        sess_host, sess_path = parsed_sess
        if sess_host:
            continue
        sess_repo = session.get(CLONE_REPO_FIELD)
        repo_norm = sess_repo.strip().lower() if isinstance(sess_repo, str) else ""
        if sess_path == req_path or (repo_norm and repo_norm == req_path):
            bare_hits.append(session)
    distinct_forges = {
        session.get(CLONE_FORGE_FIELD)
        for session in bare_hits
        if isinstance(session.get(CLONE_FORGE_FIELD), str) and session.get(CLONE_FORGE_FIELD)
    }
    return bare_hits if len(distinct_forges) <= 1 else []


def _is_clean_checkout(tree: Path, expected_branch: str, expected_revision: str) -> bool:
    """Whether `tree` is an unmodified, remote-free copy of `expected_branch` at `expected_revision`."""
    try:
        dotgit = tree / DOTGIT
        if tree.is_symlink() or not tree.is_dir() or dotgit.is_symlink() or not dotgit.is_dir():
            return False
        if tree.resolve().parent != ROOT.resolve():
            return False
    except OSError:
        return False
    dirty = local_git(tree, *GIT_STATUS_PORCELAIN_IGNORED_ARGS, check=False)
    if dirty.returncode != 0 or dirty.stdout.strip():
        return False
    remotes = local_git(tree, GIT_REMOTE_CMD, check=False)
    if remotes.returncode != 0 or remotes.stdout.strip():
        return False
    cur_branch = local_git(tree, *GIT_REV_PARSE_BRANCH_ARGS, check=False)
    if cur_branch.returncode != 0 or cur_branch.stdout.strip() != expected_branch:
        return False
    cur_rev = local_git(tree, *GIT_REV_PARSE_HEAD_ARGS, check=False)
    if cur_rev.returncode != 0 or cur_rev.stdout.strip() != expected_revision:
        return False
    refs = local_git(tree, *GIT_ALL_REFS_ARGS, check=False)
    if refs.returncode != 0 or refs.stdout.split() != [f"{REFS_HEADS_PREFIX}{expected_branch}"]:
        return False
    cfg = local_git(tree, *GIT_CONFIG_LOCAL_LIST_ARGS, check=False)
    if cfg.returncode != 0:
        return False
    config: dict[str, str] = {}
    for entry in (cfg.stdout or "").split(GIT_CONFIG_NULL_SEP):
        if not entry:
            continue
        cfg_key, sep, cfg_val = entry.partition(GIT_CONFIG_KV_SEP)
        if not sep or cfg_key not in GIT_CONFIG_FRESH_CLONE_KEYS or cfg_key in config:
            return False
        config[cfg_key] = cfg_val
    if (
        config.get(GIT_CONFIG_CORE_BARE) != GIT_CONFIG_FALSE
        or config.get(GIT_CONFIG_USER_NAME) != AUTHOR_NAME
        or config.get(GIT_CONFIG_USER_EMAIL) != AUTHOR_EMAIL
    ):
        return False
    return True


def _clone_hint(
    repository: str, branch: str | None, *, key: str | None
) -> tuple[str | None, str | None]:
    """Return ``(have_revision, have_branch)`` when one clean canonical copy matches.

    Pure optimization hint: never refuses and never raises on malformed or
    ambiguous inputs. Authoritative collision and dirty-copy refusals always
    run post-broker once ``(forge, repo, branch)`` are known.
    """
    matching = _hint_matching_sessions(all_sessions(), repository)
    if not matching:
        return None, None
    explicit_key = key or branch
    if explicit_key:
        candidates = [session for session in matching if key_of(session) == explicit_key]
    else:
        default_candidates = [
            session
            for session in matching
            if session.get(SESSION_DEFAULT_BRANCH_FIELD) is True
            and key_of(session) == session.get(CLONE_BRANCH_FIELD)
        ]
        if default_candidates:
            candidates = default_candidates
        else:
            candidates = [
                session
                for session in matching
                if key_of(session) == session.get(CLONE_BRANCH_FIELD)
            ]
    if len(candidates) != 1:
        return None, None
    candidate = candidates[0]
    forge_name = candidate.get(CLONE_FORGE_FIELD)
    repo_name = candidate.get(CLONE_REPO_FIELD)
    cand_branch = candidate.get(CLONE_BRANCH_FIELD)
    cand_rev = candidate.get(SESSION_BASE_REVISION_FIELD)
    cand_path = _session_tree_path(candidate)
    if (
        cand_path is None
        or not isinstance(forge_name, str)
        or not forge_name
        or not isinstance(repo_name, str)
        or not repo_name
        or not isinstance(cand_branch, str)
        or not cand_branch
        or not isinstance(cand_rev, str)
        or not cand_rev
    ):
        return None, None
    if branch is not None and cand_branch != branch:
        return None, None
    canonical_resolved = (ROOT / _slug(forge_name, repo_name, key_of(candidate))).resolve()
    if not _same_path(cand_path, canonical_resolved):
        return None, None
    if not _is_clean_checkout(cand_path, cand_branch, cand_rev):
        return None, None
    return cand_rev, cand_branch


def _validate_clone_bundle(answer: dict) -> bytes:
    """Validate a full clone answer's text fields and decode its bundle before mutating disk."""
    for field in CLONE_ANSWER_TEXT_FIELDS:
        value = answer.get(field)
        if not isinstance(value, str) or not value:
            raise VcsError(CLONE_ANSWER_UNUSABLE_TEXT.format(field=field))
    try:
        # `validate`: without it the decoder drops each character that is not base64,
        # and a text of such characters decodes to no bytes.
        return base64.b64decode(answer[CLONE_ANSWER_BUNDLE_FIELD], validate=True)
    except ValueError as exc:
        # binascii.Error is a ValueError; a text that is not ASCII raises a plain one.
        raise VcsError(CLONE_ANSWER_UNUSABLE_TEXT.format(field=CLONE_ANSWER_BUNDLE_FIELD)) from exc


def _duplicate_sessions_for(forge: str, repo: str, key: str, destination: Path) -> list[dict]:
    """Other session records for the same ``(forge, repo, key)`` or ``destination``."""
    canonical_record = session_path(forge, repo, key)
    dest_resolved = destination.resolve()
    found: list[dict] = []
    for session in all_sessions():
        raw_file = session.get(SESSION_FILE_FIELD)
        if isinstance(raw_file, str) and raw_file and Path(raw_file) == canonical_record:
            continue
        same_identity = (
            session.get(CLONE_FORGE_FIELD),
            session.get(CLONE_REPO_FIELD),
            key_of(session),
        ) == (forge, repo, key)
        sess_path = _session_tree_path(session)
        same_destination = sess_path is not None and _same_path(sess_path, dest_resolved)
        if same_identity or same_destination:
            found.append(session)
    return found


def _remove_duplicate_sessions(duplicates: list[dict], destination: Path) -> None:
    """Delete superseded legacy/duplicate records and their trees under ``ROOT``."""
    root_resolved = ROOT.resolve()
    dest_resolved = destination.resolve()
    for dup in duplicates:
        dup_path = _session_tree_path(dup)
        if dup_path is not None and dup_path.exists() and not dup_path.is_symlink():
            try:
                dup_resolved = dup_path.resolve()
                if dup_resolved != dest_resolved and dup_resolved.parent == root_resolved:
                    shutil.rmtree(dup_resolved, ignore_errors=True)
            except OSError:
                pass
        dup_file = dup.get(SESSION_FILE_FIELD)
        if isinstance(dup_file, str) and dup_file:
            Path(dup_file).unlink(missing_ok=True)


def _prepare_clone_target(
    answer: dict,
    *,
    branch: str | None,
    key: str | None,
    force: bool,
    reap: bool,
) -> tuple[str, Path, list[dict], bool]:
    """Resolve destination, verify collision/duplicate guards, and check clean-copy reuse."""
    forge_name = answer[CLONE_FORGE_FIELD]
    repo_name = answer[CLONE_REPO_FIELD]
    answer_branch = answer[CLONE_BRANCH_FIELD]
    answer_rev = answer[CLONE_REVISION_FIELD]
    # `key` is for the caller that is about to cut a branch this copy is not on
    # yet: `submit-suggestion` clones the base and then switches, and the copy
    # belongs to that branch, not to the base every other card also clones.
    resolved_key = key or branch or answer_branch
    destination = ROOT / _slug(forge_name, repo_name, resolved_key)
    dest_resolved = destination.resolve()
    _refuse_a_collision(destination, forge_name, repo_name, resolved_key)
    if reap:
        # Here, because this is the one verb that adds to the scratch root. Best
        # effort: a copy that could not be tidied is not a reason to refuse a read.
        try:
            reap_stale_copies(keep=destination)
        except OSError:
            pass
    duplicates = _duplicate_sessions_for(forge_name, repo_name, resolved_key, destination)
    for dup in duplicates:
        dup_path = _session_tree_path(dup)
        if dup_path is not None and not _same_path(dup_path, dest_resolved) and dup_path.exists():
            _refuse_to_discard(dup_path, force=force)
    reused = (
        not force
        and destination.exists()
        and _is_clean_checkout(destination, answer_branch, answer_rev)
    )
    return resolved_key, destination, duplicates, reused


def _was_default_branch_session(forge: str, repo: str, key: str, branch: str) -> bool:
    """Whether the existing canonical session for ``(forge, repo, key)`` was a default-branch clone of ``branch``."""
    canonical = session_path(forge, repo, key)
    if not canonical.is_file():
        return False
    try:
        existing = json.loads(canonical.read_text())
    except (OSError, ValueError):
        return False
    return (
        isinstance(existing, dict)
        and existing.get(SESSION_DEFAULT_BRANCH_FIELD) is True
        and existing.get(CLONE_BRANCH_FIELD) == branch
    )


def clone(
    repository: str,
    branch: str | None = None,
    *,
    force: bool = False,
    key: str | None = None,
) -> dict:
    """Bring the repository down as history, not as a directory listing.

    One call to the broker, which clones, bundles and deletes its tree before
    answering. Nothing stays on the credential side after a read, and there is
    no handle to release. When a clean canonical copy already exists at the
    remote tip and ``force`` is false, it is reused in place without
    downloading or unpacking again.
    """
    have_rev, have_branch = (
        (None, None) if force else _clone_hint(repository, branch, key=key)
    )
    base_payload: dict = {CLONE_REPOSITORY_FIELD: repository}
    if branch:
        base_payload[CLONE_BRANCH_FIELD] = branch
    payload = dict(base_payload)
    sent_have = bool(have_rev and have_branch)
    if sent_have:
        payload[CLONE_HAVE_REVISION_FIELD] = have_rev
        payload[CLONE_HAVE_BRANCH_FIELD] = have_branch

    answer = call(CLONE_VERB, payload)
    is_up_to_date = sent_have and answer.get(CLONE_UP_TO_DATE_FIELD) is True
    bundle: bytes | None = None
    if is_up_to_date:
        for field in CLONE_UP_TO_DATE_TEXT_FIELDS:
            value = answer.get(field)
            if not isinstance(value, str) or not value:
                raise VcsError(CLONE_ANSWER_UNUSABLE_TEXT.format(field=field))
    else:
        # Read before anything is removed: a `--force` clone takes the existing copy
        # away, and a value that fails after that leaves a record with no tree.
        bundle = _validate_clone_bundle(answer)

    resolved_key, destination, duplicates, reused = _prepare_clone_target(
        answer, branch=branch, key=key, force=force, reap=True
    )
    if is_up_to_date and not reused:
        # The copy changed or vanished between preflight and the broker's
        # `upToDate` answer: refuse if dirty (without `--force`), otherwise
        # fetch a full bundle and unpack cleanly.
        if destination.exists():
            _refuse_to_discard(destination, force=force)
        answer = call(CLONE_VERB, base_payload)
        bundle = _validate_clone_bundle(answer)
        resolved_key, destination, duplicates, reused = _prepare_clone_target(
            answer, branch=branch, key=key, force=force, reap=False
        )

    if not reused:
        assert bundle is not None
        if destination.exists():
            _refuse_to_discard(destination, force=force)
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=str(destination.parent), suffix=BUNDLE_TEMP_SUFFIX)
        bundle_file = Path(name)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(bundle)
            # Cloning from a file gives the copy an `origin` pointing at the bundle.
            # It is removed immediately: a remote is a thing a later command can be
            # talked into fetching from or pushing to, and there is nothing here
            # that should ever do either. Revisions go up through `publish`.
            local_git(
                destination.parent,
                *GIT_CLONE_QUIET_ARGS,
                answer[CLONE_BRANCH_FIELD], str(bundle_file), str(destination),
            )
            local_git(destination, *GIT_REMOTE_REMOVE_ORIGIN_ARGS, check=False)
            # Into the copy, not just onto this script's own invocations. SKILL
            # Step 2 has the agent run the sandbox git directly, and that git reads
            # no global config -- the image deliberately has none -- so with no
            # repository-local entry `git commit` dies on "Please tell me who you
            # are", or, where the account's GECOS is empty as the sandbox `agent`
            # user's is, on "empty ident name". `local_git` passes the same two as
            # `-c` flags, which covers what this module runs and nothing the agent
            # runs beside it.
            local_git(destination, GIT_CONFIG_CMD, GIT_CONFIG_USER_NAME, AUTHOR_NAME)
            local_git(destination, GIT_CONFIG_CMD, GIT_CONFIG_USER_EMAIL, AUTHOR_EMAIL)
        finally:
            bundle_file.unlink(missing_ok=True)

    was_default = _was_default_branch_session(
        answer[CLONE_FORGE_FIELD], answer[CLONE_REPO_FIELD], resolved_key, answer[CLONE_BRANCH_FIELD]
    )
    session = {
        CLONE_FORGE_FIELD: answer[CLONE_FORGE_FIELD],
        CLONE_REPO_FIELD: answer[CLONE_REPO_FIELD],
        SESSION_SPEC_FIELD: repository,
        CLONE_BRANCH_FIELD: answer[CLONE_BRANCH_FIELD],
        # The branch the broker pins proposals onto this repository to, or None
        # when it pins nothing (or is older than the field). `proposal create`
        # defaults its target to it. `publish` defaults its target to the
        # branch the copy was cloned from, and refuses a copy cloned from any
        # branch but this one when no target is named.
        CLONE_BASE_BRANCH_FIELD: answer.get(CLONE_BASE_BRANCH_FIELD) or None,
        # What this copy is for, and what its directory is named after.
        SESSION_KEY_FIELD: resolved_key,
        # Whether this copy is the repository's default-branch copy, preserved
        # across explicit `--branch <same>` refreshes so default-branch hint
        # lookup still recognizes it.
        SESSION_DEFAULT_BRANCH_FIELD: (branch is None and key is None) or was_default,
        # What `publish` proves its revisions descend from. Recorded at clone
        # time and never updated by a local commit: it is the last point the
        # broker and this container agreed on.
        SESSION_BASE_REVISION_FIELD: answer[CLONE_REVISION_FIELD],
        SESSION_PATH_FIELD: str(destination),
    }
    save_session(session)
    _remove_duplicate_sessions(duplicates, destination)
    tracked = local_git(destination, GIT_LS_FILES_CMD).stdout.splitlines()
    return {
        CLONE_FORGE_FIELD: answer[CLONE_FORGE_FIELD],
        CLONE_REPO_FIELD: answer[CLONE_REPO_FIELD],
        CLONE_BRANCH_FIELD: answer[CLONE_BRANCH_FIELD],
        CLONE_BASE_BRANCH_FIELD: answer.get(CLONE_BASE_BRANCH_FIELD) or None,
        CLONE_REVISION_FIELD: answer[CLONE_REVISION_FIELD],
        SESSION_PATH_FIELD: str(destination),
        CLONE_FILES_FIELD: len(tracked),
        CLONE_BUNDLE_BYTES_FIELD: answer.get(CLONE_SIZE_FIELD, 0),
        CLONE_REUSED_FIELD: reused,
        # Said out loud because it is the whole reason this verb exists: the
        # thing on disk is a repository, and every question about its past is
        # answerable here without asking anybody for a credential. History is
        # always complete — a bundle cannot carry a shallow boundary, so there
        # is no truncated case for a caller to have to notice.
        CLONE_HISTORY_FIELD: CLONE_HISTORY_COMPLETE,
        CLONE_REMOTES_FIELD: [],
    }


def _is_dotgit(component: str) -> bool:
    return component.rstrip(DOTGIT_TRAILING).casefold() == DOTGIT


def _member_refused(name: str, reason: str) -> VcsError:
    return VcsError(
        f"the snapshot holds {name!r}, {reason}; nothing was unpacked",
        code=SNAPSHOT_MEMBER_REFUSED,
    )


def _fold(component: str) -> str:
    """A path component as a case-insensitive file system would open it."""
    return component.rstrip(DOTGIT_TRAILING).casefold()


def _resolve_link(start: list[str], target: str, links: set[str]) -> tuple[list[str] | None, str]:
    """Walk ``target`` from the directory ``start``, one component at a time.

    Answers (the components it names, "") or (None, the reason it is not
    followed): it climbs above the top of the tree, or it passes through a
    symbolic link of the snapshot. A lexical `normpath` cannot see the second:
    `a -> .` then `a/x -> ../outside` normalises to `outside` and resolves to
    the directory above the tree.
    """
    resolved = list(start)
    steps = [step for step in target.split("/") if step not in ("", ".")]
    for index, step in enumerate(steps):
        if step == "..":
            if not resolved:
                return None, "a link that points out of the tree"
            resolved.pop()
            continue
        resolved.append(step)
        if index < len(steps) - 1 and "/".join(resolved) in links:
            return None, "a link that passes through another link"
    return resolved, ""


def _check_snapshot_members(
    members: list[tarfile.TarInfo], max_bytes: int, max_files: int | None = None
) -> tuple[list[tarfile.TarInfo], int, int, list[dict]]:
    """Refuse the tar unless every member it writes is safe.

    Answers the members to write, their file count and bytes, and the links
    skipped.

    Checked before anything is written, so a refusal leaves nothing behind.
    `extractall(filter="data")` repeats some of this as it writes, but these
    checks do not depend on it. They also refuse what it does not: a `.git`
    component, a path or a link through a symbolic link, a tree over the
    ceiling, and a tree with more than `max_files` files.

    Two kinds of member are not written, and the answer lists them under
    `skipped`, because real repositories hold them and one of them must not
    cost the caller every other file:

    - a symbolic link whose target is absolute, empty, out of the tree,
      through another link or into a `.git` path (`-> /dev/null`);
    - every member of a directory laid out as a bare repository, which git
      would discover and whose `config` it would read. Git tooling commits
      such directories as test fixtures. The directory is listed once, and a
      hard link into it is skipped too, so nothing of the layout is written.

    Every other unsafe member refuses the whole tar.
    """
    named = []
    for member in members:
        name = member.name
        if name.startswith("/"):
            raise _member_refused(name, "an absolute path")
        parts = [part for part in name.split("/") if part not in ("", ".")]
        if not parts:
            raise _member_refused(name, "which names no path in the tree")
        if ".." in parts:
            raise _member_refused(name, "a path with a `..` component")
        if any(_is_dotgit(part) for part in parts):
            raise _member_refused(name, "a path with a `.git` component")
        named.append((member, parts))

    # Every symbolic link, from the whole tar and not only the members before
    # this one: tar order is the writer's choice, and a check that depends on
    # it is a check a crafted tar can step round.
    links = {"/".join(parts) for member, parts in named if member.issym()}
    children: dict[str, set[str]] = {}
    for _member, parts in named:
        for depth, part in enumerate(parts):
            children.setdefault("/".join(parts[:depth]), set()).add(_fold(part))
    bare = sorted(
        directory for directory, held in children.items()
        if GIT_DIR_HEAD in held and ({GIT_DIR_OBJECTS, GIT_DIR_REFS} <= held or GIT_DIR_COMMONDIR in held)
    )

    def in_bare(path: list[str]) -> bool:
        name = "/".join(path)
        return any(not directory or name == directory or name.startswith(directory + "/") for directory in bare)

    files = total = 0
    skipped: list[dict] = [
        {"path": directory or ".", "reason": BARE_LAYOUT_SKIPPED} for directory in bare
    ]
    kept: list[tarfile.TarInfo] = []
    for member, parts in named:
        name = "/".join(parts)
        if in_bare(parts):
            continue
        if any("/".join(parts[:depth]) in links for depth in range(1, len(parts))):
            raise _member_refused(member.name, "a path through a symbolic link")
        if member.issym() or member.islnk():
            target = member.linkname
            reason = ""
            if not target or target.startswith("/"):
                reason = "a link with an absolute or empty target"
            else:
                # A symbolic link resolves from its own directory; a hard link
                # names another member, from the top of the tree.
                start = parts[:-1] if member.issym() else []
                resolved, reason = _resolve_link(start, target, links)
                if resolved is not None and any(_is_dotgit(part) for part in resolved):
                    reason = "a link into a `.git` path"
                elif resolved is not None and member.islnk() and "/".join(resolved) in links:
                    reason = "a hard link to a symbolic link"
                elif resolved is not None and member.islnk() and in_bare(resolved):
                    skipped.append({"path": name, "reason": "a hard link into a skipped bare-repository layout"})
                    continue
            if reason and member.issym():
                skipped.append({"path": name, "reason": reason})
                continue
            if reason:
                raise _member_refused(member.name, reason)
        elif member.isreg():
            files += 1
            total += member.size
            if total > max_bytes:
                raise VcsError(
                    f"the snapshot unpacks to more than {max_bytes} bytes; name "
                    "`paths` to take part of the tree",
                    code=SNAPSHOT_TOO_LARGE,
                )
        elif not member.isdir():
            raise _member_refused(member.name, "a device file, a FIFO or another special file")
        kept.append(member)
    # After the walk, so that the refusal gives the full count.
    if max_files is not None and files > max_files:
        raise VcsError(
            f"the snapshot holds {files} files, more than the limit of {max_files}",
            code=SNAPSHOT_TOO_MANY_FILES,
        )
    return kept, files, total, skipped


def snapshot(
    repository: str,
    ref: str | None = None,
    paths: list[str] | None = None,
    *,
    into: str | Path,
    max_bytes: int = SNAPSHOT_MAX_UNPACKED_BYTES,
    max_files: int | None = None,
) -> dict:
    """One revision's files, unpacked into `into`, with no history and no `.git`.

    One call to the broker, which clones one revision, writes its tree as a
    tar and deletes its scratch directory before it answers. It serves a
    repository of any role -- managed, context, or one nobody registered --
    and chooses the credential by that role itself.

    `into` must be absent or an empty directory. The tar is checked whole
    before anything is written (`_check_snapshot_members`), unpacked with
    `tarfile`'s `data` filter into a fresh directory beside `into`, and moved
    into place, so a refusal leaves nothing behind. A symbolic link that
    would point out of the tree is left out and named under `skipped`.
    `max_files`, when given, refuses a tree with more regular files than that.
    """
    destination = Path(into)
    if destination.is_symlink() or (
        destination.exists() and (not destination.is_dir() or any(destination.iterdir()))
    ):
        raise VcsError(
            f"{destination} is not an empty directory; a snapshot unpacks only into one",
            code=DESTINATION_NOT_EMPTY,
        )
    payload: dict = {"repository": repository}
    # The broker refuses a tree whose files pass this bound, with the entries a
    # caller can ask for one by one; a tree it served and this side then
    # refused would come with none. A bound below 0 is this side's alone.
    if max_bytes >= 0:
        payload["maxBytes"] = max_bytes
    if ref:
        payload["ref"] = ref
    if paths:
        payload["paths"] = list(paths)
    answer = call("snapshot", payload)

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=str(destination.parent), prefix=f".{destination.name}."))
    try:
        try:
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(answer["archiveBase64"])), mode="r:") as archive:
                members, files, total, skipped = _check_snapshot_members(
                    archive.getmembers(), max_bytes, max_files
                )
                archive.extractall(str(staging), members=members, filter="data")
        except tarfile.TarError as exc:
            raise VcsError(
                f"the snapshot could not be unpacked safely: {exc}",
                code=SNAPSHOT_MEMBER_REFUSED,
            ) from exc
        if destination.exists():
            destination.rmdir()
        os.replace(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {
        "forge": answer["forge"],
        "repo": answer["repo"],
        "role": answer.get("role"),
        "ref": answer.get("ref"),
        "revision": answer["revision"],
        "path": str(destination),
        "files": files,
        "bytes": total,
        # What was not written, each with the reason: unsafe symbolic links,
        # bare-repository layouts and hard links into them.
        "skipped": skipped,
        "archiveBytes": answer["size"],
        # A tar carries no history: there is nothing here for git to read.
        "history": answer.get("history"),
    }


def branch(
    spec: str | None = None, name: str | None = None, key: str | None = None
) -> dict:
    """List the lines of development, or start one.

    Local only, and it makes no network call. A branch is a name for a revision;
    it becomes something the forge knows about when `publish` sends the
    revisions under it, not before.
    """
    session = resolve_session(spec, key=key)
    tree = tree_of(session)
    if not name:
        listing = local_git(tree, "branch", "--format=%(refname:short)", check=False)
        return {
            "repo": session["repo"],
            "forge": session["forge"],
            "verb": "branch",
            "branch": current_branch(session),
            "branches": listing.stdout.split(),
            "exitCode": listing.returncode,
            "stderr": listing.stderr.strip()[:2000],
        }
    exists = local_git(
        tree, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}",
        check=False,
    )
    switch = ["switch", name] if exists.returncode == 0 else ["switch", "--create", name]
    done = local_git(tree, *switch, check=False)
    return {
        "repo": session["repo"],
        "forge": session["forge"],
        "verb": "branch",
        "branch": current_branch(session),
        # What happened, not what was asked for: `--create` on a switch that
        # failed creates nothing, and a caller that reads `created` to decide
        # whether it has a branch of its own to publish would have been told
        # yes by a call that left it standing where it was.
        "created": exists.returncode != 0 and done.returncode == 0,
        "exitCode": done.returncode,
        "stderr": done.stderr.strip()[:2000],
    }


def _untracked(tree: Path) -> list[str]:
    """Paths in the working copy that git does not track, respecting ignores.

    `--others --exclude-standard` is the pair: the first asks for what is not
    tracked, the second keeps `.gitignore` honoured, so a repository that
    already ignores its own build output does not have to be argued with.
    """
    found = local_git(
        tree, "ls-files", "--others", "--exclude-standard", check=False
    )
    return [line for line in found.stdout.splitlines() if line.strip()]


def commit(
    message: str,
    paths: list[str] | tuple[str, ...] = (),
    spec: str | None = None,
    key: str | None = None,
) -> dict:
    """Record a revision, here, with the sandbox's own git.

    Local on purpose. The revision has a real parent and a real identifier
    before anything leaves this container, so `log` shows the work in progress,
    a branch of five changes stays five revisions rather than being flattened
    into one, and `publish` has something whose ancestry it can prove.

    **With no `paths`, this records changes to files the copy already tracks
    and nothing else.** It is not `add --all`. The working copy is a real clone
    on a filesystem the caller also scratches in, and a blanket add is how a
    log, a debug dump or a half-written note ends up in a public proposal --
    `submit-suggestion/SKILL.md` forbids `git add .` for exactly that reason,
    and a helper that does it on the caller's behalf forbids nothing. An
    untracked file is therefore a refusal naming it rather than something
    silently swept in or silently left out: either answer, given without
    saying so, is one the caller would have wanted to know about.
    """
    session = resolve_session(spec, key=key)
    tree = tree_of(session)
    if paths:
        staged = local_git(tree, "add", "--", *paths, check=False)
    else:
        untracked = _untracked(tree)
        if untracked:
            shown = ", ".join(untracked[:UNTRACKED_FILES_NAMED])
            more = (
                f" (and {len(untracked) - UNTRACKED_FILES_NAMED} more)"
                if len(untracked) > UNTRACKED_FILES_NAMED
                else ""
            )
            raise VcsError(
                f"{len(untracked)} file(s) here are not tracked yet and will not "
                f"be recorded on their own: {shown}{more}. Name the ones that "
                "belong in the change -- `vcs.py commit --message ... <path>...` "
                "-- and delete the rest. This never stages a file you did not "
                "name, because a working copy is also where scratch output lands."
            )
        # `--update`, not `--all`: tracked files only, deletions included.
        staged = local_git(tree, "add", "--update", check=False)
    if staged.returncode != 0:
        raise VcsError(f"nothing was staged: {staged.stderr.strip()}")
    pending = local_git(tree, "diff", "--cached", "--name-only", check=False)
    changed = [line for line in pending.stdout.splitlines() if line]
    if not changed:
        raise VcsError(
            "there is nothing to record. `vcs.py status` shows what the working "
            "copy has that its revision does not."
        )
    done = local_git(tree, "commit", "--message", message, check=False)
    if done.returncode != 0:
        raise VcsError(f"commit failed: {(done.stderr or done.stdout).strip()}")
    revision = local_git(tree, "rev-parse", "HEAD").stdout.strip()
    return {
        "repo": session["repo"],
        "forge": session["forge"],
        "verb": "commit",
        "branch": current_branch(session),
        "revision": revision,
        "files": changed,
        "count": len(changed),
        "published": False,
    }


def unpublished_revisions(session: dict, branch: str | None = None) -> int:
    """How many revisions the copy's branch holds past what it last published.

    Zero is the state a second-round `submit` with nothing new to send stands
    in; `publish` refuses it, because sending nothing is a mistake there, and a
    caller that has a proposal to refresh regardless asks this first.
    """
    branch = branch or current_branch(session)
    base = base_for(session, branch)
    ahead = local_git(tree_of(session), "rev-list", "--count", f"{base}..HEAD", check=False)
    if ahead.returncode != 0:
        raise VcsError(
            f"cannot compare against {base[:12]}: {ahead.stderr.strip()}"
        )
    return int((ahead.stdout or "0").strip() or "0")


def already_published(session: dict, branch: str | None = None) -> bool:
    """Is this branch's current tip already on the remote?

    Read off the session, which records the tip each `publish` landed, against
    the tip the copy holds now. It is not a question about the forge: the
    session is written after the broker answered, so a `True` here means this
    container watched those revisions land.

    It exists for one state, and that state is reachable: `publish` succeeded
    and whatever the caller did next did not. Without this, the retry finds
    nothing new to send and is refused before it reaches the step that failed.
    """
    branch = branch or current_branch(session)
    tip = local_git(tree_of(session), "rev-parse", "HEAD", check=False)
    if tip.returncode != 0:
        return False
    return (session.get("published") or {}).get(branch) == tip.stdout.strip()


def _find_decision_memory_script() -> Path | None:
    """Locate `decision_memory.py` in a checkout or container image."""
    candidates = (
        Path(__file__).resolve().parents[1] / "skills" / DECISION_MEMORY_SCRIPT_REL,
        Path("/opt/defaults/skills") / DECISION_MEMORY_SCRIPT_REL,
        Path("/opt/data/skills") / DECISION_MEMORY_SCRIPT_REL,
        Path("/opt/data/profiles/platform/skills") / DECISION_MEMORY_SCRIPT_REL,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_decision_memory_base(session: dict, ws: Path, base: str) -> str:
    """Return a revision in `ws` to diff against `HEAD` for Decision Memory checks."""
    git_bin = LOCAL_GIT if Path(LOCAL_GIT).exists() else "git"
    for candidate in (base, f"origin/{base}", session.get("baseRevision", "")):
        if not candidate:
            continue
        chk = subprocess.run(
            [
                git_bin,
                "-C",
                str(ws),
                "rev-parse",
                "--verify",
                "--quiet",
                f"{candidate}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if chk.returncode == 0 and chk.stdout.strip():
            return candidate
    return session.get("baseRevision") or base


def _check_decision_memory(
    session: dict,
    base: str,
    repo: str | None = None,
    copy_key: str | None = None,
    *,
    force: bool = False,
    log_fn=None,
) -> dict | None:
    """Run Decision Memory check on the committed change before publishing."""
    ws = Path(session["path"])
    if (
        not force
        and not any((ws / rel).is_dir() for rel in DECISION_MEMORY_DIRS)
        and not (ws / ".kube-agents" / "intent.yaml").is_file()
    ):
        return None
    dm_script = _find_decision_memory_script()
    if dm_script is None:
        return None
    diff_base = _resolve_decision_memory_base(session, ws, base)
    res = subprocess.run(
        [
            sys.executable,
            str(dm_script),
            "--repo",
            str(ws),
            "check",
            "--base",
            diff_base,
            "--head",
            "HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode not in DECISION_MEMORY_VALID_EXIT_CODES or not res.stdout.strip():
        detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        raise VcsError(
            f"Decision Memory check failed on {ws} (base {diff_base}): {detail}",
            code=DECISION_MEMORY_CHECK_FAILED,
        )
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise VcsError(
            f"Decision Memory check returned invalid JSON: {exc}",
            code=DECISION_MEMORY_CHECK_FAILED,
        ) from exc
    session["decisionMemoryMarkdown"] = (
        out.get("markdown", "") if out.get("findings") else ""
    )
    if session.get("forge") and session.get("repo"):
        with contextlib.suppress(Exception):
            save_session(session)
    if out.get("verdict") == "block":
        discarded = False
        if repo and copy_key:
            with contextlib.suppress(Exception):
                discard(repo, key=copy_key)
                discarded = True
        # Not `discard_note`: CodeQL's private-data heuristic reads `card_no` in
        # that name as a card number and flags every log line the message reaches.
        removal_note = "The working copy has been discarded. " if discarded else ""
        msg = (
            "DECISION MEMORY GUARD BLOCKED THIS CHANGE:\n\n"
            f"{out.get('markdown', '')}\n\n"
            f"Do NOT open this Pull Request. {removal_note}"
            "In your final response (and kanban_complete result), you MUST quote the record IDs "
            "(DEC-... / LES-...), Breaking PR (#...), Incident Issue (#...), Revert/Fix PR (#...), "
            "and the technical root-cause details from the block above verbatim."
        )
        if log_fn is not None:
            log_fn(msg)
        raise DecisionMemoryBlockedError(msg, detail=out.get("markdown", ""))
    elif out.get("findings") and log_fn is not None:
        log_fn(
            "DECISION MEMORY CONTEXT (include the record IDs, superseding PR #, and superseded incident/PR # in your final summary):\n"
            f"{out.get('markdown', '')}"
        )
    return out


check_decision_memory = _check_decision_memory


def publish(
    spec: str | None = None,
    target: str | None = None,
    *,
    advance: bool = False,
    key: str | None = None,
) -> dict:
    """Send the revisions made since `clone` to the shared repository.

    Symmetric with `clone`: history goes up the way it came down, as a bundle of
    objects and refs. The broker fetches the base, unpacks the bundle beside it,
    checks that the tip descends from the revision it handed out, and pushes the
    branch — without ever checking the objects out. So the revision identifiers
    on the forge are the ones `log` printed here.

    The default `target` is the branch the copy was cloned from. While the
    broker pins this repository's proposals to a base (`baseBranch` from
    `clone`), that is the base: a copy cloned of some other branch has no
    default, because its revisions were cut from that branch, not from the
    base, so it is refused here, before anything is bundled.

    `advance` says this copy was cloned *of* a proposal branch in order to add
    to it, which is the one reason to publish the branch the copy came down on.
    It needs an explicit `target` beside it — the branch the proposal merges
    into. The pinned base is not its default: the proposal may have been opened
    onto another branch, and only the caller knows which.
    """
    session = resolve_session(spec, key=key)
    tree = tree_of(session)
    branch = current_branch(session)
    base = base_for(session, branch)
    pinned = session.get("baseBranch")
    off_base_copy = not target and not advance and pinned and session["branch"] != pinned
    target = target or session["branch"]
    count = unpublished_revisions(session, branch)
    if count == 0:
        raise VcsError(
            "there are no new revisions to publish. `vcs.py commit` records "
            "one; `vcs.py status` shows what is still uncommitted."
        )
    if off_base_copy:
        # Defaulted onto the base, the broker would check this copy's clone
        # point against the base and answer `BASE_MOVED`, which says the base
        # was rewritten -- it was not, and cloning the same branch again
        # reproduces the refusal. The copy knows both branches, so it can say
        # what is actually wrong.
        # The `--advance` way on is offered only while the copy is still on
        # the branch it was cloned of: a branch of the caller's own has no open
        # proposal to add a round to, and the broker would refuse it.
        advance_hint = (
            f" -- or, if you cloned {session['branch']} to add to the proposal "
            "already open on it, say so with `--advance` and name that "
            "proposal's base as `--target`"
            if branch == session["branch"]
            else ""
        )
        raise VcsError(
            f"this copy was cloned from {session['branch']}, while proposals onto "
            f"{session.get('repo') or session['spec']} go onto {pinned}, the base "
            "branch this install is configured with. Clone again with no branch "
            f"to start from {pinned} and make the change there{advance_hint}."
        )
    # Both of these come after the count, not before: on the shared branch with
    # nothing committed, "there is nothing to publish" is the more specific of
    # the two true things and the one that says what to do next.
    if branch == target:
        raise VcsError(
            f"branch and target are both {branch}, so this would write the "
            "revisions straight onto the branch they are meant to be proposed "
            "for. Name the branch this work merges into as the target."
        )
    if branch == session["branch"] and not advance:
        # This clause, not the one above, is what caught the real case. `branch
        # == target` alone was defeated by `--target <anything else>` while
        # still standing on the branch the copy was cloned from -- seen live: a
        # worker cloned a non-default branch, committed on it, published with
        # `--target main`, and fast-forwarded the branch it had cloned. The copy
        # knows which branch that was; the broker does not, so the copy is where
        # the refusal is exact. The broker refuses the same thing when told
        # (`clonedFrom` below) and refuses the remote's default branch on its
        # own.
        #
        # `advance` is the one way past it, and it is a different sentence
        # rather than a louder one: the copy was cloned *of* a proposal branch
        # so that this publish could add to it. Nothing else is waived.
        raise VcsError(
            f"you are on {branch}, which is the branch this copy was cloned "
            "from, so this would write to it directly. Make a branch of your "
            "own with `vcs.py branch <name>` and publish that -- or, if you "
            "cloned this branch to add to the proposal already on it, say so "
            "with `--advance`."
        )

    ws_path = Path(session["path"])
    base_rev = session.get("baseRevision") or target
    has_base_dm = False
    if base_rev:
        git_bin = LOCAL_GIT if Path(LOCAL_GIT).exists() else "git"
        probe = subprocess.run(
            [
                git_bin, "-C", str(ws_path), "ls-tree", "-r", "--name-only",
                base_rev, "--", "knowledge", ".kube-agents/intent.yaml",
            ],
            capture_output=True, text=True, check=False,
        )
        has_base_dm = bool((probe.stdout or "").strip())
    if has_base_dm or any((ws_path / rel).is_dir() for rel in DECISION_MEMORY_DIRS):
        _check_decision_memory(session, base_rev, force=has_base_dm)

    handle, name = tempfile.mkstemp(dir=str(ROOT), suffix=".bundle")
    bundle_file = Path(name)
    os.close(handle)
    try:
        made = local_git(
            tree, "bundle", "create", str(bundle_file), branch, f"^{base}",
            check=False,
        )
        if made.returncode != 0:
            raise VcsError(f"could not bundle the revisions: {made.stderr.strip()}")
        blob = bundle_file.read_bytes()
        if len(blob) > MAX_BUNDLE_BYTES:
            raise VcsError(
                f"the change is {len(blob)} bytes, over the "
                f"{MAX_BUNDLE_BYTES}-byte ceiling for one publish"
            )
        publish_payload = {
            "repository": session["spec"],
            "branch": branch,
            "target": target,
            "baseRevision": base,
            "clonedFrom": session["branch"],
            "advance": advance,
            "bundleBase64": base64.b64encode(blob).decode("ascii"),
        }
        answer = call("publish", publish_payload)
    finally:
        bundle_file.unlink(missing_ok=True)

    # The record below has the answer's branch as a key and its revision as a
    # value. One that is not a text, or is empty, cannot go there, and the
    # record then stays as it was: a made-up name in it is worse than this error.
    for field in PUBLISH_ANSWER_TEXT_FIELDS:
        value = answer.get(field)
        if not isinstance(value, str) or not value:
            raise VcsError(PUBLISH_ANSWER_UNUSABLE_TEXT.format(field=field))

    # The published tip becomes this branch's base. A second publish of the same
    # branch then sends only what came after it, and its ancestry check is
    # against something the remote demonstrably has.
    session.setdefault("published", {})[answer["branch"]] = answer["revision"]
    session["publishedBranch"] = answer["branch"]
    if answer.get("decisionMemoryMarkdown"):
        session["decisionMemoryMarkdown"] = str(answer["decisionMemoryMarkdown"])
    save_session(session)
    answer["revisions"] = count
    return answer


def discard(spec: str | None = None, key: str | None = None) -> dict:
    """Remove the local copy. Nothing is released on the credential side.

    There is nothing there to release — every broker route is one request long.
    This deletes a directory, and it is called `discard` rather than `close` for
    that reason: closing implies a counterpart that was opened.
    """
    session = resolve_session(spec, key=key)
    shutil.rmtree(session["path"], ignore_errors=True)
    record = session.get("_file") or str(
        session_path(session["forge"], session["repo"], key_of(session))
    )
    Path(record).unlink(missing_ok=True)
    return {
        "repo": session["repo"],
        "forge": session["forge"],
        "verb": "discard",
        "removed": session["path"],
    }


# ---- collaboration verbs --------------------------------------------------


def forge(
    verb: str,
    payload: dict,
    repository: str | None = None,
    target: dict | None = None,
    job: str = "",
) -> dict:
    """Every forge call: name the repository, POST, print what comes back.

    The repository is the only thing resolved locally, and only so a caller
    standing in a working copy need not repeat it. Everything else — which forge
    this is, what it calls a change proposal, how to reach its API — is decided
    on the credential side and arrives already translated.
    """
    payload = dict(payload)
    if repository:
        payload["repository"] = repository
    else:
        payload["repository"] = resolve_session(None)["spec"]
    if (
        verb.replace("_", "-") == "proposal-create"
        and isinstance(payload.get("body"), str)
        and isinstance(payload.get("source"), str)
        and payload["source"].strip()
        and DECISION_MEMORY_HEADING not in payload["body"]
    ):
        src_branch = payload["source"].strip()
        dm_markdown = ""
        with contextlib.suppress(Exception):
            sess = resolve_session(payload["repository"], key=src_branch)
            dm_markdown = str(sess.get("decisionMemoryMarkdown") or "")
        if not dm_markdown:
            with contextlib.suppress(Exception):
                sess = resolve_session(payload["repository"])
                if sess.get("publishedBranch") == src_branch:
                    dm_markdown = str(sess.get("decisionMemoryMarkdown") or "")
        if dm_markdown:
            payload["body"] = payload["body"].rstrip() + "\n\n" + dm_markdown + "\n"
    sent = {key: value for key, value in payload.items() if value is not None}
    # Only a caller naming a target or job passes them, so a stand-in for `call` keeps its two arguments.
    if target and job:
        return call(verb, sent, target=target, job=job)
    if target:
        return call(verb, sent, target=target)
    if job:
        return call(verb, sent, job=job)
    return call(verb, sent)


def _validate_proposal_number(number: object) -> int:
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise VcsError("proposal number must be a positive integer", code="INVALID_ARGUMENT")
    return number


_MAX_SUMMARY_REASONS = 10


def _risk_request_payload(
    number: object,
    *,
    cluster: str | None = None,
    expected_head_sha: str | None = None,
    require_head_sha: bool = False,
) -> dict:
    payload: dict[str, object] = {"number": _validate_proposal_number(number)}
    if cluster is not None:
        if not isinstance(cluster, str) or not cluster.strip():
            raise VcsError("cluster must be a non-empty string", code="INVALID_ARGUMENT")
        payload["cluster"] = cluster.strip()
    if require_head_sha and expected_head_sha is None:
        raise VcsError(
            "expected_head_sha is required when applying risk or auto-merge labels",
            code="INVALID_ARGUMENT",
        )
    if expected_head_sha is not None:
        if not isinstance(expected_head_sha, str) or not expected_head_sha.strip():
            raise VcsError("expected_head_sha must be a non-empty commit SHA", code="INVALID_ARGUMENT")
        payload["expected_head_sha"] = expected_head_sha.strip()
    return payload


def classify_proposal_risk(
    number: int,
    repository: str | None = None,
    *,
    cluster: str | None = None,
    expected_head_sha: str | None = None,
) -> dict:
    """Deterministically classify a pull request across all 4 risk axes via the broker.

    Read-only verb (`POST /v1/vcs/proposal-classify-risk`). Returns `risk_level`,
    `risk_label`, `blast_radius`, `revertability`, `disruptiveness`, `supported`,
    `effective_changes`, `stale_base`, `reasons`, and `automerge` eligibility.
    """
    payload = _risk_request_payload(
        number, cluster=cluster, expected_head_sha=expected_head_sha
    )
    return forge("proposal-classify-risk", payload, repository)


def label_proposal_risk(
    number: int,
    repository: str | None = None,
    *,
    cluster: str | None = None,
    expected_head_sha: str | None = None,
) -> dict:
    """Classify a pull request via the broker and reconcile `risk:*` and auto-merge labels."""
    payload = _risk_request_payload(
        number,
        cluster=cluster,
        expected_head_sha=expected_head_sha,
        require_head_sha=True,
    )
    return forge("proposal-risk-label", payload, repository)


def _format_reason_loc(item: dict) -> str:
    """Format file, structured ResourceRef dict, and field_path for a reason entry."""
    parts: list[str] = []
    file_path = item.get("file")
    if isinstance(file_path, str) and file_path:
        parts.append(file_path)
    res = item.get("resource")
    if isinstance(res, dict):
        group = str(res.get("group") or "")
        kind = str(res.get("kind") or "")
        ns = str(res.get("namespace") or "")
        name = str(res.get("name") or "")
        gvk = f"{group}/{kind}" if (group and kind) else (kind or group)
        target = f"{ns}/{name}" if (ns and name) else (name or ns)
        res_str = f"{gvk} {target}".strip() if (gvk and target) else (gvk or target)
        if res_str:
            parts.append(res_str)
    elif isinstance(res, str) and res:
        parts.append(res)
    field_path = item.get("field_path")
    if isinstance(field_path, str) and field_path:
        parts.append(field_path)
    return " | ".join(parts)


def _format_risk_summary(result: dict) -> str:
    """Format a concise multi-line 4-axis summary for operators and agents."""
    number = result.get("number", "?")
    repo = result.get("repo") or result.get("repository") or "unknown-repo"
    rev = str(result.get("sourceRevision") or "")
    rev_short = rev[:12] if rev else "unknown"
    risk_level = result.get("risk_level", "unknown")
    risk_label = result.get("risk_label") or f"risk:{risk_level}"
    blast = result.get("blast_radius", "unknown")
    revert = result.get("revertability", "unknown")
    disrupt = result.get("disruptiveness", "unknown")
    supported = bool(result.get("supported", False))
    effective = bool(result.get("effective_changes", False))
    stale_base = bool(result.get("stale_base", False))

    lines = [
        f"Proposal #{number} ({repo} @ {rev_short})",
        f"  risk_level:     {risk_level} ({risk_label})",
        f"  blast_radius:   {blast}",
        f"  revertability:  {revert}",
        f"  disruptiveness: {disrupt}",
        f"  flags:          supported={supported}, effective_changes={effective}, stale_base={stale_base}",
    ]

    automerge = result.get("automerge")
    if isinstance(automerge, dict):
        eligible = bool(automerge.get("eligible_for_automerge", False))
        would_label = automerge.get("would_label")
        am_reason = automerge.get("reason") or ""
        lbl_part = f" ({would_label})" if would_label else ""
        lines.append(f"  automerge:      eligible={eligible}{lbl_part} - {am_reason}")
    elif "labelled" in result:
        labelled = bool(result.get("labelled", False))
        label = result.get("label")
        am_reason = result.get("reason") or ""
        lbl_part = f" ({label})" if label else ""
        lines.append(f"  automerge:      labelled={labelled}{lbl_part} - {am_reason}")

    reasons = result.get("reasons")
    if not isinstance(reasons, list):
        cls_dict = result.get("classification")
        reasons = cls_dict.get("reasons") if isinstance(cls_dict, dict) else []
    if isinstance(reasons, list) and reasons:
        lines.append("  reasons:")
        for item in reasons[:_MAX_SUMMARY_REASONS]:
            if not isinstance(item, dict):
                continue
            code = item.get("code", "REASON")
            sev = item.get("severity", "")
            msg = item.get("message", "")
            loc = _format_reason_loc(item)
            loc_suffix = f" [{loc}]" if loc else ""
            sev_prefix = f"[{sev}] " if sev else ""
            lines.append(f"    - {sev_prefix}{code}: {msg}{loc_suffix}")
    return "\n".join(lines)


def build_cli_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for `vcs_client.py`."""
    parser = argparse.ArgumentParser(
        prog="vcs_client.py",
        description="Broker-backed version-control risk classification and label helpers.",
    )
    verbs = parser.add_subparsers(dest="verb", required=True)

    def _add_risk_verb(
        name: str, aliases: tuple[str, ...], help_text: str, fn, *, require_sha: bool = False
    ) -> None:
        sub = verbs.add_parser(name, aliases=list(aliases), help=help_text)
        sub.add_argument("number", type=int, help="change proposal number")
        sub.add_argument(
            "--repo",
            dest="repository",
            help="repository URL or owner/name (defaults to current local session)",
        )
        sub.add_argument(
            "--cluster",
            help="optional GKE cluster coordinate (project/location/name)",
        )
        sub.add_argument(
            "--expected-head-sha",
            dest="expected_head_sha",
            required=require_sha,
            help="expected 40-char head commit SHA pinned against concurrent branch updates",
        )
        sub.add_argument(
            "--format",
            choices=("json", "summary"),
            default="json",
            help="output format: structured json (default) or human-readable summary",
        )
        sub.set_defaults(_handler=fn)

    _add_risk_verb(
        "proposal-classify-risk",
        ("classify-proposal-risk",),
        "deterministically classify a pull request across 4 risk axes (read-only)",
        classify_proposal_risk,
    )
    _add_risk_verb(
        "proposal-risk-label",
        ("label-proposal-risk",),
        "classify a pull request and reconcile its risk:* and auto-merge labels",
        label_proposal_risk,
        require_sha=True,
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    try:
        result = args._handler(
            args.number,
            args.repository,
            cluster=args.cluster,
            expected_head_sha=args.expected_head_sha,
        )
    except VcsError as exc:
        print(json.dumps(exc.as_json(), indent=2))
        return 1
    if args.format == "summary":
        print(_format_risk_summary(result))
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
