#!/usr/bin/env python3
"""Policy and idempotent comment trigger for on-demand `pull-kube-agents-smoke-test`.

Disabled (`SMOKE_TRIGGER_MODE=off`) by default. Designed to be called from the
merge-gate sweep once `pull-kube-agents-smoke-test` is switched to on-demand
(`always_run: false`) in Prow, keeping `merge_gate.SMOKE_SKIP_RE` as the single
source of truth for which paths require the live eval.

Modes (via ``SMOKE_TRIGGER_MODE``):
  - ``off`` (default): inert; never triggers any pull request.
  - ``approval``: posts ``/test pull-kube-agents-smoke-test`` once a non-draft
    pull request has ``lgtm`` + ``approved``, no hold label in
    ``merge_gate.HOLD_LABELS``, and zero unresolved review threads. Optionally
    triggers earlier on unheld, **trusted** pull requests matching
    ``SMOKE_EAGER_RE`` or falling into the deterministic ``SMOKE_SAMPLE_PCT``
    hash bucket. Any hold label suppresses both approval and pre-approval
    triggers in this mode.
  - ``push``: instant flip-back switch; triggers on every non-draft **trusted**
    pull request whose changed files require smoke.

Expected ``pull`` mapping keys:
  - ``number`` (``int`` > 0): pull request number.
  - ``sha`` (``str``): head commit hex SHA (7-64 hex chars).
  - ``draft`` (``bool``): whether the pull request is a draft.
  - ``labels`` (iterable of ``str``): current label names.
  - ``statuses`` (mapping of context name to rollup tuple): commit statuses on
    the head SHA (``merge_gate.rollup_statuses`` shape, lowercase states).
  - ``author_association`` (``str``): GitHub author association (e.g.
    ``OWNER``, ``MEMBER``, ``NONE``); omitted or unknown fails closed.
  - ``unresolved_threads`` (``int``): unresolved review thread count; omitted,
    ``None``, non-int, ``bool``, or non-zero fails closed in ``approval`` mode.

  Note: ``merge_gate.graphql_pulls`` populates ``author_association``;
  ``unresolved_threads`` is excluded from ``PULLS_QUERY`` and fetched lazily by
  ``merge_gate.sweep`` for eligible approved pull requests.

Invariants:
  - Never posts when ``pull-kube-agents-smoke-test`` already has a status on
    the head commit (neither retries failures nor replaces a passing status on
    a queued pull request).
  - Deduplicates per head SHA using a leading hidden HTML marker checked via
    ``github_api.has_marker_comment``. The marker lookup is author-agnostic: an
    unprivileged user posting the same marker can only suppress automatic
    triggering (requiring a manual ``/test``) and cannot bypass the required
    ``Smoke gate`` check.
  - Pre-approval triggers (``push``, ``SMOKE_EAGER_RE``, ``SMOKE_SAMPLE_PCT``)
    are strictly gated on trusted pull requests (org ``OWNER``/``MEMBER`` or
    ``ok-to-test`` label, and never ``needs-ok-to-test``).
  - Prow commenter trust: the caller must pass a ``poster`` whose identity
    Prow's ``trigger`` plugin accepts for ``/test`` comments (org member or
    listed under ``trusted_apps`` in ``oss-test-infra/prow/oss/plugins.yaml``).
    By default (``poster_can_trigger_external=False``), approved external pull
    requests lacking ``ok-to-test`` wait instead of posting a comment Prow
    would reject and wedging the head SHA behind the dedupe marker.

``post_test_comment`` is separate from all of the above: a hand-started check
that the narrow token can post at all. It posts ``TEST_COMMENT_BODY``, which
holds no command and no dedupe marker, on one open pull request whose author
started the run.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from github_api import TRANSPORT_ERRORS, has_marker_comment  # noqa: E402
from merge_gate import (  # noqa: E402
    HOLD_LABELS,
    PR_STATE_OPEN,
    SHORT_SHA,
    SMOKE_CONTEXT,
    SMOKE_TRIGGER_TOKEN_ENV,
    SUCCESS,
    labels_verdict,
    smoke_required,
)

MODE_ENV = "SMOKE_TRIGGER_MODE"
SAMPLE_PCT_ENV = "SMOKE_SAMPLE_PCT"
EAGER_RE_ENV = "SMOKE_EAGER_RE"

MODE_OFF = "off"
MODE_APPROVAL = "approval"
MODE_PUSH = "push"
VALID_MODES = frozenset({MODE_OFF, MODE_APPROVAL, MODE_PUSH})

MIN_SAMPLE_PCT = 0
MAX_SAMPLE_PCT = 100
SAMPLE_HEX_CHARS = 8

ORG_MEMBER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER"})
OK_TO_TEST_LABEL = "ok-to-test"
NEEDS_OK_TO_TEST_LABEL = "needs-ok-to-test"

MARKER_TEMPLATE = "<!-- smoke-trigger {sha} -->"
TRIGGER_COMMAND = f"/test {SMOKE_CONTEXT}"
COMMENT_TEMPLATE = "{marker}\n{command}\n\nTriggered automatically ({reason})."

#: The one comment `post_test_comment` posts. No line may start with `/`: Prow reads such a
#: line as a command. It carries no `MARKER_TEMPLATE` marker, which would suppress a real trigger.
TEST_COMMENT_BODY = (
    "This is a test of the comment token that the on-demand smoke trigger will use, "
    "ahead of the #7973 cut-over. It is not a command and starts no job. No action is needed."
)
TEST_COMMENT_NAME = "the smoke-trigger test comment"
COMMAND_PREFIX = "/"

_CHECK_EAGER_OR_SAMPLE = "check-eager-or-sample"
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,64}")
_PULL_NUMBER_RE = re.compile(r"[1-9][0-9]*")


def _sample_reason(sample_pct: int) -> str:
    return f"sample-{sample_pct}pct"


@dataclass(frozen=True)
class TriggerConfig:
    """Validated runtime knobs for on-demand smoke triggering."""

    mode: str = MODE_OFF
    sample_pct: int = MIN_SAMPLE_PCT
    eager_re: re.Pattern[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in VALID_MODES:
            allowed = ", ".join(sorted(VALID_MODES))
            raise ValueError(f"{MODE_ENV} must be one of {allowed}; got {self.mode!r}")
        if (
            isinstance(self.sample_pct, bool)
            or not isinstance(self.sample_pct, int)
            or not (MIN_SAMPLE_PCT <= self.sample_pct <= MAX_SAMPLE_PCT)
        ):
            raise ValueError(
                f"{SAMPLE_PCT_ENV} must be an integer {MIN_SAMPLE_PCT}-{MAX_SAMPLE_PCT}; got {self.sample_pct!r}"
            )
        if self.eager_re is not None and not isinstance(self.eager_re, re.Pattern):
            raise ValueError(f"{EAGER_RE_ENV} must be a compiled regex pattern or None; got {type(self.eager_re).__name__}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "TriggerConfig":
        raw_mode = (environ.get(MODE_ENV) or "").strip().lower() or MODE_OFF
        if raw_mode not in VALID_MODES:
            allowed = ", ".join(sorted(VALID_MODES))
            raise ValueError(f"{MODE_ENV} must be one of {allowed}; got {raw_mode!r}")

        raw_pct = (environ.get(SAMPLE_PCT_ENV) or "").strip()
        if not raw_pct:
            sample_pct = MIN_SAMPLE_PCT
        else:
            try:
                sample_pct = int(raw_pct)
            except ValueError as exc:
                raise ValueError(
                    f"{SAMPLE_PCT_ENV} must be an integer {MIN_SAMPLE_PCT}-{MAX_SAMPLE_PCT}; got {raw_pct!r}"
                ) from exc

        raw_eager = (environ.get(EAGER_RE_ENV) or "").strip()
        if not raw_eager:
            eager_re = None
        else:
            try:
                eager_re = re.compile(raw_eager)
            except re.error as exc:
                raise ValueError(f"{EAGER_RE_ENV} is not a valid regex: {exc}") from exc

        return cls(mode=raw_mode, sample_pct=sample_pct, eager_re=eager_re)


def is_trusted_pull(pull: Mapping[str, Any]) -> bool:
    """Whether pre-approval automation may trigger a live Prow job on `pull`."""
    labels = pull.get("labels") or ()
    if NEEDS_OK_TO_TEST_LABEL in labels:
        return False
    if OK_TO_TEST_LABEL in labels:
        return True
    assoc = str(pull.get("author_association") or "").strip().upper()
    return assoc in ORG_MEMBER_ASSOCIATIONS


def in_sample(number: int, sha: str, sample_pct: int) -> bool:
    """Deterministic percentage bucket for `(number, sha)` in `[0, 100)`."""
    if sample_pct <= MIN_SAMPLE_PCT:
        return False
    if sample_pct >= MAX_SAMPLE_PCT:
        return True
    digest = hashlib.sha256(f"{number}:{sha}".encode("utf-8")).hexdigest()
    return (int(digest[:SAMPLE_HEX_CHARS], 16) % MAX_SAMPLE_PCT) < sample_pct


def marker_for(sha: str) -> str:
    """Leading hidden HTML marker used to deduplicate trigger comments per head SHA."""
    return MARKER_TEMPLATE.format(sha=sha)


def comment_body(sha: str, reason: str) -> str:
    """Comment text: leading marker for `has_marker_comment`, then Prow's `/test` line."""
    return COMMENT_TEMPLATE.format(marker=marker_for(sha), command=TRIGGER_COMMAND, reason=reason)


