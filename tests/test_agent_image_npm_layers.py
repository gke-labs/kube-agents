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
- `agent-base` starts `FROM scratch` and copies `hermes-pruned` in once, and
  `platform` starts `FROM agent-base`, so no other base brings npm in;
- `mcp-remote-builder` exists, and `agent-base` takes only `/opt/mcp-remote`
  and the license files of its npm packages from it;
- no `RUN` in `agent-base` or `platform` runs npm, npx or corepack, and
  neither copies from or bind-mounts any stage but those it is known to.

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
_NPM_COMMAND = re.compile(
    r"(?:^|[\s;&|(/\"'])(?:npm|npx|corepack|npm-cli\.js)(?=[\s;&|)\"']|$)"
)

# The stages the platform-agent image is built from, and what they may copy out
# of other stages. A copy from anywhere else could bring npm back.
_SHIPPED = ("agent-base", "platform")
# mcp-remote as built. The stage's other copy is the license files of the npm
# packages in it (tests/test_agent_image_npm_notices.py), which hold no program.
_BUILT_TREE = ["/opt/mcp-remote", "/opt/mcp-remote"]
_COPY_SOURCES = {
    "hermes-pruned": [["/out/", "/"]],
    "mcp-remote-builder": [_BUILT_TREE, ["/out/npm-notices/", "/usr/share/licenses/npm-packages/"]],
}
_BINARY_BUILDERS = frozenset({"a2a-builder", "watcher-builder"})
# A RUN may bind-mount another stage only to read it: hermes-upstream-config
# holds two text files, Hermes' env and workdir, that agent-base compares.
_MOUNT_SOURCES = frozenset({"hermes-upstream-config"})

# A shipped stage built on any other base would inherit that base's layers.
_BASES = {
    "agent-base": "FROM scratch AS agent-base",
    "platform": "FROM agent-base AS platform",
}

