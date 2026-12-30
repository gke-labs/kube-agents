#!/usr/bin/env python3
"""Version control as concepts: the `/v1/vcs/*` broker routes.

The credential is here and the working copy is not. A caller in the sandbox
names a repository by URL and asks for the things version control is for; every
one of them is answered by this process, which holds the token, on behalf of a
process that does not.

Three properties are the whole design.

*The forge is decided here.* Which forge a URL belongs to and which credential
opens it are the same question, and the answer belongs beside the credential. A
sandbox that had to tell one forge from another would be a second place that
has to agree, and adding a forge would mean shipping two images instead of one.
So the caller sends a URL, the registry maps its host through a configured
table, and a host with no entry is refused by name rather than attempted with
whatever credential happens to be loaded. That table is also the security
boundary: a caller-chosen URL decides where a token gets sent, and an allowlist
is what stops "clone this repository" from meaning "post my credential there".

*Nothing crosses this seam in a forge's own vocabulary.* The forge's API is
called from this process because this is where its credential lives, and its
JSON stops here. What goes back is a normalised proposal, issue or comment --
the concepts every forge has under a different name. A caller that received one
forge's field names would be that forge's client wearing a neutral URL, and the
second forge would be a second client rather than a second directory.

*History moves as bundles, in both directions, and is never checked out here.*
`clone` clones, bundles, and deletes the tree before it answers. `publish` takes
a bundle of the caller's new revisions, fetches it into a scratch repository,
checks that it says what it claims to say, and pushes the branch -- without ever
running a `checkout`. That last part is what makes accepting caller-supplied
objects safe: a `.gitattributes` naming a filter driver, a `.gitmodules`, a file
called `.gitconfig` are all inert as long as nothing materialises them into a
working copy beside the token. Objects and refs are data; a checkout is what
turns them into behaviour.

The routes are stateless to their callers. There is no handle, no answer depends
on an earlier request, and two concurrent requests share nothing but the lock the
HTTP layer holds.

This file names no forge, and a test enforces that. Everything a forge decides
is behind `providers`; everything here is true whatever forge the URL named.

On the vocabulary
-----------------
The verb names are the version-control concepts rather than one system's
spelling of them, because the caller is a language model and the concepts are
what it was trained on. Where the systems disagree the neutral name wins and the
familiar one is an alias: `annotate` over `blame`, which is what Mercurial,
Subversion, Bazaar and jj all call per-line attribution and which git itself
accepts; `publish` over `push`, because sending revisions to the shared
repository is the concept and `push` is the DVCS spelling that invites `--force`
and an `origin` this design does not have. On the collaboration side the neutral
noun is `proposal`, after Launchpad's "merge proposal" -- the term `breezy` and
`silver-platter` settled on for exactly this problem -- with `pr` and `mr` as
aliases, since "pull request" carries a fork-and-branch assumption not every
forge shares and Gerrit's unit of review is a single revision.
`docs/designs/version-control-support.md` records the sources.
"""

from __future__ import annotations

import base64
import functools
import io
import json
import logging
import os
import re
import subprocess
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

import automation_rules
import automerge_edit
import automerge_eligibility
import autonomy_target
import clean_merges
import forge_budget
import okf_guard
import risk_classifier
import scope_exclude
from fix_recipes import registry as fix_recipes_registry
from providers import (
    AVAILABLE,
    BATCH_HEAD_REVISION,
    BATCH_ISSUE_SHAPES,
    BATCH_ISSUES_LABELLED,
    BATCH_COMBINED,
    BATCH_COMBINED_ONLY,
    BATCH_COMBINED_SHAPES,
    BATCH_EXCLUDE_LABELS_FIELD,
    BATCH_ISSUES_UNLABELLED,
    BATCH_MISSING,
    BATCH_PROPOSALS_OPEN,
    BATCH_ROW_FIELDS,
    BATCH_ROWS_KEY,
    BATCH_VERB,
    CliTransport,
    HttpTransport,
    BrokeredCredential,
    Forge,
    ForgeUnsupported,
    IdentityUnknown,
    ISSUE_VERBS,
    MAX_PAGE_SIZE,
    NoCredential,
    ProposalStateUnread,
    Registry,
    RepositoryNameDiffers,
    STATUS_PENDING,
    STATUS_SUCCESS,
    Transport,
    batch_combined_only,
    batch_missing,
    batch_query,
    pinned_base,
    short_branch,
    tls_refusal as tls_refusal_default,
    validate_branch,
    validate_number,
    validate_revision,
)
from providers.credentials import CREDENTIAL_HELPER_KEY
from providers.errors import UNAVAILABLE, UNRECOGNISED
from workspace_paths import WorkspaceError, validate_path

LOGGER = logging.getLogger("credential-proxy.vcs")
#: Scheme prefix used when constructing canonical repository URLs from a bound forge host.
HTTPS_SCHEME_PREFIX = "https://"
#: The key in a forge's credentials Secret that holds its read-only token.
FORGE_READ_TOKEN_KEY = "read-token"

# A ceiling on one clone: the broker's scratch volume is an emptyDir sized for manifests, and a
# repository that does not fit should say so rather than fill the disk out from
# under everything else.
DEFAULT_MAX_CLONE_BYTES = 256 << 20  # 256 MiB
DEFAULT_MAX_BUNDLE_BYTES = 64 << 20  # 64 MiB
# The variable that overrides the bundle ceiling. `BUNDLE_TOO_LARGE` on `clone`
# names it, so the refusal and the read cannot name two settings.
MAX_BUNDLE_BYTES_ENV = "CREDENTIAL_PROXY_MAX_BUNDLE_BYTES"
# The `snapshot` tar's ceiling, and the variable that overrides it. Below the
# bundle's: the answer is base64 inside one JSON body, and each of the copies
# a reply holds (the file, the base64 text, the JSON text, its encoding) is
# about 4/3 of this. The memory a snapshot takes is not measured yet.
DEFAULT_MAX_SNAPSHOT_BYTES = 32 << 20  # 32 MiB
MAX_SNAPSHOT_BYTES_ENV = "CREDENTIAL_PROXY_MAX_SNAPSHOT_BYTES"
# The in-process API client's bounds when nothing hands it the executor's: the
# same order as a forge CLI call is given, and a ceiling on one answer that a
# page of JSON never approaches.
DEFAULT_HTTP_TIMEOUT_SECONDS = 60.0
DEFAULT_HTTP_MAX_BYTES = 8 << 20  # 8 MiB

# How many open proposals the `advance` check reads off a branch. One would
# settle whether any is open; the rest are read because the second half of the
# check asks whose they are, and a forge that lets two proposals share a source
# branch would otherwise have the answer decided by whichever came back first.
# Not a page to walk: a branch with more than this many open proposals on it is
# not a case this refusal is trying to be exact about.
OPEN_PROPOSALS_ON_A_BRANCH = 10

# The spellings `_short_ref` reads as the bare branch. Wider than
# `providers.validate.BRANCH_REF_PREFIXES` on purpose: it feeds the
# protected-branch check, where reading `heads/main` as `main` refuses more,
# and the branch verbs. A proposal's target is compared through `short_branch`
# instead, because a forge opens the proposal on the name it was given.
_SHORT_REF_PREFIXES = ("refs/heads/", "heads/")

# The ref an incoming bundle is fetched into. Under `refs/vcs/` rather than
# `refs/heads/` so nothing here can be confused with a branch, and so a publish
# of a leftover ref cannot happen by naming a plausible branch.
_INCOMING = "refs/vcs/incoming"
# What the identity check of `publish` answers for a list of commits that the
# runner cut short, or that has a line that is no pair of addresses.
COMMIT_LIST_NOT_COMPLETE = "the list of commits is not complete"
DECISION_MEMORY_BLOCKED = "DECISION_MEMORY_BLOCKED"
DECISION_MEMORY_CHECK_FAILED = "DECISION_MEMORY_CHECK_FAILED"
DECISION_MEMORY_HEADING = "### Prior decisions and lessons"
DECISION_MEMORY_VERDICT_ALLOW = "allow"
DECISION_MEMORY_VERDICT_WARN = "warn"
DECISION_MEMORY_VERDICT_BLOCK = "block"
DECISION_MEMORY_VERDICT_ERROR = "error"
DECISION_MEMORY_HOLDBACK_VERDICTS = frozenset({DECISION_MEMORY_VERDICT_WARN, DECISION_MEMORY_VERDICT_BLOCK})
DECISION_MEMORY_HOLDBACK_ERROR_REASON = "Decision Memory guard check failed; auto-merge held for human review"
_MAX_DM_HOLDBACK_IDS = 3
_MAX_DM_LOG_CHARS = 300
_MAX_DM_ERROR_CHARS = 200
DM_KNOWLEDGE_DIR = "knowledge"
DM_INTENT_FILE = ".kube-agents/intent.yaml"
DM_FILE_EXTENSIONS = (".md", ".yaml", ".yml")
DM_SCRATCH_KIND_CHECK = "dmcheck"
DM_SCRATCH_KIND_HEAD = "dmhead"
DM_SCRATCH_KIND_PRACTICE = "practicedm"
DM_STATUS_HELD_PREFIX = "held: "
DECISION_OVERRIDE_PREFIX = "decision-override:"
FORBIDDEN_LABEL = "FORBIDDEN_LABEL"
DM_MAX_GUARD_FILE_BYTES = 4 << 20  # 4 MiB ceiling per inspected text/YAML file
TRACK_RECORD_ERROR_MAX_CHARS = 300

# What `git ls-remote --exit-code` exits with when the remote answered and holds
# no matching ref; any other failure is a remote it could not ask.
LS_REMOTE_NO_MATCH_EXIT_CODE = 2

# The fields every adapter's proposal-create reads, plus the repository it is
# bound to. A profile caller's proposal-create may carry no other
# (VcsBroker.require_agent_proposal): none names a source repository today, and
# one that did would be a fork source this check had not read.
PROFILE_PROPOSAL_CREATE_FIELDS = frozenset({"repository", "title", "body", "source", "target", "draft"})
# The fields a profile caller's proposal-update may carry: which proposal, and
# its text. No label field (labelsAdd, labelsRemove) and no target.
PROFILE_PROPOSAL_UPDATE_FIELDS = frozenset({"repository", "number", "title", "body"})

# The namespace every branch this install publishes is named under, and the only
# one `branch-delete` will touch. Every shipped caller derives its branch as
# `platform-agent/<change>-<target>`; a branch outside it is a person's, or
# another tool's, whatever its history says.
AGENT_BRANCH_PREFIX = "platform-agent/"
# The switch run (`VcsBroker.automerge_switch_run`), the one fixed operation
# behind the broker's switch route: for one repository it closes the open
# proposals of the per-kind auto-merge switch of the opposite state and deletes
# their branches. A request holds these four fields and no other. No branch
# name and no proposal number comes from the caller.
SWITCH_REPO_FIELD = "repo"
SWITCH_KIND_FIELD = "kind"
SWITCH_ENVIRONMENT_FIELD = "environment"
SWITCH_STATE_FIELD = "state"
SWITCH_RUN_FIELD_NAMES = (SWITCH_REPO_FIELD, SWITCH_KIND_FIELD, SWITCH_ENVIRONMENT_FIELD, SWITCH_STATE_FIELD)
SWITCH_RUN_FIELDS = frozenset(SWITCH_RUN_FIELD_NAMES)
SWITCH_STATE_ON = "on"
SWITCH_STATE_OFF = "off"
# Each state, and the state whose pending proposals a run for it closes.
SWITCH_OPPOSITE_STATE = {SWITCH_STATE_ON: SWITCH_STATE_OFF, SWITCH_STATE_OFF: SWITCH_STATE_ON}
# An environment name as the rules file holds one (`automation_rules._ENV_RE`).
# A test holds the two equal.
SWITCH_ENVIRONMENT_RE = re.compile(r"[a-z0-9_-]{1,63}")
# The form of a switch branch, as `automerge_switch.py` names one:
# `platform-agent/automerge-switch-<state>-<kind>-<environment>-<stamp>`, with a
# stamp of 14 digits. The operation matches this form as a whole name
# (`is_switch_branch`); the stamp is not known to it. A test compares the form
# with the script's.
SWITCH_BRANCH_PREFIX = AGENT_BRANCH_PREFIX + "automerge-switch-"
SWITCH_BRANCH_HEAD = SWITCH_BRANCH_PREFIX + "{state}-{kind}-{environment}-"
SWITCH_BRANCH_STAMP_PATTERN = r"[0-9]{14}"
# What the forge must serve for a switch run, asked before a write.
SWITCH_RUN_FORGE_VERBS = ("proposal-list", "proposal-close")
# How many pages of open proposals a switch run reads, MAX_PAGE_SIZE each. A
# longer list is refused: the run does not judge on a part of the list.
SWITCH_RUN_MAX_PAGES = 10
SWITCH_RUN_REQUEST_STATUS = 400
SWITCH_RUN_REQUEST_CODE = "SWITCH_RUN_REQUEST_INVALID"
SWITCH_RUN_LIST_INCOMPLETE_STATUS = 409
SWITCH_RUN_LIST_INCOMPLETE_CODE = "SWITCH_RUN_LIST_INCOMPLETE"
# What a switch run's answer names for a branch that it kept because git
# failed on the delete. The code alone: git's output can hold a credential.
SWITCH_BRANCH_KEPT_GIT_FAILED = "GIT_FAILED"
# A login lookup that failed, answered as `_refuse_a_carrier_not_ours` does.
SWITCH_RUN_LOGIN_FAILED_STATUS = 502
SWITCH_RUN_LOGIN_FAILED_CODE = "FORGE_CALL_FAILED"
# Why a switch run leaves open a proposal whose branch matches: its head is in
# another repository, or another account opened it.
SWITCH_SKIPPED_FORK = "fork"
SWITCH_SKIPPED_AUTHOR = "author"
# The keys of a switch run's answer: the object, its two lists, and the keys of
# an entry of a list. The object also names the kind, the environment and the
# state of the request, under their field names.
SWITCH_ANSWER_KEY = "switch"
SWITCH_CLOSED_KEY = "closed"
SWITCH_SKIPPED_KEY = "skipped"
SWITCH_ENTRY_NUMBER_KEY = "number"
SWITCH_ENTRY_URL_KEY = "url"
SWITCH_ENTRY_BRANCH_KEY = "branch"
SWITCH_ENTRY_BRANCH_DELETED_KEY = "branchDeleted"
SWITCH_ENTRY_BRANCH_KEPT_KEY = "branchKept"
SWITCH_ENTRY_REASON_KEY = "reason"
# The log line for each close of a switch run, written right behind the close
# and its delete attempt, so that a run that fails later still leaves a record
# of what it closed. The line for a git failure of the delete holds git's
# return code and nothing of its output, which can hold a credential.
SWITCH_RUN_CLOSED_LOG = "switch run closed repo=%s number=%s branch=%s branchDeleted=%s branchKept=%s"
SWITCH_RUN_GIT_FAILED_LOG = "switch run kept a branch, git failed on its delete rc=%s repo=%s number=%s"
# The branches of a built-in schedule's unattended writes
# (docs/designs/unattended-write-permit.md, rows 7 and 13):
# `platform-agent/schedule/<stream>/...`. This name and every name below it are
# kept for them: a profile task with no unattended permit for the stream is
# refused there (`ScheduleBranchRefused`), and the broker puts no reserved
# auto-merge label on a proposal whose head branch is there
# (`schedule_label_refusal`). No gate accepts the unattended permit yet, so
# today every profile task is refused.
SCHEDULE_BRANCH_NAMESPACE = AGENT_BRANCH_PREFIX + "schedule"
# A schedule's report stream, the `<stream>` of that name: the schedule's own
# name, a label as the credential's verifiers hold it (`task_credential._is_label`):
# lower-case letters, digits and hyphens, a letter or a digit at each end, 63
# characters at most. Row 7 asks for a check of the stream name's characters
# and names no set; this is the set that the mint and the verifiers hold a
# stream to.
SCHEDULE_STREAM_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Why `schedule_label_refusal` holds a label back, as the label verbs answer it.
SCHEDULE_HEAD_LABEL_REASON = (
    f"the proposal's head branch is under {SCHEDULE_BRANCH_NAMESPACE}, a schedule's "
    "branches, which get no auto-merge label"
)
SCHEDULE_HEAD_UNREAD_REASON = (
    "the forge named no head branch for the proposal, so whether it is a schedule's "
    "cannot be established"
)
# Why `unattended_write_codeowners_refusal` refuses, one text for each cause.
UNATTENDED_WRITE_CODEOWNERS_KIND_REFUSAL = (
    "the broker has no CODEOWNERS path for this kind of forge, so whether a CODEOWNERS "
    "file of the repository names the install's forge login cannot be established"
)
UNATTENDED_WRITE_CODEOWNERS_LOGIN_REFUSAL = (
    "the install's forge login is empty or is not a name that this rule can compare with a "
    "CODEOWNERS file, so whether a CODEOWNERS file of the repository names it cannot be established"
)
UNATTENDED_WRITE_CODEOWNERS_UNREAD_REFUSAL = (
    "{path} could not be read, so whether it names the install's forge login cannot be established"
)
UNATTENDED_WRITE_CODEOWNERS_CHARACTER_REFUSAL = (
    "{path} has a character outside ASCII in a line that is no comment, so whether it names "
    "the install's forge login cannot be established"
)
UNATTENDED_WRITE_CODEOWNERS_NAMED_REFUSAL = (
    "{path} names the install's forge login, and a repository whose CODEOWNERS names "
    "that login takes no unattended write"
)
# The proposal rule of an unattended write (`unattended_write_proposal_refusal`,
# `VcsBroker.require_unattended_proposal_states`). The verbs that it reads a
# proposal for, and the field of the request that names the proposal of each:
UNATTENDED_WRITE_PUBLISH_VERB = "publish"
UNATTENDED_WRITE_PROPOSAL_UPDATE_VERB = "proposal-update"
UNATTENDED_WRITE_PROPOSAL_VERBS = (UNATTENDED_WRITE_PUBLISH_VERB, UNATTENDED_WRITE_PROPOSAL_UPDATE_VERB)
PROPOSAL_RULE_BRANCH_FIELD = "branch"
PROPOSAL_RULE_NUMBER_FIELD = "number"
# The keys of an adapter's answers (`Forge.branch_proposals`,
# `Forge.proposal_armed_states`), and the states of a row of the first one.
BRANCH_PROPOSALS_KEY = "proposals"
BRANCH_PROPOSAL_NUMBER_KEY = "number"
BRANCH_PROPOSAL_STATE_KEY = "state"
BRANCH_PROPOSAL_STATES = ("open", "closed")
PROPOSAL_LABELS_KEY = "labels"
PROPOSAL_APPROVING_REVIEW_KEY = "approvingReview"
PROPOSAL_AUTO_MERGE_KEY = "autoMerge"
PROPOSAL_MERGE_QUEUE_KEY = "mergeQueue"
# Why the rule refuses, one text for each cause.
UNATTENDED_WRITE_PROPOSAL_APPROVED_REFUSAL = (
    "proposal #{number} has an approving review, and an unattended write changes no "
    "proposal that a person approved"
)
UNATTENDED_WRITE_PROPOSAL_LABELLED_REFUSAL = (
    "proposal #{number} carries the reserved auto-merge label {label}, and an unattended "
    "write changes no proposal that carries one"
)
UNATTENDED_WRITE_PROPOSAL_AUTO_MERGE_REFUSAL = (
    "proposal #{number} is armed by the forge's own auto-merge, and an unattended write "
    "changes no proposal that is armed to merge"
)
UNATTENDED_WRITE_PROPOSAL_MERGE_QUEUE_REFUSAL = (
    "proposal #{number} is in the forge's merge queue, and an unattended write changes no "
    "proposal that is armed to merge"
)
UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL = (
    "the forge's answer on the states of proposal #{number} has not the expected form, so "
    "whether a person holds the proposal cannot be established"
)
UNATTENDED_WRITE_PROPOSALS_UNREAD_REFUSAL = (
    "the forge's answer on the proposals of {branch} has not the expected form, so whether "
    "a person holds one of them cannot be established"
)
UNATTENDED_WRITE_PROPOSAL_VERB_REFUSAL = (
    "{verb} is not a write that the proposal rule of an unattended write reads a proposal "
    "for, so it is refused"
)
# A login that the CODEOWNERS rule can compare with a file, once its marking
# is gone: only the characters of a name. An empty login, an account id in
# braces (the login on one kind of forge), an email and a name with a space
# are none.
_CODEOWNERS_LOGIN = re.compile(r"[A-Za-z0-9._/-]+")
# The characters of a name in a CODEOWNERS file, as the rule reads it: the
# login stands in a line as a whole name where none of these is directly in
# front of it or behind it.
CODEOWNERS_NAME_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/")
# What starts a mention of a user in a CODEOWNERS file.
CODEOWNERS_MENTION_MARK = "@"
# The name characters that a forge can leave out of a mention when they end
# it: a forge that finds a mention by a pattern ends the name in front of
# one of these where no other character of a name follows it.
CODEOWNERS_NAME_END_CHARACTERS = frozenset("./")
CODEOWNERS_NAME_INNER_CHARACTERS = CODEOWNERS_NAME_CHARACTERS - CODEOWNERS_NAME_END_CHARACTERS
# What a line of a CODEOWNERS file can hold for the rule to compare it:
# printable ASCII, a tab and a carriage return.
CODEOWNERS_LINE_CHARACTERS = frozenset(map(chr, range(0x20, 0x7F))) | {"\t", "\r"}
# The one character that ends a line of a CODEOWNERS file for the rule, and
# the carriage return that can stand in front of it.
CODEOWNERS_LINE_END = "\n"
CODEOWNERS_CARRIAGE_RETURN = "\r"
# What starts a comment line of a CODEOWNERS file, as its first character.
CODEOWNERS_COMMENT_MARK = "#"
# What can end a line for a reader other than the rule: a carriage return and
# each other line break character. A line that starts with the comment mark
# and holds one of them, but for a carriage return at its end, is read as
# each other line: the part behind it can be a line of its own for a forge.
CODEOWNERS_OTHER_LINE_ENDS = frozenset("\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
# A byte order mark, which the rule takes off the start of the text.
CODEOWNERS_BYTE_ORDER_MARK = "\ufeff"
# What escapes the next character of a line; the rule takes each one out.
CODEOWNERS_ESCAPE = "\\"
# What a head still starts with, once `refs/heads/` is gone, when the forge
# named a ref that is no branch (a pull ref, a tag).
FULL_REF_PREFIX = "refs/"
# The neutral proposal state a forge reports once a proposal has merged
# (`providers/*/translate.py` maps every forge's spelling to it).
MERGED_PROPOSAL_STATE = "merged"
# The neutral state for a proposal closed without a merge, the same adapters'
# spelling.
CLOSED_PROPOSAL_STATE = "closed"

# The neutral state of a proposal still open, the same adapters' spelling.
OPEN_PROPOSAL_STATE = "open"
# The verb that answers the kept listing of the install's open proposals, its
# one optional field, the longest age that field may name (a week), and the
# refusal of a broker that keeps no listing.
PROPOSAL_LISTING_VERB = "proposal-listing"
PROPOSAL_LISTING_MAX_AGE_FIELD = "maxAge"
# The field that names the one repository a `proposal-listing` request asks for.
PROPOSAL_LISTING_REPOSITORY_FIELD = "repository"
PROPOSAL_LISTING_MAX_AGE_SECONDS = 7 * 24 * 3600
PROPOSAL_LISTING_UNAVAILABLE_CODE = "PROPOSAL_LISTING_UNAVAILABLE"
PROPOSAL_LISTING_UNAVAILABLE_STATUS = 503
# What the refusal says: the broker's role keeps no listing, or the install
# has it off (`switch` is the environment variable that turns it on or off).
PROPOSAL_LISTING_NOT_KEPT_MESSAGE = "the listing of open proposals is not kept on this broker"
PROPOSAL_LISTING_OFF_MESSAGE = (
    "the listing of open proposals is off on this install "
    "({switch} is off, or unset on an install where neither the readings sweep nor the incident count runs), "
    "so no open proposals are listed and nothing is refreshed"
)
# The `detail` of the off refusal alone, and what it starts with. A broker
# that keeps no listing for another reason (one not active yet) sends none, so
# a reader can tell the install's choice from a broker that cannot answer.
PROPOSAL_LISTING_OFF_DETAIL_PREFIX = "the listing is off"
PROPOSAL_LISTING_OFF_DETAIL = PROPOSAL_LISTING_OFF_DETAIL_PREFIX + " ({switch})"

# `proposal-claim`'s forge check: the proposal the claim names must have been
# created at most CLAIM_WINDOW_SECONDS ago, the life of the claim token the
# HTTP layer minted with the `proposal-create` answer, and at most
# CLAIM_CLOCK_SKEW_SECONDS in the future, the room the forge's clock gets. The
# title it answers is cut at CLAIM_TITLE_MAX characters.
CLAIM_WINDOW_SECONDS = 900
CLAIM_CLOCK_SKEW_SECONDS = 60
CLAIM_TITLE_MAX = 300
# The states `proposal-claim` accepts. Merged as well as open: a repository
# whose own workflow merges the fix seconds after it opens (the
# `kube-agents:auto-merge` label) can merge it before the hook presents the
# token, and a refused claim writes no post-merge record, so the one fix the
# check exists to guard went unverified (#6947). Closed without a merge stays
# refused.
CLAIM_STATES = frozenset({OPEN_PROPOSAL_STATE, MERGED_PROPOSAL_STATE})
# The forge failures `proposal-claim` asks again once: the two refusals the
# provider layer reads as the forge's own trouble (`providers/errors.py`), the
# set the agent side's `forge.TRANSIENT_CODES` retries reads on. The claim
# token is spent before the check, so without this one 502 loses the claim.
CLAIM_TRANSIENT_CODES = frozenset({UNAVAILABLE.code, UNRECOGNISED.code})
# A forge's timestamp spells UTC as `Z`, which `fromisoformat` reads as an
# offset only from Python 3.11.
ISO_UTC_SUFFIX = "Z"
ISO_UTC_OFFSET = "+00:00"

# How many of a branch's proposals `branch-delete` reads. It needs all of them:
# the one that carried the tip, and every other, since a branch any of them
# shows a person proposed from is not this install's to delete. A history the
# forge answers as truncated is therefore refused rather than judged on its
# first page. A spent agent branch carries one or two, but a flow with a fixed
# name -- one per workload, reused on every alert -- adds one per round, so the
# page is the largest a forge serves in one call, and it is still one call.
PROPOSAL_HISTORY_ON_A_BRANCH = MAX_PAGE_SIZE

# A repository's role, as the broker's ConfigMap lists it, first match wins:
# `project` is in `project_repos`, whatever else it is in; `managed` is in
# `managed_repos`; `context` is in `context_repos`; `unregistered` is in none
# (`snapshot` also reads an unreadable list as unregistered).
# `snapshot` and `clone` read it here to choose the credential a clone
# presents. A project repository's clone presents the read-only credential,
# after the HTTP layer has admitted the caller (`project_read_refusal` in
# credential_proxy.py). `clone` fails closed when the lists can't be read.
ROLE_MANAGED = "managed"
ROLE_CONTEXT = "context"
ROLE_PROJECT = "project"
ROLE_UNREGISTERED = "unregistered"

# An empty `credential.helper` in the per-invocation config layer clears every
# helper git read before it, the URL-scoped ones of the global file included.
# `snapshot` puts it on every clone that must not ride the ambient write
# credential: a context repository's, and an unregistered one's.
HELPER_CLEARED = (CREDENTIAL_HELPER_KEY, "")

# What a git call carries when its working directory is a bare repository of
# the broker's own (the snapshot clone, the `contains` scratch repository). It
# names the repository: under `safe.bareRepository=explicit`, the default from
# Git 3.0, git does not take a bare repository from the working directory. A
# named repository also gets no ownership check (`safe.directory`) from git;
# the broker makes each of these directories itself, in the same request.
GIT_DIR_IS_CWD = "--git-dir=."

# Where `snapshot` puts its two files inside its scratch directory: the bare
# clone, and the tar `git archive` writes. The tar goes to a file and not to
# stdout, because the git runner cuts stdout at its output ceiling.
SNAPSHOT_CLONE_DIR = "repository.git"
SNAPSHOT_ARCHIVE_FILE = "snapshot.tar"
# What a snapshot answer says about history: a tar carries none.
SNAPSHOT_HISTORY = "none"
# The most `paths` one snapshot request may name. Each is one argv entry.
MAX_SNAPSHOT_PATHS = 256
# How often the snapshot clone's size is measured while it runs.
CLONE_WATCH_SECONDS = 0.5
#: `revision-contains`'s ancestor: a full or abbreviated SHA-1 commit id (the scratch repository is SHA-1).
ANCESTOR_RE = re.compile(r"^[0-9a-f]{7,40}$")
#: git's words, across server versions, for a fetch of a revision the remote does not have.
MISSING_REVISION_MARKERS = ("not our ref", "couldn't find remote ref", "unadvertised object", "no such remote ref",
                            "did not send all necessary objects")
# A path entry, and all of them joined: well under the kernel's limits on one
# argument (128 KiB) and on a command line, so git always starts.
MAX_SNAPSHOT_PATH_BYTES = 4096
MAX_SNAPSHOT_PATHS_BYTES = 64 << 10
# A full object ID, SHA-1 or SHA-256. `ref` names a branch or a tag:
# `clone --branch` takes no revision, so one is refused by name rather than
# left to fail as a git error.
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.IGNORECASE)
# The ref namespaces a `ref` is looked up in after the clone, in the order
# `clone --branch` itself prefers them.
SNAPSHOT_REF_NAMESPACES = ("refs/heads/", "refs/tags/")
# What `git archive` prints when a path names nothing in the tree.
PATHSPEC_NO_MATCH = "did not match any files"
# What `publish` answers for an answer of its branch read that the runner cut
# short.
REF_LIST_NOT_COMPLETE = "the list of refs is not complete"
# What `snapshot` writes into its bare clone's `info/attributes`, the file
# that outranks every `.gitattributes` in the tree, before `git archive` runs.
# Each attribute named here makes `archive` write something other than the
# committed bytes, and some make it far larger: `export-subst` expands every
# `$Format:%B$` to the whole commit message, `ident` grows each `$Id$` about
# twelve times, `working-tree-encoding` can make text four times larger, and
# `text` adds a CR to each line. With them unset the tar holds the files as
# they were committed, and the size measured before the archive holds.
# `export-ignore` is unset too: it leaves files out of the tar with no sign,
# and a caller would read a partial tree as the whole one.
SNAPSHOT_ATTRIBUTES_FILE = Path("info") / "attributes"
SNAPSHOT_ATTRIBUTES = "* -export-subst -export-ignore -ident -text -working-tree-encoding -filter\n"
# What `git ls-tree` prints for each entry of the revision `snapshot` measures:
# the mode, the size (`-` for a tree or a submodule) and the path, NUL-ended.
SNAPSHOT_LISTING_FORMAT = "--format=%(objectmode) %(objectsize) %(path)"
# The tree entry modes the measure reads: a symbolic link's blob is its
# target, which goes in the tar header and not after it, and a tree or a
# submodule is a directory entry whose name ends in `/`.
GIT_MODE_SYMLINK = "120000"
GIT_MODE_TREE = "040000"
GIT_MODES_DIRECTORY = frozenset({GIT_MODE_TREE, "160000"})
# The tar `git archive` writes, as the measure counts it: one 512-byte header
# for each entry and the data padded to 512; a pax header (a header block and
# its padded record) for a name or a link target longer than the 100 bytes the
# ustar field holds, with the record's own length, key and newline counted
# generously; the pax header with the commit ID at the start; two zero blocks
# at the end, and the whole padded to a 20-block record.
TAR_BLOCK_BYTES = 512
TAR_NAME_FIELD_BYTES = 100
TAR_PAX_RECORD_OVERHEAD_BYTES = 32
TAR_GLOBAL_HEADER_BYTES = 2 * TAR_BLOCK_BYTES
TAR_END_BYTES = 2 * TAR_BLOCK_BYTES
TAR_RECORD_BYTES = 20 * TAR_BLOCK_BYTES
# A tree over the snapshot ceiling is refused with its entries one level
# below what was asked (the top level, or each of `paths`), each with what its
# own tar would measure, so a caller can ask again for parts that fit. Past
# this many entries the refusal carries none: a reply of that size is a cost
# of its own, and a caller cannot ask for that many parts anyway.
MAX_SNAPSHOT_ENTRIES = 4096
SNAPSHOT_ENTRY_TREE = "tree"
SNAPSHOT_ENTRY_BLOB = "blob"
# The git runner decodes `ls-tree` with replacement, so a name that is not
# UTF-8 is listed with U+FFFD and names nothing when a caller asks for it.
# Such an entry carries SNAPSHOT_ENTRY_UNNAMED, saying why, so a caller lists
# it as not read and does not ask for it; its directory, asked for, still
# holds it. A name that holds U+FFFD itself is marked too: it is then not
# read, never read as something else.
SNAPSHOT_ENTRY_UNNAMED = "unnamed"
SNAPSHOT_UNNAMED_REASON = "its name is not UTF-8, so the broker's listing could not name it to ask for"
REPLACEMENT_CHARACTER = "\ufffd"
# Each entry also counts the files under it a manifest reader reads, so a
# caller can leave out a part of vendored archives or images without asking
# for it. A link with such a name counts too, so the caller still sees it (and
# can say it skipped it); a tree or a submodule does not.
SNAPSHOT_MANIFEST_SUFFIXES = (".yaml", ".yml", ".json")

# What git prints when the remote answered the delete and said no for good: a
# hook, branch rule or ruleset (`[remote rejected] <ref> (... declined)`), a
# remote that forbids deletes (`... prohibited`), or a credential without the
# right to push (`denied`, HTTP 403). Every run gets the same answer, so it is
# refused as DELETE_REFUSED rather than left to GIT_FAILED, which callers
# retry. Only those reasons: receive-pack also answers a lock race or a
# backend fault as `[remote rejected] <ref> (failed to lock)` and the like,
# and a second attempt clears those.
_REMOTE_REFUSED = re.compile(
    r"\[remote rejected\] [^\n]*\([^)\n]*(declined|prohibited|denied)[^)\n]*\)"
    r"|returned error: 403|Permission to \S+ denied"
)


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        LOGGER.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default
    if value <= 0:
        LOGGER.warning("%s=%r is not positive; using %d", name, raw, default)
        return default
    return value


def max_bundle_bytes() -> int:
    """The publish ceiling, readable before a broker exists.

    The HTTP layer in front of these routes has its own body limit, and it has
    to be sized from this number or the smaller of the two is what actually
    refuses -- at a size no error code names and no document advertises. It
    reads the ceiling here rather than restating it.
    """
    return _positive_int(MAX_BUNDLE_BYTES_ENV, DEFAULT_MAX_BUNDLE_BYTES)


# How `VcsBroker._scratch` names a directory, and the one grammar that reads
# it back: the kind is a word, then this process's pid, then its counter.
SCRATCH_NAME_FORMAT = "{kind}-{pid}-{sequence}"
SCRATCH_NAME_RE = re.compile(r"^(?P<kind>[a-z]+)-(?P<pid>\d+)-(?P<sequence>\d+)$")
# The bundle a clone writes or a publish reads lives inside the verb's scratch
# tree, named after it, so the tree's removal, at the verb's end, at start or
# by the reclaimer, takes the bundle with it; a sibling under the root would
# outlive a broker killed mid-verb, and nothing lists siblings.
SCRATCH_BUNDLE_SUFFIX = ".bundle"


def _remove_tree(path: Path) -> None:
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


_AUTOMATION_MARKING = re.compile(r"\[[^\]]*\]$")


def _as_pull_request(agent_forge: Any, proposal: Mapping[str, Any]) -> Any:
    """A translated proposal as `forge.PullRequest`, the fields its ownership test reads.

    The same mapping `forge.ForgeProvider.list_open_prs` makes from the same
    neutral proposal: `source` is the head ref, `sourceRepo` the repository it
    lives in (empty for a deleted fork, which reads as not ours).
    """
    return agent_forge.PullRequest(
        number=int(proposal.get("number") or 0),
        head_ref=str(proposal.get("source") or ""),
        author=str(proposal.get("author") or ""),
        head_repo=str(proposal.get("sourceRepo") or ""),
    )


def _revision_of_ref(listing: str, ref: str) -> str:
    """The revision of the line of an `ls-remote` answer whose name is exactly `ref`, or "".

    `ls-remote` matches a pattern against the tail of each ref name, so the
    answer can hold more than one line.
    """
    for line in (listing or "").split("\n"):
        revision, _, name = line.partition("\t")
        if name.strip() == ref:
            return revision.strip()
    return ""


def _short_ref(branch: str) -> str:
    """`refs/heads/x` and `heads/x` name the branch `x`; compare them as `x`."""
    short = branch.strip()
    for prefix in _SHORT_REF_PREFIXES:
        if short.startswith(prefix):
            return short[len(prefix):]
    return short


def _base_branch_missing(repo: str, base: str) -> WorkspaceError:
    return WorkspaceError(
        f"{repo} has no branch {base}, the base branch this install is "
        "configured with. Proposals onto this repository can only target that "
        "branch, so it has to exist on the remote first.",
        status=409,
        code="BASE_BRANCH_MISSING",
    )


def _repository_lists_unavailable() -> WorkspaceError:
    return WorkspaceError(
        "the repository lists could not be read",
        status=503,
        code="REPOSITORY_LISTS_UNAVAILABLE",
    )


def _repository_not_managed() -> WorkspaceError:
    return WorkspaceError(
        "this repository is not one the agent manages; register it in the gitops-state ConfigMap first",
        status=403,
        code="REPOSITORY_NOT_MANAGED",
    )


#: What git prints when the server refused the credential it presented. With
#: prompts off it asks for a username; older paths name the status.
_GIT_CREDENTIAL_REFUSED = (
    "could not read Username for 'https://",
    "returned error: 401",
    "Authentication failed",
)


def _git_refused_credential(stderr: Any) -> bool:
    """Whether a failed git call's output says the server refused the credential."""
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr or "")
    return any(marker in text for marker in _GIT_CREDENTIAL_REFUSED)


def _git_refusal(forge: Forge, repo: str, stderr: Any, verb: str) -> WorkspaceError | None:
    """The forge's own answer to a git call that its server refused, or None.

    For a forge whose git refusal means more than "the token is not valid"
    (`git_refused`). Only the forge's own text goes back: git's output can
    carry the remote URL, so none of it does. Every other forge, and every
    other failure, keeps the caller's own handling. git asks for a username
    when the helper has no token too -- a Secret that is not there yet, or an
    empty file -- so the credential is read first, and that case is
    FORGE_CREDENTIAL_UNAVAILABLE, not the forge's refusal.
    """
    # Read as an optional member: a caller may hand in any object with the
    # forge's shape, and one without the member has no text of its own.
    text = getattr(forge, "git_refused", "")
    if not text or not _git_refused_credential(stderr):
        return None
    forge.credential.headers(repo)
    LOGGER.warning("git refused the %s credential for a %s call", forge.name, verb)
    return WorkspaceError(text, status=401, code="FORGE_UNAUTHENTICATED")


def _once_more_if_transient(what: str, call: Callable[[], Any]) -> Any:
    """`call()`, asked once more when the forge's failure is in CLAIM_TRANSIENT_CODES.

    A second failure, or any other refusal, is raised as the forge gave it.
    """
    try:
        return call()
    except WorkspaceError as error:
        if error.fields.get("code") not in CLAIM_TRANSIENT_CODES:
            raise
        LOGGER.warning("proposal-claim: %s failed with %s; retrying once", what, error.fields.get("code"))
    return call()


def _age_seconds(created: Any, now: datetime) -> float | None:
    """Seconds since a forge's `created` timestamp, or None when it cannot be read."""
    try:
        when = datetime.fromisoformat(str(created).replace(ISO_UTC_SUFFIX, ISO_UTC_OFFSET))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return (now - when).total_seconds()


# A GKE cluster as the fleet audit names it, `<project>/<location>/<name>`,
# each part as GKE allows it, so none can reach gcloud as a flag.
_GKE_CLUSTER = re.compile(r"([a-z][a-z0-9-]{4,28}[a-z0-9])/([a-z]+-[a-z]+[0-9]+(?:-[a-z0-9]+)?)/([a-z](?:[-a-z0-9]{0,38}[a-z0-9])?)")
_KUBERNETES_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


def _gke_cluster(name: str) -> tuple[str, str, str] | None:
    match = _GKE_CLUSTER.fullmatch(name)
    return (match[1], match[2], match[3]) if match else None


def _reserved_labels_on(proposal: Mapping[str, Any]) -> list[str]:
    """The reserved auto-merge labels a proposal carries, in their own spelling."""
    names = {str(label).casefold() for label in proposal.get("labels") or []}
    return [label for label in automerge_eligibility.RESERVED_LABELS if label.casefold() in names]


def _risk_labels_on(proposal: Mapping[str, Any]) -> list[str]:
    """All `risk:*` labels a proposal carries, preserving exact forge spellings."""
    found: list[str] = []
    for raw in proposal.get("labels") or []:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if name.casefold().startswith(risk_classifier.RISK_LABEL_PREFIX) and name not in found:
            found.append(name)
    return found


def _extract_expected_head_sha(payload: Mapping[str, Any]) -> str:
    """Validate optional `expected_head_sha` / `expectedRevision` pinned by caller."""
    raw = payload.get("expected_head_sha")
    if raw is None:
        raw = payload.get("expectedRevision")
    if raw is None or raw == "":
        return ""
    return validate_revision(raw, "expected_head_sha")


_MAX_SUMMARY_REASONS = 10
_MAX_STATUS_DESC_LEN = 140
_MAX_STATUS_REASON_CODES = 4
_RISK_SHALLOW_FETCH_DEPTH = 64
_RISK_DEEPEN_STEP = 192
_MAX_PUBLISH_RISK_PROPOSALS = 3
_PUBLISH_SYNC_DELAYS: tuple[float, ...] = (0.5, 1.0)
_PACKAGING_UNSUPPORTED_CODES: frozenset[str] = frozenset(
    {
        "UNRENDERED_PACKAGE_OR_OVERLAY",
        "UNRENDERED_KUSTOMIZE",
        "UNRENDERED_TEMPLATE",
        "KUSTOMIZE_OVERLAY",
        "TERRAFORM_OR_HCL_CHANGE",
    }
)
RISK_VERDICT_STATUS_CONTEXT = "kube-agents/risk"
RISK_AUTOMERGE_STATUS_CONTEXT = "kube-agents/auto-merge"
_AUTOMERGE_SWITCH_ON = "on"
_INSTALL_MAX_RISK_OFF = "off"
# Why a green auto-merge status does not stand under a switch value that grants none.
AUTOMERGE_SWITCH_NOT_ON_REASON = "KUBEAGENTS_AUTOMERGE is {switch}, not on"
# Why none stands while the install's ceiling is unset; `automation_rules.decide_risk`'s words.
INSTALL_MAX_RISK_OFF_REASON = f"{automation_rules.INSTALL_MAX_RISK_ENV} disables risk-based auto-merge"
# Why none stands on a proposal the recipe checks refuse and the risk rules did not judge again.
AUTOMERGE_NOT_REJUDGED_REASON = "the proposal was not judged eligible for risk-based auto-merge again"
# How `_risk_proposal_provenance` opens its last refusal, the only one reached
# by this credential's own open proposal from this repository.
OFF_BASE_BRANCH_REASON_PREFIX = "the proposal does not target the repository's base branch"
# Why no auto-merge label is granted when the recipe check could not read the proposal's files, or
# read a file it cannot use at a path a recipe can match.
RECIPE_CHECK_NOT_READ_REASON = (
    "the recipe check could not read the proposal's files, so no risk-based auto-merge label is given"
)
# How `_base_file` opens its reason when the read raised.
BASE_FILE_NOT_READ_PREFIX = "not read ("
# How much of a revision id a log line about the auto-merge status read carries.
_STATUS_LOG_REV_CHARS = 12


def _is_packaging_unsupported(verdict: risk_classifier.ClassificationResult) -> bool:
    """Return True when `unknown` comes solely from unrendered packaging, overlay, or IaC files."""
    return (
        verdict.risk_level == risk_classifier.RISK_UNKNOWN
        and not verdict.supported
        and bool(verdict.reasons)
        and all(r.code in _PACKAGING_UNSUPPORTED_CODES for r in verdict.reasons)
    )


def _format_risk_status_description(
    verdict: risk_classifier.ClassificationResult,
    base_rev: str,
    *,
    prefix: str = "",
) -> str:
    """Format a commit-status description citing risk axes, base revision, and reason codes."""
    codes: list[str] = []
    for item in verdict.reasons:
        if item.code and item.code not in codes:
            codes.append(item.code)
        if len(codes) >= _MAX_STATUS_REASON_CODES:
            break
    base_short = base_rev[:12] if base_rev else "unknown"
    code_part = f" [{','.join(codes)}]" if codes else ""
    level_part = "unsupported" if _is_packaging_unsupported(verdict) else f"risk:{verdict.risk_level}"
    text = (
        f"{prefix}{level_part} ({verdict.disruptiveness}, {verdict.revertability}) "
        f"base:{base_short}{code_part}"
    )
    return text[:_MAX_STATUS_DESC_LEN]


def _decision_memory_automerge_holdback(dm_out: Mapping[str, Any] | None) -> str | None:
    """Return a holdback reason when OKF findings carry a warn/block verdict, else None."""
    if not isinstance(dm_out, Mapping):
        return None
    verdict = str(dm_out.get("verdict") or "")
    if verdict not in DECISION_MEMORY_HOLDBACK_VERDICTS:
        return None
    findings = dm_out.get("findings") or []
    ids = [
        str(f.get("id") or "").strip()
        for f in findings
        if isinstance(f, Mapping)
        and str(f.get("severity") or "") in DECISION_MEMORY_HOLDBACK_VERDICTS
        and str(f.get("id") or "").strip()
    ]
    if ids:
        shown = ", ".join(ids[:_MAX_DM_HOLDBACK_IDS])
        extra = len(ids) - _MAX_DM_HOLDBACK_IDS
        suffix = f" (+{extra} more)" if extra > 0 else ""
        return f"Decision Memory {verdict} finding ({shown}{suffix}) requires human review before auto-merge"
    return f"Decision Memory {verdict} finding requires human review before auto-merge"


def _risk_summary_payload(risk_res: Mapping[str, Any]) -> dict[str, Any]:
    """Concise 4-axis risk classification and auto-merge summary for write responses."""
    reasons = risk_res.get("reasons")
    if not isinstance(reasons, list):
        cls_dict = risk_res.get("classification")
        reasons = cls_dict.get("reasons") if isinstance(cls_dict, Mapping) else []
    top_reasons = list(reasons[:_MAX_SUMMARY_REASONS]) if isinstance(reasons, list) else []
    return {
        "number": risk_res.get("number"),
        "sourceRevision": risk_res.get("sourceRevision", ""),
        "stale_base": bool(risk_res.get("stale_base", False)),
        "risk_level": risk_res.get("risk_level"),
        "risk_label": risk_res.get("risk_label"),
        "blast_radius": risk_res.get("blast_radius"),
        "revertability": risk_res.get("revertability"),
        "disruptiveness": risk_res.get("disruptiveness"),
        "supported": bool(risk_res.get("supported", False)),
        "effective_changes": bool(risk_res.get("effective_changes", False)),
        "labelled": bool(risk_res.get("labelled", False)),
        "label": risk_res.get("label"),
        "reason": risk_res.get("reason", ""),
        "reasons": top_reasons,
    }


def _automerge_switch() -> str:
    """The install's KUBEAGENTS_AUTOMERGE in this process; "off" where the
    switch module is missing or fails."""
    try:
        from kubeagents_switches import (
            switch,
        )

        return switch("AUTOMERGE")
    except Exception:
        return "off"


def _login_key(login: str) -> str:
    """One spelling for two sources that mark an automation differently.

    A provider's translation strips the marking a forge puts on an automation's
    login before it emits an author; a transport's `whoami` reports whatever the
    credential store holds, marking and all. Compared raw, an install is a
    stranger to its own proposals.

    The marking is therefore not available to tell the two apart, and this
    folds `kube-agents[bot]` onto a human account spelled `kube-agents`: the
    `advance` ownership check above would read that person's open proposal as
    this install's. Getting it back needs the author's bot flag carried through
    `proposal-list`, which no forge in the protocol emits today. The failure is
    permissive and it takes a human registering the install's own App name on
    the same forge, so it is recorded rather than guarded -- guessing from the
    spelling is how the comparison broke in the first place.
    """
    return _AUTOMATION_MARKING.sub("", (login or "").strip()).casefold()


def is_switch_branch(name: str, state: str, kind: str, environment: str) -> bool:
    """Whether `name` is, as a whole name, a switch branch of `state`, `kind` and `environment`.

    The whole name, with its stamp of 14 digits: an environment can hold `-`,
    so a prefix for `dev` would also match a branch for `dev-eu`.
    """
    head = SWITCH_BRANCH_HEAD.format(state=state, kind=kind, environment=environment)
    return re.fullmatch(re.escape(head) + SWITCH_BRANCH_STAMP_PATTERN, name) is not None


def switch_run_request(payload: Any) -> tuple[str, str, str, str]:
    """The repository, kind, environment and state of a switch run request, or a refusal.

    The one place that reads the request. It holds exactly SWITCH_RUN_FIELDS,
    each a text: a known fix kind, an environment name in the form of the
    rules file, and the state `on` or `off`. The refusal names a field and
    repeats no value of the request.
    """

    def refused(why: str) -> WorkspaceError:
        return WorkspaceError(
            f"a switch run {why}", status=SWITCH_RUN_REQUEST_STATUS, code=SWITCH_RUN_REQUEST_CODE
        )

    names = ", ".join(SWITCH_RUN_FIELD_NAMES)
    if not isinstance(payload, dict) or set(payload) != SWITCH_RUN_FIELDS:
        raise refused(f"takes exactly these fields: {names}")
    if not all(isinstance(payload[field], str) for field in SWITCH_RUN_FIELD_NAMES):
        raise refused(f"takes a text for each of these fields: {names}")
    repo, kind, environment, state = (payload[field] for field in SWITCH_RUN_FIELD_NAMES)
    if not repo.strip():
        raise refused("needs a repository in `repo`")
    if kind not in automation_rules.KNOWN_FIX_TYPES:
        raise refused("needs a known fix kind in `kind`")
    if not SWITCH_ENVIRONMENT_RE.fullmatch(environment):
        raise refused("needs an environment name of the rules file in `environment`")
    if state not in SWITCH_OPPOSITE_STATE:
        raise refused(f"needs {SWITCH_STATE_ON} or {SWITCH_STATE_OFF} in `state`")
    return repo, kind, environment, state


class ProposalOpenedNotDraft(WorkspaceError):
    """Draft mode is on and the forge opened the proposal ready for review.

    A refusal for a write that landed: `created` is the forge's answer to the
    create. Its own type so the HTTP layer can record the proposal for the
    task that opened it and write its audit line before answering the 409.
    """

    created: Any = None


class ProposalNotOurs(WorkspaceError):
    """A profile caller's write names a proposal or branch this install does not own.

    Raised by `VcsBroker.require_agent_proposal`, which the credential
    proxy calls for the profile role alone; the HTTP layer answers it 403 under
    its own rule. Its own type so that layer can tell an ownership refusal from
    a forge fault, which keeps the forge's own status.
    `VcsBroker.require_unattended_proposal_states` raises it too, for a branch
    name that is no bare branch name, and raises the subclass
    `ProposalStateRefused` for its own refusals.
    """

    code = "PROPOSAL_NOT_OURS"

    def __init__(self, message: str) -> None:
        super().__init__(message, status=403, code=self.code)


class ProfileLabelsRefused(ProposalNotOurs):
    """A profile caller's proposal-update carries a label edit.

    Refused whoever owns the proposal: labels are where a person holds or
    approves a change, so a worker that can edit them on its own proposal can
    lift a hold or add an approval. The HTTP layer answers it under its own
    rule, apart from the ownership one.
    """

    code = "PROFILE_LABELS_FORBIDDEN"


class ScheduleBranchRefused(ProposalNotOurs):
    """A profile caller's write names a branch kept for a schedule's unattended writes.

    `SCHEDULE_BRANCH_NAMESPACE` and every name below it
    (docs/designs/unattended-write-permit.md, row 7). Its own code, so the log
    and the caller can tell it from the ownership refusal. `what` names what
    the write touches there: the branch, a proposal's head branch, or a
    proposal's target.
    """

    code = "SCHEDULE_BRANCH_RESERVED"

    def __init__(self, what: str) -> None:
        super().__init__(
            f"{what} is under {SCHEDULE_BRANCH_NAMESPACE}, the branches of a schedule's "
            "unattended writes; this task's credential carries no unattended permit for them."
        )


class ProposalStateRefused(ProposalNotOurs):
    """An unattended write names a proposal that a person holds, or whose state was not read.

    The proposal rule of an unattended `publish` or `proposal-update`
    (docs/designs/unattended-write-permit.md, row 8): a proposal that has an
    approving review, carries a reserved auto-merge label, or is armed by the
    forge's own auto-merge or merge queue, and a state that the forge did not
    give. Its own code, so the caller can tell it from the ownership refusal.
    A forge call that failed is no such refusal: it keeps the forge's own
    status. Its message says which state refused the write.

    `VcsBroker.require_unattended_proposal_states` raises it, also for an
    adapter's `ProposalStateUnread`, so the caller gets one class for a
    proposal that a person holds and for a state that was not read. It raises
    it also for a verb that the rule reads no proposal for.
    """

    code = "PROPOSAL_STATE_REFUSED"


def schedule_branch_reserved(ref: str) -> bool:
    """Whether a ref names `SCHEDULE_BRANCH_NAMESPACE` or a branch below it.

    Judged on the ref's normal form (docs/designs/unattended-write-permit.md,
    row 7): a leading `refs/heads/` is removed, letter case is folded, and an
    empty part (`//`) or a `.` part is dropped, so no other spelling of a
    schedule's branch falls outside. A name with `..` counts as reserved,
    because nothing says which branch it names.
    """
    name = short_branch(ref.strip()).casefold()
    if ".." in name:
        return True
    name = "/".join(part for part in name.split("/") if part and part != ".")
    return name == SCHEDULE_BRANCH_NAMESPACE or name.startswith(SCHEDULE_BRANCH_NAMESPACE + "/")


def under_schedule_stream(ref: Any, stream: Any) -> bool:
    """Whether a ref names a branch under `SCHEDULE_BRANCH_NAMESPACE/<stream>/`.

    The half of row 7 that admits (docs/designs/unattended-write-permit.md):
    an unattended write of the schedule whose report stream is `stream`
    reaches these branches and no other. The row's normal form: one leading
    `refs/heads/` is removed, a ref with `..` is under no prefix, and `stream`
    is held to `SCHEDULE_STREAM_NAME_RE`.

    Every doubt answers False. The name is compared as written, letter case
    included. A ref with white space around it, with an empty part (`//`) or
    a `.` part, or with nothing below the stream is under no prefix, and so
    is one that still has a ref prefix in front after the one `refs/heads/`
    (`refs/heads/` again, `heads/`, `refs/tags/`). Every ref this admits is
    one that `schedule_branch_reserved` reserves.

    Two things are the caller's. True for `refs/heads/<name>` answers for the
    branch `<name>`: `publish` pushes `refs/heads/<text>` with the text as
    given, so a verb that writes the text asks with the bare name, as
    `_canonical_branch` returns it. And the characters of the name below the
    stream are not checked here: `validate_branch` holds a request's branch
    name to them, and a proposal's head branch is the name the forge gives.

    Nothing calls this yet. The gate does not read the unattended permit
    (`credential_proxy.profile_vcs_refusal`); the change that makes the gate
    read the permit asks this for the branch of a `publish` and for the head
    branch of a proposal, with the stream of the task's trigger.
    """
    if not isinstance(ref, str) or not isinstance(stream, str):
        return False
    if SCHEDULE_STREAM_NAME_RE.fullmatch(stream) is None:
        return False
    if ref != ref.strip() or ".." in ref:
        return False
    stream_prefix = f"{SCHEDULE_BRANCH_NAMESPACE}/{stream}/"
    branch = short_branch(ref)
    if not branch.startswith(stream_prefix):
        return False
    return all(part not in ("", ".") for part in branch[len(stream_prefix):].split("/"))


def schedule_label_refusal(proposal: Mapping[str, Any]) -> str | None:
    """Why a proposal gets no reserved auto-merge label for its head branch, or None.

    Rule (a) of row 13 of docs/designs/unattended-write-permit.md: none on a
    proposal whose head branch is a schedule's, and none where the forge's own
    read of the proposal names no head branch: no name, or a ref that is no
    branch (`refs/pull/7/head`). `proposal` is that read.
    """
    head = proposal.get("source")
    name = short_branch(head.strip()) if isinstance(head, str) else ""
    if not name or name.startswith(FULL_REF_PREFIX):
        return SCHEDULE_HEAD_UNREAD_REASON
    if schedule_branch_reserved(head):
        return SCHEDULE_HEAD_LABEL_REASON
    return None


def _codeowners_line_names(line: str, key: str) -> bool:
    """Whether `key` stands in `line` as a whole name: no name character is
    directly in front of it or behind it. Behind an `@`, a `.` or a `/` that
    no letter, digit, `_` or `-` follows ends the name too. A plain search,
    with no pattern."""
    start = line.find(key)
    while start != -1:
        end = start + len(key)
        front, behind = line[start - 1 : start], line[end : end + 1]
        if front not in CODEOWNERS_NAME_CHARACTERS:
            if behind not in CODEOWNERS_NAME_CHARACTERS:
                return True
            if (
                front == CODEOWNERS_MENTION_MARK
                and behind in CODEOWNERS_NAME_END_CHARACTERS
                and line[end + 1 : end + 2] not in CODEOWNERS_NAME_INNER_CHARACTERS
            ):
                return True
        start = line.find(key, start + 1)
    return False


def _codeowners_text_refusal(text: str, key: str) -> str | None:
    """The refusal text for what the lines of one CODEOWNERS file hold, or None.

    `key` is the login as `_login_key` spells it. The lines are read as
    `unattended_write_codeowners_refusal` says.
    """
    if text.startswith(CODEOWNERS_BYTE_ORDER_MARK):
        text = text[len(CODEOWNERS_BYTE_ORDER_MARK) :]
    for line in text.split(CODEOWNERS_LINE_END):
        if line.startswith(CODEOWNERS_COMMENT_MARK) and CODEOWNERS_OTHER_LINE_ENDS.isdisjoint(line.removesuffix(CODEOWNERS_CARRIAGE_RETURN)):
            continue
        if not CODEOWNERS_LINE_CHARACTERS.issuperset(line):
            return UNATTENDED_WRITE_CODEOWNERS_CHARACTER_REFUSAL
        folded = line.lower()
        if any(_codeowners_line_names(form, key) for form in (folded.replace(CODEOWNERS_ESCAPE, ""), folded)):
            return UNATTENDED_WRITE_CODEOWNERS_NAMED_REFUSAL
    return None


def unattended_write_codeowners_refusal(
    forge: Any, login: Any, read_file: Callable[[str], str | None]
) -> str | None:
    """Why a repository takes no unattended write for what its CODEOWNERS files name, or None.

    Row 13 of docs/designs/unattended-write-permit.md: the forge login of the
    install is no code owner of a repository that takes unattended writes.
    This is the rule that refuses unattended writes to a repository whose
    CODEOWNERS names that login.

    `forge` is the forge of the repository. Its class must be exactly one of
    the adapters of this image (`providers.AVAILABLE`), as
    `credential_proxy.unattended_write_forge_refusal` asks: a stub of the
    registry, a subclass and a stand-in are refused. This function compares
    the class by identity, and that test comes first: this reads no
    attribute of an object of another class. The paths that this reads are
    the `codeowners_paths` of that class, not of the object: a tuple of
    texts that is not empty. `login` is the login that the install's
    credential acts as.

    `read_file` reads one path of the repository. It returns the text of the
    file, decoded as strict UTF-8. It returns None only where it has shown
    that no file is at the path. It raises for each other answer: no access,
    a failed clone, a file over its size limit, text that is no UTF-8. It
    reads the ref from which the forge takes the file for a proposal onto the
    base of the write; the caller knows that ref.

    How a file is read. One byte order mark at the start of the text is taken
    off. The text is split into lines at a line feed only. A comment line is
    a line whose first character is `#`; each other line is read, and so is
    a `#` line that holds another line break character (a carriage return
    that is not at its end, a form feed and the like), because the part
    behind it can be a line of its own for a forge.

    A line names the login where the login stands in it as a whole name,
    with an `@` in front or with none. For that, the line is put in ASCII
    lower case, and the login is spelled as `_login_key` spells it (lower
    case, with a marking such as `[bot]` taken off). A whole name has no name
    character (a letter, a digit, `.`, `_`, `-`, `/`) directly in front of it
    or behind it. So `@x`, `x`, `@X`, `@x[bot]` and `@x:random(1)` name the
    login `x`, and `@x-admin`, `@org/x`, `@x/team` and `@x.dev` do not.
    Behind an `@`, a `.` or a `/` that no letter, digit, `_` or `-` follows
    ends the name too: `@x.`, `@x/` and `@x./y` name `x`, because a forge
    that finds a mention by a pattern ends the name in front of such a
    character. The line is compared two times: with each backslash taken
    out, and as it stands, where a backslash is no name character. So
    `@x\\y` names `x`, and so does a name with a backslash inside it. No
    pattern runs on the text of a file. Each path of the forge is read, not
    only the first file that the forge would use. No file at each path
    passes.

    It refuses where it cannot say: a forge with no paths here, a login
    outside `[A-Za-z0-9._/-]` (an empty login, an account id in braces), a
    read that raises, an answer that is no text, and a line that is no
    comment line and has a character outside printable ASCII, a tab and a
    carriage return. A forge can fold a letter outside ASCII onto an ASCII
    letter, and the rule does not know each such fold.

    What it does not read: a team or a group is not compared (`@org/team`,
    and a group with no `/` where a forge has one), because the file does not
    name the members; a role (`@@maintainer` on one kind of forge) is not
    compared; an email is not compared, because the broker has no email of
    its account. It refuses more, and never less, in three forms: a name
    behind a `#` later in a line counts; a name in a line with a blank in
    front of its `#` counts; the local part and the domain of an email count
    where they are the login.

    Nothing calls this yet. The gate does not read the unattended permit
    (`credential_proxy.profile_vcs_refusal`), so no credential reaches a write
    under it; the change that makes the gate read the permit asks this for
    the repository that the write names, with a reader for that ref.
    """
    forge_class = type(forge)
    if not any(forge_class is cls for cls in AVAILABLE):
        return UNATTENDED_WRITE_CODEOWNERS_KIND_REFUSAL
    paths = forge_class.codeowners_paths
    if (
        not isinstance(paths, tuple)
        or not paths
        or not all(isinstance(path, str) and path for path in paths)
    ):
        return UNATTENDED_WRITE_CODEOWNERS_KIND_REFUSAL
    spelled = _AUTOMATION_MARKING.sub("", login.strip()) if isinstance(login, str) else ""
    if not _CODEOWNERS_LOGIN.fullmatch(spelled):
        return UNATTENDED_WRITE_CODEOWNERS_LOGIN_REFUSAL
    key = _login_key(login)
    for path in paths:
        try:
            text = read_file(path)
        except Exception:
            return UNATTENDED_WRITE_CODEOWNERS_UNREAD_REFUSAL.format(path=path)
        if text is None:
            continue
        if not isinstance(text, str):
            return UNATTENDED_WRITE_CODEOWNERS_UNREAD_REFUSAL.format(path=path)
        refusal = _codeowners_text_refusal(text, key)
        if refusal is not None:
            return refusal.format(path=path)
    return None


def unattended_write_proposal_refusal(number: int, states: Any) -> str | None:
    """Why an unattended write changes no proposal `number`, or None.

    Row 8 of docs/designs/unattended-write-permit.md: the broker refuses an
    unattended `publish` or `proposal-update` for a proposal that has an
    approving review, carries a reserved auto-merge label, or is armed by the
    forge's own auto-merge or merge queue, and it refuses when it cannot read
    one of these states.

    `states` is the answer of the adapter's `Forge.proposal_armed_states` for
    the proposal. The rule reads it as that contract says: a dict with all
    four keys; `labels` a list of texts; each of the three others exactly True
    or False. An answer of another form is "not read" and refuses, also when
    one of its states refuses by itself: a mapping that is no plain dict, a
    list or a text of a subclass, and a label that is the forge's own label
    object and no text. The reserved labels are the ones of
    `automerge_eligibility.RESERVED_LABELS`, compared as `_reserved_labels_on`
    compares them (in any letter case), with white space around a label taken
    off first. With more than one cause, the text names the first one in the
    order of the row.
    """
    if type(states) is not dict:
        return UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL.format(number=number)
    labels = states.get(PROPOSAL_LABELS_KEY)
    flags = [states.get(key) for key in (PROPOSAL_APPROVING_REVIEW_KEY, PROPOSAL_AUTO_MERGE_KEY, PROPOSAL_MERGE_QUEUE_KEY)]
    if (
        type(labels) is not list
        or not all(type(label) is str for label in labels)
        or not all(flag is True or flag is False for flag in flags)
    ):
        return UNATTENDED_WRITE_PROPOSAL_UNREAD_REFUSAL.format(number=number)
    approved, auto_merge, merge_queue = flags
    if approved:
        return UNATTENDED_WRITE_PROPOSAL_APPROVED_REFUSAL.format(number=number)
    reserved = _reserved_labels_on({PROPOSAL_LABELS_KEY: [label.strip() for label in labels]})
    if reserved:
        return UNATTENDED_WRITE_PROPOSAL_LABELLED_REFUSAL.format(number=number, label=reserved[0])
    if auto_merge:
        return UNATTENDED_WRITE_PROPOSAL_AUTO_MERGE_REFUSAL.format(number=number)
    if merge_queue:
        return UNATTENDED_WRITE_PROPOSAL_MERGE_QUEUE_REFUSAL.format(number=number)
    return None


def _branch_proposal_numbers(answer: Any) -> list[int] | None:
    """The numbers of the rows of an adapter's `Forge.branch_proposals` answer.

    None for an answer of another form than the contract's: no plain dict, no
    list of rows, a row that is no plain dict, or a row that has no whole
    number above zero or no state of `BRANCH_PROPOSAL_STATES`. An empty list
    is an answer: the branch has no proposal. A number that two rows have is
    given one time.
    """
    rows = answer.get(BRANCH_PROPOSALS_KEY) if type(answer) is dict else None
    if type(rows) is not list:
        return None
    numbers: list[int] = []
    for row in rows:
        if type(row) is not dict:
            return None
        number = row.get(BRANCH_PROPOSAL_NUMBER_KEY)
        if type(number) is not int or number <= 0 or row.get(BRANCH_PROPOSAL_STATE_KEY) not in BRANCH_PROPOSAL_STATES:
            return None
        if number not in numbers:
            numbers.append(number)
    return numbers


def _canonical_branch(value: Any, field: str) -> str:
    """A profile caller's branch name, refused unless it is already the short name.

    `validate_branch` first (so `owner:branch` is refused, a colon being no
    branch character), then `_short_ref` must leave it unchanged: `publish`
    pushes `refs/heads/<name>` with the name as given, so a check made on the
    shortened name would judge one branch and write another.
    """
    try:
        name = validate_branch(value, field)
    except WorkspaceError as refused:
        raise ProposalNotOurs(
            f"{refused} -- a profile task names a branch of this repository, bare."
        ) from refused
    if _short_ref(name) != name:
        raise ProposalNotOurs(
            f"{field} {name!r} is not a bare branch name; a profile task names "
            f"{_short_ref(name)!r} as itself."
        )
    return name


def _padded(size: int, unit: int) -> int:
    """``size`` rounded up to a whole number of ``unit``."""
    return -(-size // unit) * unit


def _pax_bytes(length: int) -> int:
    """What a pax header for a value of ``length`` bytes adds, or 0 when none is needed."""
    if length <= TAR_NAME_FIELD_BYTES:
        return 0
    return TAR_BLOCK_BYTES + _padded(length + TAR_PAX_RECORD_OVERHEAD_BYTES, TAR_BLOCK_BYTES)


def _tar_bytes(listing: str) -> int:
    """The size of the tar `git archive` writes for ``listing``, a little over and never under.

    ``listing`` is `git ls-tree -r -t -z` in `SNAPSHOT_LISTING_FORMAT`. Every
    path is counted, so a blob named at a thousand paths is counted a thousand
    times, as the tar holds it. An entry `export-ignore` drops is counted too.
    """
    total = TAR_GLOBAL_HEADER_BYTES
    for entry in listing.split("\0"):
        if not entry:
            continue
        mode, size, path = entry.split(" ", 2)
        name_bytes = len(path.encode("utf-8"))
        if mode in GIT_MODES_DIRECTORY:
            name_bytes += 1
        total += TAR_BLOCK_BYTES + _pax_bytes(name_bytes)
        if mode == GIT_MODE_SYMLINK:
            total += _pax_bytes(int(size))
        elif mode not in GIT_MODES_DIRECTORY:
            total += _padded(int(size), TAR_BLOCK_BYTES)
    return _padded(total + TAR_END_BYTES, TAR_RECORD_BYTES)


def _snapshot_entries(listing: str, paths: list[str]) -> list[dict[str, Any]] | None:
    """The entries one level below what a snapshot asked for, each with its own measure.

    ``listing`` is the one `_measure_snapshot` read. With no ``paths`` the
    entries are the top level of the tree; with ``paths``, the children of
    each asked directory, and an asked file as itself. Each entry is a `tree`
    or a `blob` (a link or a submodule counts as a blob: there is nothing
    under it to ask for) with ``manifests``, its count of files and links named
    `*.yaml`, `*.yml` or `*.json`, and ``bytes``: what `_tar_bytes` measures for a
    snapshot of that entry alone, its parent directories included, as `ls-tree`
    lists them and `archive` writes them. So a snapshot of the entry is refused
    exactly when ``bytes`` is over the ceiling. An entry whose own name did not
    decode also carries `SNAPSHOT_ENTRY_UNNAMED`. None past `MAX_SNAPSHOT_ENTRIES`.
    """
    entries = [entry for entry in listing.split("\0") if entry]
    directories = {
        path: entry
        for entry in entries
        for mode, _size, path in [entry.split(" ", 2)]
        if mode == GIT_MODE_TREE
    }
    grouped: dict[str, list[str]] = {}
    trees: set[str] = set()
    manifests: dict[str, int] = {}
    for entry in entries:
        mode, _size, path = entry.split(" ", 2)
        scope = next((asked for asked in paths if path == asked or path.startswith(asked + "/")), None)
        if scope is None and paths:
            continue  # a parent directory of an asked path
        if path == scope:
            if mode == GIT_MODE_TREE:
                continue
            child = path
        else:
            rest = path[len(scope) + 1:] if scope else path
            head, _, below = rest.partition("/")
            child = f"{scope}/{head}" if scope else head
            if below or mode == GIT_MODE_TREE:
                trees.add(child)
        grouped.setdefault(child, []).append(entry)
        manifests[child] = manifests.get(child, 0) + (
            mode not in GIT_MODES_DIRECTORY and path.lower().endswith(SNAPSHOT_MANIFEST_SUFFIXES)
        )
        if len(grouped) > MAX_SNAPSHOT_ENTRIES:
            return None
    answer = []
    for child, own in sorted(grouped.items()):
        parts = child.split("/")
        parents = [directories["/".join(parts[:depth])] for depth in range(1, len(parts))
                   if "/".join(parts[:depth]) in directories]
        listed = {
            "path": child,
            "type": SNAPSHOT_ENTRY_TREE if child in trees else SNAPSHOT_ENTRY_BLOB,
            "manifests": manifests[child],
            "bytes": _tar_bytes("\0".join(parents + own)),
        }
        if REPLACEMENT_CHARACTER in child.rpartition("/")[2]:
            listed[SNAPSHOT_ENTRY_UNNAMED] = SNAPSHOT_UNNAMED_REASON
        answer.append(listed)
    return answer


def holds_stored_token(forge: Forge) -> bool:
    """Whether ``forge`` presents a stored token rather than a minted one.

    A brokered credential is minted per repository and installed for git by
    the CLI, so the broker's own clones of a managed repository ride it
    ambiently. A forge whose credential is neither brokered nor absent has
    nothing ambient behind it, and its clones carry the credential themselves.
    """
    credential = getattr(forge, "credential", None)
    return credential is not None and not isinstance(credential, (BrokeredCredential, NoCredential))


def warn_without_read_token(forge: Forge, credential: Any, where: str) -> None:
    """Say why a context repository's clone presents no credential.

    Only for a forge whose stored token can write: it offers a read-only
    token only through the `read-token` key, and without one the
    clone reads a public repository and a private one refuses it. The log line
    is the operator's only sign of which half is wrong.
    """
    if not isinstance(credential, NoCredential) or not holds_stored_token(forge):
        return
    if not getattr(forge, "read_token_path", ""):
        # The forges file came from an operator older than the read token, so
        # no change to the Secret can help until the operator is upgraded.
        LOGGER.warning(
            "%s role=context: the broker's config names no readTokenPath for the "
            "%s forge (an operator older than the read-only token rendered it), so "
            "the clone presents none; a private repository will refuse it",
            where, forge.name,
        )
        return
    LOGGER.warning(
        "%s role=context: the %s forge has no usable read-only token (key %s in "
        "its credentials Secret: missing, unreadable, empty, or not one line of "
        "printable ASCII) and its stored token can write, so the clone presents "
        "none; a private repository will refuse it",
        where, forge.name, FORGE_READ_TOKEN_KEY,
    )


def _tree_bytes(root: Path, stop_past: int) -> int:
    """The bytes of the files under ``root``, counted until the total passes ``stop_past``."""
    total = 0
    for directory, _subdirs, filenames in os.walk(root):
        for filename in filenames:
            try:
                total += os.lstat(os.path.join(directory, filename)).st_size
            except OSError:
                continue
            if total > stop_past:
                return total
    return total


def _snapshot_max_bytes(raw: Any) -> int | None:
    """`maxBytes` of a snapshot request: the bytes the caller unpacks at most, or None.

    A caller that unpacks under a bound of its own sends it, so that a tree
    whose files pass that bound is refused here, with the entries a caller can
    ask for one by one, rather than served and then refused by the caller with
    none. It is compared with the files' own bytes, as the caller counts them,
    not with the tar's measure, which the install's ceiling bounds.
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise WorkspaceError("maxBytes must be a whole number of bytes, 0 or more")
    return raw


def _unpacked_bytes(listing: str) -> int:
    """The bytes the regular files in ``listing`` unpack to: a symbolic link or a directory has none."""
    total = 0
    for entry in listing.split("\0"):
        if not entry:
            continue
        mode, size, _ = entry.split(" ", 2)
        if mode != GIT_MODE_SYMLINK and mode not in GIT_MODES_DIRECTORY:
            total += int(size)
    return total


def _snapshot_paths(raw: Any) -> list[str]:
    """`paths` of a snapshot request: literal repository-relative names, or none.

    Each is checked with `validate_path`:
    no absolute path, no `.` or `..` segment, no `.git` segment, no control
    character.
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise WorkspaceError("paths must be a non-empty list of repository-relative paths")
    if len(raw) > MAX_SNAPSHOT_PATHS:
        raise WorkspaceError(f"paths names more than {MAX_SNAPSHOT_PATHS} entries")
    paths = [validate_path(path) for path in raw]
    # Checked here, before the clone: the names end up on git's command line,
    # where the kernel refuses an argument or a total past its limits.
    if any(len(path.encode()) > MAX_SNAPSHOT_PATH_BYTES for path in paths):
        raise WorkspaceError(f"a path in `paths` is longer than {MAX_SNAPSHOT_PATH_BYTES} bytes")
    if sum(len(path.encode()) + 1 for path in paths) > MAX_SNAPSHOT_PATHS_BYTES:
        raise WorkspaceError(f"`paths` is longer than {MAX_SNAPSHOT_PATHS_BYTES} bytes in total")
    return paths


class Binding:
    """One request's forge, repository, transport and git runner.

    Resolution answers two questions at once -- which forge, and which
    repository of it -- and everything after that needs a third and a fourth:
    how to reach its API, and what git needs on its behalf. Bundling them means
    the verbs below read as version control rather than as wiring, and it is
    the only place that touches a credential at all. The broker does not know
    whether making one current means minting a token or doing nothing.
    """

    def __init__(
        self,
        forge: Forge,
        repo: str,
        transport: Callable[[], Transport],
        git: Callable,
    ):
        self.forge = forge
        self.repo = repo
        self.git = git
        # Built on the first call rather than up front. A verb this forge does
        # not serve refuses before anything is constructed for it, so the
        # answer names the missing verb rather than the transport that was
        # never going to be used.
        self._transport = transport
        self._built: Transport | None = None
        self._ready = False

    def ensure(self) -> None:
        """Make the credential current, once per request, before it is spent.

        Before rather than after a failure. A token that expired while the pod
        was idle surfaces from inside the broker's own clone as
        `Authentication failed`, which reaches the caller as a clone failure and
        reads like the repository is gone.
        """
        if not self._ready:
            self.forge.credential.ensure(self.repo)
            self._ready = True

    def transport(self) -> Transport:
        if self._built is None:
            self._built = self._transport()
        return self._built

    def api(self, method: str, path: str, **kwargs: Any) -> Any:
        self.ensure()
        return self.refused_drops(lambda: self.transport().api(method, path, **kwargs))

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> Any:
        """One request to the forge's GraphQL endpoint, on the credential made current first."""
        self.ensure()
        return self.refused_drops(lambda: self.transport().graphql(query, variables))

    def whoami(self) -> str:
        """The credential's login, on the credential made current first.

        The forge answers first (`Forge.whoami`): a configured identity, or a
        lookup of its own for a token that cannot call the current-user
        route. None from it means the transport's route, as before. An empty
        login from a forge that declares `identity_required` raises
        `IdentityUnknown`, so that every ownership check refuses instead of
        reading "" as "do not compare".
        """
        self.ensure()
        login = self.forge.whoami(self.api)
        if login is None:
            login = self.refused_drops(lambda: self.transport().whoami())
        if not login and self.forge.identity_required:
            raise IdentityUnknown(self.forge.name)
        return login

    def refused_drops(self, call: Callable[[], Any]) -> Any:
        """Run `call`; on a 401, the credential drops a token it cached, so the next call mints anew."""
        try:
            return call()
        except WorkspaceError as refused:
            if refused.status == 401:
                invalidate = getattr(self.forge.credential, "invalidate", None)
                if invalidate is not None:
                    invalidate(self.repo)
            raise

    def stamp(self, result: dict[str, Any]) -> dict[str, Any]:
        result.update({"forge": self.forge.name, "repo": self.repo})
        return result


class VcsBroker:
    """The verbs, each one request long.

    `scratch_root` is on the broker's own volume. Nothing under it outlives a
    request, which is what makes these routes stateless to their callers: there
    is no handle to leak, no tree to collide with another caller's, and no
    cleanup an interrupted client can skip.
    """

    def __init__(
        self,
        scratch_root: str | Path,
        git_runner: Callable[..., subprocess.CompletedProcess],
        cli_runner: Callable[..., subprocess.CompletedProcess] | None = None,
        refresh: Callable[[str, str], None] | None = None,
        base_branch: str | None = None,
        http_timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        http_max_bytes: int = DEFAULT_HTTP_MAX_BYTES,
        http_opener: Callable[..., Any] | None = None,
        request_deadline: Callable[[], float | None] | None = None,
        pinned_bases: Mapping[tuple[str, str], str] | None = None,
        tls_refusal: Callable[[str], WorkspaceError | None] | None = None,
        mint_write: Callable[[str, str], str] | None = None,
        drop_write: Callable[[str], None] | None = None,
        mint: Callable[[str, str], str] | None = None,
        repository_role: Callable[[Forge, str], str] | None = None,
        bare_name_fallback: Callable[[Any, tuple[Forge, ...]], tuple[str, str, str] | str | None] | None = None,
        cluster_read: Callable[[list[str], str], tuple[int, str, str]] | None = None,
        cluster_exclusions: scope_exclude.Exclusions | None = None,
        automerge_switch: Callable[[], str] | None = None,
        auto_label_risk: bool = False,
        on_decision_memory_check: Callable[[str], None] | None = None,
        allowed_commit_emails: Callable[[str, str], frozenset[str]] | None = None,
        track_record_reader: Callable[[str, str], tuple[int, int] | tuple[int, int, int] | None] | None = None,
        budget: forge_budget.ForgeBudget | None = None,
    ) -> None:
        self.scratch_root = Path(scratch_root)
        # The one count of forge API calls (`forge_budget`). Every transport
        # this broker builds is counted by it; None counts nothing.
        self.forge_budget = budget
        # The kept listings of the install's open proposals
        # (`proposal_listing.ProposalListing`), set by whoever starts the
        # refresh; None serves no `proposal-listing`.
        self.proposal_listings: Any = None
        # The environment variable that turns the listing on, set while the
        # listing is off; "" otherwise (`credential_proxy.start_proposal_listing`).
        self.proposal_listings_off: str = ""
        self.on_decision_memory_check = on_decision_memory_check
        self._allowed_commit_emails = allowed_commit_emails
        self._auto_label_risk = bool(auto_label_risk)
        self._track_record_reader = track_record_reader
        # Draft mode, per configured forge (`_draft_support_key`): the monotonic
        # time to ask again, whether it makes drafts, and whether "it does not"
        # was learned from a proposal it opened ready for review.
        self._draft_support: dict[tuple[str, tuple[str, ...]], tuple[float, bool, bool]] = {}
        self._draft_support_lock = threading.Lock()
        self._cluster_exclusions = (
            cluster_exclusions if cluster_exclusions is not None else scope_exclude.Exclusions()
        )
        # `(argv, kubeconfig context) -> (exit code, stdout, stderr)`: a gcloud
        # or kubectl read the broker runs on its own behalf, through the same
        # executor and cluster selection a caller's read takes. Only
        # `proposal-practice-label` uses it; None, it labels nothing.
        self._cluster_read = cluster_read
        # The install's KUBEAGENTS_AUTOMERGE, read in this process, never
        # taken from a caller.
        self._automerge_switch = automerge_switch or _automerge_switch
        # Which list of the broker's ConfigMap names `repo` on `forge`: one of
        # the ROLE_* values, or a raise when the lists cannot be read. Only
        # `snapshot` asks. None answers ROLE_UNREGISTERED for every repository,
        # so a broker built without it presents no credential on a snapshot.
        self._repository_role = repository_role
        # Where `snapshot` reads a bare name, asked before the registry with
        # the forges this broker built: a host-qualified name to resolve in
        # its place; or, for a name read from a host the forge table does not
        # hold, with no credential, the forge label, the repository and the
        # clone URL; or None, for the registry to resolve the name as given.
        self._bare_name_fallback = bare_name_fallback
        # git's output to the FORGE_TLS_UNTRUSTED refusal it stands for, or
        # None, for the git runs that read a failure themselves rather than
        # raising it. The broker hands its own, which names a forge's CA
        # Secret; without one, the shared reading names the cause alone.
        self._tls_refusal = tls_refusal or tls_refusal_default
        self.scratch_root.mkdir(parents=True, exist_ok=True)
        self._sweep_scratch()
        self._git_runner = git_runner
        self.base_branch = (base_branch or "").strip()
        # (forge host, path) -> the base every proposal onto that repository
        # must target (`_pinned_base`), as `parse_pinned_bases` keys it. Each
        # pinned branch is also one no write door may move, as `base_branch`
        # is, under the name it is stored by.
        self.pinned_bases = dict(pinned_bases or {})
        # A CLI transport needs the broker's credential environment but no
        # repository. When the caller does not separate the two, the git runner
        # serves both.
        # No timeout here on purpose: the runners are given one by whoever
        # built them, and a second number this class merely stored would read
        # like a bound it enforces.
        self._cli_runner = cli_runner or git_runner
        # The in-process transport has no runner to carry its bounds, so the
        # broker hands them over itself; `build_vcs_broker` passes the same
        # timeout and output ceiling the CLI runner enforces.
        self._http_timeout = http_timeout
        self._http_max_bytes = http_max_bytes
        self._http_opener = http_opener
        # The deadline of the request slot the calling thread holds: the bound
        # the CLI runner applies per request, which a per-call timeout is not.
        self._request_deadline = request_deadline
        self.max_clone_bytes = _positive_int(
            "CREDENTIAL_PROXY_MAX_CLONE_BYTES", DEFAULT_MAX_CLONE_BYTES
        )
        self.max_bundle_bytes = max_bundle_bytes()
        self.max_snapshot_bytes = _positive_int(MAX_SNAPSHOT_BYTES_ENV, DEFAULT_MAX_SNAPSHOT_BYTES)
        # The refresh operation is configuration in the sense that matters: it
        # is how this install performs a privileged act, and a forge decides
        # whether its credential strategy has any use for one.
        # `mint_write` is the second: the in-memory write token a forge with no
        # CLI behind it presents itself. `mint` is the third: the read-only
        # token a forge's `read_credential` presents for a context repository's
        # snapshot.
        self.registry = Registry(
            {"refresh": refresh, "mint_write": mint_write, "drop_write": drop_write, "mint": mint}
        )
        # Only the counter. Two requests share nothing else -- each gets its own
        # scratch directory and deletes it -- so serialising whole requests
        # would make a clone of one repository wait on a publish of another for
        # no property gained.
        self._sequence = 0
        self._sequence_lock = threading.Lock()
        # The scratch directories requests of this process hold right now.
        self._live: set[Path] = set()
        self._live_lock = threading.Lock()

    # ---- plumbing ------------------------------------------------------

    def _bind(self, payload: dict[str, Any]) -> Binding:
        forge, repo = self.registry.resolve(payload.get("repository"))
        return Binding(
            forge,
            repo,
            lambda: self._transport(forge, repo),
            self._git_for(forge, repo),
        )

    def _transport(self, forge: Forge, repo: str) -> Transport:
        """The transport the forge declared, constructed here and never there.

        A forge names what it needs; the broker owns everything about how the
        call is made -- the executable, the timeout, the output ceiling. A CLI
        forge gets the runner; an HTTP forge gets an in-process client bounded
        by the same numbers, presenting its credential's headers for `repo`.
        """
        # A broker built without a budget (a test that makes one piece by hand)
        # gets the transport uncounted, as `forge_budget.metered` gives it.
        return forge_budget.metered(getattr(self, "forge_budget", None), self._bare_transport(forge, repo), forge, repo)

    def _bare_transport(self, forge: Forge, repo: str) -> Transport:
        if forge.transport == "cli" and forge.cli:
            return CliTransport(
                self._cli_runner,
                forge.cli,
                forge.error_overrides,
                forge.cli_raw_read_args,
                headers_args=getattr(forge, "cli_headers_args", ()),
                quota_from_headers=getattr(forge, "quota_from_headers", None),
                resource_quota_from_headers=getattr(forge, "resource_quota_from_headers", None),
                whoami_route=getattr(forge, "cli_whoami_route", ""),
            )
        if forge.transport == "http" and forge.api_url:
            return HttpTransport(
                forge.api_url,
                lambda: forge.credential.headers(repo),
                forge.error_overrides,
                timeout=self._http_timeout,
                max_bytes=self._http_max_bytes,
                whoami_route=forge.whoami_route,
                whoami_graphql=getattr(forge, "whoami_graphql", ""),
                graphql_url=getattr(forge, "graphql_url", ""),
                opener=self._http_opener,
                outer_deadline=self._request_deadline,
                ca_file=forge.ca_file,
                ca_source=forge.ca_source,
                allow_http=(forge.scheme == "http"),
                quota_from_headers=getattr(forge, "quota_from_headers", None),
                resource_quota_from_headers=getattr(forge, "resource_quota_from_headers", None),
            )
        raise ForgeUnsupported(
            f"{forge.name} declares the {forge.transport!r} transport, which "
            "this broker does not build."
        )

    def credential_reach(self, forge: Forge) -> tuple[list[str], bool] | None:
        """What `forge`'s credential can reach, asked through its own transport.

        None when the forge cannot say. Raises what the transport raises; the
        caller decides what an unanswered question means.
        """
        return forge.reach(self._transport(forge, "").api)

    def _git_for(self, forge: Forge, repo: str) -> Callable[..., Any]:
        """A git runner carrying whatever config this forge needs on it.

        Per-invocation, not global. The broker already forces a config layer
        onto every git it runs; this adds to that layer for one forge's own
        invocations, so a credential belonging to one forge is not installed on
        every git in the process.
        """
        # Read per invocation, not at bind time: a minted credential holds no
        # token until the verb's `ensure` has run, and a token minted later
        # than the bind is the one git must present.
        runner = self._git_with(
            lambda: tuple(forge.credential.git_config(repo)), forge.scheme == "http"
        )

        def run(
            cwd: Path, *args: str, check: bool = True, stop: Callable[[], bool] | None = None, bare: bool = False
        ):
            try:
                return runner(cwd, *args, check=check, stop=stop, bare=bare)
            except subprocess.CalledProcessError as exc:
                # A forge whose git refusal means more than "the token is not
                # valid" says what it means. Only the forge's own text goes
                # back: git's output can carry the remote URL, so none of it
                # does. Every other forge keeps the generic git failure.
                refusal = _git_refusal(forge, repo, exc.stderr, args[0] if args else "git")
                if refusal is not None:
                    raise refusal from exc
                raise

        return run

    def _git_with(
        self, config: Callable[[], tuple[tuple[str, str], ...]], allow_http: bool
    ) -> Callable[..., Any]:
        """A git runner that puts `config()` on each invocation's config layer.

        `bare` says that `cwd` is a bare repository; the call then names it
        (`GIT_DIR_IS_CWD`).
        """

        def run(
            cwd: Path, *args: str, check: bool = True, stop: Callable[[], bool] | None = None, bare: bool = False
        ):
            extra: dict[str, Any] = {}
            if allow_http:
                extra["allow_http"] = True
            if stop is not None:
                extra["stop"] = stop
            named = (GIT_DIR_IS_CWD,) if bare else ()
            return self._git_runner(["git", *named, *args], cwd, check, config(), **extra)

        return run

    def _scratch_names(self) -> list[Path]:
        """The scratch directories under the root, by the name `_scratch`
        mints; nothing else under it is this broker's to remove."""
        try:
            entries = list(self.scratch_root.iterdir())
        except OSError:
            return []
        return [
            entry
            for entry in entries
            if SCRATCH_NAME_RE.match(entry.name) and entry.is_dir() and not entry.is_symlink()
        ]

    def _sweep_scratch(self) -> None:
        """Remove every scratch tree under the root at construction. Nothing
        under it outlives a request, so whatever is there was left by a
        process that died mid-request; the emptyDir outlives the container,
        and a restarted container's broker gets the dead one's pid, so the
        name cannot tell its own trees from the dead one's, and at start it
        has none."""
        found = self._scratch_names()
        for path in found:
            _remove_tree(path)
        if found:
            LOGGER.info("version control start: removed %d orphaned scratch tree(s)", len(found))

    def reclaim_orphan_scratch(self) -> int:
        """Remove the scratch trees no request of this process holds: a
        reclaimer for the broker's resource watermark gate. After the start
        sweep only this process's names exist, so this finds a tree only
        when a request of this process left one behind without reaching its
        cleanup. The live set alone decides: `_scratch` records a directory
        as in flight before it creates it, so a tree minted while this walks
        the root is already in the set, where a snapshot of the sequence
        counter taken before the listing would call it an orphan. Returns how
        many this call removed: a tree whose request finished between the
        listing and its turn is gone already, by that request's own cleanup,
        and is not relief."""
        removed = 0
        for path in self._scratch_names():
            # Not in flight and gone: the request's cleanup took it (the tree
            # goes before the path leaves the live set), not this walk.
            if self._in_flight(path) or not path.exists():
                continue
            _remove_tree(path)
            removed += not path.exists()
        return removed

    def _in_flight(self, path: Path) -> bool:
        with self._live_lock:
            return path in self._live

    def _discard_scratch(self, path: Path) -> None:
        """A request's end: the tree goes, then the directory is no longer in
        flight. In that order, so `reclaim_orphan_scratch` on the sampler
        thread never finds entries on disk for a path the live set has let go
        and removes them as its own."""
        _remove_tree(path)
        with self._live_lock:
            self._live.discard(path)

    def _scratch(self, kind: str) -> Path:
        """A fresh directory under the broker's root.

        Named from a counter rather than from anything the caller sent. A
        directory named after a repository is a directory two requests for the
        same repository collide in, and the name is also a place a caller-chosen
        string would reach the filesystem. Recorded as in flight until the
        request removes it, so `reclaim_orphan_scratch` leaves it alone.
        """
        with self._sequence_lock:
            self._sequence += 1
            sequence = self._sequence
        path = self.scratch_root / SCRATCH_NAME_FORMAT.format(kind=kind, pid=os.getpid(), sequence=sequence)
        assert SCRATCH_NAME_RE.match(path.name), path.name
        with self._live_lock:
            self._live.add(path)
        if path.exists():
            _remove_tree(path)
        path.mkdir(parents=True)
        return path

    def _enforce_ceiling(
        self, root: Path, repo: str, remedy: str = "Name a `branch` to fetch one line of development."
    ) -> None:
        if _tree_bytes(root, self.max_clone_bytes) > self.max_clone_bytes:
            raise self._clone_too_large(repo, remedy)

    def _clone_too_large(self, repo: str, remedy: str) -> WorkspaceError:
        return WorkspaceError(
            f"{repo} is larger than the {self.max_clone_bytes}-byte "
            f"ceiling for a broker-side clone. {remedy}",
            status=413,
            code="CLONE_TOO_LARGE",
        )

    @staticmethod
    def _default_branch(git: Callable, root: Path) -> str:
        result = git(
            root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD",
            check=False,
        )
        ref = (result.stdout or "").strip()
        if result.returncode == 0 and ref:
            return ref.split("/", 1)[1] if ref.startswith("origin/") else ref
        local = git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
        return (local.stdout or "").strip() or "main"

    def _pinned_base(self, forge: Forge, repo: str) -> str | None:
        """The branch every proposal onto `repo` must target, or None.

        `repo` is the forge's own reading of the request, which names no host,
        so it is matched on the host the forge lists first, its canonical one,
        which is the host every pin is keyed on. A request spelled with another
        of the forge's hosts is the same repository; the same path on another
        forge is not.
        """
        return pinned_base(self.pinned_bases, forge.hosts[0] if forge.hosts else "", repo)

    def _refuse_off_base(self, forge: Forge, repo: str, target: Any) -> str | None:
        """Refuse a proposal target that is not `repo`'s pinned base.

        Request-only, so it runs before a credential is made current or the
        forge is called. Compared exactly once a `refs/heads/` prefix is gone.
        `Main` is another branch, because git branch names are case-sensitive,
        and so is `heads/main`. The base goes in the message because the
        sandbox client keeps only the error text and the code.

        Answers the bare base when the target is it, so the caller sends the
        forge that name rather than the spelling it was given; None when
        nothing is pinned for `repo`.
        """
        base = self._pinned_base(forge, repo)
        if base is None:
            return None
        target = short_branch(validate_branch(target, "target"))
        if target != base:
            raise WorkspaceError(
                f"{repo} takes proposals onto {base} only, the base branch this "
                f"install is configured with, and {target} is not it. Use {base} "
                "as the target.",
                status=409,
                code="TARGET_NOT_BASE",
            )
        return base

    # ---- repository verbs ----------------------------------------------

    def capabilities(self, payload: dict[str, Any]) -> dict[str, Any]:
        """What this install can do with this repository, before anything is spent.

        Answered without making a credential current or touching the network. A
        caller that discovers the gap by failing halfway through a publish has
        already written the revision it cannot deliver.

        `baseBranch` is the repository's pinned base, or None when this install
        pins none for it. It is the read a caller with no clone uses to learn
        which branch its proposals must target.

        `writeMode` is the install's write mode (:func:`write_mode`), so a caller
        learns that branch and proposal writes are refused before it clones.
        `writeModeDetail` says why when that `none` comes from a value that is
        neither mode, as the broker's refusal does.
        """
        mode, raw = write_mode()
        detail = write_mode_detail(raw)
        try:
            forge, repo = self.registry.resolve(payload.get("repository"))
        except ForgeUnsupported as exc:
            return {
                "forge": None,
                "repo": None,
                "proposalNoun": None,
                "verbs": [],
                "missing": [str(exc)],
                "baseBranch": None,
                "writeMode": mode,
                **({"writeModeDetail": detail} if detail else {}),
            }
        answer = forge.capabilities(repo)
        answer["baseBranch"] = self._pinned_base(forge, repo)
        answer["writeMode"] = mode
        if detail:
            answer["writeModeDetail"] = detail
        return answer

    def clone(self, payload: dict[str, Any], held_to: frozenset[str] | None = None) -> dict[str, Any]:
        """The repository's history, as a bundle, with nothing left behind.

        The tree is removed before the response is composed rather than on a
        later `close`, because there is no later: these routes hold no state, so
        a caller that dies mid-request costs the broker nothing.

        There is no `depth`, and this is a property of the transport rather than
        an omission. `git bundle create` in a shallow repository succeeds and
        writes a bundle whose boundary revisions name parents the bundle does
        not carry; cloning it fails with "remote did not send all necessary
        objects". Naming a `branch` makes the broker's own clone single-branch,
        which is what the clone ceiling measures. It does not make the bundle
        smaller: the bundle holds `HEAD` and one branch either way, the named
        one, else the pinned base, else the remote's default. Nothing in a
        request brings that history under the bundle ceiling, so
        `BUNDLE_TOO_LARGE` names the setting that raises it.

        With no `branch` named, a repository with a pinned base is checked out
        on that base rather than on the remote's default: the copy is what a
        proposal is cut from, and the base is the only target the proposal
        will be accepted onto. A pinned base the remote does not have is
        refused by name, asked of the remote before anything is cloned.
        `baseBranch` in the answer is the pinned base, or None.

        `held_to` is the set of repository roles that the dispatcher admits
        the caller for. The role that is read here is held to that set
        (`_clone_role`).
        """
        bound = self._bind(payload)
        base = self._pinned_base(bound.forge, bound.repo)
        branch = payload.get("branch")
        branch = validate_branch(branch) if branch is not None else None
        if payload.get("depth") is not None:
            raise WorkspaceError(
                "history is transferred as a bundle, which cannot carry a "
                "shallow boundary. Name a `branch` to fetch one line of "
                "development instead."
            )
        role = self._clone_role(bound, held_to)
        if role == ROLE_PROJECT:
            # The HTTP layer admitted the planner (project_read_refusal); a
            # project repository is read on its read-only credential, and the
            # managed one is never made current for it.
            git = self._read_only_git(bound, "clone")
        else:
            bound.ensure()
            git = bound.git

        root = self._scratch("clone")
        bundle = root / f"{root.name}{SCRATCH_BUNDLE_SUFFIX}"
        try:
            url = bound.forge.clone_url(bound.repo)
            if branch is None and base is not None:
                # Asked before the clone, which would fetch the whole
                # repository only to be thrown away. A remote that could not
                # be asked falls through to the check after the clone.
                probe = git(
                    root, "ls-remote", "--exit-code", "--heads", url,
                    f"refs/heads/{base}", check=False,
                )
                if probe.returncode == LS_REMOTE_NO_MATCH_EXIT_CODE:
                    raise _base_branch_missing(bound.repo, base)
            argv = ["clone", "--quiet", "--no-recurse-submodules"]
            if branch is not None:
                argv += ["--single-branch", "--branch", branch]
            argv += [url, "."]
            git(root, *argv)
            self._enforce_ceiling(root, bound.repo)
            if branch is None and base is not None:
                present = git(
                    root, "rev-parse", "--verify", "--quiet",
                    f"refs/remotes/origin/{base}", check=False,
                )
                if present.returncode != 0:
                    raise _base_branch_missing(bound.repo, base)
                branch = base
            if branch is None:
                branch = self._default_branch(git, root)
            git(root, "checkout", "--force", "-B", branch, f"origin/{branch}")
            head = git(root, "rev-parse", "HEAD").stdout.strip()
            # `HEAD` as well as the branch, and not redundantly: a bundle
            # written from a named branch alone carries no HEAD ref, and a clone
            # from it lands with an unborn HEAD and nothing checked out. The
            # reader then holds a repository whose log says it has no revisions.
            git(root, "bundle", "create", str(bundle), "HEAD", branch)
            size = bundle.stat().st_size
            if size > self.max_bundle_bytes:
                raise WorkspaceError(
                    f"{bound.repo}'s history on {branch} is {size} bytes, over "
                    f"the {self.max_bundle_bytes}-byte ceiling for a working "
                    "copy. An admin can raise the ceiling: set "
                    f"{MAX_BUNDLE_BYTES_ENV} in spec.deployment.env of the "
                    "PlatformAgent (the chart value "
                    "platformAgent.deployment.env).",
                    status=413,
                    code="BUNDLE_TOO_LARGE",
                )
            blob = base64.b64encode(bundle.read_bytes()).decode("ascii")
        finally:
            bundle.unlink(missing_ok=True)
            self._discard_scratch(root)
        return bound.stamp(
            {
                "branch": branch,
                "revision": head,
                "size": size,
                "bundleBase64": blob,
                "baseBranch": base,
            }
        )

    def snapshot(self, payload: dict[str, Any], held_to: frozenset[str] | None = None) -> dict[str, Any]:
        """One revision's files, as a tar, for a repository of any role.

        The read for a repository this install does not manage: a context
        repository, or an unregistered public one. A managed repository is
        served too. The clone is bare, one revision deep and one branch wide,
        and it is never checked out; `git archive` writes the tree as a tar
        with no `.git` in it, and the scratch directory is deleted before the
        answer is composed. A tar carries no history, so the shallow boundary
        that makes `clone` refuse `depth` does not arise (`history: "none"`).

        The dispatcher resolves the host before this runs, so the host
        allowlist holds, and does not ask the managed list: the credential is
        chosen here by the repository's role (`_snapshot_git`). `ref` is a
        branch or a tag; with none, a pinned base is used, as `clone` does,
        and then the remote's default branch. `paths` narrows the tar to
        literal repository-relative paths. `maxBytes` is the caller's own
        unpack bound (`_snapshot_max_bytes`).

        With `held_to`, the set of repository roles that the dispatcher
        admits the caller for, the role that is read here is held to that set
        (`_snapshot_git`). A read outside the host table presents no
        credential, as an unregistered repository does: a set that holds the
        unregistered role serves it, and each other set refuses it as a
        repository that is not managed.
        """
        ref = payload.get("ref")
        if ref is not None:
            ref = validate_branch(ref, "ref")
            if _OBJECT_ID.fullmatch(ref):
                raise WorkspaceError(
                    "ref names a revision; a snapshot takes a branch or a tag name"
                )
        paths = _snapshot_paths(payload.get("paths"))
        max_unpacked = _snapshot_max_bytes(payload.get("maxBytes"))
        repository, fallback = self.snapshot_source(payload.get("repository"))
        if fallback is not None:
            if held_to is not None and ROLE_UNREGISTERED not in held_to:
                raise _repository_not_managed()
            forge_name, repo, url = fallback
            base = None
            role = ROLE_UNREGISTERED
            git = self._git_with(lambda: (HELPER_CLEARED,), False)
        else:
            bound = self._bind({"repository": repository})
            forge_name, repo = bound.forge.name, bound.repo
            # Before the role and any credential: a host this install names
            # but serves no credential for refuses here, by name.
            url = bound.forge.clone_url(repo)
            base = self._pinned_base(bound.forge, repo)
            role, git = self._snapshot_git(bound, held_to)

        try:
            return self._snapshot_read(git, forge_name, repo, url, base, role, ref, paths, max_unpacked)
        except WorkspaceError as exc:
            # The curator refuses whatever the broker labels `project`. A
            # refusal after the role is known (over the ceiling, a path not
            # found) carries the label too, so a project repository's 413 or
            # 400 never reads as a repository the curator may index empty.
            if role == ROLE_PROJECT:
                exc.fields.setdefault("role", role)
            raise

    def _snapshot_read(
        self, git: Callable, forge_name: str, repo: str, url: str, base: str | None,
        role: str, ref: str | None, paths: list[str], max_unpacked: int | None,
    ) -> dict[str, Any]:
        """`snapshot` once the repository, its role and its credential are known."""
        root = self._scratch("snapshot")
        clone_dir = root / SNAPSHOT_CLONE_DIR
        archive = root / SNAPSHOT_ARCHIVE_FILE
        try:
            target = ref or base
            if ref is None and base is not None:
                # Asked before the clone, as `clone` does, so a pinned base
                # the remote lacks is refused by name and not as a git error.
                probe = git(
                    root, "ls-remote", "--exit-code", "--heads", url,
                    f"refs/heads/{base}", check=False,
                )
                if probe.returncode == LS_REMOTE_NO_MATCH_EXIT_CODE:
                    raise _base_branch_missing(repo, base)
            argv = [
                "clone", "--quiet", "--bare", "--depth", "1", "--single-branch",
                "--no-recurse-submodules",
            ]
            if target is not None:
                argv += ["--branch", target]
            argv += [url, SNAPSHOT_CLONE_DIR]
            # Measured while git writes, not only after: the repository can be
            # anyone's, and a clone that ran to the end could fill the scratch
            # volume first. Past the ceiling the clone is killed (checked about
            # every `CLONE_WATCH_SECONDS`). A killed git removes what it wrote,
            # so the watch's own record, not a second measure, answers the 413.
            last, stopped = [0.0], [False]

            def over_ceiling() -> bool:
                now = time.monotonic()
                if now - last[0] < CLONE_WATCH_SECONDS:
                    return False
                last[0] = now
                stopped[0] = _tree_bytes(clone_dir, self.max_clone_bytes) > self.max_clone_bytes
                return stopped[0]

            cloned = git(root, *argv, check=False, stop=over_ceiling)
            # One revision, one branch, no history: no field of the request
            # makes this clone smaller, and `paths` narrows only the tar.
            remedy = "The pack of this one revision is over it; no `ref` or `paths` makes the clone smaller."
            if stopped[0]:
                raise self._clone_too_large(repo, remedy)
            if cloned.returncode != 0:
                raise subprocess.CalledProcessError(cloned.returncode, argv, cloned.stdout, cloned.stderr)
            self._enforce_ceiling(clone_dir, repo, remedy=remedy)
            in_clone = functools.partial(git, bare=True)
            if target is None:
                target = self._default_branch(in_clone, clone_dir)
            revision = self._snapshot_revision(in_clone, clone_dir, target)
            attributes = clone_dir / SNAPSHOT_ATTRIBUTES_FILE
            attributes.parent.mkdir(parents=True, exist_ok=True)
            attributes.write_text(SNAPSHOT_ATTRIBUTES, encoding="utf-8")
            self._measure_snapshot(in_clone, clone_dir, revision, paths, repo, max_unpacked)
            # `--literal-pathspecs` is GIT_LITERAL_PATHSPECS as a flag: each
            # path is a name, never a glob or pathspec magic.
            argv = [
                "--literal-pathspecs", "archive", "--format=tar",
                f"--output={archive}", revision,
            ]
            if paths:
                argv += ["--", *paths]
            written = in_clone(clone_dir, *argv, check=False)
            if written.returncode != 0:
                if paths and PATHSPEC_NO_MATCH in (written.stderr or ""):
                    # The revision goes with the refusal: a caller that asked
                    # for an optional folder still learns which commit it read.
                    raise WorkspaceError(
                        f"a path in `paths` names nothing in {repo} at {target}",
                        code="PATH_NOT_FOUND",
                        revision=revision,
                    )
                raise subprocess.CalledProcessError(
                    written.returncode, argv, written.stdout, written.stderr
                )
            size = archive.stat().st_size
            # The second check: the measure above is the one that keeps a
            # large tar off the disk.
            if size > self.max_snapshot_bytes:
                raise self._snapshot_too_large(repo, size, revision=revision)
            blob = base64.b64encode(archive.read_bytes()).decode("ascii")
        finally:
            self._discard_scratch(root)
        return {
            "forge": forge_name,
            "repo": repo,
            "role": role,
            "ref": target,
            "revision": revision,
            "size": size,
            "archiveBase64": blob,
            "history": SNAPSHOT_HISTORY,
        }

    def declared_intent_record(self, repository: str, audit_id: str, run_id: str) -> dict[str, Any]:
        """A run's declared-intent record (#7950), computed here from the install's GitOps repository.

        The broker's own read, for the report store's declared route
        (credential_proxy): one revision of the whole of `repository`,
        through `snapshot`, so the clone is bare, one revision deep, never
        checked out, and held to the clone and tar ceilings `snapshot` holds
        every caller to; the HTTP layer runs this inside the caller's request
        slot. One read, so the intent file the search applies and the notes it
        walks are always of the one commit the record names. A repository
        whose tree is over the tar ceiling is refused (413), and its run has no
        record. A stream with no declared-intent step reads nothing, and an
        unmanaged repository is refused before any clone.

        The tar is written into a scratch directory of this broker's
        (`declared_intent_search.extract_archive`) and searched by the code
        `start` runs on a checkout, which reads the bound from that copy.
        Raises on any failure, and nothing is recorded: a run with no record
        has its declarable postures withheld.
        """
        import declared_intent_search

        # The record is named for the run's stream; a canary's is its audit's
        # stream with the canary suffix, and searches as that audit does.
        audit_id = declared_intent_search.stream_audit_id(audit_id)
        # A stream with no declared-intent step searches nothing, so nothing
        # is read, as the harness's own search returns before any copy.
        if not declared_intent_search.declarable_checks(audit_id):
            return declared_intent_search.unsearched_record(repo=repository, run_id=run_id)
        # The role before any read: a repository the install does not manage
        # is refused here, not after a clone of it.
        self._require_managed(repository)
        answer = self.snapshot({"repository": repository})
        # Asked again of the answer: the role `snapshot` chose its credential by.
        if answer.get("role") != ROLE_MANAGED:
            raise WorkspaceError(
                f"{repository} is not a repository this install manages; its declared intent is not read",
                status=403,
                code="DECLARED_INTENT_NOT_MANAGED",
            )
        root = self._scratch("declared")
        try:
            tree = root / "tree"
            tree.mkdir()
            declared_intent_search.extract_archive(base64.b64decode(answer["archiveBase64"], validate=True), tree)
            return declared_intent_search.broker_record(
                tree,
                repo=repository,
                revision=str(answer.get("revision") or ""),
                audit_id=audit_id,
                run_id=run_id,
            )
        finally:
            self._discard_scratch(root)

    def _require_managed(self, repository: str) -> None:
        """Refuse a repository this install does not manage, before anything is cloned (403)."""
        refused = WorkspaceError(
            f"{repository} is not a repository this install manages; its declared intent is not read",
            status=403,
            code="DECLARED_INTENT_NOT_MANAGED",
        )
        source, fallback = self.snapshot_source(repository)
        if fallback is not None or self._repository_role is None:
            raise refused
        bound = self._bind({"repository": source})
        try:
            role = self._repository_role(bound.forge, bound.repo)
        except Exception:  # noqa: BLE001 - lists that cannot be read manage nothing
            raise refused from None
        if role != ROLE_MANAGED:
            raise refused

    def _snapshot_too_large(
        self,
        repo: str,
        size: int,
        entries: list[dict[str, Any]] | None = None,
        revision: str | None = None,
        over: str | None = None,
    ) -> WorkspaceError:
        """The 413, with the entries one level down when the measure listed them.

        `ceiling` goes with it, so a caller can choose entries that fit
        without knowing this install's setting, and the `revision` measured,
        as on `PATH_NOT_FOUND`, so a caller that reads no part still learns
        which commit it was refused.
        """
        fields: dict[str, Any] = {"code": "SNAPSHOT_TOO_LARGE", "ceiling": self.max_snapshot_bytes}
        if entries is not None:
            fields["entries"] = entries
        if revision:
            fields["revision"] = revision
        if over is None:
            over = f"is {size} bytes, over the {self.max_snapshot_bytes}-byte ceiling"
        return WorkspaceError(
            f"the snapshot of {repo} {over}. Name `paths` to take part of the tree.",
            status=413,
            **fields,
        )

    def _measure_snapshot(
        self, git: Callable, clone_dir: Path, revision: str, paths: list[str], repo: str,
        max_unpacked: int | None = None,
    ) -> None:
        """Refuse a tree whose tar would pass the ceiling, before `git archive` writes it.

        The clone ceiling measures the pack, and a pack compresses: a few MB
        of repeated bytes can be GB as a tar, and writing that to the scratch
        volume is what would get the broker evicted. So the tar is sized from
        the tree listing (`_tar_bytes`) first. A listing the runner cut short
        is refused too: a partial sum says nothing about the rest.
        """
        argv = ["--literal-pathspecs", "ls-tree", "-r", "-t", "-z", SNAPSHOT_LISTING_FORMAT, revision]
        if paths:
            argv += ["--", *paths]
        listed = git(clone_dir, *argv)
        if getattr(listed, "truncated", False):
            raise WorkspaceError(
                f"the tree of {repo} lists more entries than one answer holds. "
                "Name `paths` to take part of the tree.",
                status=413,
                code="SNAPSHOT_TOO_LARGE",
            )
        size = _tar_bytes(listed.stdout or "")
        if size > self.max_snapshot_bytes:
            raise self._snapshot_too_large(repo, size, _snapshot_entries(listed.stdout or "", paths), revision)
        # The caller's bound, on what it unpacks: past it, the same 413 and
        # entries, so the caller can ask for the parts that fit.
        unpacked = _unpacked_bytes(listed.stdout or "")
        if max_unpacked is not None and unpacked > max_unpacked:
            raise self._snapshot_too_large(
                repo, size, _snapshot_entries(listed.stdout or "", paths), revision,
                over=f"unpacks to {unpacked} bytes, over the {max_unpacked} bytes the caller unpacks at most",
            )

    def snapshot_source(self, repository: Any) -> tuple[Any, tuple[str, str, str] | None]:
        """The repository `snapshot` resolves, and the read outside the host table, if any.

        `bare_name_fallback` answers for a bare name: a host-qualified name
        resolved in its place, or `(forge label, repository, clone URL)` for a
        read with no credential that is not resolved at all. Asked by
        `snapshot` and by the HTTP layer, which resolves the first answer and
        skips its resolve for the second. With a `held_to` that does not hold
        the unregistered role, `snapshot` refuses the second.
        """
        if self._bare_name_fallback is None:
            return repository, None
        answer = self._bare_name_fallback(repository, self.registry.forges)
        if isinstance(answer, str):
            return answer, None
        return repository, answer

    def _snapshot_git(
        self, bound: Binding, held_to: frozenset[str] | None = None
    ) -> tuple[str, Callable[..., Any]]:
        """The repository's role, and a git runner that presents its credential.

        - managed: the forge's managed credential, made current, as `clone`
          presents it;
        - context or project: the forge's read-only credential, never the
          write one, with the ambient helper cleared. A forge with no read-only
          credential presents none;
        - unregistered, or lists that cannot be read: no credential, with the
          ambient helper cleared. A forge token can often read more than the
          install lists, so a private repository nobody registered fails at
          the clone rather than being read on it.

        The clear is added here because `NoCredential` presents an empty
        config, which leaves the ambient helper in place.

        With `held_to` (see `snapshot`) the role read here is one of that
        set, or the answer is one of the two refusals of `_clone_role`: a 503
        for lists that cannot be read, and the refusal of an unregistered
        repository for each other role. Lists that cannot be read are read
        as unregistered, so a set that holds the unregistered role gets no
        503: its read presents no credential. With no role reader wired the
        role stays unregistered.
        """
        forge, repo = bound.forge, bound.repo
        allow_http = forge.scheme == "http"
        role = ROLE_UNREGISTERED
        if self._repository_role is not None:
            try:
                role = self._repository_role(forge, repo)
            except Exception as exc:  # noqa: BLE001 - read as unregistered, or a 503 when `held_to` has no such role
                if held_to is not None and ROLE_UNREGISTERED not in held_to:
                    raise _repository_lists_unavailable() from exc
                LOGGER.warning(
                    "snapshot repo=%s: the repository lists could not be read "
                    "type=%s; cloning without a credential",
                    repo,
                    type(exc).__name__,
                )
                role = ROLE_UNREGISTERED
        if held_to is not None and role not in held_to:
            raise _repository_not_managed()
        LOGGER.info("snapshot credential forge=%s repo=%s role=%s", forge.name, repo, role)
        if role == ROLE_MANAGED:
            bound.ensure()
            return role, bound.git
        if role in (ROLE_CONTEXT, ROLE_PROJECT):
            return role, self._read_only_git(bound, "snapshot")
        return ROLE_UNREGISTERED, self._git_with(lambda: (HELPER_CLEARED,), allow_http)

    def _read_only_git(self, bound: Binding, verb: str) -> Callable[..., Any]:
        """A git runner on the forge's read-only credential, the ambient helper cleared."""
        forge, repo = bound.forge, bound.repo
        credential = forge.read_credential(repo)
        warn_without_read_token(forge, credential, f"{verb} credential repo={repo}")
        credential.ensure(repo)
        config = tuple(credential.git_config(repo))
        if HELPER_CLEARED not in config:
            config = (HELPER_CLEARED, *config)
        return self._git_with(lambda: config, forge.scheme == "http")

    def _clone_role(self, bound: Binding, held_to: frozenset[str] | None = None) -> str | None:
        """The role `clone` picks its credential by, read again here.

        The HTTP layer admitted the caller on its own read of the lists: a
        planner on a project repository, or anyone on a managed one. The lists
        can change, or stop being readable, between that read and this one,
        and a project repository admitted there must never fall through to
        the managed write credential. So this read fails closed. An
        unreadable list is a 503, and a repository that is now neither
        project nor managed is refused as unregistered. With no role reader
        wired (a broker with no gitops state), every clone is managed, as
        before.

        With `held_to` (see `clone`) the role read here is one of that set
        too, or the answer is the refusal of an unregistered repository.
        """
        if self._repository_role is None:
            return None
        try:
            role = self._repository_role(bound.forge, bound.repo)
        except Exception as exc:  # noqa: BLE001 - any failure to read the lists fails closed
            raise _repository_lists_unavailable() from exc
        if role not in (ROLE_PROJECT, ROLE_MANAGED):
            raise _repository_not_managed()
        if held_to is not None and role not in held_to:
            raise _repository_not_managed()
        return role

    @staticmethod
    def _snapshot_revision(git: Callable, clone_dir: Path, target: str) -> str:
        """The commit `target` names in a bare single-branch clone.

        Looked up by namespace rather than through HEAD: a bare clone of a tag
        leaves HEAD on no branch.
        """
        for namespace in SNAPSHOT_REF_NAMESPACES:
            found = git(
                clone_dir, "rev-parse", "--verify", "--quiet",
                f"{namespace}{target}^{{commit}}", check=False,
            )
            revision = (found.stdout or "").strip()
            if found.returncode == 0 and revision:
                return revision
        raise WorkspaceError(
            f"the clone holds no branch or tag {target}",
            status=502,
            code="GIT_FAILED",
        )

    def publish(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Take the caller's revisions as a bundle and put them on the remote.

        Six checks stand between the bundle and the remote, and each one exists
        because the objects came from the sandbox:

        The branch must not be the remote's default branch, whatever `target`
        says. Every ancestry check below passes for a fast-forward of the
        shared branch, and both `branch` and `target` are fields the sandbox
        chose -- so a guard that only compared the two was defeated by naming
        any other existing branch as the target. The default branch is the one
        fact about "shared" the broker can learn from the remote itself.

        The branch must not be the target either. That closes the same door for
        a copy cloned from a branch that is not the default, where the broker
        has nothing to check against but what the caller declared. `advance`
        waives the declared half of that pair and nothing else -- it is how a
        caller says the branch it cloned is a proposal branch it is here to add
        to, which is the one case where writing to it is the whole point.

        The bundle must carry exactly the branch it claims. A bundle holding a
        second ref would publish something the caller did not declare, and a
        fetch of one ref would leave the rest unmentioned in the answer.

        Its tip must descend from the revision the caller was handed by `clone`.
        That is what makes this an extension of known history rather than a
        replacement of it.

        The target branch's current tip must also be an ancestor, checked after
        the fetch that learns it. Between `clone` and `publish` somebody else may
        have pushed, and without this the caller's branch would silently discard
        that work.

        And nothing is ever checked out. The scratch repository is fetched into
        and pushed from, never materialised into a working copy, so no
        `.gitattributes`, hook, or `.gitmodules` among the incoming objects has
        anything to act on.
        """
        bound = self._bind(payload)
        branch = validate_branch(payload.get("branch"))
        target = validate_branch(payload.get("target"), "target")
        base_revision = validate_revision(payload.get("baseRevision"))
        cloned_from = payload.get("clonedFrom")
        if cloned_from is not None:
            cloned_from = validate_branch(cloned_from, "clonedFrom")
        # The one legitimate reason to write to the branch this copy was cloned
        # from: the copy was taken *of* a proposal branch in order to add to it.
        # A caller revising an open proposal has to clone the branch the
        # proposal is on -- there is nowhere else its revisions are -- and every
        # other check still applies to it, the default-branch refusal below
        # included. The field is the caller saying which of the two situations
        # this is, and a caller that omits it gets the refusal.
        advance = bool(payload.get("advance"))
        if cloned_from and branch == cloned_from and not advance:
            # The client says so itself: this is the branch the copy was
            # cloned from, whatever `target` names. A client that lies here
            # gains nothing it could not get by omitting the field, so this
            # is defence in depth for a confused caller, not a control
            # against a hostile one -- the default-branch check below and the
            # forge's own branch protection are those.
            raise WorkspaceError(
                f"{branch} is the branch this copy was cloned from, so this "
                "publish would write to it directly. Publish a branch of your "
                "own and open a proposal onto it.",
                status=409,
                code="CLONED_BRANCH",
            )
        if branch == target:
            # The three ancestry checks below all pass for a publish onto the
            # branch it was cloned from -- it is a fast-forward, which is
            # exactly what they are there to require. What they cannot see is
            # that the branch being fast-forwarded is the shared one. The
            # sandbox client refuses this before it builds the bundle; the
            # broker does not trust it to, for the same reason validate_branch
            # runs twice. On its own this check is not enough -- `target` is
            # the caller's field too -- which is why the default-branch check
            # below asks the remote rather than the request.
            raise WorkspaceError(
                f"branch and target are both {branch}, so this publish would "
                "write to the branch it was cloned from. Publish a branch of "
                "your own and open a proposal onto this one.",
                status=409,
                code="TARGET_IS_BRANCH",
            )
        if not advance:
            # A first publish is the start of a new proposal, so its target
            # must be the repository's pinned base, the only one
            # `proposal-create` will accept. Refused here, before a credential
            # is spent, rather than after the branch is already on the remote.
            #
            # A later round (`advance`) is exempt. It adds to a proposal that
            # already exists, and its target is that proposal's, which no verb
            # can move. Refusing it would block every follow-up on a proposal
            # a person opened onto another branch while leaving the proposal
            # exactly where it is.
            self._refuse_off_base(bound.forge, bound.repo, target)
        raw = payload.get("bundleBase64")
        if not isinstance(raw, str) or not raw:
            raise WorkspaceError("bundleBase64 must be a base64 bundle")
        try:
            blob = base64.b64decode(raw, validate=True)
        except Exception as exc:  # noqa: BLE001 - binascii.Error and TypeError
            raise WorkspaceError("bundleBase64 is not valid base64") from exc
        if len(blob) > self.max_bundle_bytes:
            raise WorkspaceError(
                f"the bundle is {len(blob)} bytes, over the "
                f"{self.max_bundle_bytes}-byte ceiling",
                status=413,
                code="BUNDLE_TOO_LARGE",
            )
        bound.ensure()
        git = bound.git

        root = self._scratch("publish")
        bundle = root / f"{root.name}{SCRATCH_BUNDLE_SUFFIX}"
        try:
            bundle.write_bytes(blob)
            git(root, "init", "--quiet")
            git(root, "remote", "add", "origin", bound.forge.clone_url(bound.repo))
            self._refuse_protected(
                git, root, branch,
                "Publish a branch of your own and open a proposal onto it.",
            )
            if advance:
                # The waived refusal, checked against the forge rather than
                # taken on the caller's word alone. `advance` says one thing --
                # this copy was cloned *of* a proposal branch in order to add
                # to it -- and an open proposal whose source is this branch is
                # that thing, read off the forge.
                #
                # A bar, not a proof, and worth being exact about which. The
                # same caller can open that proposal first: `proposal-create`
                # is on the same route table, gated on the same managed list a
                # caller already passed to reach `publish`. So the sequence
                # this stops -- clone `release-1.2`, commit, `publish --target
                # main --advance`, the live incident the refusal was added for
                # -- is not made impossible; it is made to cost a pull request
                # under the install's own name, open on the forge for anyone
                # to see, and it stops being something a worker does by
                # mistake because the refusal text named a flag. Without the
                # check the field was simply that flag.
                #
                # "Under the install's own name" is a claim about the author,
                # so the author is what is compared -- otherwise the ordinary
                # `release-1.2` back-merge, open on the forge under somebody
                # else's name, clears the bar and the cost is zero. It is
                # compared only where both halves can be read: a credential
                # that cannot introspect itself leaves the weaker bar, which is
                # why this is still a bar and not a proof.
                #
                # The refusals that do not come from the request -- the
                # remote's default branch, the protected names, the base
                # override, `run/**` -- stand regardless, which is the part
                # that is a proof.
                #
                # After the default-branch check, not before it. That refusal is
                # the one the broker establishes for itself, and it must stay
                # the answer a caller gets for trying `advance` on `main`.
                self._require_open_proposal(bound, branch)
            # The target first, so the ancestry checks below have something to
            # be about.
            git(root, "fetch", "--quiet", "--no-tags", "origin", target)
            remote_target = git(root, "rev-parse", "FETCH_HEAD").stdout.strip()

            # Then the branch itself, when the remote already has it. A second
            # publish onto a branch this caller opened earlier carries
            # prerequisites that sit on that branch and nowhere near the
            # target, so fetching only the target leaves the bundle unreadable
            # -- which reaches the caller as a git failure rather than as an
            # answer about their revisions.
            existing_head = ""
            existing = git(
                root, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}",
                check=False,
            )
            if existing.returncode == 0 and getattr(existing, "truncated", False):
                raise WorkspaceError(
                    f"could not read {branch} from the remote: {REF_LIST_NOT_COMPLETE}",
                    status=502,
                    code="FORGE_CALL_FAILED",
                )
            if existing.returncode == 0:
                existing_head = _revision_of_ref(existing.stdout, f"refs/heads/{branch}")
            if existing_head:
                git(
                    root, "fetch", "--quiet", "--no-tags", "origin",
                    f"refs/heads/{branch}",
                )

            # Before the bundle is read, because a rewritten target is also why
            # reading it fails: the bundle's prerequisites sit on the revision
            # this copy was cloned at, and if that revision is gone the unbundle
            # refuses first and the caller gets a git failure instead of the
            # reason for it.
            #
            # Only on a branch's first publish, and that is the whole subtlety.
            # `baseRevision` means "what this bundle builds on", which is a
            # revision of the target the first time and the caller's own last
            # published tip every time after -- and that tip is on the branch,
            # never on the target. Asking this question of a second publish
            # refuses every one of them.
            #
            # The direction is base-under-target, not target-under-tip. The
            # other way round demands that the bundle contain everything on the
            # target, which is to say that a topic branch be rebased onto the
            # tip of the shared branch before every publish -- so any push to
            # the target by anyone, between the clone and the publish, refuses a
            # change that would have merged cleanly. On a shared branch that is
            # most of them, and the refusal it handed back said to clone again,
            # which is the one operation that discards the work.
            #
            # What this direction catches is the case the message is actually
            # about: the target was rewritten rather than advanced, so there is
            # nothing to fast-forward from and cloning again is the right
            # advice. An ordinary advance leaves the base an ancestor and
            # passes; the change then opens as a proposal with a base behind the
            # tip, which is a rebase on the forge and not an error here.
            if not existing_head and not self._is_ancestor(
                git, root, base_revision, remote_target
            ):
                raise WorkspaceError(
                    f"{target} no longer contains {base_revision[:12]}, the "
                    "revision this copy was cloned at, so it was rewritten "
                    "rather than advanced. Clone again and reapply the change.",
                    status=409,
                    code="BASE_MOVED",
                )

            listed = git(root, "bundle", "list-heads", str(bundle)).stdout
            heads = [
                (line.split(" ", 1)[0].strip(), line.split(" ", 1)[1].strip())
                for line in listed.splitlines()
                if " " in line
            ]
            refs = [ref for _, ref in heads]
            wanted = {f"refs/heads/{branch}", branch}
            if len(refs) != 1 or refs[0] not in wanted:
                raise WorkspaceError(
                    f"the bundle carries {refs or 'no refs'}; it must carry "
                    f"exactly refs/heads/{branch}"
                )
            # `unbundle` rather than `fetch <path>`, and the difference is not
            # stylistic: a fetch from a local path is git's `file` transport,
            # which `GIT_ALLOW_PROTOCOL` refuses on every door this executor
            # opens. That refusal is load-bearing -- the credential-proxy
            # environment says why, and the short form is that `file` is what
            # makes `--upload-pack=<cmd>` executable -- so the way through is a
            # subcommand that needs no transport, not a wider allowlist. This
            # one hands the pack to `index-pack` directly. Found live: publish
            # answered 502 with `transport 'file' not allowed` while every
            # read verb passed, because reading is the direction that travels
            # as `bundle create` and never fetches anything.
            #
            # It verifies the bundle's prerequisites exactly as the fetch did,
            # so a bundle that does not build on what this repository already
            # has still fails here rather than downstream. What it does not do
            # is write a ref, so the tip comes from `list-heads` -- already
            # parsed above to check the bundle carries one branch -- and the
            # ref is made by hand.
            tip = heads[0][0]
            git(root, "bundle", "unbundle", str(bundle))
            git(root, "update-ref", _INCOMING, tip)

            if not self._is_ancestor(git, root, base_revision, tip):
                raise WorkspaceError(
                    f"the bundle's tip {tip[:12]} does not descend from "
                    f"{base_revision[:12]}, the revision this copy was cloned at",
                    status=409,
                    code="NOT_FAST_FORWARD",
                )
            if existing_head and not self._is_ancestor(git, root, existing_head, tip):
                raise WorkspaceError(
                    f"{branch} exists on the remote at {existing_head[:12]} and "
                    "the bundle does not build on it",
                    status=409,
                    code="BRANCH_DIVERGED",
                )
            if self._allowed_commit_emails is not None:
                self._require_install_commit_identities(
                    git, root, bound, remote_target, existing_head
                )
            policy_branch = (
                self._pinned_base(bound.forge, bound.repo)
                or self._default_branch_of_remote(git, root, self._tls_refusal)
            )
            policy_branch = _short_ref(policy_branch) if policy_branch else ""
            if not policy_branch:
                self._record_decision_memory_check(DECISION_MEMORY_VERDICT_ERROR)
                raise WorkspaceError(
                    f"could not resolve base branch for Decision Memory guard on {bound.repo}",
                    status=502,
                    code=DECISION_MEMORY_CHECK_FAILED,
                )
            if policy_branch == target:
                policy_base_rev = remote_target
            else:
                fetched_policy = git(
                    root, "fetch", "--quiet", "--no-tags", "origin", policy_branch, check=False,
                )
                rev_base = (
                    git(root, "rev-parse", "FETCH_HEAD", check=False)
                    if fetched_policy.returncode == 0
                    else fetched_policy
                )
                policy_base_rev = (rev_base.stdout or "").strip() if rev_base.returncode == 0 else ""
                if not policy_base_rev:
                    self._record_decision_memory_check(DECISION_MEMORY_VERDICT_ERROR)
                    raise WorkspaceError(
                        f"could not resolve base branch for Decision Memory guard on {bound.repo}",
                        status=502,
                        code=DECISION_MEMORY_CHECK_FAILED,
                    )
            dm_markdown = self._check_decision_memory_on_publish(
                git,
                root,
                policy_base_rev,
                tip,
            )
            # Strip carried risk:* and auto-merge labels (and any stale
            # track-record banner) BEFORE pushing so a synchronize pipeline or
            # reviewer never sees judgements from the previous diff on the new
            # head commit.
            open_numbers = (
                self._drop_practice_label(bound, branch) if (existing_head or advance) else []
            )
            if self._track_record_reader is not None and open_numbers:
                self._drop_track_record_banner(bound, open_numbers)
            git(root, "push", "origin", f"{_INCOMING}:refs/heads/{branch}")
        finally:
            bundle.unlink(missing_ok=True)
            self._discard_scratch(root)
        risk_summaries: list[dict[str, Any]] = []
        if self._auto_label_risk and open_numbers:
            for num in open_numbers[:_MAX_PUBLISH_RISK_PROPOSALS]:
                r_res = self._best_effort_risk_label(
                    bound, payload, num, expected_head_sha=tip
                )
                if isinstance(r_res, dict):
                    risk_summaries.append(_risk_summary_payload(r_res))
        if self._track_record_reader is not None and open_numbers:
            for num in open_numbers[:_MAX_PUBLISH_RISK_PROPOSALS]:
                self._best_effort_track_record(
                    bound, payload, {"number": num}, expected_head_sha=tip
                )
        result: dict[str, Any] = {"branch": branch, "revision": tip}
        if dm_markdown:
            result["decisionMemoryMarkdown"] = dm_markdown
        if risk_summaries:
            result["risk"] = risk_summaries[0]
            if len(risk_summaries) > 1:
                result["proposals_risk"] = risk_summaries
        return bound.stamp(result)

    def _require_install_commit_identities(
        self,
        git: Callable,
        root: Path,
        bound: Binding,
        remote_target: str,
        existing_head: str,
    ) -> None:
        """Refuse any newly pushed commit whose author or committer email is not the install's."""
        bases = [remote_target] + ([existing_head] if existing_head else [])
        commits_res = git(
            root,
            "log",
            "--format=%ae%x00%ce",
            _INCOMING,
            "--not",
            *bases,
            check=False,
        )
        if commits_res.returncode != 0:
            detail = (commits_res.stderr or commits_res.stdout or "git log failed").strip()
            raise WorkspaceError(
                f"could not verify commit identities before pushing: {detail}",
                status=403,
                code="FORBIDDEN_COMMIT_IDENTITY",
            )
        listed = (commits_res.stdout or "").splitlines()
        if getattr(commits_res, "truncated", False) or any("\x00" not in line for line in listed):
            # A list that the runner cut short, or that has a line that is no
            # pair of addresses, is refused.
            raise WorkspaceError(
                f"could not verify commit identities before pushing: {COMMIT_LIST_NOT_COMPLETE}",
                status=403,
                code="FORBIDDEN_COMMIT_IDENTITY",
            )
        try:
            viewer = self._viewer(bound)
        except Exception:  # noqa: BLE001 — best-effort viewer lookup for app noreply address
            viewer = ""
        host = bound.forge.hosts[0] if bound.forge.hosts else ""
        allowed = {
            str(addr).strip().casefold()
            for addr in self._allowed_commit_emails(host, viewer)
            if str(addr).strip()
        }
        for line in listed:
            ae, ce = line.split("\x00", 1)
            author_email = ae.strip().casefold()
            committer_email = ce.strip().casefold()
            if (
                not author_email
                or author_email not in allowed
                or not committer_email
                or committer_email not in allowed
            ):
                bad = sorted(
                    {addr or "<empty>" for addr in (author_email, committer_email) if not addr or addr not in allowed}
                )
                raise WorkspaceError(
                    f"bundle contains commit identity {', '.join(bad)} outside install commit addresses",
                    status=403,
                    code="FORBIDDEN_COMMIT_IDENTITY",
                )

    @staticmethod
    def _extract_revision_paths_to_dir(
        git: Callable,
        root: Path,
        rev: str,
        paths: list[str],
        out_dir: Path | None,
        scratch_dir: Path,
        *,
        oversize_out: set[str] | None = None,
    ) -> dict[str, str]:
        """Extract `paths` at `rev` with `git archive` without repository checkout.

        Uses `git archive --output` instead of stdout capture so binary files and
        non-UTF-8 bytes do not pass through the text-mode git runner. Writes
        `SNAPSHOT_ATTRIBUTES` to `.git/info/attributes` so repository `.gitattributes`
        rules (`export-ignore`, `export-subst`, `working-tree-encoding`) cannot hide
        or alter guarded manifests.
        """
        extracted: dict[str, str] = {}
        if not paths:
            return extracted
        git_dir = root / ".git" if (root / ".git").is_dir() else root
        attrs = git_dir / SNAPSHOT_ATTRIBUTES_FILE
        attrs.parent.mkdir(parents=True, exist_ok=True)
        attrs.write_text(SNAPSHOT_ATTRIBUTES, encoding="utf-8")

        tar_path = scratch_dir / "extract.tar"
        for idx in range(0, len(paths), MAX_SNAPSHOT_PATHS):
            chunk = paths[idx : idx + MAX_SNAPSHOT_PATHS]
            tar_path.unlink(missing_ok=True)
            written = git(
                root,
                "--literal-pathspecs",
                "archive",
                "--format=tar",
                f"--output={tar_path}",
                rev,
                "--",
                *chunk,
                check=False,
            )
            if written.returncode != 0 or not tar_path.is_file():
                tar_path.unlink(missing_ok=True)
                if out_dir is not None:
                    raise WorkspaceError(
                        "Decision Memory guard check failed against base branch: archive extraction failed",
                        status=409,
                        code=DECISION_MEMORY_CHECK_FAILED,
                    )
                continue
            try:
                with tarfile.open(tar_path, "r:") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        try:
                            rel = validate_path(member.name)
                        except WorkspaceError:
                            continue
                        if member.size > DM_MAX_GUARD_FILE_BYTES:
                            if oversize_out is not None:
                                oversize_out.add(rel)
                                continue
                            if out_dir is not None:
                                dest = out_dir / rel
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                dest.write_bytes(b"")
                            extracted[rel] = ""
                            continue
                        fobj = tf.extractfile(member)
                        raw_bytes = fobj.read(DM_MAX_GUARD_FILE_BYTES) if fobj is not None else b""
                        if out_dir is not None:
                            dest = out_dir / rel
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(raw_bytes)
                        extracted[rel] = raw_bytes.decode("utf-8", errors="replace")
            finally:
                tar_path.unlink(missing_ok=True)
        return extracted

    def _record_decision_memory_check(self, verdict: str) -> None:
        if self.on_decision_memory_check is not None:
            self.on_decision_memory_check(verdict)

    def _list_base_knowledge_files(
        self,
        git: Callable,
        root: Path,
        policy_base_rev: str,
    ) -> list[str]:
        """List OKF knowledge and intent files present on `policy_base_rev`."""
        tree_ls = git(
            root, "--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only", policy_base_rev, "--",
            DM_KNOWLEDGE_DIR, DM_INTENT_FILE, check=False,
        )
        if tree_ls.returncode != 0 or getattr(tree_ls, "truncated", False):
            raise WorkspaceError(
                "Decision Memory guard check failed against base branch: base tree listing failed or was truncated",
                status=409,
                code=DECISION_MEMORY_CHECK_FAILED,
            )
        return [
            validate_path(entry)
            for entry in (tree_ls.stdout or "").split("\0")
            if entry and entry.endswith(DM_FILE_EXTENSIONS)
        ]

    def _evaluate_decision_memory_changed_map(
        self,
        git: Callable,
        root: Path,
        policy_base_rev: str,
        changed_map: Mapping[str, str | None],
        *,
        oversize_files: set[str] | None = None,
        base_knowledge_files: list[str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate `okf_guard.check_changed_files` against base knowledge files in `root`."""
        knowledge_files = (
            self._list_base_knowledge_files(git, root, policy_base_rev)
            if base_knowledge_files is None
            else base_knowledge_files
        )
        if not knowledge_files:
            return {
                "status": "no_match",
                "verdict": "ok",
                "changed": [],
                "findings": [],
                "markdown": "",
                "has_knowledge": False,
            }
        if not changed_map:
            return {
                "status": "no_match",
                "verdict": "ok",
                "changed": [],
                "findings": [],
                "markdown": "",
                "has_knowledge": True,
            }

        check_dir = self._scratch(DM_SCRATCH_KIND_CHECK)
        try:
            k_root = check_dir / "base"
            k_root.mkdir(parents=True, exist_ok=True)

            self._extract_revision_paths_to_dir(
                git, root, policy_base_rev, knowledge_files, k_root, check_dir,
            )

            intent_file = k_root / DM_INTENT_FILE
            if intent_file.is_file():
                try:
                    intent_doc = yaml.safe_load(
                        intent_file.read_text(encoding="utf-8", errors="replace")
                    )
                except yaml.YAMLError:
                    intent_doc = None
                raw_paths = intent_doc.get("paths") if isinstance(intent_doc, dict) else None
                if isinstance(raw_paths, list):
                    extra_files: list[str] = []
                    for entry in raw_paths:
                        cleaned = str(entry or "").strip().strip("/")
                        if not cleaned:
                            continue
                        try:
                            safe_prefix = validate_path(cleaned)
                        except WorkspaceError:
                            continue
                        extra_ls = git(
                            root, "--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only",
                            policy_base_rev, "--", safe_prefix, check=False,
                        )
                        if extra_ls.returncode != 0 or getattr(extra_ls, "truncated", False):
                            raise WorkspaceError(
                                "Decision Memory guard check failed against base branch: extra path listing failed or was truncated",
                                status=409,
                                code=DECISION_MEMORY_CHECK_FAILED,
                            )
                        for erel in (extra_ls.stdout or "").split("\0"):
                            if not erel or not erel.endswith(DM_FILE_EXTENSIONS):
                                continue
                            try:
                                extra_files.append(validate_path(erel))
                            except WorkspaceError:
                                continue
                    if extra_files:
                        self._extract_revision_paths_to_dir(
                            git, root, policy_base_rev, extra_files, k_root, check_dir,
                        )

            try:
                out = okf_guard.check_changed_files(
                    k_root, dict(changed_map), oversize_files=oversize_files
                )
            except ValueError as exc:
                raise WorkspaceError(
                    f"Decision Memory guard check failed against base branch: {exc}",
                    status=409,
                    code=DECISION_MEMORY_CHECK_FAILED,
                ) from exc
            out["has_knowledge"] = True
            return out
        finally:
            self._discard_scratch(check_dir)

    def _evaluate_decision_memory_git(
        self,
        git: Callable,
        root: Path,
        policy_base_rev: str,
        tip: str,
        *,
        diff_base: str = "",
    ) -> dict[str, Any]:
        """Run deterministic OKF `scope` and `guard.expect` checks for `policy_base_rev`..`tip`."""
        base_knowledge_files = self._list_base_knowledge_files(git, root, policy_base_rev)
        if not base_knowledge_files:
            return {
                "status": "no_match",
                "verdict": "ok",
                "changed": [],
                "findings": [],
                "markdown": "",
                "has_knowledge": False,
            }

        resolved_diff_base = diff_base
        if not resolved_diff_base:
            mb_res = git(root, "merge-base", policy_base_rev, tip, check=False)
            resolved_diff_base = (
                (mb_res.stdout or "").strip()
                if mb_res.returncode == 0 and (mb_res.stdout or "").strip()
                else policy_base_rev
            )
        diff_ns = git(
            root, "diff-tree", "-r", "--no-renames", "--name-status", "-z", resolved_diff_base, tip, check=False,
        )
        if diff_ns.returncode != 0 or getattr(diff_ns, "truncated", False):
            raise WorkspaceError(
                "Decision Memory guard check failed against base branch: diff-tree failed or was truncated",
                status=409,
                code=DECISION_MEMORY_CHECK_FAILED,
            )
        changed_paths: list[tuple[str, str]] = []
        tokens = [t for t in (diff_ns.stdout or "").split("\0") if t]
        idx = 0
        while idx + 1 < len(tokens):
            status = tokens[idx].strip()
            if status.startswith(("R", "C")) and idx + 2 < len(tokens):
                changed_paths.append((status, tokens[idx + 2]))
                idx += 3
            else:
                changed_paths.append((status, tokens[idx + 1]))
                idx += 2
        if not changed_paths:
            return {
                "status": "no_match",
                "verdict": "ok",
                "changed": [],
                "findings": [],
                "markdown": "",
                "has_knowledge": True,
            }

        rel_args: list[str] = []
        non_deleted: list[str] = []
        deleted_set: set[str] = set()
        for status, raw_rel in changed_paths:
            rel = validate_path(raw_rel)
            rel_args.append(rel)
            if status.startswith("D"):
                deleted_set.add(rel)
            else:
                non_deleted.append(rel)

        extract_dir = self._scratch(DM_SCRATCH_KIND_HEAD)
        try:
            oversize_files: set[str] = set()
            extracted_head = self._extract_revision_paths_to_dir(
                git, root, tip, non_deleted, None, extract_dir, oversize_out=oversize_files,
            )
            for rel in non_deleted:
                if rel not in extracted_head:
                    oversize_files.add(rel)
        finally:
            self._discard_scratch(extract_dir)

        changed_map: dict[str, str | None] = {}
        for rel in rel_args:
            if rel in deleted_set:
                changed_map[rel] = None
            else:
                changed_map[rel] = extracted_head.get(rel)

        return self._evaluate_decision_memory_changed_map(
            git,
            root,
            policy_base_rev,
            changed_map,
            oversize_files=oversize_files,
            base_knowledge_files=base_knowledge_files,
        )

    def _check_decision_memory_on_publish(
        self,
        git: Callable,
        root: Path,
        policy_base_rev: str,
        tip: str,
    ) -> str:
        """Run deterministic OKF `scope` and `guard.expect` checks against base `knowledge/`.

        Reads `knowledge/` and `.kube-agents/intent.yaml` from `policy_base_rev` (the
        operator-pinned `baseBranch` or `_default_branch_of_remote` on `origin`, never a
        caller-supplied `target`) via `git ls-tree` and `git archive` without checkout.
        Runs `okf_guard.check_changed_files` in-process with zero LLM calls, zero
        subprocesses, and zero sandbox-supplied override flags.
        """
        try:
            out = self._evaluate_decision_memory_git(git, root, policy_base_rev, tip)
        except WorkspaceError as exc:
            if exc.fields.get("code") == DECISION_MEMORY_CHECK_FAILED:
                self._record_decision_memory_check(DECISION_MEMORY_VERDICT_ERROR)
            raise
        if not out.get("has_knowledge"):
            return ""
        markdown = str(out.get("markdown") or "") if out.get("findings") else ""
        if out.get("verdict") == DECISION_MEMORY_VERDICT_BLOCK:
            self._record_decision_memory_check(DECISION_MEMORY_VERDICT_BLOCK)
            msg = (
                "DECISION MEMORY GUARD BLOCKED THIS CHANGE:\n\n"
                f"{markdown}\n\n"
                "Do NOT open this Pull Request. In your final response, quote the "
                "record IDs (DEC-... / LES-...), Breaking PR (#...), Incident Issue (#...), "
                "Revert/Fix PR (#...), and the technical root-cause details verbatim."
            )
            raise WorkspaceError(
                msg,
                status=409,
                code=DECISION_MEMORY_BLOCKED,
                detail=markdown,
            )
        self._record_decision_memory_check(
            DECISION_MEMORY_VERDICT_WARN if markdown else DECISION_MEMORY_VERDICT_ALLOW
        )
        return markdown

    def branch_view(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Whether `branch` exists on the remote, and at which revision.

        The read a caller needs before reusing a branch name. Branch names here
        are derived from the change, so they recur, and a forge that keeps a
        head branch after its proposal is squash-merged or closed -- the
        commonest default -- leaves the old tip in the way of a branch cut afresh from the
        base. Without this, "the branch is gone" and "the branch is still there"
        looked the same from the sandbox, and the second was found out as
        `BRANCH_DIVERGED` after the whole change had been written.

        git against the remote rather than a forge call, like `publish`: which
        refs a remote holds is a question every forge answers the same way.
        """
        bound = self._bind(payload)
        branch = _short_ref(validate_branch(payload.get("branch")))
        bound.ensure()
        root = self._scratch("branch")
        try:
            revision = self._remote_tip(bound, root, branch)
        finally:
            self._discard_scratch(root)
        return bound.stamp(
            {"branch": {"name": branch, "exists": bool(revision), "revision": revision or None}}
        )

    def revision_contains(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Whether `revision` contains `ancestor` on the remote: `{"contains": bool}`.

        The post-merge check's question when a GitOps tool applied a commit
        other than the merge commit: reconcilers track a branch, so a later
        merge carries this one. git against the remote, like `branch-view`:
        `revision`'s commits are fetched into a scratch repository, never
        checked out, and the fetch is stopped at the clone's size ceiling
        (`CLONE_TOO_LARGE`). `revision` is a full id, since it is what is
        fetched; `ancestor` may be abbreviated (a forge can report a
        merge commit by a short id) and is resolved after the fetch. A
        revision the remote does not have is `REVISION_NOT_FOUND`; an
        untrusted certificate or a refused credential is answered by its
        cause, and any other failed fetch is the retryable `FORGE_CALL_FAILED`.
        A revision that starts with `ancestor` contains it without a fetch.
        """
        bound = self._bind(payload)
        ancestor = payload.get("ancestor")
        ancestor = ancestor.strip().lower() if isinstance(ancestor, str) else ""
        if not ANCESTOR_RE.match(ancestor):
            raise WorkspaceError("ancestor must be a hex revision id of 7 to 40 characters")
        revision = validate_revision(payload.get("revision"), "revision")
        if revision.lower().startswith(ancestor):
            return bound.stamp({"contains": True})
        bound.ensure()
        git = bound.git
        root = self._scratch("contains")
        try:
            git(root, "init", "--quiet", "--bare")
            in_repo = functools.partial(git, bare=True)
            last, stopped = [0.0], [False]

            def over_ceiling() -> bool:
                now = time.monotonic()
                if now - last[0] < CLONE_WATCH_SECONDS:
                    return False
                last[0] = now
                stopped[0] = _tree_bytes(root, self.max_clone_bytes) > self.max_clone_bytes
                return stopped[0]

            fetched = in_repo(
                root, "fetch", "--quiet", "--no-tags", "--filter=tree:0", bound.forge.clone_url(bound.repo), revision,
                check=False, stop=over_ceiling,
            )
            remedy = "The history of this one revision is over it; nothing in the request makes the fetch smaller."
            if stopped[0]:
                raise self._clone_too_large(bound.repo, remedy)
            if fetched.returncode != 0:
                stderr = fetched.stderr or ""
                refusal = self._tls_refusal(stderr) or _git_refusal(bound.forge, bound.repo, stderr, "fetch")
                if refusal is not None:
                    raise refusal
                if any(marker in stderr for marker in MISSING_REVISION_MARKERS):
                    raise WorkspaceError(
                        f"{bound.repo} has no revision {revision}",
                        status=404,
                        code="REVISION_NOT_FOUND",
                    )
                raise WorkspaceError(
                    f"could not fetch {revision} from {bound.repo}: git exited {fetched.returncode}",
                    status=502,
                    code="FORGE_CALL_FAILED",
                )
            self._enforce_ceiling(root, bound.repo, remedy=remedy)
            present = in_repo(root, "rev-parse", "--verify", "--quiet", f"{ancestor}^{{commit}}", check=False)
            full = (present.stdout or "").strip()
            contains = present.returncode == 0 and bool(full) and self._is_ancestor(in_repo, root, full, revision)
        finally:
            self._discard_scratch(root)
        return bound.stamp({"contains": contains})

    def branch_delete(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Delete a spent branch: one whose proposal is done with and whose tip it carried.

        The write that lets a derived branch name be used twice. Every refusal
        below is about keeping it to exactly that, because a delete is the one
        write in this table that takes something off the forge rather than
        adding to it.

        The branch must be under `AGENT_BRANCH_PREFIX`. Outside it the branch
        is a person's, or another tool's, and nothing this install learns about
        its history makes it this install's to remove. The prefix is a
        convention, not a lock -- anyone who can push can push under it -- so
        the proposal that carried the tip must also be this install's: opened
        by the credential's own login, from this repository rather than a fork.
        So must every other proposal the branch's history lists: a branch a
        person ever proposed from is theirs too, whatever this install later
        opened on it. All of them, so a history the forge answers in more than
        one page is refused rather than judged on the first. A credential that cannot name itself leaves the prefix and the
        same-repository rule as the bar, the same weaker bar `advance` settles for and for the reason
        `_viewer` gives; one whose lookup failed is refused, since that
        silence is an outage rather than an answer.

        It must not be protected, by the same rule `publish` applies -- the
        remote's own default branch included, which is the one fact about
        "shared" the broker learns from the remote rather than the request.

        No proposal on it may be open. An open proposal is somebody's work in
        review, and its branch is that work.

        And its tip must be the last revision of a merged or closed proposal
        from it. That is what "spent" means, checked rather than claimed: a
        branch that moved on after its proposal closed holds revisions no
        proposal carried, and deleting it would lose them. On the shipped forge
        the revision the proposal carried stays reachable from the proposal
        itself, so what this removes is a name, not work.

        These gates hold against a mistake, not against their own caller: the
        same caller can open a proposal from a branch with `proposal-create`
        and close it, which makes the tip carried and the carrier this
        install's -- the bar `advance` states for itself. What that caller
        still cannot do is lose work: the revision it made carried stays
        reachable from the proposal it opened, and a branch a person proposed
        from is refused above whatever this install opened on it since.

        `revision` is the tip the caller last read, from `branch-view`, and the
        delete is conditional on it: a sibling that published to the same name
        in between wins, and this refuses rather than removing what it pushed.
        A branch that is already gone is not an error -- the caller wanted it
        gone -- and is answered with `deleted: false`.
        """
        bound = self._bind(payload)
        branch = _short_ref(validate_branch(payload.get("branch")))
        expected = validate_revision(payload.get("revision"), "revision")
        if not branch.startswith(AGENT_BRANCH_PREFIX):
            raise WorkspaceError(
                f"{branch} is not under {AGENT_BRANCH_PREFIX}, the namespace this "
                "install publishes in, so it is not this install's to delete.",
                status=409,
                code="BRANCH_NOT_OURS",
            )
        if "proposal-list" not in getattr(bound.forge, "verbs", ()):
            raise ForgeUnsupported(
                f"{bound.forge.name} cannot list proposals in this install, so "
                f"whether {branch} is spent cannot be established and it is not "
                "deleted."
            )
        bound.ensure()
        git = bound.git
        root = self._scratch("branch")
        try:
            git(root, "init", "--quiet")
            git(root, "remote", "add", "origin", bound.forge.clone_url(bound.repo))
            self._refuse_protected(
                git, root, branch, "Deleting it is not something this verb does."
            )
            answer = bound.forge.proposal_list(
                bound.api,
                bound.repo,
                {"state": "all", "source": branch, "limit": PROPOSAL_HISTORY_ON_A_BRANCH},
            )
            proposals = answer.get("proposals") or []
            # Asked on its own rather than read off the history: that is one
            # page, newest first, and an open proposal older than it -- onto a
            # second base, say -- would fall off the end and be closed by the
            # delete.
            opened = bound.forge.proposal_list(
                bound.api, bound.repo, {"state": "open", "source": branch, "limit": 1}
            )
            still_open = [
                item for item in [*(opened.get("proposals") or []), *proposals]
                if item.get("state") == "open"
            ]
            if still_open:
                named = still_open[0].get("url") or "#%s" % (still_open[0].get("number"),)
                raise WorkspaceError(
                    f"{branch} carries an open proposal, {named}. Its branch is "
                    "the work under review, so it is not deleted.",
                    status=409,
                    code="OPEN_PROPOSAL",
                )
            # A proposal is on a branch as its target too: somebody stacked
            # work on it. Deleting a proposal's target closes it, and that
            # proposal is somebody's work in review, not this install's to end.
            stacked = bound.forge.proposal_list(
                bound.api, bound.repo, {"state": "open", "target": branch, "limit": 1}
            )
            onto = [
                item for item in stacked.get("proposals") or []
                if item.get("state", "open") == "open"
            ]
            if onto:
                named = onto[0].get("url") or "#%s" % (onto[0].get("number"),)
                raise WorkspaceError(
                    f"an open proposal, {named}, targets {branch}. Deleting the "
                    "branch would close that proposal, which is somebody's work "
                    "in review, so the branch is not this install's to delete.",
                    status=409,
                    code="BRANCH_NOT_OURS",
                )
            tip = self._remote_tip(bound, root, branch)
            if not tip:
                return bound.stamp(
                    {"branch": {"name": branch, "deleted": False, "revision": None}}
                )
            if tip != expected:
                raise WorkspaceError(
                    f"{branch} is at {tip[:12]} on the remote, not {expected[:12]}, "
                    "so it moved after it was read. Read it again before deleting it.",
                    status=409,
                    code="BRANCH_MOVED",
                )
            carriers = [
                item for item in proposals if str(item.get("sourceRevision") or "") == tip
            ]
            if not carriers:
                raise WorkspaceError(
                    f"{branch} is at {tip[:12]}, which no merged or closed proposal "
                    "from it carried, so it holds revisions that would be lost. "
                    "It is not deleted.",
                    status=409,
                    code="NOT_SPENT",
                )
            self._refuse_a_carrier_not_ours(
                bound, branch, carriers, proposals, complete=not answer.get("truncated")
            )
            # Conditional on the tip just compared, so a publish that lands
            # between the read and this push is refused by the remote rather
            # than silently undone.
            argv = (
                "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{tip}",
                "origin", f":refs/heads/{branch}",
            )
            pushed = git(root, *argv, check=False)
            if pushed.returncode != 0:
                # A lost lease and a push that failed for any other reason
                # exit alike. The tip tells them apart: a caller told
                # BRANCH_MOVED reads again, one told GIT_FAILED retries the
                # same delete against a branch that is no longer spent. Gone
                # is neither: the push reported failure after the remote took
                # it, or something else removed the branch, and either way the
                # caller has what it asked for -- answered as for a branch
                # already gone.
                now = self._remote_tip(bound, root, branch)
                if not now:
                    return bound.stamp(
                        {"branch": {"name": branch, "deleted": False, "revision": None}}
                    )
                if now != tip:
                    raise WorkspaceError(
                        f"{branch} moved to {now[:12]} while it was "
                        f"being deleted at {tip[:12]}, so the delete was refused "
                        "and whatever moved it is kept.",
                        status=409,
                        code="BRANCH_MOVED",
                    )
                refused = _REMOTE_REFUSED.search(pushed.stderr or "")
                if refused:
                    raise WorkspaceError(
                        f"the remote refused to delete {branch} "
                        f"({refused.group(0).strip()[:200]}): a branch rule or "
                        "hook covers it, or this install's credential may not "
                        "delete branches there. Asking again gets the same "
                        "answer, so the branch stays and its name is not usable.",
                        status=409,
                        code="DELETE_REFUSED",
                    )
                refusal = _git_refusal(bound.forge, bound.repo, pushed.stderr, "push")
                if refusal is not None:
                    raise refusal
                raise subprocess.CalledProcessError(
                    pushed.returncode, ["git", *argv], pushed.stdout, pushed.stderr
                )
        finally:
            self._discard_scratch(root)
        return bound.stamp({"branch": {"name": branch, "deleted": True, "revision": tip}})

    def _remote_tip(self, bound: Binding, root: Path, branch: str) -> str:
        """The revision `branch` is at on the remote, or "" when it has none.

        A failed read is not an empty one. `ls-remote --exit-code` exits 2 for
        "no such ref" and something else for a remote it could not ask, and
        answering "" for the second would tell a caller a branch is gone when
        the forge simply did not answer.
        """
        git = bound.git
        if not (root / ".git").exists():
            git(root, "init", "--quiet")
            git(root, "remote", "add", "origin", bound.forge.clone_url(bound.repo))
        listed = git(
            root, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}",
            check=False,
        )
        if listed.returncode == 2:
            return ""
        if listed.returncode != 0:
            refusal = self._tls_refusal(listed.stderr or "")
            if refusal is not None:
                raise refusal
            refusal = _git_refusal(bound.forge, bound.repo, listed.stderr, "ls-remote")
            if refusal is not None:
                raise refusal
            raise WorkspaceError(
                f"could not read {branch} from the remote: "
                f"{(listed.stderr or '').strip() or 'git exited ' + str(listed.returncode)}",
                status=502,
                code="FORGE_CALL_FAILED",
            )
        return _revision_of_ref(listed.stdout, f"refs/heads/{branch}")

    def _refuse_a_carrier_not_ours(
        self,
        bound: Binding,
        branch: str,
        carriers: list[dict[str, Any]],
        history: list[dict[str, Any]],
        complete: bool = True,
    ) -> None:
        """Refuse to delete a branch whose spent proposal this install did not open.

        `carriers` are the proposals from `branch` that carried its tip. One of
        them has to be from this repository and, when the credential can name
        itself, by this install. `history` is every proposal listed from it,
        and when the credential can name itself none of those may be anybody
        else's -- which one page cannot show when there are more, so an
        incomplete `history` is refused too. See `branch_delete` for why each.
        """
        here = bound.repo.casefold()
        ours = [
            item for item in carriers
            if str(item.get("sourceRepo") or "").casefold() == here
        ]
        if not ours:
            raise WorkspaceError(
                f"the proposal that carried {branch}'s tip was not opened from "
                f"{bound.repo}, so the branch is not this install's to delete.",
                status=409,
                code="BRANCH_NOT_OURS",
            )
        try:
            viewer = self._viewer(bound)
        except IdentityUnknown:
            # Not a transient failure: no retry names the account. Refused
            # with its own code, as the `advance` check does.
            raise
        except WorkspaceError as failed:
            raise WorkspaceError(
                f"asking the forge who this credential is failed, so whether "
                f"{branch} is this install's could not be established: {failed}. "
                "Retry; the branch has not been deleted.",
                status=502,
                code="FORGE_CALL_FAILED",
            ) from failed
        if not viewer:
            return
        authors = {str(item.get("author") or "") for item in ours}
        authors.discard("")
        if _login_key(viewer) not in {_login_key(author) for author in authors}:
            named = ", ".join(sorted(authors)) or "an unnamed author"
            raise WorkspaceError(
                f"the proposal that carried {branch}'s tip is {named}'s, not this "
                f"install's ({viewer}), so the branch is not this install's to "
                "delete.",
                status=409,
                code="BRANCH_NOT_OURS",
            )
        if not complete:
            raise WorkspaceError(
                f"{branch} carried at least {len(history)} proposals, a full "
                "page, so whether every one of them was this install's cannot be "
                "established and the branch is not deleted. This is the length "
                "of its history, not a proposal found to be somebody else's.",
                status=409,
                code="BRANCH_NOT_OURS",
            )
        others = [
            item for item in history
            if _login_key(str(item.get("author") or "")) != _login_key(viewer)
        ]
        if others:
            first = others[0]
            named = first.get("url") or "#%s" % (first.get("number"),)
            raise WorkspaceError(
                f"{branch} also carried {named}, "
                f"{first.get('author') or 'an unnamed author'}'s rather than this "
                f"install's ({viewer}), so the branch is not only this install's "
                "and is not deleted.",
                status=409,
                code="BRANCH_NOT_OURS",
            )

    def automerge_switch_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Close the pending switch proposals of the opposite state, and delete their branches.

        The first half of a switch run of `automerge_switch.py`, as one fixed
        operation. It is no verb of `route_table`. `payload` holds exactly
        `repo`, `kind`, `environment` and `state` (`switch_run_request`). The
        operation reads every open proposal of the repository and keeps each
        whose source matches, as a whole name, the form of the switch branch
        of the opposite state for the kind and the environment
        (`is_switch_branch`). It takes no branch name and no proposal number
        from the caller. It edits no file and opens no proposal.

        Each kept proposal that is the install's own
        (`_switch_proposal_not_ours`) is closed through `proposal_close`. Its
        branch is then deleted through `branch_delete`, so each check of that
        verb holds. The delete comes after the close, so it is best effort, as
        in the script: the run goes on, and the answer says that the branch is
        kept. For a refusal it names the refusal's code, or its status when it
        has no code. For a git failure it names SWITCH_BRANCH_KEPT_GIT_FAILED,
        and the log gets git's return code and nothing of its output. A branch
        that was already gone has `branchDeleted` false and no `branchKept`. A
        close that fails is raised. Each close is logged right behind its
        delete attempt, so a run that fails later leaves a record of what it
        closed.

        A forge that cannot list or close proposals is refused before a write,
        and so is a list of open proposals that is longer than
        SWITCH_RUN_MAX_PAGES pages. With no such proposal the two lists of the
        answer are empty, so the operation is safe to ask again.
        """
        repo, kind, environment, state = switch_run_request(payload)
        bound = self._bind({"repository": repo})
        for verb in SWITCH_RUN_FORGE_VERBS:
            if verb not in getattr(bound.forge, "verbs", ()):
                raise ForgeUnsupported(
                    f"{bound.forge.name} does not serve {verb} in this install, so a "
                    "switch run closes nothing there."
                )
        opposite = SWITCH_OPPOSITE_STATE[state]
        pending = sorted(
            (
                item for item in self._every_open_proposal(bound)
                if is_switch_branch(str(item.get("source") or ""), opposite, kind, environment)
            ),
            key=lambda item: item["number"],
        )
        ours: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        # Each proposal is judged before the first write, so a login lookup
        # that fails closes nothing. The lookup is made one time for a run.
        login = functools.cache(lambda: self._viewer(bound))
        for item in pending:
            reason = self._switch_proposal_not_ours(bound, item, login)
            if reason is None:
                ours.append(item)
                continue
            skipped.append(
                {
                    SWITCH_ENTRY_NUMBER_KEY: item["number"],
                    SWITCH_ENTRY_URL_KEY: str(item.get("url") or ""),
                    SWITCH_ENTRY_BRANCH_KEY: str(item["source"]),
                    SWITCH_ENTRY_REASON_KEY: reason,
                }
            )
        closed: list[dict[str, Any]] = []
        for item in ours:
            number, branch = item["number"], str(item["source"])
            self.proposal_close({"repository": repo, "number": number})
            entry: dict[str, Any] = {
                SWITCH_ENTRY_NUMBER_KEY: number,
                SWITCH_ENTRY_URL_KEY: str(item.get("url") or ""),
                SWITCH_ENTRY_BRANCH_KEY: branch,
                SWITCH_ENTRY_BRANCH_DELETED_KEY: False,
            }
            try:
                deleted = self.branch_delete(
                    {"repository": repo, "branch": branch, "revision": str(item.get("sourceRevision") or "")}
                )
                entry[SWITCH_ENTRY_BRANCH_DELETED_KEY] = bool(deleted["branch"]["deleted"])
            except WorkspaceError as kept:
                entry[SWITCH_ENTRY_BRANCH_KEPT_KEY] = str(kept.fields.get("code") or kept.status)
            except subprocess.CalledProcessError as failed:
                # git's stderr can hold a credential, and this module has no
                # redactor for it: the return code alone goes to the log.
                LOGGER.warning(SWITCH_RUN_GIT_FAILED_LOG, failed.returncode, bound.repo, number)
                entry[SWITCH_ENTRY_BRANCH_KEPT_KEY] = SWITCH_BRANCH_KEPT_GIT_FAILED
            # At once, not after the run: a later close that fails is raised,
            # and this line is then the record of what the run closed.
            LOGGER.info(
                SWITCH_RUN_CLOSED_LOG, bound.repo, number, branch,
                entry[SWITCH_ENTRY_BRANCH_DELETED_KEY], entry.get(SWITCH_ENTRY_BRANCH_KEPT_KEY, ""),
            )
            closed.append(entry)
        return bound.stamp(
            {
                SWITCH_ANSWER_KEY: {
                    SWITCH_STATE_FIELD: state,
                    SWITCH_KIND_FIELD: kind,
                    SWITCH_ENVIRONMENT_FIELD: environment,
                    SWITCH_CLOSED_KEY: closed,
                    SWITCH_SKIPPED_KEY: skipped,
                }
            }
        )

    def _every_open_proposal(self, bound: Binding) -> list[dict[str, Any]]:
        """Every open proposal of the repository, read page by page, or a refusal.

        The list is whole when a page says that it is the last. A list that is
        still not whole after SWITCH_RUN_MAX_PAGES pages is refused. The list
        of the forge can move between two pages: a proposal that is read two
        times is kept one time, and a proposal that the walk misses stays open
        until a later run finds it.
        """
        found: dict[Any, dict[str, Any]] = {}
        for page in range(1, SWITCH_RUN_MAX_PAGES + 1):
            answer = bound.forge.proposal_list(
                bound.api, bound.repo, {"state": OPEN_PROPOSAL_STATE, "limit": MAX_PAGE_SIZE, "page": page}
            )
            for item in answer.get("proposals") or []:
                found.setdefault(item.get("number"), item)
            if not answer.get("truncated"):
                return list(found.values())
        raise WorkspaceError(
            f"{bound.repo} has more than {SWITCH_RUN_MAX_PAGES * MAX_PAGE_SIZE} open proposals, "
            "so the pending switch proposals cannot be established and none is closed.",
            status=SWITCH_RUN_LIST_INCOMPLETE_STATUS,
            code=SWITCH_RUN_LIST_INCOMPLETE_CODE,
        )

    def _switch_proposal_not_ours(
        self, bound: Binding, proposal: Mapping[str, Any], login: Callable[[], str]
    ) -> str | None:
        """Why a switch run leaves `proposal` open, or None when it is the install's own.

        The bar that `_refuse_a_carrier_not_ours` holds a delete to. The
        proposal is from this repository and not from a fork. When the
        credential can name itself, the proposal is also by that login. An
        empty login leaves the same-repository rule as the bar. A login lookup
        that failed is raised. `login` is the run's lookup of the credential's
        login, asked only for a proposal of this repository.
        """
        if str(proposal.get("sourceRepo") or "").casefold() != bound.repo.casefold():
            return SWITCH_SKIPPED_FORK
        try:
            viewer = login()
        except IdentityUnknown:
            raise
        except WorkspaceError as failed:
            raise WorkspaceError(
                "asking the forge who this credential is failed, so whether a pending switch "
                f"proposal is this install's could not be established: {failed}. Retry; nothing was closed.",
                status=SWITCH_RUN_LOGIN_FAILED_STATUS,
                code=SWITCH_RUN_LOGIN_FAILED_CODE,
            ) from failed
        if viewer and _login_key(str(proposal.get("author") or "")) != _login_key(viewer):
            return SWITCH_SKIPPED_AUTHOR
        return None

    def _refuse_protected(
        self, git: Callable, root: Path, branch: str, advice: str
    ) -> None:
        """Refuse a branch no write door may move, whatever the request says.

        Which branch the remote calls its default, from the remote and not from
        the request. The broker enforces protected branch policy across all
        write doors: main, master, production, the remote default branch, any
        operator-configured base override, every pinned base on every
        repository, and any run/** branch. `publish` refuses a direct push to
        one and `branch-delete` refuses to remove one.
        `root` must already have `origin`.
        """
        default = self._default_branch_of_remote(git, root, self._tls_refusal)
        protected_branches = {"main", "master", "production"}
        if default:
            protected_branches.add(default.casefold())
        base_override = (
            self.base_branch
            or os.environ.get("CREDENTIAL_PROXY_BASE_BRANCH", "").strip()
            or os.environ.get("GITOPS_BASE_BRANCH", "").strip()
        )
        if base_override:
            protected_branches.add(_short_ref(base_override).casefold())
        # A pin is stored in its one canonical spelling, so it is protected
        # under exactly the name proposals target, not re-read here.
        protected_branches.update(
            pinned.casefold() for pinned in self.pinned_bases.values()
        )

        normalized_branch = _short_ref(branch)
        if (
            normalized_branch.casefold() in protected_branches
            or normalized_branch.casefold().startswith("run/")
        ):
            raise WorkspaceError(
                f"{branch} is a protected, default, or run branch. {advice}",
                status=409,
                code="PROTECTED_BRANCH",
            )

    @staticmethod
    def _default_branch_of_remote(
        git: Callable,
        root: Path,
        tls_refusal: Callable[[str], WorkspaceError | None] = tls_refusal_default,
    ) -> str:
        """The branch the remote's HEAD points at, or "" if it says nothing.

        `ls-remote --symref` prints `ref: refs/heads/<name>\tHEAD` first when
        the remote advertises a symbolic HEAD. A remote that advertises none --
        an empty repository, or a server that hides it -- yields "", and the
        caller treats that as "no default to protect" rather than as a
        refusal, because there is nothing to compare against. A certificate
        that fails is not "says nothing": it is raised by its cause.
        """
        listed = git(root, "ls-remote", "--symref", "origin", "HEAD", check=False)
        if getattr(listed, "returncode", 0) != 0:
            refusal = tls_refusal(listed.stderr or "")
            if refusal is not None:
                raise refusal
        for line in (listed.stdout or "").splitlines():
            if line.startswith("ref: refs/heads/") and line.rstrip().endswith("HEAD"):
                return line[len("ref: refs/heads/"):].split("\t", 1)[0].strip()
        return ""

    @staticmethod
    def _is_ancestor(
        git: Callable, root: Path, ancestor: str, descendant: str
    ) -> bool:
        if not ancestor:
            return False
        result = git(
            root, "merge-base", "--is-ancestor", ancestor, descendant, check=False
        )
        return result.returncode == 0

    # ---- collaboration verbs -------------------------------------------

    def _require_open_proposal(self, bound: Binding, branch: str) -> None:
        """Refuse unless `branch` already carries an open proposal.

        One extra list on the `advance` path only, which is the second and
        later rounds of a proposal the caller already opened -- not the first
        publish of anything. What it establishes is that such a proposal is
        open on the forge and that this install is the one who opened it, the
        second only where the credential can say who it is and the forge names
        the proposal's author. It does not establish that the install opened it
        *before* this request: the same caller can call `proposal-create` one
        verb earlier. See the comment at the call site for what that does and
        does not buy.

        A forge that does not serve `proposal-list` is left alone. `publish`
        holds no forge otherwise -- it is git against a URL, which is what makes
        the seam a seam -- and a forge with no proposals has no branch this
        could be the second round of, so there is nothing for the check to
        establish. The refusals that do not come from the request, the
        default-branch one above chief among them, still stand there.
        """
        if "proposal-list" not in getattr(bound.forge, "verbs", ()):
            return
        answer = bound.forge.proposal_list(
            bound.api,
            bound.repo,
            {"state": "open", "source": branch, "limit": OPEN_PROPOSALS_ON_A_BRANCH},
        )
        proposals = answer.get("proposals") or []
        if not proposals:
            raise WorkspaceError(
                f"`advance` says {branch} is a proposal branch this copy was "
                "cloned in order to add to, but no open proposal on this "
                "repository has it as its source. Publish a branch of your own "
                "and open a proposal onto it.",
                status=409,
                code="CLONED_BRANCH",
            )
        # Whose proposal it is, when both halves of the question can be
        # answered. A long-lived branch carrying somebody else's open proposal
        # -- the `release-1.2` back-merge every GitOps repository has one of --
        # otherwise satisfies the bar with nothing under this install's name at
        # all, which is the incident with an extra step rather than a cost.
        try:
            viewer = self._viewer(bound)
        except IdentityUnknown:
            # The forge cannot name this install's account, and no retry
            # changes that: refused with its own code, which names the fix.
            raise
        except WorkspaceError as failed:
            # A lookup that did not happen is not a credential that cannot
            # say, and settling for the weaker bar on it would drop the
            # ownership half of this check on exactly the branch it was added
            # for. Refused with the transport's own code rather than
            # `CLONED_BRANCH`: what is known is that the question could not be
            # asked, and reporting that as "the proposal is somebody else's"
            # would be a guess that sends the caller to rename a branch over
            # what a retry fixes.
            raise WorkspaceError(
                f"`advance` says {branch} is a proposal branch this copy was "
                "cloned in order to add to, and an open proposal on it exists, "
                "but asking the forge who this credential is failed, so whether "
                "that proposal is this install's could not be established: "
                f"{failed}. Retry; the branch has not been moved.",
                status=502,
                code="FORGE_CALL_FAILED",
            ) from failed
        authors = {str(item.get("author") or "") for item in proposals}
        authors.discard("")
        keys = {_login_key(author) for author in authors}
        if viewer and authors and _login_key(viewer) not in keys:
            # Named as the forge spells them, not as they were compared: the
            # normalisation is this broker's business, and a refusal that
            # reports a login nobody can search for is a worse refusal.
            named = ", ".join(sorted(authors))
            raise WorkspaceError(
                f"`advance` says {branch} is a proposal branch this copy was "
                f"cloned in order to add to, but the open proposal on it is "
                f"{named}'s, not this install's ({viewer}). Adding to it moves "
                "a branch whose proposal this install does not own. Publish a "
                "branch of your own and open a proposal onto it.",
                status=409,
                code="CLONED_BRANCH",
            )

    def require_agent_proposal(self, verb: str, payload: dict[str, Any]) -> None:
        """Refuse a profile caller's write unless what it touches is this install's own.

        Called by the credential proxy for the profile role only (#3993), after
        the permit and the managed list and before the verb runs; the shell's
        `publish` and `proposal-update` never come through here. The permit
        says the requester asked for a change, not which proposal, so this
        holds the change to proposals and branches the install itself made:

          * `proposal-update`: the proposal must be the install's own by
            `forge.is_agent_pull_request` -- opened by the credential's login,
            from a branch under `AGENT_BRANCH_PREFIX`, in this repository rather
            than a fork. Read through the forge's own proposal view, and the
            login through `_viewer`. Without it a profile worker under the
            permit could retitle a person's proposal or strip its hold label.
          * `publish`: the branch must be under `AGENT_BRANCH_PREFIX`, the rule
            `branch-delete` applies. Whenever the branch carries an open
            proposal, every open proposal on it must pass the same
            `is_agent_pull_request` bar, `advance` or not: a publish without it
            still fast-forwards an existing remote branch, so keying the check
            on the field would let a profile worker add commits to a person's
            proposal by leaving it out. A list that came back full or truncated
            is refused, since the proposals past it are unread. `advance` also
            needs at least one open proposal, as it does for every caller. A
            branch under the prefix with no open proposal stays publishable.
            The bar `_require_open_proposal` keeps for the shell -- an open
            proposal, the author compared only when the credential can name
            itself -- is weaker on purpose there and is left as it is.
          * `proposal-update` also carries no label field (`labelsAdd`,
            `labelsRemove`, or any key naming labels) and nothing beyond
            PROFILE_PROPOSAL_UPDATE_FIELDS: on an owned proposal it may change
            the title and body, never add `lgtm` or remove a hold.
          * Branch names are taken in their one canonical spelling: a `branch`
            or `source` that `_short_ref` would shorten (`refs/heads/x`,
            `heads/x`) is refused, because `publish` pushes the name as given
            and `heads/platform-agent/x` would land as
            `refs/heads/heads/platform-agent/x`.
          * `proposal-create`: the source must be a branch under
            `AGENT_BRANCH_PREFIX` in this repository. The adapters open a
            proposal from the bound repository's own branch, and
            `validate_branch` already refuses `owner:branch`; the payload may
            carry no field beyond the ones every adapter reads
            (PROFILE_PROPOSAL_CREATE_FIELDS), so a field naming another
            repository is refused rather than left for a later adapter to
            honour.
          * None of the three reaches `SCHEDULE_BRANCH_NAMESPACE` or a branch
            below it (`ScheduleBranchRefused`), whatever the bullets above
            admit: the `branch` of a `publish`, the `source` and the `target`
            of a `proposal-create`, and the head branch that the forge names
            for a `proposal-update`.

        A credential that cannot name itself refuses: `is_agent_pull_request`
        answers no for an empty viewer. A lookup that failed is the forge's
        error, raised with its own status, never read as "not ours".
        """
        # Imported here: forge.py is the agent-side forge module, and this is
        # the one place the broker borrows its ownership predicate, so the two
        # sides share one definition of "the agent's own proposal".
        import forge as agent_forge

        bound = self._bind(payload)
        if verb == "publish":
            branch = _canonical_branch(payload.get("branch"), "branch")
            if not branch.startswith(AGENT_BRANCH_PREFIX):
                raise ProposalNotOurs(
                    f"{branch} is not under {AGENT_BRANCH_PREFIX}, the namespace this "
                    "install publishes in; a profile task publishes only a branch of "
                    "its own there."
                )
            if schedule_branch_reserved(branch):
                raise ScheduleBranchRefused(branch)
            if "proposal-list" not in getattr(bound.forge, "verbs", ()):
                raise ProposalNotOurs(
                    f"{bound.forge.name} cannot list proposals here, so whether {branch} "
                    "carries somebody else's proposal cannot be established."
                )
            answer = bound.forge.proposal_list(
                bound.api,
                bound.repo,
                {"state": "open", "source": branch, "limit": OPEN_PROPOSALS_ON_A_BRANCH},
            )
            proposals = answer.get("proposals") or []
            if answer.get("truncated") or len(proposals) >= OPEN_PROPOSALS_ON_A_BRANCH:
                raise ProposalNotOurs(
                    f"{branch} carries at least {len(proposals)} open proposals, a full page, "
                    "so whether every one is this install's cannot be established."
                )
            if payload.get("advance") and not proposals:
                raise ProposalNotOurs(
                    f"`advance` says {branch} carries a proposal to add to, but no open "
                    "proposal on this repository has it as its source."
                )
            if not proposals:
                return
            viewer = self._viewer(bound)
            strangers = [
                item for item in proposals
                if not agent_forge.is_agent_pull_request(_as_pull_request(agent_forge, item), bound.repo, viewer, hostless=True)
            ]
            if strangers:
                named = strangers[0].get("url") or "#%s" % (strangers[0].get("number"),)
                raise ProposalNotOurs(
                    f"{branch} carries an open proposal that is not this install's own "
                    f"({named}), so a profile task does not publish to it."
                )
            return
        if verb == "proposal-create":
            extra = sorted(set(payload) - PROFILE_PROPOSAL_CREATE_FIELDS)
            if extra:
                raise ProposalNotOurs(
                    f"proposal-create from a profile task takes only "
                    f"{', '.join(sorted(PROFILE_PROPOSAL_CREATE_FIELDS))}; {extra[0]!r} is refused, "
                    "since a proposal opens only from this repository's own branch."
                )
            # `owner:branch`, the cross-repository head form, is refused here:
            # a colon is no branch character.
            source = _canonical_branch(payload.get("source"), "source")
            if not source.startswith(AGENT_BRANCH_PREFIX):
                raise ProposalNotOurs(
                    f"{source} is not under {AGENT_BRANCH_PREFIX}, so a profile task does "
                    "not open a proposal from it."
                )
            if schedule_branch_reserved(source):
                raise ScheduleBranchRefused(source)
            # A proposal into a schedule's branch would write it at the merge.
            # A target that is no text is refused where the verb validates it.
            target = payload.get("target")
            if isinstance(target, str) and schedule_branch_reserved(target):
                raise ScheduleBranchRefused(f"the target {target}")
            return
        if verb == "proposal-update":
            # Before the proposal is read: no label edit, and no field beyond
            # the text, whoever owns the proposal (see ProfileLabelsRefused).
            labelled = sorted(key for key in payload if "label" in str(key).casefold())
            if labelled:
                raise ProfileLabelsRefused(
                    f"a profile task does not edit labels ({labelled[0]!r}); a hold or "
                    "approval label is a person's call. Update the title or body only."
                )
            extra = sorted(set(payload) - PROFILE_PROPOSAL_UPDATE_FIELDS)
            if extra:
                raise ProposalNotOurs(
                    f"proposal-update from a profile task takes only "
                    f"{', '.join(sorted(PROFILE_PROPOSAL_UPDATE_FIELDS))}; {extra[0]!r} is refused."
                )
            number = validate_number(payload.get("number"))
            viewer = self._viewer(bound)
            view = bound.forge.proposal_view(bound.api, bound.repo, {"number": number})
            proposal = view.get("proposal") or {}
            if not agent_forge.is_agent_pull_request(_as_pull_request(agent_forge, proposal), bound.repo, viewer, hostless=True):
                raise ProposalNotOurs(
                    f"proposal #{number} is not this install's own (opened by its login, "
                    f"from a branch under {AGENT_BRANCH_PREFIX}, in this repository), so a "
                    "profile task does not update it."
                )
            # The head branch as the forge reads it; the ownership bar above
            # held it to a name under AGENT_BRANCH_PREFIX.
            head = str(proposal.get("source") or "")
            if schedule_branch_reserved(head):
                raise ScheduleBranchRefused(f"the head branch of proposal #{number}, {head},")
            return
        raise ProposalNotOurs(f"{verb} is not a write this check knows, so it is refused")

    def require_unattended_proposal_states(self, verb: str, payload: dict[str, Any]) -> None:
        """Refuse an unattended `publish` or `proposal-update` for a proposal that a person holds.

        The proposal rule of row 8 of docs/designs/unattended-write-permit.md,
        over the two reads of the forge's adapter. For `publish` it asks
        `Forge.branch_proposals` for the proposals that have the branch as
        their head: each open one, and each closed one that is not merged. For
        `proposal-update` the proposal is the one of the request's number. It
        then asks `Forge.proposal_armed_states` for each proposal and raises
        `ProposalStateRefused` for the first one that
        `unattended_write_proposal_refusal` refuses. A branch with no proposal
        passes.

        It raises `ProposalStateRefused` where it cannot say: for an adapter's
        `ProposalStateUnread` (a forge that builds no such read, a stub, an
        answer that the adapter could not read), for an answer of another form
        than the contract's, and for a verb that is not one of
        `UNATTENDED_WRITE_PROPOSAL_VERBS`. A forge call that failed is no such
        refusal: its error goes up with the forge's own status. The errors of
        an adapter's read of the repository before the list of a branch go up
        as they are too: `RepositoryNameDiffers`, and the error of a read that
        did not answer. A request of
        another form is refused before a read, as the ownership bar refuses
        it: a branch name that is no bare branch name with `ProposalNotOurs`,
        and no number with the error of `validate_number`. Each of these ends
        with no write, because the caller writes only after this returns.

        The reads are at the time of the call. The caller asks only for a
        write under the unattended permit, with the payload that the verb
        gets, behind its gates on the repository and the branch, directly
        before the write, and outside each block that catches the errors of a
        forge call: inside such a block a refusal would read as a skip.

        Nothing calls this yet. The gate does not read the unattended permit
        (`credential_proxy.profile_vcs_refusal`), so no credential reaches a write
        under it; the change that makes the gate read the permit asks this for
        the write.
        """
        if verb not in UNATTENDED_WRITE_PROPOSAL_VERBS:
            raise ProposalStateRefused(UNATTENDED_WRITE_PROPOSAL_VERB_REFUSAL.format(verb=verb))
        bound = self._bind(payload)
        try:
            if verb == UNATTENDED_WRITE_PUBLISH_VERB:
                branch = _canonical_branch(payload.get(PROPOSAL_RULE_BRANCH_FIELD), PROPOSAL_RULE_BRANCH_FIELD)
                answer = bound.forge.branch_proposals(bound.api, bound.repo, {PROPOSAL_RULE_BRANCH_FIELD: branch})
                numbers = _branch_proposal_numbers(answer)
                if numbers is None:
                    raise ProposalStateRefused(UNATTENDED_WRITE_PROPOSALS_UNREAD_REFUSAL.format(branch=branch))
            else:
                numbers = [validate_number(payload.get(PROPOSAL_RULE_NUMBER_FIELD))]
            for number in numbers:
                states = bound.forge.proposal_armed_states(bound.api, bound.repo, {PROPOSAL_RULE_NUMBER_FIELD: number})
                refusal = unattended_write_proposal_refusal(number, states)
                if refusal is not None:
                    raise ProposalStateRefused(refusal)
        except ProposalStateUnread as unread:
            raise ProposalStateRefused(str(unread)) from unread

    def _viewer(self, bound: Binding) -> str:
        """The login this credential authenticates as, or "" when it cannot say.

        Empty is a real answer and not a failure: `whoami` is documented to
        return it for a credential that cannot introspect itself, and a forge
        that declares no transport this broker builds -- the directory-backed
        one the tests run against -- has nowhere to ask. The caller treats "" as
        "do not compare", which leaves the weaker bar in place rather than
        refusing every `advance` on such an install.

        Which is why only the second of those is caught here. A forge with no
        transport cannot answer the question at all, and never will; a
        transport whose call failed would have answered, and its silence is an
        outage wearing the same clothes. Turning that into "" is how the weaker
        bar arrives on an install that was meant to have the stronger one, so
        it is left to the caller to refuse.
        """
        try:
            return bound.whoami()
        except ForgeUnsupported:
            return ""

    def _forge_verb(
        self,
        verb: str,
        payload: dict[str, Any],
        pinned_target: bool = False,
        draft_only: bool = False,
    ) -> dict[str, Any]:
        if verb in WRITE_VERBS:
            refuse_dial_gated_labels(payload)
        bound = self._bind(payload)
        if verb in DRAFT_TEXT_VERBS and proposal_draft_mode():
            # Before any forge call: what the forge then answers about a draft
            # is not something this text could have caused.
            refuse_draft_quick_actions(bound.forge, payload)
        # The broker's own label is no caller's to write, on any forge, and the
        # refusal makes no call (`proposal_practice_label` writes it directly).
        reserved = automerge_eligibility.reserved_label_refusal(verb, payload)
        if reserved:
            raise WorkspaceError(reserved, status=403, code="RESERVED_LABEL")
        # Before anything else that could spend a call: a forge with no labels
        # refuses a label field by name, so a filter is not silently ignored
        # and a label write does not look done. Only for a verb the forge
        # serves (and `label-ensure`, which is the labels gap itself): an issue
        # verb on a forge with no issue tracker is refused for that, which is
        # the real gap, before its label field is looked at.
        if verb == "label-ensure" or verb in bound.forge.verbs:
            bound.forge.refuse_labels(verb, payload)
        if pinned_target:
            # Before the method is looked up and before `bound.api`, so a
            # refused target makes no forge call and spends no credential.
            base = self._refuse_off_base(bound.forge, bound.repo, payload.get("target"))
            if base is not None:
                payload = {**payload, "target": base}
        if draft_only:
            # After every refusal the request alone decides, so a request that
            # was going to be refused does not spend the call this can make.
            self._refuse_where_no_draft(bound)
        method = getattr(bound.forge, verb.replace("-", "_"))
        return bound.stamp(method(bound.api, bound.repo, payload))

    @staticmethod
    def _refuse_decision_override_labels(payload: dict[str, Any]) -> None:
        """Refuse agent attempts to create or apply `decision-override:*` labels."""
        candidates: list[Any] = []
        if "name" in payload:
            candidates.append(payload.get("name"))
        for field in ("labels", "labelsAdd"):
            vals = payload.get(field)
            if isinstance(vals, list):
                candidates.extend(vals)
        for item in candidates:
            if isinstance(item, str) and item.strip().casefold().startswith(DECISION_OVERRIDE_PREFIX):
                raise WorkspaceError(
                    f"label {item.strip()!r} is reserved for human reviewers on the forge and cannot be set by an agent.",
                    status=403,
                    code=FORBIDDEN_LABEL,
                )

    def proposal_create(self, payload):
        self._refuse_decision_override_labels(payload)
        send_payload = self._strip_spoofed_track_record(payload)
        draft_mode = proposal_draft_mode()
        if draft_mode:
            # The install's rule, not the caller's choice: every proposal, a
            # revert included, opens as a draft. A forge known not to make
            # one is refused inside `_forge_verb`, before anything is opened.
            send_payload = {**send_payload, "draft": True}
            try:
                created = self._forge_verb("proposal-create", send_payload, pinned_target=True, draft_only=True)
            except WorkspaceError as exc:
                if exc.status != DRAFT_REFUSED_STATUS:
                    raise
                # The forge's own line stays in `detail`; this says why a draft was asked for.
                raise WorkspaceError(f"{exc} {DRAFT_MODE_REFUSED_NOTE}", status=exc.status, **exc.fields) from exc
            not_a_draft = self._not_a_draft(send_payload, created)
        else:
            created = self._forge_verb("proposal-create", send_payload, pinned_target=True)
            not_a_draft = None
        if isinstance(created, dict):
            prop = created.get("proposal")
            num = prop.get("number") if isinstance(prop, dict) else None
            if type(num) is int and num > 0:
                if self._auto_label_risk:
                    bound = self._bind(send_payload)
                    raw_sha = str(prop.get("sourceRevision") or "")
                    expected_sha = raw_sha if _OBJECT_ID.fullmatch(raw_sha) else ""
                    if expected_sha:
                        risk_res = self._best_effort_risk_label(
                            bound, send_payload, num, expected_head_sha=expected_sha
                        )
                        if isinstance(risk_res, dict):
                            created["risk"] = _risk_summary_payload(risk_res)
                            if isinstance(risk_res.get("applied_labels"), list):
                                prop["labels"] = list(risk_res["applied_labels"])
                if self._track_record_reader is not None:
                    self._best_effort_track_record(self._bind(send_payload), send_payload, prop)
                self._note_opened(send_payload, prop)
        if not_a_draft is not None:
            # Raised only now: the proposal is open on the forge, so it has
            # had its risk verdict and track record like any other.
            raise not_a_draft
        return created

    @staticmethod
    def _draft_support_key(forge: Any) -> tuple[str, tuple[str, ...]]:
        """One configured forge: its provider and the hosts it serves.

        Not the provider's name alone: two hosts of one provider are two
        instances, on releases of their own.
        """
        return (forge.name, tuple(sorted(forge.hosts)))

    def _makes_drafts(self, bound: Binding) -> bool | None:
        """Whether the bound forge can open a draft: remembered per forge, asked when the memory is old.

        `None` is "could not tell" and is never remembered, so the next
        proposal asks again. A "cannot" learned from a proposal the forge
        opened ready for review does not grow old: only that forge reading
        its own release and answering that it can lifts it.
        """
        forge = bound.forge
        key = self._draft_support_key(forge)
        with self._draft_support_lock:
            known = self._draft_support.get(key)
        seen_opened = known is not None and known[2]
        if known is not None and time.monotonic() < known[0]:
            return known[1]
        if seen_opened and not forge.reads_draft_support:
            # Its answer is a constant that the opened proposal already disproved.
            return False
        try:
            verdict = forge.makes_drafts(bound.api, bound.repo)
        except Exception as exc:  # noqa: BLE001 -- not knowing is an answer; the create still asks for a draft
            LOGGER.info("draft mode: could not ask forge=%s whether it makes drafts type=%s: %s",
                        forge.name, type(exc).__name__, str(exc)[:DRAFT_SUPPORT_LOG_CHARS])
            verdict = None
        if verdict is None:
            if not seen_opened:
                return None
            # Still unable, and not asked again on every refusal.
            self._remember_draft_support(forge, False, opened_ready=True)
            return False
        self._remember_draft_support(forge, bool(verdict), opened_ready=seen_opened and not verdict)
        return bool(verdict)

    def _remember_draft_support(self, forge: Any, verdict: bool, opened_ready: bool = False) -> None:
        """Keep one forge's answer for `DRAFT_SUPPORT_MEMORY_SECONDS`, and log only when it changes."""
        key = self._draft_support_key(forge)
        with self._draft_support_lock:
            known = self._draft_support.get(key)
            self._draft_support[key] = (time.monotonic() + DRAFT_SUPPORT_MEMORY_SECONDS, verdict, opened_ready)
        before = known[1] if known is not None else True
        hosts = ",".join(key[1])
        if before and not verdict:
            LOGGER.warning("draft mode: forge=%s hosts=%s cannot open a draft, so every proposal there is refused "
                           "while %s is on", forge.name, hosts, PROPOSAL_DRAFT_ENV)
        elif verdict and not before:
            LOGGER.warning("draft mode: forge=%s hosts=%s can open a draft again; proposals there are no longer "
                           "refused", forge.name, hosts)

    def _refuse_where_no_draft(self, bound: Binding) -> None:
        """Refuse a proposal, before it is opened, on a forge known not to make drafts."""
        if self._makes_drafts(bound) is False:
            raise WorkspaceError(DRAFT_UNSUPPORTED_REFUSAL, status=409, code=DRAFT_UNSUPPORTED_CODE)

    def _not_a_draft(self, payload: dict[str, Any], created: Any) -> ProposalOpenedNotDraft | None:
        """The refusal to raise when the forge opened the proposal ready for review while draft mode is on.

        None when it is a draft. Returned, not raised, so the caller finishes
        what follows every create first; it carries the forge's answer in
        `created` for the HTTP layer, which records the write it was.

        Reached only where the check before the create could not tell. The
        proposal is left as the forge made it, for a person to close or
        review; the forge is remembered as unable, and that memory does not
        grow old (`_makes_drafts`), so the next one is refused unopened.
        """
        prop = created.get("proposal") if isinstance(created, dict) else None
        if isinstance(prop, dict) and prop.get("draft") is True:
            return None
        self._remember_draft_support(self._bind(payload).forge, False, opened_ready=True)
        number = prop.get("number") if isinstance(prop, dict) else None
        url = prop.get("url") if isinstance(prop, dict) else None
        fields: dict[str, Any] = {"code": DRAFT_NOT_MADE_CODE}
        if type(number) is int and number > 0:
            where = DRAFT_NOT_MADE_OPEN.format(number=number)
            fields["number"] = number
        else:
            where = DRAFT_NOT_MADE_OPEN_UNNUMBERED
        if isinstance(url, str) and url:
            where = f"{where} {DRAFT_NOT_MADE_URL.format(url=url)}"
            fields["url"] = url
        refusal = ProposalOpenedNotDraft(f"{DRAFT_NOT_MADE_LEAD} {where} {DRAFT_NOT_MADE_NEXT}", status=409, **fields)
        refusal.created = created
        return refusal

    def _note_opened(self, payload: dict[str, Any], proposal: dict[str, Any]) -> None:
        """Add a proposal this broker just opened to the kept listing, so its readers see it before the next refresh."""
        if self.proposal_listings is None:
            return
        try:
            bound = self._bind(payload)
            self.proposal_listings.opened(bound.forge, bound.repo, proposal)
        except Exception as exc:  # noqa: BLE001 -- the proposal is open; the next refresh lists it
            LOGGER.warning("proposal listing: an opened proposal was not added type=%s", type(exc).__name__)

    def proposal_listing(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The kept listing of the install's open proposals, read from memory; no forge call.

        `repository` answers that one repository, and without it every managed
        one. `maxAge` is the oldest listing, in seconds, the caller accepts: a
        repository read longer ago, or never since the broker started, is
        answered `unknown` with no rows (`proposal_listing.ProposalListing.read`).
        """
        if self.proposal_listings is None and self.proposal_listings_off:
            raise WorkspaceError(
                PROPOSAL_LISTING_OFF_MESSAGE.format(switch=self.proposal_listings_off),
                status=PROPOSAL_LISTING_UNAVAILABLE_STATUS,
                code=PROPOSAL_LISTING_UNAVAILABLE_CODE,
                detail=PROPOSAL_LISTING_OFF_DETAIL.format(switch=self.proposal_listings_off),
            )
        if self.proposal_listings is None:
            raise WorkspaceError(
                PROPOSAL_LISTING_NOT_KEPT_MESSAGE,
                status=PROPOSAL_LISTING_UNAVAILABLE_STATUS,
                code=PROPOSAL_LISTING_UNAVAILABLE_CODE,
            )
        max_age = payload.get(PROPOSAL_LISTING_MAX_AGE_FIELD)
        if max_age is not None and (
            isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or not 0 <= max_age <= PROPOSAL_LISTING_MAX_AGE_SECONDS
        ):
            raise WorkspaceError(
                f"{PROPOSAL_LISTING_MAX_AGE_FIELD} must be a number of seconds from 0 to {PROPOSAL_LISTING_MAX_AGE_SECONDS}"
            )
        scope = None
        if payload.get(PROPOSAL_LISTING_REPOSITORY_FIELD):
            forge, repo = self.registry.resolve(payload.get(PROPOSAL_LISTING_REPOSITORY_FIELD))
            scope = self.proposal_listings.scope(forge, repo)
        return self.proposal_listings.read(max_age=max_age, scope=scope)

    @staticmethod
    def proposal_listing_is_off(refusal: WorkspaceError) -> bool:
        """Whether `refusal` is `proposal_listing`'s answer on an install that has the listing off."""
        detail = refusal.fields.get("detail")
        return (
            refusal.fields.get("code") == PROPOSAL_LISTING_UNAVAILABLE_CODE
            and isinstance(detail, str)
            and detail.startswith(PROPOSAL_LISTING_OFF_DETAIL_PREFIX)
        )

    def proposal_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        """`{url, number, title, state, draft}` when the forge says this install just opened the proposal.

        Reached through the HTTP layer only with a claim token it minted for
        a `proposal-create` answer, and with that answer's url, number and
        repository in `payload` in place of anything the caller sent: the
        token is what proves the call, this is what proves the proposal. The
        forge must answer `proposal-view` for the number with the same url, a
        state in CLAIM_STATES (open, or merged already), a creation time inside
        CLAIM_WINDOW_SECONDS, and as author
        the account this credential acts as. Anything else the forge answers
        is a 409; the answer is the forge's, never the caller's. A forge that
        must name its account and cannot raises IdentityUnknown, whose code
        names the missing identity. The repository was held to
        the managed list by the route before this ran. The route spent the
        token before this ran, so a transient forge failure on either read
        (CLAIM_TRANSIENT_CODES) is asked once more before it is answered.
        """
        url = payload.get("url")
        number = validate_number(payload.get("number"))
        bound = self._bind(payload)
        # IdentityUnknown is not transient, so the wrapper raises it as it came:
        # refused with its own code, which names the fix, as the other two
        # `_viewer` callers are. The token is spent either way.
        viewer = _once_more_if_transient("whoami", lambda: self._viewer(bound))
        view = (
            _once_more_if_transient(
                "proposal-view",
                lambda: bound.forge.proposal_view(bound.api, bound.repo, {"number": number}),
            )
            or {}
        ).get("proposal") or {}
        state = view.get("state")
        age = _age_seconds(view.get("created"), datetime.now(timezone.utc))
        if not (
            viewer
            and isinstance(url, str)
            and view.get("url") == url
            and view.get("number") == number
            and state in CLAIM_STATES
            and age is not None
            and -CLAIM_CLOCK_SKEW_SECONDS <= age <= CLAIM_WINDOW_SECONDS
            and _login_key(str(view.get("author") or "")) == _login_key(viewer)
        ):
            raise WorkspaceError(
                "The forge does not say this install opened that proposal in the "
                "last few minutes: it is not open or merged, not this credential's, not the "
                "one the claim was minted for, or older than the claim window.",
                status=409,
                code="CLAIM_NOT_CONFIRMED",
            )
        return {
            "url": url,
            "number": number,
            "title": str(view.get("title") or "")[:CLAIM_TITLE_MAX],
            "state": state,
            "draft": view.get("draft") is True,
        }

    def proposal_list(self, payload):
        return self._forge_verb("proposal-list", payload)

    def proposal_view(self, payload):
        return self._forge_verb("proposal-view", payload)

    def proposal_comment(self, payload):
        return self._forge_verb("proposal-comment", payload)

    def issue_create(self, payload):
        self._refuse_decision_override_labels(payload)
        return self._forge_verb("issue-create", payload)

    def issue_list(self, payload):
        return self._forge_verb("issue-list", payload)

    def issue_view(self, payload):
        return self._forge_verb("issue-view", payload)

    def issue_comment(self, payload):
        return self._forge_verb("issue-comment", payload)

    def proposal_update(self, payload):
        # No adapter moves a proposal's target today, so this is defensive: a
        # `target` that reaches one is held to the same pinned base as
        # `proposal-create`, and the rule stays true the day an adapter learns
        # to retarget.
        self._refuse_decision_override_labels(payload)
        send_payload = self._strip_spoofed_track_record(payload)
        updated = self._forge_verb(
            "proposal-update", send_payload,
            pinned_target=send_payload.get("target") is not None,
        )
        if send_payload.get("target") is not None and isinstance(updated, dict):
            prop = updated.get("proposal")
            num = prop.get("number") if isinstance(prop, dict) else None
            if type(num) is int and num > 0:
                bound = self._bind(send_payload)
                if self._auto_label_risk:
                    raw_sha = str(prop.get("sourceRevision") or "")
                    expected_sha = raw_sha if _OBJECT_ID.fullmatch(raw_sha) else ""
                    risk_res = (
                        self._best_effort_risk_label(
                            bound, send_payload, num, expected_head_sha=expected_sha
                        )
                        if expected_sha
                        else None
                    )
                    if isinstance(risk_res, dict):
                        updated["risk"] = _risk_summary_payload(risk_res)
                        if isinstance(risk_res.get("applied_labels"), list):
                            prop["labels"] = list(risk_res["applied_labels"])
                elif getattr(bound.forge, "labels", False) and not type(bound.forge).text_sets_labels:
                    carried = _reserved_labels_on(prop) + _risk_labels_on(prop)
                    if carried and prop.get("state") == OPEN_PROPOSAL_STATE:
                        try:
                            bound.forge.proposal_update(
                                bound.api, bound.repo, {"number": num, "labelsRemove": carried}
                            )
                            prop["labels"] = [lbl for lbl in (prop.get("labels") or []) if lbl not in carried]
                        except Exception as exc:  # noqa: BLE001
                            LOGGER.warning("proposal_update label strip failed repo=%s number=%s: %s", bound.repo, num, exc)
        if (
            self._track_record_reader is not None
            and (isinstance(send_payload.get("body"), str) or send_payload.get("target") is not None)
            and isinstance(updated, dict)
        ):
            prop = updated.get("proposal")
            if isinstance(prop, dict):
                self._best_effort_track_record(self._bind(send_payload), send_payload, prop)
        return updated

    def proposal_close(self, payload):
        return self._forge_verb("proposal-close", payload)

    def proposal_commits(self, payload):
        return self._forge_verb("proposal-commits", payload)

    def proposal_reviews(self, payload):
        # Every submitted review with its state, a bodiless approval included,
        # for the post-merge check's change-request read. A library verb: no
        # `vcs.py` command runs it.
        return self._forge_verb("proposal-reviews", payload)

    def proposal_closer(self, payload):
        # Who closed an unmerged proposal, for the Decision Memory sweep's
        # closer authority check. A library verb: no `vcs.py` command runs it.
        return self._forge_verb("proposal-closer", payload)

    def branch_protection(self, payload):
        # Branch protection, rulesets, and repository auto-merge setting for
        # unattended merge blocker detection. A library verb: no `vcs.py` command runs it.
        return self._forge_verb("branch-protection", payload)

    def proposal_acknowledge(self, payload):
        return self._forge_verb("proposal-acknowledge", payload)

    def issue_update(self, payload):
        self._refuse_decision_override_labels(payload)
        return self._forge_verb("issue-update", payload)

    def issue_close(self, payload):
        return self._forge_verb("issue-close", payload)

    def label_ensure(self, payload):
        self._refuse_decision_override_labels(payload)
        return self._forge_verb("label-ensure", payload)

    def batch_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One question asked of several repositories: the batch listing.

        `repositories` names them, and `shape` is the one question
        (`providers.batch_query`): issues updated since a time, open issues
        carrying a label, open issues carrying none of a list of labels, the
        open proposals this install authored, or the head revision. The HTTP layer has held every name to the managed list
        before this is entered (`batch_repositories`); nothing here widens
        what it checked, and the answer has one entry for each name asked, in
        the order asked, and nothing else.

        A forge that declares a size for the shape (`Forge.batch_sizes`)
        answers with combined requests of at most that many repositories.
        Any other forge is asked once for each repository, except for a shape
        only a combined request answers (`BATCH_COMBINED_SHAPES`), which such
        a forge refuses before any call. Either way a
        listing shape answers at most `rows` rows a repository, most recently
        updated first, and `complete: false` when the forge sent exactly
        `rows`: it may hold more, and the caller lists that repository with
        the ordinary paged verb.

        A repository the forge has no answer for, because it is gone or the
        credential cannot read it, is answered `missing: true` in its own
        entry, and the others still answer: a combined request's null
        project, and a per-repository call's not-found or forbidden
        (`providers.batch_missing`). Every name passed the managed list
        before this was entered, so `missing` says nothing of a repository
        outside it.

        `combined: "only"` asks for combined requests alone. A repository
        whose forge declares no size for the shape is then answered
        `combined: false` and nothing is asked of that forge, not its login
        either; the answer carries `combined: "only"` at its top level, which
        a broker that does not read the field never sends.

        A library verb: no `vcs.py` command runs it. Any other refusal by a
        forge (rate limit, a refused credential, a forge that did not answer)
        fails the whole request, with the calls before it spent and their
        answers not returned.
        """
        named = batch_repositories(payload)
        query = batch_query(payload)
        combined_only = batch_combined_only(payload)
        shape = query["shape"]
        # Resolved and checked against what each forge serves before any call.
        bound = [self._bind({"repository": name}) for name in named]
        answers: list[dict[str, Any]] = [{} for _ in named]
        groups: dict[int, list[int]] = {}
        for index, binding in enumerate(bound):
            forge = binding.forge
            if combined_only and not self._batch_size(forge, shape):
                # Not asked, so not held to what the forge serves either.
                answers[index] = {BATCH_COMBINED: False}
                continue
            if shape in BATCH_ISSUE_SHAPES and not set(ISSUE_VERBS) & set(forge.verbs):
                raise ForgeUnsupported(
                    f"{forge.name} has no issue tracker in this install, so `{BATCH_VERB}` cannot "
                    f"ask it the {shape} shape."
                )
            if shape == BATCH_ISSUES_LABELLED:
                forge.refuse_labels("issue-list", {"labels": [query["label"]]})
            if shape == BATCH_ISSUES_UNLABELLED:
                forge.refuse_labels("issue-list", {BATCH_EXCLUDE_LABELS_FIELD: query[BATCH_EXCLUDE_LABELS_FIELD]})
            if shape in BATCH_COMBINED_SHAPES and not self._batch_size(forge, shape):
                raise ForgeUnsupported(
                    f"{forge.name} has no combined request, so `{BATCH_VERB}` cannot ask it the {shape} "
                    f"shape. List each repository with the single-repository verb."
                )
            groups.setdefault(id(forge), []).append(index)
        for members in groups.values():
            first = bound[members[0]]
            asked = dict(query)
            viewer = ""
            if shape == BATCH_PROPOSALS_OPEN:
                # One lookup a forge, on the first repository's credential.
                viewer = self._viewer(first)
                if not viewer:
                    raise IdentityUnknown(first.forge.name)
                asked["author"] = viewer
            size = self._batch_size(first.forge, shape)
            if size:
                for start in range(0, len(members), size):
                    chunk = members[start : start + size]
                    lead = bound[chunk[0]]
                    found = lead.forge.batch_list(lead.graphql, [bound[index].repo for index in chunk], asked)
                    for index in chunk:
                        answers[index] = self._batch_entry(shape, (found or {}).get(bound[index].repo), viewer)
            else:
                for index in members:
                    binding = bound[index]
                    try:
                        rows = binding.forge.batch_rows(binding.api, binding.repo, asked)
                    except WorkspaceError as refused:
                        if not batch_missing(refused):
                            raise
                        rows = {BATCH_MISSING: True}
                    answers[index] = self._batch_entry(shape, rows, viewer)
        answer: dict[str, Any] = {
            "shape": shape,
            "repositories": [
                {"repository": name, "forge": binding.forge.name, "repo": binding.repo, **entry}
                for name, binding, entry in zip(named, bound, answers)
            ],
        }
        if combined_only:
            answer[BATCH_COMBINED] = BATCH_COMBINED_ONLY
        return answer

    @staticmethod
    def _batch_size(forge: Forge, shape: str) -> int:
        """How many repositories one combined request of `forge` names for `shape`; 0 when it has none."""
        sizes = getattr(forge, "batch_sizes", None) or {}
        size = sizes.get(shape) if isinstance(sizes, Mapping) else None
        return size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0

    @staticmethod
    def _batch_entry(shape: str, answer: Any, viewer: str) -> dict[str, Any]:
        """One repository's part of a batch answer, cut to the fields the verb promises.

        A forge's answer that is not the promised shape is a fault, not an
        empty repository. One the forge marked `missing` is that and nothing
        else. A `proposals-open` row is kept only when its author is `viewer`.
        """
        if not isinstance(answer, dict):
            raise WorkspaceError(
                "the forge's answer left out a repository the request named",
                status=502,
                code="FORGE_CALL_FAILED",
            )
        if answer.get(BATCH_MISSING) is True:
            return {BATCH_MISSING: True}
        if shape == BATCH_HEAD_REVISION:
            return {"revision": str(answer.get("revision") or "")}
        key = BATCH_ROWS_KEY[shape]
        rows = [row for row in (answer.get(key) or []) if isinstance(row, dict)]
        if shape == BATCH_PROPOSALS_OPEN:
            rows = [row for row in rows if _login_key(str(row.get("author") or "")) == _login_key(viewer)]
        return {
            key: [{field: row.get(field) for field in BATCH_ROW_FIELDS[key]} for row in rows],
            "complete": answer.get("complete") is True,
        }

    def identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Who this credential is on this forge, and whether a login may write.

        A broker verb rather than a forge verb because half of it is a property
        of the transport -- how the call is authenticated -- and not of the
        API: a CLI reads its login out of the credential store, an HTTP client
        asks the current-user route. The other half, `canWrite`, is the forge's
        normalised answer to a question every forge spells differently. Both
        exist so the agent-side policy that separates the agent's own
        proposals and comments from a stranger's stays above the provider.

        `login` in the payload asks about that login; absent, about the
        credential itself. `bot` beside it says the login is an automation's,
        as the forge reported it on the comment being asked about: the
        translation strips the App marking off every author it emits, so the
        caller hands the fact back rather than a spelling it does not know.
        """
        bound = self._bind(payload)
        viewer = bound.whoami()
        login = payload.get("login")
        if login is not None and not isinstance(login, str):
            raise WorkspaceError("login must be a string")
        bot = payload.get("bot", False)
        if not isinstance(bot, bool):
            raise WorkspaceError("bot must be true or false")
        # `canWrite` is answered for a login the caller named, never for the
        # credential itself: on the shipped forge an App's own bot login is
        # not a collaborator, so the permission endpoint answers 404 for it
        # and would report the account that just pushed as unable to write. The
        # callers that ask this ask about comment authors; the credential's own
        # standing is what `publish` proves by doing it.
        subject = (login or "").strip()
        can_write = (
            bound.forge.can_write(bound.api, bound.repo, subject, bot=bot) if subject else None
        )
        return bound.stamp({"identity": {"login": viewer, "subject": subject, "canWrite": can_write}})

    def proposal_practice_label(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Judge one proposal as an auto-merge candidate, and label it if it is one.

        Everything is read here, never taken from the caller, which names only
        the repository and the number. The switch's label
        (`automerge_eligibility.LABEL_FOR_SWITCH`: `practice`'s, which nothing
        acts on, or `on`'s, which a customer's pipeline may merge on) goes on
        when every one of these holds; a reserved label the proposal carries
        comes off when they do not, or when it is the other switch value's:

        - `KUBEAGENTS_AUTOMERGE` is `practice` or `on` in this process;
        - the forge names the proposal's head branch, and it is no schedule's
          (`schedule_label_refusal`);
        - the proposal is open and this credential's own;
        - its diff adds one file and changes nothing else, and that file is,
          byte for byte, what the `no-pdb` recipe's generator writes for the
          inputs it names (`automerge_eligibility.verify_added_manifest`);
        - the file is also, byte for byte, what the generator writes from the
          workload's live selector, read here
          (`automerge_eligibility.regenerates_from`);
        - the rules file on the proposal's target branch allows the `no-pdb`
          fix in the environment the cluster's own labels declare
          (`automation_rules`);
        - the three safety checks pass on the broker's own read of the
          workload's namespace (the `no-pdb` recipe's `checks.py`, through
          `fix_recipes.registry.checks_module`).

        Off, it reads no cluster and no rules and answers so. A failed read is
        a reason not to label, never an error, except a forge read of the
        proposal itself.

        When it does not grant the `on` label, a green `kube-agents/auto-merge`
        status on the open head is read and, if the newest, turned `pending`
        (`_automerge_status_is_green`, `_post_automerge_pending`), under any
        switch value; where labels are the broker's alone, an `on` label
        carried by a judged proposal that is no recipe's fix stands in for the
        read. Where no label is the broker's alone, only a hold on every
        proposal does that: the rules were not judged here.
        """
        number = validate_number(payload.get("number"))
        bound = self._bind(payload)
        switch = self._automerge_switch()
        on = switch in automerge_eligibility.LABELLING_SWITCH_VALUES
        view = bound.forge.proposal_view(bound.api, bound.repo, {"number": number, "diff": on}) or {}
        proposal = view.get("proposal") or {}
        checks: list[dict] = []
        risk_verdict: risk_classifier.ClassificationResult | None = None
        # Whether `reason` is the recipe checks' refusal of a proposal that is
        # no recipe's and that the risk rules did not judge.
        recipe_refusal_only = False
        # Whether a read answered that this credential never made the proposal
        # green: it is someone else's, its head is in another repository, or it
        # is a recipe's fix, which gets the label and no status. A read that
        # failed answered nothing, and leaves this False.
        never_green = False
        # A schedule's proposal is judged no further: no reserved label, and no
        # `success` auto-merge status from `_practice_risk_qualifies` either.
        held = schedule_label_refusal(proposal) if on else None
        if held is not None:
            reason = held
        elif on:
            viewer = ""
            viewer_read = False
            try:
                viewer = self._viewer(bound)
                viewer_read = True
                reason = self._practice_refusal(bound, payload, viewer, proposal, view.get("diff"), checks)
            except Exception as exc:  # noqa: BLE001 -- a failed read is a reason not to label
                LOGGER.warning("practice label: a read failed repo=%s number=%s type=%s: %s",
                               bound.repo, number, type(exc).__name__, str(exc)[:400])
                reason, checks = "a read the judgement needs failed", []
            # If the PR is NOT a known recipe fix (add-manifest or edit-manifest),
            # check whether `.kube-agents/automation.yaml` defines `max_risk` rules
            # that qualify it, so periodic `fleet-audit` sweeps never strip valid
            # risk-based auto-merge labels. Any registered recipe fix is NEVER overridden here.
            is_recipe_pr = (
                (reason is not None and " is the " in reason and " recipe's," in reason)
                or self._is_recognized_recipe_proposal(bound, payload, proposal, view.get("diff"))
            )
            never_green = is_recipe_pr or (viewer_read and not self._own_proposal_of_this_repo(bound, proposal, viewer))
            if (
                reason is not None
                and not is_recipe_pr
                and getattr(bound.forge, "labels", False)
                and not type(bound.forge).text_sets_labels
                and proposal.get("state") == OPEN_PROPOSAL_STATE
                and viewer
                and _login_key(str(proposal.get("author") or "")) == _login_key(viewer)
            ):
                # `is_recipe_pr` is None when the recipe check could not read the
                # proposal's files or read a file it cannot use at a path a recipe
                # can match: the risk rules are asked only when it is False.
                qualifies, risk_reason, risk_verdict = (
                    self._practice_risk_qualifies(bound, payload, number, proposal, switch)
                    if is_recipe_pr is False
                    else (False, "", None)
                )
                if qualifies:
                    reason = None
                elif risk_verdict is not None and risk_reason:
                    reason = risk_reason
                else:
                    recipe_refusal_only = True
        else:
            # Off reads no cluster and no rules; it only takes back a label,
            # and a green auto-merge status, an earlier `practice` or `on` left.
            reason = "KUBEAGENTS_AUTOMERGE is off"
        want = automerge_eligibility.LABEL_FOR_SWITCH.get(switch) if reason is None else None
        hold = automerge_label_hold() if want == automerge_eligibility.AUTOMERGE_LABEL else None
        if hold is not None:
            # The dial below Auto-merge, or draft mode, holds back the label a
            # pipeline merges on, and takes a carried one off; `practice`'s
            # label is unaffected.
            reason, want = hold, None
        carried = _reserved_labels_on(proposal)
        labels_ok = self._risk_label_gate(bound)[0]
        on_label_carried = self._carries_brokers_on_label(bound, carried)
        if on_label_carried and (held is not None or not on):
            # Off, and a schedule's proposal, are refused above before the
            # viewer and the recipes are asked, and take the carried label off
            # all the same.
            never_green = self._carried_label_never_green(bound, payload, number, proposal, view.get("diff") if on else None)
        # Where labels are the broker's alone, the `on` label a proposal carries
        # is the mark an earlier judgement left, and its status is taken back
        # without a status read, as `proposal_risk_label` does. Only a proposal
        # a read showed was never made green here has its head read instead. A
        # failed read of who owns it or of its diff showed nothing: the label
        # comes off all the same, and a spare `pending` costs less than a green
        # status left on a refused proposal.
        carried_green = on_label_carried and not never_green
        after: dict[str, Any] | None = None
        added = False
        if want is not None and want not in carried:
            # The judgement took time: label only the head it judged, still open.
            fresh = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
            if fresh.get("state") != OPEN_PROPOSAL_STATE or fresh.get("sourceRevision") != proposal.get("sourceRevision"):
                reason, want = "the proposal moved, merged or closed while it was judged", None
        if want is not None:
            if want not in carried:
                bound.forge.label_ensure(
                    bound.api,
                    bound.repo,
                    {
                        "name": want,
                        "color": automerge_eligibility.LABEL_COLOR,
                        "description": automerge_eligibility.LABEL_DESCRIPTIONS[want],
                    },
                )
                bound.forge.proposal_update(bound.api, bound.repo, {"number": number, "labelsAdd": [want]})
                carried.append(want)
                added = True
            # The judgement was of the head read above. A push since then is
            # a diff nobody judged, so the label comes off again.
            after = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
            if after.get("sourceRevision") != proposal.get("sourceRevision"):
                reason, want = "the proposal's branch moved while it was judged", None
        stale = [label for label in carried if label != want]
        if stale and after is None:
            # The judgement took time; a pull request that merged meanwhile
            # keeps its label, which the post-merge step-down reads.
            after = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
        # A label this call just added was never earned by a head that moved,
        # so it comes off whatever the state; an older one stays on a merge.
        if stale and getattr(bound.forge, "labels", False) and (added or (after or {}).get("state") == OPEN_PROPOSAL_STATE):
            bound.forge.proposal_update(bound.api, bound.repo, {"number": number, "labelsRemove": stale})
        if want != automerge_eligibility.AUTOMERGE_LABEL:
            # This judgement grants no merge, so a green auto-merge status an
            # earlier one left on the judged head, still the open head, is
            # taken back. Where no label is the broker's, the rules were not
            # judged here and only a hold on every proposal takes it back.
            held_reason = _automerge_status_install_hold(switch) or (
                (AUTOMERGE_NOT_REJUDGED_REASON if recipe_refusal_only else reason)
                if labels_ok
                else None
            )
            head_rev = str(proposal.get("sourceRevision") or "")
            # The label comes off above, so its status is not left to a read
            # that can fail: only a later judgement whose read succeeds would
            # take it back.
            if held_reason and (carried_green or self._automerge_status_is_green(bound, number, head_rev)):
                # The judgement took time, and nothing above read the proposal
                # again where no label was carried or added.
                latest = after
                if latest is None:
                    latest = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
                if latest.get("state") == OPEN_PROPOSAL_STATE and latest.get("sourceRevision") == head_rev:
                    self._post_automerge_pending(bound, number, head_rev, held_reason)
        LOGGER.info(
            "practice label repo=%s number=%s switch=%s labelled=%s reason=%s checks=%s",
            bound.repo, number, switch, reason is None, reason or "eligible",
            json.dumps(checks, sort_keys=True),
        )
        # The caller learns which checks passed, not what the cluster read
        # said: the details name workloads and budgets on whatever cluster the
        # budget named, and stay in this log.
        out_practice: dict[str, Any] = {
            "labelled": reason is None,
            "label": want,
            "switch": switch,
            "reason": reason or "eligible",
            "checks": [{"name": c["name"], "passed": c["passed"]} for c in checks],
        }
        if risk_verdict is not None:
            out_practice["risk_level"] = risk_verdict.risk_level
            out_practice["risk_label"] = risk_verdict.risk_label
            out_practice["blast_radius"] = risk_verdict.blast_radius
            out_practice["revertability"] = risk_verdict.revertability
            out_practice["disruptiveness"] = risk_verdict.disruptiveness
            out_practice["reasons"] = [r.to_dict() for r in risk_verdict.reasons[:_MAX_SUMMARY_REASONS]]
        return bound.stamp(out_practice)

    def _practice_refusal(
        self,
        bound: Binding,
        payload: dict[str, Any],
        viewer: str,
        proposal: dict[str, Any],
        diff: Any,
        checks: list[dict],
    ) -> str | None:
        """Why `proposal_practice_label` does not label, or None; `checks` gets
        the safety checks once they ran."""
        if not getattr(bound.forge, "labels", False):
            return "this forge has no labels"
        if type(bound.forge).text_sets_labels:
            return "on this forge a comment or a description can set a label, so no label is the broker's alone"
        if proposal.get("state") != OPEN_PROPOSAL_STATE:
            return "the proposal is not open"
        if not viewer or _login_key(str(proposal.get("author") or "")) != _login_key(viewer):
            return "the proposal is not this credential's own"
        if automerge_edit.modified_file_from_diff(diff) is not None:
            return self._edit_manifest_refusal(bound, payload, proposal, diff)
        fix = automerge_eligibility.verify_added_manifest(automerge_eligibility.FIX_TYPE, diff, check_path=False)
        if fix is None:
            return "the proposal does not add exactly one file that is the audit's generated PodDisruptionBudget"
        cluster, namespace = fix.candidate["cluster"], fix.candidate["namespace"]
        if not automerge_eligibility.path_fits(fix.path, fix.name, cluster):
            return f"{fix.path} is not where the budget for {cluster} goes"
        target = _gke_cluster(cluster)
        if target is None or not _KUBERNETES_NAME.fullmatch(namespace):
            return f"the budget names no cluster or namespace this broker reads ({cluster!r}, {namespace!r})"
        if self._cluster_read is None:
            return "this broker has no cluster reader"
        recipe_checks = fix_recipes_registry.checks_module(automerge_eligibility.FIX_TYPE)
        if recipe_checks is None:
            return f"the {automerge_eligibility.FIX_TYPE} recipe has no safety checks"
        # The rules on the repository's own base, never on a target branch a
        # caller could have published with a rules file of its own.
        base = self._practice_base(bound)
        if not base or proposal.get("target") != base:
            return f"the proposal does not target the repository's base branch ({base or 'unknown'})"
        rules = self._practice_rules(payload, base)
        if rules.status != automation_rules.LOADED:
            return f"{automation_rules.RULES_FILE} on {base} allows nothing ({rules.status})"
        project, location, name = target
        code, out, err = self._cluster_read(
            ["gcloud", "container", "clusters", "describe", name, "--location", location,
             "--project", project, "--format=json(resourceLabels)"],
            "",
        )
        # Fixed words to the caller, who wrote the cluster's name: what the
        # read said would tell it which clusters exist. The log keeps it.
        if code != 0:
            LOGGER.info("practice label: cluster labels not read cluster=%s exit=%s: %s", cluster, code, err[:400])
            return "the cluster's labels could not be read"
        try:
            labels = (json.loads(out or "{}") or {}).get("resourceLabels") or {}
        except (json.JSONDecodeError, AttributeError):
            return "the cluster's labels could not be read"
        environment = automation_rules.cluster_environment(labels)
        decision = automation_rules.decide(rules, automerge_eligibility.FIX_TYPE, environment)
        if not decision.allowed:
            LOGGER.info("practice label: rules refuse cluster=%s: %s", cluster, decision.reason)
            return f"{automation_rules.RULES_FILE} does not allow this fix in this cluster's environment"
        code, out, err = self._cluster_read(
            ["kubectl", "get", recipe_checks.read_kinds, "-n", namespace, "-o", "json"],
            f"gke_{project}_{location}_{name}",
        )
        try:
            dump = json.loads(out) if code == 0 else None
        except json.JSONDecodeError:
            dump = None
        if not isinstance(dump, dict) or not isinstance(dump.get("items"), list):
            LOGGER.info("practice label: namespace not read cluster=%s exit=%s: %s", cluster, code, err[:400])
            return "the workload's namespace could not be read"
        kind, _, workload_name = fix.candidate["object"].partition("/")
        workload = next(
            (
                item for item in dump["items"]
                if isinstance(item, dict) and item.get("kind") == kind
                and (item.get("metadata") or {}).get("name") == workload_name
                and (item.get("metadata") or {}).get("namespace") == namespace
            ),
            None,
        )
        # The file's selector is only what the file says. Regenerate from the
        # workload's live selector, which this broker read itself: the file
        # must be those bytes too. A missing workload is judged below.
        if workload is not None and not automerge_eligibility.regenerates_from(
            fix, {"pod_selector": (workload.get("spec") or {}).get("selector")}
        ):
            return "the added file is not, byte for byte, what the recipe generates from the workload's live selector"
        checks += recipe_checks.checks(fix, dump)
        failed = [check["name"] for check in checks if not check["passed"]]
        if failed:
            return f"safety checks failed: {', '.join(failed)}"
        dm_refusal = self._practice_decision_memory_refusal(bound, base, {fix.path: fix.text})
        if dm_refusal:
            return dm_refusal
        return None

    def _practice_decision_memory_refusal(
        self,
        bound: Binding,
        base: str,
        changed: Mapping[str, str | None],
    ) -> str | None:
        """Return a holdback reason if base Decision Memory guards warn/block `changed`."""
        root = self._scratch(DM_SCRATCH_KIND_PRACTICE)
        clone_dir = root / SNAPSHOT_CLONE_DIR
        try:
            bound.ensure()
            url = bound.forge.clone_url(bound.repo)
            last, stopped = [0.0], [False]

            def over_ceiling() -> bool:
                now = time.monotonic()
                if now - last[0] < CLONE_WATCH_SECONDS:
                    return False
                last[0] = now
                stopped[0] = _tree_bytes(clone_dir, self.max_clone_bytes) > self.max_clone_bytes
                return stopped[0]

            cloned = bound.git(
                root,
                "clone",
                "--quiet",
                "--bare",
                "--depth",
                "1",
                "--single-branch",
                "--no-recurse-submodules",
                "--branch",
                base,
                url,
                SNAPSHOT_CLONE_DIR,
                check=False,
                stop=over_ceiling,
            )
            if stopped[0] or cloned.returncode != 0:
                LOGGER.warning(
                    "practice label: decision memory clone failed repo=%s base=%s exit=%s",
                    bound.repo, base, cloned.returncode,
                )
                return DECISION_MEMORY_HOLDBACK_ERROR_REASON
            self._enforce_ceiling(clone_dir, bound.repo, remedy="base branch clone exceeded size ceiling")
            bare_git = functools.partial(bound.git, bare=True)
            head_res = bare_git(clone_dir, "rev-parse", "HEAD", check=False)
            head_rev = (head_res.stdout or "").strip() if head_res.returncode == 0 else ""
            if not head_rev:
                return DECISION_MEMORY_HOLDBACK_ERROR_REASON
            dm_out = self._evaluate_decision_memory_changed_map(bare_git, clone_dir, head_rev, changed)
            return _decision_memory_automerge_holdback(dm_out)
        except (WorkspaceError, subprocess.SubprocessError, OSError) as exc:
            LOGGER.warning(
                "practice label: decision memory check failed repo=%s base=%s: %s",
                bound.repo, base, str(exc)[:_MAX_DM_LOG_CHARS],
            )
            return DECISION_MEMORY_HOLDBACK_ERROR_REASON
        finally:
            self._discard_scratch(root)

    def _edit_manifest_refusal(
        self, bound: Binding, payload: dict[str, Any], proposal: dict[str, Any], diff: Any
    ) -> str:
        """Why a proposal that edits one existing file is not labelled.

        Verified with the edit-manifest verb (`automerge_edit`), for each
        recipe that opts in with `verify: edit-manifest`, against the file as
        this broker reads it on the repository's own base and at the
        proposal's own revision (the snapshot's commit must be the proposal's
        `sourceRevision`). A verified edit is
        still not labelled: the cluster behind a manifest's path is not yet
        resolved to the project and location the rules and the safety checks
        read, so the answer names the verified recipe and stops there.
        """
        recipes = [r for r in fix_recipes_registry.recipes() if r.verify == "edit-manifest"]
        if not recipes:
            return "the proposal edits an existing file, and no fix recipe verifies edits"
        path = automerge_edit.modified_file_from_diff(diff)[0]
        if automerge_edit.cluster_of(path) is None:
            return f"{path} is not a manifest inside a cluster's own tree"
        base = self._practice_base(bound)
        if not base or proposal.get("target") != base:
            return f"the proposal does not target the repository's base branch ({base or 'unknown'})"
        text, why, _ = self._base_file(payload, base, path)
        if text is None:
            return f"{path} on {base} could not be read as the edit's base ({why})"
        # The head, read here too, at the proposal's own revision: the verb
        # requires the diff applied to the base to be exactly this file.
        source, revision = str(proposal.get("source") or ""), str(proposal.get("sourceRevision") or "")
        if not source or not revision:
            return "the proposal names no source branch and revision to read its head at"
        head, why, read_at = self._base_file(payload, source, path)
        if head is None:
            return f"{path} on {source} could not be read as the edit's head ({why})"
        if read_at != revision:
            return "the proposal's branch moved while its head was read"
        verified, refusals = [], []
        for recipe in recipes:
            try:
                fix = fix_recipes_registry.generator(recipe.kind)
                verified.append(automerge_edit.verify_edited_manifest(recipe, fix, diff, path, text, head))
            except (automerge_edit.EditRefused, fix_recipes_registry.RecipeError) as exc:
                refusals.append(f"{recipe.kind}: {exc}")
        if len(verified) != 1:
            LOGGER.info("practice label: edit not verified path=%s: %s", path, "; ".join(refusals) or "several recipes")
            return "the proposal's edit is not exactly one recipe's declared edit"
        edit = verified[0]
        LOGGER.info("practice label: edit verified kind=%s path=%s changes=%s", edit.kind, path, edit.changes)
        return f"the edit is the {edit.kind} recipe's, but edited manifests are not labelled yet"

    def _strip_spoofed_track_record(self, payload: Any) -> Any:
        """Return ``payload`` with any caller-supplied track-record lines stripped from ``body``."""
        if not isinstance(payload, dict):
            return payload
        body = payload.get("body")
        if not isinstance(body, str) or not body:
            return payload
        cleaned = clean_merges.strip_track_record_lines(body)
        if cleaned == body:
            return payload
        return {**payload, "body": cleaned}

    def _drop_track_record_banner(self, bound: Binding, open_numbers: list[int]) -> None:
        """Strip any broker-stamped track-record line from open proposals before pushing new commits."""
        if not open_numbers or "proposal-update" not in getattr(bound.forge, "verbs", ()):
            return
        for num in open_numbers[:_MAX_PUBLISH_RISK_PROPOSALS]:
            try:
                view = bound.forge.proposal_view(bound.api, bound.repo, {"number": num}) or {}
                proposal = view.get("proposal") or {}
                if proposal.get("state") != OPEN_PROPOSAL_STATE:
                    continue
                body = proposal.get("body")
                if not isinstance(body, str) or not body:
                    continue
                stripped = clean_merges.strip_track_record_lines(body)
                if stripped != body:
                    bound.forge.proposal_update(bound.api, bound.repo, {"number": num, "body": stripped})
            except Exception as exc:  # noqa: BLE001 -- the push stands either way
                LOGGER.warning(
                    "track record strip before push skipped repo=%s number=%s: %s",
                    bound.repo,
                    num,
                    str(exc)[:TRACK_RECORD_ERROR_MAX_CHARS],
                )

    def _best_effort_track_record(
        self,
        bound: Binding,
        payload: dict[str, Any],
        prop: dict[str, Any],
        *,
        expected_head_sha: str = "",
    ) -> None:
        """Stamp the deterministic per-kind, per-repo track record on a recognized fix PR. Never raises."""
        num = prop.get("number")
        if type(num) is not int or num <= 0 or self._track_record_reader is None:
            return
        try:
            view = bound.forge.proposal_view(bound.api, bound.repo, {"number": num, "diff": True}) or {}
            proposal = view.get("proposal") or prop
            if proposal.get("state") != OPEN_PROPOSAL_STATE:
                return
            if expected_head_sha and str(proposal.get("sourceRevision") or "") != expected_head_sha:
                return
            current_body = str(
                proposal.get("body") if proposal.get("body") is not None else (payload.get("body") or "")
            )
            kind, _ = self._recognized_recipe_kind(bound, payload, proposal, view.get("diff"))
            if kind is None:
                stripped = clean_merges.strip_track_record_lines(current_body)
                if stripped != current_body:
                    bound.forge.proposal_update(bound.api, bound.repo, {"number": num, "body": stripped})
                return
            repo_url = _proposal_repo_url(proposal.get("url")) or _proposal_repo_url(prop.get("url"))
            if not repo_url:
                clone_url_fn = getattr(bound.forge, "clone_url", None)
                repo_url = str(clone_url_fn(bound.repo) or "") if callable(clone_url_fn) else ""
            if not repo_url:
                repo_url = str(payload.get("repository") or "")
            counts = self._track_record_reader(repo_url, kind)
            if counts is None:
                stripped = clean_merges.strip_track_record_lines(current_body)
                if stripped != current_body:
                    bound.forge.proposal_update(bound.api, bound.repo, {"number": num, "body": stripped})
                return
            if len(counts) == 2:
                clean, reverted = counts
                total = None
            else:
                clean, reverted, total = counts
            line = clean_merges.format_pr_track_record(kind, clean, reverted, total=total)
            if not line:
                return
            updated_body = clean_merges.inject_track_record_line(current_body, line)
            if updated_body != current_body:
                bound.forge.proposal_update(bound.api, bound.repo, {"number": num, "body": updated_body})
        except Exception as exc:  # noqa: BLE001 -- never block PR creation or update
            LOGGER.warning(
                "track record stamp skipped repo=%s number=%s: %s",
                bound.repo,
                num,
                str(exc)[:TRACK_RECORD_ERROR_MAX_CHARS],
            )

    def _recognized_recipe_kind(
        self,
        bound: Binding,
        payload: dict[str, Any],
        proposal: dict[str, Any],
        diff: Any,
    ) -> tuple[str | None, bool]:
        """Return `(kind, not_read)`: the recipe kind if `diff` matches any registered `add-manifest` or
        `edit-manifest` fix recipe, else None; `not_read` is True when the recipe check could not read
        the proposal's files, or read a file it cannot use at a path a recipe can match
        (`automerge_edit.cluster_of`): not one regular file, executable, larger than
        `automerge_edit.MAX_FILE_BYTES`, or not UTF-8 (`_base_file`)."""
        if not isinstance(diff, str) or not diff:
            return None, False
        for recipe in fix_recipes_registry.recipes():
            if recipe.verify == "add-manifest":
                if automerge_eligibility.verify_added_manifest(recipe.kind, diff, check_path=False) is not None:
                    return recipe.kind, False
        edit_recipes = [r for r in fix_recipes_registry.recipes() if r.verify == "edit-manifest"]
        mod = automerge_edit.modified_file_from_diff(diff) if edit_recipes else None
        if mod is None:
            return None, False
        path = mod[0]
        base = self._practice_base(bound)
        if not base:
            return None, True
        text, why, _ = self._base_file(payload, base, path)
        if text is None:
            return None, why.startswith(BASE_FILE_NOT_READ_PREFIX) or automerge_edit.cluster_of(path) is not None
        source, revision = str(proposal.get("source") or ""), str(proposal.get("sourceRevision") or "")
        if not source or not revision:
            return None, False
        head, why, read_at = self._base_file(payload, source, path)
        if head is None:
            return None, why.startswith(BASE_FILE_NOT_READ_PREFIX) or automerge_edit.cluster_of(path) is not None
        if read_at != revision:
            return None, False
        for recipe in edit_recipes:
            try:
                fix = fix_recipes_registry.generator(recipe.kind)
                automerge_edit.verify_edited_manifest(recipe, fix, diff, path, text, head)
                return recipe.kind, False
            except (automerge_edit.EditRefused, fix_recipes_registry.RecipeError):
                continue
        return None, False

    def _is_recognized_recipe_proposal(
        self,
        bound: Binding,
        payload: dict[str, Any],
        proposal: dict[str, Any],
        diff: Any,
    ) -> bool | None:
        """Return True if `diff` matches any registered `add-manifest` or `edit-manifest` fix recipe, None
        if the recipe check could not read the proposal's files or read a file it cannot use at a path a
        recipe can match (`_recognized_recipe_kind`), else False."""
        kind, not_read = self._recognized_recipe_kind(bound, payload, proposal, diff)
        if kind is not None:
            return True
        return None if not_read else False

    def _base_file(self, payload: dict[str, Any], ref: str, path: str) -> tuple[str | None, str, str]:
        """`(text, "", revision)` for `path` on `ref`, or `(None, why, "")`: one
        regular, non-executable file of at most `automerge_edit.MAX_FILE_BYTES`
        UTF-8 bytes. `revision` is the commit the snapshot read."""
        try:
            snap = self.snapshot({"repository": payload.get("repository"), "ref": ref, "paths": [path]})
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(snap["archiveBase64"]))) as tar:
                members = [m for m in tar.getmembers() if not m.isdir()]
                if len(members) != 1 or not members[0].isreg() or members[0].name != path:
                    return None, "not one regular file", ""
                if members[0].mode & 0o111:
                    return None, "executable", ""
                raw = tar.extractfile(members[0]).read(automerge_edit.MAX_FILE_BYTES + 1)
        except (WorkspaceError, subprocess.CalledProcessError, OSError, tarfile.TarError, KeyError, ValueError) as exc:
            # A clone that failed (a deleted branch, a fork's head) is a refusal too.
            return None, f"{BASE_FILE_NOT_READ_PREFIX}{type(exc).__name__})", ""
        if len(raw) > automerge_edit.MAX_FILE_BYTES:
            return None, f"larger than {automerge_edit.MAX_FILE_BYTES} bytes", ""
        try:
            return raw.decode("utf-8"), "", str(snap.get("revision") or "")
        except UnicodeDecodeError:
            return None, "not UTF-8", ""

    def _practice_base(self, bound: Binding) -> str:
        """The branch a labelled proposal must target: the repository's pinned
        base, else the branch the remote calls its default, else ""."""
        pinned = self._pinned_base(bound.forge, bound.repo)
        if pinned:
            return pinned
        bound.ensure()
        root = self._scratch("practice")
        try:
            bound.git(root, "init", "--quiet")
            bound.git(root, "remote", "add", "origin", bound.forge.clone_url(bound.repo))
            return self._default_branch_of_remote(bound.git, root, self._tls_refusal)
        finally:
            self._discard_scratch(root)

    def _drop_practice_label(self, bound: Binding, branch: str) -> list[int]:
        """Take reserved auto-merge and risk labels off any open proposal from
        `branch`, after a push to it: the broker judged the diff before the
        push, not this one. Returns the open proposal numbers found. Logged and
        left on a forge that cannot be asked, rather than failing a publish
        that has already landed. One refusal is passed on: the adapter's
        `RepositoryNameDiffers`, for a forge that answers for a repository
        with another name."""
        has_labels = bool(getattr(bound.forge, "labels", False))
        can_strip_labels = has_labels and not type(bound.forge).text_sets_labels
        wants_open_for_status = (
            self._auto_label_risk
            and bool(getattr(bound.forge, "commit_statuses", False))
            and "proposal-list" in getattr(bound.forge, "verbs", ())
        )
        wants_open_for_track_record = (
            self._track_record_reader is not None
            and "proposal-list" in getattr(bound.forge, "verbs", ())
            and "proposal-update" in getattr(bound.forge, "verbs", ())
        )
        if not has_labels and not wants_open_for_status and not wants_open_for_track_record:
            return []
        open_numbers: list[int] = []
        try:
            listed = bound.forge.proposal_list(bound.api, bound.repo, {"source": branch, "state": OPEN_PROPOSAL_STATE})
            for proposal in listed.get("proposals") or []:
                num = proposal.get("number")
                if type(num) is int and num > 0:
                    open_numbers.append(num)
                if not can_strip_labels:
                    continue
                carried = _reserved_labels_on(proposal) + _risk_labels_on(proposal)
                if carried:
                    try:
                        bound.forge.proposal_update(
                            bound.api, bound.repo, {"number": proposal["number"], "labelsRemove": carried}
                        )
                    except Exception as exc:  # noqa: BLE001 -- continue stripping sibling proposals
                        LOGGER.warning(
                            "practice label not dropped after a push repo=%s branch=%s number=%s: %s",
                            bound.repo, branch, num, exc,
                        )
        except RepositoryNameDiffers:
            raise
        except Exception as exc:  # noqa: BLE001 -- the push stands either way
            LOGGER.warning("practice label not dropped after a push repo=%s branch=%s: %s", bound.repo, branch, exc)
        return open_numbers

    # ------------------------------------------------------------------
    # Deterministic PR Risk Classification & Autonomy-Dial Labelling
    # ------------------------------------------------------------------

    def _classify_proposal_from_git(
        self,
        bound: Binding,
        number: int,
        *,
        proposal_override: dict[str, Any] | None = None,
        expected_head_sha: str = "",
        out_context: dict[str, Any] | None = None,
        read_rules: bool = False,
        scan_external_refs: bool = False,
    ) -> tuple[dict[str, Any], risk_classifier.ClassificationResult, list[str], bool]:
        """Fetch target & proposal refs into one bare scratch repo and classify in-process.

        Returns `(proposal, verdict, changed_paths, stale_base)`.
        - Open PRs classify `merge-base(target, head)..head` and flag `stale_base=True`
          when `target` has modified any of the same paths since `merge-base`.
        - Merged PRs with `mergeCommit` classify `mergeCommit^1..mergeCommit` so
          historical PR audits reflect the exact merged delta even after `main` moves
          or the head branch is deleted.
        """
        if proposal_override is not None:
            proposal = proposal_override
        else:
            view = bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}
            proposal = view.get("proposal") or {}

        state = str(proposal.get("state") or "")
        source_repo = str(proposal.get("sourceRepo") or "")
        # Non-merged PRs must explicitly originate from this repository (an empty
        # `sourceRepo` on a forge means an external or deleted fork).
        if state != "merged" and (not source_repo or source_repo.casefold() != bound.repo.casefold()):
            return (
                proposal,
                risk_classifier.unknown_result(
                    "FORK_PROPOSAL_UNSUPPORTED",
                    f"pull request originates from external or unknown fork {source_repo!r}",
                ),
                [],
                False,
            )

        target_branch = str(proposal.get("target") or "")
        source_branch = str(proposal.get("source") or "")
        expected_rev = str(proposal.get("sourceRevision") or "")
        merge_commit = str(proposal.get("mergeCommit") or "")

        if expected_head_sha and state != "merged":
            if not expected_rev or expected_rev.lower() != expected_head_sha.lower():
                return (
                    proposal,
                    risk_classifier.unknown_result(
                        "HEAD_SHA_MISMATCH",
                        f"proposal head revision {(expected_rev or 'missing')[:12]} does not match expected_head_sha {expected_head_sha[:12]}",
                    ),
                    [],
                    False,
                )

        if not target_branch or target_branch.startswith("-") or any(ch.isspace() or ord(ch) < 0x20 for ch in target_branch):
            return (
                proposal,
                risk_classifier.unknown_result(
                    "MISSING_TARGET_BRANCH",
                    "proposal does not name a valid target branch",
                ),
                [],
                False,
            )
        if source_branch and (source_branch.startswith("-") or any(ch.isspace() or ord(ch) < 0x20 for ch in source_branch)):
            return (
                proposal,
                risk_classifier.unknown_result(
                    "INVALID_SOURCE_BRANCH",
                    "proposal names an invalid source branch",
                ),
                [],
                False,
            )

        if state == OPEN_PROPOSAL_STATE and (not expected_rev or not _OBJECT_ID.fullmatch(expected_rev)):
            return (
                proposal,
                risk_classifier.unknown_result(
                    "MISSING_HEAD_REVISION",
                    "open proposal has no verified commit revision id",
                ),
                [],
                False,
            )

        if state == "merged" and (not merge_commit or not _OBJECT_ID.fullmatch(merge_commit)):
            return (
                proposal,
                risk_classifier.unknown_result(
                    "MERGED_PR_NO_MERGE_COMMIT",
                    f"merged proposal #{number} has no mergeCommit (fast-forward or unavailable)",
                ),
                [],
                False,
            )

        bound.ensure()
        root = self._scratch("risk")
        bare = root / "repo.git"
        git = bound.git
        bare_git = functools.partial(bound.git, bare=True)
        last_watch, stopped_ceiling = [0.0], [False]

        def over_ceiling() -> bool:
            now = time.monotonic()
            if now - last_watch[0] < CLONE_WATCH_SECONDS:
                return False
            last_watch[0] = now
            stopped_ceiling[0] = _tree_bytes(bare, self.max_clone_bytes) > self.max_clone_bytes
            return stopped_ceiling[0]

        def guarded_fetch(*fetch_args: str, check: bool = False) -> subprocess.CompletedProcess:
            remedy = "The fetched git objects exceed the broker clone ceiling."
            proc = bare_git(
                bare,
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                *fetch_args,
                check=False,
                stop=over_ceiling,
            )
            if stopped_ceiling[0]:
                raise self._clone_too_large(bound.repo, remedy)
            self._enforce_ceiling(bare, bound.repo, remedy=remedy)
            if check and proc.returncode != 0:
                raise subprocess.CalledProcessError(
                    proc.returncode, ["git", "fetch", *fetch_args], proc.stdout, proc.stderr
                )
            return proc

        try:
            git(root, "init", "--bare", "--quiet", str(bare))
            bare_git(bare, "remote", "add", "origin", bound.forge.clone_url(bound.repo))

            diff_base = ""
            diff_head = ""
            target_tip = ""
            stale_base = False

            if state == "merged":
                # Merged PR: try shallow `--depth=2 <merge_commit>` first so we avoid
                # fetching full target-branch history and still succeed when a release
                # target branch was deleted after merge.
                guarded_fetch("--depth=2", merge_commit, check=False)
                probe = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^{{commit}}", check=False)
                parent_proc = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^1", check=False)
                if probe.returncode != 0 or parent_proc.returncode != 0:
                    guarded_fetch(
                        f"refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
                        check=False,
                    )
                    probe = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^{{commit}}", check=False)
                    if probe.returncode != 0:
                        guarded_fetch(merge_commit, check=True)
                    parent_proc = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^1", check=False)
                if parent_proc.returncode != 0:
                    return (
                        proposal,
                        risk_classifier.unknown_result(
                            "MERGED_PARENT_UNAVAILABLE",
                            f"could not resolve parent commit for merged proposal #{number}",
                        ),
                        [],
                        False,
                    )
                second_parent = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^2", check=False)
                if second_parent.returncode == 0:
                    third_parent = bare_git(bare, "rev-parse", "--verify", f"{merge_commit}^3", check=False)
                    if third_parent.returncode == 0:
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "MERGED_PR_OCTOPUS_MERGE",
                                f"merged proposal #{number} used an octopus merge commit; parent delta is ambiguous",
                            ),
                            [],
                            False,
                        )
                    p2_sha = second_parent.stdout.strip()
                    if expected_rev and _OBJECT_ID.fullmatch(expected_rev) and p2_sha.lower() != expected_rev.lower():
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "MERGED_PR_AMBIGUOUS_PARENTS",
                                f"merged proposal #{number} mergeCommit second parent {p2_sha[:12]} does not match proposal revision {expected_rev[:12]}",
                            ),
                            [],
                            False,
                        )
                else:
                    # Single-parent mergeCommit: exact for 1-commit PRs (rebase/ff/squash),
                    # ambiguous for multi-commit PRs (squash vs rebase-and-merge where
                    # mergeCommit^1..mergeCommit would miss earlier rebased commits).
                    commits: Any = None
                    commits_truncated = False
                    if hasattr(bound.forge, "proposal_commits"):
                        try:
                            commits_resp = bound.forge.proposal_commits(bound.api, bound.repo, {"number": number}) or {}
                            commits = commits_resp.get("commits")
                            commits_truncated = bool(commits_resp.get("truncated"))
                        except Exception:  # noqa: BLE001
                            commits = None
                    if commits_truncated or not isinstance(commits, list) or len(commits) != 1:
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "MERGED_PR_MULTI_COMMIT_SINGLE_PARENT",
                                f"merged proposal #{number} has a single-parent merge commit across multiple or unknown commits; cannot distinguish squash from rebase-and-merge",
                            ),
                            [],
                            False,
                        )
                diff_base = parent_proc.stdout.strip()
                diff_head = merge_commit
            else:
                # Open or closed-unmerged PR: fetch bounded shallow window first to keep
                # inline request latency small on large repositories; deepen only if
                # merge-base falls outside the initial window.
                refspecs = [f"refs/heads/{target_branch}:refs/remotes/origin/{target_branch}"]
                if source_branch:
                    refspecs.append(f"refs/heads/{source_branch}:refs/remotes/origin/{source_branch}")
                fetched = guarded_fetch(f"--depth={_RISK_SHALLOW_FETCH_DEPTH}", *refspecs, check=False)
                if fetched.returncode != 0:
                    if state == OPEN_PROPOSAL_STATE:
                        # An open PR whose source or target branch cannot be fetched fails closed.
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "HEAD_REVISION_UNAVAILABLE",
                                f"could not fetch open proposal branch {source_branch!r} or target {target_branch!r}",
                            ),
                            [],
                            False,
                        )
                    # Closed-unmerged PR: head branch may have been deleted; fetch target first, then try expected_rev
                    guarded_fetch(
                        f"--depth={_RISK_SHALLOW_FETCH_DEPTH}",
                        f"refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
                        check=True,
                    )
                    if expected_rev and _OBJECT_ID.fullmatch(expected_rev):
                        rev_fetch = guarded_fetch(f"--depth={_RISK_SHALLOW_FETCH_DEPTH}", expected_rev, check=False)
                        if rev_fetch.returncode != 0:
                            return (
                                proposal,
                                risk_classifier.unknown_result(
                                    "HEAD_REVISION_UNAVAILABLE",
                                    f"could not fetch source branch {source_branch!r} or revision {expected_rev[:12]}",
                                ),
                                [],
                                False,
                            )
                    else:
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "HEAD_REVISION_UNAVAILABLE",
                                f"could not fetch source branch {source_branch!r}",
                            ),
                            [],
                            False,
                        )

                target_tip = bare_git(bare, "rev-parse", f"refs/remotes/origin/{target_branch}").stdout.strip()
                head_probe = (
                    bare_git(bare, "rev-parse", "--verify", f"refs/remotes/origin/{source_branch}", check=False)
                    if source_branch
                    else None
                )
                head_sha = head_probe.stdout.strip() if (head_probe and head_probe.returncode == 0) else ""
                if state == OPEN_PROPOSAL_STATE:
                    # Live git branch tip MUST match the forge proposal's sourceRevision.
                    # Never fall back to classifying a stale ancestor if the git branch
                    # already advanced ahead of an eventually-consistent forge API response.
                    if not head_sha or head_sha.lower() != expected_rev.lower():
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "PROPOSAL_BRANCH_MOVED",
                                "the proposal's git branch tip differs from its reported revision",
                            ),
                            [],
                            False,
                        )
                elif expected_rev and head_sha and head_sha.lower() != expected_rev.lower():
                    return (
                        proposal,
                        risk_classifier.unknown_result(
                            "PROPOSAL_BRANCH_MOVED",
                            "the proposal's git branch tip differs from its reported revision",
                        ),
                        [],
                        False,
                    )
                elif expected_rev and not head_sha:
                    sha_probe = bare_git(bare, "rev-parse", "--verify", f"{expected_rev}^{{commit}}", check=False)
                    if sha_probe.returncode != 0 and _OBJECT_ID.fullmatch(expected_rev):
                        guarded_fetch(f"--depth={_RISK_SHALLOW_FETCH_DEPTH}", expected_rev, check=False)
                        sha_probe = bare_git(bare, "rev-parse", "--verify", f"{expected_rev}^{{commit}}", check=False)
                    if sha_probe.returncode != 0:
                        return (
                            proposal,
                            risk_classifier.unknown_result(
                                "PROPOSAL_BRANCH_MOVED",
                                "the proposal's branch moved before its revision could be classified",
                            ),
                            [],
                            False,
                        )
                    head_sha = expected_rev
                if not head_sha:
                    return (
                        proposal,
                        risk_classifier.unknown_result(
                            "MISSING_HEAD_REVISION",
                            "proposal has no resolvable head commit",
                        ),
                        [],
                        False,
                    )

                def _shallow_set() -> set[str]:
                    s_file = bare / "shallow"
                    return set(s_file.read_text(encoding="utf-8").split()) if s_file.is_file() else set()

                mb = bare_git(bare, "merge-base", target_tip, head_sha, check=False)
                shallow_oids = _shallow_set()
                if shallow_oids and (
                    mb.returncode != 0 or not mb.stdout.strip() or mb.stdout.strip() in shallow_oids
                ):
                    deepen_specs = list(refspecs) if head_probe and head_probe.returncode == 0 else [refspecs[0]]
                    guarded_fetch(f"--deepen={_RISK_DEEPEN_STEP}", *deepen_specs, check=False)
                    mb = bare_git(bare, "merge-base", target_tip, head_sha, check=False)
                    shallow_oids = _shallow_set()
                    if shallow_oids and (
                        mb.returncode != 0 or not mb.stdout.strip() or mb.stdout.strip() in shallow_oids
                    ):
                        guarded_fetch("--unshallow", *deepen_specs, check=False)
                        mb = bare_git(bare, "merge-base", target_tip, head_sha, check=False)

                if mb.returncode != 0 or not mb.stdout.strip():
                    return (
                        proposal,
                        risk_classifier.unknown_result(
                            "MERGE_BASE_UNAVAILABLE",
                            f"could not compute merge-base between {target_branch!r} and {head_sha[:12]}",
                        ),
                        [],
                        False,
                    )
                diff_base = mb.stdout.strip()
                diff_head = head_sha

            referenced_paths: set[str] = set()
            helm_referenced_paths: set[str] = set()
            verdict, changed_paths = risk_classifier.classify_git_range(
                bare,
                diff_base,
                diff_head,
                git=bare_git,
                scratch_dir=root,
                disable_gitattributes=True,
                out_referenced_paths=referenced_paths,
                out_helm_referenced_paths=helm_referenced_paths,
            )

            # For open PRs, check if target branch advanced on any of the same paths
            # (including base/patch files and chart directories/files referenced by
            # rendered Kustomize overlays or Helm charts).
            # Scope diff-tree to staleness_paths in chunks and fail closed on error/truncation.
            full_tree_staleness = "" in referenced_paths or "." in referenced_paths
            staleness_paths = sorted((set(changed_paths) | referenced_paths) - {"", "."})
            if state == OPEN_PROPOSAL_STATE and target_tip and target_tip != diff_base and (
                full_tree_staleness or staleness_paths
            ):
                if full_tree_staleness:
                    adv = bare_git(
                        bare,
                        "--literal-pathspecs",
                        "diff-tree",
                        "-r",
                        "--name-only",
                        "-z",
                        diff_base,
                        target_tip,
                        "--",
                        check=False,
                    )
                    if adv.returncode != 0 or getattr(adv, "truncated", False):
                        stale_base = True
                    elif adv.stdout:
                        raw_adv = (
                            adv.stdout
                            if isinstance(adv.stdout, bytes)
                            else adv.stdout.encode("utf-8", errors="replace")
                        )
                        if any(p for p in raw_adv.split(b"\x00") if p):
                            stale_base = True
                else:
                    for start in range(0, len(staleness_paths), 200):
                        chunk = staleness_paths[start : start + 200]
                        adv = bare_git(
                            bare,
                            "--literal-pathspecs",
                            "diff-tree",
                            "-r",
                            "--name-only",
                            "-z",
                            diff_base,
                            target_tip,
                            "--",
                            *chunk,
                            check=False,
                        )
                        if adv.returncode != 0 or getattr(adv, "truncated", False):
                            stale_base = True
                            break
                        if adv.stdout:
                            raw_adv = (
                                adv.stdout
                                if isinstance(adv.stdout, bytes)
                                else adv.stdout.encode("utf-8", errors="replace")
                            )
                            if any(p for p in raw_adv.split(b"\x00") if p):
                                stale_base = True
                                break
                if not stale_base and helm_referenced_paths:
                    adv_all = bare_git(
                        bare,
                        "--literal-pathspecs",
                        "diff-tree",
                        "-r",
                        "--name-only",
                        "-z",
                        diff_base,
                        target_tip,
                        "--",
                        check=False,
                    )
                    if adv_all.returncode != 0 or getattr(adv_all, "truncated", False):
                        stale_base = True
                    elif adv_all.stdout:
                        raw_all = (
                            adv_all.stdout
                            if isinstance(adv_all.stdout, bytes)
                            else adv_all.stdout.encode("utf-8", errors="replace")
                        )
                        target_paths: list[str] = []
                        decode_failed = False
                        for tok in raw_all.split(b"\x00"):
                            if not tok:
                                continue
                            try:
                                target_paths.append(tok.decode("utf-8", errors="strict"))
                            except UnicodeDecodeError:
                                decode_failed = True
                                break
                        from risk_classifier import helm as _risk_helm

                        if decode_failed or _risk_helm.target_advances_external_consumer(
                            bare_git,
                            bare,
                            target_tip,
                            target_paths,
                            root,
                            disable_gitattributes=True,
                        ):
                            stale_base = True

            if out_context is not None:
                out_context["diff_base"] = diff_base
                out_context["target_tip"] = target_tip
            if out_context is not None and state == OPEN_PROPOSAL_STATE and target_tip:
                resolved_base = ""
                try:
                    if "_practice_base" not in self.__dict__:
                        pinned = self._pinned_base(bound.forge, bound.repo)
                        resolved_base = pinned or self._default_branch_of_remote(
                            bare_git, bare, self._tls_refusal
                        )
                    else:
                        resolved_base = self._practice_base(bound)
                    out_context["base"] = resolved_base
                except (WorkspaceError, subprocess.SubprocessError, OSError) as exc:
                    LOGGER.info(
                        "risk classifier: base lookup failed repo=%s number=%s: %s",
                        bound.repo, number, str(exc)[:300],
                    )
                    out_context["base"] = ""
                if (
                    read_rules
                    and resolved_base
                    and target_branch == resolved_base
                    and "_practice_rules" not in self.__dict__
                ):
                    try:
                        out_context["rules"] = self._read_rules_from_bare(
                            bare_git, bare, root, target_tip
                        )
                    except (WorkspaceError, subprocess.SubprocessError, OSError) as exc:
                        LOGGER.info(
                            "risk classifier: rules read failed repo=%s number=%s: %s",
                            bound.repo, number, str(exc)[:300],
                        )
                        out_context["rules"] = automation_rules.Rules(
                            status=automation_rules.INVALID,
                            error=f"not read ({type(exc).__name__})",
                        )
                rules_read = out_context.get("rules")
                need_ext_scan = scan_external_refs or (
                    read_rules
                    and bool(resolved_base)
                    and target_branch == resolved_base
                    and (
                        rules_read is None
                        or (
                            rules_read.status == automation_rules.LOADED
                            and automation_rules.has_risk_allow_rules(rules_read)
                        )
                    )
                )
                if need_ext_scan:
                    out_context["external_ref_paths"] = self._scan_external_ref_paths(
                        bare_git, bare, target_tip
                    )
                wants_dm = (
                    bool(resolved_base)
                    and target_branch == resolved_base
                    and self._automerge_switch() in automerge_eligibility.LABELLING_SWITCH_VALUES
                    and automation_rules.install_max_risk_ceiling() != "off"
                    and (rules_read is None or automation_rules.has_risk_allow_rules(rules_read))
                )
                if wants_dm:
                    try:
                        out_context["decision_memory"] = self._evaluate_decision_memory_git(
                            bare_git,
                            bare,
                            target_tip,
                            diff_head,
                            diff_base=diff_base,
                        )
                    except (WorkspaceError, subprocess.SubprocessError, OSError) as exc:
                        LOGGER.info(
                            "risk classifier: decision memory check failed repo=%s number=%s: %s",
                            bound.repo, number, str(exc)[:_MAX_DM_LOG_CHARS],
                        )
                        out_context["decision_memory_error"] = str(exc)[:_MAX_DM_ERROR_CHARS] or type(exc).__name__

            return proposal, verdict, changed_paths, stale_base
        except WorkspaceError as exc:
            code = str(exc.fields.get("code") or "GIT_CLASSIFICATION_ERROR")
            LOGGER.info(
                "risk classifier: workspace refusal repo=%s number=%s code=%s: %s",
                bound.repo, number, code, str(exc)[:400],
            )
            return (
                proposal,
                risk_classifier.unknown_result(
                    code if code == "CLONE_TOO_LARGE" else "GIT_CLASSIFICATION_ERROR",
                    f"failed to classify proposal from git: {code}",
                ),
                [],
                False,
            )
        except Exception as exc:  # noqa: BLE001 -- fail closed to unknown on any unexpected classifier/git error
            LOGGER.info(
                "risk classifier: git read failed repo=%s number=%s: %s",
                bound.repo, number, str(exc)[:400],
            )
            return (
                proposal,
                risk_classifier.unknown_result(
                    "GIT_CLASSIFICATION_ERROR",
                    f"failed to classify proposal from git: {type(exc).__name__}",
                ),
                [],
                False,
            )
        finally:
            self._discard_scratch(root)

    def _resolve_target(
        self,
        payload: dict[str, Any],
        changed_paths: list[str],
        *,
        rules: automation_rules.Rules | None = None,
        base: str = "",
    ) -> autonomy_target.ResolvedTarget:
        """Resolve verified cluster and environment via the shared target resolver."""
        return autonomy_target.resolve_target(
            changed_paths,
            explicit_cluster=payload.get("cluster"),
            rules=rules,
            base=base,
            cluster_read=self._cluster_read,
            cluster_exclusions=self._cluster_exclusions,
        )

    def _resolve_risk_environment(
        self,
        payload: dict[str, Any],
        changed_paths: list[str],
        *,
        rules: automation_rules.Rules | None = None,
        base: str = "",
    ) -> tuple[str, str]:
        """Resolve verified environment from `clusters/<name>/` cluster labels or declared `rules.environments`."""
        target = self._resolve_target(payload, changed_paths, rules=rules, base=base)
        return target.environment, target.error

    def _read_rules_from_bare(
        self,
        bare_git: Callable[..., Any],
        bare: Path,
        root: Path,
        target_tip: str,
    ) -> automation_rules.Rules:
        """Read `.kube-agents/automation.yaml` directly from `target_tip` in `bare`."""
        dir_listed = bare_git(
            bare,
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            SNAPSHOT_LISTING_FORMAT,
            target_tip,
            "--",
            ".kube-agents",
            check=False,
        )
        if dir_listed.returncode != 0 or getattr(dir_listed, "truncated", False):
            return automation_rules.Rules(status=automation_rules.INVALID, error="not read")
        dir_out = (dir_listed.stdout or "").strip("\x00")
        if not dir_out:
            return automation_rules.Rules(status=automation_rules.ABSENT)
        dir_parts = dir_out.split(" ", 2)
        if len(dir_parts) != 3 or dir_parts[0] != GIT_MODE_TREE or dir_parts[2] != ".kube-agents":
            return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")

        file_listed = bare_git(
            bare,
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            SNAPSHOT_LISTING_FORMAT,
            target_tip,
            "--",
            automation_rules.RULES_FILE,
            check=False,
        )
        if file_listed.returncode != 0 or getattr(file_listed, "truncated", False):
            return automation_rules.Rules(status=automation_rules.INVALID, error="not read")
        entries = [e for e in (file_listed.stdout or "").split("\x00") if e]
        if not entries:
            return automation_rules.Rules(status=automation_rules.ABSENT)
        if len(entries) != 1:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
        parts = entries[0].split(" ", 2)
        if len(parts) != 3 or parts[2] != automation_rules.RULES_FILE:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
        mode, size_str, _ = parts
        if mode == GIT_MODE_SYMLINK or mode in GIT_MODES_DIRECTORY:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
        try:
            blob_size = int(size_str)
        except ValueError:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
        if blob_size > automation_rules.MAX_FILE_BYTES:
            return automation_rules.Rules(
                status=automation_rules.INVALID,
                error=f"larger than {automation_rules.MAX_FILE_BYTES} bytes",
            )

        attributes = bare / SNAPSHOT_ATTRIBUTES_FILE
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text(SNAPSHOT_ATTRIBUTES, encoding="utf-8")
        rules_tar = root / "automation-rules.tar"
        try:
            written = bare_git(
                bare,
                "--literal-pathspecs",
                "archive",
                "--format=tar",
                f"--output={rules_tar}",
                target_tip,
                "--",
                automation_rules.RULES_FILE,
                check=False,
            )
            if written.returncode != 0:
                return automation_rules.Rules(status=automation_rules.INVALID, error="not read")
            with tarfile.open(rules_tar) as tar:
                members = [m for m in tar.getmembers() if not m.isdir()]
                if len(members) != 1 or not members[0].isreg() or members[0].name != automation_rules.RULES_FILE:
                    return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
                extracted = tar.extractfile(members[0])
                if extracted is None:
                    return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
                raw = extracted.read(automation_rules.MAX_FILE_BYTES + 1)
        except (OSError, tarfile.TarError, ValueError) as exc:
            return automation_rules.Rules(status=automation_rules.INVALID, error=f"not read ({exc})")
        finally:
            rules_tar.unlink(missing_ok=True)
        try:
            return automation_rules.parse(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not UTF-8")

    @staticmethod
    def _scan_external_ref_paths(
        bare_git: Callable[..., Any],
        bare: Path,
        target_tip: str,
    ) -> tuple[str, ...] | None:
        """List Kustomize/Helm/symlink paths in ``target_tip`` that can pull in files outside their directory."""
        listed = bare_git(
            bare,
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            target_tip,
            check=False,
        )
        if listed.returncode != 0 or getattr(listed, "truncated", False):
            return None
        raw = listed.stdout or ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        found: list[str] = []
        for entry in raw.split("\x00"):
            if not entry:
                continue
            header, sep, rel_path = entry.partition("\t")
            if not sep or not rel_path:
                continue
            mode = header.split(" ", 1)[0]
            base_name = rel_path.rsplit("/", 1)[-1]
            if mode == GIT_MODE_SYMLINK or base_name in autonomy_target.EXTERNAL_REF_FILENAMES:
                found.append(rel_path)
        return tuple(found)

    @staticmethod
    def _repo_urls_for_binding(bound: Binding | None, payload: dict[str, Any]) -> tuple[str, ...]:
        """Candidate repository URLs (including forge `clone_url`) for reconciler repo matching."""
        urls: list[str] = []
        if bound is not None and bound.repo:
            clone_fn = getattr(bound.forge, "clone_url", None)
            if callable(clone_fn):
                try:
                    cloned = clone_fn(bound.repo)
                    if isinstance(cloned, str) and cloned and cloned not in urls:
                        urls.append(cloned)
                except Exception:  # noqa: BLE001
                    pass
            hosts = getattr(bound.forge, "hosts", None)
            host = hosts[0] if hosts else ""
            if host:
                canonical = f"{HTTPS_SCHEME_PREFIX}{host}/{bound.repo.lstrip('/')}"
                if canonical not in urls:
                    urls.append(canonical)
        raw_repo = str(payload.get("repository") or "")
        if raw_repo and raw_repo not in urls:
            urls.append(raw_repo)
        return tuple(urls)

    def _evaluate_risk_automerge(
        self,
        payload: dict[str, Any],
        base: str,
        switch: str,
        verdict: risk_classifier.ClassificationResult,
        changed_paths: list[str],
        stale_base: bool,
        *,
        rules_override: automation_rules.Rules | None = None,
        bound: Binding | None = None,
        external_ref_paths: tuple[str, ...] | None = None,
        decision_memory: Mapping[str, Any] | None = None,
        decision_memory_error: str = "",
    ) -> tuple[str | None, str]:
        """Evaluate switch, autonomy dial, stale-base guard, cluster env, rules, reconciler safety guard, and OKF."""
        if switch not in automerge_eligibility.LABELLING_SWITCH_VALUES:
            return None, "KUBEAGENTS_AUTOMERGE is off"
        hold = automerge_label_hold() if switch == "on" else None
        if hold is not None:
            return None, hold
        if stale_base:
            return None, "base branch modified the same file since this PR branched; rebase required"
        if not verdict.supported:
            first_code = verdict.reasons[0].code if verdict.reasons else "UNSUPPORTED"
            first_msg = verdict.reasons[0].message if verdict.reasons else "proposal could not be deterministically classified"
            return None, f"classification is unsupported ({first_code}: {first_msg})"
        rules = (
            rules_override
            if (rules_override is not None and "_practice_rules" not in self.__dict__)
            else self._practice_rules(payload, base)
        )
        if rules.status != automation_rules.LOADED:
            return None, f"{automation_rules.RULES_FILE} on {base} allows nothing ({rules.status})"
        if not automation_rules.has_risk_allow_rules(rules):
            return None, f"{automation_rules.RULES_FILE} has no max_risk allow rules"
        target = self._resolve_target(payload, changed_paths, rules=rules, base=base)
        if target.error:
            return None, target.error
        env = target.environment
        ceiling = automation_rules.install_max_risk_ceiling()
        decision = automation_rules.decide_risk(
            rules,
            verdict.risk_level,
            env,
            disruptiveness=verdict.disruptiveness,
            revertability=verdict.revertability,
            effective_changes=verdict.effective_changes,
            supported=verdict.supported,
            install_max_risk=ceiling,
            reason_codes=[r.code for r in verdict.reasons if r.code],
        )
        if not decision.allowed:
            LOGGER.info("risk automerge refused env=%s level=%s: %s", env, verdict.risk_level, decision.reason)
            if decision.reason.startswith(("denied by automerge.deny[", "no allow rule permits risk")):
                return None, f"{automation_rules.RULES_FILE} does not allow this change in this cluster's environment"
            return None, decision.reason
        reconciler_check = autonomy_target.verify_reconciler_scope(
            target,
            repo_url=self._repo_urls_for_binding(bound, payload),
            base=base,
            changed_paths=changed_paths,
            cluster_read=self._cluster_read,
            cluster_exclusions=self._cluster_exclusions,
            external_ref_paths=external_ref_paths,
        )
        if not reconciler_check.allowed:
            LOGGER.info(
                "risk automerge refused by reconciler guard env=%s level=%s: %s",
                env,
                verdict.risk_level,
                reconciler_check.reason,
            )
            return None, reconciler_check.reason
        if decision_memory_error:
            return None, DECISION_MEMORY_HOLDBACK_ERROR_REASON
        dm_hold = _decision_memory_automerge_holdback(decision_memory)
        if dm_hold:
            return None, dm_hold
        return automerge_eligibility.LABEL_FOR_SWITCH[switch], f"{automation_rules.RULES_FILE} allows auto-merge"

    def _practice_risk_qualifies(
        self,
        bound: Binding,
        payload: dict[str, Any],
        number: int,
        proposal: dict[str, Any],
        switch: str,
    ) -> tuple[bool, str, risk_classifier.ClassificationResult | None]:
        """Return `(qualifies, reason, verdict)` if an open agent PR is evaluated under `max_risk` rules.

        Fast-paths out without cloning when `.kube-agents/automation.yaml` has no
        `max_risk` allow rules, keeping `no-pdb`-only repos zero-overhead.
        """
        try:
            if automation_rules.install_max_risk_ceiling() == "off":
                return False, "", None
            base = self._practice_base(bound)
            if not base or proposal.get("target") != base:
                return False, "", None
            rules = self._practice_rules(payload, base)
            if not automation_rules.has_risk_allow_rules(rules):
                return False, "", None
            git_ctx: dict[str, Any] = {}
            _, verdict, changed_paths, stale_base = self._classify_proposal_from_git(
                bound, number, proposal_override=proposal, out_context=git_ctx, scan_external_refs=True
            )
            dm_out = git_ctx.get("decision_memory")
            dm_err = str(git_ctx.get("decision_memory_error") or "")
            if git_ctx.get("base") != base or (dm_out is None and not dm_err):
                dm_err = DECISION_MEMORY_HOLDBACK_ERROR_REASON
            want, reason = self._evaluate_risk_automerge(
                payload,
                base,
                switch,
                verdict,
                changed_paths,
                stale_base,
                rules_override=rules,
                bound=bound,
                external_ref_paths=git_ctx.get("external_ref_paths"),
                decision_memory=dm_out,
                decision_memory_error=dm_err,
            )
            head_rev = str(proposal.get("sourceRevision") or "")
            if want == automerge_eligibility.AUTOMERGE_LABEL:
                base_rev = str(git_ctx.get("target_tip") or git_ctx.get("diff_base") or "")
                if not getattr(bound.forge, "commit_statuses", False) or not _OBJECT_ID.fullmatch(head_rev):
                    return False, "forge cannot record a commit-bound auto-merge status", verdict
                bound.forge.commit_status_set(
                    bound.api,
                    bound.repo,
                    {
                        "revision": head_rev,
                        "state": "success",
                        "context": RISK_AUTOMERGE_STATUS_CONTEXT,
                        "description": _format_risk_status_description(verdict, base_rev, prefix="eligible "),
                    },
                )
            elif (
                want is None
                and switch == "on"
                and reason
                in (
                    DECISION_MEMORY_HOLDBACK_ERROR_REASON,
                    _decision_memory_automerge_holdback(dm_out),
                    # Draft mode: the green status goes with the label this step removes.
                    DRAFT_MODE_AUTOMERGE_REASON,
                )
                and getattr(bound.forge, "commit_statuses", False)
                and _OBJECT_ID.fullmatch(head_rev)
            ):
                try:
                    bound.forge.commit_status_set(
                        bound.api,
                        bound.repo,
                        {
                            "revision": head_rev,
                            "state": "pending",
                            "context": RISK_AUTOMERGE_STATUS_CONTEXT,
                            "description": f"{DM_STATUS_HELD_PREFIX}{reason}"[:_MAX_STATUS_DESC_LEN],
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.info(
                        "auto-merge holdback status failed repo=%s number=%s: %s",
                        bound.repo, number, str(exc)[:_MAX_DM_LOG_CHARS],
                    )
            return want is not None, reason, verdict
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("practice risk fallback failed repo=%s number=%s: %s", bound.repo, number, str(exc)[:300])
            return False, "", None

    def _automerge_status_is_green(self, bound: Binding, number: int, head_rev: str) -> bool:
        """Whether the newest auto-merge status the forge holds on `head_rev` is `success`.

        False when it is anything else, when the head carries none, and when
        the read fails: an unread head may never have been green, and a
        `pending` posted there would be the first status it gets.
        """
        if not getattr(bound.forge, "commit_statuses", False) or not _OBJECT_ID.fullmatch(head_rev):
            return False
        try:
            answer = bound.forge.commit_status_get(
                bound.api, bound.repo, {"revision": head_rev, "context": RISK_AUTOMERGE_STATUS_CONTEXT}
            )
            return ((answer or {}).get("status") or {}).get("state") == STATUS_SUCCESS
        except Exception as exc:  # noqa: BLE001 -- unread is not green; the judgement goes on
            LOGGER.warning(
                "auto-merge status read failed, nothing taken back repo=%s number=%s rev=%s: %s",
                bound.repo, number, head_rev[:_STATUS_LOG_REV_CHARS], str(exc)[:_MAX_DM_LOG_CHARS],
            )
            return False

    def _carries_brokers_on_label(self, bound: Binding, carried: Iterable[str]) -> bool:
        """Whether `carried` holds the `on` label on a forge where labels are the broker's alone.

        There the label is the mark an earlier judgement left, and a judgement
        that refuses takes it off. The green status it came with is then set
        back without a status read: a read that fails would leave the head
        green with no label to say so.
        """
        if not self._risk_label_gate(bound)[0]:
            return False
        on_label = automerge_eligibility.AUTOMERGE_LABEL.casefold()
        return any(str(label).casefold() == on_label for label in carried)

    @staticmethod
    def _own_proposal_of_this_repo(bound: Binding, proposal: Mapping[str, Any], viewer: str) -> bool:
        """Whether `proposal` is `viewer`'s own and its head is in this repository: the only kind granted a green status.

        `viewer` is the answer of a read that succeeded; "" is a credential
        that cannot say who it is, which owns nothing.
        """
        if not viewer or _login_key(str(proposal.get("author") or "")) != _login_key(viewer):
            return False
        source_repo = str(proposal.get("sourceRepo") or "")
        return bool(source_repo) and source_repo.casefold() == bound.repo.casefold()

    def _surely_a_recipes_fix(
        self, bound: Binding, payload: dict[str, Any], number: int, proposal: dict[str, Any], diff: Any = None
    ) -> bool:
        """Whether a read answered that `proposal` is a registered recipe's fix.

        `diff` is the proposal's diff, or None to read it. False when it is
        none, and when a read fails: unread is not an answer.
        """
        try:
            if diff is None:
                diff = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number, "diff": True}) or {}).get("diff")
            return self._is_recognized_recipe_proposal(bound, payload, proposal, diff) is True
        except Exception as exc:  # noqa: BLE001 -- unread is not an answer
            LOGGER.info(
                "auto-merge take-back: recipe check failed repo=%s number=%s type=%s: %s",
                bound.repo, number, type(exc).__name__, str(exc)[:_MAX_DM_LOG_CHARS],
            )
            return False

    def _carried_label_never_green(
        self, bound: Binding, payload: dict[str, Any], number: int, proposal: dict[str, Any], diff: Any = None
    ) -> bool:
        """Whether a read answered that this credential never made `proposal` green.

        True for someone else's proposal, one whose head is in another
        repository, and a recipe's fix. False when a read fails: the caller
        then takes the status back without reading it.
        """
        try:
            if not self._own_proposal_of_this_repo(bound, proposal, self._viewer(bound)):
                return True
        except Exception as exc:  # noqa: BLE001 -- unread is not an answer
            LOGGER.info(
                "auto-merge take-back: viewer read failed repo=%s number=%s type=%s: %s",
                bound.repo, number, type(exc).__name__, str(exc)[:_MAX_DM_LOG_CHARS],
            )
        return self._surely_a_recipes_fix(bound, payload, number, proposal, diff)

    def _take_back_green_automerge_status(self, bound: Binding, number: int, head_rev: str, reason: str) -> bool:
        """Post `pending` over a green auto-merge status on `head_rev`; True when posted.

        Read first: a head whose newest status is not green gets nothing, so
        no proposal that was never eligible is left with a standing `pending`.
        Never raises.
        """
        if not self._automerge_status_is_green(bound, number, head_rev):
            return False
        return self._post_automerge_pending(bound, number, head_rev, reason)

    def _post_automerge_pending(self, bound: Binding, number: int, head_rev: str, reason: str) -> bool:
        """Post a `pending` auto-merge status that names `reason` on `head_rev`; True when posted. Never raises."""
        try:
            bound.forge.commit_status_set(
                bound.api,
                bound.repo,
                {
                    "revision": head_rev,
                    "state": STATUS_PENDING,
                    "context": RISK_AUTOMERGE_STATUS_CONTEXT,
                    "description": f"{DM_STATUS_HELD_PREFIX}{reason}"[:_MAX_STATUS_DESC_LEN],
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001
            LOGGER.info(
                "auto-merge status revocation failed repo=%s number=%s: %s",
                bound.repo, number, str(exc)[:_MAX_DM_LOG_CHARS],
            )
            return False

    @staticmethod
    def _risk_label_gate(bound: Binding) -> tuple[bool, str]:
        """Check whether this forge supports broker-exclusive proposal labels."""
        if not getattr(bound.forge, "labels", False):
            return False, "this forge has no labels"
        if type(bound.forge).text_sets_labels:
            return False, "on this forge a comment or a description can set a label, so no label is the broker's alone"
        return True, ""

    def _risk_proposal_provenance(
        self,
        bound: Binding,
        proposal: dict[str, Any],
        *,
        base_override: str | None = None,
        expected_head_sha: str = "",
    ) -> tuple[bool, str, str]:
        """Check proposal state, non-fork/SHA provenance, credential authorship, and target base branch."""
        if proposal.get("state") != OPEN_PROPOSAL_STATE:
            return False, "the proposal is not open", ""
        source_repo = str(proposal.get("sourceRepo") or "")
        if not source_repo or source_repo.casefold() != bound.repo.casefold():
            return False, "the proposal is from a fork, not this repository", ""
        source_rev = str(proposal.get("sourceRevision") or "")
        if not source_rev or not _OBJECT_ID.fullmatch(source_rev):
            return False, "the proposal has no verified commit revision id", ""
        if expected_head_sha and source_rev.lower() != expected_head_sha.lower():
            return False, "the proposal's head revision does not match expected_head_sha", ""
        viewer = self._viewer(bound)
        if not viewer or _login_key(str(proposal.get("author") or "")) != _login_key(viewer):
            return False, "the proposal is not this credential's own", ""
        if base_override is not None and "_practice_base" not in self.__dict__:
            base = base_override
        else:
            try:
                base = self._practice_base(bound)
            except (WorkspaceError, subprocess.SubprocessError, OSError) as exc:
                LOGGER.info("risk label: base lookup failed repo=%s: %s", bound.repo, str(exc)[:300])
                base = ""
        if not base or proposal.get("target") != base:
            return False, f"{OFF_BASE_BRANCH_REASON_PREFIX} ({base or 'unknown'})", base
        return True, "", base

    def _risk_proposal_gate(
        self,
        bound: Binding,
        proposal: dict[str, Any],
        *,
        base_override: str | None = None,
        expected_head_sha: str = "",
    ) -> tuple[bool, str, str]:
        """Check forge label capability plus proposal provenance."""
        labels_ok, label_reason = self._risk_label_gate(bound)
        if not labels_ok:
            return False, label_reason, ""
        return self._risk_proposal_provenance(
            bound,
            proposal,
            base_override=base_override,
            expected_head_sha=expected_head_sha,
        )

    def proposal_classify_risk(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Deterministically classify a pull request's risk from broker-verified git state.

        Read-only verb: returns `schema_version: 2` 4-axis classification plus
        current autonomy-dial and `.kube-agents/automation.yaml` eligibility.
        """
        number = validate_number(payload.get("number"))
        expected_sha = _extract_expected_head_sha(payload)
        bound = self._bind(payload)
        switch = self._automerge_switch()
        dial_ok = dial_allows_automerge()
        level = dial_level()
        ceiling = automation_rules.install_max_risk_ceiling()

        wants_rules = switch in automerge_eligibility.LABELLING_SWITCH_VALUES
        git_ctx: dict[str, Any] = {}
        proposal, verdict, changed_paths, stale_base = self._classify_proposal_from_git(
            bound,
            number,
            expected_head_sha=expected_sha,
            out_context=git_ctx if wants_rules else None,
            read_rules=wants_rules,
        )
        want_label: str | None = None
        eligible_for_automerge = False
        if switch not in automerge_eligibility.LABELLING_SWITCH_VALUES:
            am_reason = "KUBEAGENTS_AUTOMERGE is off"
        else:
            prov_ok, prov_reason, base = self._risk_proposal_provenance(
                bound,
                proposal,
                base_override=git_ctx.get("base"),
                expected_head_sha=expected_sha,
            )
            labels_ok, label_reason = self._risk_label_gate(bound)
            has_statuses = bool(getattr(bound.forge, "commit_statuses", False))
            held = schedule_label_refusal(proposal)
            if not prov_ok:
                am_reason = prov_reason
            elif not labels_ok and not has_statuses:
                am_reason = label_reason
            elif held is not None:
                # What `proposal_risk_label` holds back, this read does not offer.
                am_reason = held
            else:
                want_eval, am_reason = self._evaluate_risk_automerge(
                    payload,
                    base,
                    switch,
                    verdict,
                    changed_paths,
                    stale_base,
                    rules_override=git_ctx.get("rules"),
                    bound=bound,
                    external_ref_paths=git_ctx.get("external_ref_paths"),
                    decision_memory=git_ctx.get("decision_memory"),
                    decision_memory_error=str(git_ctx.get("decision_memory_error") or ""),
                )
                if want_eval is not None:
                    diff_view = bound.forge.proposal_view(bound.api, bound.repo, {"number": number, "diff": True}) or {}
                    recognized = self._is_recognized_recipe_proposal(bound, payload, proposal, diff_view.get("diff"))
                    if recognized:
                        want_eval = None
                        am_reason = "the proposal matches a registered fix recipe and must pass its recipe safety checks"
                    elif recognized is None:
                        want_eval = None
                        am_reason = RECIPE_CHECK_NOT_READ_REASON
                if want_eval is not None:
                    if labels_ok:
                        want_label = want_eval
                        eligible_for_automerge = True
                    elif want_eval == automerge_eligibility.AUTOMERGE_LABEL and has_statuses:
                        eligible_for_automerge = True
                    else:
                        am_reason = label_reason

        out = verdict.to_dict()
        out["number"] = number
        out["sourceRevision"] = str(proposal.get("sourceRevision") or "")
        out["stale_base"] = stale_base
        out["automerge"] = {
            "switch": switch,
            "dial_allows_automerge": dial_ok,
            "dial_level": level,
            "install_max_risk": ceiling,
            "eligible_for_automerge": eligible_for_automerge,
            "would_label": want_label,
            "reason": am_reason,
        }
        return bound.stamp(out)

    def proposal_risk_label(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Classify a PR from git and apply SHA-bound commit statuses + `risk:<level>` and auto-merge labels."""
        number = validate_number(payload.get("number"))
        raw_expected = payload.get("expected_head_sha")
        if raw_expected is None:
            raw_expected = payload.get("expectedRevision")
        expected_sha = validate_revision(raw_expected, "expected_head_sha")
        bound = self._bind(payload)
        switch = self._automerge_switch()

        wants_rules = switch in automerge_eligibility.LABELLING_SWITCH_VALUES
        git_ctx: dict[str, Any] = {}
        proposal, verdict, changed_paths, stale_base = self._classify_proposal_from_git(
            bound,
            number,
            expected_head_sha=expected_sha,
            out_context=git_ctx,
            read_rules=wants_rules,
        )
        transient_mismatch = any(
            r.code in ("PROPOSAL_BRANCH_MOVED", "HEAD_SHA_MISMATCH") for r in verdict.reasons
        )
        packaging_unsupported = _is_packaging_unsupported(verdict)
        want_risk_label = None if (transient_mismatch or packaging_unsupported) else verdict.risk_label
        prov_ok, prov_reason, base = self._risk_proposal_provenance(
            bound,
            proposal,
            base_override=git_ctx.get("base"),
            expected_head_sha=expected_sha,
        )
        labels_ok, label_reason = self._risk_label_gate(bound)
        gate_ok = prov_ok and labels_ok

        want_auto_eval: str | None = None
        eval_reason = ""
        dm_out = git_ctx.get("decision_memory")
        dm_err = str(git_ctx.get("decision_memory_error") or "")
        # A schedule's proposal gets its risk label, no auto-merge label and no
        # `success` auto-merge status: its eligibility is not evaluated, and a
        # reserved label it carries is not kept (the on label comes off under a
        # `pending` status, below). Off, no auto-merge label is granted and the schedule check is not asked.
        held = schedule_label_refusal(proposal) if wants_rules else None
        if prov_ok and held is not None:
            eval_reason = held
        elif prov_ok:
            want_auto_eval, eval_reason = self._evaluate_risk_automerge(
                payload,
                base,
                switch,
                verdict,
                changed_paths,
                stale_base,
                rules_override=git_ctx.get("rules"),
                bound=bound,
                external_ref_paths=git_ctx.get("external_ref_paths"),
                decision_memory=dm_out,
                decision_memory_error=dm_err,
            )
            if want_auto_eval is not None:
                diff_view = bound.forge.proposal_view(bound.api, bound.repo, {"number": number, "diff": True}) or {}
                recognized = self._is_recognized_recipe_proposal(bound, payload, proposal, diff_view.get("diff"))
                if recognized:
                    want_auto_eval = None
                    eval_reason = "the proposal matches a registered fix recipe and must pass its recipe safety checks"
                elif recognized is None:
                    want_auto_eval = None
                    eval_reason = RECIPE_CHECK_NOT_READ_REASON

        carried_risk = _risk_labels_on(proposal)
        carried_auto = _reserved_labels_on(proposal)
        # Preserve an already-carried recipe auto-merge label (`no-pdb`) when risk
        # rules didn't independently grant one.
        keep_auto: set[str] = set()
        if (
            want_auto_eval is None
            and held is None
            and carried_auto
            and gate_ok
            and not transient_mismatch
            and switch in automerge_eligibility.LABELLING_SWITCH_VALUES
        ):
            try:
                view_diff = bound.forge.proposal_view(bound.api, bound.repo, {"number": number, "diff": True}) or {}
                viewer = self._viewer(bound)
                checks: list[dict] = []
                if self._practice_refusal(bound, payload, viewer, proposal, view_diff.get("diff"), checks) is None:
                    recipe_want = automerge_eligibility.LABEL_FOR_SWITCH.get(switch)
                    if recipe_want and (recipe_want != automerge_eligibility.AUTOMERGE_LABEL or automerge_label_hold() is None):
                        keep_auto.add(recipe_want)
            except Exception:  # noqa: BLE001
                pass

        # Bind the verdict and any auto-merge eligibility to the exact judged head SHA
        # and base revision via broker-owned commit statuses on every status-capable forge.
        head_rev = str(proposal.get("sourceRevision") or "")
        base_rev = str(git_ctx.get("target_tip") or git_ctx.get("diff_base") or "")
        verdict_status_posted = False
        auto_status_posted = False
        if prov_ok and not transient_mismatch and _OBJECT_ID.fullmatch(head_rev):
            if getattr(bound.forge, "commit_statuses", False):
                try:
                    bound.forge.commit_status_set(
                        bound.api,
                        bound.repo,
                        {
                            "revision": head_rev,
                            "state": "success",
                            "context": RISK_VERDICT_STATUS_CONTEXT,
                            "description": _format_risk_status_description(verdict, base_rev),
                        },
                    )
                    verdict_status_posted = True
                except Exception as exc:  # noqa: BLE001 -- informational risk status is best-effort
                    LOGGER.info(
                        "risk commit status failed repo=%s number=%s rev=%s: %s",
                        bound.repo, number, head_rev[:12], str(exc)[:300],
                    )
            if want_auto_eval == automerge_eligibility.AUTOMERGE_LABEL:
                if not getattr(bound.forge, "commit_statuses", False):
                    want_auto_eval = None
                    eval_reason = "forge cannot record a commit-bound auto-merge status"
                else:
                    try:
                        bound.forge.commit_status_set(
                            bound.api,
                            bound.repo,
                            {
                                "revision": head_rev,
                                "state": "success",
                                "context": RISK_AUTOMERGE_STATUS_CONTEXT,
                                "description": _format_risk_status_description(
                                    verdict, base_rev, prefix="eligible "
                                ),
                            },
                        )
                        auto_status_posted = True
                    except Exception as exc:  # noqa: BLE001 -- fail closed when status cannot be recorded
                        LOGGER.warning(
                            "auto-merge commit status failed repo=%s number=%s rev=%s: %s",
                            bound.repo, number, head_rev[:12], str(exc)[:300],
                        )
                        want_auto_eval = None
                        eval_reason = "could not record commit-bound auto-merge status on head revision"
            elif (
                getattr(bound.forge, "commit_statuses", False)
                and automerge_eligibility.AUTOMERGE_LABEL not in keep_auto
                and (
                    (
                        switch == "on"
                        and bool(eval_reason)
                        and eval_reason in (DECISION_MEMORY_HOLDBACK_ERROR_REASON, _decision_memory_automerge_holdback(dm_out))
                    )
                    # Draft mode takes back a green status an earlier judgement
                    # left on this head, label or no label: a status-only forge
                    # carries none, and the practice step may have removed it.
                    or eval_reason == DRAFT_MODE_AUTOMERGE_REASON
                    or self._carries_brokers_on_label(bound, carried_auto)
                    # No label says a green status is on this head where the
                    # forge carries none or an earlier judgement took it off,
                    # so the status is read, last: what holds above needs no read.
                    or self._automerge_status_is_green(bound, number, head_rev)
                )
            ):
                # `practice` grants its own label and no green status, so its
                # reason here is the switch, not the rules that allowed.
                held_reason = (
                    eval_reason
                    if want_auto_eval is None
                    else AUTOMERGE_SWITCH_NOT_ON_REASON.format(switch=switch)
                )
                self._post_automerge_pending(bound, number, head_rev, held_reason)
        elif not prov_ok and not transient_mismatch and prov_reason.startswith(OFF_BASE_BRANCH_REASON_PREFIX):
            # This credential's own open proposal, refused for its base branch
            # before its rules are read, grants no merge either, so a green
            # status an earlier judgement left on its head is taken back.
            if self._carries_brokers_on_label(bound, carried_auto) and not self._surely_a_recipes_fix(
                bound, payload, number, proposal
            ):
                # The carried label comes off below, so its status is not left
                # to a read that can fail, whether the proposal was retargeted
                # or the base branch could not be read. A recipe's fix carries
                # the label and no status, so its head is read, below.
                self._post_automerge_pending(bound, number, head_rev, prov_reason)
            elif base and proposal.get("target") != base:
                # No label says a green status is there, so the head is read. A
                # refusal carries `base` only once the base branch was read: a
                # failed lookup takes nothing back.
                self._take_back_green_automerge_status(bound, number, head_rev, prov_reason)

        if not prov_ok:
            want_risk_apply: str | None = None
            want_auto: str | None = None
            reason = prov_reason
        elif not labels_ok:
            want_risk_apply = None
            want_auto = None
            reason = eval_reason if auto_status_posted else label_reason
        else:
            want_risk_apply = want_risk_label
            want_auto = want_auto_eval
            reason = eval_reason
        status_posted = verdict_status_posted or auto_status_posted

        carried_risk_fold = {lbl.casefold() for lbl in carried_risk}
        carried_auto_fold = {lbl.casefold() for lbl in carried_auto}
        want_all = [lbl for lbl in (want_risk_apply, want_auto) if lbl is not None]
        to_add = [
            lbl
            for lbl in want_all
            if lbl.casefold() not in carried_risk_fold and lbl.casefold() not in carried_auto_fold
        ]
        added: list[str] = []
        after: dict[str, Any] | None = None

        if to_add:
            fresh = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
            if fresh.get("state") != OPEN_PROPOSAL_STATE or fresh.get("sourceRevision") != proposal.get("sourceRevision"):
                reason = "the proposal moved, merged or closed while it was judged"
                want_risk_apply = None
                want_auto = None
                to_add = []

        if to_add:
            for lbl in to_add:
                if lbl in risk_classifier.RISK_LABEL_COLORS:
                    bound.forge.label_ensure(
                        bound.api,
                        bound.repo,
                        {
                            "name": lbl,
                            "color": risk_classifier.RISK_LABEL_COLORS[lbl],
                            "description": risk_classifier.RISK_LABEL_DESCRIPTIONS[lbl],
                        },
                    )
                elif lbl in automerge_eligibility.LABEL_DESCRIPTIONS:
                    bound.forge.label_ensure(
                        bound.api,
                        bound.repo,
                        {
                            "name": lbl,
                            "color": automerge_eligibility.LABEL_COLOR,
                            "description": automerge_eligibility.LABEL_DESCRIPTIONS[lbl],
                        },
                    )
            bound.forge.proposal_update(bound.api, bound.repo, {"number": number, "labelsAdd": to_add})
            added = list(to_add)
            for lbl in added:
                if lbl.casefold().startswith(risk_classifier.RISK_LABEL_PREFIX):
                    carried_risk.append(lbl)
                else:
                    carried_auto.append(lbl)

        # Post-write revision check: rollback newly added labels if branch moved to a
        # different SHA; preserve labels if the PR merged immediately at the same SHA.
        if want_risk_apply is not None or want_auto is not None or carried_risk or carried_auto:
            if gate_ok:
                after = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
                if after.get("sourceRevision") != proposal.get("sourceRevision"):
                    reason = "the proposal's branch moved while it was judged"
                    want_risk_apply = None
                    want_auto = None
                    keep_auto.clear()

        can_manage_labels = bool(getattr(bound.forge, "labels", False)) and not type(bound.forge).text_sets_labels
        should_reconcile_stale = can_manage_labels and (
            gate_ok or bool(added) or proposal.get("state") == OPEN_PROPOSAL_STATE
        )
        stale_risk: list[str] = []
        if should_reconcile_stale:
            kept_primary = False
            for lbl in carried_risk:
                if (
                    not kept_primary
                    and want_risk_apply is not None
                    and lbl.casefold() == want_risk_apply.casefold()
                ):
                    kept_primary = True
                else:
                    stale_risk.append(lbl)
        stale_auto = (
            [lbl for lbl in carried_auto if lbl != want_auto and lbl not in keep_auto]
            if should_reconcile_stale
            else []
        )
        stale = stale_risk + stale_auto
        base_labels = list((after if after is not None else proposal).get("labels") or [])
        for lbl in added:
            if all(str(existing).strip().casefold() != lbl.casefold() for existing in base_labels):
                base_labels.append(lbl)
        removed_stale = False
        if stale:
            if after is None:
                after = (bound.forge.proposal_view(bound.api, bound.repo, {"number": number}) or {}).get("proposal") or {}
                base_labels = list(after.get("labels") or [])
            # Rollback newly added labels if branch moved; strip stale labels while open
            if added and after.get("sourceRevision") != proposal.get("sourceRevision"):
                bound.forge.proposal_update(bound.api, bound.repo, {"number": number, "labelsRemove": stale})
                removed_stale = True
            elif after.get("state") == OPEN_PROPOSAL_STATE:
                bound.forge.proposal_update(bound.api, bound.repo, {"number": number, "labelsRemove": stale})
                removed_stale = True
        if removed_stale:
            stale_fold = {lbl.casefold() for lbl in stale}
            base_labels = [lbl for lbl in base_labels if str(lbl).strip().casefold() not in stale_fold]

        LOGGER.info(
            "risk label repo=%s number=%s risk=%s blast=%s revert=%s disrupt=%s risk_label=%s automerge_label=%s switch=%s reason=%s",
            bound.repo,
            number,
            verdict.risk_level,
            verdict.blast_radius,
            verdict.revertability,
            verdict.disruptiveness,
            want_risk_apply,
            want_auto,
            switch,
            reason,
        )
        return bound.stamp(
            {
                "number": number,
                "sourceRevision": head_rev,
                "baseRevision": base_rev,
                "commit_status_posted": status_posted,
                "automerge_status_posted": auto_status_posted,
                "stale_base": stale_base,
                "risk_level": verdict.risk_level,
                "blast_radius": verdict.blast_radius,
                "revertability": verdict.revertability,
                "disruptiveness": verdict.disruptiveness,
                "supported": verdict.supported,
                "effective_changes": verdict.effective_changes,
                "risk_label": want_risk_apply,
                "labelled": want_auto is not None,
                "label": want_auto,
                "applied_labels": base_labels,
                "switch": switch,
                "dial_allows_automerge": dial_allows_automerge(),
                "reason": reason,
                "reasons": [r.to_dict() for r in verdict.reasons],
                "classification": verdict.to_dict(),
            }
        )

    def _best_effort_risk_label(
        self,
        bound: Binding,
        payload: dict[str, Any],
        number: int,
        *,
        expected_head_sha: str = "",
    ) -> dict[str, Any] | None:
        """Auto-classify and label an open agent PR inside the broker without failing the write."""
        try:
            req: dict[str, Any] = {"repository": payload.get("repository"), "number": number}
            if isinstance(payload.get("cluster"), str) and payload["cluster"].strip():
                req["cluster"] = payload["cluster"]
            if expected_head_sha:
                req["expected_head_sha"] = expected_head_sha
            res = self.proposal_risk_label(req)
            if expected_head_sha:
                for delay in _PUBLISH_SYNC_DELAYS:
                    codes = {
                        r.get("code")
                        for r in (res.get("reasons") or [])
                        if isinstance(r, Mapping)
                    }
                    if "HEAD_SHA_MISMATCH" not in codes:
                        break
                    time.sleep(delay)
                    res = self.proposal_risk_label(req)
            return res
        except Exception as exc:  # noqa: BLE001 -- never fail proposal_create or publish
            LOGGER.warning("auto risk label skipped repo=%s number=%s: %s", bound.repo, number, str(exc)[:300])
            return None

    def _practice_rules(self, payload: dict[str, Any], target: str) -> automation_rules.Rules:
        """The rules file on `target`, as `automation_rules` reads it: absent
        when the branch has none, refused for anything but one regular file."""
        try:
            snap = self.snapshot(
                {"repository": payload.get("repository"), "ref": target or None, "paths": [automation_rules.RULES_FILE]}
            )
        except WorkspaceError as exc:
            if exc.fields.get("code") == "PATH_NOT_FOUND":
                return automation_rules.Rules(status=automation_rules.ABSENT)
            return automation_rules.Rules(status=automation_rules.INVALID, error=f"not read ({exc})")
        try:
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(snap["archiveBase64"]))) as tar:
                members = [m for m in tar.getmembers() if not m.isdir()]
                if len(members) != 1 or not members[0].isreg() or members[0].name != automation_rules.RULES_FILE:
                    return automation_rules.Rules(status=automation_rules.INVALID, error="not one regular file")
                raw = tar.extractfile(members[0]).read(automation_rules.MAX_FILE_BYTES + 1)
        except (tarfile.TarError, KeyError, ValueError) as exc:
            return automation_rules.Rules(status=automation_rules.INVALID, error=f"not read ({exc})")
        try:
            return automation_rules.parse(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return automation_rules.Rules(status=automation_rules.INVALID, error="not UTF-8")


# The verbs that leave a mark on the forge. Named beside the route table because
# that is where a new verb gets added, and a verb added to one and not the other
# is the mistake this placement is meant to make loud. Every one of them, like
# every read below, is refused at the HTTP layer for a repository this install
# does not manage; the set is kept because a write is what that refusal exists
# for, and the classification test reads it.
WRITE_VERBS = frozenset(
    {
        "publish",
        "proposal-create",
        "proposal-comment",
        "proposal-update",
        "proposal-close",
        "proposal-acknowledge",
        "issue-create",
        "issue-comment",
        "issue-update",
        "issue-close",
        "label-ensure",
        "branch-delete",
        "proposal-practice-label",
        "proposal-risk-label",
    }
)


# The install's write mode: `writeMode` from the tier CR of #3659, as one
# install-level setting the broker alone enforces until tiers take it over
# (same field name and values, so that needs no migration). `propose`, the
# default, is today's behaviour. `none` is explain-only: the broker refuses
# PROPOSE_VERBS, every verb that moves a branch or writes to a proposal. Issues
# and labels stay open to it, because an issue is how an audit reports.
# Read on every request through write_mode(), which takes the most restrictive
# of the broker's env (applies once the operator has rolled the broker) and the
# Slack autonomy dial (applies at once; see dial_level below).
WRITE_MODE_ENV = "KUBEAGENTS_WRITE_MODE"
WRITE_MODE_PROPOSE = "propose"
WRITE_MODE_NONE = "none"
WRITE_MODES = (WRITE_MODE_NONE, WRITE_MODE_PROPOSE)
PROPOSE_VERBS = frozenset(
    {
        "publish",
        "branch-delete",
        "proposal-create",
        "proposal-comment",
        "proposal-update",
        "proposal-close",
        "proposal-acknowledge",
        # Writes a proposal's labels, which a pipeline may merge on.
        "proposal-practice-label",
        "proposal-risk-label",
    }
)


def write_mode(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The install's write mode and the raw value it was read from.

    The most restrictive of two sources: the broker's env, and the Slack
    autonomy dial (`dial_level`), whose Explain is `none`. Unset or empty env
    is `propose`. A value that is neither mode is `none`: a setting someone
    wrote to restrict the agent must not lift the restriction because it was
    misspelt. When the dial is what restricts, the raw value is
    :data:`WRITE_MODE_DIAL_RAW`, so `write_mode_detail` names the dial rather
    than the env.
    """
    raw = (os.environ if environ is None else environ).get(WRITE_MODE_ENV, "")
    value = raw.strip().lower()
    if not value:
        mode = WRITE_MODE_PROPOSE
    else:
        mode = value if value in WRITE_MODES else WRITE_MODE_NONE
    if mode == WRITE_MODE_PROPOSE and dial_level(environ) == DIAL_EXPLAIN:
        return WRITE_MODE_NONE, WRITE_MODE_DIAL_RAW
    return mode, raw


# The Slack autonomy dial's level, the runtime source write_mode() reads beside
# the env, set through set_dial_level(), so a new level applies with no pod
# restart. The credential proxy's dial route calls it when the Slack adapter
# reports a level. Only while `KUBEAGENTS_DIAL` is `on` (the broker
# gets spec.deployment.env); off, the dial is not a source at all. On, a broker
# with no level set since it started reads the level it last stored on its
# state emptyDir (kept across a container restart, not a new Pod), and with none
# stored, Explain: it fails closed. The dial only ever restricts.
DIAL_ENV = "KUBEAGENTS_DIAL"
# On the broker's state emptyDir: it outlives a container restart, not the Pod.
DIAL_STATE_FILE = "/var/lib/credential-proxy/dial-level"
# write_mode()'s raw value when the dial, not the env, is what restricts. It
# starts with a NUL, which no environment value can hold, so an env set to the
# same visible text is still read (and explained) as a misspelt env.
WRITE_MODE_DIAL_RAW = "\x00dial:explain"
DIAL_EXPLAIN = "explain"
DIAL_PROPOSE = "propose"
DIAL_AUTOMERGE = "automerge"
DIAL_LEVELS = (DIAL_EXPLAIN, DIAL_PROPOSE, DIAL_AUTOMERGE)
_dial_lock = threading.Lock()
_dial_level: str | None = None
_dial_reported = False
# The label the customer's pipeline merges on (automation_rules.AUTOMERGE_LABEL;
# a test holds the two equal). Below Auto-merge no write verb may add it.
DIAL_GATED_LABELS = frozenset({"kube-agents:auto-merge"})
DIAL_ADDING_LABEL_FIELDS = ("labels", "labelsAdd")
DIAL_BELOW_AUTOMERGE_REASON = "the autonomy dial is below Auto-merge"

# The install's draft mode for proposals. On, the broker opens every proposal
# as a draft whatever the caller sent, and holds back the auto-merge label: a
# person marks the proposal ready on the forge. Unset, empty or `off` is off.
# Any other value is on: a setting someone wrote to hold proposals back must
# not lift the hold because it was misspelt. Read from the broker's env on
# every request (the broker gets spec.deployment.env).
PROPOSAL_DRAFT_ENV = "KUBEAGENTS_PROPOSAL_DRAFT"
PROPOSAL_DRAFT_OFF = "off"
DRAFT_MODE_AUTOMERGE_REASON = f"{PROPOSAL_DRAFT_ENV} is on, so a proposal opens as a draft and none is labelled to merge on its own"
DRAFT_MODE_AUTOMERGE_CODE = "DRAFT_MODE_AUTOMERGE_OFF"
DRAFT_MODE_LABEL_REFUSAL = (
    f"{PROPOSAL_DRAFT_ENV} is on, so every proposal opens as a draft for a person to mark ready, and no pull "
    "request or issue may carry the auto-merge label. Leave the label off."
)
# The verbs whose `body` reaches a proposal's description or a comment on it,
# where a forge with `draft_quick_actions` runs a line of it as a command.
# Draft mode refuses such a line, so only a person marks a proposal ready.
DRAFT_TEXT_VERBS = frozenset({"proposal-create", "proposal-update", "proposal-comment"})
DRAFT_TEXT_FIELD = "body"
DRAFT_QUICK_ACTION_CODE = "DRAFT_MODE_QUICK_ACTION"
DRAFT_QUICK_ACTION_REFUSAL = (
    f"{PROPOSAL_DRAFT_ENV} is on, so only a person marks a proposal ready or draft, on the forge. The text has a "
    "line that starts with `{command}`, which this forge runs as a command that can change that, so the "
    "broker sent nothing. Send the text again without that line; to change a title, send the new title as "
    "the proposal's title."
)
# What would let a proposal be opened on a forge that makes no draft: the last
# sentence of each refusal below.
DRAFT_MODE_WAY_FORWARD = (
    "An install admin turns draft mode off, or the forge is upgraded to a release that has drafts."
)
# The status a forge answers when it rejects a field of the create.
DRAFT_REFUSED_STATUS = 422
DRAFT_MODE_REFUSED_NOTE = (
    f"{PROPOSAL_DRAFT_ENV} is on, so the broker asked the forge for a draft. If the forge's answer says this "
    "repository cannot have drafts, no proposal can be opened here while draft mode is on: report that and "
    f"stop. {DRAFT_MODE_WAY_FORWARD}"
)
DRAFT_NOT_MADE_CODE = "DRAFT_NOT_MADE"
DRAFT_NOT_MADE_LEAD = f"{PROPOSAL_DRAFT_ENV} is on and the forge opened the proposal ready for review, not as a draft."
DRAFT_NOT_MADE_OPEN = "Proposal {number} is open and is not a draft."
# The forge's answer carried no number to name it by.
DRAFT_NOT_MADE_OPEN_UNNUMBERED = "The proposal is open and is not a draft."
DRAFT_NOT_MADE_URL = "It is at {url}."
DRAFT_NOT_MADE_NEXT = (
    "Report that, so a person closes it or reviews it, and stop: open no other proposal on this forge. "
    f"{DRAFT_MODE_WAY_FORWARD}"
)
# A forge that says, before anything is opened, that it cannot make a draft.
DRAFT_UNSUPPORTED_CODE = "DRAFT_UNSUPPORTED"
DRAFT_UNSUPPORTED_REFUSAL = (
    f"{PROPOSAL_DRAFT_ENV} is on and this forge cannot open a draft, so the broker opened nothing. No proposal "
    "can be opened on this forge while draft mode is on. Do not retry and do not try another repository of "
    f"this forge: report this once and stop. {DRAFT_MODE_WAY_FORWARD}"
)
# How long one forge's answer to "can you make a draft" is kept. A refusal
# costs no forge call inside it, and an upgraded forge is noticed after it.
# A "cannot" learned from a proposal the forge opened ready for review is the
# exception: it is kept until that forge reads its release and says it can.
DRAFT_SUPPORT_MEMORY_SECONDS = 600
DRAFT_SUPPORT_LOG_CHARS = 400


def dial_enabled(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(DIAL_ENV, "").strip().lower() == "on"


def _dial_state_path() -> Path:
    return Path(DIAL_STATE_FILE)


def dial_level(environ: Mapping[str, str] | None = None) -> str | None:
    """The dial's level, or None while `KUBEAGENTS_DIAL` is not `on`."""
    if not dial_enabled(environ):
        return None
    with _dial_lock:
        if _dial_level is not None:
            return _dial_level
    try:
        stored = _dial_state_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        stored = ""
    return stored if stored in DIAL_LEVELS else DIAL_EXPLAIN


def set_dial_level(level: str) -> None:
    """Record the level the gateway reported; ValueError for anything but a level."""
    global _dial_level, _dial_reported
    if level not in DIAL_LEVELS:
        raise ValueError(f"level must be one of {', '.join(DIAL_LEVELS)}")
    path = _dial_state_path()
    with _dial_lock:
        _dial_level = level
        _dial_reported = True
        # Kept on the broker's own volume, so a restarted broker process keeps
        # it; best effort, because the gateway reports it again within a minute.
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(level + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            LOGGER.warning("could not store the dial level at %s: %s", path, exc)


def dial_reported() -> bool:
    """Whether the gateway has reported the dial's level to this broker process."""
    with _dial_lock:
        return _dial_reported


# Per-(repo_key, kind) post-merge track record reported by the agent pod's
# Session KV server (`POST /v1/track-record`). Kept on the broker's emptyDir so
# a container restart preserves it, and returned as None when never reported or
# unreadable so fix PRs omit the line rather than claiming zero prior merges.
TRACK_RECORD_STATE_FILE = "/var/lib/credential-proxy/track-record.json"
TRACK_RECORD_MAX_ENTRIES = 10000
_track_record_lock = threading.Lock()
_track_record: dict[tuple[str, str], tuple[int, int, int]] | None = None


def _track_record_state_path() -> Path:
    return Path(TRACK_RECORD_STATE_FILE)


def _parse_track_record_entries(counts: Any) -> dict[tuple[str, str], tuple[int, int, int]]:
    if not isinstance(counts, list) or len(counts) > TRACK_RECORD_MAX_ENTRIES:
        raise ValueError(f"counts must be a list of at most {TRACK_RECORD_MAX_ENTRIES} entries")
    parsed: dict[tuple[str, str], tuple[int, int, int]] = {}
    for item in counts:
        if not isinstance(item, dict):
            raise ValueError("each count entry must be an object")
        repo_key = item.get("repo_key")
        kind = item.get("kind")
        clean = item.get("clean")
        reverted = item.get("reverted")
        total = item.get("total")
        if (
            not isinstance(repo_key, str)
            or not repo_key.strip()
            or not isinstance(kind, str)
            or not kind.strip()
            or type(clean) is not int
            or clean < 0
            or type(reverted) is not int
            or reverted < 0
            or (total is not None and (type(total) is not int or total < 0))
        ):
            raise ValueError("each count entry requires non-empty repo_key, kind and non-negative int clean, reverted")
        resolved_total = total if total is not None else max(clean, reverted)
        parsed[(repo_key.strip().lower(), kind.strip())] = (clean, reverted, resolved_total)
    return parsed


def set_track_record(counts: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[int, int, int]]:
    """Record the per-(repo_key, kind) track record reported by the agent pod; ValueError on bad input."""
    global _track_record
    parsed = _parse_track_record_entries(counts)
    serialized = [
        {"repo_key": key, "kind": kind, "clean": clean, "reverted": reverted, "total": total}
        for (key, kind), (clean, reverted, total) in sorted(parsed.items())
    ]
    path = _track_record_state_path()
    with _track_record_lock:
        _track_record = parsed
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"counts": serialized}) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            LOGGER.warning("could not store the track record at %s: %s", path, exc)
    return parsed


_PROPOSAL_URL_MARKERS = ("/pull/", "/-/merge_requests/", "/pulls/", "/pull-requests/", "/pullrequest/")


def _proposal_repo_url(url: Any) -> str:
    """Return the repository URL prefix before the proposal marker, matching ``session_kv_server.proposal_url_parts``."""
    if not isinstance(url, str):
        return ""
    stripped = url.strip()
    if not stripped or any(ch.isspace() for ch in stripped):
        return ""
    best = -1
    for marker in _PROPOSAL_URL_MARKERS:
        at = stripped.rfind(marker)
        while at > 0:
            rest = stripped[at + len(marker):]
            end = 0
            while end < len(rest) and rest[end].isdecimal():
                end += 1
            tail = rest[end:]
            if end > 0 and (not tail or tail[0] in "/?#"):
                if at > best:
                    best = at
                break
            at = stripped.rfind(marker, 0, at)
    return stripped[:best] if best > 0 else ""


def read_track_record(repo: str, kind: str) -> tuple[int, int, int] | None:
    """``(clean, reverted, total)`` for ``kind`` in ``repo``, or None when no valid snapshot is stored."""
    key = clean_merges.repo_key(repo)
    if not key or not isinstance(kind, str) or not kind.strip():
        return None
    with _track_record_lock:
        snapshot = _track_record
    if snapshot is None:
        try:
            raw = json.loads(_track_record_state_path().read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            snapshot = _parse_track_record_entries(raw.get("counts"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None
    return snapshot.get((key, kind.strip()), (0, 0, 0))


def dial_allows_automerge(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the dial lets a fix carry the auto-merge label: off, or at Auto-merge."""
    level = dial_level(environ)
    return level is None or level == DIAL_AUTOMERGE


def proposal_draft_mode(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the install opens every proposal as a draft: any value of the env but unset, empty or `off`."""
    value = (os.environ if environ is None else environ).get(PROPOSAL_DRAFT_ENV, "").strip().lower()
    return bool(value) and value != PROPOSAL_DRAFT_OFF


def draft_quick_action(forge: Any, text: Any) -> str | None:
    """The first line of `text` that `forge` would run as a command that can mark a proposal ready or draft, or None.

    Wider than what such a forge runs, never narrower. The forge drops every
    carriage return, then takes a line that starts with `/`, the command's
    name in any case, and then a space and an argument or only whitespace to
    the end of the line; it skips lines inside a code block, a quote or an
    HTML block. This drops carriage returns the same way and also takes a line
    with spaces or tabs before the `/`, any whitespace after the name, and a
    line inside such a block: telling those blocks apart is the forge's
    Markdown parser's work, and reading one differently from the forge would
    let a command through. A name followed by anything else (`/ready-check`,
    `/draft/x`) or met mid-line is not a command to either.
    """
    names = getattr(forge, "draft_quick_actions", ())
    if not names or not isinstance(text, str):
        return None
    command = re.compile(rf"[ \t]*(/(?:{'|'.join(map(re.escape, names))}))(?=\s|$)", re.IGNORECASE)
    for line in text.replace("\r", "").split("\n"):
        found = command.match(line)
        if found:
            return found.group(1)
    return None


def refuse_draft_quick_actions(forge: Any, payload: Mapping[str, Any]) -> None:
    """Refuse text `forge` would run as a command that can mark a proposal ready or draft; draft mode calls this."""
    command = draft_quick_action(forge, payload.get(DRAFT_TEXT_FIELD))
    if command is not None:
        raise WorkspaceError(
            DRAFT_QUICK_ACTION_REFUSAL.format(command=command),
            status=403,
            code=DRAFT_QUICK_ACTION_CODE,
        )


def _automerge_status_install_hold(switch: str) -> str | None:
    """Why no proposal may keep a green auto-merge status now, whatever it changes, or None."""
    if switch != _AUTOMERGE_SWITCH_ON:
        return AUTOMERGE_SWITCH_NOT_ON_REASON.format(switch=switch)
    hold = automerge_label_hold()
    if hold is not None:
        return hold
    if automation_rules.install_max_risk_ceiling() == _INSTALL_MAX_RISK_OFF:
        return INSTALL_MAX_RISK_OFF_REASON
    return None


def automerge_label_hold(environ: Mapping[str, str] | None = None) -> str | None:
    """Why no proposal may be given the auto-merge label now, or None when one may."""
    if proposal_draft_mode(environ):
        return DRAFT_MODE_AUTOMERGE_REASON
    if not dial_allows_automerge(environ):
        return DIAL_BELOW_AUTOMERGE_REASON
    return None


def refuse_dial_gated_labels(payload: Mapping[str, Any], environ: Mapping[str, str] | None = None) -> None:
    """Refuse a write that adds the auto-merge label while the dial is below Auto-merge or draft mode is on.

    Compared folded and stripped: a forge matches label names that way, so a
    spelling that differs only in case is the same label to the pipeline. Each
    value is also split on commas, because an adapter may join the list with
    commas and its forge reads that as several labels. Removing it is always
    allowed, and a read (a list filter) never comes here.
    """
    draft_mode = proposal_draft_mode(environ)
    if not draft_mode and dial_allows_automerge(environ):
        return
    for field in DIAL_ADDING_LABEL_FIELDS:
        values = payload.get(field)
        values = [values] if isinstance(values, str) else values if isinstance(values, (list, tuple)) else []
        names = [part for v in values if isinstance(v, str) for part in v.split(",")]
        if any(name.strip().casefold() in DIAL_GATED_LABELS for name in names):
            if draft_mode:
                raise WorkspaceError(DRAFT_MODE_LABEL_REFUSAL, status=403, code=DRAFT_MODE_AUTOMERGE_CODE)
            raise WorkspaceError(
                "the autonomy dial is not at Auto-merge proven fixes, so no pull request or issue may carry "
                "the auto-merge label. Leave the label off; an install admin raises the dial on the Slack "
                "app's Home tab.",
                status=403,
                code="DIAL_AUTOMERGE_OFF",
            )


def write_mode_detail(raw: str) -> str:
    """Why `raw` reads as `none` when it is neither mode or the dial restricts, or "" when it is one (or unset)."""
    if raw == WRITE_MODE_DIAL_RAW:
        return (
            f"{DIAL_ENV} is on and the autonomy dial is at Explain, which the broker treats as none; "
            "with no level set since this broker Pod started it reads Explain"
        )
    value = raw.strip().lower()
    if not value or value in WRITE_MODES:
        return ""
    return (
        f"{WRITE_MODE_ENV} is set to a value that is neither "
        f"{' nor '.join(WRITE_MODES)}, so the broker treats it as none"
    )


# The verbs the HTTP layer answers for a repository this install does not
# manage. `capabilities` reports what a forge serves and spends no credential.
# Every other verb, read or write, is refused at the route first: reads used to
# be refused only because the one shipped credential asked the managed list
# while refreshing, and a credential that does not refresh -- a static token
# scoped to a whole group -- would have been spent on any repository in it.
# Reading a repository this install does not manage goes through the one
# verb in ROLE_SELECTED_VERBS below; for every other verb the managed list is
# a visibility control as well as a write one, by design rather than by
# accident of one forge.
UNGATED_VERBS = frozenset({"capabilities"})

# The batch listing names several repositories, in this field in place of
# `repository`. The HTTP layer holds every one of them to the check a
# single-repository read passes, before the verb is entered.
BATCH_REPOSITORIES_FIELD = "repositories"


def batch_repositories(payload: Mapping[str, Any]) -> list[str]:
    """The repositories a batch listing names, or a refusal when it names none."""
    named = payload.get(BATCH_REPOSITORIES_FIELD)
    if not isinstance(named, list) or not named or not all(isinstance(name, str) and name.strip() for name in named):
        raise WorkspaceError(f"{BATCH_REPOSITORIES_FIELD} must be a non-empty list of repository names")
    return list(named)

# The verbs that serve a repository of any role and choose the credential by
# that role themselves. The HTTP layer still resolves the repository, so the
# host allowlist holds, but does not ask the managed list. `snapshot` presents
# the managed credential for a managed repository, the forge's read-only one
# for a context repository, and none for any other (`VcsBroker._snapshot_git`).
# With the roles that the HTTP layer admits the caller for (`held_to`), the
# verb refuses each other role.
# Never a write: a write is what the managed list exists for.
ROLE_SELECTED_VERBS = frozenset({"snapshot"})

# Every verb `route_table` serves, as a constant: the closed vocabulary the
# broker's version-control counter labels a request under, so a caller's path
# never names a series. `test_the_verb_vocabulary_is_the_route_table` holds the
# two in step.
VCS_VERBS = frozenset(
    {
        "capabilities",
        "clone",
        "snapshot",
        "publish",
        "proposal-create",
        "proposal-list",
        PROPOSAL_LISTING_VERB,
        "proposal-view",
        "proposal-comment",
        "issue-create",
        "issue-list",
        "issue-view",
        "issue-comment",
        "proposal-update",
        "proposal-close",
        "proposal-commits",
        "proposal-reviews",
        "proposal-closer",
        "proposal-acknowledge",
        "proposal-claim",
        "issue-update",
        "issue-close",
        "label-ensure",
        "identity",
        "branch-view",
        "branch-delete",
        "branch-protection",
        "revision-contains",
        "proposal-practice-label",
        "proposal-classify-risk",
        "proposal-risk-label",
        BATCH_VERB,
    }
)


def route_table(broker: VcsBroker) -> dict[str, Callable[[dict], dict]]:
    """The verbs `POST /v1/vcs/<verb>` dispatches to.

    Hyphens in the URL, underscores in the method names. The dispatcher
    normalises the two, so `proposal-create` and `proposal_create` reach the
    same route and no caller fails on punctuation.
    """
    return {
        "capabilities": broker.capabilities,
        "clone": broker.clone,
        "snapshot": broker.snapshot,
        "publish": broker.publish,
        "proposal-create": broker.proposal_create,
        "proposal-list": broker.proposal_list,
        PROPOSAL_LISTING_VERB: broker.proposal_listing,
        "proposal-view": broker.proposal_view,
        "proposal-comment": broker.proposal_comment,
        "issue-create": broker.issue_create,
        "issue-list": broker.issue_list,
        "issue-view": broker.issue_view,
        "issue-comment": broker.issue_comment,
        "proposal-update": broker.proposal_update,
        "proposal-close": broker.proposal_close,
        "proposal-commits": broker.proposal_commits,
        "proposal-reviews": broker.proposal_reviews,
        "proposal-closer": broker.proposal_closer,
        "proposal-acknowledge": broker.proposal_acknowledge,
        "proposal-claim": broker.proposal_claim,
        "issue-update": broker.issue_update,
        "issue-close": broker.issue_close,
        "label-ensure": broker.label_ensure,
        "identity": broker.identity,
        "branch-view": broker.branch_view,
        "branch-delete": broker.branch_delete,
        "branch-protection": broker.branch_protection,
        "revision-contains": broker.revision_contains,
        "proposal-practice-label": broker.proposal_practice_label,
        "proposal-classify-risk": broker.proposal_classify_risk,
        "proposal-risk-label": broker.proposal_risk_label,
        BATCH_VERB: broker.batch_list,
    }


__all__ = [
    "Binding",
    "VcsBroker",
    "VCS_VERBS",
    "AGENT_BRANCH_PREFIX",
    "ProposalNotOurs",
    "ProposalOpenedNotDraft",
    "ProfileLabelsRefused",
    "ScheduleBranchRefused",
    "ProposalStateRefused",
    "ROLE_CONTEXT",
    "ROLE_MANAGED",
    "ROLE_SELECTED_VERBS",
    "ROLE_UNREGISTERED",
    "UNGATED_VERBS",
    "BATCH_REPOSITORIES_FIELD",
    "batch_repositories",
    "PROPOSE_VERBS",
    "PROPOSAL_DRAFT_ENV",
    "PROPOSAL_LISTING_VERB",
    "WRITE_MODE_ENV",
    "WRITE_MODE_NONE",
    "WRITE_MODE_PROPOSE",
    "WRITE_MODES",
    "WRITE_VERBS",
    "DIAL_AUTOMERGE",
    "DIAL_ENV",
    "DIAL_EXPLAIN",
    "DIAL_LEVELS",
    "DIAL_PROPOSE",
    "WRITE_MODE_DIAL_RAW",
    "dial_enabled",
    "dial_level",
    "dial_reported",
    "set_dial_level",
    "TRACK_RECORD_STATE_FILE",
    "set_track_record",
    "read_track_record",
    "automerge_label_hold",
    "dial_allows_automerge",
    "proposal_draft_mode",
    "refuse_dial_gated_labels",
    "refuse_draft_quick_actions",
    "write_mode",
    "write_mode_detail",
    "max_bundle_bytes",
    "route_table",
]