def _has_hold_label(labels: Any) -> bool:
    return any(name in HOLD_LABELS for name in labels)


def _precheck_reason(
    pull: Mapping[str, Any],
    config: TriggerConfig,
    *,
    poster_can_trigger_external: bool = False,
) -> tuple[bool, str]:
    """Cheap gate checked before reading changed files or PR comments.

    Returns ``(may_trigger, reason)``. When ``may_trigger`` is ``False``,
    ``reason`` explains why no API calls are needed.
    """
    if config.mode == MODE_OFF:
        return False, "mode=off"
    if pull.get("draft"):
        return False, "draft"
    number = pull.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return False, "invalid pull request number"
    sha = pull.get("sha")
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        return False, "invalid head sha"
    statuses = pull.get("statuses") or {}
    if statuses.get(SMOKE_CONTEXT) is not None:
        return False, f"{SMOKE_CONTEXT} already reported"

    if config.mode == MODE_PUSH:
        if not is_trusted_pull(pull):
            return False, "untrusted pull request"
        return True, MODE_PUSH

    if config.mode != MODE_APPROVAL:
        return False, f"unsupported mode: {config.mode}"

    labels = pull.get("labels") or ()
    if _has_hold_label(labels):
        return False, "held"

    approved = labels_verdict(labels)[0] == SUCCESS
    if approved:
        unresolved = pull.get("unresolved_threads")
        if unresolved is None:
            return False, "unresolved thread count unknown"
        if isinstance(unresolved, bool) or not isinstance(unresolved, int) or unresolved != 0:
            return False, "unresolved review threads"
        if not poster_can_trigger_external and not is_trusted_pull(pull):
            return False, "approved pull request awaits ok-to-test"
        return True, "approved"

    if not is_trusted_pull(pull):
        return False, "awaiting approval (untrusted)"
    if config.eager_re is not None:
        return True, _CHECK_EAGER_OR_SAMPLE
    if in_sample(number, sha, config.sample_pct):
        return True, _sample_reason(config.sample_pct)
    return False, "awaiting approval"


