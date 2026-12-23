"""The dream diary's text and the report checks behind it (#9951).

Shared by the Hermes sweep (github_scan_gate.sweep_memory_dream) and its
helpers row (memory_dream_row.py), so the diary a row prints is the one the
sweep would have posted for the same report (test_memory_dream_row pins that
both use this module).
"""

from __future__ import annotations

import hashlib
import json
import re

DREAM_DIARY_MAX_ITEMS_PER_SECTION = 5
DREAM_HEADLINE_MAX_CHARS = 150
DREAM_TOKEN_MAX_CHARS = 120
_DREAM_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_dream_token(value: object) -> str:
    """Remove control characters, newlines, and markdown emphasis from a dream token."""
    cleaned = _DREAM_CONTROL_CHARS_RE.sub(" ", str(value or ""))
    cleaned = " ".join(cleaned.replace("`", "").replace("*", "").split())
    return cleaned[:DREAM_TOKEN_MAX_CHARS]


def _format_dream_items(items: list[str], cap: int = DREAM_DIARY_MAX_ITEMS_PER_SECTION) -> str:
    """Format up to `cap` sanitized items with an overflow count."""
    shown = items[:cap]
    extra = len(items) - len(shown)
    text = ", ".join(shown)
    if extra > 0:
        text += f" (+{extra} more)"
    return text


def _dream_report_has_findings(report: dict) -> bool:
    """Return True when a DreamReport contains actionable findings."""
    if not bool(report.get("silent", True)):
        return True
    for key in (
        "demoted_drifted",
        "obsolete",
        "supersession_issues",
        "conflicts",
        "graduated_decisions",
    ):
        val = report.get(key)
        if isinstance(val, list) and len(val) > 0:
            return True
    return False


def _dream_report_hash(repo: str, report: dict) -> str:
    """Compute a deterministic SHA-256 digest over actionable dream findings."""
    demoted = sorted(
        str(x).strip() for x in (report.get("demoted_drifted") or []) if str(x).strip()
    )
    obsolete_ids = sorted(
        str(item.get("id") or "").strip() if isinstance(item, dict) else str(item).strip()
        for item in (report.get("obsolete") or [])
    )
    supersession_pairs = sorted(
        f"{str(item.get('id') or '').strip()}->{str(item.get('superseded_by') or '').strip()}"
        if isinstance(item, dict)
        else str(item).strip()
        for item in (report.get("supersession_issues") or [])
    )
    conflict_keys = sorted(
        (
            f"{str(item.get('file') or '').strip()}:{str(item.get('path') or '').strip()}:"
            f"{','.join(sorted(str(r).strip() for r in (item.get('record_ids') or [])))}"
        )
        if isinstance(item, dict)
        else str(item).strip()
        for item in (report.get("conflicts") or [])
    )
    graduated = sorted(
        str(x).strip() for x in (report.get("graduated_decisions") or []) if str(x).strip()
    )
    payload = {
        "repo": str(repo or "").strip(),
        "demoted_drifted": demoted,
        "obsolete_ids": obsolete_ids,
        "supersession_pairs": supersession_pairs,
        "conflict_keys": conflict_keys,
        "graduated_decisions": graduated,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _join_dream_summary(parts: list[str]) -> str:
    """Join finding counts into a plain English phrase."""
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return f"{', '.join(parts[:-1])}, and {parts[-1]}"


def _build_dream_headline(safe_repo: str, category_counts: list[tuple[int, str, str]]) -> str:
    """Build one bold summary line within `DREAM_HEADLINE_MAX_CHARS`."""
    parts = [
        f"{count} {singular if count == 1 else plural}"
        for count, singular, plural in category_counts
        if count > 0
    ]
    if parts:
        candidate = f"**Nightly memory review for {safe_repo} found {_join_dream_summary(parts)}.**"
        if len(candidate) <= DREAM_HEADLINE_MAX_CHARS:
            return candidate
        total = sum(count for count, _, _ in category_counts)
        noun = "finding" if total == 1 else "findings"
        suffix = f" found {total} {noun}.**"
    else:
        suffix = " reported repository updates.**"

    prefix = "**Nightly memory review for "
    candidate = f"{prefix}{safe_repo}{suffix}"
    if len(candidate) <= DREAM_HEADLINE_MAX_CHARS:
        return candidate
    max_repo_chars = max(1, DREAM_HEADLINE_MAX_CHARS - len(prefix) - len(suffix) - 3)
    return f"{prefix}{safe_repo[:max_repo_chars]}...{suffix}"


def _format_dream_diary(repo: str, report: dict) -> str:
    """Format a plain-English dream diary message that follows chat UX rules."""
    safe_repo = _sanitize_dream_token(repo) or "repository"

    demoted = [
        tok
        for tok in (_sanitize_dream_token(x) for x in (report.get("demoted_drifted") or []))
        if tok
    ]

    obsolete: list[str] = []
    for item in report.get("obsolete") or []:
        raw_id = item.get("id") if isinstance(item, dict) else item
        tok = _sanitize_dream_token(raw_id)
        if tok:
            obsolete.append(tok)

    supersessions: list[str] = []
    for item in report.get("supersession_issues") or []:
        if isinstance(item, dict):
            rec_id = _sanitize_dream_token(item.get("id"))
            sup_by = _sanitize_dream_token(item.get("superseded_by"))
            if rec_id and sup_by:
                supersessions.append(f"{rec_id} (missing reverse link with {sup_by})")
            elif rec_id:
                supersessions.append(rec_id)
        else:
            tok = _sanitize_dream_token(item)
            if tok:
                supersessions.append(tok)

    conflicts: list[str] = []
    for item in report.get("conflicts") or []:
        if isinstance(item, dict):
            rec_ids = [
                tok
                for tok in (_sanitize_dream_token(r) for r in (item.get("record_ids") or []))
                if tok
            ]
            if len(rec_ids) >= 2:
                conflicts.append(" vs ".join(rec_ids))
            elif len(rec_ids) == 1:
                conflicts.append(rec_ids[0])
            else:
                conflicts.append("overlapping rules")
        else:
            tok = _sanitize_dream_token(item)
            if tok:
                conflicts.append(tok)

    graduated = [
        tok
        for tok in (_sanitize_dream_token(x) for x in (report.get("graduated_decisions") or []))
        if tok
    ]

    headline = _build_dream_headline(
        safe_repo,
        [
            (len(demoted), "drifted rule", "drifted rules"),
            (len(obsolete), "obsolete rule", "obsolete rules"),
            (len(supersessions), "broken replacement link", "broken replacement links"),
            (len(conflicts), "conflict", "conflicts"),
            (len(graduated), "fleet proposal", "fleet proposals"),
        ],
    )
    lines = [headline]

    if demoted:
        lines.append(
            f"- **Drifted rules (switched to advisory):** {_format_dream_items(demoted)}"
        )
    if obsolete:
        lines.append(
            f"- **Obsolete rules (targets removed):** {_format_dream_items(obsolete)}"
        )
    if supersessions:
        lines.append(
            f"- **Broken replacement links:** {_format_dream_items(supersessions)}"
        )
    if conflicts:
        lines.append(
            f"- **Conflicting active rules:** {_format_dream_items(conflicts)}"
        )
    if graduated:
        lines.append(
            f"- **Proposed fleet-wide rules:** {_format_dream_items(graduated)}"
        )

    lines.append(f"Review these records in {safe_repo} before the next scheduled check.")
    return "\n".join(lines)
