"""Each Ubuntu-based runtime image restricts apt to main/universe and keeps Ubuntu invariants.

The four runtime images built on Ubuntu 26.04 LTS (a2a-worker, agent-sandbox,
credential-proxy and replay-proxy) must rewrite /etc/apt/sources.list.d/ubuntu.sources
to `Components: main universe` and assert that neither `restricted` nor `multiverse`
remains before their first `apt-get update`. The sandbox image must also drop Ubuntu's
stock UID/GID 1000 user before creating `agent`, precompile both stdlib and purelib
(`dist-packages`), and keep `libxml2-16` in its dnsutils regression guard.

Each check runs against changed copies that break it, so a matcher that reads nothing
cannot pass.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UBUNTU_DOCKERFILES = (
    ("a2a/Dockerfile.worker", None),
    ("deploy/docker/Dockerfile", "proxy-tools"),
    ("deploy/sandbox/Dockerfile", None),
    ("examples/inference-replay/replay-proxy/Dockerfile", None),
)
SANDBOX_DOCKERFILE = REPO_ROOT / "deploy" / "sandbox" / "Dockerfile"
UBUNTU_SOURCES_PATH = "/etc/apt/sources.list.d/ubuntu.sources"
SOURCES_REWRITE = (
    "sed -i 's|^Components: .*|Components: main universe|' " + UBUNTU_SOURCES_PATH
)
SOURCES_GUARD = (
    "! grep -Eq '^Components:.*\\b(restricted|multiverse)\\b' " + UBUNTU_SOURCES_PATH
)
APT_UPDATE = "apt-get update"
SANDBOX_USERDEL = "userdel -r ubuntu"
SANDBOX_USERADD = "useradd --no-create-home --home-dir /home/agent --shell /bin/bash --uid 1000 agent"
SANDBOX_PYTHON3_SYMLINK = "ln -sf /usr/bin/python3 /usr/local/bin/python3"
SANDBOX_COMPILEALL = 'python3 -m compileall -q -j 0 "$STDLIB" "$PURELIB"'
SANDBOX_PURELIB_CHECK = 'find "$PURELIB" -name \'*.pyc\' ! -name \'*.opt-*.pyc\''
SANDBOX_LIBXML2_GUARD = "for package in bind9-libs liblmdb0 libxml2 libxml2-16; do"
FROM_RE = re.compile(
    r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?\s*$", re.MULTILINE | re.IGNORECASE
)
RUN_RE = re.compile(r"^RUN (?:.*\\\n)*.*$", re.MULTILINE)
CONTINUATION = "\\\n"
NOT_FOUND = -1


def _stage_body(text: str, stage: str | None) -> str:
    """The instructions of one named stage, or the whole Dockerfile when stage is None."""
    if stage is None:
        return text
    starts = [(match.start(), match.group(2)) for match in FROM_RE.finditer(text)]
    for index, (start, name) in enumerate(starts):
        if name == stage:
            end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
            return text[start:end]
    raise AssertionError(f"no stage named {stage}")


def _flat(instruction: str) -> str:
    return re.sub(r"\s+", " ", instruction.replace(CONTINUATION, " "))


def _sources_problems(text: str, stage: str | None = None) -> list[str]:
    """What is wrong with ubuntu.sources restriction; empty when guarded before apt-get update."""
    body = _stage_body(text, stage)
    apt_runs = [
        _flat(run) for run in RUN_RE.findall(body) if APT_UPDATE in _flat(run)
    ]
    if not apt_runs:
        return ["no RUN invokes apt-get update"]
    first = apt_runs[0]
    rewrite_at = first.find(SOURCES_REWRITE)
    guard_at = first.find(SOURCES_GUARD)
    update_at = first.find(APT_UPDATE)
    problems: list[str] = []
    if rewrite_at == NOT_FOUND:
        problems.append("first apt-get update RUN does not restrict ubuntu.sources to main universe")
    if guard_at == NOT_FOUND:
        problems.append("first apt-get update RUN does not guard against restricted/multiverse")
    if rewrite_at != NOT_FOUND and guard_at != NOT_FOUND:
        if not rewrite_at < guard_at < update_at:
            problems.append("ubuntu.sources rewrite and guard must precede apt-get update in order")
        between = first[guard_at + len(SOURCES_GUARD) : update_at]
        if "&&" not in between or "||" in between or ";" in between:
            problems.append("ubuntu.sources guard must chain into apt-get update with &&")
    return problems


def _sandbox_ubuntu_problems(text: str) -> list[str]:
    """What is wrong with Ubuntu-specific invariants in deploy/sandbox/Dockerfile."""
    flat_runs = [_flat(run) for run in RUN_RE.findall(text)]
    problems: list[str] = []
    user_runs = [run for run in flat_runs if SANDBOX_USERADD in run]
    if not user_runs:
        problems.append("no RUN creates the agent user with UID 1000")
    else:
        user_run = user_runs[0]
        userdel_at = user_run.find(SANDBOX_USERDEL)
        useradd_at = user_run.find(SANDBOX_USERADD)
        if userdel_at == NOT_FOUND or userdel_at > useradd_at:
            problems.append("userdel -r ubuntu must run before useradd --uid 1000 agent")
    if not any(SANDBOX_PYTHON3_SYMLINK in run for run in flat_runs):
        problems.append("sandbox must symlink /usr/bin/python3 to /usr/local/bin/python3")
    if not any(
        SANDBOX_COMPILEALL in run and SANDBOX_PURELIB_CHECK in run for run in flat_runs
    ):
        problems.append("compileall RUN must precompile both $STDLIB and $PURELIB and verify $PURELIB .pyc files")
    if not any(SANDBOX_LIBXML2_GUARD in run for run in flat_runs):
        problems.append("dnsutils package guard must check libxml2-16 alongside libxml2")
    return problems


class UbuntuSourcesRestrictedTest(unittest.TestCase):
    def test_every_ubuntu_dockerfile_restricts_sources_before_first_update(self) -> None:
        for rel_path, stage in UBUNTU_DOCKERFILES:
            with self.subTest(dockerfile=rel_path, stage=stage):
                text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
                self.assertEqual(_sources_problems(text, stage), [])

    def test_changed_copies_fail_sources_check(self) -> None:
        for rel_path, stage in UBUNTU_DOCKERFILES:
            text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
            broken = {
                "missing rewrite": text.replace(SOURCES_REWRITE, "true"),
                "missing guard": text.replace(SOURCES_GUARD, "true"),
                "guard chained with semicolon": text.replace(
                    SOURCES_GUARD + " &&", SOURCES_GUARD + ";"
                ).replace(
                    SOURCES_GUARD + " \\\n    &&", SOURCES_GUARD + " \\\n    ;"
                ),
                "rewrite after apt-get update": text.replace(
                    SOURCES_REWRITE, "true"
                ).replace(APT_UPDATE, APT_UPDATE + " && " + SOURCES_REWRITE, 1),
            }
            for case, mutated in broken.items():
                with self.subTest(dockerfile=rel_path, case=case):
                    self.assertNotEqual(mutated, text)
                    self.assertNotEqual(_sources_problems(mutated, stage), [])

    def test_sandbox_ubuntu_invariants(self) -> None:
        text = SANDBOX_DOCKERFILE.read_text(encoding="utf-8")
        self.assertEqual(_sandbox_ubuntu_problems(text), [])
        broken = {
            "missing userdel": text.replace(SANDBOX_USERDEL, "true"),
            "missing python3 symlink": text.replace(SANDBOX_PYTHON3_SYMLINK, "true"),
            "compileall stdlib only": text.replace(
                SANDBOX_COMPILEALL, 'python3 -m compileall -q -j 0 "$STDLIB"'
            ),
            "missing purelib count check": text.replace(SANDBOX_PURELIB_CHECK, "true"),
            "missing libxml2-16 in guard": text.replace(
                SANDBOX_LIBXML2_GUARD, "for package in bind9-libs liblmdb0 libxml2; do"
            ),
        }
        for case, mutated in broken.items():
            with self.subTest(case=case):
                self.assertNotEqual(mutated, text)
                self.assertNotEqual(_sandbox_ubuntu_problems(mutated), [])


if __name__ == "__main__":
    unittest.main()
