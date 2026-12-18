#!/usr/bin/env python3
"""Build gate for the content-filter retry patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_content_filter_retry.py``. The applier proves its two anchors matched
once each; this proves what the inserted lines rely on, read from the patched
tree with ``ast``:

- both patched files parse and carry the marker, and the rule module is in
  ``hermes_cli``;
- the inserted ``if`` in ``handle_content_policy_refusal`` and the one in
  ``check_api_response`` read no name that nothing binds before them, so a
  Hermes bump that renames ``_refusal_result``, ``_retry`` or ``_rv`` fails
  here and not as a ``NameError`` in a running turn;
- ``_run_api_retry_loop`` still ends the loop on the response check's
  ``"return"`` and ``"break"`` only, so a ``"continue"`` verdict sends the
  call again;
- ``TurnRetryState`` still takes a new attribute (no ``__slots__``), which is
  where the one-shot mark sits.

Usage::

    cd /opt/hermes && python3 verify_content_filter_retry.py
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import patchlib

NAME = "verify_content_filter_retry"
HERMES = Path(os.environ.get("HERMES_ROOT", "/opt/hermes"))
FAILURES: list[str] = []
MARKER = "kube-agents patch: content_filter_retry"
TRUNCATION_FILE = "agent/turn_truncation.py"
RESPONSE_CHECK_FILE = "agent/turn_response_check.py"
LOOP_FILE = "agent/conversation_loop.py"
RETRY_STATE_FILE = "agent/turn_retry_state.py"
RULE_FILE = "hermes_cli/content_filter_retry.py"
REFUSAL_FUNCTION = "handle_content_policy_refusal"
CHECK_FUNCTION = "check_api_response"
LOOP_FUNCTION = "_run_api_retry_loop"
RETRY_STATE_CLASS = "TurnRetryState"
RULE_ALIAS = "_kube_content_filter_retry_due"
RETRY_ACTION = "retry"
# The response check's verdict in the loop, and the actions that end the loop.
CHECK_VERDICT = "_rc"
# The refusal handler's verdict in the response check.
REFUSAL_VERDICT = "_rv"
VERDICT_ATTRIBUTE = "action"
LOOP_ENDING_ACTIONS = frozenset({"return", "break"})
SLOTS = "__slots__"
# The dataclass decorator's keyword that gives a class slots.
SLOTS_KEYWORD = "slots"


def fail(msg: str) -> None:
    FAILURES.append(msg)


def _parse(relative: str) -> ast.Module | None:
    path = HERMES / relative
    try:
        return ast.parse(path.read_text(), filename=str(path))
    except (OSError, SyntaxError) as exc:
        fail(f"{relative} does not read or parse: {exc}")
        return None


def _function(tree: ast.Module, relative: str, name: str) -> ast.FunctionDef | None:
    found = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name]
    if len(found) != 1:
        fail(f"expected one {name} in {relative}, found {len(found)}")
        return None
    return found[0]


def _compares_action(test: ast.AST, variable: str) -> str | None:
    """The string ``<variable>.action`` is compared with by ``==``, else None."""
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
        return None
    left, right = test.left, test.comparators[0]
    if not (
        isinstance(left, ast.Attribute)
        and left.attr == VERDICT_ATTRIBUTE
        and isinstance(left.value, ast.Name)
        and left.value.id == variable
        and isinstance(right, ast.Constant)
        and isinstance(right.value, str)
    ):
        return None
    return right.value


def check_markers() -> None:
    for relative in (TRUNCATION_FILE, RESPONSE_CHECK_FILE):
        try:
            source = (HERMES / relative).read_text()
        except OSError as exc:
            fail(f"{relative} does not read: {exc}")
            continue
        if MARKER not in source:
            fail(f"{relative} carries no {MARKER!r}; the patch did not run")
    if not (HERMES / RULE_FILE).is_file():
        fail(f"{RULE_FILE} is missing; the patched handler would fail on import")


def check_refusal_insert() -> None:
    tree = _parse(TRUNCATION_FILE)
    if tree is None:
        return
    function = _function(tree, TRUNCATION_FILE, REFUSAL_FUNCTION)
    if function is None:
        return
    inserted = [
        n for n in ast.walk(function)
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Call)
        and isinstance(n.test.func, ast.Name)
        and n.test.func.id == RULE_ALIAS
    ]
    if len(inserted) != 1:
        fail(f"expected one {RULE_ALIAS} branch in {REFUSAL_FUNCTION}, found {len(inserted)}")
        return
    names = patchlib.unbound(tree, inserted[0])
    if names:
        fail(f"the retry branch in {REFUSAL_FUNCTION} reads unbound {names}")


def check_verdict_insert() -> None:
    tree = _parse(RESPONSE_CHECK_FILE)
    if tree is None:
        return
    function = _function(tree, RESPONSE_CHECK_FILE, CHECK_FUNCTION)
    if function is None:
        return
    inserted = [
        n for n in ast.walk(function)
        if isinstance(n, ast.If) and _compares_action(n.test, REFUSAL_VERDICT) == RETRY_ACTION
    ]
    if len(inserted) != 1:
        fail(f"expected one {RETRY_ACTION!r} branch in {CHECK_FUNCTION}, found {len(inserted)}")
        return
    names = patchlib.unbound(tree, inserted[0])
    if names:
        fail(f"the retry branch in {CHECK_FUNCTION} reads unbound {names}")


def check_loop_sends_again() -> None:
    tree = _parse(LOOP_FILE)
    if tree is None:
        return
    function = _function(tree, LOOP_FILE, LOOP_FUNCTION)
    if function is None:
        return
    if not any(isinstance(n, ast.While) for n in function.body):
        fail(f"{LOOP_FUNCTION} is no longer a while loop; re-derive how a retry sends the call again")
    actions = {
        action for n in ast.walk(function)
        if isinstance(n, ast.If) and (action := _compares_action(n.test, CHECK_VERDICT)) is not None
    }
    if actions != LOOP_ENDING_ACTIONS:
        fail(
            f"{LOOP_FUNCTION} acts on the response check's {sorted(actions)}, "
            f"{sorted(LOOP_ENDING_ACTIONS)} expected; re-derive what a 'continue' verdict does"
        )


def check_retry_state_takes_the_mark() -> None:
    tree = _parse(RETRY_STATE_FILE)
    if tree is None:
        return
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == RETRY_STATE_CLASS]
    if len(classes) != 1:
        fail(f"expected one {RETRY_STATE_CLASS} in {RETRY_STATE_FILE}, found {len(classes)}")
        return
    cls = classes[0]
    slotted = any(SLOTS in patchlib._stored(stmt) for stmt in cls.body) or any(
        isinstance(dec, ast.Call) and any(k.arg == SLOTS_KEYWORD for k in dec.keywords) for dec in cls.decorator_list
    )
    if slotted:
        fail(f"{RETRY_STATE_CLASS} has slots; the one-shot mark needs a field of its own")


def main() -> int:
    check_markers()
    check_refusal_insert()
    check_verdict_insert()
    check_loop_sends_again()
    check_retry_state_takes_the_mark()
    if FAILURES:
        for f in FAILURES:
            print(f"{NAME}: {f}", file=sys.stderr)
        return 1
    print(f"{NAME}: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
