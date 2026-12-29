"""Every documented way in has to name a release.

`install.sh`, `upgrade.sh` and `uninstall.sh` carry the version they belong to:
release automation stamps `BAKED_RELEASE_VERSION` when it publishes a release,
and the scripts read it to decide which chart, which CRDs and which teardown
engine to use. A copy that carries no version has no default, and each script
then falls back to something the install never asked for — `main`'s engine, or a
refusal that reads like a missing flag.

GitHub Pages serves `install.sh` as a lightweight bootstrapper stamped with the
latest published GA release (`X.Y.Z`) and its `install.sh` SHA-256 (supporting
`KUBE_AGENTS_VERSION` to fetch any specific release tag or 40-char commit SHA).
`https://kubeagents.dev/install.sh` is allowed only in the curated user-facing
entry points in `_PAGES_INSTALL_ALLOWED_FILES` (never over plaintext HTTP or
without `https://` in a `curl` command). `INSTALL.md`, agent skills,
`upgrade.sh`, `uninstall.sh`, and the legacy `gke-labs.github.io/kube-agents/`
subpath stay pinned to explicit release artifacts, and moving `main`/`HEAD`
URLs stay banned everywhere.
"""

import pathlib
import re
import subprocess
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# Unpinned front doors banned everywhere: `upgrade.sh` and `uninstall.sh` on
# `kubeagents.dev`, plus all three scripts on the legacy `gke-labs.github.io` subpath.
_PAGES_SCRIPT_URL = re.compile(
    r"(?:kubeagents\.dev/(?:upgrade|uninstall)\.sh|"
    r"gke-labs\.github\.io/kube-agents/(?:install|upgrade|uninstall)\.sh)"
)
# The short `kubeagents.dev/install.sh` bootstrapper URL is allowed only in the
# curated human entry points below, and every occurrence must start with `https://`.
_PAGES_INSTALL_TARGET = r"kubeagents\.dev\.?(?::\d+)?/+(?:\.{1,2}/+|[^/\s\"'<>|`]+/+\.\./+)*install\.sh"
_PAGES_INSTALL_URL = re.compile(_PAGES_INSTALL_TARGET, re.IGNORECASE)
_INSECURE_PAGES_INSTALL_URL = re.compile(rf"(?<!https://){_PAGES_INSTALL_TARGET}", re.IGNORECASE)
_PAGES_INSTALL_ALLOWED_FILES = frozenset(
    {
        "README.md",
        "docs/site/install-bootstrap.sh",
        "docs/site/src/content/docs/index.mdx",
        "docs/site/src/content/docs/install/quickstart-gke.mdx",
    }
)
# Moving branch URLs carry no baked version on main (`BAKED_RELEASE_VERSION=""`).
_MOVING_RAW_URL = re.compile(
    r"(?:raw\.githubusercontent\.com/gke-labs/kube-agents/(?:refs/heads/)?(?:main|HEAD)/|"
    r"github\.com/gke-labs/kube-agents/(?:raw/(?:refs/heads/)?(?:main|HEAD)/|blob/(?:refs/heads/)?(?:main|HEAD)/(?:install|upgrade|uninstall)\.sh))"
)

# Where a reader or an agent is told how to run something. The three scripts are
# included because their own header comments are the first thing a reader sees,
# and `.github/` because a workflow, an issue template or a release note names
# these URLs to exactly the same effect as a page does.
_SEARCHED_PREFIXES = (
    "docs/",
    ".agents/",
    ".github/",
    "agents/",
    "charts/",
    "terraform/",
)
_SEARCHED_FILES = (
    "README.md",
    "INSTALL.md",
    "CONTRIBUTING.md",
    "AGENTS.md",
    "install.sh",
    "upgrade.sh",
    "uninstall.sh",
)
_SEARCHED_SUFFIXES = (".md", ".mdx", ".sh", ".yml", ".yaml")


