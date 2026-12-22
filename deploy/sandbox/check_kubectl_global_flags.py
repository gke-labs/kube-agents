#!/usr/bin/env python3
"""Fail when kubectl has a global flag the command policy's tables do not have.

The credential broker reads a kubectl command line with the tables of
agents/platform/scripts/command_policy.py: the global flags that take a value,
the ones that take none, and the impersonation flags. A global flag in none of
them is one the policy cannot read: with a value, it hides the argument after
it, and one that changes where the request goes or who makes it (`--proxy-url`,
which kubectl 1.37 added) is not refused. A kubectl version change can bring
such a flag. The image build runs this against the binary it installs and the
command_policy.py of the same commit, so the build fails, with the names of the
flags, before that kubectl ships. The answer is to add each flag to the table
that fits it, and to the refused sets there when it belongs in one.

It runs `kubectl options`, which prints each global flag and needs no server,
with kubectl's preferences file off. It also holds each flag to the table of its
kind: a flag whose default is `true` or `false` takes no value and belongs in
the boolean table, and each other flag takes one. A flag in the wrong table
makes the policy read the word after it as the wrong thing. kubectl does not
print a hidden flag, so this check cannot see one. Standard library only.

Usage: check_kubectl_global_flags.py KUBECTL COMMAND_POLICY
       (the kubectl binary, and the path of command_policy.py)
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys

#: The command that prints kubectl's global flags.
OPTIONS_COMMAND = ("options",)
#: How long that command may take, in seconds: it reads nothing but its own flag set.
OPTIONS_TIMEOUT_SECONDS = 60
#: The indent kubectl gives a flag's line. Its help text below has a tab.
FLAG_INDENT = "    -"
#: A flag's line in that output, as `    --as='':` or `    -n, --namespace='':`: an
#: optional short name, the long name, `=`, the default, and `:`.
FLAG_LINE = re.compile(r"^    (?:(?P<short>-[A-Za-z0-9]), )?(?P<long>--[A-Za-z0-9][A-Za-z0-9-]*)=(?P<default>.*):$")
#: The defaults of a flag that takes no value.
BOOLEAN_DEFAULTS = frozenset({"true", "false"})
#: The table of the flags that take no value.
BOOLEAN_TABLE = "_KUBECTL_BOOLEAN_FLAGS"
#: The tables of the flags that take a value.
VALUE_TABLES = ("_KUBECTL_FLAGS_WITH_VALUE", "_IMPERSONATION_FLAGS")
#: The tables of command_policy.py that together hold every global flag the policy knows.
FLAG_TABLES = (VALUE_TABLES[0], BOOLEAN_TABLE, VALUE_TABLES[1])
#: The name the policy's file is loaded under. Nothing else imports it by this name.
POLICY_MODULE_NAME = "kubectl_global_flags_command_policy"
#: kubectl reads no preferences file for the run, so the output is of the binary
#: alone.
PREFERENCES_OFF = {"KUBERC": "off"}
#: The variable the run must not have, also when the caller exports it: before
#: 1.38, KUBECTL_KUBERC=false removes `--kuberc` from the flag set, and the check
#: would not see a flag the images accept.
PREFERENCES_GATE = "KUBECTL_KUBERC"
#: The argument count: the script, the kubectl binary, the policy's file.
ARGUMENT_COUNT = 3
#: The exit status for a wrong command line.
USAGE_STATUS = 2


def global_flags(kubectl: str) -> dict[str, bool]:
    """Every global flag `kubectl options` prints, by name, with whether it takes no value.

    Each long name, and each short name beside one."""
    try:
        result = subprocess.run(
            [kubectl, *OPTIONS_COMMAND],
            capture_output=True,
            text=True,
            timeout=OPTIONS_TIMEOUT_SECONDS,
            env={**{k: v for k, v in os.environ.items() if k != PREFERENCES_GATE}, **PREFERENCES_OFF},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"kubectl options failed: {error}") from error
    if result.returncode != 0:
        raise SystemExit(f"kubectl options failed ({result.returncode}): {result.stderr.strip()}")
    flags: dict[str, bool] = {}
    for line in result.stdout.splitlines():
        if not line.startswith(FLAG_INDENT):
            continue
        match = FLAG_LINE.match(line)
        if match is None:
            raise SystemExit(f"kubectl options printed a flag line this check cannot read: {line!r}")
        boolean = match.group("default") in BOOLEAN_DEFAULTS
        for name in (match.group("short"), match.group("long")):
            if name:
                flags[name] = boolean
    if not flags:
        raise SystemExit(f"kubectl options printed no flag this check can read:\n{result.stdout.strip()}")
    return flags


def known_flags(policy_path: str) -> dict[str, frozenset[str]]:
    """The policy's tables, by name, read from the file at `policy_path`."""
    spec = importlib.util.spec_from_file_location(POLICY_MODULE_NAME, policy_path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load the command policy from {policy_path}")
    module = importlib.util.module_from_spec(spec)
    # Registered first: the module's dataclasses look their module up by name.
    sys.modules[POLICY_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except (OSError, ImportError, SyntaxError) as error:
        raise SystemExit(f"cannot load the command policy from {policy_path}: {error}") from error
    tables: dict[str, frozenset[str]] = {}
    for table in FLAG_TABLES:
        flags = getattr(module, table, None)
        if not flags:
            raise SystemExit(f"{policy_path} has no table {table}")
        tables[table] = frozenset(flags)
    return tables


def main(argv: list[str]) -> int:
    if len(argv) != ARGUMENT_COUNT:
        print(f"usage: {argv[0]} KUBECTL COMMAND_POLICY", file=sys.stderr)
        return USAGE_STATUS
    kubectl, policy_path = argv[1:]
    tables = known_flags(policy_path)
    flags = global_flags(kubectl)
    known = frozenset().union(*tables.values())
    unknown = sorted(flag for flag in flags if flag not in known)
    if unknown:
        print(
            f"kubectl has global flags that the command policy does not know: {', '.join(unknown)}. "
            f"None of {', '.join(FLAG_TABLES)} in {policy_path} has them, so the credential broker "
            f"cannot read a command line that carries one. Add each to the table that fits it "
            f"(agents/platform/scripts/command_policy.py), and to the refused flags there when it "
            f"changes where the request goes or who makes it.",
            file=sys.stderr,
        )
        return 1
    value_flags = frozenset().union(*(tables[table] for table in VALUE_TABLES))
    misplaced = sorted(
        flag for flag, boolean in flags.items() if (flag in tables[BOOLEAN_TABLE]) != boolean or (flag in value_flags) == boolean
    )
    if misplaced:
        print(
            f"kubectl global flags are in the wrong table of {policy_path}: {', '.join(misplaced)}. A flag whose "
            f"default is true or false takes no value and belongs in {BOOLEAN_TABLE} alone; each other flag takes a "
            f"value and belongs in {' or '.join(VALUE_TABLES)}. In the wrong table, the policy reads the word after "
            f"the flag as the wrong thing.",
            file=sys.stderr,
        )
        return 1
    print(f"the command policy knows each of kubectl's {len(flags)} global flag names")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
