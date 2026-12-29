"""agent_common_env needs the standard library alone, and both servers take its names.

tests/test_credential_proxy_requirements.py holds the imports of
session_kv_server.py to the packages of the credential-proxy image, which has no
MCP package. session_kv_server.py takes its configuration defaults and its
child-process environment from agent_common_env.py, so that module may import
nothing a bare interpreter lacks, and agent_common_server.py may not hold a
second definition of a name it imports from there.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
MODULE = "agent_common_env"
# The names the module defines, each of which agent_common_server.py imports.
SHARED_NAMES = ("CONFIG_PATH", "DOTENV_PATH", "_WITHHELD_FROM_CHILDREN", "_run_env")
# The names session_kv_server.py takes.
SESSION_KV_NAMES = ("CONFIG_PATH", "DOTENV_PATH", "_run_env")
# What agent_common_server.py imports beside the standard library. The child
# below hides each one, so its import fails as it does where none is installed.
MCP_STACK = ("mcp", "pydantic", "session_manager")
# Hides each module of MCP_STACK (an import of a name that sys.modules maps to
# None raises ImportError), imports the module, and prints the HOME that
# _run_env gives a child.
PROBE = (
    "import sys\n"
    "for name in sys.argv[1:]:\n"
    "    sys.modules[name] = None\n"
    f"import {MODULE}\n"
    f"print({MODULE}._run_env()['HOME'])\n"
)
PROBE_OUTPUT = "/tmp"


def _tree(name: str) -> ast.Module:
    return ast.parse((SCRIPTS_DIR / f"{name}.py").read_text(encoding="utf-8"))


def _imported_from(tree: ast.Module, module: str) -> set[str]:
    """The names a file takes from `module`, under their own names, with a `from` import at module level."""
    return {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == module
        for alias in node.names
        if alias.asname in (None, alias.name)
    }


def _imported_modules(tree: ast.Module) -> set[str]:
    """The first part of each module a file imports, at any depth."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def _assigned_or_defined(tree: ast.Module) -> set[str]:
    """Each name a file binds with an assignment or a definition, at any depth."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.add(node.id)
    return found


class TheModuleNeedsTheStandardLibraryAlone(unittest.TestCase):
    def test_every_import_is_a_standard_library_module(self) -> None:
        # Fails on an import of a package or of a sibling script: either one
        # would decide which image can import session_kv_server.
        imported = _imported_modules(_tree(MODULE))
        self.assertTrue(imported, f"{MODULE}.py imports nothing; the walk is stale")
        self.assertFalse(imported - set(sys.stdlib_module_names))

    def test_it_imports_with_the_mcp_stack_hidden(self) -> None:
        # The import itself, in a child that cannot import the MCP stack.
        # PYTHONPATH is this directory alone, and -S keeps site-packages out.
        probe = subprocess.run(
            [sys.executable, "-S", "-c", PROBE, *MCP_STACK],
            env={**os.environ, "PYTHONPATH": str(SCRIPTS_DIR)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr[-800:])
        self.assertEqual(probe.stdout.strip(), PROBE_OUTPUT)


class BothServersTakeTheNamesFromTheModule(unittest.TestCase):
    def test_the_module_defines_each_shared_name(self) -> None:
        self.assertLessEqual(set(SHARED_NAMES), _assigned_or_defined(_tree(MODULE)))

    def test_agent_common_server_imports_each_name_and_defines_none(self) -> None:
        # A reader of one of these names on agent_common_server finds the same
        # object. A second definition there would let the two drift.
        tree = _tree("agent_common_server")
        self.assertLessEqual(set(SHARED_NAMES), _imported_from(tree, MODULE))
        self.assertFalse(set(SHARED_NAMES) & _assigned_or_defined(tree))
        # Nor does an import from another module bind one of them.
        elsewhere = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module != MODULE
            for alias in node.names
        }
        self.assertFalse(set(SHARED_NAMES) & elsewhere)

    def test_session_kv_server_takes_its_names_from_the_module(self) -> None:
        # Fails when session_kv_server.py imports agent_common_server: that
        # import makes the MCP server object, the session manager and the agent
        # opener, and it needs the MCP stack.
        tree = _tree("session_kv_server")
        self.assertLessEqual(set(SESSION_KV_NAMES), _imported_from(tree, MODULE))
        self.assertNotIn("agent_common_server", _imported_modules(tree))


if __name__ == "__main__":
    unittest.main()
