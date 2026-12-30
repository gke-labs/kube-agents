"""check_new_release_image_packages.sh: the advisory GHCR package check.

The script compares REQUIRED_RELEASE_IMAGES at a base commit with the
checkout's, probes GHCR's anonymous token endpoint for each name the checkout
adds, and reports a missing package as a GitHub Actions warning. It always
exits 0. These tests run it in a scratch repository holding the real release
scripts, with a fake curl that answers per package name.
"""

import pathlib
import shutil
import subprocess
import tempfile
import textwrap
import unittest

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = pathlib.Path("scripts") / "release" / "check_new_release_image_packages.sh"
_COMMON = pathlib.Path("scripts") / "release" / "common.sh"
_SOURCED = (
    _SCRIPT,
    _COMMON,
    pathlib.Path("scripts") / "installer" / "gke_dns_endpoint.sh",
)

# The fake curl prints the HTTP status the test assigns to the package named in
# the token URL's scope, or exits 7 (couldn't connect) for one it marks "down".
_FAKE_CURL = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    url="${@: -1}"
    name="${url#*repository:gke-labs/kube-agents/}"
    name="${name%%:pull*}"
    echo "${url}" >>"${FAKE_CURL_LOG}"
    code="$(sed -n "s/^${name}=//p" "${FAKE_CURL_CODES}")"
    if [ "${code}" = "down" ]; then
      exit 7
    fi
    printf '%s' "${code:-403}"
    """
)


class CheckNewReleaseImagePackagesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.repo = self.root / "repo"
        for rel in _SOURCED:
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(_REPO_ROOT / rel, dest)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text(_FAKE_CURL)
        curl.chmod(0o755)
        self.codes = self.root / "codes"
        self.codes.write_text("")
        self.log = self.root / "curl.log"
        self.log.write_text("")
        self._git("init", "-q", "-b", "main")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self.base = self._git("rev-parse", "HEAD").strip()

    def tearDown(self):
        self._tmp.cleanup()

    def _env(self):
        return get_isolated_test_env(
            overrides={
                "FAKE_CURL_CODES": str(self.codes),
                "FAKE_CURL_LOG": str(self.log),
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
            bin_dir=str(self.bin),
        )

    def _git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self._env(), check=True, capture_output=True, text=True
        ).stdout

    def _add_images(self, *names):
        common = self.repo / _COMMON
        text = common.read_text()
        opener = "export REQUIRED_RELEASE_IMAGES=(\n"
        self.assertIn(opener, text, "the list's opener moved; update this test")
        added = "".join(f'  "{n}"\n' for n in names)
        common.write_text(text.replace(opener, opener + added, 1))

    def _answer(self, **codes):
        self.codes.write_text("".join(f"{k.replace('_', '-')}={v}\n" for k, v in codes.items()))

    def _run(self, *args):
        result = subprocess.run(
            ["bash", str(self.repo / _SCRIPT), *args],
            check=False,
            cwd=self.repo,
            env=self._env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, f"advisory check exited {result.returncode}: {result.stderr}")
        return result.stdout

    def test_a_new_image_with_no_package_is_a_warning_naming_the_admin_steps(self):
        self._add_images("persona-new")
        self._answer(persona_new="403")
        out = self._run(self.base)
        self.assertIn("::warning title=GHCR package missing::ghcr.io/gke-labs/kube-agents/persona-new", out)
        for step in ("create the GHCR package", "make it public", "Manage Actions access"):
            self.assertIn(step, out)

    def test_a_new_image_whose_package_exists_passes_and_says_what_it_cannot_see(self):
        self._add_images("persona-new")
        self._answer(persona_new="200")
        out = self._run(self.base)
        self.assertNotIn("::warning", out)
        self.assertIn("persona-new: the package exists and is public", out)
        self.assertIn("cannot see", out)

    def test_only_the_names_the_change_adds_are_probed(self):
        self._add_images("persona-new", "persona-other")
        self._answer(persona_new="200", persona_other="403")
        out = self._run(self.base)
        self.assertEqual(self._probed(), ["persona-new", "persona-other"])
        self.assertIn("persona-other is a new release image with no public GHCR package", out)

    def test_an_outage_is_a_notice_not_a_warning(self):
        self._add_images("persona-new", "persona-rate-limited")
        self._answer(persona_new="down", persona_rate_limited="429")
        out = self._run(self.base)
        self.assertNotIn("::warning", out)
        self.assertEqual(out.count("could not be checked"), 2)

    def test_a_change_that_adds_no_image_probes_nothing(self):
        out = self._run(self.base)
        self.assertIn("adds no release image", out)
        self.assertEqual(self.log.read_text(), "")

    def test_no_base_commit_checks_nothing(self):
        self._add_images("persona-new")
        out = self._run()
        self.assertIn("No base commit", out)
        self.assertEqual(self.log.read_text(), "")

    def _probed(self):
        names = []
        for url in self.log.read_text().splitlines():
            if url:
                names.append(url.split("repository:gke-labs/kube-agents/", 1)[1].split(":pull", 1)[0])
        return sorted(names)

    def test_a_rename_probes_the_new_name_and_a_removal_probes_nothing(self):
        common = self.repo / _COMMON
        text = common.read_text()
        self.assertIn('  "kube-proxy"\n', text, "the fixture name moved; update this test")
        self.assertIn('  "platform-agent"\n', text, "the fixture name moved; update this test")
        text = text.replace('  "kube-proxy"\n', '  "kube-proxy-renamed"\n', 1)
        text = text.replace('  "platform-agent"\n', "", 1)
        common.write_text(text)
        self._answer(kube_proxy_renamed="200")
        self._run(self.base)
        self.assertEqual(self._probed(), ["kube-proxy-renamed"])

    def test_a_missing_package_is_also_written_to_the_run_summary(self):
        self._add_images("persona-new")
        self._answer(persona_new="403")
        summary = self.root / "summary.md"
        result = subprocess.run(
            ["bash", str(self.repo / _SCRIPT), self.base],
            check=False,
            cwd=self.repo,
            env={**self._env(), "GITHUB_STEP_SUMMARY": str(summary)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("persona-new is a new release image with no public GHCR package", summary.read_text())

    def test_an_unreadable_base_list_checks_nothing(self):
        self._add_images("persona-new")
        out = self._run("0" * 40)
        self.assertIn("::notice title=GHCR package check::could not read REQUIRED_RELEASE_IMAGES", out)
        self.assertEqual(self.log.read_text(), "")


if __name__ == "__main__":
    unittest.main()
