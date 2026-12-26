# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""What a prebuilt stack plants, read from its OpenTofu source (#10355).

The case-binding tests check a case's verification spec against the objects
its prebuilt stack under bench/tf/prebuilt/ applies. Such a stack writes its
manifest as a `<<-MANIFEST` heredoc in main.tf, with `${var.x}` and
`${local.x}` references, and these helpers read it the way the cluster would
get it: each variable's default from variables.tf and each local from main.tf
put in place, then parsed as YAML. `planted_cluster` serves those objects to a
check as `get_resource` would. Every case-binding test that reads its prebuilt
manifest does so through here, so a change in how stacks are written is made
once.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

import yaml

# The stack's manifest heredoc, a variable's string default and the references
# the heredoc makes, as OpenTofu source. Each tolerates the alignment that
# `tofu fmt` chooses.
MANIFEST_HEREDOC = re.compile(r"<<-MANIFEST\n(.*?)\n\s*MANIFEST\n", re.S)
STRING_DEFAULT = re.compile(r'^\s*default\s*=\s*"([^"]*)"\s*$', re.M)
VARIABLE_REFERENCE = re.compile(r"\$\{var\.(\w+)\}")
LOCAL_REFERENCE = re.compile(r"\$\{local\.(\w+)\}")
INTERPOLATION_OPEN = "${"
BLOCK_END = "\n}\n"


def variable_default(stack: Path, name: str) -> str:
    """A variable's string default in the stack's variables.tf."""
    block = (stack / "variables.tf").read_text().split(f'variable "{name}" {{', 1)[1].split(BLOCK_END, 1)[0]
    match = STRING_DEFAULT.search(block)
    assert match, f"variable {name} has no string default"
    return match.group(1)


def local_value(stack: Path, name: str) -> str:
    """A local's value as the heredoc renders it: a quoted string's contents, or a bare number."""
    match = re.search(rf'^\s*{name}\s*=\s*(?:"([^"]*)"|(\d+))\s*$', (stack / "main.tf").read_text(), re.M)
    assert match, f"local {name} has no string or number value"
    return match.group(1) if match.group(1) is not None else match.group(2)


def planted(stack: Path) -> list[dict]:
    """The manifest the stack applies, in order: its heredoc with each
    variable's default and each local in place, parsed as the cluster would
    read it."""
    body = MANIFEST_HEREDOC.search((stack / "main.tf").read_text()).group(1)
    body = VARIABLE_REFERENCE.sub(lambda m: variable_default(stack, m.group(1)), body)
    body = LOCAL_REFERENCE.sub(lambda m: local_value(stack, m.group(1)), body)
    assert INTERPOLATION_OPEN not in body, body
    return [doc for doc in yaml.safe_load_all(textwrap.dedent(body)) if doc]


def planted_cluster(planted_objects: list[dict], planted_namespace: str, *, list_without_name: bool = False):
    """``get_resource`` over a cluster that holds only what the stack applies:
    a planted object by kind, name and namespace, and an error for anything
    else, as kubectl gives.

    With list_without_name, a get that names no object returns a List of the
    planted objects of that kind, for a check that lists a namespace; without
    it, such a get is an error like any other object that isn't planted.
    """
    held = {(doc["kind"].lower(), doc["metadata"]["name"]): doc for doc in planted_objects}

    def get_resource(kind: str, name: str | None, **kwargs) -> dict:
        if not list_without_name:
            key = (kind.lower(), name)
            if kwargs.get("namespace") != planted_namespace or key not in held:
                raise LookupError(f"{kind}/{name} is not planted in {kwargs.get('namespace')}")
            return held[key]
        if kwargs.get("namespace") != planted_namespace:
            raise LookupError(f"nothing is planted in {kwargs.get('namespace')}")
        if name is None:
            return {"kind": "List", "items": [doc for (k, _), doc in held.items() if k == kind.lower()]}
        if (kind.lower(), name) not in held:
            raise LookupError(f"{kind}/{name} is not planted in {planted_namespace}")
        return held[(kind.lower(), name)]

    return get_resource
