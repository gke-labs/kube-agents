"""The sandbox image bundles OpenTofu's MPL-2.0 source archive and build wrapper files.

`deploy/sandbox/Dockerfile` compiles OpenTofu (`tofu`) in `tofu-builder` from
its verified Go module archive with dependency-pin overrides in a temporary
wrapper module. Because OpenTofu is licensed under MPL-2.0, the runtime image
ships both the checked module zip and the wrapper `go.mod`/`go.sum` under
`/usr/share/src/opentofu/` alongside `/usr/share/licenses/tofu/LICENSE`, with
`0755` parent directories (including `/usr/share/licenses`) so non-root users
can traverse and read them under BuildKit/buildx.

These static tests read `deploy/sandbox/Dockerfile` and the third-party
software reference page, and run each assertion against broken copies so a
silent regex miss cannot pass.

    python3 -m unittest tests/test_sandbox_opentofu_source.py
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_agent_image_npm_layers import _stages  # noqa: E402
from test_image_tool_notices import DOCS_PAGE, stops_the_run  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SANDBOX_DOCKERFILE = REPO_ROOT / "deploy" / "sandbox" / "Dockerfile"
BUILDER_STAGE = "tofu-builder"
SRC_DIR = "/usr/share/src/opentofu"
LICENSES_ROOT = "/usr/share/licenses"
TOFU_LICENSE = f"{LICENSES_ROOT}/tofu/LICENSE"
BUNDLED_FILES = ("opentofu-source.zip", "build-wrapper.tar.gz", "README")

GO_BUILD_CMD = 'go build -trimpath -ldflags="-s -w -X github.com/opentofu/opentofu/version.dev=no" -o /out/tofu "${OPENTOFU_MODULE}/cmd/tofu"'
ZIP_COPY_CMD = 'cp "${MODULE_CACHE}/cache/download/${OPENTOFU_MODULE}/@v/v${OPENTOFU_VERSION}.zip" /out/src/opentofu-source.zip'
WRAPPER_TAR_CMD = "tar -czf /out/src/build-wrapper.tar.gz -C /tmp/tofu-build go.mod go.sum"
WRAPPER_RM_CMD = "rm -rf /tmp/tofu-build"
README_MARKER = "> /out/src/README"
DIR_PREP_INSTRUCTION = (
    "RUN install -d -m 0755 /usr/share/licenses/tofu /usr/share/src /usr/share/src/opentofu "
    f"&& chmod 0755 {LICENSES_ROOT}"
)
LICENSE_COPY_INSTRUCTION = f"COPY --from=tofu-builder --chmod=0644 /out/LICENSE {TOFU_LICENSE}"
IMAGE_COPY_INSTRUCTION = (
    "COPY --from=tofu-builder --chmod=0644 "
    "/out/src/opentofu-source.zip /out/src/build-wrapper.tar.gz /out/src/README "
    f"{SRC_DIR}/"
)
TOFU_VERSION_CMD = "tofu version"
AGENT_READ_RUN_PREFIX = "RUN su agent -s /bin/sh -c '"


def _spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def problems(text: str) -> list[str]:
    """Return every OpenTofu MPL-2.0 source-bundling defect found in Dockerfile text."""
    found: list[str] = []
    stages = _stages(text)
    builder = stages.get(BUILDER_STAGE, [])
    names = list(stages)
    image = stages.get(names[-1], []) if names else []

    builder_runs = [_spaces(i) for i in builder if i.startswith("RUN ")]
    if len(builder_runs) != 1:
        return [f"{BUILDER_STAGE} has {len(builder_runs)} RUN instructions, expected 1"]
    builder_run = builder_runs[0]

    if not stops_the_run(builder_run, ZIP_COPY_CMD):
        found.append(f"{BUILDER_STAGE} does not copy the verified OpenTofu module zip into /out/src/opentofu-source.zip")
    if GO_BUILD_CMD not in builder_run:
        found.append(f"{BUILDER_STAGE} does not contain expected OpenTofu go build command")
    if WRAPPER_RM_CMD not in builder_run:
        found.append(f"{BUILDER_STAGE} does not contain expected {WRAPPER_RM_CMD} cleanup")
    if not stops_the_run(builder_run, WRAPPER_TAR_CMD):
        found.append(f"{BUILDER_STAGE} does not archive /tmp/tofu-build go.mod and go.sum into /out/src/build-wrapper.tar.gz")
    else:
        tar_pos = builder_run.index(WRAPPER_TAR_CMD)
        if GO_BUILD_CMD in builder_run and tar_pos < builder_run.index(GO_BUILD_CMD):
            found.append(f"{BUILDER_STAGE} archives go.mod and go.sum before go build completes")
        if WRAPPER_RM_CMD in builder_run and tar_pos > builder_run.index(WRAPPER_RM_CMD):
            found.append(f"{BUILDER_STAGE} removes /tmp/tofu-build before archiving go.mod and go.sum")
    if not stops_the_run(builder_run, README_MARKER):
        found.append(f"{BUILDER_STAGE} does not write /out/src/README")

    image_instructions = [_spaces(i) for i in image]
    if DIR_PREP_INSTRUCTION not in image_instructions:
        found.append(f"final stage does not pre-create 0755 directories and restore {LICENSES_ROOT} mode with: {DIR_PREP_INSTRUCTION}")
    if LICENSE_COPY_INSTRUCTION not in image_instructions:
        found.append(f"final stage does not copy OpenTofu LICENSE with: {LICENSE_COPY_INSTRUCTION}")
    if IMAGE_COPY_INSTRUCTION not in image_instructions:
        found.append(f"final stage does not copy OpenTofu source bundle with: {IMAGE_COPY_INSTRUCTION}")
    if DIR_PREP_INSTRUCTION in image_instructions:
        prep_idx = image_instructions.index(DIR_PREP_INSTRUCTION)
        for copy_inst in (LICENSE_COPY_INSTRUCTION, IMAGE_COPY_INSTRUCTION):
            if copy_inst in image_instructions and prep_idx > image_instructions.index(copy_inst):
                found.append(f"0755 directory creation appears after {copy_inst}")

    verify_runs = [i for i in image_instructions if i.startswith("RUN ") and TOFU_VERSION_CMD in i]
    if len(verify_runs) != 1:
        found.append(f"final stage has {len(verify_runs)} RUN instructions with '{TOFU_VERSION_CMD}', expected 1")
    else:
        verify_run = verify_runs[0]
        for filename in BUNDLED_FILES:
            check = f"test -s {SRC_DIR}/{filename}"
            if not stops_the_run(verify_run, check):
                found.append(f"tofu verification RUN does not assert '{check}'")

    agent_runs = [i for i in image_instructions if i.startswith(AGENT_READ_RUN_PREFIX)]
    if len(agent_runs) != 1:
        found.append("final stage does not have one su agent readability verification RUN")
    else:
        rest = agent_runs[0].removeprefix(AGENT_READ_RUN_PREFIX)
        if not rest.endswith("'") or "'" in rest[:-1]:
            found.append("su agent readability RUN is not a single-quoted command whose failure stops the build")
        else:
            agent_cmd = rest[:-1]
            required_agent_checks = (
                f"test -r {TOFU_LICENSE}",
                *(f"test -r {SRC_DIR}/{filename}" for filename in BUNDLED_FILES),
                f"test ! -w {SRC_DIR}",
            )
            for check in required_agent_checks:
                if not stops_the_run(agent_cmd, check):
                    found.append(f"su agent readability RUN does not assert '{check}'")

    return found


class SandboxOpenTofuSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = SANDBOX_DOCKERFILE.read_text(encoding="utf-8")

    def _changed(self, old: str, new: str) -> str:
        changed = self.text.replace(old, new, 1)
        self.assertNotEqual(changed, self.text, f"target not found: {old}")
        return changed

    def _changed_in(self, text: str, old: str, new: str) -> str:
        changed = text.replace(old, new, 1)
        self.assertNotEqual(changed, text, f"target not found in mutated text: {old}")
        return changed

    def _caught(self, expected_substring: str, changed: str) -> None:
        found = problems(changed)
        self.assertTrue(
            any(expected_substring in defect for defect in found),
            f"expected defect containing {expected_substring!r}, got {found!r}",
        )

    def test_dockerfile_bundles_verified_opentofu_source_and_wrapper(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_missing_or_unchecked_source_artifacts_are_caught(self) -> None:
        dir_prep_block = (
            "RUN install -d -m 0755 /usr/share/licenses/tofu /usr/share/src /usr/share/src/opentofu && \\\n"
            f"    chmod 0755 {LICENSES_ROOT}\n"
        )
        tar_before_build = self._changed_in(
            self._changed(f"    {WRAPPER_TAR_CMD} && \\\n", ""),
            '        go get "${OPENTOFU_MODULE}/cmd/tofu@v${OPENTOFU_VERSION}" && \\\n',
            f'        go get "${{OPENTOFU_MODULE}}/cmd/tofu@v${{OPENTOFU_VERSION}}" && \\\n        {WRAPPER_TAR_CMD} && \\\n',
        )
        tar_after_rm = self._changed_in(
            self._changed(f"    {WRAPPER_TAR_CMD} && \\\n", ""),
            f"    {WRAPPER_RM_CMD} && \\\n",
            f"    {WRAPPER_RM_CMD} && \\\n    {WRAPPER_TAR_CMD} && \\\n",
        )
        prep_after_copy = self._changed_in(
            self._changed(dir_prep_block, ""),
            f"{IMAGE_COPY_INSTRUCTION}\n",
            f"{IMAGE_COPY_INSTRUCTION}\n{dir_prep_block}",
        )
        agent_line_tail = "/usr/local/bin/kubectl describe --help >/dev/null'"
        cases = (
            ("missing module zip copy", self._changed(ZIP_COPY_CMD, "true"), "verified OpenTofu module zip"),
            ("missing wrapper tar", self._changed(WRAPPER_TAR_CMD, "true"), "archive /tmp/tofu-build"),
            ("wrapper archived before go build", tar_before_build, "before go build completes"),
            ("wrapper removed before tar", tar_after_rm, "removes /tmp/tofu-build before archiving"),
            ("missing README", self._changed(README_MARKER, "> /tmp/unused"), "write /out/src/README"),
            ("missing 0755 dir prep", self._changed(dir_prep_block, "RUN true\n"), "pre-create 0755 directories"),
            (
                "missing chmod 0755 /usr/share/licenses",
                self._changed(f" && \\\n    chmod 0755 {LICENSES_ROOT}", ""),
                f"restore {LICENSES_ROOT} mode",
            ),
            ("0755 dir prep after COPY", prep_after_copy, "0755 directory creation appears after"),
            ("missing final COPY", self._changed(IMAGE_COPY_INSTRUCTION, "RUN true"), "copy OpenTofu source bundle"),
            (
                "wrong COPY mode",
                self._changed(IMAGE_COPY_INSTRUCTION, IMAGE_COPY_INSTRUCTION.replace("--chmod=0644", "--chmod=0600")),
                "copy OpenTofu source bundle",
            ),
            ("missing zip test -s", self._changed(f"test -s {SRC_DIR}/opentofu-source.zip", "true"), "opentofu-source.zip"),
            (
                "unchecked tar test -s",
                self._changed(f"test -s {SRC_DIR}/build-wrapper.tar.gz", f"test -s {SRC_DIR}/build-wrapper.tar.gz || true"),
                "build-wrapper.tar.gz",
            ),
            ("missing README test -s", self._changed(f"test -s {SRC_DIR}/README", "true"), f"test -s {SRC_DIR}/README"),
            (
                "missing su agent readability check",
                self._changed(f"test -r {SRC_DIR}/opentofu-source.zip", "true"),
                "su agent readability RUN does not assert",
            ),
            (
                "missing su agent license readability check",
                self._changed(f"test -r {TOFU_LICENSE}", "true"),
                f"test -r {TOFU_LICENSE}",
            ),
            (
                "missing su agent non-writable dir check",
                self._changed(f"test ! -w {SRC_DIR}", "true"),
                f"test ! -w {SRC_DIR}",
            ),
            (
                "su agent fallback || true after quote",
                self._changed(agent_line_tail, agent_line_tail + " || true"),
                "single-quoted command whose failure stops the build",
            ),
            (
                "su agent fallback || echo 'ok' after quote",
                self._changed(agent_line_tail, agent_line_tail + " || echo 'ok'"),
                "single-quoted command whose failure stops the build",
            ),
        )
        for name, changed, expected in cases:
            with self.subTest(case=name):
                self._caught(expected, changed)

    def test_docs_name_bundled_opentofu_source_directory(self) -> None:
        docs = DOCS_PAGE.read_text(encoding="utf-8")
        self.assertIn(f"`{SRC_DIR}/`", docs)


if __name__ == "__main__":
    unittest.main()
