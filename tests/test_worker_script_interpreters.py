"""Every executable script under the helper script root names its interpreter
by absolute path in the worker image (#9877).

The worker execs a profile's script entry by its path with its own PATH. A
copy whose first line is `#!/usr/bin/env python3` runs whichever python3 that
PATH finds first. So a2a/Dockerfile.worker rewrites each such copy's first line
to IMAGE_SHEBANG and checks it took. This test finds every copy made
executable (--chmod=0755) under the script root, and fails on one whose
rewrite and check are missing. A new helper entry can't keep the env line by
being forgotten.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DOCKERFILE = REPO_ROOT / "a2a" / "Dockerfile.worker"
SCRIPT_ROOT = "/opt/kube-agents/scripts/"
IMAGE_SHEBANG = "#!/usr/bin/python3 -sE"
SOURCE_SHEBANG = "#!/usr/bin/env python3"


def instructions(dockerfile: str) -> str:
    """The Dockerfile with comment lines dropped, continuations joined and
    runs of blanks folded, one instruction a line: a commented-out check
    never counts."""
    kept = "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))
    return re.sub(r"[ \t]+", " ", re.sub(r"\\\n\s*", " ", kept))


def executable_copies(dockerfile: str) -> dict[str, str]:
    """Each COPY or ADD into the script root whose --chmod sets any execute
    bit (the ways deploy/docker/test_script_root_ownership.py allows a helper
    to be made executable): the source, and its file name in the image."""
    found = {}
    for line in instructions(dockerfile).splitlines():
        words = line.split()
        if words[:1] not in (["COPY"], ["ADD"]) or not words[-1].startswith(SCRIPT_ROOT):
            continue
        modes = [w.split("=", 1)[1] for w in words[1:-1] if w.startswith("--chmod=")]
        if not modes or not re.fullmatch(r"[0-7]{3,4}", modes[0]) or not int(modes[0], 8) & 0o111:
            continue
        dest = words[-1]
        for src in (w for w in words[1:-1] if not w.startswith("--")):
            found[src] = Path(src).name if dest.endswith("/") else Path(dest).name
    return found


class WorkerScriptInterpretersTest(unittest.TestCase):
    def test_any_executable_mode_and_add_count_and_comments_do_not(self):
        sample = "\n".join([
            "COPY --chmod=0755 a/one.py /opt/kube-agents/scripts/x/",
            "COPY --chmod=0555 a/two.py /opt/kube-agents/scripts/x/",
            "ADD --chmod=755 a/three.py /opt/kube-agents/scripts/x/three.py",
            "COPY --chmod=0750 a/four.py \\",
            "     /opt/kube-agents/scripts/x/",
            "COPY --chmod=0644 a/lib.py /opt/kube-agents/scripts/x/",
            "COPY a/plain.py /opt/kube-agents/scripts/x/",
            "COPY --chmod=0755 a/elsewhere.py /usr/local/bin/",
            "# COPY --chmod=0755 a/commented.py /opt/kube-agents/scripts/x/",
        ])
        self.assertEqual(
            {"a/one.py": "one.py", "a/two.py": "two.py", "a/three.py": "three.py", "a/four.py": "four.py"},
            executable_copies(sample),
        )
        self.assertNotIn("sed -i", instructions("# RUN sed -i '1s|x|y|' one.py"))

    def test_there_are_script_entries_to_hold(self):
        # A parse that finds nothing would pass the test below vacuously.
        copies = executable_copies(WORKER_DOCKERFILE.read_text())
        self.assertGreaterEqual(len(copies), 4, copies)

    def test_every_executable_script_copy_names_its_interpreter_by_absolute_path(self):
        text = WORKER_DOCKERFILE.read_text()
        joined = instructions(text)
        for src, name in executable_copies(text).items():
            with self.subTest(script=src):
                self.assertTrue((REPO_ROOT / src).read_text().startswith(SOURCE_SHEBANG + "\n"), src)
                rewritten = f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' {name}" in joined
                checked = f"test \"$(head -n 1 {name})\" = '{IMAGE_SHEBANG}'" in joined
                looped = re.search(
                    r"for entry in [^;]*\b" + re.escape(name) + r"\b[^;]*; do "
                    + re.escape(f"sed -i '1s|^{SOURCE_SHEBANG}$|{IMAGE_SHEBANG}|' \"$entry\"")
                    + r".*?" + re.escape(f"test \"$(head -n 1 \"$entry\")\" = '{IMAGE_SHEBANG}'"),
                    joined,
                )
                self.assertTrue((rewritten and checked) or looped, f"{name} keeps its env line in the image")


if __name__ == "__main__":
    unittest.main()