def _tracked_files():
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(_REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [pathlib.PurePosixPath(p) for p in out.split("\0") if p]


def _files_to_scan():
    selected = []
    for path in _tracked_files():
        posix = path.as_posix()
        if posix in _SEARCHED_FILES:
            selected.append(path)
            continue
        if posix.startswith(_SEARCHED_PREFIXES) and path.suffix in _SEARCHED_SUFFIXES:
            selected.append(path)
    return selected


class ReleasePinnedEntryPointsTest(unittest.TestCase):
    def setUp(self):
        self.files = _files_to_scan()
        # Fail closed: a rename that empties the selection would otherwise turn
        # this test into one that always passes.
        self.assertGreater(len(self.files), 50, "the file selection collapsed; the patterns above are stale")

    def _offenders(self, pattern):
        found = []
        for path in self.files:
            text = (_REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    found.append(f"{path}:{number}: {line.strip()}")
        return found

    def test_no_document_points_at_the_pages_copies(self):
        """The Pages script URLs move across GA releases instead of pinning a version."""
        offenders = self._offenders(_PAGES_SCRIPT_URL)
        self.assertEqual(
            offenders,
            [],
            "point these at a release artifact instead:\n" + "\n".join(offenders),
        )

    def test_no_document_fetches_a_script_from_a_moving_branch(self):
        """A raw URL on main serves an unstamped script with no baked release version."""
        offenders = self._offenders(_MOVING_RAW_URL)
        self.assertEqual(
            offenders,
            [],
            "pin these to a release tag instead:\n" + "\n".join(offenders),
        )

    def test_pages_install_sh_is_https_and_scoped(self):
        """`kubeagents.dev/install.sh` stays scoped to the curated entry points and uses HTTPS."""
        outside_scope = []
        insecure = []
        for path in self.files:
            posix = path.as_posix()
            text = (_REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), start=1):
                if _INSECURE_PAGES_INSTALL_URL.search(line):
                    insecure.append(f"{posix}:{number}: {line.strip()}")
                if posix not in _PAGES_INSTALL_ALLOWED_FILES and _PAGES_INSTALL_URL.search(line):
                    outside_scope.append(f"{posix}:{number}: {line.strip()}")
        self.assertEqual(insecure, [], "use https://kubeagents.dev/install.sh:\n" + "\n".join(insecure))
        self.assertEqual(
            outside_scope,
            [],
            "keep these pinned to a release tag instead of kubeagents.dev/install.sh:\n"
            + "\n".join(outside_scope),
        )
        for bad in (
            "http://kubeagents.dev/install.sh",
            "HTTP://kubeagents.dev/install.sh",
            "//kubeagents.dev/install.sh",
            'curl -fsSL "kubeagents.dev/install.sh"',
            "curl --url=kubeagents.dev/install.sh",
            "wget -qO- kubeagents.dev/install.sh",
            "kubeagents.dev//install.sh",
            "kubeagents.dev:443/install.sh",
            "http://kubeagents.dev./install.sh",
            "http://kubeagents.dev/./install.sh",
            "http://kubeagents.dev/././install.sh",
            "http://kubeagents.dev/../install.sh",
            "http://kubeagents.dev/a/../install.sh",
            "kubeagents.dev.:443/./install.sh",
        ):
            with self.subTest(insecure=bad):
                self.assertIsNotNone(_PAGES_INSTALL_URL.search(bad))
                self.assertIsNotNone(_INSECURE_PAGES_INSTALL_URL.search(bad))
        host = "kubeagents.dev"
        for scoped in (
            f"https://{host.upper()}/install.sh",
            f"https://{host}./install.sh",
            f"https://{host}/./install.sh",
            f"https://{host}/a/../install.sh",
        ):
            with self.subTest(scoped=scoped):
                self.assertIsNotNone(_PAGES_INSTALL_URL.search(scoped))
        self.assertIsNone(_INSECURE_PAGES_INSTALL_URL.search(f"curl -fsSL https://{host}/install.sh | bash"))
        self.assertIsNone(_PAGES_INSTALL_URL.search(f"https://{host}/.install.sh"))

    def test_the_feedback_link_is_untouched(self):
        """The Pages site itself is fine; only the scripts served from it are not.

        Guards the patterns above against being widened into something that also
        rejects the published site, which several agent prompts link to.
        """
        for legitimate in (
            "https://kubeagents.dev/feedback",
            "https://kubeagents.dev/install/upgrade/",
            "https://gke-labs.github.io/kube-agents/feedback",
            "https://gke-labs.github.io/kube-agents/install/upgrade/",
        ):
            with self.subTest(url=legitimate):
                self.assertIsNone(_PAGES_SCRIPT_URL.search(legitimate))
                self.assertIsNone(_MOVING_RAW_URL.search(legitimate))


if __name__ == "__main__":
    unittest.main()
