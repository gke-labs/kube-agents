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
  call again. Every read of the check's verdict there must be ``.result`` or
  the whole test of an ``if`` with no ``else`` that compares ``.action``
  with one of those two by ``==``; any other shape fails, to be read;
- a ``TurnRetryState()`` made the way the loop makes it still takes the
  one-shot mark: the class is loaded from the patched tree and the mark set
  on an instance, so slots, a frozen dataclass or a ``__setattr__`` all fail.

Usage::

    cd /opt/hermes && python3 verify_content_filter_retry.py
"""

from __future__ import annotations

import ast
import importlib.util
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
VERDICT_RESULT = "result"
MARK_ATTRIBUTE_CONSTANT = "RETRIED_ATTRIBUTE"
# Names the two files are loaded under; never imported by anything else.
RETRY_STATE_MODULE = "_kube_verify_turn_retry_state"
RULE_MODULE = "_kube_verify_content_filter_retry"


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


def _is_verdict(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == CHECK_VERDICT and isinstance(node.ctx, ast.Load)


def check_loop_sends_again() -> None:
    tree = _parse(LOOP_FILE)
    if tree is None:
        return
    function = _function(tree, LOOP_FILE, LOOP_FUNCTION)
    if function is None:
        return
    if not any(isinstance(n, ast.While) for n in function.body):
        fail(f"{LOOP_FUNCTION} is no longer a while loop; re-derive how a retry sends the call again")
    reads = sum(1 for n in ast.walk(function) if _is_verdict(n))
    results = sum(
        1 for n in ast.walk(function)
        if isinstance(n, ast.Attribute) and n.attr == VERDICT_RESULT and _is_verdict(n.value)
    )
    branches = [
        n for n in ast.walk(function)
        if isinstance(n, ast.If) and _compares_action(n.test, CHECK_VERDICT) is not None
    ]
    actions = {_compares_action(n.test, CHECK_VERDICT) for n in branches}
    if actions != LOOP_ENDING_ACTIONS:
        fail(
            f"{LOOP_FUNCTION} acts on the response check's {sorted(actions)}, "
            f"{sorted(LOOP_ENDING_ACTIONS)} expected; re-derive what a 'continue' verdict does"
        )
    if any(n.orelse for n in branches):
        fail(f"{LOOP_FUNCTION} has an else on a verdict branch; re-derive what a 'continue' verdict does")
    if reads != results + len(branches):
        fail(
            f"{LOOP_FUNCTION} reads the response check's verdict {reads} times, of which "
            f"{results + len(branches)} are a result or a plain == branch; "
            f"read the others and re-derive what a 'continue' verdict does"
        )


def _load(relative: str, name: str) -> object | None:
    """The module at ``relative`` in the patched tree, loaded under a private name."""
    path = HERMES / relative
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        fail(f"{relative} does not load")
        return None
    module = importlib.util.module_from_spec(spec)
    # dataclasses reads sys.modules[cls.__module__] while it builds a class.
    sys.modules[name] = module
    sys.path.insert(0, str(HERMES))
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 -- any failure to load is the finding
        fail(f"{relative} does not load: {exc!r}")
        return None
    finally:
        sys.path.remove(str(HERMES))
        sys.modules.pop(name, None)
    return module


def check_retry_state_takes_the_mark() -> None:
    rule = _load(RULE_FILE, RULE_MODULE)
    state = _load(RETRY_STATE_FILE, RETRY_STATE_MODULE)
    if rule is None or state is None:
        return
    mark = getattr(rule, MARK_ATTRIBUTE_CONSTANT, None)
    cls = getattr(state, RETRY_STATE_CLASS, None)
    if not isinstance(mark, str) or cls is None:
        fail(f"{RULE_FILE} names no mark or {RETRY_STATE_FILE} has no {RETRY_STATE_CLASS}")
        return
    try:
        instance = cls()
        setattr(instance, mark, True)
    except Exception as exc:  # noqa: BLE001 -- any refusal of the mark is the finding
        fail(f"a new {RETRY_STATE_CLASS}() does not take the one-shot mark ({exc!r}); it needs a field of its own")
        return
    if getattr(instance, mark, False) is not True:
        fail(f"a new {RETRY_STATE_CLASS}() does not keep the one-shot mark; it needs a field of its own")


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