def _decide_after_precheck(
    pull: Mapping[str, Any],
    files: list[str],
    config: TriggerConfig,
    reason: str,
) -> tuple[bool, str]:
    """Complete a trigger decision after `_precheck_reason` returned `(True, reason)`."""
    if not smoke_required(files):
        return False, "only skipped paths"
    if reason != _CHECK_EAGER_OR_SAMPLE:
        return True, reason
    assert config.eager_re is not None
    if any(config.eager_re.search(path) for path in files):
        return True, "eager-path"
    if in_sample(pull["number"], pull["sha"], config.sample_pct):
        return True, _sample_reason(config.sample_pct)
    return False, "awaiting approval"


def decide_trigger(
    pull: Mapping[str, Any],
    files: list[str],
    config: TriggerConfig,
    *,
    poster_can_trigger_external: bool = False,
) -> tuple[bool, str]:
    """Decide whether to post `/test pull-kube-agents-smoke-test` for `pull`."""
    may_trigger, reason = _precheck_reason(
        pull,
        config,
        poster_can_trigger_external=poster_can_trigger_external,
    )
    if not may_trigger:
        return False, reason
    return _decide_after_precheck(pull, files, config, reason)


def _confirm_before_post(
    pull: Mapping[str, Any],
    config: TriggerConfig,
    reason: str,
    current_sha: Any,
    current_labels: Any,
    *,
    poster_can_trigger_external: bool,
) -> str | None:
    """Return a skip reason if head SHA or gating labels shifted since `pull` was read."""
    sha = pull["sha"]
    if current_sha is None:
        return "pull request no longer eligible before posting"
    if current_sha != sha:
        return f"head moved before posting ({sha[:SHORT_SHA]} -> {str(current_sha)[:SHORT_SHA]})"
    labels = current_labels or ()
    updated_pull = {**pull, "labels": labels}
    if config.mode == MODE_PUSH:
        if not is_trusted_pull(updated_pull):
            return "label state changed before posting (untrusted)"
        return None
    if _has_hold_label(labels):
        return "label state changed before posting (held)"
    if reason == "approved":
        if labels_verdict(labels)[0] != SUCCESS:
            return "label state changed before posting (no longer approved)"
        if not poster_can_trigger_external and not is_trusted_pull(updated_pull):
            return "label state changed before posting (awaits ok-to-test)"
        return None
    if not is_trusted_pull(updated_pull):
        return "label state changed before posting (untrusted)"
    return None