_PRUNED_COPY = "COPY --from=hermes-pruned /out/ /\n"
_BUILDER_COPY = "COPY --from=mcp-remote-builder /opt/mcp-remote /opt/mcp-remote\n"
_PLATFORM = "FROM agent-base AS platform\n"


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, comments dropped, continuations joined."""
    out: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or (not current and not line):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        out.append(current + line)
        current = ""
    if current:
        out.append(current)
    return out


def _stages(text: str) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    name = ""
    for instruction in _instructions(text):
        if re.match(r"FROM\s", instruction, re.IGNORECASE):
            match = re.match(r"FROM\s+.*\s+AS\s+(\S+)$", instruction, re.IGNORECASE)
            name = match.group(1) if match else f"<unnamed {len(stages)}>"
            stages[name] = [instruction]
        elif name:
            stages[name].append(instruction)
    return stages


def _runs_npm(instruction: str) -> bool:
    # `command -v npm`, `find -name npm -path '*/node_modules/npm'` and the
    # guard's `for program in npm npx corepack` ask whether npm is there; they
    # do not run it.
    body = re.sub(r"(?:command -v|-name|-path) \S+", "", instruction[3:])
    body = body.replace("for program in npm npx corepack;", "")
    return bool(_NPM_COMMAND.search(body))


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)

    pruned = " ".join(stages.get("hermes-pruned", [])) + " "
    for path in _EXCLUDES:
        if f"--exclude={path} " not in pruned:
            found.append(f"hermes-pruned does not exclude {path}")

    if "mcp-remote-builder" not in stages:
        found.append("there is no mcp-remote-builder stage")

    for stage, base in _BASES.items():
        start = stages.get(stage, ["<missing>"])[0]
        if start != base:
            found.append(f"{stage} does not start with {base!r}: {start!r}")

    builder_copies = 0
    pruned_copies = 0
    for stage in _SHIPPED:
        for instruction in stages.get(stage, []):
            copy = re.match(r"COPY\s+(.*?)--from=(\S+)\s+(.*)$", instruction)
            if copy:
                source = copy.group(2)
                args = [a for a in copy.group(3).split() if not a.startswith("--")]
                if source == "mcp-remote-builder" and stage == "agent-base" and args == _BUILT_TREE:
                    builder_copies += 1
                if source == "hermes-pruned" and stage == "agent-base":
                    pruned_copies += 1
                if source in _COPY_SOURCES:
                    if args not in _COPY_SOURCES[source]:
                        found.append(f"{stage} copies {args} from {source}")
                elif source not in _BINARY_BUILDERS:
                    found.append(f"{stage} copies from an unexpected stage: {source}")
            if instruction.startswith("RUN"):
                for source in re.findall(r"--mount=\S*?from=([^,\s]+)", instruction):
                    if source not in _MOUNT_SOURCES:
                        found.append(f"{stage} mounts an unexpected stage: {source}")
                if _runs_npm(instruction):
                    found.append(
                        f"{stage} runs npm, npx or corepack: {instruction[:100]}"
                    )
    if pruned_copies != 1:
        found.append("agent-base does not copy /out/ from hermes-pruned once")
    if builder_copies != 1:
        found.append(
            "agent-base does not copy /opt/mcp-remote from mcp-remote-builder once"
        )
    return found


class AgentImageNpmLayersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text()

    def _changed(self, old: str, new: str) -> str:
        changed = self.text.replace(old, new, 1)
        self.assertNotEqual(changed, self.text, old)
        return changed

    def test_the_dockerfile_keeps_npm_out_of_every_shipped_layer(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_dropped_exclude_is_caught(self) -> None:
        for path in _EXCLUDES:
            with self.subTest(path=path):
                changed = self._changed(f" --exclude={path} ", " ")
                self.assertIn(
                    f"hermes-pruned does not exclude {path}", problems(changed)
                )

    def test_building_mcp_remote_in_agent_base_again_is_caught(self) -> None:
        changed = self._changed(
            _BUILDER_COPY,
            "RUN cd /opt/mcp-remote && \\\n    npm install && npm run build\n",
        )
        found = problems(changed)
        self.assertIn(
            "agent-base does not copy /opt/mcp-remote from mcp-remote-builder once",
            found,
        )
        self.assertTrue(any(p.startswith("agent-base runs npm") for p in found), found)

    def test_a_missing_builder_stage_is_caught(self) -> None:
        changed = self._changed("AS mcp-remote-builder", "AS mcp-remote-built")
        self.assertIn("there is no mcp-remote-builder stage", problems(changed))

    def test_npm_by_path_or_at_the_end_of_a_run_is_caught(self) -> None:
        for run in (
            "RUN /usr/local/bin/npm install -g x",
            "RUN true; npm",
            "RUN node /x/npm-cli.js i",
            "RUN corepack enable",
        ):
            with self.subTest(run=run):
                changed = self._changed(_PLATFORM, _PLATFORM + run + "\n")
                self.assertTrue(
                    any(p.startswith("platform runs npm") for p in problems(changed)),
                    run,
                )

    def test_a_copy_from_another_stage_is_caught(self) -> None:
        changed = self._changed(
            _PLATFORM, _PLATFORM + "COPY --from=hermes-cleaned /usr/local /usr/local\n"
        )
        self.assertIn(
            "platform copies from an unexpected stage: hermes-cleaned",
            problems(changed),
        )

    def test_a_wider_copy_from_the_builder_is_caught(self) -> None:
        changed = self._changed(_BUILDER_COPY, "COPY --from=mcp-remote-builder / /\n")
        self.assertIn(
            "agent-base copies ['/', '/'] from mcp-remote-builder", problems(changed)
        )

    def test_a_quoted_npm_is_caught(self) -> None:
        for run in ('RUN "/usr/local/bin/npm" install', "RUN 'npm' install"):
            with self.subTest(run=run):
                changed = self._changed(_PLATFORM, _PLATFORM + run + "\n")
                self.assertTrue(
                    any(p.startswith("platform runs npm") for p in problems(changed)),
                    run,
                )

    def test_a_bind_mount_of_another_stage_is_caught(self) -> None:
        run = "RUN --mount=type=bind,from=hermes-cleaned,source=/,target=/mnt cp -a /mnt/usr/local/lib/x /usr/local/lib/"
        changed = self._changed(_PLATFORM, _PLATFORM + run + "\n")
        self.assertIn(
            "platform mounts an unexpected stage: hermes-cleaned", problems(changed)
        )

    def test_the_builder_copy_moved_to_platform_is_caught(self) -> None:
        changed = self._changed(_BUILDER_COPY, "")
        changed = changed.replace(_PLATFORM, _PLATFORM + _BUILDER_COPY, 1)
        self.assertIn(
            "agent-base does not copy /opt/mcp-remote from mcp-remote-builder once",
            problems(changed),
        )

    def test_another_base_for_a_shipped_stage_is_caught(self) -> None:
        for old, new, problem in (
            (
                "FROM scratch AS agent-base\n",
                "FROM hermes-cleaned AS agent-base\n",
                "agent-base does not start with 'FROM scratch AS agent-base'",
            ),
            (
                _PLATFORM,
                "FROM hermes-cleaned AS platform\n",
                "platform does not start with 'FROM agent-base AS platform'",
            ),
            (
                "FROM scratch AS agent-base\n" + _PRUNED_COPY,
                "FROM hermes-upstream AS agent-base\n",
                "agent-base does not copy /out/ from hermes-pruned once",
            ),
        ):
            with self.subTest(new=new):
                found = problems(self._changed(old, new))
                self.assertTrue(any(p.startswith(problem) for p in found), found)

    def test_npm_in_a_comment_or_an_absence_check_is_not_a_command(self) -> None:
        changed = self._changed(
            _PLATFORM,
            _PLATFORM + "# npm install would go here\nRUN ! command -v npm\n",
        )
        self.assertEqual([], problems(changed))


if __name__ == "__main__":
    unittest.main()
