"""No shipped layer of the agent images holds npm.

npm's bundled `tar` was the agent image's fixable High findings (gke-labs#8423).
Deleting npm in a late layer clears the merged filesystem, but a scanner that
reads each layer still finds it in the layer that copied it in. So
deploy/docker/Dockerfile builds mcp-remote in a stage of its own,
`mcp-remote-builder`, and `hermes-pruned` leaves npm, npx and corepack out of
the copy `agent-base` starts from.

These tests read the Dockerfile as instructions, with comments dropped and
continuation lines joined, and hold three things:

- `hermes-pruned`'s copy excludes npm's and corepack's trees and their three
  entry points;
- `mcp-remote-builder` exists, and `agent-base` takes only `/opt/mcp-remote`
  from it;
- no instruction in `agent-base` runs npm, npx or corepack.

Each check also runs against a changed copy of the Dockerfile that breaks it,
so a reader that matches nothing cannot pass.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "docker" / "Dockerfile"

_EXCLUDES = (
    "./usr/local/lib/node_modules/npm",
    "./usr/local/lib/node_modules/corepack",
    "./usr/local/bin/npm",
    "./usr/local/bin/npx",
    "./usr/local/bin/corepack",
)
_NPM_COMMAND = re.compile(r"(?:^|[\s;&|(])(?:npm|npx|corepack)(?=\s)")


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, comments dropped, continuations joined."""
    out: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not current and (not line or line.startswith("#")):
            continue
        if current and line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        current += line
        out.append(current)
        current = ""
    if current:
        out.append(current)
    return out


def _stages(text: str) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    name = ""
    for instruction in _instructions(text):
        match = re.match(
            r"FROM\s+\S+(?:\s+\S+)*?\s+AS\s+(\S+)$", instruction, re.IGNORECASE
        )
        if match:
            name = match.group(1)
            stages[name] = [instruction]
        elif name:
            stages[name].append(instruction)
    return stages


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)

    pruned = " ".join(stages.get("hermes-pruned", []))
    for path in _EXCLUDES:
        if f"--exclude={path} " not in pruned + " ":
            found.append(f"hermes-pruned does not exclude {path}")

    builder = stages.get("mcp-remote-builder")
    if not builder:
        found.append("there is no mcp-remote-builder stage")

    base = stages.get("agent-base", [])
    copies = [i for i in base if re.match(r"COPY\s+--from=mcp-remote-builder\s", i)]
    if [c.split()[2:] for c in copies] != [["/opt/mcp-remote", "/opt/mcp-remote"]]:
        found.append(
            "agent-base does not copy exactly /opt/mcp-remote from mcp-remote-builder"
        )
    for instruction in base:
        # `command -v npm` asks whether npm is there; it does not run it.
        body = re.sub(r"command -v \S+", "", instruction[3:])
        if instruction.startswith("RUN") and _NPM_COMMAND.search(body):
            found.append(f"agent-base runs npm, npx or corepack: {instruction[:100]}")
    return found


class AgentImageNpmLayersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text()

    def test_the_dockerfile_keeps_npm_out_of_every_shipped_layer(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_dropped_exclude_is_caught(self) -> None:
        for path in _EXCLUDES:
            with self.subTest(path=path):
                changed = self.text.replace(f" --exclude={path} ", " ", 1)
                self.assertNotEqual(changed, self.text)
                self.assertIn(
                    f"hermes-pruned does not exclude {path}", problems(changed)
                )

    def test_building_mcp_remote_in_agent_base_again_is_caught(self) -> None:
        changed = self.text.replace(
            "COPY --from=mcp-remote-builder /opt/mcp-remote /opt/mcp-remote\n",
            "RUN cd /opt/mcp-remote && \\\n    npm install && npm run build\n",
            1,
        )
        self.assertNotEqual(changed, self.text)
        found = problems(changed)
        self.assertIn(
            "agent-base does not copy exactly /opt/mcp-remote from mcp-remote-builder",
            found,
        )
        self.assertTrue(any(p.startswith("agent-base runs npm") for p in found), found)

    def test_a_missing_builder_stage_is_caught(self) -> None:
        changed = self.text.replace("AS mcp-remote-builder", "AS mcp-remote-built", 1)
        self.assertIn("there is no mcp-remote-builder stage", problems(changed))

    def test_npm_in_a_comment_is_not_a_command(self) -> None:
        marker = "FROM scratch AS agent-base\n"
        changed = self.text.replace(marker, marker + "# npm install would go here\n", 1)
        self.assertEqual([], problems(changed))


if __name__ == "__main__":
    unittest.main()
