"""Refuse a card that hands its worker the creator's own saved tool result.

Installed into the image at ``/opt/hermes/tools/kanban_spillover_guard.py``
and wired in by ``deploy/docker/patches/apply_kanban_spillover_guard.py`` at
one place: ``kanban_create`` in ``tools/kanban_tools.py`` consults
:func:`refuse_spillover_reference` once it has parsed its arguments, before
it opens the board.

Why
---
When a tool result is larger than its budget (100,000 characters by
default), upstream Hermes saves it under ``$HERMES_HOME/cache/spillover/``
and hands the model a ``<persisted-output>`` block in its place: a preview,
"Full output saved to: <path>", and a note to page through the file with
``read_file`` (``tools/tool_result_storage.py``). That file is local to the
process that ran the tool: ``/opt/data/cache/spillover`` in the gateway pod
for the front door, ``/opt/data/profiles/<profile>/cache/spillover`` for a
worker. No other worker's sandbox has it.

On a dev install running the ``gitops-drift`` triage case (issue #9314,
2026-12-11), the front door's two ``kanban_list(limit=200)`` calls both
spilled. Instead of reading the files, it filed a platform card whose body
began "Read the JSON file at `/opt/data/cache/spillover/call_...txt`". The
worker's ``read_file`` came back "File not found", ``ls`` found no such
directory, and the card blocked asking the person for the task ID. The
front door relayed that question, so the person got no answer to a question
the front door had the data for.

What this changes
-----------------
``kanban_create`` returns :func:`refusal_text` instead of creating a card
whose title or body names the spillover directory or carries a
``<persisted-output>`` block, whoever the caller is. A worker's saved result
is no more visible to the next worker than the front door's is. The
refusal says the file is the caller's own and tells it to put what the
worker needs into the card instead. It doesn't assume the caller can read the
file: the front door has no file tools (``agent.disabled_toolsets`` in
``agents/chat/config.yaml`` strips ``file`` and ``code_execution``), so the
refusal offers re-running the call narrower so its result comes back whole.
It doesn't suggest handing the lookup to the worker: a platform worker has no
``kanban_list`` and can't read the board from its sandbox, and on a live
probe a worker sent to list the board itself blocked every time. The
directory and the tag are read from upstream's own constants
(``SPILLOVER_SUBDIR``, ``PERSISTED_OUTPUT_TAG``), so the guard follows
upstream if either moves; the literals below are the fallback for a tree
without that module, and the verifier fails the build if they ever differ.

It also refuses a path under upstream's sandbox fallback directory
(``STORAGE_DIR``, ``/tmp/hermes-results``, or ``hermes-results`` under the
sandbox's temp dir), where a result lands when the host-side write fails.

What it doesn't stop:

- A card that copies a saved result's content into its body. That works,
  since the worker then has the content.
- A card that describes the file without its path. Neither leaves a worker
  looking for a file it can't see.
- The other kanban tools that carry text to a worker: ``kanban_comment``,
  ``kanban_create``'s ``completion_contract``, ``kanban_complete``'s summary
  and result, and ``kanban_block``'s reason. Only the card's title and body
  were seen carrying the path.
- A card that is about the cache itself (one naming the spillover directory
  to clean it up). It is refused too; it can describe the directory without
  the path.
"""

from __future__ import annotations

from typing import Any, Optional

# Upstream's values at the pinned tag (tools/tool_result_storage.py), used
# only if that module can't be imported: the host-side spillover directory,
# the sandbox fallback directory a result lands in when the host write fails
# (STORAGE_DIR, or `<env temp dir>/hermes-results`), and the notice's tag.
FALLBACK_SPILLOVER_SUBDIR = "cache/spillover"
FALLBACK_STORAGE_DIR = "/tmp/hermes-results"
FALLBACK_PERSISTED_OUTPUT_TAG = "<persisted-output>"


def markers() -> tuple[tuple[str, ...], str]:
    """The path fragments that name a saved result, and the persisted-output tag.

    Both directories are matched without a trailing slash, so "ls
    /opt/data/cache/spillover" and "ls /tmp/hermes-results" count. The fallback
    is matched by its last component with a leading slash, which upstream keeps
    whatever the sandbox's temp dir is.
    """
    try:
        from tools.tool_result_storage import PERSISTED_OUTPUT_TAG, SPILLOVER_SUBDIR, STORAGE_DIR
    except Exception:
        SPILLOVER_SUBDIR, STORAGE_DIR, PERSISTED_OUTPUT_TAG = (
            FALLBACK_SPILLOVER_SUBDIR, FALLBACK_STORAGE_DIR, FALLBACK_PERSISTED_OUTPUT_TAG)
    fallback = "/" + STORAGE_DIR.rstrip("/").rsplit("/", 1)[-1]
    return (SPILLOVER_SUBDIR.rstrip("/"), fallback), PERSISTED_OUTPUT_TAG


def refusal_text(field: str, tag_only: bool = False) -> str:
    """What kanban_create returns. ``tag_only``: the field carries the notice's tag but no path."""
    (subdir, _fallback), tag = markers()
    if tag_only:
        return (
            f"kanban_create refused: the card's {field} carries a `{tag}` block, the notice "
            f"Hermes puts in place of a tool result too large to return. The worker can't "
            f"open the file it names. Take the block out and write the facts the worker "
            f"needs into the body."
        )
    return (
        f"kanban_create refused: the card's {field} points at a saved tool result "
        f"(`{subdir}/...`). That file was written by your own tool call and exists only "
        f"where you are running: the worker's sandbox doesn't have it, so the worker "
        f"can't read it and would block asking for it. Put the facts the worker needs "
        f"into the card's body instead: read them from the file if you have read_file, "
        f"or re-run the call narrower (a smaller limit or a filter) so its result comes "
        f"back whole, and copy what the worker needs. Don't ask the worker to fetch it "
        f"again: it may not have the tool that made the result."
    )


def refuse_spillover_reference(title: Any, body: Any) -> Optional[str]:
    """The refusal for a card whose title or body names a saved tool result, else None."""
    paths, tag = markers()
    for field, text in (("title", title), ("body", body)):
        if not isinstance(text, str):
            continue
        if any(path in text for path in paths):
            return refusal_text(field)
        if tag in text:
            return refusal_text(field, tag_only=True)
    return None