def maybe_trigger(
    api: Any,
    pull: Mapping[str, Any],
    files_fn: Callable[[], list[str]],
    config: TriggerConfig,
    *,
    poster: Any | None = None,
    poster_can_trigger_external: bool = False,
    confirm_head_fn: Callable[[], tuple[str | None, Any]] | None = None,
    since: str | None = None,
    dry_run: bool = False,
) -> str | None:
    """Evaluate `pull` and post the deduplicated `/test` comment when warranted.

    Returns a short log line when a trigger was posted, simulated (`dry_run`),
    aborted after a mid-flight head/label change (`confirm_head_fn`), or
    skipped due to an existing dedupe marker; returns ``None`` when the pull
    request is not eligible (keeping sweep logs quiet).

    Optional ``confirm_head_fn`` returns ``(current_sha, current_labels)`` right
    before posting to narrow the race against a concurrent force-push or label
    change. GitHub's issue-comment endpoint accepts no ``expected_head_sha``
    precondition, so a residual race remains during the HTTP request itself.
    Optional ``since`` (ISO 8601 timestamp) is forwarded to
    ``github_api.has_marker_comment``.
    """
    may_trigger, precheck_reason = _precheck_reason(
        pull,
        config,
        poster_can_trigger_external=poster_can_trigger_external,
    )
    if not may_trigger:
        return None
    files = files_fn()
    should_post, reason = _decide_after_precheck(pull, files, config, precheck_reason)
    if not should_post:
        return None
    number = pull["number"]
    sha = pull["sha"]
    marker = marker_for(sha)
    if has_marker_comment(api, number, marker, since=since):
        return f"#{number}: smoke trigger already posted for {sha[:SHORT_SHA]}"
    if dry_run:
        return f"#{number}: would post {TRIGGER_COMMAND} ({reason})"
    if confirm_head_fn is not None:
        current_sha, current_labels = confirm_head_fn()
        abort_reason = _confirm_before_post(
            pull,
            config,
            reason,
            current_sha,
            current_labels,
            poster_can_trigger_external=poster_can_trigger_external,
        )
        if abort_reason is not None:
            return f"#{number}: {abort_reason}"
    target = poster or api
    target.post(f"/repos/{api.repo}/issues/{number}/comments", {"body": comment_body(sha, reason)})
    return f"#{number}: posted {TRIGGER_COMMAND} ({reason})"


def has_command_line(body: str) -> bool:
    """Whether any line of `body` starts with `/`, which Prow would read as a command."""
    return any(line.lstrip().startswith(COMMAND_PREFIX) for line in body.splitlines())


def _transport_reason(error: Exception) -> str:
    code = getattr(error, "code", None)
    return f"HTTP {code}" if code is not None else str(error)


def post_test_comment(
    api: Any,
    poster: Any | None,
    raw_number: str,
    actor: str,
    *,
    dry_run: bool = False,
) -> tuple[str, bool]:
    """Post `TEST_COMMENT_BODY` once on pull request `raw_number`, using `poster`.

    Returns ``(log line, ok)``; ``ok`` is ``False`` on every refusal. `api`
    reads the pull request; only `poster`, the client holding the narrow smoke
    trigger token, writes. The pull request must be open and authored by
    `actor`, the account that started the run, so the check cannot comment on
    someone else's pull request. A dry run reads, logs the body, and posts
    nothing.
    """
    text = (raw_number or "").strip()
    if not _PULL_NUMBER_RE.fullmatch(text):
        return f"refused: pull request number must be a positive integer; got {raw_number!r}", False
    number = int(text)
    login = (actor or "").strip()
    if not login:
        return f"#{number}: refused: the account that started the run is unknown", False
    if has_command_line(TEST_COMMENT_BODY):
        return f"#{number}: refused: the test comment has a line starting with {COMMAND_PREFIX!r}", False
    try:
        pull = api.get(f"/repos/{api.repo}/pulls/{number}")
    except TRANSPORT_ERRORS as error:
        return f"#{number}: refused: reading the pull request failed ({_transport_reason(error)})", False
    if not isinstance(pull, Mapping) or pull.get("state") != PR_STATE_OPEN:
        return f"#{number}: refused: the pull request is not open", False
    author = str((pull.get("user") or {}).get("login") or "")
    if author.lower() != login.lower():
        return f"#{number}: refused: the pull request's author is {author!r}, not {login!r} who started the run", False
    if dry_run:
        return f"#{number}: would post {TEST_COMMENT_NAME}: {TEST_COMMENT_BODY!r}", True
    if poster is None:
        return f"#{number}: refused: {SMOKE_TRIGGER_TOKEN_ENV} is required unless --dry-run", False
    try:
        poster.post(f"/repos/{api.repo}/issues/{number}/comments", {"body": TEST_COMMENT_BODY})
    except TRANSPORT_ERRORS as error:
        return f"#{number}: refused: posting {TEST_COMMENT_NAME} failed ({_transport_reason(error)})", False
    return f"#{number}: posted {TEST_COMMENT_NAME}", True
