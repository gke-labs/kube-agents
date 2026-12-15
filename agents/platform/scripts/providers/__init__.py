#!/usr/bin/env python3
"""The forge abstraction: everything a forge is written against, and the forges.

This module is the whole of the package's public surface. Nothing outside
`providers/` imports `providers.something` -- a rule the import-boundary test
enforces -- so what is re-exported here is exactly what the broker and its
tests are allowed to see, and the submodules stay free to be reorganised
without a search-and-replace across the repository.

The split inside is by who owns the decision. These shared modules hold
everything a forge needs to be written against; a forge package holds
everything only that forge knows. The broker holds what is true regardless of
forge and names no forge at all.
"""

from .base import (
    BATCH_HEAD_REVISION,
    BATCH_ISSUE_SHAPES,
    BATCH_ISSUES_LABELLED,
    BATCH_ISSUES_UPDATED,
    BATCH_PROPOSALS_OPEN,
    BATCH_ROWS_DEFAULT,
    BATCH_ROWS_KEY,
    BATCH_ROWS_MAX,
    BATCH_ROW_FIELDS,
    BATCH_SHAPES,
    BATCH_VERB,
    batch_answer,
    batch_query,
    TALLY_TOTAL,
    tally_with_open,
    BROKER_VERBS,
    COLLABORATION_VERBS,
    ISSUE_VERBS,
    LABEL_FIELDS,
    LIBRARY_VERBS,
    Forge,
    ForgeUnsupported,
    IdentityUnknown,
    LabelsUnsupported,
    QuotaReading,
    StubForge,
    WorkspaceError,
    listing,
)
from .credentials import (
    BrokeredCredential,
    Credential,
    MintedReadCredential,
    MintedWriteCredential,
    NoCredential,
    StaticFileCredential,
)
from .errors import (
    GUIDANCE,
    Guidance,
    classify_tls,
    forge_error,
    tls_refusal,
    tls_untrusted,
)
from .registry import AVAILABLE, Registry, build_forges, load_forge_entries
from .transport import CliTransport, HttpTransport, Transport
from .validate import (
    BRANCH_RE,
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    SHA_RE,
    pinned_base,
    repo_segments,
    short_branch,
    validate_branch,
    validate_labels,
    validate_limit,
    validate_number,
    validate_revision,
    validate_state,
    validate_text,
)

__all__ = [
    "AVAILABLE",
    "BATCH_HEAD_REVISION",
    "BATCH_ISSUE_SHAPES",
    "BATCH_ISSUES_LABELLED",
    "BATCH_ISSUES_UPDATED",
    "BATCH_PROPOSALS_OPEN",
    "BATCH_ROWS_DEFAULT",
    "BATCH_ROWS_KEY",
    "BATCH_ROWS_MAX",
    "BATCH_ROW_FIELDS",
    "BATCH_SHAPES",
    "BATCH_VERB",
    "batch_answer",
    "batch_query",
    "BRANCH_RE",
    "BROKER_VERBS",
    "COLLABORATION_VERBS",
    "LIBRARY_VERBS",
    "BrokeredCredential",
    "CliTransport",
    "HttpTransport",
    "Credential",
    "DEFAULT_PAGE_SIZE",
    "Forge",
    "ForgeUnsupported",
    "GUIDANCE",
    "ISSUE_VERBS",
    "IdentityUnknown",
    "LABEL_FIELDS",
    "LabelsUnsupported",
    "QuotaReading",
    "Guidance",
    "MAX_PAGE_SIZE",
    "TALLY_TOTAL",
    "tally_with_open",
    "MintedReadCredential",
    "MintedWriteCredential",
    "NoCredential",
    "StaticFileCredential",
    "Registry",
    "SHA_RE",
    "StubForge",
    "Transport",
    "WorkspaceError",
    "build_forges",
    "classify_tls",
    "forge_error",
    "load_forge_entries",
    "tls_refusal",
    "tls_untrusted",
    "listing",
    "pinned_base",
    "repo_segments",
    "short_branch",
    "validate_branch",
    "validate_labels",
    "validate_limit",
    "validate_number",
    "validate_revision",
    "validate_state",
    "validate_text",
]
