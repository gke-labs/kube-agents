"""Unit tests for upgrade.sh validation and execution routines.

Tests pure numeric SemVer (X.Y.Z) references, 40-character commit SHAs,
piped stdin execution, and source ref alignment in upgrade.sh.
"""

import base64
import datetime
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

import yaml

from tests.testing.common import (
    INVALID_IMMUTABLE_REFS,
    TEAMS_BACKEND_RECORDED_REFUSAL,
    TEAMS_BACKEND_TERRAFORM_REFUSAL,
    UPGRADER_HELP_BANNER,
    VALID_IMMUTABLE_REFS,
    create_minimal_tools_bin,
    get_isolated_test_env,
    installer_report_env,
)
from tests.test_install_script import _HOST_TOOL_MARKER, _HOST_TOOL_PROBE
from tests.testing.release import (
    MOCK_RELEASE_BUNDLE_VERSION,
    create_mock_release_bundle_marker,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_UPGRADE_SH = _REPO_ROOT / "upgrade.sh"

# upgrade.sh's variable for its report file, a seam for tests, and the path a real
# run writes, which the upgrade skill and the site's upgrade page name.
_REPORT_FILE_ENV = "KUBE_AGENTS_UPGRADE_REPORT_FILE"
_REPORT_DEFAULT_FILE = "/tmp/kube-agents-upgrade-report.json"


# The start of what upgrade.sh's main prints when a tool that it needs is not
# on the PATH. A test whose PATH has no gcloud reads it as the sign that main
# went on to its tool check.
_TOOL_CHECK_REFUSAL = "Required CLI tool"
# A helm that prints its arguments. `helm_retag` pipes the values that retag_values kept into
# `helm upgrade --values -`, as real helm reads them. A stub that exits without
# reading leaves the writer a closed pipe when the writer is the later of the two
# to run: the writer gets SIGPIPE, and the function returns 141 under pipefail.
# So the stub reads stdin when it is asked to, as helm does, and only then.
_HELM_ECHO_STUB = """#!/usr/bin/env bash
case " $* " in *" --values - "*) cat >/dev/null ;; esac
echo "HELM:$*"
"""


class ReportFileTest(unittest.TestCase):
    def test_the_report_goes_to_the_documented_file_unless_a_test_names_another(self):
        """A real run writes the one file the docs name; only the variable
        moves it. Held by the source: a run of write_report with the variable
        unset would write that file."""
        source = _UPGRADE_SH.read_text()
        self.assertEqual(source.count(_REPORT_DEFAULT_FILE), 1, "the script names the report path in one place")
        self.assertEqual(
            source.count(f'  local report_file="${{{_REPORT_FILE_ENV}:-{_REPORT_DEFAULT_FILE}}}"\n'),
            1,
            "write_report takes the variable, then the documented path",
        )

    def test_write_report_writes_the_file_the_variable_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "report.json"
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\nwrite_report "PROBE" >/dev/null'],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={_REPORT_FILE_ENV: str(report)}),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(report.read_text())["status"], "PROBE")


class UpgradeScriptValidationTest(unittest.TestCase):
    def _run_upgrade_func(self, func_call, env=None, cwd=None):
        """Source upgrade.sh in test mode and run the given function call."""
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
{func_call}
"""
        full_env = get_isolated_test_env(overrides=env or {})
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(cwd or _REPO_ROOT),
        )

    def test_an_unhandled_failure_inside_a_substitution_prints_one_banner_from_the_parent(self):
        # The handler exits a subshell silently and the parent reports once
        # (#1798); command substitution does not inherit errexit, so the exit
        # is also what stops the probe at its failing step.
        proc = self._run_upgrade_func(
            'probe() { false; echo "NOT_REACHED_IN_PROBE"; }\n'
            'x="$(probe)"\n'
            'echo "NOT_REACHED x=[$x]"'
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertNotIn("NOT_REACHED", proc.stdout)
        self.assertEqual(proc.stderr.count("Upgrade error encountered"), 1, proc.stderr)
        self.assertIn(' in main (exit code 1): x="$(probe)"', proc.stderr)

    def _run_upgrade_main_without_host_tools(self, args):
        """main with no dry run, for a test of a refusal that comes before the
        tool check. If the refusal did not stop main, it would go on with the
        host's git to the check of the source ref, and past that check with the
        host's gcloud, kubectl and helm. The PATH has none of them, and the
        probe holds it."""
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        proc = self._run_upgrade_func(
            f"{_HOST_TOOL_PROBE}main {args}",
            env={"PATH": str(create_minimal_tools_bin(tools.name, exclude=("git",)))},
        )
        self.assertNotIn(_HOST_TOOL_MARKER, proc.stdout)
        return proc

    def test_drop_undeclared_values_is_refused_with_a_full_upgrade(self):
        """A full upgrade renders the release from install.env, so there are no recorded values to drop."""
        proc = self._run_upgrade_main_without_host_tools(
            "--drop-undeclared-values --upgrade-mode=full --image-tag=0.3.0 --non-interactive"
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("--drop-undeclared-values applies to --upgrade-mode=operator and harness", proc.stdout)

    def test_allow_node_pool_destroy_is_refused_outside_a_full_upgrade(self):
        """Only a full upgrade runs Terraform, so only it can destroy a node pool (#5824)."""
        for mode in ("harness", "operator"):
            with self.subTest(mode=mode):
                proc = self._run_upgrade_main_without_host_tools(
                    f"--allow-node-pool-destroy --upgrade-mode={mode} --image-tag=0.3.0 --non-interactive"
                )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("--allow-node-pool-destroy applies to --upgrade-mode=full", proc.stdout)

    def test_allow_node_pool_destroy_reaches_lifecycle_only_when_given(self):
        """run_lifecycle hands the confirmation to lifecycle.sh's guard_gvisor_pool_teardown."""
        with tempfile.TemporaryDirectory() as tmp:
            stub = pathlib.Path(tmp) / "lifecycle.sh"
            stub.write_text('#!/usr/bin/env bash\necho "ALLOW=${KUBEAGENTS_ALLOW_NODE_POOL_DESTROY:-unset}"\n')
            stub.chmod(0o755)
            for flag, want in (("false", "ALLOW=unset"), ("true", "ALLOW=true")):
                with self.subTest(flag=flag):
                    proc = self._run_upgrade_func(
                        f'PARAM_ALLOW_NODE_POOL_DESTROY={flag}; DEFAULT_KUBE_AGENTS_STATE_BUCKET=b; tf_state_prefix() {{ echo p; }}; '
                        f'unset KUBEAGENTS_ALLOW_NODE_POOL_DESTROY; run_lifecycle "{tmp}" apply'
                    )
                    self.assertIn(want, proc.stdout, proc.stderr)

    def test_validate_immutable_ref_accepts_valid_refs(self):
        for ref in VALID_IMMUTABLE_REFS:
            with self.subTest(ref=ref):
                cmd = f'validate_immutable_ref "{ref}"'
                proc = self._run_upgrade_func(cmd)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"upgrade.sh: expected ref '{ref}' to be valid, stderr: {proc.stderr}",
                )

    def test_validate_immutable_ref_rejects_invalid_refs(self):
        for ref in INVALID_IMMUTABLE_REFS:
            with self.subTest(ref=ref):
                cmd = f'validate_immutable_ref "{ref}"'
                proc = self._run_upgrade_func(cmd)
                self.assertNotEqual(
                    proc.returncode,
                    0,
                    f"upgrade.sh: expected ref '{ref}' to be rejected",
                )

    def test_piped_stdin_executes_main(self):
        """Ensures piped curl | bash invocations execute main and do not exit early."""
        upgrade_script_content = _UPGRADE_SH.read_text()
        with tempfile.TemporaryDirectory(prefix="upgrade-piped-help-") as tmp:
            proc = subprocess.run(
                ["bash", "-s", "--", "--help"],
                input=upgrade_script_content,
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_LOCK_FILE": str(pathlib.Path(tmp) / "upgrade.lock")}
                ),
                cwd=str(_REPO_ROOT),
            )
        self.assertEqual(proc.returncode, 0, f"Piped execution failed: {proc.stderr}")
        self.assertIn(UPGRADER_HELP_BANNER, proc.stdout)

    def test_verify_local_source_ref_accepts_baked_release_in_non_git_dir(self):
        """Verifies verify_local_source_ref succeeds for unpacked release archive without Git repository."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="unpacked-upgrade-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.2.0"
            archive_dir.mkdir(parents=True)

            cmd = f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{archive_dir}" "0.2.0"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Verified upgrade sources match baked official release 0.2.0", proc.stdout)

    def test_verify_local_source_ref_accepts_release_bundle_marker_in_non_git_dir(self):
        """Verifies verify_local_source_ref in upgrade.sh logs bundle provenance attribution when .release-bundle matches baked version."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="unpacked-upgrade-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
            create_mock_release_bundle_marker(archive_dir)

            cmd = f'BAKED_RELEASE_VERSION="{MOCK_RELEASE_BUNDLE_VERSION}"; verify_local_source_ref "{archive_dir}" "{MOCK_RELEASE_BUNDLE_VERSION}"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"Verified upgrade sources match official release bundle {MOCK_RELEASE_BUNDLE_VERSION}", proc.stdout)

    def test_verify_local_source_ref_rejects_unbaked_release_bundle_marker_in_non_git_dir(self):
        """Verifies .release-bundle marker cannot bypass unversioned source directory rejection in upgrade.sh when baked version is empty."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="unpacked-unbaked-upgrade-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
            create_mock_release_bundle_marker(archive_dir)

            cmd = f'BAKED_RELEASE_VERSION=""; verify_local_source_ref "{archive_dir}" "{MOCK_RELEASE_BUNDLE_VERSION}"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Refusing to upgrade from an unversioned source directory", proc.stdout)

    def test_verify_local_source_ref_rejects_a_bundle_of_another_release(self):
        """A piped release script carries its own baked version wherever it runs.

        Standing in an unpacked 0.5.0 bundle and piping the 0.6.0 one-liner used
        to fall through matches_release_bundle_ref into "match baked official
        release 0.6.0", and then applied the old tree's Terraform and charts at
        the new tag. The directory says which release it is; that wins.
        """
        import tempfile

        with tempfile.TemporaryDirectory(prefix="unpacked-older-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            create_mock_release_bundle_marker(archive_dir, version="0.5.0")

            cmd = f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_verify_local_source_ref_rejects_a_stale_tree_carrying_no_marker(self):
        """The marker is one way a tree names its release, not the only one.

        A copy of a bundle with .release-bundle removed, or a bundle from a
        release predating the marker, still carries the version the packager
        stamps into every root script. Keying the refusal on the marker alone
        let exactly those trees through with a green "verified".
        """
        import tempfile

        with tempfile.TemporaryDirectory(prefix="unmarked-older-tree-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / "upgrade.sh").write_text('#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n')

            cmd = f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_verify_local_source_ref_rejects_a_tree_whose_own_upgrade_sh_was_replaced(self):
        """The stamp cannot be read from the file the operator just downloaded.

        `curl -o upgrade.sh …/0.6.0/upgrade.sh && ./upgrade.sh` inside an
        unpacked 0.5.0 tree overwrites the one root script the marker-less
        fallback used to consult, so the tree reported 0.6.0 and its 0.5.0
        Terraform, charts and CRDs were applied at the 0.6.0 tag. The packager
        stamps install.sh and uninstall.sh with the same version and neither is
        in the way of that download, so they answer for the tree.
        """
        import tempfile

        with tempfile.TemporaryDirectory(prefix="overwritten-upgrade-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            for sibling in ("install.sh", "uninstall.sh"):
                (archive_dir / sibling).write_text(
                    '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n'
                )
            # What the download left behind: the tree's upgrade.sh now names the
            # release the operator asked for, not the release the tree is.
            (archive_dir / "upgrade.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.6.0"\n'
            )

            cmd = f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_release_version_of_source_tree_skips_an_unstamped_sibling(self):
        """An empty BAKED_RELEASE_VERSION is the plain repository content, not
        an answer, so the search keeps going rather than stopping at it."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="partly-stamped-tree-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / "install.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION=""\n'
            )
            (archive_dir / "uninstall.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n'
            )

            cmd = f'release_version_of_source_tree "{archive_dir}"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "0.5.0")

    def test_verify_local_source_ref_accepts_a_marker_that_names_only_the_tag(self):
        """deploy/release-versioning.md promises a match on version *or* tag.

        Requiring version= before tag= was consulted turned a marker naming the
        requested release into a refusal of it.
        """
        import tempfile

        with tempfile.TemporaryDirectory(prefix="tag-only-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.6.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / ".release-bundle").write_text("name=kube-agents\ntag=0.6.0\n")

            cmd = f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            proc = self._run_upgrade_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("official release bundle 0.6.0", proc.stdout)

    def test_verify_local_source_ref_in_git_worktree_enforces_git_alignment(self):
        """Verifies verify_local_source_ref in upgrade.sh enforces clean git status in real git checkouts."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="git-upgrade-repo-") as repo_dir:
            repo_path = pathlib.Path(repo_dir)
            subprocess.run(["git", "init"], cwd=str(repo_path), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_path), check=True)
            (repo_path / "file.txt").write_text("initial\n")
            subprocess.run(["git", "add", "file.txt"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "tag", "0.2.0"], cwd=str(repo_path), check=True)

            # Make checkout dirty
            (repo_path / "file.txt").write_text("dirty uncommitted change\n")

            cmd = f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"'
            proc = self._run_upgrade_func(cmd, cwd=repo_path)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("dirty checkout", proc.stdout)

    def _release_line_checkout(self, temp_dir):
        """A kube-agents checkout shaped like a release line: release 0.2.0 stamped on A,
        a backport B on it, and an unrelated commit U descending from neither."""
        repo_path = pathlib.Path(temp_dir)
        git = lambda *args: subprocess.run(["git", *args], cwd=str(repo_path), check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        git("config", "commit.gpgsign", "false")
        (repo_path / "scripts" / "installer").mkdir(parents=True)
        (repo_path / "scripts" / "installer" / "installer_common.sh").write_text("# marker\n")
        (repo_path / "upgrade.sh").write_text('BAKED_RELEASE_VERSION="0.2.0"\n')
        git("add", ".")
        git("commit", "-q", "-m", "chore(release): stamp release version 0.2.0")
        stamp = git("rev-parse", "HEAD")
        git("tag", "0.2.0", stamp)
        git("switch", "-q", "-c", "release/0.2")
        (repo_path / "backport.txt").write_text("fix\n")
        git("add", "backport.txt")
        git("commit", "-q", "-m", "fix: backport")
        backport = git("rev-parse", "HEAD")
        git("switch", "-q", "--orphan", "elsewhere")
        (repo_path / "other.txt").write_text("x\n")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: unrelated")
        unrelated = git("rev-parse", "HEAD")
        git("switch", "-q", "release/0.2")
        return repo_path, git, stamp, backport, unrelated

    def test_a_release_line_checkout_past_its_stamp_takes_the_baked_default_back(self):
        """The backport's upgrade.sh carries the previous release's baked version. A run
        from it asks for --image-tag, naming the line and the commit's own SHA, rather
        than upgrading to the previous release's images under the backport's engine; an
        explicit tag is not a default and stays. The stamp's own commit and an unrelated
        commit keep the baked default, and the unrelated one is refused downstream."""
        with tempfile.TemporaryDirectory(prefix="release-line-upgrade-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            probe = (
                'BAKED_RELEASE_VERSION="0.2.0"; PARAM_IMAGE_TAG="0.2.0"; IMAGE_TAG_DEFAULTED_FROM_BAKED="{defaulted}"; '
                'drop_baked_default_on_a_line_checkout_past_it "{repo}"; echo "tag=[$PARAM_IMAGE_TAG] dropped=$(baked_default_was_dropped && echo true || echo false)"'
            )

            past = self._run_upgrade_func(probe.format(defaulted="true", repo=repo_path), cwd=repo_path)
            self.assertEqual(past.returncode, 0, past.stderr)
            self.assertIn("tag=[] dropped=true", past.stdout)
            self.assertIn("release line 0.2 at " + backport[:7], past.stdout)
            self.assertIn("1 commit(s) past release 0.2.0", past.stdout)
            self.assertIn(f"--image-tag {backport}", past.stdout)

            explicit = self._run_upgrade_func(probe.format(defaulted="false", repo=repo_path), cwd=repo_path)
            self.assertIn("tag=[0.2.0] dropped=false", explicit.stdout, "an explicit --image-tag is not a default")
            # Through parse_args, which is what clears the flag: the flag is computed at
            # load, before the flags are read, and --image-tag has to undo it.
            for form in ("--image-tag {sha}", "--image-tag={sha}"):
                with self.subTest(form=form):
                    parsed = self._run_upgrade_func(
                        'BAKED_RELEASE_VERSION="0.2.0"; PARAM_IMAGE_TAG="0.2.0"; IMAGE_TAG_DEFAULTED_FROM_BAKED="true"; '
                        f'parse_args {form.format(sha=backport)}; drop_baked_default_on_a_line_checkout_past_it "{repo_path}"; '
                        'echo "tag=[$PARAM_IMAGE_TAG] dropped=$(baked_default_was_dropped && echo true || echo false)"',
                        cwd=repo_path,
                    )
                    self.assertEqual(parsed.returncode, 0, parsed.stderr)
                    self.assertIn(f"tag=[{backport}] dropped=false", parsed.stdout)

            git("switch", "-q", "--detach", stamp)
            at_stamp = self._run_upgrade_func(probe.format(defaulted="true", repo=repo_path), cwd=repo_path)
            self.assertIn("tag=[0.2.0]", at_stamp.stdout)
            self.assertNotIn("release line", at_stamp.stdout)

            git("switch", "-q", "--detach", unrelated)
            off = self._run_upgrade_func(probe.format(defaulted="true", repo=repo_path), cwd=repo_path)
            self.assertIn("tag=[0.2.0]", off.stdout)
            refused = self._run_upgrade_func(f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"', cwd=repo_path)
            self.assertNotEqual(refused.returncode, 0)
            # The orphan tree carries no stamped script, so no recognition hint at all.
            self.assertNotIn("release line", refused.stdout + refused.stderr)
            self.assertNotIn("git fetch", refused.stdout + refused.stderr)

            # On the line, with the tag present, the repository's upgrade.sh is the one
            # running rather than the fixture's own: the hint names that, not a fetch.
            git("switch", "-q", "release/0.2")
            piped = self._run_upgrade_func(f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"', cwd=repo_path)
            self.assertNotEqual(piped.returncode, 0)
            self.assertIn("run its own ./upgrade.sh", piped.stdout + piped.stderr)
            self.assertNotIn("git fetch", piped.stdout + piped.stderr)

    def _run_fixture_upgrade_func(self, repo_path, func_call, env=None):
        """Source the fixture's own stamped copy of this branch's upgrade.sh and call a
        function, so script_checkout_dir names the fixture."""
        text = _UPGRADE_SH.read_text().replace('BAKED_RELEASE_VERSION=""', 'BAKED_RELEASE_VERSION="0.2.0"', 1)
        (repo_path / "upgrade.sh").write_text(text)
        return subprocess.run(
            ["bash", "-c", f"KUBE_AGENTS_SOURCE_ONLY=true source ./upgrade.sh; {func_call}"],
            cwd=str(repo_path), capture_output=True, text=True, env=get_isolated_test_env(overrides=env or {}),
        )

    def _run_fixture_upgrade_main(self, repo_path, args):
        """main from the fixture's own stamped copy: the load-time flag, the drop's wiring
        and the exit arms, as an operator's run.

        One call has no dry run, so the PATH has the basic shell tools and
        git, which the tag block asks, and no gcloud, kubectl or helm: a main
        that goes past the tag block stops at its tool check on each host. No
        pointer to an install.env, which main would judge before that check."""
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        return self._run_fixture_upgrade_func(
            repo_path,
            f"main {args}",
            env={"PATH": str(create_minimal_tools_bin(tools.name)), "KUBE_AGENTS_INSTALL_ENV": ""},
        )

    def test_main_from_a_release_line_checkout_past_its_stamp_asks_for_the_tag(self):
        """The composed path: the stamped copy computes the baked default at load, main
        takes it back on this checkout and exits naming the line checkout, an explicit
        --image-tag is kept, and a --plan is told what it reads instead of what to pass."""
        with tempfile.TemporaryDirectory(prefix="release-line-upgrade-main-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)

            asks = self._run_fixture_upgrade_main(repo_path, "--non-interactive --dry-run")
            self.assertNotEqual(asks.returncode, 0)
            self.assertIn("release line 0.2 at " + backport[:7], asks.stdout)
            self.assertIn("--image-tag is required from a release-line checkout past its release", asks.stdout + asks.stderr)
            self.assertNotIn("carries no baked release version", asks.stdout + asks.stderr)
            self.assertNotIn("mismatch", asks.stdout + asks.stderr)

            # --dry-run with --plan is refused just past the tag block and before the
            # tool checks, so that refusal is the environment-independent proof that
            # the run left the tag block with the tag it was given.
            past_the_block = "--dry-run and --plan are different previews"
            explicit = self._run_fixture_upgrade_main(repo_path, f"--non-interactive --dry-run --plan --image-tag={backport}")
            self.assertNotIn("release line 0.2 at", explicit.stdout)
            self.assertNotIn("--image-tag is required", explicit.stdout + explicit.stderr)
            self.assertIn(past_the_block, explicit.stdout + explicit.stderr)

            # Asked for the release by name from the backport, with the checkout's own script
            # running: refused, and told what the checkout is rather than that it is unrelated.
            named = self._run_fixture_upgrade_func(repo_path, 'verify_local_source_ref "." "0.2.0"')
            self.assertNotEqual(named.returncode, 0)
            self.assertIn("Source/image version mismatch", named.stdout + named.stderr)
            self.assertIn(f"release line 0.2 at {backport[:7]}, 1 commit(s) past release 0.2.0", named.stdout + named.stderr)
            self.assertIn(f"--image-tag {backport}", named.stdout + named.stderr)
            self.assertNotIn("neither that release's commit", named.stdout + named.stderr)

            plan = self._run_fixture_upgrade_main(repo_path, "--non-interactive --plan")
            # No dry run: with the tools on the PATH this run goes on to its sources.
            self.assertIn(f"{_TOOL_CHECK_REFUSAL} 'gcloud' is not installed", plan.stdout + plan.stderr)
            self.assertIn("release line 0.2 at", plan.stdout)
            self.assertIn("reads the tag the install already serves", plan.stdout)
            self.assertNotIn("pass --image-tag", plan.stdout)
            self.assertIn("the plan will use the tag this install is already running", plan.stdout)

            git("switch", "-q", "--detach", stamp)
            at_stamp = self._run_fixture_upgrade_main(repo_path, "--non-interactive --dry-run --plan")
            self.assertNotIn("release line", at_stamp.stdout)
            self.assertNotIn("the plan will use the tag this install is already running", at_stamp.stdout, "the baked target stands")
            self.assertIn(past_the_block, at_stamp.stdout + at_stamp.stderr)

    def test_a_missing_release_tag_is_named_by_the_source_check(self):
        """A line checkout that never fetched the release's tag cannot be recognised; the
        refusal says the scripts carry a release whose tag the checkout lacks, and what to do."""
        with tempfile.TemporaryDirectory(prefix="release-line-upgrade-tagless-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            git("tag", "-d", "0.2.0")
            proc = self._run_upgrade_func(f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"', cwd=repo_path)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("git fetch --tags", proc.stdout + proc.stderr)
            self.assertNotIn("--unshallow", proc.stdout + proc.stderr)
            self.assertIn(f"--image-tag {backport}", proc.stdout + proc.stderr)
            # A shallow clone of the line with the tag fetched: the mismatch names the
            # shallow history, which `git fetch --tags` alone did not mend.
            shallow = pathlib.Path(temp_dir) / "shallow"
            git("tag", "0.2.0", stamp)
            subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "release/0.2", f"file://{repo_path}", str(shallow)], check=True)
            subprocess.run(["git", "fetch", "-q", "--tags", "origin"], cwd=str(shallow), check=True)
            mismatch = self._run_upgrade_func(f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{shallow}" "0.2.0"', cwd=shallow)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("Source/image version mismatch", mismatch.stdout + mismatch.stderr)
            self.assertIn("git fetch --unshallow", mismatch.stdout + mismatch.stderr)
            # A tree whose own scripts do not carry the version is not told to fetch:
            # the running script's release is not this checkout's.
            git("tag", "-d", "0.2.0")
            (repo_path / "upgrade.sh").write_text('BAKED_RELEASE_VERSION=""\n')
            other = self._run_upgrade_func(f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"', cwd=repo_path)
            self.assertNotEqual(other.returncode, 0)
            self.assertIn("is not present in the current checkout", other.stdout + other.stderr)
            self.assertNotIn("release line", other.stdout + other.stderr)
            self.assertNotIn("git fetch --tags", other.stdout + other.stderr)

    def test_script_checkout_dir_names_the_checkout_the_script_runs_from(self):
        """Empty for a body sourced from no file in a checkout; the checkout when upgrade.sh
        is run from one. The marker, not the directory name, is what makes it a checkout."""
        with tempfile.TemporaryDirectory(prefix="script-checkout-dir-") as temp_dir:
            repo_path, _, _, _, _ = self._release_line_checkout(temp_dir)
            shutil.copy(_UPGRADE_SH, repo_path / "upgrade.sh")
            proc = subprocess.run(
                ["bash", "-c", 'KUBE_AGENTS_SOURCE_ONLY=true source ./upgrade.sh; script_checkout_dir'],
                cwd=str(repo_path), capture_output=True, text=True, env=get_isolated_test_env(),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(pathlib.Path(proc.stdout.strip()).resolve(), repo_path.resolve())
            (repo_path / "scripts" / "installer" / "installer_common.sh").unlink()
            proc = subprocess.run(
                ["bash", "-c", 'KUBE_AGENTS_SOURCE_ONLY=true source ./upgrade.sh; script_checkout_dir'],
                cwd=str(repo_path), capture_output=True, text=True, env=get_isolated_test_env(),
            )
            self.assertEqual(proc.stdout.strip(), "")

    def test_a_plan_previews_a_dirty_checkout_instead_of_refusing_it(self):
        """--plan says it changes nothing, so a stray edit is something to report, not refuse.

        Previews reuse the install checkout once it is at the ref — the steady
        state after any successful upgrade — so refusing here would take the
        drift report away from the one command that answers "what have I
        edited". verify_local_source_clean already warns both previews.
        """
        import tempfile

        with tempfile.TemporaryDirectory(prefix="git-upgrade-plan-dirty-") as repo_dir:
            repo_path = pathlib.Path(repo_dir)
            subprocess.run(["git", "init"], cwd=str(repo_path), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_path), check=True)
            (repo_path / "file.txt").write_text("initial\n")
            subprocess.run(["git", "add", "file.txt"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "tag", "0.2.0"], cwd=str(repo_path), check=True)
            (repo_path / "file.txt").write_text("a hand edit the operator wants to see planned\n")

            cmd = (
                'BAKED_RELEASE_VERSION="0.2.0"; PARAM_PLAN="true"; '
                f'verify_local_source_ref "{repo_path}" "0.2.0"'
            )
            proc = self._run_upgrade_func(cmd, cwd=repo_path)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("preview is using uncommitted source changes", proc.stdout)
            self.assertNotIn("Refusing", proc.stdout)


class UpgradeRunContractTest(unittest.TestCase):
    """Properties of the run main() performs, checked against the script source."""

    def test_health_verification_covers_the_pods_that_run_the_commands(self):
        """A healthy gateway is not a working install.

        The agent executes nothing in its own pod: shell commands go to the
        sandbox StatefulSet over ssh and credentialed ones through the proxy.
        Step 5 verified the gateway alone, so an upgrade that left either of
        those unready still printed "verified healthy" -- and the symptom
        arrives later, as an agent that cannot run kubectl.
        """
        source = _UPGRADE_SH.read_text()
        # Spelled through installer_common.sh's chart-contract constants, so the
        # constant's value is checked too: a renamed constant that no longer
        # holds the object's name would otherwise still pass.
        common = (_REPO_ROOT / "scripts" / "installer" / "installer_common.sh").read_text()
        for kind, constant, name in (
            ("statefulset", "PLATFORM_AGENT_SHELL_STATEFULSET", "platform-agent-shell"),
            ("deployment", "PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT", "platform-agent-credential-proxy"),
        ):
            with self.subTest(target=f"{kind}/{name}"):
                self.assertIn(f'readonly {constant}="{name}"', common)
                self.assertIn(f'kubectl rollout status "{kind}/${{{constant}}}"', source)

    def test_the_coordinate_overrides_reach_the_environment(self):
        """--gcp-project-id/--gke-cluster-name/--gcp-region have to travel: the
        exports are what the credentials fetch, the tfvars generator and the
        helm release all read, and nothing else carries them."""
        source = _UPGRADE_SH.read_text()
        for var in ("PROJECT_ID", "CLUSTER_NAME", "REGION"):
            with self.subTest(var=var):
                self.assertIn(f'export {var}="$target_', source)

    def test_the_upgrade_clearing_list_is_the_three_coordinates(self):
        """What upgrade.sh does not clear is a sentence install.sh prints.

        install.sh's unrecorded-value guard tells the operator that a key their
        install.env does not record still reaches the next upgrade from the
        shell that exports it. That is only true because upgrade.sh clears the
        three coordinates and nothing else before sourcing the file: add
        ENABLE_DRIFT_DETECTOR to this line and the guard is announcing a route
        that no longer exists, with no other test in either suite noticing.
        """
        clears = [
            line.strip()
            for line in _UPGRADE_SH.read_text().splitlines()
            if line.strip().startswith("unset ")
        ]
        self.assertIn("unset PROJECT_ID CLUSTER_NAME REGION", clears)
        for line in clears:
            with self.subTest(line=line):
                self.assertNotIn("ENABLE_DRIFT_DETECTOR", line)
                self.assertNotIn("TF_VAR_enable_drift", line)

    def test_the_generator_call_asks_for_a_memory_answer(self):
        """upgrade.sh's half of the Hindsight guard.

        When the generator cannot tell whether the cluster runs the Hindsight
        memory store and nothing named a memory mode, it refuses only for
        callers that opt in through KUBE_AGENTS_REQUIRE_MEMORY_ANSWER; without
        it, it takes the warn-and-continue arm that uninstall.sh wants and
        writes memory_provider = "multiuser_memory". An upgrade then applies
        that, and a --plan renders the same tfvars for the apply that follows
        it — so a `full` upgrade of an install whose install.env carries no
        MEMORY, against a cluster kubectl cannot read, would plan the database
        away.

        Nothing else in this file would notice its loss. No whole-run test
        reaches the generator: --dry-run runs exit at the preview above it,
        --plan runs stop on the coordinate conflict, and the real runs are
        driven with a failing gcloud and stop at the credentials fetch. The
        snapshot test matches the bare `write_tfvars_from_state …` line, which
        a deleted continuation line above it does not affect. The CI matrix's
        upgrade step is --dry-run only.

        Enumerated rather than matched as a substring, for the reason the
        install.sh version of this test gives: a substring is satisfied by one
        call site while a second walks into the default.
        """
        lines = _UPGRADE_SH.read_text().splitlines()
        call_sites, unguarded = [], []
        for index, line in enumerate(lines):
            code_line = line.split("#", 1)[0].strip()
            if not re.search(r"\bwrite_tfvars_from_state\b", code_line) or code_line.startswith("write_tfvars_from_state()"):
                continue
            # Collect the `VAR=value \` continuation lines the call hangs off,
            # plus the call line itself for single-line `VAR=value fn ...`.
            prefix, back = [line], index - 1
            while back >= 0 and lines[back].rstrip().endswith("\\"):
                prefix.append(lines[back])
                back -= 1
            # Named by the function it sits in, not by a line number an edit
            # anywhere above would move.
            enclosing = next(
                (
                    lines[up][: lines[up].index("()")]
                    for up in range(index, -1, -1)
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\(\) \{$", lines[up])
                ),
                f"<top level, line {index + 1}>",
            )
            call_sites.append(enclosing)
            if "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true" not in "\n".join(prefix):
                unguarded.append(enclosing)

        self.assertEqual(
            call_sites,
            ["main"],
            "upgrade.sh gained or lost a tfvars generator call site",
        )
        self.assertEqual(
            unguarded,
            [],
            "a generator call in upgrade.sh lost the memory opt-in; every upgrade "
            "applies, and --plan renders the same tfvars, so none of them may fall "
            "through to multiuser_memory when the cluster could not be asked",
        )

    def test_the_apply_gate_sits_after_every_refusal_in_its_arm(self):
        """UPGRADE_APPLY_STARTED is what keeps cleanup() from putting an adopted
        checkout back, so a run that raises it and then refuses strands someone
        else's clone on this run's ref. Both previews exit before the mode
        dispatch, but refusals do not stop there: full still runs the scope check,
        the minter/KMS guard and the service-account 409 check, operator and
        harness still read the release's values to re-tag it, and operator and
        full then run the CRD step's spec.mode pin, whose read can refuse. So the
        gate cannot be raised once above the `case`; each arm has to raise it on
        its own, after its last refusal and before its first write of the new
        release.

        A refusing run cannot observe this -- the refusal is all it produces,
        whichever side of it the flag was set on -- so the placement is pinned
        against the source text instead.
        """
        source = _UPGRADE_SH.read_text()
        gate = 'UPGRADE_APPLY_STARTED="true"'
        self.assertEqual(
            source.count(gate),
            3,
            f"one assignment per mode arm expected, found {source.count(gate)}",
        )

        plan_exit = 'exit "$plan_status"'
        self.assertIn(plan_exit, source)
        dispatch_at = source.index('case "$PARAM_UPGRADE_MODE" in', source.index(plan_exit))
        self.assertEqual(
            source[:dispatch_at].count(gate),
            0,
            "the gate is raised before the mode dispatch, where two arms can still refuse",
        )

        # Anchored to the start of a command line: every arm explains itself in
        # a comment first, and those comments name the very commands this test
        # orders the gate against.
        def command(literal):
            return "\n      " + literal

        # Inside its declare -F guard, one level further in.
        pin = "  pin_unset_platform_agent_mode || exit 1"
        # The Teams backend checks, each inside its declare -F guard too.
        teams_recorded = (
            '  refuse_teams_backend_hermes_in_recorded_values "$KUBE_AGENTS_HELM_RELEASE" "$RETAG_VALUES_JSON" || exit 1'
        )
        teams_terraform = (
            "  if ! refuse_teams_backend_hermes_in_terraform_values run_lifecycle "
            '"${repo_dir}/${KUBE_AGENTS_COMPOSITION_DIR}"; then'
        )
        for mode, refusals, first_write in (
            ("operator", ('retag_values "$KUBE_AGENTS_HELM_RELEASE"', teams_recorded, pin), "apply_crd_upgrades"),
            (
                "harness",
                (teams_recorded, 'harness_retag_keys "$RETAG_VALUES_JSON"'),
                'helm_retag "${HARNESS_RETAG_KEYS[@]}"',
            ),
            ("full", ("check_service_account_ownership || exit 1", teams_terraform, pin), "apply_crd_upgrades"),
        ):
            with self.subTest(mode=mode):
                opener = f"\n    {mode})\n"
                self.assertIn(opener, source[dispatch_at:], f"no {mode} arm in the dispatch")
                arm_at = source.index(opener, dispatch_at)
                arm = source[arm_at : source.index("\n      ;;\n", arm_at)]
                self.assertIn(
                    command(gate), arm, f"{mode} never raises the gate ({len(arm)} chars read)"
                )
                self.assertIn(
                    command(first_write),
                    arm,
                    f"{mode}'s first write has moved out of its arm ({len(arm)} chars read)",
                )
                self.assertLess(
                    arm.index(command(gate)),
                    arm.index(command(first_write)),
                    f"{mode} writes to the cluster before raising the gate, so a failure there "
                    "would restore a checkout the run had already started applying",
                )
                for refusal in refusals:
                    self.assertIn(
                        command(refusal),
                        arm,
                        f"{mode}'s refusal {refusal.strip()!r} has moved out of its arm ({len(arm)} chars read)",
                    )
                    self.assertLess(
                        arm.index(command(refusal)),
                        arm.index(command(gate)),
                        f"{mode} raises the gate before {refusal.strip()!r}, so refusing there "
                        "would leave the adopted checkout detached",
                    )
                # In the order listed: the Teams backend check reads only, and
                # the pin behind it patches each PlatformAgent with no spec.mode.
                positions = [arm.index(command(refusal)) for refusal in refusals]
                self.assertEqual(
                    positions,
                    sorted(positions),
                    f"{mode}'s refusals are not in the order listed, so a refused Teams backend "
                    "could come after the spec.mode patch",
                )

    def test_tfvars_generation_is_snapshotted_before_writing(self):
        """write_tfvars_from_state runs before full's and harness's refusals, so main() must snapshot first while still regenerating tfvars across all modes so the next full apply agrees with the release."""
        source = _UPGRADE_SH.read_text()
        # main() names the path once, so the snapshot and the write cannot
        # drift onto different files.
        path = 'local tfvars_file="${repo_dir}/terraform/examples/full-install/terraform.tfvars"'
        snap = 'snapshot_moved_checkout_tfvars "$tfvars_file"'
        write = 'write_tfvars_from_state "$tfvars_file" "$PARAM_IMAGE_TAG"'
        dispatch = 'case "$PARAM_UPGRADE_MODE" in'
        self.assertEqual(source.count(path), 1)
        self.assertIn(snap, source)
        self.assertIn(write, source)
        self.assertLess(source.index(path), source.index(snap))
        self.assertLess(source.index(snap), source.index(write))
        # Two `case "$PARAM_UPGRADE_MODE"` blocks: parse-time validation, then
        # the dispatch into the mode arms. The write has to come before the
        # second so every mode regenerates. Searching for the dispatch from the
        # write's own index, as this used to, finds a later match by
        # construction and could never fail.
        self.assertEqual(source.count(dispatch), 2, "expected the validation case and the mode dispatch")
        mode_dispatch = source.rindex(dispatch)
        self.assertNotIn(
            "Unsupported upgrade mode",
            source[mode_dispatch:mode_dispatch + 400],
            "the last mode case is the validation block, not the dispatch",
        )
        self.assertLess(source.index(write), mode_dispatch)


class DirtyCheckoutRefusalTest(unittest.TestCase):
    """A tagless upgrade still applies this checkout to a live install.

    `--image-tag` makes three refusals possible at once, and only the middle one
    — does HEAD match the requested ref — actually needs a tag. Gating the whole
    set on the tag's presence would let `--keep-image-tag` carry uncommitted
    edits to `terraform/` or `charts/` into a real `terraform apply`: an install
    running a composition that exists in no commit and that nobody can diff.
    """

    def _run(self, func_call, env=None, cwd=None):
        setup = (f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                 f"{func_call}\n")
        return subprocess.run(
            ["bash", "-c", setup], capture_output=True, text=True,
            env=get_isolated_test_env(overrides=env), cwd=str(cwd or _REPO_ROOT),
        )

    def _repo(self, tmp, dirty):
        """A real git checkout, clean or with a tracked file modified."""
        subprocess.run(["git", "init", "-q", tmp], check=True)
        for cmd in (["config", "user.email", "t@example.com"],
                    ["config", "user.name", "T"]):
            subprocess.run(["git", "-C", tmp, *cmd], check=True)
        target = os.path.join(tmp, "main.tf")
        with open(target, "w") as handle:
            handle.write("# committed\n")
        subprocess.run(["git", "-C", tmp, "add", "."], check=True)
        subprocess.run(["git", "-C", tmp, "commit", "-qm", "init"], check=True)
        if dirty:
            with open(target, "a") as handle:
                handle.write("# uncommitted local edit\n")
        return tmp

    def test_a_dirty_checkout_is_refused_without_a_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp, dirty=True)
            proc = self._run(f'verify_local_source_clean "{repo}"')
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("dirty checkout", proc.stdout + proc.stderr)

    def test_a_clean_checkout_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp, dirty=False)
            proc = self._run(f'verify_local_source_clean "{repo}"')
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_an_unversioned_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(f'verify_local_source_clean "{tmp}"')
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("unversioned source directory", proc.stdout + proc.stderr)

    def test_the_previews_warn_instead_of_refusing(self):
        """--plan and --dry-run change nothing, and a plan of a tree mid-edit is
        the one command that answers "what have I changed here"."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp, dirty=True)
            for flag in ("PARAM_PLAN", "PARAM_DRY_RUN"):
                with self.subTest(flag=flag):
                    proc = self._run(
                        f'{flag}=true; verify_local_source_clean "{repo}"')
                    self.assertEqual(proc.returncode, 0,
                                     proc.stdout + proc.stderr)
                    self.assertIn("uncommitted source changes",
                                  proc.stdout + proc.stderr)

    def test_the_tagless_paths_call_it(self):
        """A run with no ref is verified clean, whichever arm found its sources.

        acquire_upgrade_sources verifies once, after the arms: with a ref it
        compares against the ref, and without one it still refuses a dirty tree,
        because a tagless run applies that tree to a live install all the same.
        """
        source = _UPGRADE_SH.read_text()
        self.assertEqual(source.count('verify_local_source_clean "$resolved_dir"'), 1)
        guard = source.index('if [ -n "$expected_ref" ]; then\n    verify_local_source_ref "$resolved_dir" "$expected_ref"\n  else\n    verify_local_source_clean "$resolved_dir"')
        self.assertLess(source.index("acquire_upgrade_sources() {"), guard)


class InteractiveImageTagPromptTest(unittest.TestCase):
    """A bare Enter at the tag prompt has to be a hard error.

    `--plan` and `--keep-image-tag` make the tag optional, so
    `validate_immutable_ref` — whose first branch rejects an empty ref — runs
    only when a tag is present. Nothing else catches an empty answer: without an
    explicit check it skips `verify_local_source_ref` (the dirty-checkout
    refusal) and silently becomes `--keep-image-tag`.

    Driven through a pty rather than asserted against the source, because the
    prompt reads from /dev/tty specifically so that it cannot be fed on stdin.
    """

    def _answer_prompt_with_enter(self):
        import pty
        import select

        lock_dir = tempfile.TemporaryDirectory(prefix="upgrade-pty-lock-")
        self.addCleanup(lock_dir.cleanup)
        lock_file = str(pathlib.Path(lock_dir.name) / "upgrade.lock")
        # The whole script runs with no dry run. If the empty answer did not
        # stop it, it would go on with the host's gcloud, kubectl and helm. The
        # PATH has none of them, and the probe in front of the script holds it.
        tools_dir = tempfile.TemporaryDirectory(prefix="upgrade-pty-tools-")
        self.addCleanup(tools_dir.cleanup)
        tools_bin = str(create_minimal_tools_bin(tools_dir.name, exclude=("git",)))
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - replaced by execve
            # os._exit, not an exception: a raise here would unwind inside a
            # forked copy of the test runner and report a second suite result.
            try:
                os.chdir(str(_REPO_ROOT))
                os.execve(
                    "/bin/bash",
                    ["bash", "-c", f'{_HOST_TOOL_PROBE}exec "$BASH" "$0"', str(_UPGRADE_SH)],
                    {
                        "PATH": tools_bin,
                        "HOME": os.environ.get("HOME", "/tmp"),
                        "TERM": "dumb",
                        "KUBE_AGENTS_LOCK_FILE": lock_file,
                        **installer_report_env(),
                    },
                )
            finally:
                os._exit(127)
        out = b""
        answered = False
        # A cap rather than a wait: if the guard ever regresses, the run does
        # not hang the suite, it goes on to the tool check and this fails on
        # the message.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:  # the child closed the pty
                    break
                if not chunk:
                    break
                out += chunk
            if not answered and b"Target image tag" in out:
                os.write(fd, b"\n")
                answered = True
        else:
            os.kill(pid, 9)
            self.fail("upgrade.sh did not exit within 30s of the empty answer")
        _, status = os.waitpid(pid, 0)
        self.assertNotIn(_HOST_TOOL_MARKER.encode(), out)
        self.assertTrue(answered, "the tag prompt never appeared")
        return status, out.decode(errors="replace")

    def test_a_bare_enter_at_the_prompt_aborts(self):
        status, out = self._answer_prompt_with_enter()
        self.assertTrue(os.WIFEXITED(status), f"upgrade.sh was signalled: {out}")
        self.assertEqual(os.WEXITSTATUS(status), 1, out)
        self.assertIn("--image-tag is required", out)
        # And it names the flag that asks for what an empty answer looked like
        # it might have meant, rather than leaving the reader to find it.
        self.assertIn("--keep-image-tag", out)

    def test_it_stops_before_touching_the_install(self):
        """Nothing may run between the empty answer and the exit."""
        _, out = self._answer_prompt_with_enter()
        # The PATH has no gcloud, kubectl or helm, so a run that goes on stops
        # at the tool check: its message is the sign that the run went on.
        for forbidden in ("get-credentials", "terraform", "helm", _TOOL_CHECK_REFUSAL):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, out)

    def test_full_upgrade_checks_service_account_ownership_before_the_apply(self):
        """A minter or Vertex GSA is first planned on the upgrade that enables it (#1294)."""
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        check_idx = text.index("check_service_account_ownership || exit 1")
        apply_idx = text.index("apply -auto-approve -input=false")
        self.assertLess(check_idx, apply_idx)

    def test_upgrade_invokes_ensure_clean_helm_release(self):
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        self.assertIn('ensure_clean_helm_release "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace"', text)

    def test_upgrade_confirms_agent_image_before_rollout_status(self):
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        confirm_idx = text.index('confirm_agent_image.sh" "$target_namespace" "$PLATFORM_AGENT_DEPLOYMENT"')
        rollout_idx = text.index('rollout status "deployment/${PLATFORM_AGENT_DEPLOYMENT}" -n "$target_namespace" --timeout=1500s')
        self.assertLess(confirm_idx, rollout_idx)

    def test_the_harness_retag_uses_the_assembled_key_list(self):
        """The branch re-tags exactly what harness_retag_keys assembled.

        The assembly itself runs under test in HarnessRetagKeysTest; what the
        branch owes is to call it and to hand the whole list to helm_retag,
        which turns each key into `--set key=<tag>` (#1808).

        The keys come from the values retag_values kept, so the read goes
        first. Order, not adjacency: UPGRADE_APPLY_STARTED sits between the
        assembly and the re-tag, because the reads are the last things here
        that can fail without having changed anything. That placement is
        UpgradeRunContractTest.test_the_apply_gate_sits_after_every_refusal_in_its_arm's
        to keep.
        """
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        harness = text[text.index("    harness)") : text.index("    full)")]
        read = '\n      retag_values "$KUBE_AGENTS_HELM_RELEASE"'
        assemble = '\n      harness_retag_keys "$RETAG_VALUES_JSON"\n'
        retag_call = '\n      helm_retag "${HARNESS_RETAG_KEYS[@]}"\n'
        self.assertIn(read, harness, f"the values read left the arm ({len(harness)} chars read)")
        self.assertIn(assemble, harness, f"the key assembly left the arm ({len(harness)} chars read)")
        self.assertIn(retag_call, harness, f"the re-tag left the arm ({len(harness)} chars read)")
        self.assertLess(
            harness.index(read),
            harness.index(assemble),
            "the plugin keys come from values the filter has not seen, so a --set can put back a dropped block",
        )
        self.assertLess(
            harness.index(assemble),
            harness.index(retag_call),
            "the arm re-tags before it knows which keys to move",
        )
        self.assertNotIn("mapfile", harness, "macOS ships bash 3.2, which has no mapfile")
        retag = text[text.index("  helm_retag() {") : text.index("  }", text.index("  helm_retag() {"))]
        self.assertIn('set_args+=(--set "${set_key}=${PARAM_IMAGE_TAG}")', retag)

    def test_the_retag_applies_the_filtered_values_over_the_chart_defaults(self):
        """helm_retag re-applies what retag_values kept, not what the release recorded.

        --reset-then-reuse-values re-applies every recorded key, one the chart
        does not declare included, and Helm then refuses the whole upgrade on
        the schema check (#2109). RetagValuesTest runs the filter itself.
        """
        text = _UPGRADE_SH.read_text()
        start = text.index("  helm_retag() {")
        retag = text[start : text.index("\n  }\n", start)]
        self.assertIn("printf '%s\\n' \"$RETAG_VALUES_JSON\" | helm upgrade", retag)
        self.assertIn("--reset-values --values -", retag)
        self.assertNotIn("reuse-values", retag)

    def test_jq_is_required_for_the_modes_that_read_with_it(self):
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        self.assertIn('if [ "$PARAM_UPGRADE_MODE" != "operator" ]; then\n    required_tools+=(jq)', text)

    def test_upgrade_confirms_agent_image_scoped_to_harness_and_full_modes(self):
        text = (_REPO_ROOT / "upgrade.sh").read_text()
        self.assertIn('[ "$PARAM_UPGRADE_MODE" = "harness" ] || [ "$PARAM_UPGRADE_MODE" = "full" ]', text)
        self.assertIn('kubectl get deployment "$PLATFORM_AGENT_DEPLOYMENT" -n "$target_namespace"', text)

class AgentNamespaceFlagTest(unittest.TestCase):
    """`--agent-namespace` decides every namespace this script touches.

    It steers the regenerated terraform.tfvars, the Helm release guard, the
    generator's Secret-recovery reads and every `kubectl -n`. An install in a
    non-default namespace upgraded from a fresh clone has nothing else to say
    so: without the flag the run resolves DEFAULT_NAMESPACE, renders tfvars for
    it, and is refused by lifecycle.sh's guard_release_namespace with a message
    telling the operator to edit an install.env the clone does not have.
    """

    def _parse_args(self, *args):
        quoted = " ".join(args)
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f"parse_args {quoted}\n"
            'echo "PARAM=[$PARAM_AGENT_NAMESPACE]"\n'
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(),
            cwd=str(_REPO_ROOT),
        )

    def test_both_argument_forms_reach_the_parameter(self):
        """`--flag value` as well as `--flag=value`: this script takes both for
        its other coordinates, and a half-added flag is the kind that works in
        the example and not in the operator's wrapper."""
        for args in (("--agent-namespace=chosen-ns",), ("--agent-namespace", "chosen-ns")):
            with self.subTest(args=args):
                proc = self._parse_args(*args)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("PARAM=[chosen-ns]", proc.stdout)

    def _resolution_line(self):
        """The `target_namespace` assignment, lifted out of main().

        main() needs gcloud, kubectl and a live cluster before it reaches this
        line, so the line is evaluated on its own. Taken from the source rather
        than restated here, which is what makes the evaluation below a check on
        upgrade.sh and not on a copy of it.
        """
        for line in _UPGRADE_SH.read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith("local target_namespace="):
                return stripped[len("local ") :]
        self.fail("upgrade.sh no longer assigns a target_namespace")

    def _resolve(self, **variables):
        assignments = "".join(f'{key}="{value}"\n' for key, value in variables.items())
        script = f"{assignments}{self._resolution_line()}\necho \"NS=[$target_namespace]\"\n"
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, cwd=str(_REPO_ROOT)
        )

    def test_the_flag_beats_the_loaded_configuration(self):
        proc = self._resolve(
            PARAM_AGENT_NAMESPACE="from-flag",
            NAMESPACE="from-install-env",
            DEFAULT_NAMESPACE="the-default",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("NS=[from-flag]", proc.stdout)

    def test_without_the_flag_the_recorded_value_still_wins_over_the_default(self):
        """The flag must not cost an install.env-driven run its namespace: that
        is how every upgrade resolved one before the flag existed, and it is the
        route reconcile_environment.sh takes, whose UPGRADE_ARGS carry no
        namespace at all."""
        proc = self._resolve(
            PARAM_AGENT_NAMESPACE="",
            NAMESPACE="from-install-env",
            DEFAULT_NAMESPACE="the-default",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("NS=[from-install-env]", proc.stdout)

    def test_with_neither_it_falls_back_to_the_default(self):
        proc = self._resolve(
            PARAM_AGENT_NAMESPACE="", NAMESPACE="", DEFAULT_NAMESPACE="the-default"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("NS=[the-default]", proc.stdout)

    def test_the_resolved_namespace_is_exported(self):
        """write_tfvars_from_state reads the environment, not this variable, so
        the resolution reaching nothing is a distinct way for the flag to have
        no effect."""
        self.assertIn(
            'export NAMESPACE="$target_namespace"', _UPGRADE_SH.read_text()
        )

    def test_the_help_text_names_the_flag(self):
        """Nothing in the tree passes it, so `--help` is the only place an
        operator can find it."""
        with tempfile.TemporaryDirectory(prefix="upgrade-ns-help-") as tmp:
            proc = subprocess.run(
                ["bash", str(_UPGRADE_SH), "--help"],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_LOCK_FILE": str(pathlib.Path(tmp) / "upgrade.lock")}
                ),
                cwd=str(_REPO_ROOT),
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("--agent-namespace", proc.stdout)


class _StubHelm:
    """Sources upgrade.sh with a stub `helm` on PATH and runs a snippet after it.

    `helm history` prints `history_json` and exits `history_exit`; any other
    command prints `stdout_json` on stdout, `stderr_text` on stderr, and exits
    `helm_exit`. Every call's arguments are appended to `self.helm_log`. The
    script's own ERR trap is stood in for by one that writes a banner, so a
    failure inside the functions shows where the real run would abort.
    """

    _DEPLOYED_HISTORY = '[{"revision": 1, "status": "deployed"}]'

    def _run_with_helm(
        self, snippet, stdout_json, helm_exit=0, stderr_text="", history_json=_DEPLOYED_HISTORY, history_exit=0
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bin_dir = pathlib.Path(tmp.name) / "bin"
        bin_dir.mkdir()
        self.helm_log = pathlib.Path(tmp.name) / "helm.log"
        helm = bin_dir / "helm"
        helm.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(self.helm_log))}\n"
            f"printf '%s\\n' {shlex.quote(stderr_text)} >&2\n"
            'if [ "$1" = "history" ]; then\n'
            f"  cat <<'JSON'\n{history_json}\nJSON\n"
            f"  exit {history_exit}\n"
            "fi\n"
            f"cat <<'JSON'\n{stdout_json}\nJSON\n"
            f"exit {helm_exit}\n"
        )
        helm.chmod(0o755)
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
trap 'echo "ABORT BANNER line $LINENO" >&2' ERR
{snippet}
"""
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(bin_dir=str(bin_dir)),
        )


class RecordedRedactionOffNoticeTest(unittest.TestCase):
    """notice_recorded_redaction_off (#8467): an install.env that records
    LITELLM_REDACTION_ENABLED=false gets a notice once, and install.env is
    never changed."""

    def _run(self, tmp, recorded, dry_run="false"):
        env_file = pathlib.Path(tmp) / "install.env"
        if not env_file.exists():
            env_file.write_text(recorded)
        script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
source "{_REPO_ROOT}/scripts/installer/installer_common.sh"
trap 'echo "ABORT BANNER line $LINENO" >&2' ERR
PARAM_DRY_RUN={dry_run}
unset LITELLM_REDACTION_ENABLED
load_install_env {shlex.quote(str(env_file))}
notice_recorded_redaction_off {shlex.quote(str(env_file))}
echo "rc=$?"
"""
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("ABORT BANNER", proc.stderr)
        return proc.stdout + proc.stderr, env_file

    def test_a_recorded_false_is_noticed_once_and_install_env_is_unchanged(self):
        recorded = "PROJECT_ID=p\nLITELLM_REDACTION_ENABLED=false\nLITELLM_REDACTION_IP_ACTION=pseudonym\n"
        with tempfile.TemporaryDirectory() as tmp:
            first, env_file = self._run(tmp, recorded)
            self.assertIn("records LITELLM_REDACTION_ENABLED=false, so this install keeps it off", first)
            # Emptying both is what gives the new defaults (#8467); a true
            # recorded instead is an opt-in that keeps IP pseudonymisation.
            self.assertIn("empty LITELLM_REDACTION_ENABLED and LITELLM_REDACTION_IP_ACTION", first)
            self.assertIn("LITELLM_REDACTION_ENABLED=true also turns it on but pseudonymises IP literals", first)
            second, _ = self._run(tmp, recorded)
            self.assertNotIn("keeps it off", second)
            self.assertEqual(env_file.read_text(), recorded, "install.env is never changed")

    def test_a_preview_says_it_without_recording_it(self):
        recorded = "LITELLM_REDACTION_ENABLED=false\n"
        with tempfile.TemporaryDirectory() as tmp:
            preview, _ = self._run(tmp, recorded, dry_run="true")
            self.assertIn("keeps it off", preview)
            real, _ = self._run(tmp, recorded)
            self.assertIn("keeps it off", real)

    def test_nothing_is_said_when_redaction_is_on_or_not_recorded(self):
        # A misspelling is not off: the tfvars generator refuses it.
        for recorded in ("LITELLM_REDACTION_ENABLED=true\n", "PROJECT_ID=p\n", "LITELLM_REDACTION_ENABLED=\n", "LITELLM_REDACTION_ENABLED=maybe\n"):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as tmp:
                out, _ = self._run(tmp, recorded)
                self.assertNotIn("keeps it off", out)


class RetagKeepsRecordedRedactionOffTest(unittest.TestCase):
    """The chart-only modes (operator, harness) retag the release over the new
    chart, whose default turns request redaction on (#8467). A release
    rendered before that carries no litellm.redaction key when it was off, so
    an install.env that records it off has to keep it off there too."""

    def _records_off(self, recorded):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(recorded)
            script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
source "{_REPO_ROOT}/scripts/installer/installer_common.sh"
trap 'echo "ABORT BANNER line $LINENO" >&2' ERR
unset LITELLM_REDACTION_ENABLED
load_install_env {shlex.quote(str(env_file))}
if install_env_records_redaction_off {shlex.quote(str(env_file))}; then echo OFF; else echo NOT_OFF; fi
"""
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("ABORT BANNER", proc.stderr)
            return proc.stdout.strip().splitlines()[-1]

    def test_off_spellings_read_as_off_and_nothing_else_does(self):
        for value in ("false", "False", "no", "off", "0"):
            with self.subTest(value=value):
                self.assertEqual(self._records_off(f"LITELLM_REDACTION_ENABLED={value}\n"), "OFF")
        for recorded in ("LITELLM_REDACTION_ENABLED=true\n", "LITELLM_REDACTION_ENABLED=\n", "PROJECT_ID=p\n", "LITELLM_REDACTION_ENABLED=maybe\n"):
            with self.subTest(recorded=recorded):
                self.assertEqual(self._records_off(recorded), "NOT_OFF")

    def test_the_retag_asks_retag_keeps_redaction_off_before_setting_it_off(self):
        text = _UPGRADE_SH.read_text()
        start = text.index("  helm_retag() {")
        retag = text[start : text.index("\n  }\n", start)]
        self.assertIn(
            'if retag_keeps_redaction_off "${install_env_file:-}" "$RETAG_VALUES_JSON"; then\n      set_args+=(--set "litellm.redaction.enabled=false")',
            retag,
        )

    def _keeps_off(self, recorded, values_json):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(recorded)
            script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
source "{_REPO_ROOT}/scripts/installer/installer_common.sh"
unset LITELLM_REDACTION_ENABLED
load_install_env {shlex.quote(str(env_file))}
if retag_keeps_redaction_off {shlex.quote(str(env_file))} {shlex.quote(values_json)}; then echo KEEP-OFF; else echo LEAVE; fi
"""
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout.strip().splitlines()[-1]

    def test_the_release_s_own_redaction_value_wins_over_the_recorded_off(self):
        # A release whose values set it (an extra_helm_values or a Helm change
        # turned it on, or set it off) keeps that value; only a release that
        # records nothing gets the recorded off (#8467).
        off = "PROJECT_ID=p\nLITELLM_REDACTION_ENABLED=false\n"
        for values, want in (
            ("{}", "KEEP-OFF"),
            ('{"litellm": {"model": "x"}}', "KEEP-OFF"),
            ('{"litellm": {"redaction": {"ip": {"action": "mask"}}}}', "KEEP-OFF"),
            ('{"litellm": {"redaction": {"enabled": true}}}', "LEAVE"),
            ('{"litellm": {"redaction": {"enabled": false}}}', "LEAVE"),
            # Only a clean "not set" adds the off; what can't be read leaves
            # the release alone.
            ("not json", "LEAVE"),
            ('{"litellm": {"redaction": "x"}}', "KEEP-OFF"),
            ("[]", "KEEP-OFF"),
        ):
            with self.subTest(values=values):
                self.assertEqual(want, self._keeps_off(off, values))

    def test_a_python3_that_fails_to_run_leaves_the_release_alone(self):
        # The check runs in python3, which every mode requires; if it can't
        # run (127) the retag adds nothing rather than turning redaction off.
        off = "PROJECT_ID=p\nLITELLM_REDACTION_ENABLED=false\n"
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(off)
            script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
source "{_REPO_ROOT}/scripts/installer/installer_common.sh"
unset LITELLM_REDACTION_ENABLED
load_install_env {shlex.quote(str(env_file))}
python3() {{ cat >/dev/null; return 127; }}
if retag_keeps_redaction_off {shlex.quote(str(env_file))} '{{}}'; then echo KEEP-OFF; else echo LEAVE; fi
"""
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual("LEAVE", proc.stdout.strip().splitlines()[-1])

    def test_the_check_does_not_use_jq(self):
        text = _UPGRADE_SH.read_text()
        start = text.index("retag_keeps_redaction_off() {")
        body = text[start : text.index("\n}\n", start)]
        self.assertNotIn("jq", body)

    def test_nothing_is_set_where_install_env_does_not_record_it_off(self):
        for recorded in ("PROJECT_ID=p\n", "PROJECT_ID=p\nLITELLM_REDACTION_ENABLED=true\n", "PROJECT_ID=p\nLITELLM_REDACTION_ENABLED=\n"):
            with self.subTest(recorded=recorded):
                self.assertEqual("LEAVE", self._keeps_off(recorded, "{}"))


class RecordedPluginImageTagKeysTest(unittest.TestCase):
    """recorded_plugin_image_tag_keys on the values it is given, under the system bash."""

    def _run(self, values_json):
        script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
trap 'echo "ABORT BANNER line $LINENO" >&2' ERR
recorded_plugin_image_tag_keys {shlex.quote(values_json)}
printf "%s\\n" "$RECORDED_PLUGIN_IMAGE_TAG_KEYS"
echo "rc=$?"
"""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=get_isolated_test_env())

    def test_every_plugin_tag_the_values_record_is_printed(self):
        proc = self._run(
            '{"plugins":{"pubsubPlatform":{"enabled":false,"image":{"tag":"abc"}},'
            '"stockoutInvestigator":{"image":{"tag":"abc"}},'
            '"aThirdPlugin":{"image":{"tag":"abc"}}}}'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.split()[:-1],
            [
                "plugins.pubsubPlatform.image.tag",
                "plugins.stockoutInvestigator.image.tag",
                "plugins.aThirdPlugin.image.tag",
            ],
        )

    def test_a_plugin_without_a_recorded_tag_is_left_out(self):
        proc = self._run('{"plugins":{"pubsubPlatform":{"image":{"tag":"abc"}},"stockoutInvestigator":{"enabled":false}}}')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split()[:-1], ["plugins.pubsubPlatform.image.tag"])

    def test_nothing_without_recorded_plugins(self):
        proc = self._run('{"operator":{"image":{"tag":"abc"}}}')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["rc=0"])
        self.assertNotIn("ABORT BANNER", proc.stderr)

    def test_a_malformed_plugins_value_is_an_error_not_an_empty_list(self):
        """upgrade.sh runs under set -e, so the failed call ends the sourced run."""
        proc = self._run('{"plugins":"oops"}')
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("rc=", proc.stdout)
        self.assertIn("Could not read the plugin image tags", proc.stdout)
        self.assertIn("plugins is not an object", proc.stdout)
        # One banner, from the caller: a second one would mean the trap fired
        # inside the jq substitution as well, which `trap - ERR` there prevents.
        self.assertEqual(proc.stderr.count("ABORT BANNER"), 1, proc.stderr)


class HarnessRetagKeysTest(_StubHelm, unittest.TestCase):
    """harness_retag_keys: the list helm_retag receives."""

    def _run(self, values_json):
        snippet = f'harness_retag_keys {shlex.quote(values_json)}\nprintf "%s\\n" "${{HARNESS_RETAG_KEYS[@]}}"'
        return self._run_with_helm(snippet, "{}")

    def test_the_plugin_keys_follow_the_agent_and_sandbox_keys(self):
        proc = self._run('{"plugins":{"pubsubPlatform":{"image":{"tag":"abc"}},"stockoutInvestigator":{"image":{"tag":"abc"}}}}')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.split(),
            [
                "platformAgent.deployment.image.tag",
                "agentSandbox.image.tag",
                "plugins.pubsubPlatform.image.tag",
                "plugins.stockoutInvestigator.image.tag",
            ],
        )

    def test_without_recorded_plugins_the_list_is_the_agent_and_sandbox_alone(self):
        proc = self._run('{"operator":{"image":{"tag":"abc"}}}')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["platformAgent.deployment.image.tag", "agentSandbox.image.tag"])
        self.assertNotIn("ABORT BANNER", proc.stderr)

    def test_a_plugin_the_filter_dropped_gets_no_set(self):
        """A `--set` for a plugin the chart does not declare puts the block back, and Helm refuses it."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        schema_path = pathlib.Path(tmp.name) / "values.schema.json"
        schema_path.write_text(
            json.dumps(
                {
                    "type": "object",
                    "properties": {
                        "plugins": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"pubsubPlatform": {"type": "object"}},
                        }
                    },
                }
            )
        )
        snippet = (
            "PARAM_DROP_UNDECLARED_VALUES=true\n"
            f"retag_values kube-agents kubeagents-system {shlex.quote(str(schema_path))}\n"
            'harness_retag_keys "$RETAG_VALUES_JSON"\n'
            'printf "key=%s\\n" "${HARNESS_RETAG_KEYS[@]}"'
        )
        proc = self._run_with_helm(
            snippet,
            '{"plugins":{"pubsubPlatform":{"image":{"tag":"abc"}},"stockoutInvestigator":{"image":{"tag":"abc"}}}}',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Dropping 'plugins.stockoutInvestigator'", proc.stdout)
        keys = [line[len("key=") :] for line in proc.stdout.splitlines() if line.startswith("key=")]
        self.assertEqual(
            keys,
            ["platformAgent.deployment.image.tag", "agentSandbox.image.tag", "plugins.pubsubPlatform.image.tag"],
        )


class RetagValuesTest(_StubHelm, unittest.TestCase):
    """retag_values against a stub helm: the values helm_retag re-applies (#2109)."""

    _SCHEMA = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "platformAgent": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string"},
                    "env": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"name": {"type": "string"}},
                        },
                    },
                },
            },
            "open": {"type": "object"},
            "plugins": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"enabled": {"type": "boolean"}},
                },
            },
            "combined": {"allOf": [{"type": "object"}], "additionalProperties": False, "properties": {}},
        },
    }
    _VALUES_PREFIX = "values="

    def _run(self, values_json, schema_text=None, helm_exit=0, drop=True, **stub):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        schema_path = pathlib.Path(tmp.name) / "values.schema.json"
        if schema_text != "":
            schema_path.write_text(schema_text or json.dumps(self._SCHEMA))
        snippet = (
            f"PARAM_DROP_UNDECLARED_VALUES={'true' if drop else 'false'}\n"
            f"retag_values kube-agents kubeagents-system {shlex.quote(str(schema_path))}\n"
            f'echo "{self._VALUES_PREFIX}$RETAG_VALUES_JSON"'
        )
        return self._run_with_helm(snippet, values_json, helm_exit=helm_exit, **stub)

    def _read_revision(self):
        reads = [line.split() for line in self.helm_log.read_text().splitlines() if line.startswith("get values")]
        self.assertEqual(len(reads), 1, reads)
        return reads[0][reads[0].index("--revision") + 1]

    def _values(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.startswith(self._VALUES_PREFIX)]
        self.assertEqual(len(lines), 1, proc.stdout)
        return json.loads(lines[0][len(self._VALUES_PREFIX) :])

    def test_a_key_the_schema_does_not_declare_is_dropped_and_named(self):
        proc = self._run('{"platformAgent":{"name":"p","scope":{"projects":[]}},"stray":1}')
        self.assertEqual(self._values(proc), {"platformAgent": {"name": "p"}})
        self.assertIn("Dropping 'platformAgent.scope'", proc.stdout)
        self.assertIn("Dropping 'stray'", proc.stdout)

    def test_without_the_flag_an_undeclared_key_is_refused_and_named(self):
        """A key the target chart does not declare may be a renamed setting; dropping it is opt-in."""
        proc = self._run('{"platformAgent":{"name":"p","scope":{"projects":[]}},"stray":1}', drop=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(self._VALUES_PREFIX, proc.stdout)
        self.assertIn("'platformAgent.scope'", proc.stdout)
        self.assertIn("'stray'", proc.stdout)
        self.assertIn("--drop-undeclared-values", proc.stdout)
        self.assertNotIn("Dropping", proc.stdout)
        self.assertEqual(proc.stderr.count("ABORT BANNER"), 1, proc.stderr)

    def test_without_the_flag_values_the_schema_declares_pass(self):
        values = {"platformAgent": {"name": "p"}, "open": {"anything": 1}}
        self.assertEqual(self._values(self._run(json.dumps(values), drop=False)), values)

    def test_a_named_key_shows_its_escapes_rather_than_sending_them_to_the_terminal(self):
        """The names go out through `echo -e`, which turns `\\033` into ESC."""
        for drop in (True, False):
            with self.subTest(drop=drop):
                proc = self._run(json.dumps({"a\x1bb\\033c\u2028d": 1}), drop=drop)
                self.assertIn("'a\\u001bb\\\\033c\\u2028d'", proc.stdout)
                # The colours are ESC sequences of their own, so look for the key's.
                for raw in ("a\x1bb", "b\x1bc", "\u2028"):
                    self.assertNotIn(raw, proc.stdout + proc.stderr)

    def test_an_object_the_schema_leaves_open_keeps_every_key(self):
        values = {"open": {"anything": {"nested": 1}}}
        proc = self._run(json.dumps(values))
        self.assertEqual(self._values(proc), values)
        self.assertNotIn("Dropping", proc.stdout)

    def test_map_entries_and_list_items_are_checked_against_their_schema(self):
        proc = self._run(
            '{"plugins":{"a":{"enabled":true,"extra":1}},'
            '"platformAgent":{"env":[{"name":"A"},{"name":"B","value":"v"}]}}'
        )
        self.assertEqual(
            self._values(proc),
            {"plugins": {"a": {"enabled": True}}, "platformAgent": {"env": [{"name": "A"}, {"name": "B"}]}},
        )
        self.assertIn("Dropping 'plugins.a.extra'", proc.stdout)
        self.assertIn("Dropping 'platformAgent.env[1].value'", proc.stdout)

    def test_a_node_using_a_keyword_the_walk_does_not_model_is_left_for_helm(self):
        values = {"combined": {"x": 1}}
        proc = self._run(json.dumps(values))
        self.assertEqual(self._values(proc), values)
        self.assertNotIn("Dropping", proc.stdout)

    def test_local_definitions_refs_are_resolved_for_closed_objects_and_items(self):
        schema_text = json.dumps(
            {
                "type": "object",
                "additionalProperties": False,
                "definitions": {
                    "tolerations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"key": {"type": "string"}},
                        },
                    },
                    "affinity": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"nodeAffinity": {"type": "object"}},
                    },
                },
                "properties": {
                    "operator": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "tolerations": {"$ref": "#/definitions/tolerations"},
                            "affinity": {"$ref": "#/definitions/affinity"},
                        },
                    }
                },
            }
        )
        proc = self._run(
            '{"operator":{"tolerations":[{"key":"k","stray":1}],"affinity":{"nodeAffinity":{},"unknown":{}}}}',
            schema_text=schema_text,
        )
        self.assertEqual(
            self._values(proc),
            {"operator": {"tolerations": [{"key": "k"}], "affinity": {"nodeAffinity": {}}}},
        )
        self.assertIn("Dropping 'operator.tolerations[0].stray'", proc.stdout)
        self.assertIn("Dropping 'operator.affinity.unknown'", proc.stdout)

    def test_unresolvable_definitions_refs_fail_open_and_keep_recorded_values(self):
        values = {"operator": {"nested": {"stray": 1}}}
        cases = (
            (
                "non-local ref",
                {
                    "type": "object",
                    "additionalProperties": False,
                    "definitions": {"closed": {"type": "object", "additionalProperties": False, "properties": {}}},
                    "properties": {
                        "operator": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"nested": {"$ref": "https://example.com/schema#/definitions/closed"}},
                        }
                    },
                },
            ),
            (
                "missing definition",
                {
                    "type": "object",
                    "additionalProperties": False,
                    "definitions": {},
                    "properties": {
                        "operator": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"nested": {"$ref": "#/definitions/missing"}},
                        }
                    },
                },
            ),
            (
                "definitions not a map",
                {
                    "type": "object",
                    "additionalProperties": False,
                    "definitions": ["not-a-map"],
                    "properties": {
                        "operator": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {"nested": {"$ref": "#/definitions/closed"}},
                        }
                    },
                },
            ),
        )
        for label, schema_obj in cases:
            with self.subTest(case=label):
                proc = self._run(json.dumps(values), schema_text=json.dumps(schema_obj), drop=False)
                self.assertEqual(self._values(proc), values)
                self.assertNotIn("Dropping", proc.stdout)

    def test_a_chart_without_a_schema_drops_nothing(self):
        values = {"platformAgent": {"scope": {"projects": []}}}
        proc = self._run(json.dumps(values), schema_text="")
        self.assertEqual(self._values(proc), values)
        self.assertNotIn("Dropping", proc.stdout)

    def test_a_release_that_recorded_no_values_is_an_empty_object(self):
        """`helm get values -o json` prints null for a release installed with none."""
        self.assertEqual(self._values(self._run("null")), {})

    def test_a_dropped_value_is_never_printed(self):
        """The recorded values carry the install's credentials."""
        proc = self._run('{"platformAgent":{"apiKey":"s3cr3t-token"}}')
        self.assertEqual(self._values(proc), {"platformAgent": {}})
        self.assertNotIn("s3cr3t-token", proc.stdout + proc.stderr)

    def test_a_failing_helm_read_is_an_error_that_names_the_cause(self):
        proc = self._run("", helm_exit=1)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(self._VALUES_PREFIX, proc.stdout)
        self.assertIn("Could not read the values of Helm release", proc.stdout)
        self.assertEqual(proc.stderr.count("ABORT BANNER"), 1, proc.stderr)

    def test_the_values_are_read_from_the_revision_the_reuse_flag_would_reuse(self):
        """A failed latest revision holds values that never served; Helm reuses the last deployed one."""
        for history, revision in (
            ('[{"revision": 1, "status": "superseded"}, {"revision": 2, "status": "deployed"}]', "2"),
            ('[{"revision": 2, "status": "deployed"}, {"revision": 3, "status": "failed"}]', "2"),
            ('[{"revision": 1, "status": "failed"}]', "1"),
        ):
            with self.subTest(history=history):
                self._values(self._run("{}", history_json=history))
                self.assertEqual(self._read_revision(), revision)

    def test_a_failing_history_read_is_an_error_that_names_the_cause(self):
        proc = self._run("{}", history_json="", history_exit=1)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(self._VALUES_PREFIX, proc.stdout)
        self.assertIn("Could not read the history of Helm release", proc.stdout)
        self.assertEqual(proc.stderr.count("ABORT BANNER"), 1, proc.stderr)

    def test_a_helm_warning_on_stderr_does_not_break_the_read(self):
        """Helm warns on stderr on successful commands (a group-readable kubeconfig)."""
        values = {"platformAgent": {"name": "p"}}
        proc = self._run(
            json.dumps(values),
            stderr_text="WARNING: Kubernetes configuration file is group-readable. This is insecure.",
        )
        self.assertEqual(self._values(proc), values)
        self.assertNotIn("ABORT BANNER", proc.stderr)

    def test_characters_above_u_ffff_pass_through_raw(self):
        """Helm's YAML parser refuses the surrogate-pair escapes they would otherwise become."""
        values = {"open": {"note": "deploy \U0001F680"}}
        proc = self._run(json.dumps(values, ensure_ascii=False))
        self.assertEqual(self._values(proc), values)
        self.assertIn("\U0001F680", proc.stdout)
        self.assertNotIn("\\ud83d", proc.stdout)

    def test_characters_below_u_ffff_outside_ascii_are_escaped(self):
        """Helm's YAML parser refuses some of them raw and reads NEL, U+2028 and U+2029 as line breaks."""
        values = {"open": {"note": "a\u007f\u0085\u00e9\u2028\uffffb"}}
        proc = self._run(json.dumps(values, ensure_ascii=False))
        self.assertEqual(self._values(proc), values)
        for code_point in ("007f", "0085", "00e9", "2028", "ffff"):
            self.assertIn(f"\\u{code_point}", proc.stdout)

    def test_a_malformed_schema_is_an_error_not_an_unfiltered_upgrade(self):
        proc = self._run('{"stray":1}', schema_text="{not json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(self._VALUES_PREFIX, proc.stdout)
        self.assertIn("Could not filter the values of Helm release", proc.stdout)
        self.assertEqual(proc.stderr.count("ABORT BANNER"), 1, proc.stderr)

    def _runtime_class_schema(self, *, declare_shell_sandbox=True):
        harness_props = {}
        if declare_shell_sandbox:
            harness_props["experimental"] = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "shellSandbox": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"runtimeClassName": {"type": "string"}},
                    }
                },
            }
        return json.dumps(
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "platformAgent": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "deployment": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "availability": {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "properties": {"runtimeClassName": {"type": "string"}},
                                    }
                                },
                            },
                            "harness": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": harness_props,
                            },
                        },
                    }
                },
            }
        )

    def test_legacy_disabled_gvisor_runtime_class_migrates_to_empty_shell_sandbox(self):
        """Staged upgrades of pre-PR --enable-gvisor=false installs must not inherit the new gvisor default."""
        recorded = {"platformAgent": {"deployment": {"availability": {"runtimeClassName": ""}}}}
        proc = self._run(json.dumps(recorded), schema_text=self._runtime_class_schema())
        self.assertEqual(
            self._values(proc),
            {
                "platformAgent": {
                    "deployment": {"availability": {"runtimeClassName": ""}},
                    "harness": {"experimental": {"shellSandbox": {"runtimeClassName": ""}}},
                }
            },
        )

    def test_legacy_enabled_gvisor_runtime_class_migrates_off_gateway_onto_shell_sandbox(self):
        """Staged upgrades of pre-PR --enable-gvisor=true installs move gvisor from availability to shellSandbox."""
        recorded = {"platformAgent": {"deployment": {"availability": {"runtimeClassName": "gvisor"}}}}
        proc = self._run(json.dumps(recorded), schema_text=self._runtime_class_schema())
        self.assertEqual(
            self._values(proc),
            {
                "platformAgent": {
                    "deployment": {"availability": {"runtimeClassName": ""}},
                    "harness": {"experimental": {"shellSandbox": {"runtimeClassName": "gvisor"}}},
                }
            },
        )

    def test_explicit_shell_sandbox_runtime_class_preserves_gateway_opt_in(self):
        """Once shellSandbox.runtimeClassName is recorded, an explicit availability.runtimeClassName stays untouched."""
        recorded = {
            "platformAgent": {
                "deployment": {"availability": {"runtimeClassName": "gvisor"}},
                "harness": {"experimental": {"shellSandbox": {"runtimeClassName": "gvisor"}}},
            }
        }
        proc = self._run(json.dumps(recorded), schema_text=self._runtime_class_schema())
        self.assertEqual(self._values(proc), recorded)

    def test_rollback_schema_without_shell_sandbox_does_not_synthesize_key(self):
        """Rolling back to a chart schema without shellSandbox.runtimeClassName leaves legacy availability untouched."""
        recorded = {"platformAgent": {"deployment": {"availability": {"runtimeClassName": "gvisor"}}}}
        proc = self._run(
            json.dumps(recorded),
            schema_text=self._runtime_class_schema(declare_shell_sandbox=False),
        )
        self.assertEqual(self._values(proc), recorded)


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class RetagValuesAgainstHelmTest(unittest.TestCase):
    """retag_values and helm_retag end to end, with Helm's own parser and schema check (#2109).

    `helm history` and `helm get values` are stubbed, and `helm upgrade` is
    turned into `helm template` with the same chart, values and `--set`: the
    same parse and schema check, with no cluster. helm_retag is lifted from
    upgrade.sh as written, so the pipe the values take is the real one.
    """

    _RECORDED = {
        "platformAgent": {
            "harness": {"clusterName": "ci-cluster", "location": "us-central1", "projectId": "ci-project"},
            "scope": {"projects": [], "folders": [], "organizations": []},
        }
    }
    _HELM_TIMEOUT_SECONDS = 120
    # Helm 3.18+ and 4, then older Helm 3.
    _SCHEMA_ERROR = r"additional properties 'scope' not allowed|Additional property scope is not allowed"
    _SCOPE_DEFAULT = "\n  scope: null\n"
    _TEXT_TEMPLATE = (
        'note: {{ .Values.note | default "" | b64enc }}\n'
        "notes: {{ .Values.notes | default list | toJson | b64enc }}\n"
        "keys: {{ .Values.keys | default dict | toJson | b64enc }}\n"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name)

    def _rollback_chart(self):
        """This repository's chart less `platformAgent.scope`: a rollback to 0.7.0 over values that record it."""
        repo = self.base / "rollback-repo"
        chart = repo / "charts" / "kube-agents"
        shutil.copytree(_REPO_ROOT / "charts" / "kube-agents", chart)
        schema_path = chart / "values.schema.json"
        schema = json.loads(schema_path.read_text())
        del schema["properties"]["platformAgent"]["properties"]["scope"]
        schema_path.write_text(json.dumps(schema))
        # 0.7.0 has no `scope` default either, and Helm 3 keeps a null default
        # through to the schema check where Helm 4 discards it.
        values_path = chart / "values.yaml"
        values = values_path.read_text()
        self.assertEqual(values.count(self._SCOPE_DEFAULT), 1)
        values_path.write_text(values.replace(self._SCOPE_DEFAULT, "\n"))
        return repo

    def _text_chart(self):
        """A chart with no schema that renders its values back, base64-encoded."""
        repo = self.base / "text-repo"
        chart = repo / "charts" / "kube-agents"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: kube-agents\nversion: 0.1.0\n")
        (chart / "templates" / "values.yaml").write_text(self._TEXT_TEMPLATE)
        return repo

    def _retag(self, recorded, repo, drop=True):
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        recorded_path = self.base / "recorded.json"
        recorded_path.write_text(json.dumps(recorded, ensure_ascii=False), encoding="utf-8")
        helm = bin_dir / "helm"
        helm.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "history" ]; then\n'
            """  echo '[{"revision": 1, "status": "deployed"}]'\n"""
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "get" ]; then\n'
            f"  exec cat {shlex.quote(str(recorded_path))}\n"
            "fi\n"
            'if [ "$1" = "upgrade" ]; then\n'
            "  shift\n"
            "  args=()\n"
            "  while [ $# -gt 0 ]; do\n"
            '    case "$1" in\n'
            "      --reset-values|--wait) ;;\n"
            "      --timeout) shift ;;\n"
            '      *) args+=("$1") ;;\n'
            "    esac\n"
            "    shift\n"
            "  done\n"
            f'  exec {shlex.quote(shutil.which("helm"))} template "${{args[@]}}"\n'
            "fi\n"
            "exit 1\n"
        )
        helm.chmod(0o755)
        text = _UPGRADE_SH.read_text()
        start = text.index("  helm_retag() {")
        helm_retag = text[start : text.index("\n  }\n", start) + len("\n  }\n")]
        schema = repo / "charts" / "kube-agents" / "values.schema.json"
        script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
trap 'echo "ABORT BANNER" >&2' ERR
PARAM_DROP_UNDECLARED_VALUES={'true' if drop else 'false'}
retag_values kube-agents kubeagents-system {shlex.quote(str(schema))}
{helm_retag}
KUBE_AGENTS_HELM_RELEASE=kube-agents
repo_dir={shlex.quote(str(repo))}
target_namespace=kubeagents-system
PARAM_IMAGE_TAG=0.0.0-test
helm_retag operator.image.tag
"""
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=self._HELM_TIMEOUT_SECONDS,
            env=get_isolated_test_env(bin_dir=str(bin_dir)),
        )

    def _rendered(self, proc, field):
        encoded = re.search(rf"^{field}: (\S*)$", proc.stdout, re.MULTILINE).group(1)
        return base64.b64decode(encoded).decode("utf-8")

    def test_the_recorded_values_fail_the_schema_check(self):
        """The control: without the filter, Helm refuses on `scope`."""
        repo = self._rollback_chart()
        recorded = self.base / "recorded.json"
        recorded.write_text(json.dumps(self._RECORDED))
        proc = subprocess.run(
            ["helm", "template", "kube-agents", str(repo / "charts" / "kube-agents"), "--values", str(recorded)],
            capture_output=True,
            text=True,
            timeout=self._HELM_TIMEOUT_SECONDS,
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertRegex(proc.stderr, self._SCHEMA_ERROR)

    def test_the_filtered_values_render(self):
        proc = self._retag(self._RECORDED, self._rollback_chart())
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr)
        self.assertIn("Dropping 'platformAgent.scope'", proc.stdout)
        self.assertIn("ci-cluster", proc.stdout)

    def test_without_the_flag_the_run_stops_before_helm_upgrade(self):
        proc = self._retag(self._RECORDED, self._rollback_chart(), drop=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("'platformAgent.scope'", proc.stdout)
        self.assertIn("--drop-undeclared-values", proc.stdout)
        self.assertNotIn("ci-cluster", proc.stdout)

    def test_every_character_reaches_the_chart_as_recorded(self):
        """Every code point, in a value between spaces and inside a key: the spellings Helm's parser alters."""
        code_points = [cp for cp in range(1, 0x10000) if not 0xD800 <= cp <= 0xDFFF]
        code_points += [0x10000, 0x1F680, 0xE0001, 0x10FFFF]
        notes = [f" {chr(cp)} " for cp in code_points]
        keys = {f"a{chr(cp)}b": cp for cp in code_points}
        proc = self._retag({"notes": notes, "keys": keys}, self._text_chart())
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr)
        self.assertEqual(json.loads(self._rendered(proc, "notes")), notes)
        self.assertEqual(json.loads(self._rendered(proc, "keys")), keys)

    def test_a_harness_retag_carries_a_recorded_mode_the_chart_ignores(self):
        """Every install's release once recorded platformAgent.mode. The chart
        keeps the key declared and ignored, so a retag re-applies the record
        without dropping it, and the CR carries no spec.mode from the chart."""
        recorded = json.loads(json.dumps(self._RECORDED))
        recorded["platformAgent"]["mode"] = "next"
        proc = self._retag(recorded, _REPO_ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr)
        self.assertNotIn("Dropping 'platformAgent.mode'", proc.stdout)
        crs = [d for d in yaml.safe_load_all(proc.stdout[proc.stdout.index("---"):]) if d and d.get("kind") == "PlatformAgent"]
        self.assertEqual([cr["spec"].get("mode") for cr in crs], [None])

    def test_values_of_a_length_helm_reads_in_whole_buffers_arrive(self):
        """Helm 4 drops an unterminated last line of stdin whose length is a multiple of 4096 bytes."""
        empty_length = len(json.dumps({"note": ""}))
        repo = self._text_chart()
        for length in (4095, 4096, 8192):
            with self.subTest(length=length):
                note = "x" * (length - empty_length)
                proc = self._retag({"note": note}, repo)
                self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr)
                self.assertEqual(self._rendered(proc, "note"), note)


class UpgradeReusesTheInstallCheckoutTest(unittest.TestCase):
    """upgrade.sh moves the checkout install.sh left behind, rather than fetching its own.

    The install one-liner leaves its sources — and the install's install.env —
    in HOME/kube-agents. Before this, the upgrade one-liner fetched a fresh copy
    into a temporary directory, which has sources and no configuration, and the
    run then refused to upgrade without configuration. These tests mirror
    tests/test_install_script.py, whose refresh_existing_clone this one copies.
    """

    @staticmethod
    def _git(*args, cwd):
        return subprocess.run(
            ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
        ).stdout.strip()

    def _existing_clone_fixture(
        self, checked_out_tag, full_clone=False, with_install_env=True, real_installer_common=False
    ):
        """A clone of an earlier release under HOME, the way an install leaves one.

        A bare "upstream" holds tags 0.2.0 and 0.3.0, each tracking install.sh
        (the marker refresh_existing_clone requires) and the
        scripts/installer/installer_common.sh every kube-agents checkout has —
        the file the source-resolution arms test for, so a fixture without it
        would make those arms unreachable and the tests vacuous. The clone is
        taken while only 0.2.0 exists, so it has never seen 0.3.0 — the shape of
        a checkout from an earlier install. Returns (home_dir, clone_dir,
        upstream_url, {tag: commit}).

        A one-line marker is enough for the arms that only look for the file.
        `real_installer_common` puts this repository's helpers in it instead,
        for the runs that go on to source it: main() takes load_install_env and
        the DEFAULT_* coordinates from there, and a stub would stop the run
        before it reached what the test is about. The marker line is kept at the
        top either way, so the release a checkout is on stays readable.
        """
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        # Resolved: the script reports these paths through `pwd`, and on macOS
        # the temporary directory is /var/... symlinked to /private/var/...
        base = pathlib.Path(temp_dir.name).resolve()
        work_dir = base / "work"
        bare_dir = base / "upstream.git"
        home_dir = base / "home"
        clone_dir = home_dir / "kube-agents"
        home_dir.mkdir()
        git = self._git

        helpers = (_REPO_ROOT / "scripts" / "installer" / "installer_common.sh").read_text()

        def installer_common(release):
            marker = f"# release {release}\n"
            return marker + helpers if real_installer_common else marker

        # installer_common.sh reads the defaults file at the root of the
        # checkout it was loaded from, and says so and stops when it is not
        # there, so the real helpers only work in a fixture that ships it too.
        tracked = ["install.sh", "scripts/installer/installer_common.sh"]
        if real_installer_common:
            tracked.append("install.defaults.env")

        def write_release(release):
            (work_dir / "install.sh").write_text(f"release {release}\n")
            (work_dir / "scripts" / "installer" / "installer_common.sh").write_text(installer_common(release))
            if real_installer_common:
                shutil.copy(_REPO_ROOT / "install.defaults.env", work_dir / "install.defaults.env")
            git("add", *tracked, cwd=work_dir)
            git("commit", "-m", f"release {release}", cwd=work_dir)
            git("tag", release, cwd=work_dir)

        work_dir.mkdir()
        git("init", "-b", "main", cwd=work_dir)
        git("config", "user.name", "Test", cwd=work_dir)
        git("config", "user.email", "test@example.com", cwd=work_dir)
        git("config", "commit.gpgsign", "false", cwd=work_dir)
        (work_dir / "scripts" / "installer").mkdir(parents=True)
        write_release("0.2.0")
        git("clone", "--bare", "--quiet", str(work_dir), str(bare_dir), cwd=base)
        upstream_url = bare_dir.as_uri()
        if full_clone:
            git("clone", "--quiet", upstream_url, str(clone_dir), cwd=base)
        else:
            git("clone", "--quiet", "--filter=blob:none", "--no-checkout", upstream_url, str(clone_dir), cwd=base)

        write_release("0.3.0")
        git("push", "--quiet", upstream_url, "main", "--tags", cwd=work_dir)
        commits = {tag: git("rev-parse", f"{tag}^{{commit}}", cwd=work_dir) for tag in ("0.2.0", "0.3.0")}

        if full_clone:
            # The full clone is taken before 0.3.0 is pushed, so it can only be
            # checked out at 0.2.0 — the one tag every full_clone caller uses.
            git("checkout", "--quiet", "--detach", checked_out_tag, cwd=clone_dir)
        else:
            refspec = f"+refs/tags/{checked_out_tag}:refs/tags/{checked_out_tag}"
            git("fetch", "--quiet", "--depth=1", upstream_url, refspec, cwd=clone_dir)
            git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=clone_dir)
            self.assertEqual(git("rev-parse", "--is-shallow-repository", cwd=clone_dir), "true")
        if with_install_env:
            (clone_dir / "install.env").write_text('PROJECT_ID="my-gcp-project"\n')
        return home_dir, clone_dir, upstream_url, commits

    def _refresh_from_outside(self, home_dir, clone_dir, upstream_url, requested_ref):
        """Run refresh_existing_clone from a copy of upgrade.sh outside any checkout.

        KUBE_AGENTS_REPO_URL is overridden after sourcing, because upgrade.sh
        assigns it unconditionally.
        """
        outside_dir = home_dir.parent / "outside"
        outside_dir.mkdir(exist_ok=True)
        isolated_upgrade_sh = outside_dir / "upgrade.sh"
        isolated_upgrade_sh.write_text(_UPGRADE_SH.read_text())
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{isolated_upgrade_sh}"
KUBE_AGENTS_REPO_URL="{upstream_url}"
refresh_existing_clone "{clone_dir}" "{requested_ref}"
"""
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env={"HOME": str(home_dir), "PATH": os.environ["PATH"], **installer_report_env()},
            cwd=str(outside_dir),
        )

    def _head_of(self, clone_dir):
        return self._git("rev-parse", "HEAD", cwd=clone_dir)

    def test_the_clone_is_moved_to_the_requested_release(self):
        """The upgrade one-liner's whole point: an install at N ends up at N+1."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._refresh_from_outside(home_dir, clone_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("fetching '0.3.0'", proc.stdout)
        self.assertIn("Moved", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_the_install_env_in_the_clone_survives_the_move(self):
        """The configuration is why the clone is preferred, so the move must keep it."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.env").write_text('PROJECT_ID="my-gcp-project"\n')

        proc = self._refresh_from_outside(home_dir, clone_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((clone_dir / "install.env").read_text(), 'PROJECT_ID="my-gcp-project"\n')

    def test_a_clone_already_at_the_release_is_not_fetched_into(self):
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._refresh_from_outside(home_dir, clone_dir, upstream_url, "0.2.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already at '0.2.0'", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_dirty_clone_is_left_alone(self):
        """Local changes are never fetched over; the run stops at verify_local_source_ref instead."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.sh").write_text("local edits\n")

        proc = self._refresh_from_outside(home_dir, clone_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("the checkout is dirty", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_directory_that_is_not_a_kube_agents_repository_is_left_alone(self):
        """A repository that merely shares the directory name is never moved."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        unrelated = home_dir / "unrelated"
        unrelated.mkdir()
        self._git("init", "-b", "main", cwd=unrelated)
        self._git("config", "user.name", "Test", cwd=unrelated)
        self._git("config", "user.email", "test@example.com", cwd=unrelated)
        self._git("config", "commit.gpgsign", "false", cwd=unrelated)
        (unrelated / "README.md").write_text("not kube-agents\n")
        self._git("add", "README.md", cwd=unrelated)
        self._git("commit", "-m", "init", cwd=unrelated)
        before = self._head_of(unrelated)

        proc = self._refresh_from_outside(home_dir, unrelated, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("is not a kube-agents revision", proc.stdout)
        self.assertEqual(self._head_of(unrelated), before)

    def test_a_complete_clone_does_not_become_shallow(self):
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0", full_clone=True)

        proc = self._refresh_from_outside(home_dir, clone_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual(self._git("rev-parse", "--is-shallow-repository", cwd=clone_dir), "false")

    def test_the_tagless_arms_never_reach_the_clone(self):
        """--plan and --keep-image-tag still require a checkout; HOME is not a substitute.

        A CI job that checked out the ref it reconciles must keep that tree, so
        the preference for the installer's clone lives inside the arm that has a
        tag and no checkout, after the tagless refusal. The behaviour of that
        arm is covered below; this pins where it sits.
        """
        text = _UPGRADE_SH.read_text()
        tagless_refusal = text.index('--plan and --keep-image-tag have to run from a kube-agents checkout')
        clone_preference = text.index('refresh_existing_clone "$resolved_dir" "$expected_ref"')
        self.assertLess(tagless_refusal, clone_preference)

    def test_a_tagless_preview_refuses_even_with_an_install_checkout_in_home(self):
        """The behaviour the line order above is a proxy for.

        A string compare would keep passing if the refusal were moved below the
        clone preference but its text left where it is, so this runs the arm:
        HOME holds a checkout this script would happily adopt for a tagged run,
        and a tagless run still has to refuse rather than reach for it.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "", preview_flag="PARAM_PLAN")

        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn("have to run from a kube-agents checkout", combined)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertIsNone(self._reported(proc, "REPO_DIR"))

    def _acquire_from_outside(
        self, home_dir, upstream_url, requested_ref, preview_flag=None, cwd=None, baked_version=None
    ):
        """Run acquire_upgrade_sources from a copy of upgrade.sh outside any checkout.

        The copy is what makes the clone arm reachable: sourced from a directory
        with no scripts/installer/installer_common.sh, the script has no checkout
        of its own, which is the shape of `curl … | bash`.
        """
        outside_dir = home_dir.parent / "outside"
        outside_dir.mkdir(exist_ok=True)
        isolated_upgrade_sh = outside_dir / "upgrade.sh"
        isolated_upgrade_sh.write_text(_UPGRADE_SH.read_text())
        preview_line = f'{preview_flag}="true"' if preview_flag else ":"
        baked_line = f'BAKED_RELEASE_VERSION="{baked_version}"' if baked_version else ":"
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{isolated_upgrade_sh}"
KUBE_AGENTS_REPO_URL="{upstream_url}"
{preview_line}
{baked_line}
repo_dir=""
install_checkout=""
acquire_upgrade_sources repo_dir install_checkout "{requested_ref}"
echo "REPO_DIR=$repo_dir"
echo "INSTALL_CHECKOUT=$install_checkout"
"""
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env={"HOME": str(home_dir), "PATH": os.environ["PATH"], **installer_report_env()},
            cwd=str(cwd or outside_dir),
        )

    @staticmethod
    def _reported(proc, key):
        for line in proc.stdout.splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1]
        return None

    def test_the_install_checkout_becomes_the_upgrade_sources(self):
        """The documented one-liner: no checkout of its own, so it uses the install's."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_the_release_is_fetched_from_the_canonical_url_not_the_clones_origin(self):
        """A fork as `origin` must not decide what the tag means.

        Every other fixture clones $HOME/kube-agents from the same repository
        KUBE_AGENTS_REPO_URL names, so `fetch origin` and `fetch
        "$KUBE_AGENTS_REPO_URL"` could not be told apart. It matters more than
        it looks: a tag that arrives by fetch in this run is exempt from the
        remote_release_tag_commit cross-check (SOURCES_ADOPTED_CHECKOUT is set
        only for a ref the checkout already had), so a fetch from the fork would
        be applied as the release with no second opinion.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        git = self._git
        base = home_dir.parent
        fork_dir = base / "fork.git"
        fork_work = base / "fork-work"
        git("clone", "--bare", "--quiet", upstream_url, str(fork_dir), cwd=base)
        fork_url = fork_dir.as_uri()
        git("clone", "--quiet", fork_url, str(fork_work), cwd=base)
        git("config", "user.name", "Fork", cwd=fork_work)
        git("config", "user.email", "fork@example.com", cwd=fork_work)
        git("config", "commit.gpgsign", "false", cwd=fork_work)
        git("checkout", "--quiet", "--detach", "0.2.0", cwd=fork_work)
        (fork_work / "install.sh").write_text("fork's own 0.3.0\n")
        git("commit", "--quiet", "-am", "fork 0.3.0", cwd=fork_work)
        git("tag", "-f", "0.3.0", cwd=fork_work)
        git("push", "--quiet", "--force", fork_url, "refs/tags/0.3.0", cwd=fork_work)
        fork_commit = git("rev-parse", "0.3.0^{commit}", cwd=fork_work)
        self.assertNotEqual(fork_commit, commits["0.3.0"])
        git("remote", "set-url", "origin", fork_url, cwd=clone_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def _forge_local_tag(self, clone_dir, tag):
        """Give the clone a tag of its own that upstream does not agree with.

        The shape a fork fetch or a hand-run `git tag 0.3.0` leaves: the name
        resolves in the checkout's own object database, so every local
        resolution answers, and answers with the wrong commit.
        """
        self._git("tag", tag, "HEAD", cwd=clone_dir)
        return self._git("rev-parse", f"{tag}^{{commit}}", cwd=clone_dir)

    def test_a_locally_forged_release_tag_is_refused(self):
        """A tag the release did not create must not be applied as the release.

        Resolving the ref against the adopted checkout is what makes this
        reachable: before the upgrade reused a checkout it always fetched the
        tag from KUBE_AGENTS_REPO_URL, so "verified 0.3.0" meant the remote's
        0.3.0. Here the checkout carries its own.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        forged = self._forge_local_tag(clone_dir, "0.3.0")
        self.assertNotEqual(forged, commits["0.3.0"])

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn("Refusing to upgrade from", combined)
        self.assertIn(commits["0.3.0"], combined)
        self.assertNotIn("Verified upgrade scripts and image ref", combined)

    def test_a_preview_over_a_forged_tag_warns_instead_of_refusing(self):
        """Previews change nothing, so they report the disagreement and go on.

        Same split as the dirty-checkout branch immediately below it in
        verify_local_source_ref, and for the same reason.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        self._forge_local_tag(clone_dir, "0.3.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", preview_flag="PARAM_PLAN")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn(f"but {upstream_url} names {commits['0.3.0']}", combined)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def _annotate_upstream_release_tag(self, home_dir, tag, commit):
        """Make upstream's release tag an annotated one on the same commit; returns the tag object.

        The releases publish annotated tags, and the fixture's `git tag <release>`
        is lightweight. For a lightweight tag the remote's line is the commit
        itself, so only an annotated one shows whether the remote check reads
        the commit the tag names or the tag's own object.
        """
        # --git-dir, not cwd: a host with safe.bareRepository=explicit refuses to
        # enter a bare repository.
        upstream = ("--git-dir", str(home_dir.parent / "upstream.git"))
        identity = ("-c", "user.name=Release", "-c", "user.email=release@example.com", "-c", "tag.gpgsign=false")
        self._git(*upstream, *identity, "tag", "-f", "-a", "-m", f"Release {tag}", tag, commit, cwd=home_dir.parent)
        tag_object = self._git(*upstream, "rev-parse", tag, cwd=home_dir.parent)
        self.assertNotEqual(tag_object, commit)
        return tag_object

    def test_a_second_run_over_the_releases_annotated_tag_is_accepted(self):
        """A retry of the same upgrade must not be told the release's own tag is forged.

        The first run fetches the tag itself, so it is not cross-checked, and
        leaves it in the checkout. The second run adopts it and asks the remote,
        whose answer for an exact tag name is the tag object alone: the peeled
        entry has a name of its own.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        tag_object = self._annotate_upstream_release_tag(home_dir, "0.3.0", commits["0.3.0"])

        first = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self._git("cat-file", "-t", "0.3.0", cwd=clone_dir), "tag")

        second = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        combined = second.stdout + second.stderr
        self.assertEqual(second.returncode, 0, combined)
        self.assertNotIn("Refusing to upgrade from", combined)
        self.assertNotIn(tag_object, combined)
        self.assertEqual(self._reported(second, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_preview_over_the_releases_annotated_tag_does_not_warn(self):
        """The preview arm asks the same question, and warned where the real run refused."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        tag_object = self._annotate_upstream_release_tag(home_dir, "0.3.0", commits["0.3.0"])
        first = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", preview_flag="PARAM_PLAN")

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, combined)
        self.assertNotIn(f"but {upstream_url} names", combined)
        self.assertNotIn(tag_object, combined)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def test_a_forged_annotated_tag_is_refused_against_the_releases_annotated_tag(self):
        """Reading the peeled entry must not let a forged tag through, annotated or not.

        The refusal names the commit the release's tag names: the tag object is
        not something an operator can check out or compare.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        tag_object = self._annotate_upstream_release_tag(home_dir, "0.3.0", commits["0.3.0"])
        self._git(
            "-c", "user.name=Fork", "-c", "user.email=fork@example.com", "-c", "tag.gpgsign=false",
            "tag", "-a", "-m", "not the release", "0.3.0", "HEAD", cwd=clone_dir,
        )
        forged = self._git("rev-parse", "0.3.0^{commit}", cwd=clone_dir)
        self.assertNotEqual(forged, commits["0.3.0"])

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Refusing to upgrade from", combined)
        self.assertIn(f"names {commits['0.3.0']}", combined)
        self.assertNotIn(tag_object, combined)
        self.assertNotIn("Verified upgrade scripts and image ref", combined)

    def test_an_unreachable_remote_refuses_an_adopted_checkouts_tag(self):
        """When KUBE_AGENTS_REPO_URL cannot be reached, a real upgrade refuses an adopted tag."""
        home_dir, clone_dir, _, _ = self._existing_clone_fixture("0.2.0")
        self._forge_local_tag(clone_dir, "0.3.0")
        missing_remote = str(home_dir.parent / "does-not-exist.git")

        proc = self._acquire_from_outside(home_dir, missing_remote, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn(f"Could not ask {missing_remote} what '0.3.0' names", combined)
        self.assertIn("cannot be confirmed as the release", combined)
        self.assertNotIn("Verified upgrade scripts and image ref", combined)

    def test_a_preview_with_an_unreachable_remote_warns_and_trusts_the_local_tag(self):
        """A preview is the command an operator runs when the network is down, so it warns and goes on."""
        home_dir, clone_dir, _, _ = self._existing_clone_fixture("0.2.0")
        self._forge_local_tag(clone_dir, "0.3.0")
        missing_remote = str(home_dir.parent / "does-not-exist.git")

        proc = self._acquire_from_outside(
            home_dir, missing_remote, "0.3.0", preview_flag="PARAM_PLAN"
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn(f"Could not ask {missing_remote} what '0.3.0' names", combined)
        self.assertIn(f"so this preview is trusting the tag in {clone_dir}", combined)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def test_a_tag_the_remote_does_not_carry_is_refused_as_unpublished(self):
        """A reachable remote that lacks the tag is an answer, not a network failure.

        `git ls-remote` exits 0 with no output for a missing ref. Reporting that
        as "could not ask" sends the operator to retry the network, when the
        remedy is to delete the hand-made tag.
        """
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        self._forge_local_tag(clone_dir, "0.9.9")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.9.9")

        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn(f"{upstream_url} does not carry '0.9.9'", combined)
        self.assertIn(f"git -C {clone_dir} tag -d 0.9.9", combined)
        self.assertNotIn("Could not ask", combined)
        self.assertNotIn("Verified upgrade scripts and image ref", combined)

    def test_a_preview_over_a_tag_the_remote_does_not_carry_says_so(self):
        """The preview arm of the same answer: it warns and reads the local tag."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        self._forge_local_tag(clone_dir, "0.9.9")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.9.9", preview_flag="PARAM_PLAN")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn(f"{upstream_url} does not carry '0.9.9'", combined)
        self.assertNotIn("Could not ask", combined)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def test_an_adopted_checkout_at_a_commit_sha_skips_remote_tag_verification(self):
        """A 40-hex commit SHA is self-verifying (`! ref_is_commit_sha "$expected_ref"`),
        so `verify_local_source_ref` skips `remote_release_tag_commit` even when
        `SOURCES_ADOPTED_CHECKOUT="true"` and `KUBE_AGENTS_REPO_URL` is unreachable."""
        home_dir, clone_dir, _, commits = self._existing_clone_fixture("0.2.0")
        missing_remote = str(home_dir.parent / "does-not-exist.git")

        proc = self._acquire_from_outside(home_dir, missing_remote, commits["0.2.0"])

        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertNotIn("Could not ask", combined)
        self.assertIn(
            f"Verified upgrade scripts and image ref resolve to commit {commits['0.2.0']}.",
            combined,
        )
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def _acquire_then_exit(
        self, home_dir, upstream_url, requested_ref, exit_code, apply_started=False, between=""
    ):
        """Move the clone, then leave with a status, through the real EXIT trap.

        Written as one bash run rather than by calling restore_moved_checkout
        directly, because what is under test is the wiring: the bookkeeping
        acquire_upgrade_sources records, the condition cleanup applies to it,
        and the trap that gets it called at all.
        """
        outside_dir = home_dir.parent / "outside"
        outside_dir.mkdir(exist_ok=True)
        isolated_upgrade_sh = outside_dir / "upgrade.sh"
        isolated_upgrade_sh.write_text(_UPGRADE_SH.read_text())
        applied_line = 'UPGRADE_APPLY_STARTED="true"' if apply_started else ":"
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{isolated_upgrade_sh}"
KUBE_AGENTS_REPO_URL="{upstream_url}"
repo_dir=""
install_checkout=""
acquire_upgrade_sources repo_dir install_checkout "{requested_ref}"
{between}
{applied_line}
exit {exit_code}
"""
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env={"HOME": str(home_dir), "PATH": os.environ["PATH"], **installer_report_env()},
            cwd=str(outside_dir),
        )

    def test_a_run_that_fails_before_applying_returns_the_checkout(self):
        """Nothing reached the cluster, so the operator's directory goes back.

        Leaving the checkout on the new release after a refusal puts the next
        install.sh, uninstall.sh or hand-run terraform in that directory on an
        engine the install is not running.

        What this test covers is the mechanism: an exit before the gate was
        raised restores the checkout. Which refusals actually land on that side
        of the gate is a question about where each mode arm raises it, and
        UpgradeRunContractTest.test_the_apply_gate_sits_after_every_refusal_in_its_arm
        is what pins that.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_then_exit(home_dir, upstream_url, "0.3.0", exit_code=1)

        self.assertEqual(proc.returncode, 1)
        self.assertIn("Nothing was applied, so", proc.stdout)
        self.assertIn("was returned to", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_run_that_fails_before_applying_returns_a_branch_checkout_to_its_branch(self):
        """When `$HOME/kube-agents` was sitting on a branch (`main`) rather than
        detached at a tag, `restore_moved_checkout` returns it to that branch
        and reports `branch '<name>'`."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture(
            "0.2.0", full_clone=True
        )
        subprocess.run(
            ["git", "-C", str(clone_dir), "checkout", "-B", "main", "0.2.0", "--quiet"],
            check=True,
        )

        proc = self._acquire_then_exit(home_dir, upstream_url, "0.3.0", exit_code=1)

        self.assertEqual(proc.returncode, 1)
        self.assertIn("was returned to branch 'main'", proc.stdout)
        branch = subprocess.run(
            ["git", "-C", str(clone_dir), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(branch, "main")
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_an_adopted_checkout_whose_tag_was_fetched_by_this_run_sets_sources_fetched(self):
        """When `refresh_existing_clone` had to fetch the requested tag from
        `KUBE_AGENTS_REPO_URL` because `$HOME/kube-agents` did not already carry
        it, `acquire_upgrade_sources` leaves `SOURCES_ADOPTED_CHECKOUT=false` so
        `verify_local_source_ref` does not make a redundant `git ls-remote` call
        and cannot refuse the checkout as 'not fetched by this run'."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_then_exit(
            home_dir,
            upstream_url,
            "0.3.0",
            exit_code=0,
            between=(
                'echo "ADOPTED=$SOURCES_ADOPTED_CHECKOUT"\n'
                'KUBE_AGENTS_REPO_URL="file:///nonexistent-after-fetch"\n'
                'verify_local_source_ref "$repo_dir" "0.3.0"'
            ),
        )

        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("ADOPTED=false", proc.stdout)
        self.assertIn(
            f"Verified upgrade scripts and image ref resolve to commit {commits['0.3.0']}.",
            proc.stdout,
        )

    def test_a_run_that_fails_after_step3_secret_backfill_does_not_say_nothing_was_applied(self):
        """Step 3 (`backfill_session_kv_keys` / `backfill_sandbox_ssh_key`) patches
        `platform-agent-secrets` before `UPGRADE_APPLY_STARTED` is raised, so a
        refusal after step 3 still restores the checkout to the old release but
        must not claim 'Nothing was applied' to the cluster."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_then_exit(
            home_dir,
            upstream_url,
            "0.3.0",
            exit_code=1,
            between='SESSION_KV_KEYS_PATCHED="true"',
        )

        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("Nothing was applied", proc.stdout)
        self.assertIn("The new release was not applied (after reconciling Secret keys in step 3)", proc.stdout)
        self.assertIn("was returned to", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_run_that_has_started_applying_keeps_the_checkout_moved(self):
        """Once the cluster is moving, the checkout belongs on the new release."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_then_exit(home_dir, upstream_url, "0.3.0", exit_code=1, apply_started=True)

        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("was returned to", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_run_that_fails_after_tfvars_generation_restores_the_previous_tfvars(self):
        """A refusal after write_tfvars_from_state must not leave N+1's tfvars beside N's composition.

        terraform.tfvars is gitignored, so `git checkout <prev>` alone leaves
        the newly rendered file in place: a hand-run `terraform apply` in the
        returned checkout would then apply N+1's image_tag and variables with
        N's composition.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        tfvars = clone_dir / "terraform" / "examples" / "full-install" / "terraform.tfvars"
        tfvars.parent.mkdir(parents=True, exist_ok=True)
        tfvars.write_text('image_tag = "0.2.0"\n')

        proc = self._acquire_then_exit(
            home_dir,
            upstream_url,
            "0.3.0",
            exit_code=1,
            between=(
                'snapshot_moved_checkout_tfvars "${repo_dir}/terraform/examples/full-install/terraform.tfvars"\n'
                'printf \'image_tag = "0.3.0"\\n\' > "${repo_dir}/terraform/examples/full-install/terraform.tfvars"'
            ),
        )

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual(tfvars.read_text(), 'image_tag = "0.2.0"\n')

    def test_a_run_that_fails_after_tfvars_generation_removes_newly_created_tfvars(self):
        """When the checkout had no terraform.tfvars before the run, restoring removes the rendered one."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        tfvars = clone_dir / "terraform" / "examples" / "full-install" / "terraform.tfvars"
        tfvars.parent.mkdir(parents=True, exist_ok=True)

        proc = self._acquire_then_exit(
            home_dir,
            upstream_url,
            "0.3.0",
            exit_code=1,
            between=(
                'snapshot_moved_checkout_tfvars "${repo_dir}/terraform/examples/full-install/terraform.tfvars"\n'
                'printf \'image_tag = "0.3.0"\\n\' > "${repo_dir}/terraform/examples/full-install/terraform.tfvars"'
            ),
        )

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertFalse(tfvars.exists())

    def test_a_run_that_fails_after_helm_release_repair_notes_the_repair_in_the_restore_notice(self):
        """When `ensure_clean_helm_release` repairs a stuck `pending-*` release
        (`HELM_RELEASE_REPAIRED=true`) and the run then aborts before the new
        release is applied, `restore_moved_checkout` must note the Helm repair
        rather than claiming `Nothing was applied`."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_then_exit(
            home_dir,
            upstream_url,
            "0.3.0",
            exit_code=1,
            between='HELM_RELEASE_REPAIRED="true"',
        )

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertNotIn("Nothing was applied", proc.stdout)
        self.assertIn(
            "The new release was not applied (after repairing the pending Helm release)",
            proc.stdout,
        )

    def test_a_plain_directory_at_the_clone_path_is_not_adopted(self):
        """A stale bundle or a copied tree in HOME is not verified release sources.

        verify_local_source_ref accepts anything that is not a Git worktree once
        the baked version equals the requested ref — the default on a release
        copy — so adopting the directory on its existence alone would announce
        an unrelated tree as verified and then apply it to a live install.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        stale_bundle = home_dir / "kube-agents-plain"
        stale_bundle.mkdir()
        (stale_bundle / "install.sh").write_text("an unpacked bundle of some other release\n")
        # Give it an install.env so checkout_owns_run_config passes and only
        # is_kube_agents_clone stands between this directory and adoption.
        (stale_bundle / "install.env").write_text('PROJECT_ID="my-gcp-project"\n')
        # Put the plain directory where the upgrader looks.
        clone_dir.rename(home_dir / "kube-agents-real")
        stale_bundle.rename(clone_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", baked_version="0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertNotIn("baked official release", proc.stdout)
        self.assertEqual((clone_dir / "install.sh").read_text(), "an unpacked bundle of some other release\n")
        self.assertIn(commits["0.3.0"], proc.stdout)

    def test_an_unrelated_repository_at_the_clone_path_is_not_adopted(self):
        """Sharing the directory name or a generic root install.sh is not enough; HEAD has to track kube-agents' own installer layout."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        clone_dir.rename(home_dir / "kube-agents-real")
        clone_dir.mkdir()
        self._git("init", "-b", "main", cwd=clone_dir)
        self._git("config", "user.name", "Test", cwd=clone_dir)
        self._git("config", "user.email", "test@example.com", cwd=clone_dir)
        self._git("config", "commit.gpgsign", "false", cwd=clone_dir)
        (clone_dir / "README.md").write_text("not kube-agents\n")
        (clone_dir / "install.sh").write_text("#!/usr/bin/env bash\necho foreign installer\n")
        (clone_dir / "install.env").write_text('PROJECT_ID="my-gcp-project"\n')
        self._git("add", "README.md", "install.sh", cwd=clone_dir)
        self._git("commit", "-m", "init", cwd=clone_dir)
        before = self._head_of(clone_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), before)

    def test_a_plan_does_not_move_the_install_checkout(self):
        """--plan says it changes nothing, and the operator's checkout is part of nothing."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", preview_flag="PARAM_PLAN")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        # Still found, because the install's configuration lives in it.
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertIn("a preview does not move it", proc.stdout)

    def test_a_dry_run_does_not_move_the_install_checkout(self):
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", preview_flag="PARAM_DRY_RUN")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def test_a_preview_uses_the_checkout_when_nothing_has_to_move(self):
        """Fetching a second copy of what is already there would be waste, not safety."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.2.0", preview_flag="PARAM_PLAN")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertIn("already at '0.2.0'", proc.stdout)

    def test_a_run_from_outside_standing_in_the_install_checkout_moves_it(self):
        """Standing in ~/kube-agents when running an outside copy of upgrade.sh moves the checkout rather than failing the ref check."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0", cwd=clone_dir)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_plan_from_outside_standing_in_the_install_checkout_does_not_move_it(self):
        """An outside --plan copy run while standing in ~/kube-agents keeps it at its current ref and still finds install.env."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(
            home_dir, upstream_url, "0.3.0", preview_flag="PARAM_PLAN", cwd=clone_dir
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertIn("a preview does not move it", proc.stdout)

    def test_a_missing_cli_tool_does_not_move_the_install_checkout(self):
        """Like install.sh, missing CLI tools and conflicting preview flags fail before acquire_upgrade_sources moves ~/kube-agents."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        outside_dir = home_dir.parent / "outside"
        outside_dir.mkdir(exist_ok=True)
        # git and the core utilities are on PATH, so acquire_upgrade_sources
        # would fetch into and move the checkout if it ran; gcloud, kubectl and
        # helm are not, so the tool check must stop the run first. HEAD alone
        # cannot tell: restore_moved_checkout returns a moved checkout on any
        # pre-apply exit. So each run also asserts acquire never touched it.
        sterile_bin = create_minimal_tools_bin(home_dir.parent / "sterile")
        self.assertIsNotNone(shutil.which("git", path=str(sterile_bin)))
        isolated_upgrade_sh = outside_dir / "upgrade.sh"
        isolated_upgrade_sh.write_text(
            _UPGRADE_SH.read_text().replace(
                'KUBE_AGENTS_REPO_URL="https://github.com/gke-labs/kube-agents.git"',
                f'KUBE_AGENTS_REPO_URL="{upstream_url}"',
            )
        )
        isolated_env = get_isolated_test_env(
            overrides={
                "HOME": str(home_dir),
                "PATH": str(sterile_bin),
                "KUBE_AGENTS_INSTALL_ENV": "",
                "KUBE_AGENTS_LOCK_FILE": str(outside_dir / "upgrade.lock"),
            }
        )
        proc = subprocess.run(
            [shutil.which("bash") or "/bin/bash", str(isolated_upgrade_sh), "--image-tag=0.3.0", "--non-interactive"],
            capture_output=True,
            text=True,
            env=isolated_env,
            cwd=str(outside_dir),
        )
        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, combined)
        self.assertIn("Required CLI tool", combined)
        self.assertNotIn("Using existing repository", combined)
        self.assertNotIn("Moved ", combined)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

        conflicting = subprocess.run(
            [
                shutil.which("bash") or "/bin/bash",
                str(isolated_upgrade_sh),
                "--image-tag=0.3.0",
                "--dry-run",
                "--plan",
                "--non-interactive",
            ],
            capture_output=True,
            text=True,
            env=isolated_env,
            cwd=str(outside_dir),
        )
        combined = conflicting.stdout + conflicting.stderr
        self.assertEqual(conflicting.returncode, 1, combined)
        self.assertIn("--dry-run and --plan are different previews", combined)
        self.assertNotIn("Using existing repository", combined)
        self.assertNotIn("Moved ", combined)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def _acquire_through_a_real_pipe(
        self, home_dir, upstream_url, requested_ref, preview_flag=None, cwd=None, extra_env=None
    ):
        """Run acquire_upgrade_sources with the script arriving on stdin.

        The distinction this makes against _acquire_from_outside is the point:
        there the script is a file, so BASH_SOURCE[0] names it. Under
        `curl … | bash` there is no file: BASH_SOURCE[0] is empty at the top
        level, and inside a function, where acquire_upgrade_sources reads it,
        bash reports `main` or nothing on older releases and `$0` on 5.3 —
        `bash`, or the interpreter's path when invoked by path. None of them
        names a file of this script's, so sourcing a copy from disk cannot
        reach the arms a real pipe takes, whichever bash runs the suite.
        """
        preview_line = f'{preview_flag}="true"' if preview_flag else ":"
        piped = "\n".join(
            [
                "KUBE_AGENTS_SOURCE_ONLY=true",
                _UPGRADE_SH.read_text(),
                f'KUBE_AGENTS_REPO_URL="{upstream_url}"',
                preview_line,
                'repo_dir=""',
                'install_checkout=""',
                f'acquire_upgrade_sources repo_dir install_checkout "{requested_ref}"',
                'echo "REPO_DIR=$repo_dir"',
                'echo "INSTALL_CHECKOUT=$install_checkout"',
            ]
        )
        run_env = {"HOME": str(home_dir), "PATH": os.environ["PATH"], **installer_report_env()}
        if extra_env:
            run_env.update(extra_env)
        return subprocess.run(
            ["bash", "-s"],
            input=piped,
            capture_output=True,
            text=True,
            env=run_env,
            cwd=str(cwd or home_dir),
        )

    def test_a_real_pipe_from_inside_the_install_checkout_moves_it(self):
        """The documented one-liner, run the way the docs say: standing in the install checkout.

        BASH_SOURCE[0] is non-empty here, so the guard cannot be "is it set";
        it has to be "does it name a file".
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=clone_dir)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_real_pipe_plan_from_inside_the_install_checkout_does_not_move_it(self):
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_through_a_real_pipe(
            home_dir, upstream_url, "0.3.0", preview_flag="PARAM_PLAN", cwd=clone_dir
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))

    def test_a_real_pipe_from_a_neutral_directory_still_finds_the_install_checkout(self):
        """Nothing in the invocation directory, so HOME's checkout is the one to move."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        neutral = home_dir.parent / "neutral"
        neutral.mkdir(exist_ok=True)

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=neutral)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_real_pipe_in_a_dev_clone_without_install_env_moves_the_home_checkout(self):
        """A clean dev clone in $(pwd) carrying no install.env yields to ~/kube-agents."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.env").write_text('CLUSTER_NAME="home-install"\n')
        dev_clone = home_dir.parent / "dev-clone"
        self._git("clone", "--branch", "0.2.0", str(upstream_url), str(dev_clone), cwd=home_dir)

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=dev_clone)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(dev_clone), commits["0.2.0"])
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_a_real_pipe_in_a_dev_clone_with_no_home_checkout_does_not_move_the_dev_clone(self):
        """When neither $(pwd) nor ~/kube-agents holds install.env, a piped run does not detach the developer clone."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        shutil.rmtree(clone_dir)
        dev_clone = home_dir.parent / "dev-clone"
        self._git("clone", "--branch", "0.2.0", str(upstream_url), str(dev_clone), cwd=home_dir)

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=dev_clone)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(dev_clone), commits["0.2.0"])
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(dev_clone))

    def test_a_run_configured_from_pwd_install_env_does_not_adopt_the_home_checkout(self):
        """Standing in install B's directory (with install.env) fetches a temporary copy rather than moving or writing into ~/kube-agents."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.env").write_text('CLUSTER_NAME="install-a"\n')
        install_b = home_dir.parent / "install-b"
        install_b.mkdir(exist_ok=True)
        (install_b / "install.env").write_text('CLUSTER_NAME="install-b"\n')

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=install_b)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def test_a_run_configured_from_explicit_install_env_does_not_adopt_the_home_checkout(self):
        """An explicit KUBE_AGENTS_INSTALL_ENV outside ~/kube-agents does not adopt ~/kube-agents; pointing at ~/kube-agents/install.env does."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.env").write_text('CLUSTER_NAME="install-a"\n')
        external_env = home_dir.parent / "ci-install.env"
        external_env.write_text('CLUSTER_NAME="ci-install"\n')
        neutral = home_dir.parent / "neutral"
        neutral.mkdir(exist_ok=True)

        external_proc = self._acquire_through_a_real_pipe(
            home_dir,
            upstream_url,
            "0.3.0",
            cwd=neutral,
            extra_env={"KUBE_AGENTS_INSTALL_ENV": str(external_env)},
        )
        self.assertEqual(external_proc.returncode, 0, external_proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual(self._reported(external_proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(external_proc, "REPO_DIR"), str(clone_dir))

        home_proc = self._acquire_through_a_real_pipe(
            home_dir,
            upstream_url,
            "0.3.0",
            cwd=neutral,
            extra_env={"KUBE_AGENTS_INSTALL_ENV": str(clone_dir / "install.env")},
        )
        self.assertEqual(home_proc.returncode, 0, home_proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual(self._reported(home_proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._reported(home_proc, "REPO_DIR"), str(clone_dir))

    def test_install_env_pointing_at_the_checkout_by_another_name_still_adopts_it(self):
        """The variable names a file, not a spelling.

        A symlink is the shape a CI step leaves when it stages the install's
        config under a fixed path, and a relative path is the shape a hand-run
        upgrade leaves. Both name the checkout's own install.env; comparing the
        strings would answer "no" and send the run to a temporary clone, which
        is the one thing this arm exists to avoid.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.env").write_text('CLUSTER_NAME="install-a"\n')
        linked_env = home_dir.parent / "staged-install.env"
        linked_env.symlink_to(clone_dir / "install.env")
        neutral = home_dir.parent / "neutral"
        neutral.mkdir(exist_ok=True)

        proc = self._acquire_through_a_real_pipe(
            home_dir,
            upstream_url,
            "0.3.0",
            cwd=neutral,
            extra_env={"KUBE_AGENTS_INSTALL_ENV": str(linked_env)},
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

        subprocess.run(["git", "-C", str(clone_dir), "checkout", "--quiet", "0.2.0"], check=True)
        rel_env = os.path.relpath(clone_dir / "install.env", neutral)
        rel_proc = self._acquire_through_a_real_pipe(
            home_dir,
            upstream_url,
            "0.3.0",
            cwd=neutral,
            extra_env={"KUBE_AGENTS_INSTALL_ENV": rel_env},
        )
        self.assertEqual(rel_proc.returncode, 0, rel_proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual(self._reported(rel_proc, "INSTALL_CHECKOUT"), str(clone_dir))
        self.assertEqual(self._reported(rel_proc, "REPO_DIR"), str(clone_dir))

    def test_a_home_checkout_without_install_env_is_not_moved(self):
        """A clone in ~/kube-agents carrying no install.env is not detached onto the release before main() refuses."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0", with_install_env=False)
        neutral = home_dir.parent / "neutral"
        neutral.mkdir(exist_ok=True)

        proc = self._acquire_through_a_real_pipe(home_dir, upstream_url, "0.3.0", cwd=neutral)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual(self._reported(proc, "INSTALL_CHECKOUT"), "")
        self.assertNotEqual(self._reported(proc, "REPO_DIR"), str(clone_dir))

    def _whole_run_through_a_real_pipe(
        self, home_dir, upstream_url, args, cwd=None, gcloud_exit=0, extra_env=None
    ):
        """Run main() end to end, with the script arriving on stdin.

        Everything above this point stops at a function boundary: the
        acquisition tests call acquire_upgrade_sources and read what it set, and
        ConfigurationLookupOrderTest calls resolve_install_env_file with
        directories it chose itself. The line that hands one to the other is
        main()'s alone, and only a whole run executes it.

        The remote is the fixture's bare repository, substituted into the piped
        text because upgrade.sh assigns KUBE_AGENTS_REPO_URL unconditionally and
        a run that reached github.com would not be hermetic. The CLI tools are
        stubs: this is about what the run reads before it touches a cluster.
        """
        base = home_dir.parent
        stub_bin = base / "stub-bin"
        stub_bin.mkdir(exist_ok=True)
        for tool, exit_code in (
            ("gcloud", gcloud_exit),
            ("kubectl", 0),
            ("helm", 0),
            ("terraform", 0),
            ("jq", 0),
        ):
            # Each call is recorded, so a run stopped by a failing stub can be
            # pinned to the call that stopped it.
            stub = stub_bin / tool
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{base / (tool + ".calls")}"\n'
                f"exit {exit_code}\n"
            )
            stub.chmod(0o755)
        neutral = base / "neutral"
        neutral.mkdir(exist_ok=True)
        script = _UPGRADE_SH.read_text()
        default_remote = 'KUBE_AGENTS_REPO_URL="https://github.com/gke-labs/kube-agents.git"'
        self.assertIn(default_remote, script, "the remote is no longer a plain assignment to substitute")
        env = get_isolated_test_env(
            overrides={
                "HOME": str(home_dir),
                "KUBE_AGENTS_LOCK_FILE": str(base / "upgrade.lock"),
            },
            bin_dir=str(stub_bin),
        )
        # The run has to resolve the file for itself; a pointer in the
        # developer's environment would answer before the hand-off did.
        env.pop("KUBE_AGENTS_INSTALL_ENV", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-s", "--", *args],
            input=script.replace(default_remote, f'KUBE_AGENTS_REPO_URL="{upstream_url}"', 1),
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd or neutral),
        )

    def test_a_piped_preview_reads_the_configuration_out_of_the_install_checkout(self):
        """The whole of #1754 in one run: sources from HOME, configuration too.

        A preview builds its own sources, so repo_dir is a temporary clone with
        no install.env in it — which is exactly the shape that used to make the
        upgrade one-liner refuse. The install checkout is the last place the
        resolution looks, after KUBE_AGENTS_INSTALL_ENV, repo_dir and the working
        directory, and the project below is proof the file was not merely found
        but read.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture(
            "0.2.0", real_installer_common=True
        )

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            ["--image-tag=0.3.0", "--upgrade-mode=operator", "--dry-run", "--non-interactive"],
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, combined)
        self.assertIn(f"Loaded install configuration from: {clone_dir}/install.env", combined)
        self.assertIn("GCP Target Project", combined)
        self.assertIn("my-gcp-project", combined)
        # A preview changes nothing, including where the install's checkout sits.
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_piped_preview_without_any_install_env_says_where_it_looked(self):
        """The negative control: the same run, with nothing to find.

        Without it the assertion above could pass on a resolution that names the
        file for reasons of its own, rather than because the hand-off carried
        the install checkout into it. A checkout with no install.env is not
        adopted at all, so the only directory left to search is this run's own
        temporary clone — and the warning names it.

        The preview then refuses, exactly as the real run would: a preview of a
        run that cannot happen would be worth nothing, and the skill offers
        --dry-run as the pre-flight check.
        """
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture(
            "0.2.0", with_install_env=False, real_installer_common=True
        )

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            ["--image-tag=0.3.0", "--upgrade-mode=operator", "--dry-run", "--non-interactive"],
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, combined)
        self.assertIn("No install configuration (install.env) was found in", combined)
        self.assertNotIn("Loaded install configuration from", combined)
        self.assertNotIn(str(clone_dir), combined.split("was found in", 1)[1])
        self.assertIn("Refusing to upgrade without the installation's configuration", combined)
        self.assertNotIn("Dry-Run Upgrade Plan Preview", combined)

    def test_a_piped_upgrade_gets_past_the_refusal_that_sent_1754_here(self):
        """The reported failure, run: `curl … | bash` after a documented install.

        Unlike the preview above, a real run adopts the install checkout onto
        the requested ref and relies on restore_moved_checkout to roll it back
        if the run fails before applying. So this is a real run, stopped at the
        first thing that needs a cluster: the credentials fetch. What it owes is
        the ground it covered before that — configuration loaded, no refusal —
        and the checkout it detached handed back, since nothing was applied.

        It is not the test that pins the hand-off's second argument: a real run
        adopts the install checkout as its sources, so repo_dir and
        install_checkout are the same directory and either would find the file.
        The preview is where they differ, and where dropping the argument
        brings the refusal back.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture(
            "0.2.0", real_installer_common=True
        )

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            ["--image-tag=0.3.0", "--upgrade-mode=operator", "--non-interactive"],
            gcloud_exit=1,
        )

        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"Loaded install configuration from: {clone_dir}/install.env", combined)
        self.assertNotIn("Refusing to upgrade without", combined)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        # Stopped where the docstring says: the credentials fetch is the last
        # thing the run asked gcloud for, and no cluster tool was reached. A
        # refusal earlier in main() would also exit non-zero and restore the
        # checkout, so without this the assertions above could not tell.
        base = home_dir.parent
        gcloud_log = base / "gcloud.calls"
        self.assertTrue(gcloud_log.exists(), "the run stopped before it called gcloud at all")
        gcloud_calls = gcloud_log.read_text().splitlines()
        self.assertTrue(gcloud_calls[-1].startswith("container clusters get-credentials"), gcloud_calls)
        for tool in ("kubectl", "helm", "terraform"):
            self.assertFalse((base / f"{tool}.calls").exists(), f"{tool} ran before the credentials fetch")

    def _fixture_configured_for(self, cluster):
        """A clone whose install.env belongs to a named install."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture(
            "0.2.0", real_installer_common=True
        )
        (clone_dir / "install.env").write_text(
            f'PROJECT_ID="my-gcp-project"\nCLUSTER_NAME="{cluster}"\n'
        )
        return home_dir, clone_dir, upstream_url, commits

    def test_a_run_refuses_when_the_configuration_belongs_to_another_install(self):
        """Two installs on one workstation, and the piped run has nowhere to stand.

        The lookup order is what usually keeps the configuration and the target
        in step — standing in an install's directory upgrades that install — and
        the one-liner has no directory to stand in, so whatever is in
        $HOME/kube-agents is loaded however the flags aim the run. A full
        upgrade re-renders the PlatformAgent CR out of that file, so this is not
        just the wrong install: it is one install's chat space, allowed users
        and model provider written into another.
        """
        home_dir, clone_dir, upstream_url, commits = self._fixture_configured_for("install-a")

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            [
                "--image-tag=0.3.0",
                "--upgrade-mode=operator",
                "--non-interactive",
                "--gke-cluster-name=install-b",
            ],
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, combined)
        self.assertIn("records a different install than the flags name", combined)
        self.assertIn("--gke-cluster-name=install-b, but CLUSTER_NAME=install-a", combined)
        # Refused before anything was applied, so the checkout goes back.
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_preview_over_another_installs_configuration_warns_and_goes_on(self):
        """Previews change nothing, so they report the disagreement and continue.

        The same split the dirty checkout and the release-tag cross-check take:
        the operator asked what would happen, and the answer includes which file
        the run would have read.
        """
        home_dir, clone_dir, upstream_url, _ = self._fixture_configured_for("install-a")

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            [
                "--image-tag=0.3.0",
                "--upgrade-mode=operator",
                "--non-interactive",
                "--dry-run",
                "--gke-cluster-name=install-b",
            ],
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, combined)
        self.assertIn("was written for another install", combined)
        self.assertIn("--gke-cluster-name=install-b, but CLUSTER_NAME=install-a", combined)
        self.assertIn("Dry-Run Upgrade Plan Preview", combined)

    def test_a_plan_refuses_when_the_configuration_belongs_to_another_install(self):
        """Unlike --dry-run, --plan renders terraform.tfvars and runs lifecycle.sh plan.

        When the checkout in $HOME/kube-agents is already at the target ref,
        acquire_upgrade_sources adopts it for --plan too; letting --plan proceed
        over a coordinate conflict would rewrite install A's terraform.tfvars
        and .terraform/ backend for cluster B while diffing B's state against
        A's configuration.
        """
        home_dir, clone_dir, upstream_url, _ = self._fixture_configured_for("install-a")
        tfvars = clone_dir / "terraform" / "examples" / "full-install" / "terraform.tfvars"
        tfvars.parent.mkdir(parents=True, exist_ok=True)
        tfvars.write_text('cluster_name = "install-a"\n')

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            [
                "--image-tag=0.2.0",
                "--plan",
                "--non-interactive",
                "--gke-cluster-name=install-b",
            ],
        )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, combined)
        self.assertNotIn("Required CLI tool", combined)
        self.assertIn("records a different install than the flags name", combined)
        self.assertEqual(tfvars.read_text(), 'cluster_name = "install-a"\n')

    def test_a_flag_that_agrees_with_the_configuration_is_not_a_conflict(self):
        """The ordinary case: the documented one-liner names its own install.

        Without this the refusal above could be firing on the flag's presence
        rather than on a disagreement, and every documented upgrade would stop.
        """
        home_dir, clone_dir, upstream_url, commits = self._fixture_configured_for("install-a")

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            [
                "--image-tag=0.3.0",
                "--upgrade-mode=operator",
                "--non-interactive",
                "--gke-cluster-name=install-a",
                "--gcp-project-id=my-gcp-project",
            ],
            gcloud_exit=1,
        )

        combined = proc.stdout + proc.stderr
        self.assertNotIn("another install", combined)
        self.assertNotIn("Refusing to upgrade", combined)
        # It stopped where the previous test's run did: at the credentials fetch.
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_a_shell_exported_coordinate_is_not_mistaken_for_a_key_in_install_env(self):
        """An ambient `export REGION=...` in the caller's shell is not a key in
        install.env, so when install.env omits REGION and the caller passes
        --gcp-region, the cross-check must not blame install.env for a value the
        file never recorded."""
        home_dir, clone_dir, upstream_url, commits = self._fixture_configured_for("install-a")

        proc = self._whole_run_through_a_real_pipe(
            home_dir,
            upstream_url,
            [
                "--image-tag=0.3.0",
                "--upgrade-mode=operator",
                "--non-interactive",
                "--gke-cluster-name=install-a",
                "--gcp-project-id=my-gcp-project",
                "--gcp-region=us-central1",
            ],
            gcloud_exit=1,
            extra_env={"REGION": "europe-west1"},
        )

        combined = proc.stdout + proc.stderr
        self.assertNotIn("records a different install", combined)
        self.assertNotIn("was written for another install", combined)
        self.assertNotIn("Refusing to upgrade", combined)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])


class ConfigurationLookupOrderTest(unittest.TestCase):
    """Which install.env an upgrade loads, when more than one is reachable.

    install.sh resolves: KUBE_AGENTS_INSTALL_ENV -> the script's own checkout ->
    $(pwd) -> the clone in HOME. The upgrade had only the first and the last, and
    when it gained $(pwd) it put the HOME checkout ahead of it — so with two
    installs on one workstation, standing in B's directory and passing
    --gke-cluster-name=B loaded A's chat space, allowed users, model provider,
    NAMESPACE and GitOps repo out of ~/kube-agents/install.env.
    """

    _INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"

    def _resolve(self, repo_dir, install_checkout, cwd, home=None, install_env_var=None):
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"
# default_install_env_file is the last candidate, and it lives here.
source "{self._INSTALLER_COMMON}"
resolve_install_env_file "{repo_dir}" "{install_checkout}"
"""
        env = {"HOME": str(home if home is not None else cwd), "PATH": os.environ["PATH"], **installer_report_env()}
        if install_env_var is not None:
            env["KUBE_AGENTS_INSTALL_ENV"] = str(install_env_var)
        proc = subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def _layout(self):
        """A run's own sources, the operator's working directory, and the install checkout."""
        temp_dir = tempfile.TemporaryDirectory(prefix="install-env-order-")
        self.addCleanup(temp_dir.cleanup)
        # Resolved, as in _existing_clone_fixture: the working-directory arm
        # reports "$(pwd)/install.env", the physical path.
        base = pathlib.Path(temp_dir.name).resolve()
        for name in ("sources", "cwd", "checkout", "home"):
            (base / name).mkdir()
        (base / "home" / "kube-agents").mkdir()
        return base

    def test_the_explicit_pointer_wins(self):
        base = self._layout()
        named = base / "named.env"
        named.write_text("")
        (base / "sources" / "install.env").write_text("")
        (base / "cwd" / "install.env").write_text("")
        (base / "checkout" / "install.env").write_text("")

        resolved = self._resolve(base / "sources", base / "checkout", base / "cwd", home=base / "home", install_env_var=named)

        self.assertEqual(resolved, str(named))

    def test_the_run_s_own_checkout_wins_over_the_working_directory(self):
        """Running ./upgrade.sh from a checkout loads that checkout's configuration."""
        base = self._layout()
        (base / "sources" / "install.env").write_text("")
        (base / "cwd" / "install.env").write_text("")

        resolved = self._resolve(base / "sources", base / "checkout", base / "cwd", home=base / "home")

        self.assertEqual(resolved, str(base / "sources" / "install.env"))

    def test_the_working_directory_wins_over_the_install_checkout(self):
        """The regression this order exists to stop: two installs, one $HOME/kube-agents.

        The piped run's sources ARE the install checkout, so preferring the
        sources' directory would silently load the wrong install's chat space,
        allowed users and namespace.
        """
        base = self._layout()
        (base / "cwd" / "install.env").write_text("")
        (base / "checkout" / "install.env").write_text("")

        resolved = self._resolve(base / "checkout", base / "checkout", base / "cwd", home=base / "home")

        self.assertEqual(resolved, str(base / "cwd" / "install.env"))

    def test_the_install_checkout_is_used_when_nothing_is_nearer(self):
        """The documented one-liner, run from a directory with no configuration in it."""
        base = self._layout()
        (base / "checkout" / "install.env").write_text("")

        resolved = self._resolve(base / "checkout", base / "checkout", base / "cwd", home=base / "home")

        self.assertEqual(resolved, str(base / "checkout" / "install.env"))

    def test_a_checkout_run_without_its_own_install_env_does_not_reach_into_home(self):
        """Running `./upgrade.sh` from a fresh git clone or unpacked bundle leaves
        `install_checkout` empty in `acquire_upgrade_sources`. Matching
        `install.sh`'s `_resolve_repo_dir_for_state`, a checkout run with no
        `install.env` of its own must return its own default path (and refuse in
        `main()`) rather than loading a different install's configuration from
        `$HOME/kube-agents/install.env`."""
        base = self._layout()
        (base / "home" / "kube-agents" / "install.env").write_text("")

        resolved = self._resolve(base / "sources", "", base / "cwd", home=base / "home")

        self.assertEqual(resolved, str(base / "sources" / "install.env"))

    def test_with_nothing_anywhere_it_names_the_sources_directory(self):
        """Nothing to load: the refusal that follows names where one would live."""
        base = self._layout()

        resolved = self._resolve(base / "sources", "", base / "cwd", home=base / "home")

        self.assertEqual(resolved, str(base / "sources" / "install.env"))

    def test_upgrade_never_references_retired_vars_sh(self):
        """k8s-operator/scripts/vars.sh is retired and never read, written, or inspected by upgrade.sh or installer_common.sh."""
        for path in (_UPGRADE_SH, self._INSTALLER_COMMON):
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotIn("k8s-operator/scripts/vars.sh", text)
                self.assertNotIn("load_legacy_vars_file", text)


class FrontDoorsAgreeOnTheInstallCheckoutTest(unittest.TestCase):
    """install.sh and upgrade.sh have to find and move the same checkout.

    These helpers cannot live in scripts/installer/installer_common.sh, which is
    sourced out of the very checkout they go and find, so each front door
    carries a copy — the arrangement installer_common.sh already describes for
    the install.env loader. Copies drift, so they are pinned here.
    """

    _INSTALL_SH = _REPO_ROOT / "install.sh"

    @staticmethod
    def _function_text(source, name):
        opening = f"\n{name}() {{\n"
        start = source.index(opening) + 1
        end = source.index("\n}\n", start) + len("\n}\n")
        return source[start:end]

    def test_the_helpers_are_identical(self):
        install_sh = self._INSTALL_SH.read_text()
        upgrade_sh = _UPGRADE_SH.read_text()
        for name in ("fetch_source_ref", "refresh_existing_clone"):
            with self.subTest(function=name):
                self.assertEqual(
                    self._function_text(install_sh, name),
                    self._function_text(upgrade_sh, name),
                    f"{name} has drifted between install.sh and upgrade.sh",
                )

    def test_the_clone_constants_are_identical(self):
        install_sh = self._INSTALL_SH.read_text()
        upgrade_sh = _UPGRADE_SH.read_text()
        for constant in ("KUBE_AGENTS_CLONE_MARKER", "KUBE_AGENTS_FETCH_DEPTH_OPT"):
            with self.subTest(constant=constant):
                pattern = rf'^{constant}="([^"]+)"$'
                install_value = re.search(pattern, install_sh, re.MULTILINE)
                upgrade_value = re.search(pattern, upgrade_sh, re.MULTILINE)
                self.assertIsNotNone(install_value, f"install.sh does not declare {constant}")
                self.assertIsNotNone(upgrade_value, f"upgrade.sh does not declare {constant}")
                self.assertEqual(install_value.group(1), upgrade_value.group(1))

    def test_both_front_doors_name_the_same_directory(self):
        """The message HOME:? carries differs; the path it builds may not."""
        with tempfile.TemporaryDirectory(prefix="front-doors-install-env-") as env_dir:
            empty_install_env = pathlib.Path(env_dir) / "install.env"
            empty_install_env.write_text("")
            paths = {}
            for script in (self._INSTALL_SH, _UPGRADE_SH):
                proc = subprocess.run(
                    ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{script}"; kube_agents_clone_dir'],
                    capture_output=True,
                    text=True,
                    env={
                        "HOME": "/h",
                        "PATH": os.environ["PATH"],
                        "KUBE_AGENTS_INSTALL_ENV": str(empty_install_env),
                        **installer_report_env(),
                    },
                    cwd=str(_REPO_ROOT),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                paths[script.name] = proc.stdout.strip()
        self.assertEqual(paths["install.sh"], "/h/kube-agents")
        self.assertEqual(paths["upgrade.sh"], paths["install.sh"])
        # uninstall.sh takes its lock at source time, so only its definition
        # is evaluated rather than the whole script sourced.
        definition = re.search(
            r"^kube_agents_clone_dir\(\) \{.*\}$", (_REPO_ROOT / "uninstall.sh").read_text(), re.MULTILINE
        )
        self.assertIsNotNone(definition, "uninstall.sh does not define kube_agents_clone_dir")
        proc = subprocess.run(
            ["bash", "-c", f"set -u\n{definition.group(0)}\nkube_agents_clone_dir"],
            capture_output=True,
            text=True,
            env={"HOME": "/h", "PATH": os.environ["PATH"], **installer_report_env()},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), paths["install.sh"])


class UpgradeRunsAreSerialisedTest(unittest.TestCase):
    """install.sh and upgrade.sh share one checkout lock; uninstall.sh has its own.

    Both install.sh and upgrade.sh move $HOME/kube-agents onto the release they
    are applying (each through its own `refresh_existing_clone`; upgrade.sh
    also returns it with `restore_moved_checkout` on a pre-apply refusal) and
    write `terraform.tfvars` inside it, so an install and an upgrade running at
    once would take turns moving that one checkout while both read terraform
    and charts out of it.
    """

    _FRONT_DOORS = ("install.sh", "uninstall.sh", "upgrade.sh")

    def test_install_and_upgrade_share_the_checkout_lock(self):
        """install.sh and upgrade.sh lock the same file; uninstall.sh locks its own."""
        defaults = {}
        for name in self._FRONT_DOORS:
            with self.subTest(script=name):
                text = (_REPO_ROOT / name).read_text()
                match = re.search(
                    r'LOCK_FILE="(?:\$\{KUBE_AGENTS_(?:UNINSTALL_)?LOCK_FILE:-)?([^"}]+)\}?"', text
                )
                self.assertIsNotNone(match, f"{name} takes no lock ({len(text)} chars read)")
                self.assertIn("flock -n 200", text, f"{name}'s lock waits instead of reporting")
                defaults[name] = match.group(1)
        self.assertEqual(defaults["install.sh"], "/tmp/kube-agents-install.lock")
        self.assertEqual(defaults["upgrade.sh"], defaults["install.sh"])
        self.assertEqual(defaults["uninstall.sh"], "/tmp/kube-agents-uninstall.lock")

    def test_the_lock_is_not_taken_when_the_script_is_only_sourced(self):
        """The suite sources upgrade.sh; a lock at source time would serialise it
        against itself, and against any upgrade running on the same machine.

        This pins the guard's placement; the behaviour itself (a source-only
        load with the lock held still succeeds) is asserted in
        test_a_second_run_stops_while_the_first_holds_the_lock."""
        text = _UPGRADE_SH.read_text()
        guard = text.index('if [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ] && command -v flock')
        self.assertLess(guard, text.index("flock -n 200"))

    def test_a_second_run_stops_while_the_first_holds_the_lock(self):
        """The property, not its spelling: with the lock held, the run reports and exits."""
        if shutil.which("flock") is None:
            self.skipTest("flock is not available on this host")
        with tempfile.TemporaryDirectory(prefix="upgrade-lock-") as tmp:
            lock_file = pathlib.Path(tmp) / "upgrade.lock"
            lock_file.touch()
            # Its own session, so the whole group can be killed: flock(1) runs
            # `sleep` as a child that inherits the locked descriptor, and
            # killing flock alone would leave that child holding the lock.
            holder = subprocess.Popen(
                ["flock", str(lock_file), "-c", "sleep 30"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                # Given a moment to take it: flock(1) opens the file and blocks
                # before exec'ing, and a race here would test nothing at all.
                deadline = time.time() + 10
                while time.time() < deadline:
                    probe = subprocess.run(
                        ["flock", "-n", str(lock_file), "-c", "true"], capture_output=True
                    )
                    if probe.returncode != 0:
                        break
                    time.sleep(0.05)
                else:
                    self.fail("the holder never took the lock")

                proc = subprocess.run(
                    ["bash", "-s", "--", "--help"],
                    input=_UPGRADE_SH.read_text(),
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(
                        overrides={"KUBE_AGENTS_LOCK_FILE": str(lock_file), "HOME": tmp}
                    ),
                    cwd=tmp,
                )
                # And the source-only load the suite relies on is not stopped by
                # the same held lock.
                sourced = subprocess.run(
                    ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"; echo SOURCED'],
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(
                        overrides={"KUBE_AGENTS_LOCK_FILE": str(lock_file), "HOME": tmp}
                    ),
                    cwd=tmp,
                )
            finally:
                os.killpg(holder.pid, signal.SIGKILL)
                holder.wait()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Another instance of the kube-agents installer or upgrade", proc.stdout + proc.stderr)
        self.assertEqual(sourced.returncode, 0, sourced.stdout + sourced.stderr)
        self.assertIn("SOURCED\n", sourced.stdout)
        self.assertNotIn("Another instance", sourced.stdout + sourced.stderr)

    def test_a_free_lock_lets_the_run_through(self):
        """The control: the same run with nothing holding the lock answers normally."""
        if shutil.which("flock") is None:
            self.skipTest("flock is not available on this host")
        with tempfile.TemporaryDirectory(prefix="upgrade-lock-free-") as tmp:
            lock_file = pathlib.Path(tmp) / "upgrade.lock"
            proc = subprocess.run(
                ["bash", "-s", "--", "--help"],
                input=_UPGRADE_SH.read_text(),
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_LOCK_FILE": str(lock_file), "HOME": tmp}
                ),
                cwd=tmp,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Another instance", proc.stdout + proc.stderr)


class PipedUpgradeResolvesItsSourcesTest(unittest.TestCase):
    def test_a_piped_run_does_not_abort_on_an_unset_bash_source(self):
        """Under `curl | bash` with `set -u`, BASH_SOURCE[0] may name no file.

        install.sh has always defaulted it; upgrade.sh did not, so the source
        resolution could abort with an unbound variable instead of reporting
        what was wrong. --keep-image-tag reaches that resolution and then stops
        for its own, expected reason.
        """
        with tempfile.TemporaryDirectory(prefix="outside-checkout-") as outside:
            empty_install_env = pathlib.Path(outside) / "pinned-install.env"
            empty_install_env.write_text("")
            lock_file = pathlib.Path(outside) / "upgrade.lock"
            # main() checks its CLI tools before resolving sources, the way
            # install.sh does. Stub them, so this test reads the source
            # resolution it is about on any host, rather than whichever tool the
            # runner happens to be missing. The list has to be upgrade.sh's
            # required_tools for this mode, not a subset: the default mode is
            # full, which asks for jq as well since the harness step reads the
            # release's plugin image tags with it, and a host without jq would
            # otherwise stop at the tool gate and fail the assertion below on a
            # message that has nothing to do with what is under test.
            stub_bin = pathlib.Path(outside) / "bin"
            stub_bin.mkdir()
            for tool in ("gcloud", "kubectl", "helm", "jq", "terraform"):
                stub = stub_bin / tool
                stub.write_text("#!/usr/bin/env bash\nexit 0\n")
                stub.chmod(0o755)
            proc = subprocess.run(
                ["bash", "-s", "--", "--keep-image-tag", "--non-interactive", "--gcp-project-id=my-gcp-project"],
                input=_UPGRADE_SH.read_text(),
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={
                        "KUBE_AGENTS_INSTALL_ENV": str(empty_install_env),
                        "KUBE_AGENTS_LOCK_FILE": str(lock_file),
                        "IMAGE_TAG": "",
                    },
                    bin_dir=str(stub_bin),
                ),
                cwd=outside,
            )
        combined = proc.stdout + proc.stderr
        self.assertNotIn("unbound variable", combined)
        self.assertNotIn("Required CLI tool", combined)
        self.assertIn("have to run from a kube-agents checkout", combined)


class ExplicitInstallEnvPointerTest(unittest.TestCase):
    """An explicit KUBE_AGENTS_INSTALL_ENV naming a file that is not there.

    The lookup order used to hand the nonexistent path to load_install_env,
    which returned 1 silently, and the run ended at "No install configuration
    (install.env) was found in <a directory the operator never chose>" — with
    "point KUBE_AGENTS_INSTALL_ENV at one" as the advice, which is what they
    had just done. On a piped run it was worse: the pointer also makes
    checkout_owns_run_config reject $HOME/kube-agents, so the run first cloned
    the engine into /tmp and then blamed that temporary directory.
    """

    def _run_piped(self, install_env, cwd, home=None, image_tag_args=("--keep-image-tag",)):
        stub_bin = pathlib.Path(cwd) / "bin"
        stub_bin.mkdir(exist_ok=True)
        # The tool gate sits after the refusal under test, but a host missing
        # one of these would still reach it if the refusal ever moved, and the
        # assertions below would then read a message about the wrong thing.
        for tool in ("gcloud", "kubectl", "helm", "jq", "terraform", "git"):
            stub = stub_bin / tool
            stub.write_text("#!/usr/bin/env bash\necho \"STUB $0 $*\"\nexit 0\n")
            stub.chmod(0o755)
        overrides = {
            "KUBE_AGENTS_INSTALL_ENV": str(install_env),
            "KUBE_AGENTS_LOCK_FILE": str(pathlib.Path(cwd) / "upgrade.lock"),
            "IMAGE_TAG": "",
        }
        if home is not None:
            overrides["HOME"] = str(home)
        return subprocess.run(
            ["bash", "-s", "--", *image_tag_args, "--non-interactive"],
            input=_UPGRADE_SH.read_text(),
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides=overrides, bin_dir=str(stub_bin)),
            cwd=str(cwd),
        )

    def test_a_pointer_at_a_missing_file_is_refused_by_the_name_the_operator_gave(self):
        with tempfile.TemporaryDirectory(prefix="mistyped-pointer-") as outside:
            missing = pathlib.Path(outside) / "kube-agnets" / "install.env"
            proc = self._run_piped(missing, outside)

        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, combined)
        self.assertIn(str(missing), combined)
        self.assertIn("which does not exist", combined)
        # Not the message that blames a directory nobody named.
        self.assertNotIn("No install configuration (install.env) was found", combined)

    def test_the_refusal_comes_before_the_run_fetches_anything(self):
        """Placement matters: the same pointer makes checkout_owns_run_config
        reject the install checkout, so a refusal after source acquisition
        would clone the engine from GitHub first and then name /tmp.

        A concrete --image-tag rather than --keep-image-tag, because a piped
        run without a tag has no ref to fetch the engine at and dies inside
        acquire_upgrade_sources before reaching the clone — which would make
        these assertions hold whether the refusal is placed correctly or not.
        """
        with tempfile.TemporaryDirectory(prefix="mistyped-pointer-clone-") as outside:
            home = pathlib.Path(outside) / "home"
            home.mkdir()
            missing = home / "kube-agnets" / "install.env"
            proc = self._run_piped(
                missing,
                outside,
                home=home,
                image_tag_args=(f"--image-tag={'a' * 40}",),
            )

        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, combined)
        self.assertNotIn("STUB", combined, "no tool should have run before the refusal")
        self.assertNotIn("Fetching", combined)

    def test_the_comment_on_the_string_compare_fallback_names_where_the_refusal_is(self):
        """The fallback's comment claimed resolve_install_env_file refuses a
        nonexistent pointer. It never did; main() does, and the comment has to
        say so or the next reader removes the check as redundant."""
        source = _UPGRADE_SH.read_text()
        refusal = 'print_error "KUBE_AGENTS_INSTALL_ENV names'
        self.assertIn(refusal, source)
        self.assertLess(
            source.index(refusal),
            source.index("acquire_upgrade_sources repo_dir install_checkout"),
        )
        self.assertNotIn(
            "resolve_install_env_file refuses on its own",
            source,
        )


class ScopeCheckWiringTest(unittest.TestCase):
    """The pre-apply scope check sits where the apply is, and only there: the
    full arm refuses before `run_lifecycle ... apply`, a plan warns, and the
    retag modes -- which re-render the release's recorded values and change
    nothing about the scope -- do not call it."""

    def setUp(self):
        self.text = _UPGRADE_SH.read_text()

    def test_full_mode_refuses_before_the_crd_apply_and_the_terraform_apply(self):
        # Before the CRD apply as well as the Terraform apply: a refusal leaves
        # the served schema and the release as they were (the credentials
        # fetch and the two Secret backfills above the arm have run).
        full = self.text[self.text.index("    full)\n"):]
        check = full.index('refuse_apply_over_undeclared_scope "$target_namespace" || exit 1')
        preflight = full.index("check_scope_container_access || exit 1")
        sinks = full.index("check_scope_export_sink_access || exit 1")
        crds = full.index('apply_crd_upgrades "$repo_dir"')
        apply = full.index("apply -auto-approve -input=false")
        self.assertLess(check, preflight)
        self.assertLess(preflight, sinks)
        self.assertLess(sinks, crds)
        self.assertLess(crds, apply)

    def test_a_plan_warns_and_never_refuses(self):
        plan = self.text[self.text.index('if [ "$PARAM_PLAN" = "true" ]; then\n    print_step "4. Planning'):]
        plan = plan[:plan.index("plan -detailed-exitcode")]
        self.assertIn('refuse_apply_over_undeclared_scope "$target_namespace" "$SCOPE_CHECK_MODE_WARN"\n', plan)
        self.assertIn('check_scope_container_access "$SCOPE_CHECK_MODE_WARN"\n', plan)
        self.assertIn('check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"\n', plan)

    def test_the_retag_modes_do_not_call_it(self):
        for mode in ("    operator)\n", "    harness)\n"):
            arm = self.text[self.text.index(mode):]
            arm = arm[:arm.index("      ;;\n")]
            with self.subTest(mode=mode.strip()):
                self.assertNotIn("refuse_apply_over_undeclared_scope", arm)
                self.assertNotIn("check_scope_container_access", arm)
                self.assertNotIn("check_scope_export_sink_access", arm)

    def test_python3_is_a_required_tool(self):
        self.assertIn("local required_tools=(gcloud kubectl helm python3)", self.text)

    def test_the_crd_apply_is_the_shared_one(self):
        # Hoisted into installer_common.sh so install.sh re-runs and the menu
        # apply the CRDs the same way; upgrade.sh keeps calling it in the two
        # modes that roll the operator.
        self.assertNotIn("apply_crd_upgrades() {", self.text)
        self.assertEqual(self.text.count('apply_crd_upgrades "$repo_dir"'), 2)
        common = (_REPO_ROOT / "scripts" / "installer" / "installer_common.sh").read_text()
        self.assertIn("apply_crd_upgrades() {", common)
        self.assertIn('kubectl --context "$(gke_context_name)" apply --server-side --force-conflicts', common)


class FullArmRefusesSlackGatewaySettingsTest(unittest.TestCase):
    """#2812 on upgrade.sh. With Slack on, Chat on or off, the A2A gateway
    holds Slack, so the full arm refuses an email in SLACK_ALLOWED_USERS, a
    SLACK_HOME_CHANNEL that is not a channel id, or a list of bot tokens.
    The refusal sits after the scope check and before the arm's first write. The test runs the arm from the source with every
    other guard and both writes stubbed, so it can observe that nothing was
    applied."""

    _CALL = "if ! refuse_slack_gateway_settings_from_env; then"

    def _arm(self):
        source = _UPGRADE_SH.read_text()
        start = source.index("\n    full)\n", source.index('case "$PARAM_UPGRADE_MODE" in\n    operator)'))
        body_start = start + len("\n    full)\n")
        end = source.index("\n      ;;\n", body_start)
        return source[body_start:end]

    def _run(self, keys, tfvars_file="/nonexistent"):
        stubs = (
            "print_step() { :; }\n"
            "refuse_apply_over_undeclared_scope() { :; }\n"
            "check_scope_container_access() { :; }\n"
            "check_service_account_ownership() { :; }\n"
            "pin_unset_platform_agent_mode() { :; }\n"
            'apply_crd_upgrades() { echo "APPLIED crds"; }\n'
            'run_lifecycle() { echo "APPLIED terraform"; }\n'
        )
        exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in keys.items())
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            f"{stubs}{exports}"
            f'repo_dir="{_REPO_ROOT}"; tfvars_file={shlex.quote(tfvars_file)}; target_namespace=kube-agents\n'
            f"_full() {{\n{self._arm()}\n}}\n"
            "_full\n"
        )
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True,
            env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )

    def test_slack_on_the_gateway_refuses_each_setting_and_applies_nothing(self):
        base = {"SLACK_ENABLED": "true"}
        for extra, says in (
            # Google Chat beside Slack shares the gateway, so it lifts nothing.
            ({"GOOGLE_CHAT_ENABLED": "true", "SLACK_BOT_TOKEN": "xoxb-1-secretpart,xoxb-2-secretpart"},
             "SLACK_BOT_TOKEN holds 2 tokens"),
            ({"SLACK_ALLOWED_USERS": "U0123ABCD, alice@example.com"},
             "SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com."),
            ({"SLACK_HOME_CHANNEL": "D0123ABCD"},
             "SLACK_HOME_CHANNEL is 'D0123ABCD', which is not a Slack channel id (C... or G...)."),
            ({"SLACK_BOT_TOKEN": "xoxb-1-secretpart,xoxb-2-secretpart"}, "SLACK_BOT_TOKEN holds 2 tokens"),
        ):
            with self.subTest(keys=list(extra)):
                proc = self._run({**base, **extra})
                out = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, out)
                self.assertNotIn("APPLIED", out)
                self.assertIn(says, out)
                self.assertIn("in install.env and run again", out)
                self.assertNotIn("--slack-", out)
                self.assertNotIn("secretpart", out)

    def test_a_refusal_removes_the_tfvars_the_generator_wrote(self):
        with tempfile.TemporaryDirectory() as tmp:
            tfvars = pathlib.Path(tmp) / "terraform.tfvars"
            tfvars.write_text('slack_bot_token = "xoxb-1-secretpart,xoxb-2-secretpart"\n')
            proc = self._run({"SLACK_ENABLED": "true",
                              "SLACK_BOT_TOKEN": "xoxb-1-secretpart,xoxb-2-secretpart"}, str(tfvars))
            left = tfvars.exists()
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertNotIn("APPLIED", out)
        self.assertFalse(left, "the tfvars rendering the refused token list were left for a hand-run apply")

    def test_the_cases_the_refusal_leaves_alone_apply(self):
        for keys in (
            {"SLACK_ENABLED": "true", "SLACK_ALLOWED_USERS": "U0123ABCD,W0456EFGH"},
            {"SLACK_ENABLED": "false", "SLACK_ALLOWED_USERS": "alice@example.com"},
            {"SLACK_ALLOWED_USERS": "alice@example.com"},
            {"SLACK_ENABLED": "true", "SLACK_ALLOWED_USERS": "U0123ABCD",
             "SLACK_HOME_CHANNEL": "C0123ABCD", "SLACK_BOT_TOKEN": "xoxb-1-secretpart"},
        ):
            with self.subTest(keys=sorted(keys.items())):
                proc = self._run(keys)
                out = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, out)
                self.assertIn("APPLIED crds\nAPPLIED terraform", proc.stdout, out)
                self.assertNotIn("look like emails", out)
                self.assertNotIn("which is not a Slack channel id", out)
                self.assertNotIn("SLACK_BOT_TOKEN holds", out)

    _PLAN_START = 'if [ "$PARAM_PLAN" = "true" ]; then\n    print_step "4. Planning (read-only)"\n'

    def _plan(self, keys):
        """upgrade.sh --plan's block, from the source, with the plan itself
        stubbed: it applies nothing, so it warns and refuses nothing."""
        source = _UPGRADE_SH.read_text()
        start = source.index(self._PLAN_START)
        end = source.index('    exit "$plan_status"\n  fi\n', start) + len('    exit "$plan_status"\n  fi\n')
        stubs = (
            "print_step() { :; }\nrefuse_apply_over_undeclared_scope() { :; }\n"
            "check_scope_container_access() { :; }\n"
            'write_report() { echo "REPORT $1"; }\nrun_lifecycle() { echo "PLANNED"; return 0; }\n'
        )
        exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in keys.items())
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            f"{stubs}{exports}"
            f'repo_dir="{_REPO_ROOT}"; target_namespace=kube-agents; PARAM_PLAN=true PARAM_IMAGE_TAG=0.9.0\n'
            f"_plan() {{\n  {source[start:end]}}}\n"
            "_plan\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=get_isolated_test_env(), cwd=str(_REPO_ROOT))

    def test_a_plan_warns_of_each_setting_the_full_run_would_refuse(self):
        proc = self._plan({"SLACK_ENABLED": "true",
                           "SLACK_ALLOWED_USERS": "alice@example.com", "SLACK_HOME_CHANNEL": "D0DM",
                           "SLACK_BOT_TOKEN": "xoxb-1-secretpart,xoxb-2-secretpart"})
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("PLANNED", proc.stdout)
        self.assertIn("REPORT PLAN_IN_SYNC", proc.stdout)
        for said in (
            "An applying run would be refused: SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com.",
            "An applying run would be refused: SLACK_HOME_CHANNEL is 'D0DM'",
            "An applying run would be refused: SLACK_BOT_TOKEN holds 2 tokens",
        ):
            self.assertIn(said, out)
        self.assertNotIn("secretpart", out)
        self.assertLess(out.index("An applying run would be refused"), out.index("PLANNED"))

    def test_a_plan_warns_when_the_key_still_says_today(self):
        # The apply leaves spec.mode next whatever the key says
        # (platform_agent_mode_after_apply), so Slack moves to the gateway
        # and the plan says what an applying run would refuse.
        proc = self._plan({"PLATFORM_AGENT_MODE": "today", "SLACK_ENABLED": "true",
                           "SLACK_ALLOWED_USERS": "alice@example.com"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("An applying run would be refused: SLACK_ALLOWED_USERS holds entries that look like emails",
                      proc.stdout + proc.stderr)

    def test_a_plan_warns_with_google_chat_beside_slack(self):
        # The gateway takes Slack beside Google Chat, so the plan still warns.
        proc = self._plan({"PLATFORM_AGENT_MODE": "next", "SLACK_ENABLED": "true", "GOOGLE_CHAT_ENABLED": "true",
                           "SLACK_ALLOWED_USERS": "alice@example.com"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("An applying run would be refused: SLACK_ALLOWED_USERS holds entries that look like emails",
                      proc.stdout + proc.stderr)

    # ── #3320: no home channel for the gateway's chat backend ──

    _NO_HOME = {"SLACK_ENABLED": "true", "SLACK_ALLOWED_USERS": "U0123ABCD"}

    def test_a_plan_warns_of_no_home_channel_and_ends_on_it(self):
        proc = self._plan(self._NO_HOME)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("SLACK_HOME_CHANNEL is empty", out)
        self.assertLess(out.index("SLACK_HOME_CHANNEL is empty"), out.index("PLANNED"))
        tail = [l for l in proc.stdout.splitlines() if l.strip()][-2:]
        self.assertIn("No home channel: proactive posts are not delivered there yet.", tail[0], proc.stdout)
        self.assertIn("Set SLACK_HOME_CHANNEL", tail[1], proc.stdout)
        quiet = self._plan({**self._NO_HOME, "SLACK_HOME_CHANNEL": "C0123ABCD"})
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertNotIn("SLACK_HOME_CHANNEL is empty", quiet.stdout + quiet.stderr)
        self.assertNotIn("No home channel", quiet.stdout + quiet.stderr)

    def test_the_full_arm_warns_of_no_home_channel_and_still_applies(self):
        proc = self._run(self._NO_HOME)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("SLACK_HOME_CHANNEL is empty", out)
        self.assertIn("APPLIED terraform", proc.stdout)
        self.assertLess(out.index("SLACK_HOME_CHANNEL is empty"), out.index("APPLIED terraform"))

    def test_the_upgrade_ends_on_the_home_channel_summary(self):
        # The closing summary sits after the run's last step, where a
        # non-interactive log ends.
        source = _UPGRADE_SH.read_text()
        done = source.index('  print_step "🎉 Upgrade Complete!"\n')
        self.assertIn("    print_gateway_home_channel_unset_summary\n", source[done:source.index("\n}\n", done)])

    def test_the_refusal_sits_after_the_scope_check_before_the_gate(self):
        arm = self._arm()
        self.assertEqual(arm.count(self._CALL), 1)
        call = arm.index(self._CALL)
        self.assertLess(arm.index('refuse_apply_over_undeclared_scope "$target_namespace" || exit 1'), call)
        # Guarded: an older target's installer_common.sh lacks it.
        self.assertIn("if declare -F refuse_slack_gateway_settings_from_env >/dev/null; then\n        " + self._CALL, arm)
        self.assertLess(call, arm.index('UPGRADE_APPLY_STARTED="true"'))


class CrdModePinRunsBeforeTheApplyGateTest(unittest.TestCase):
    """The CRD step's spec.mode pin (pin_unset_platform_agent_mode) can refuse
    with none of the new release applied, so the operator and full arms run it
    before UPGRADE_APPLY_STARTED, and cleanup() returns an adopted checkout after
    its refusal. Each arm runs from the source with its other guards and its
    writes stubbed; an EXIT trap reports the gate."""

    _STUBS = (
        'print_step() { :; }\nretag_values() { :; }\nhelm_retag() { echo "APPLIED helm"; }\n'
        "refuse_apply_over_undeclared_scope() { :; }\nrefuse_apply_dropping_live_gitops() { :; }\n"
        "refuse_slack_gateway_settings_from_env() { :; }\nwarn_gateway_home_channel_unset_from_env() { :; }\n"
        "check_scope_container_access() { :; }\ncheck_scope_export_sink_access() { :; }\n"
        "check_service_account_ownership() { :; }\n"
        'apply_crd_upgrades() { echo "APPLIED crds"; }\nrun_lifecycle() { echo "APPLIED terraform"; }\n'
    )
    _PINS = {
        "refuses": 'pin_unset_platform_agent_mode() { echo "PIN refused"; return 1; }',
        "passes": 'pin_unset_platform_agent_mode() { echo "PIN"; }',
        # An older target's installer_common.sh, which lacks the pin.
        "absent": "unset -f pin_unset_platform_agent_mode",
    }

    def _run(self, mode, pin):
        source = _UPGRADE_SH.read_text()
        dispatch = source.index('case "$PARAM_UPGRADE_MODE" in\n    operator)')
        opener = f"\n    {mode})\n"
        start = source.index(opener, dispatch) + len(opener)
        arm = source[start:source.index("\n      ;;\n", start)]
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            f"{self._STUBS}{self._PINS[pin]}\n"
            "trap 'echo \"GATE=$UPGRADE_APPLY_STARTED\"' EXIT\n"
            f'repo_dir="{_REPO_ROOT}"; tfvars_file=/nonexistent; target_namespace=kube-agents\n'
            f"_arm() {{\n{arm}\n}}\n_arm\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=get_isolated_test_env(), cwd=str(_REPO_ROOT))

    def test_a_refused_pin_leaves_the_gate_down_and_applies_nothing(self):
        for mode in ("operator", "full"):
            with self.subTest(mode=mode):
                proc = self._run(mode, "refuses")
                out = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, out)
                self.assertIn("PIN refused", proc.stdout)
                self.assertIn("GATE=false", proc.stdout)
                self.assertNotIn("APPLIED", out)

    def test_a_pin_that_passes_or_is_absent_comes_before_the_gate_and_the_crds(self):
        for mode in ("operator", "full"):
            for pin in ("passes", "absent"):
                with self.subTest(mode=mode, pin=pin):
                    proc = self._run(mode, pin)
                    out = proc.stdout + proc.stderr
                    self.assertEqual(proc.returncode, 0, out)
                    self.assertIn("APPLIED crds", proc.stdout)
                    self.assertIn("GATE=true", proc.stdout)
                    if pin == "passes":
                        self.assertLess(proc.stdout.index("PIN"), proc.stdout.index("APPLIED crds"))


_ANSI_COLOUR_RE = re.compile(r"\x1b\[[0-9;]*m")


class TeamsBackendHermesIsRefusedBeforeTheApplyGateTest(unittest.TestCase):
    """The target's chart refuses platformAgent.integration.teams.backend:
    hermes. Each arm refuses a run whose chart values hold it before the arm's
    first write of the new release and before the spec.mode pin: operator and
    harness read the values retag_values kept, and full asks Terraform for the
    variable extra_helm_values through lifecycle.sh. Each arm runs from the
    source with installer_common.sh's own checks, its other guards and its
    writes stubbed; an EXIT trap reports the gate."""

    _HERMES = '{"platformAgent":{"integration":{"teams":{"backend":"hermes"}}}}'
    _GATEWAY = '{"platformAgent":{"integration":{"teams":{"backend":"gateway"}}}}'
    _NO_KEY = '{"platformAgent":{"integration":{"teams":{"enabled":true}}}}'
    _STUBS = (
        "print_step() { :; }\n"
        # The values the chart step sends back, as retag_values leaves them.
        'retag_values() { RETAG_VALUES_JSON="$TEST_RECORDED_VALUES"; }\n'
        "crd_supports_platform_agent_sizing_profile() { return 0; }\n"
        'helm_retag() { echo "APPLIED chart"; }\n'
        "refuse_apply_over_undeclared_scope() { :; }\nrefuse_apply_dropping_live_gitops() { :; }\n"
        "refuse_slack_gateway_settings_from_env() { :; }\nwarn_gateway_home_channel_unset_from_env() { :; }\n"
        "check_scope_container_access() { :; }\ncheck_scope_export_sink_access() { :; }\n"
        "check_service_account_ownership() { :; }\n"
        'pin_unset_platform_agent_mode() { echo "PATCHED spec.mode"; }\n'
        'apply_crd_upgrades() { echo "APPLIED crds"; }\n'
        # lifecycle.sh: its teams-backend subcommand answers as the test says,
        # and any other subcommand is the Terraform apply.
        "run_lifecycle() {\n"
        # Each call with its arguments, and with the TF_CLI_ARGS_console in its
        # environment when one is set.
        '  echo "${*:2}${TF_CLI_ARGS_console:+ TF_CLI_ARGS_console=$TF_CLI_ARGS_console}" >>"$TEST_LIFECYCLE_CALLS"\n'
        '  if [ "$2" != "teams-backend" ]; then echo "APPLIED terraform"; return 0; fi\n'
        '  printf "%s" "$TEST_TERRAFORM_ERROR" >&2\n'
        '  printf "%s\\n" "$TEST_TERRAFORM_VALUE"\n'
        '  return "$TEST_TERRAFORM_RC"\n'
        "}\n"
    )
    _APPLY = "apply -auto-approve -input=false"
    # A target tree from before the chart refused the value: its
    # installer_common.sh has neither check.
    _OLDER_TARGET = (
        "unset -f refuse_teams_backend_hermes_in_recorded_values refuse_teams_backend_hermes_in_terraform_values\n"
    )

    def _arm(self, mode):
        source = _UPGRADE_SH.read_text()
        dispatch = source.index('case "$PARAM_UPGRADE_MODE" in\n    operator)')
        opener = f"\n    {mode})\n"
        start = source.index(opener, dispatch) + len(opener)
        return source[start:source.index("\n      ;;\n", start)]

    def _run(self, mode, recorded="{}", terraform_value="", terraform_error="", terraform_rc=0, older_target=False,
             apply_args=""):
        """Returns the process with its colours removed from stdout, the
        lifecycle.sh subcommands the arm ran, and whether the generated tfvars
        are still there."""
        with tempfile.TemporaryDirectory() as tmp:
            tfvars = pathlib.Path(tmp) / "terraform.tfvars"
            tfvars.write_text("# generated\n")
            calls = pathlib.Path(tmp) / "lifecycle-calls"
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                f"{self._STUBS}{self._OLDER_TARGET if older_target else ''}"
                "trap 'echo \"GATE=$UPGRADE_APPLY_STARTED\"' EXIT\n"
                f'repo_dir="{_REPO_ROOT}"; tfvars_file={shlex.quote(str(tfvars))}; target_namespace=kube-agents\n'
                "sizing_profile_explicit=false\n"
                f"_arm() {{\n{self._arm(mode)}\n}}\n_arm\n"
            )
            env = {
                "TEST_RECORDED_VALUES": recorded,
                "TEST_TERRAFORM_VALUE": terraform_value,
                "TEST_TERRAFORM_ERROR": terraform_error,
                "TEST_TERRAFORM_RC": str(terraform_rc),
                "TEST_LIFECYCLE_CALLS": str(calls),
                "PLATFORM_AGENT_SIZING_PROFILE": "",
                "TF_CLI_ARGS_apply": apply_args,
            }
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                  env=get_isolated_test_env(overrides=env, absent=("TF_CLI_ARGS_console",)),
                                  cwd=str(_REPO_ROOT))
            proc.stdout = _ANSI_COLOUR_RE.sub("", proc.stdout)
            return proc, (calls.read_text().splitlines() if calls.exists() else []), tfvars.exists()

    def _assert_refused_with(self, proc, lines):
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(f"  ✗ {lines[0]}\n  ℹ {lines[1]}\n", proc.stdout, out)
        self.assertIn("GATE=false", proc.stdout, out)
        self.assertNotIn("APPLIED", out)
        self.assertNotIn("PATCHED", out)

    def _assert_applied(self, proc, mode):
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("GATE=true", proc.stdout, out)
        self.assertNotIn("✗", out)
        for step in {"operator": ("PATCHED spec.mode", "APPLIED crds", "APPLIED chart"),
                     "harness": ("APPLIED chart",),
                     "full": ("PATCHED spec.mode", "APPLIED crds", "APPLIED terraform")}[mode]:
            self.assertIn(step, proc.stdout, out)

    def test_recorded_values_with_hermes_stop_the_operator_and_harness_arms(self):
        for mode in ("operator", "harness"):
            with self.subTest(mode=mode):
                proc, calls, _ = self._run(mode, recorded=self._HERMES)
                self._assert_refused_with(proc, TEAMS_BACKEND_RECORDED_REFUSAL)
                self.assertEqual(calls, [])

    def test_a_terraform_variable_with_hermes_stops_the_full_arm(self):
        proc, calls, tfvars_left = self._run("full", terraform_value="hermes")
        self._assert_refused_with(proc, TEAMS_BACKEND_TERRAFORM_REFUSAL)
        # Terraform was asked for the variable and nothing more.
        self.assertEqual(calls, ["teams-backend"])
        self.assertFalse(tfvars_left, "the tfvars of the refused run were left for a hand-run apply")

    def test_gateway_and_no_key_pass_the_check_in_each_mode(self):
        for mode in ("operator", "harness"):
            for recorded in (self._GATEWAY, self._NO_KEY, "{}"):
                with self.subTest(mode=mode, recorded=recorded):
                    proc, _, _ = self._run(mode, recorded=recorded)
                    self._assert_applied(proc, mode)
        for value in ("gateway", ""):
            with self.subTest(mode="full", value=value):
                proc, calls, tfvars_left = self._run("full", terraform_value=value)
                self._assert_applied(proc, "full")
                self.assertEqual(calls, ["teams-backend", self._APPLY])
                self.assertTrue(tfvars_left)

    def test_the_full_arm_reads_with_the_var_words_its_apply_will_get(self):
        # `terraform console` does not read TF_CLI_ARGS_apply, so the check
        # hands its -var and -var-file words to the read in
        # TF_CLI_ARGS_console, and no other word. Not one is an argument.
        apply_args = "-parallelism=5 -var-file=/srv/extra.tfvars"
        read = "teams-backend TF_CLI_ARGS_console='-var-file=/srv/extra.tfvars'"
        proc, calls, _ = self._run("full", terraform_value="hermes", apply_args=apply_args)
        self._assert_refused_with(proc, TEAMS_BACKEND_TERRAFORM_REFUSAL)
        self.assertEqual(calls, [read])
        # The variable is set for the read alone: the apply does not see it.
        proc, calls, _ = self._run("full", terraform_value="gateway", apply_args=apply_args)
        self._assert_applied(proc, "full")
        self.assertEqual(calls, [read, self._APPLY])

    def test_another_terraform_error_stops_the_full_arm_without_the_hermes_lines(self):
        error = "Error: Error acquiring the state lock\n"
        proc, calls, tfvars_left = self._run("full", terraform_error=error, terraform_rc=1)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(error, proc.stderr)
        self.assertIn("  ✗ Could not read the Terraform variable extra_helm_values, so no CRD was applied", proc.stdout)
        for line in TEAMS_BACKEND_TERRAFORM_REFUSAL:
            self.assertNotIn(line, out)
        self.assertIn("GATE=false", proc.stdout, out)
        self.assertNotIn("APPLIED", out)
        self.assertNotIn("PATCHED", out)
        self.assertEqual(calls, ["teams-backend"])
        self.assertFalse(tfvars_left)

    def test_a_target_whose_tree_has_no_check_is_not_refused(self):
        """installer_common.sh, the chart and the composition are the target
        tree's. A target from before the chart refused the value has neither
        check, and this script must not refuse what that chart accepts."""
        for mode in ("operator", "harness"):
            with self.subTest(mode=mode):
                proc, _, _ = self._run(mode, recorded=self._HERMES, older_target=True)
                self._assert_applied(proc, mode)
        proc, calls, _ = self._run("full", terraform_value="hermes", older_target=True)
        self._assert_applied(proc, "full")
        self.assertEqual(calls, [self._APPLY], "an older lifecycle.sh has no teams-backend subcommand to ask")

    def test_each_check_is_guarded_and_sits_before_the_pin_and_the_gate(self):
        recorded = (
            "if declare -F refuse_teams_backend_hermes_in_recorded_values >/dev/null; then\n"
            '        refuse_teams_backend_hermes_in_recorded_values "$KUBE_AGENTS_HELM_RELEASE" "$RETAG_VALUES_JSON" || exit 1\n'
        )
        terraform = (
            "if declare -F refuse_teams_backend_hermes_in_terraform_values >/dev/null; then\n"
            "        if ! refuse_teams_backend_hermes_in_terraform_values run_lifecycle "
            '"${repo_dir}/${KUBE_AGENTS_COMPOSITION_DIR}"; then\n'
            '          rm -f "$tfvars_file"\n'
            "          exit 1\n"
        )
        for mode, check, behind in (
            ("operator", recorded, 'retag_values "$KUBE_AGENTS_HELM_RELEASE"'),
            ("harness", recorded, 'retag_values "$KUBE_AGENTS_HELM_RELEASE"'),
            ("full", terraform, "check_service_account_ownership || exit 1"),
        ):
            with self.subTest(mode=mode):
                arm = self._arm(mode)
                self.assertEqual(arm.count(check), 1)
                self.assertEqual(arm.count("refuse_teams_backend_hermes_in_"), 2, "the guard and its call, and no other check")
                self.assertLess(arm.index(behind), arm.index(check))
                self.assertLess(arm.index(check), arm.index('UPGRADE_APPLY_STARTED="true"'))
                if mode != "harness":
                    self.assertLess(arm.index(check), arm.index("pin_unset_platform_agent_mode || exit 1"))

    def test_a_plan_makes_neither_check(self):
        """A plan reads no recorded values, and the values of a full upgrade
        are Terraform's: with hermes in extra_helm_values the plan itself fails
        on a precondition of the composition. So the plan block adds no read
        for it."""
        source = _UPGRADE_SH.read_text()
        start = source.index('if [ "$PARAM_PLAN" = "true" ]; then\n    print_step "4. Planning (read-only)"\n')
        plan = source[start:source.index('    exit "$plan_status"\n  fi\n', start)]
        self.assertNotIn("refuse_teams_backend_hermes", plan)
        self.assertNotIn("retag_values", plan)


class FullUpgradeEndsOnTheChatChecklistTest(unittest.TestCase):
    """#3615. A full upgrade applies the chat keys from install.env, so its
    end prints the chat setup checklist, as install.sh does after each of
    its applies. The tail of main(), lifted as
    written over the real installer_common.sh with gcloud stubbed, calls the
    helper on the full arm only, under a declare -F guard an older target's
    installer_common.sh fails, with the project number read only when Google
    Chat is on and the rendered topic, before the home-channel summary. One
    run uses the real helper and printers, so the checklist is on record."""

    _STUB_HELPER = (
        'print_chat_setup_checklists() { echo "CHECKLIST args=[$*] number=${PROJECT_NUMBER:-} '
        'env=${INSTALL_ENV_FILE:-} topic=${CHAT_TOPIC_NAME:-}"; }\n'
    )

    def _tail(self):
        source = _UPGRADE_SH.read_text()
        start = source.index('  print_step "🎉 Upgrade Complete!"\n')
        return source[start:source.index("\n}\n", start)]

    def _run(
        self,
        mode,
        keys,
        helper=_STUB_HELPER,
        install_env_file="/x/install.env",
        env=None,
        gcloud_body="echo 123456",
        repo_dir=_REPO_ROOT,
        temp_repo_dir="",
    ):
        """Runs the tail; returns the process and the gcloud calls it made.
        repo_dir is the engine main() sourced installer_common.sh from, and
        temp_repo_dir the TEMP_REPO_DIR the EXIT trap removes."""
        exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in keys.items())
        with tempfile.TemporaryDirectory() as tmp:
            gcloud_log = pathlib.Path(tmp) / "gcloud.log"
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                f'source "{repo_dir}/scripts/installer/installer_common.sh"\n'
                f"{helper}"
                f'gcloud() {{ echo "$*" >>{shlex.quote(str(gcloud_log))}; {gcloud_body}; }}\n'
                "print_step() { :; }\n"
                'print_gateway_home_channel_unset_summary() { echo "SUMMARY"; }\n'
                "set -Eeuo pipefail\n"
                f"{exports}"
                f"PARAM_UPGRADE_MODE={mode}; PROJECT_ID=proj; PARAM_IMAGE_TAG=9.8.7\n"
                f"TEMP_REPO_DIR={shlex.quote(str(temp_repo_dir))}\n"
                f"_tail() {{\nlocal install_env_file={shlex.quote(install_env_file)}\n"
                f"local repo_dir={shlex.quote(str(repo_dir))}\n{self._tail()}\n}}\n"
                "_tail\n"
            )
            proc = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                env=get_isolated_test_env(env, absent=("CHAT_TOPIC_NAME",)),
            )
            calls = gcloud_log.read_text() if gcloud_log.exists() else ""
        return proc, calls

    def test_a_full_upgrade_prints_the_checklist_after_the_apply(self):
        proc, calls = self._run("full", {"GOOGLE_CHAT_ENABLED": "true", "CHAT_TOPIC_NAME": "t"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(),
                         ["CHECKLIST args=[] number=123456 env=/x/install.env topic=t", "SUMMARY"])
        self.assertEqual(calls, "projects describe proj --format=value(projectNumber)\n")

    def test_the_number_is_read_for_google_chat_only(self):
        # A file that names no topic rendered the default, which the helper is
        # handed, since the generator keeps its default local.
        proc, calls = self._run("full", {"SLACK_ENABLED": "true"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(),
                         ["CHECKLIST args=[] number= env=/x/install.env topic=platform-agent-chat-events", "SUMMARY"])
        self.assertEqual(calls, "")

    def test_the_retag_arms_and_an_older_target_print_no_checklist(self):
        for mode, helper in (("harness", self._STUB_HELPER), ("operator", self._STUB_HELPER),
                             ("full", "unset -f print_chat_setup_checklists\n")):
            with self.subTest(mode=mode, older_common=helper.startswith("unset")):
                proc, calls = self._run(mode, {"GOOGLE_CHAT_ENABLED": "true"}, helper=helper)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.splitlines(), ["SUMMARY"])
                self.assertEqual(calls, "")
                self.assertNotIn("command not found", proc.stderr)

    def test_the_real_checklist_prints_from_a_file_that_names_no_topic(self):
        """The real helper and the real Google Chat printer, under --dry-run,
        from an install.env rendered off install.env.example (the topic
        commented out): the checklist names the default topic and the DM link
        the project number, and the summary follows it."""
        with tempfile.TemporaryDirectory() as tmp:
            install_env = pathlib.Path(tmp) / "install.env"
            install_env.write_text("PROJECT_ID=proj\nGOOGLE_CHAT_ENABLED=true\n")
            proc, calls = self._run(
                "full", {"GOOGLE_CHAT_ENABLED": "true", "NAMESPACE": "kubeagents-system"}, helper="",
                install_env_file=str(install_env), env={"HOME": tmp, "TERM": "dumb"},
            )
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Pub/Sub Topic Name:", out)
        self.assertIn("projects/proj/topics/platform-agent-chat-events", out)
        self.assertNotIn("topics/\x1b", out)
        self.assertNotIn("is missing", out)
        self.assertIn("https://chat.google.com/dm/123456", out)
        self.assertLess(out.index("Pub/Sub Topic Name:"), out.index("SUMMARY"))
        self.assertEqual(calls, "projects describe proj --format=value(projectNumber)\n")

    def _engine_with_failing_printers(self, root):
        """An engine at root/kube-agents: the real installer_common.sh beside
        chat printers that exit 1, so the re-run remedy prints."""
        engine = root / "kube-agents"
        installer = engine / "scripts" / "installer"
        installer.mkdir(parents=True)
        for name in ("installer_common.sh", "gke_dns_endpoint.sh"):
            shutil.copy(_REPO_ROOT / "scripts" / "installer" / name, installer / name)
        shutil.copy(_REPO_ROOT / "install.defaults.env", engine / "install.defaults.env")
        for name in ("print_instructions_gchat.sh", "print_instructions_slack.sh"):
            (installer / name).write_text("#!/usr/bin/env bash\nexit 1\n")
        return engine

    def test_the_remedy_on_a_temporary_engine_names_no_path_under_it(self):
        """#5133. With no install checkout the engine is a clone under
        TEMP_REPO_DIR, which the EXIT trap removes: the remedy sends the reader
        to scripts/installer/ of a checkout at the release instead."""
        keys = {"GOOGLE_CHAT_ENABLED": "true", "SLACK_ENABLED": "true", "CHAT_TOPIC_NAME": "t"}
        with tempfile.TemporaryDirectory() as tmp:
            temp_repo_dir = pathlib.Path(tmp) / "temp-engine"
            engine = self._engine_with_failing_printers(temp_repo_dir)
            proc, _ = self._run("full", keys, helper="", env={"HOME": tmp, "TERM": "dumb"},
                                repo_dir=engine, temp_repo_dir=temp_repo_dir)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        remedy = out[out.index("did not print in full"):]
        self.assertNotIn(str(temp_repo_dir), remedy)
        self.assertIn("kube-agents checkout at 9.8.7", remedy)
        for printer in ("print_instructions_gchat.sh", "print_instructions_slack.sh"):
            with self.subTest(printer=printer):
                self.assertIn(f"KUBE_AGENTS_INSTALL_ENV=/x/install.env bash scripts/installer/{printer}", remedy)

    def test_the_remedy_on_a_lasting_engine_names_its_printers(self):
        """The engine is the install checkout: the remedy names its printers."""
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine_with_failing_printers(pathlib.Path(tmp))
            proc, _ = self._run("full", {"GOOGLE_CHAT_ENABLED": "true", "CHAT_TOPIC_NAME": "t"}, helper="",
                                env={"HOME": tmp, "TERM": "dumb"}, repo_dir=engine)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        remedy = out[out.index("did not print in full"):]
        self.assertIn(f"bash {engine}/scripts/installer/print_instructions_gchat.sh", remedy)
        self.assertNotIn("checkout at", remedy)

    def test_reuses_exported_project_number_without_second_gcloud_call(self):
        proc, calls = self._run(
            "full",
            {"GOOGLE_CHAT_ENABLED": "true", "CHAT_TOPIC_NAME": "t", "PROJECT_NUMBER": "987654321"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["CHECKLIST args=[] number=987654321 env=/x/install.env topic=t", "SUMMARY"])
        self.assertEqual(calls, "")

    def test_a_full_upgrade_reads_chat_project_number_when_chat_project_id_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_env = pathlib.Path(tmp) / "install.env"
            install_env.write_text(
                "PROJECT_ID=proj\nGOOGLE_CHAT_ENABLED=true\nCHAT_PROJECT_ID=workspace-chat-proj\nCHAT_MANAGE_PROJECT=false\n"
            )
            proc, calls = self._run(
                "full",
                {
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_PROJECT_ID": "workspace-chat-proj",
                    "CHAT_MANAGE_PROJECT": "false",
                    "NAMESPACE": "kubeagents-system",
                },
                helper="",
                install_env_file=str(install_env),
                env={"HOME": tmp, "TERM": "dumb"},
            )
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(calls, "projects describe workspace-chat-proj --format=value(projectNumber)\n")
        self.assertIn("projects/workspace-chat-proj/topics/platform-agent-chat-events", out)
        self.assertIn("service-123456@gcp-sa-gsuiteaddons.iam.gserviceaccount.com", out)
        self.assertIn("https://chat.google.com/dm/123456", out)

    def test_a_full_upgrade_does_not_leak_host_project_number_when_chat_project_id_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_env = pathlib.Path(tmp) / "install.env"
            install_env.write_text(
                "PROJECT_ID=proj\nGOOGLE_CHAT_ENABLED=true\nCHAT_PROJECT_ID=workspace-chat-proj\nCHAT_MANAGE_PROJECT=false\n"
            )
            proc, calls = self._run(
                "full",
                {
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_PROJECT_ID": "workspace-chat-proj",
                    "CHAT_MANAGE_PROJECT": "false",
                    "PROJECT_NUMBER": "111111",
                    "NAMESPACE": "kubeagents-system",
                },
                helper="",
                install_env_file=str(install_env),
                env={"HOME": tmp, "TERM": "dumb"},
                gcloud_body="return 1",
            )
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(calls, "projects describe workspace-chat-proj --format=value(projectNumber)\n")
        self.assertIn("service-<CHAT_PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com", out)
        self.assertNotIn("service-<PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com", out)
        self.assertIn("CHAT_PROJECT_NUMBER is unavailable;", out)
        self.assertIn(
            "have an administrator of 'workspace-chat-proj' run the 'gcloud beta services identity create' and Pub/Sub IAM commands printed above",
            out,
        )
        self.assertNotIn("re-run install.sh (it re-applies the Chat Pub/Sub resources)", out)
        self.assertNotIn("111111", out)
        self.assertNotIn("https://chat.google.com/dm/", out)


class UpgradeMakesTheInstallEnvPathAbsoluteTest(unittest.TestCase):
    """#3615. The chat checklist's re-run command names the run's install.env,
    for a paste from any directory, so a relative KUBE_AGENTS_INSTALL_ENV is
    made absolute where upgrade.sh resolves it, as install.sh does; an
    absolute one is left alone."""

    def _resolve(self, pointer, cwd):
        source = _UPGRADE_SH.read_text()
        start = source.index('  install_env_file="$(resolve_install_env_file "$repo_dir" "$install_checkout")"\n')
        block = source[start:source.index("  esac\n", start) + len("  esac\n")]
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            "set -Eeuo pipefail\n"
            f"repo_dir={shlex.quote(cwd)}; install_checkout=''\n"
            f"{block}"
            'echo "FILE=[$install_env_file]"\n'
        )
        env = get_isolated_test_env({"KUBE_AGENTS_INSTALL_ENV": pointer})
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=cwd)

    def test_a_relative_pointer_is_made_absolute_and_the_others_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = str(pathlib.Path(tmp).resolve())
            for pointer, expected in (("prod/install.env", f"{cwd}/prod/install.env"),
                                      ("/abs/install.env", "/abs/install.env")):
                with self.subTest(pointer=pointer):
                    proc = self._resolve(pointer, cwd)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn(f"FILE=[{expected}]", proc.stdout)


class DowngradeCheckTest(unittest.TestCase):
    """check_downgrade: a move that leaves behind a commit marked as a breaking
    change is refused, naming it, and completes when nothing it leaves is marked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="downgrade-check-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        self.sha = {}
        self._commit("init", "chore: start")
        self._git("tag", "0.1.0")
        self._commit("clean", "fix: mend a thing")
        self._git("tag", "0.2.0")
        self._commit("bang", "feat(operator)!: drop the old field")
        self._git("tag", "0.3.0")
        self._commit("footer", "fix: rename a value", "Some prose.\n\nBREAKING CHANGE: the value is renamed")
        self._git("tag", "0.4.0")
        # A GA tag as releases cut it: a stamp commit on a release line off main.
        self._git("switch", "-q", "-c", "release/0.2", self.sha["clean"])
        self._commit("stamp", "chore(release): stamp release version 0.2.1")
        self._git("tag", "0.2.1")
        self._git("switch", "-q", "--orphan", "unrelated")
        self._commit("unrelated", "feat: elsewhere")
        self._git("switch", "-q", "main")
        self.no_history = self.tmp / "bundle"
        self.no_history.mkdir()
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _commit(self, key, subject, body=""):
        message = subject + (f"\n\n{body}" if body else "")
        self._git("commit", "-q", "--allow-empty", "-m", message)
        self.sha[key] = self._git("rev-parse", "HEAD")

    def _check(self, target, installed, repo_dir=None, url=None, allow=False, plan=False):
        setup = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'KUBE_AGENTS_REPO_URL={shlex.quote(url or str(self.repo))}\n'
            f'PARAM_ALLOW_BREAKING_DOWNGRADE={"true" if allow else "false"}\n'
            f'PARAM_PLAN={"true" if plan else "false"}\n'
            f'check_downgrade {shlex.quote(str(repo_dir or self.repo))} {shlex.quote(target)} {shlex.quote(installed)}\n'
            'echo CONTINUED\n'
        )
        proc = subprocess.run(
            ["bash", "-c", setup], capture_output=True, text=True,
            env=get_isolated_test_env(overrides={"TMPDIR": str(self.scratch)}), cwd=str(self.tmp),
        )
        return proc, proc.stdout + proc.stderr

    def _short(self, key):
        return self._git("rev-parse", "--short", self.sha[key])

    def test_a_clean_rollback_continues(self):
        proc, out = self._check("0.1.0", "0.2.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("no commit it leaves behind is marked as a breaking change", out)
        self.assertIn("CONTINUED", out)

    def test_a_bang_subject_is_refused_and_named(self):
        proc, out = self._check("0.2.0", "0.3.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(f"{self._short('bang')} feat(operator)!: drop the old field", out)
        self.assertIn("--allow-breaking-downgrade", out)
        self.assertIn("https://kubeagents.dev/deploy/rollback/", out)
        self.assertNotIn("CONTINUED", out)

    def test_a_breaking_change_footer_is_refused_and_named(self):
        proc, out = self._check("0.3.0", "0.4.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(f"{self._short('footer')} fix: rename a value", out)
        self.assertNotIn("drop the old field", out)

    def test_every_blocking_commit_in_a_longer_range_is_named(self):
        proc, out = self._check("0.1.0", "0.4.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("leaves behind 2 commit(s)", out)
        self.assertIn(self._short("bang"), out)
        self.assertIn(self._short("footer"), out)
        self.assertNotIn("mend a thing", out)

    def test_the_bypass_continues_and_still_names_the_commits(self):
        proc, out = self._check("0.2.0", "0.4.0", allow=True)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn(self._short("bang"), out)
        self.assertIn("CONTINUED", out)

    def test_a_plan_warns_and_continues(self):
        proc, out = self._check("0.2.0", "0.3.0", plan=True)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn(self._short("bang"), out)
        self.assertIn("A real run refuses this move", out)

    def test_a_forward_move_and_the_same_tag_say_nothing(self):
        for target, installed in (("0.4.0", "0.1.0"), ("0.3.0", "0.3.0"), ("0.10.0", "0.9.0")):
            with self.subTest(target=target, installed=installed):
                proc, out = self._check(target, installed)
                self.assertEqual(proc.returncode, 0, out)
                self.assertNotIn("Moving from", out)

    def test_a_commit_sha_older_than_the_installed_one_is_a_rollback(self):
        proc, out = self._check(self.sha["clean"], self.sha["footer"])
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)
        self.assertIn(self._short("footer"), out)

    def test_a_commit_build_moved_to_a_ga_tag_on_its_release_line_is_checked(self):
        # The release line forks from main before the marked commits, so the
        # tag is not an ancestor of the installed commit, and they are left behind.
        proc, out = self._check("0.2.1", self.sha["footer"])
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)
        self.assertIn(self._short("footer"), out)
        self.assertNotIn("stamp release version", out)

    def test_a_ga_tag_named_by_its_stamp_commit_is_checked(self):
        proc, out = self._check(self.sha["stamp"], "0.4.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)

    def test_a_commit_build_moved_forward_to_a_ga_tag_that_contains_it_says_nothing(self):
        proc, out = self._check("0.2.1", self.sha["clean"])
        self.assertEqual(proc.returncode, 0, out)
        self.assertNotIn("Moving from", out)

    def test_a_record_separator_byte_in_a_message_does_not_split_the_commit(self):
        self._git("switch", "-q", "-c", "odd", self.sha["footer"])
        self._commit("odd_bang", "docs: odd body", "line\x1e\nx feat!: not a subject")
        self._commit("odd_footer", "fix: odd footer", "line\x1e\nBREAKING CHANGE: still a footer")
        self._git("switch", "-q", "main")
        proc, out = self._check(self.sha["footer"], self.sha["odd_footer"])
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("leaves behind 1 commit(s)", out)
        self.assertIn(f"{self._short('odd_footer')} fix: odd footer", out)
        self.assertNotIn("not a subject", out)

    def test_a_release_tag_and_its_own_commit_are_the_same_install(self):
        proc, out = self._check("0.3.0", self.sha["bang"])
        self.assertEqual(proc.returncode, 0, out)
        self.assertNotIn("Moving from", out)

    def test_an_unrelated_commit_is_not_a_rollback(self):
        proc, out = self._check(self.sha["unrelated"], self.sha["footer"])
        self.assertEqual(proc.returncode, 0, out)
        self.assertNotIn("Moving from", out)

    def test_sources_without_history_read_it_from_the_repository_and_clean_up(self):
        proc, out = self._check("0.2.0", "0.3.0", repo_dir=self.no_history)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)
        proc, out = self._check(self.sha["clean"], self.sha["bang"], repo_dir=self.no_history)
        self.assertEqual(proc.returncode, 1, out)
        self.assertEqual(list(self.scratch.iterdir()), [], "the commit-only clone is left behind")

    def test_a_shallow_checkout_with_both_refs_reads_the_full_history(self):
        # Shallow history cuts the merge base, which would make the move read as unrelated.
        shallow = self.tmp / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", "--no-single-branch", f"file://{self.repo}", str(shallow)],
            check=True, capture_output=True,
        )
        subprocess.run(["git", "-C", str(shallow), "fetch", "-q", "--depth", "1", "origin", "tag", "0.2.0", "tag", "0.3.0"],
                       check=True, capture_output=True)
        proc, out = self._check("0.2.0", "0.3.0", repo_dir=shallow)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)

    def test_a_release_rollback_whose_history_cannot_be_read_is_refused(self):
        proc, out = self._check("0.2.0", "0.3.0", repo_dir=self.no_history, url=str(self.tmp / "missing"))
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("could not be read", out)
        proc, out = self._check("0.2.0", "0.3.0", repo_dir=self.no_history, url=str(self.tmp / "missing"), allow=True)
        self.assertEqual(proc.returncode, 0, out)

    def test_commits_whose_history_cannot_be_read_are_let_through_with_a_warning(self):
        # Nothing says a pair of commit SHAs is a rollback until their history is read.
        proc, out = self._check(self.sha["clean"], self.sha["bang"], repo_dir=self.no_history, url=str(self.tmp / "missing"))
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("the downgrade check is skipped", out)

    def test_an_unreadable_installed_tag_warns_and_continues(self):
        proc, out = self._check("0.2.0", "")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Could not read the tag the install runs, so the downgrade check is skipped", out)

    def _check_mode(self, mode, target, agent, operator, repo_dir=None, extra="", agent_ref=None, operator_ref=None):
        """check_downgrade_for_mode against a stub kubectl that serves each Deployment's image."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(
            "#!/usr/bin/env bash\n"
            'case "$3" in\n'
            f'  platform-agent-gateway) echo "ghcr.io/x/platform-agent{agent_ref or ":" + agent}" ;;\n'
            f'  kube-agents-controller-manager) echo "ghcr.io/x/k8s-operator{operator_ref or ":" + operator}" ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        kubectl.chmod(0o755)
        setup = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'KUBE_AGENTS_REPO_URL={shlex.quote(str(self.repo))}\n'
            f'check_downgrade_for_mode ns {mode} {shlex.quote(target)} {shlex.quote(str(repo_dir or self.repo))}\n'
            f'{extra}'
            'echo CONTINUED\n'
        )
        proc = subprocess.run(
            ["bash", "-c", setup], capture_output=True, text=True, cwd=str(self.tmp),
            env=get_isolated_test_env(overrides={"TMPDIR": str(self.scratch)}, bin_dir=str(bin_dir)),
        )
        return proc, proc.stdout + proc.stderr

    def test_operator_mode_checks_the_operator_tag_not_the_agent_tag(self):
        # Between the steps of a mode-by-mode upgrade the agent is still on the
        # target while the operator has moved past the marked commit.
        proc, out = self._check_mode("operator", "0.2.0", agent="0.2.0", operator="0.3.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)
        proc, out = self._check_mode("operator", "0.2.0", agent="0.3.0", operator="0.2.0")
        self.assertEqual(proc.returncode, 0, out)

    def test_harness_mode_checks_the_agent_tag_not_the_operator_tag(self):
        proc, out = self._check_mode("harness", "0.2.0", agent="0.3.0", operator="0.2.0")
        self.assertEqual(proc.returncode, 1, out)
        proc, out = self._check_mode("harness", "0.2.0", agent="0.2.0", operator="0.3.0")
        self.assertEqual(proc.returncode, 0, out)

    def test_full_mode_checks_both_and_reads_a_shared_tag_once(self):
        proc, out = self._check_mode("full", "0.2.0", agent="0.2.0", operator="0.4.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("footer"), out)
        proc, out = self._check_mode("full", "0.1.0", agent="0.2.0", operator="0.2.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(out.count("no commit it leaves behind"), 1, out)

    def test_a_digest_pinned_image_is_checked_by_its_tag(self):
        digest = "@sha256:" + "a" * 64
        proc, out = self._check_mode("harness", "0.2.0", agent="", operator="", agent_ref=":0.3.0" + digest)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(self._short("bang"), out)
        proc, out = self._check_mode("harness", "0.2.0", agent="", operator="", agent_ref=digest)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Could not read the tag deployment/platform-agent-gateway runs", out)

    def test_full_mode_without_local_history_clones_once_and_cleans_up(self):
        proc, out = self._check_mode(
            "full", "0.1.0", agent="0.2.0", operator="0.3.0", repo_dir=self.no_history,
            extra=f'echo "CLONES=$(ls {shlex.quote(str(self.scratch))} | wc -l | tr -d " ")"\n',
        )
        self.assertEqual(proc.returncode, 1, out)
        proc, out = self._check_mode(
            "full", self.sha["init"], agent=self.sha["clean"], operator="0.2.0", repo_dir=self.no_history,
            extra=f'echo "CLONES=$(ls {shlex.quote(str(self.scratch))} | wc -l | tr -d " ")"\n',
        )
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("CLONES=1", out)
        self.assertEqual(list(self.scratch.iterdir()), [], "a commit-only clone is left behind")

    def test_an_installed_tag_that_names_no_release_skips_the_check(self):
        proc, out = self._check("0.2.0", "latest")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("names no release or commit", out)


class DowngradeCheckAgreesWithTheReleaseDefinitionTest(unittest.TestCase):
    """upgrade.sh holds its own copy of what counts as a breaking change; it has
    to give the answer scripts/release/common.sh gives, commit by commit."""

    MESSAGES = (
        ("feat!: drop it", ""),
        ("feat(operator)!: drop it", ""),
        ("fix(chart)!: rename", "body"),
        ("feat: add it", ""),
        ("feat(scope): add it", "mentions BREAKING CHANGE: inline only"),
        ("fix: rename", "BREAKING CHANGE: renamed"),
        ("fix: rename", "prose\n\nBREAKING-CHANGE: renamed"),
        ("fix: rename", "  BREAKING CHANGE:   indented"),
        ("fix: rename", "BREAKING CHANGE:"),
        ("Feat!: capitalised type", ""),
        ("revert: feat!: undo", ""),
        ("chore(deps): bump x", "Signed-off-by: someone"),
    )

    def test_each_message_gets_the_same_answer(self):
        common_sh = _REPO_ROOT / "scripts" / "release" / "common.sh"
        with tempfile.TemporaryDirectory(prefix="breaking-parity-") as temp_dir:
            repo = pathlib.Path(temp_dir)

            def git(*args):
                return subprocess.run(
                    ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-q")
            git("commit", "-q", "--allow-empty", "-m", "chore: start")
            for subject, body in self.MESSAGES:
                with self.subTest(subject=subject, body=body):
                    parent = git("rev-parse", "HEAD")
                    git("commit", "-q", "--allow-empty", "-m", subject + (f"\n\n{body}" if body else ""))
                    ours = subprocess.run(
                        ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"; '
                                       f'breaking_commits_between . {parent} HEAD'],
                        capture_output=True, text=True, cwd=str(repo), env=get_isolated_test_env(),
                    )
                    self.assertEqual(ours.returncode, 0, ours.stderr)
                    theirs = subprocess.run(
                        ["bash", "-c", f'source "{common_sh}"; commit_messages_have_breaking_change '
                                       f'"$(git log -1 --format=%s)" "$(git log -1 --format=%b)"'],
                        capture_output=True, text=True, cwd=str(repo), env=get_isolated_test_env(),
                    )
                    self.assertEqual(bool(ours.stdout.strip()), theirs.returncode == 0, ours.stdout + theirs.stderr)


class DowngradeCheckWiringTest(unittest.TestCase):
    def setUp(self):
        self.text = _UPGRADE_SH.read_text()

    def test_it_runs_before_the_first_write_to_the_cluster(self):
        main = self.text[self.text.index("main() {"):]
        call = main.index('check_downgrade_for_mode "$target_namespace" "$PARAM_UPGRADE_MODE" "$PARAM_IMAGE_TAG" "$repo_dir"')
        self.assertLess(main.index('PARAM_IMAGE_TAG="$(running_image_tag "$target_namespace")"'), call)
        self.assertLess(call, main.index('backfill_session_kv_keys "$target_namespace"'))
        self.assertLess(call, main.index('ensure_clean_helm_release "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace"'))

    def test_a_tag_read_off_the_install_is_not_checked(self):
        # A tagless plan's state tag trails the running tag on an environment that
        # tracks main; checking it would report image lag as a rollback.
        main = self.text[self.text.index("main() {"):]
        named = main.index('[ -z "$PARAM_IMAGE_TAG" ] || target_named_by_run="true"')
        self.assertLess(named, main.index('PARAM_IMAGE_TAG="$(tf_state_image_tag)"'))
        self.assertLess(named, main.index('PARAM_IMAGE_TAG="$(running_image_tag "$target_namespace")"'))
        self.assertIn('if [ "$target_named_by_run" = "true" ]; then\n    check_downgrade_for_mode', main)

    def test_the_flag_is_parsed_and_documented(self):
        proc = subprocess.run(
            ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"; '
                           'parse_args --allow-breaking-downgrade; echo "$PARAM_ALLOW_BREAKING_DOWNGRADE"; show_help'],
            capture_output=True, text=True, env=get_isolated_test_env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("true\n"), proc.stdout)
        self.assertIn("--allow-breaking-downgrade", proc.stdout.split("\n", 1)[1])


class UpgradeWindowCheckTest(unittest.TestCase):
    """check_upgrade_window: a forward move from outside the 30-day window is refused and names the stepping stone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.sources = self.tmp / "sources"
        (self.sources / "scripts" / "release").mkdir(parents=True)
        self.today = datetime.datetime.now(datetime.timezone.utc).date()

    def _dates(self, **ages):
        """Writes the dates file: each keyword is a release (0_40_0) and its age in days."""
        lines = ["# a comment line, as the shipped file has"]
        for name, age in ages.items():
            lines.append(f"{name.replace('_', '.')} {(self.today - datetime.timedelta(days=age)).isoformat()}")
        (self.sources / "scripts" / "release" / "release-dates.txt").write_text("\n".join(lines) + "\n")

    def _run(self, body, plan=False, bin_dir=None):
        setup = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'PARAM_PLAN={"true" if plan else "false"}\n'
            f"{body}"
            "echo CONTINUED\n"
        )
        proc = subprocess.run(
            ["bash", "-c", setup], capture_output=True, text=True, cwd=str(self.tmp),
            env=get_isolated_test_env(bin_dir=bin_dir) if bin_dir else get_isolated_test_env(),
        )
        return proc, proc.stdout + proc.stderr

    def _check(self, target, installed, plan=False):
        return self._run(
            f"check_upgrade_window {shlex.quote(str(self.sources))} {shlex.quote(target)} {shlex.quote(installed)}\n",
            plan=plan,
        )

    def test_a_move_from_inside_the_window_says_nothing(self):
        self._dates(**{"0_60_0": 10})
        proc, out = self._check("0.70.0", "0.60.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(proc.stdout.strip(), "CONTINUED", out)

    def test_the_last_day_of_the_window_passes_and_the_next_is_refused(self):
        self._dates(**{"0_60_0": 30, "0_61_0": 31})
        proc, out = self._check("0.70.0", "0.60.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(proc.stdout.strip(), "CONTINUED", out)
        proc, out = self._check("0.70.0", "0.61.0")
        self.assertEqual(proc.returncode, 1, out)
        published = (self.today - datetime.timedelta(days=31)).isoformat()
        self.assertIn(f"runs 0.61.0, published {published}, 31 days ago", out)
        self.assertIn("outside the 30-day upgrade window", out)
        self.assertIn(
            "Upgrade to 0.63.0 first with that release's own upgrade.sh "
            "(https://raw.githubusercontent.com/gke-labs/kube-agents/0.63.0/upgrade.sh, or the 0.63.0 release bundle), "
            "then run 0.70.0's again.",
            out,
        )
        self.assertIn("https://kubeagents.dev/install/upgrade/", out)
        self.assertNotIn("CONTINUED", out)

    def test_a_release_older_than_the_stepping_stone_is_sent_through_it(self):
        self._dates(**{"0_40_0": 200})
        proc, out = self._check("0.90.0", "0.40.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("Upgrade to 0.63.0 first", out)
        # The hop the refusal names, and any move short of it, goes through.
        for target in ("0.63.0", "0.50.0"):
            with self.subTest(target=target):
                proc, out = self._check(target, "0.40.0")
                self.assertEqual(proc.returncode, 0, out)
                self.assertEqual(proc.stdout.strip(), "CONTINUED", out)

    def test_a_move_from_the_stepping_stone_or_newer_is_not_held_until_there_is_a_later_stone(self):
        self._dates(**{"0_63_0": 90, "0_64_0": 80})
        for installed in ("0.63.0", "0.64.0"):
            with self.subTest(installed=installed):
                proc, out = self._check("0.90.0", installed)
                self.assertEqual(proc.returncode, 0, out)
                self.assertEqual(proc.stdout.strip(), "CONTINUED", out)

    def test_the_window_resets_at_a_major_version(self):
        self._dates(**{"0_40_0": 200})
        proc, out = self._check("1.0.0", "0.40.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertEqual(proc.stdout.strip(), "CONTINUED", out)

    def test_a_release_the_dates_file_does_not_list_is_not_checked(self):
        self._dates(**{"0_40_0": 200})
        proc, out = self._check("0.70.0", "0.41.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("gives no publish date for 0.41.0, so the upgrade window is not checked", out)
        (self.sources / "scripts" / "release" / "release-dates.txt").unlink()
        proc, out = self._check("0.70.0", "0.40.0")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("gives no publish date for 0.40.0", out)

    def test_a_last_line_without_a_newline_is_read(self):
        dates = self.sources / "scripts" / "release" / "release-dates.txt"
        dates.write_text(f"0.40.0 {(self.today - datetime.timedelta(days=200)).isoformat()}")
        proc, out = self._check("0.70.0", "0.40.0")
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("outside the 30-day upgrade window", out)

    def test_a_malformed_date_is_not_checked(self):
        (self.sources / "scripts" / "release" / "release-dates.txt").write_text("0.40.0 2026-13-01\n0.41.0 soon\n")
        for installed in ("0.40.0", "0.41.0"):
            with self.subTest(installed=installed):
                proc, out = self._check("0.70.0", installed)
                self.assertEqual(proc.returncode, 0, out)
                self.assertIn(f"gives no publish date for {installed}", out)

    def test_a_plan_warns_and_continues(self):
        self._dates(**{"0_40_0": 200})
        proc, out = self._check("0.70.0", "0.40.0", plan=True)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("outside the 30-day upgrade window", out)
        self.assertIn("A real run refuses to move it to 0.70.0. Upgrade to 0.63.0 first", out)
        self.assertIn("CONTINUED", out)

    def test_a_rollback_the_same_tag_and_a_commit_build_say_nothing(self):
        self._dates(**{"0_40_0": 200, "0_41_0": 199})
        for target, installed in (("0.40.0", "0.41.0"), ("0.40.0", "0.40.0"), ("0.70.0", "a" * 40), ("a" * 40, "0.40.0")):
            with self.subTest(target=target, installed=installed):
                proc, out = self._check(target, installed)
                self.assertEqual(proc.returncode, 0, out)
                self.assertEqual(proc.stdout.strip(), "CONTINUED", out)

    def test_each_mode_holds_the_tag_of_the_component_it_moves(self):
        self._dates(**{"0_40_0": 200, "0_69_0": 1})
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for mode, agent, operator, refused in (
            ("operator", "0.69.0", "0.40.0", True),
            ("operator", "0.40.0", "0.69.0", False),
            ("harness", "0.40.0", "0.69.0", True),
            ("harness", "0.69.0", "0.40.0", False),
            ("full", "0.69.0", "0.40.0", True),
        ):
            with self.subTest(mode=mode, agent=agent, operator=operator):
                kubectl = bin_dir / "kubectl"
                kubectl.write_text(
                    "#!/usr/bin/env bash\n"
                    'case "$3" in\n'
                    f'  platform-agent-gateway) echo "ghcr.io/x/platform-agent:{agent}" ;;\n'
                    f'  kube-agents-controller-manager) echo "ghcr.io/x/k8s-operator:{operator}" ;;\n'
                    "  *) exit 1 ;;\n"
                    "esac\n"
                )
                kubectl.chmod(0o755)
                proc, out = self._run(
                    f"check_downgrade_for_mode ns {mode} 0.70.0 {shlex.quote(str(self.sources))}\n", bin_dir=str(bin_dir),
                )
                self.assertEqual(proc.returncode, 1 if refused else 0, out)
                if refused:
                    self.assertIn("runs 0.40.0", out)

    def test_the_day_number_matches_the_calendar(self):
        dates = ["1970-01-01", "2000-02-29", "2024-02-29", "2026-03-01", "2026-12-31", "2100-03-01", "1969-12-31"]
        script = "".join(f"civil_day_number {d}\n" for d in dates)
        proc, out = self._run(script)
        self.assertEqual(proc.returncode, 0, out)
        epoch = datetime.date(1970, 1, 1)
        want = [str((datetime.date.fromisoformat(d) - epoch).days) for d in dates]
        self.assertEqual(proc.stdout.split()[:-1], want)
        for bad in ("2026-00-10", "2026-12-32", "26-12-01", "", "2026-1-01"):
            with self.subTest(bad=bad):
                proc, out = self._run(f"civil_day_number {shlex.quote(bad)} && echo PARSED\n")
                self.assertNotIn("PARSED", out)

    def test_the_shipped_dates_file_lists_every_release_oldest_first_and_the_stone(self):
        lines = [
            line for line in (_REPO_ROOT / "scripts" / "release" / "release-dates.txt").read_text().splitlines()
            if line and not line.startswith("#")
        ]
        versions = []
        for line in lines:
            with self.subTest(line=line):
                self.assertRegex(line, r"^\d+\.\d+\.\d+ \d{4}-\d{2}-\d{2}$")
                version, date = line.split()
                datetime.date.fromisoformat(date)
                versions.append(tuple(int(x) for x in version.split(".")))
        self.assertEqual(versions, sorted(versions))
        self.assertEqual(len(versions), len(set(versions)))
        stone = re.search(r'^readonly UPGRADE_STEPPING_STONE="([^"]+)"$', _UPGRADE_SH.read_text(), re.M).group(1)
        self.assertIn(tuple(int(x) for x in stone.split(".")), versions)
        # The release bundle carries it: scripts/ is one of the directories it packs.
        common = (_REPO_ROOT / "scripts" / "release" / "common.sh").read_text()
        bundle_dirs = re.search(r"RELEASE_BUNDLE_DIRECTORIES=\(([^)]*)\)", common).group(1)
        self.assertIn('"scripts"', bundle_dirs.split())


class TargetImageCheckWiringTest(unittest.TestCase):
    """upgrade.sh asks the registry for the target's images
    (check_target_images_exist, scripts/installer/installer_common.sh) after it
    knows the tag and before anything is written. The block runs from the
    source with the check and the reads stubbed."""

    def setUp(self):
        self.text = _UPGRADE_SH.read_text()
        self.main = self.text[self.text.index("main() {"):]

    def _run(self, mode="full", plan="false", skip="false", check="refuses", registry_prefix="", served="served.example.com/kube-agents"):
        start = self.main.index('  if [ "$PARAM_SKIP_IMAGE_CHECK" = "true" ]; then')
        block = self.main[start:self.main.index("\n  fi\n", start) + len("\n  fi\n")]
        checks = {
            "refuses": 'check_target_images_exist() { echo "CHECK $*"; return 1; }',
            "passes": 'check_target_images_exist() { echo "CHECK $*"; }',
            # An older target's installer_common.sh, which lacks the check.
            "absent": "unset -f check_target_images_exist",
        }
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            f'running_image_registry() {{ echo "ASKED_SERVED $*" >&2; echo "{served}"; }}\n{checks[check]}\n'
            "trap 'echo \"GATE=$UPGRADE_APPLY_STARTED\"' EXIT\n"
            f'PARAM_UPGRADE_MODE={mode}; PARAM_PLAN={plan}; PARAM_SKIP_IMAGE_CHECK={skip}; PARAM_IMAGE_TAG=1.2.3\n'
            f'REGISTRY_PREFIX="{registry_prefix}"; DEFAULT_REGISTRY_PREFIX=default.example.com/kube-agents\n'
            'repo_dir=/tree; target_namespace=kube-agents\n'
            f"_block() {{\n{block}\n}}\n_block\necho WENT_ON\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=get_isolated_test_env(), cwd=str(_REPO_ROOT))

    def test_it_runs_before_the_first_write_to_the_cluster(self):
        call = self.main.index('check_target_images_exist "$repo_dir"')
        self.assertLess(self.main.index('PARAM_IMAGE_TAG="$(running_image_tag "$target_namespace")"'), call)
        self.assertLess(call, self.main.index('backfill_session_kv_keys "$target_namespace"'))
        self.assertLess(call, self.main.index('ensure_clean_helm_release "$KUBE_AGENTS_HELM_RELEASE" "$target_namespace"'))
        self.assertLess(call, self.main.index('UPGRADE_APPLY_STARTED="true"'))

    def test_a_refusal_stops_the_run_with_the_gate_down(self):
        for mode in ("operator", "harness", "full"):
            with self.subTest(mode=mode):
                proc = self._run(mode=mode)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("GATE=false", proc.stdout)
                self.assertNotIn("WENT_ON", proc.stdout)

    def test_a_full_apply_asks_the_registry_the_configuration_renders(self):
        self.assertIn("CHECK /tree mirror.example.com/x 1.2.3 kube-agents refuse\n",
                      self._run(check="passes", registry_prefix="mirror.example.com/x").stdout)
        # No prefix recorded: the apply renders the default registry, whatever the install serves.
        self.assertIn("CHECK /tree default.example.com/kube-agents 1.2.3 kube-agents refuse\n", self._run(check="passes").stdout)

    def test_a_retag_asks_the_registry_the_install_serves(self):
        for mode in ("operator", "harness"):
            with self.subTest(mode=mode):
                proc = self._run(mode=mode, check="passes", registry_prefix="mirror.example.com/x")
                # "served": the refusal then does not send the reader to REGISTRY_PREFIX, which a retag ignores.
                self.assertIn("CHECK /tree served.example.com/kube-agents 1.2.3 kube-agents refuse served\n", proc.stdout, proc.stderr)
                # The mode goes with the question: operator mode reads the operator Deployment.
                self.assertIn(f"ASKED_SERVED kube-agents {mode}\n", proc.stderr)
        # An install whose registry cannot be read falls back to the configuration's.
        proc = self._run(mode="operator", check="passes", registry_prefix="mirror.example.com/x", served="")
        self.assertIn("CHECK /tree mirror.example.com/x 1.2.3 kube-agents refuse\n", proc.stdout, proc.stderr)

    def test_a_plan_asks_in_warn_mode_and_ends_on_the_summary(self):
        proc = self._run(plan="true", check="passes", registry_prefix="mirror.example.com/x")
        self.assertIn("CHECK /tree mirror.example.com/x 1.2.3 kube-agents warn\n", proc.stdout, proc.stderr)
        plan = self.main[self.main.index('print_step "4. Planning (read-only)"'):self.main.index('exit "$plan_status"')]
        self.assertIn("print_target_image_check_summary", plan)
        self.assertLess(plan.index("run_lifecycle"), plan.index("print_target_image_check_summary"))

    def test_the_skip_flag_and_an_older_target_go_on_unchecked(self):
        proc = self._run(skip="true")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("CHECK", proc.stdout)
        self.assertIn("--skip-image-check: not asking the registry", proc.stdout)
        self.assertIn("WENT_ON", proc.stdout)
        proc = self._run(check="absent")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("WENT_ON", proc.stdout)

    def test_the_flag_is_parsed_and_documented(self):
        proc = subprocess.run(
            ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"; '
                           'echo "$PARAM_SKIP_IMAGE_CHECK"; parse_args --skip-image-check; echo "$PARAM_SKIP_IMAGE_CHECK"; show_help'],
            capture_output=True, text=True, env=get_isolated_test_env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if "Sourced upgrade.sh" not in l]
        self.assertEqual(lines[:2], ["false", "true"], proc.stdout)
        self.assertIn("--skip-image-check", "\n".join(lines[2:]))


class UpgradeSizingProfileAndScanTest(unittest.TestCase):
    """#6407: --sizing-profile wiring, pre-apply cluster scan, and harness CRD safety."""

    def test_the_flag_is_parsed_validated_and_helped(self):
        for args, expected in (
            ("--sizing-profile=fleet", "PARAM=[fleet] PASSED=[true]"),
            ("--sizing-profile medium", "PARAM=[medium] PASSED=[true]"),
        ):
            with self.subTest(args=args):
                proc = subprocess.run(
                    [
                        "bash", "-c",
                        f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                        f'parse_args {args}\n'
                        'echo "PARAM=[$PARAM_PLATFORM_AGENT_SIZING_PROFILE] PASSED=[$PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED]"\nshow_help',
                    ],
                    capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn(expected, proc.stdout)
                self.assertIn("--sizing-profile PROFILE", proc.stdout)

    def test_scan_runs_before_mode_dispatch_and_skips_offline_dry_run(self):
        text = _UPGRADE_SH.read_text(encoding="utf-8")
        dry_run_block = text[text.index('if [ "$PARAM_DRY_RUN" = "true" ]; then') : text.index('export PROJECT_ID="$target_project"')]
        self.assertIn("Runtime Sizing Profile:", dry_run_block)
        self.assertNotIn("report_cluster_sizing_guidance", dry_run_block)

        write_tfvars = text.index('write_tfvars_from_state "$tfvars_file" "$PARAM_IMAGE_TAG"')
        scan_call = text.index('report_cluster_sizing_guidance "${SIZING_SCAN_CONTEXT_UPGRADE:-upgrade}" "$target_project"')
        plan_branch = text.index('if [ "$PARAM_PLAN" = "true" ]; then', write_tfvars)
        dispatch = text.index('case "$PARAM_UPGRADE_MODE" in', plan_branch)
        self.assertLess(write_tfvars, scan_call)
        self.assertLess(scan_call, plan_branch)
        self.assertLess(plan_branch, dispatch)

    def test_harness_arm_sets_sizing_profile_when_crd_supports_it_and_guards_legacy_crd(self):
        text = _UPGRADE_SH.read_text(encoding="utf-8")
        harness = text[text.index("    harness)") : text.index("    full)")]
        marker = "      HARNESS_EXTRA_SET_ARGS=()\n"
        end_marker = '      harness_retag_keys "$RETAG_VALUES_JSON"'
        prep_block = harness[harness.index(marker) : harness.index(end_marker)]

        helm_retag_start = text.index("  helm_retag() {")
        helm_retag_fn = text[helm_retag_start : text.index("\n  }\n", helm_retag_start) + len("\n  }\n")]

        with_field = '{"spec":{"versions":[{"storage":true,"schema":{"openAPIV3Schema":{"properties":{"spec":{"properties":{"deployment":{"properties":{"sizingProfile":{"type":"string"}}}}}}}}}]}}'
        without_field = '{"spec":{"versions":[{"storage":true,"schema":{"openAPIV3Schema":{"properties":{"spec":{"properties":{"deployment":{"properties":{}}}}}}}}]}}'

        def run_case(crd_json, explicit, release_json="{}", crd_rc=0):
            with tempfile.TemporaryDirectory() as tmp:
                bin_dir = pathlib.Path(tmp) / "bin"
                bin_dir.mkdir()
                k = bin_dir / "kubectl"
                k.write_text(f"#!/usr/bin/env bash\nprintf '%s' {shlex.quote(crd_json)}\nexit {crd_rc}\n")
                k.chmod(0o755)
                helm = bin_dir / "helm"
                helm.write_text(_HELM_ECHO_STUB)
                helm.chmod(0o755)
                script = (
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                    f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                    f'{helm_retag_fn}\n'
                    'repo_dir="."\ntarget_namespace="kubeagents-system"\nPARAM_IMAGE_TAG="0.3.0"\n'
                    'HARNESS_RETAG_KEYS=("platformAgent.deployment.image.tag")\n'
                    f'RETAG_VALUES_JSON={shlex.quote(release_json)}\n'
                    f'sizing_profile_explicit={shlex.quote(explicit)}\n'
                    f'run_harness_prep() {{\n{prep_block}\n}}\n'
                    'run_harness_prep\n'
                    'helm_retag "${HARNESS_RETAG_KEYS[@]}"\n'
                )
                return subprocess.run(
                    ["bash", "-c", script],
                    capture_output=True, text=True,
                    env=get_isolated_test_env(overrides={"PLATFORM_AGENT_SIZING_PROFILE": ""}, bin_dir=str(bin_dir)),
                    cwd=str(_REPO_ROOT),
                )

        # 1. Supported CRD + unset release value -> wires auto
        p_ok = run_case(with_field, "false", "{}")
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertIn("--set platformAgent.deployment.sizingProfile=auto", p_ok.stdout)

        # 2. Supported CRD + implicit + release already sets fleet -> preserves existing override
        p_keep = run_case(with_field, "false", '{"platformAgent":{"deployment":{"sizingProfile":"fleet"}}}')
        self.assertEqual(p_keep.returncode, 0, p_keep.stdout + p_keep.stderr)
        self.assertNotIn("--set platformAgent.deployment.sizingProfile=", p_keep.stdout)

        # 3. Legacy CRD + implicit default -> warns cleanly and still re-tags image
        p_warn = run_case(without_field, "false", "{}")
        self.assertEqual(p_warn.returncode, 0, p_warn.stdout + p_warn.stderr)
        self.assertIn("predates spec.deployment.sizingProfile", p_warn.stdout + p_warn.stderr)
        self.assertNotIn("--set platformAgent.deployment.sizingProfile=", p_warn.stdout)
        self.assertIn("--set platformAgent.deployment.image.tag=0.3.0", p_warn.stdout)

        # 4. Legacy CRD + explicit --sizing-profile / install.env -> refuses before helm upgrade
        p_refuse = run_case(without_field, "true", "{}")
        self.assertEqual(p_refuse.returncode, 1, p_refuse.stdout + p_refuse.stderr)
        self.assertIn("predates spec.deployment.sizingProfile", p_refuse.stdout + p_refuse.stderr)
        self.assertNotIn("HELM:", p_refuse.stdout)

        # 5. Unreadable/forbidden CRD (rc=2): implicit warns & proceeds; explicit refuses before helm
        p_unreadable_warn = run_case("", "false", "{}", crd_rc=1)
        self.assertEqual(p_unreadable_warn.returncode, 0, p_unreadable_warn.stdout + p_unreadable_warn.stderr)
        self.assertIn("Could not probe installed PlatformAgent CRD", p_unreadable_warn.stdout + p_unreadable_warn.stderr)
        self.assertIn("--set platformAgent.deployment.image.tag=0.3.0", p_unreadable_warn.stdout)

        p_unreadable_refuse = run_case("", "true", "{}", crd_rc=1)
        self.assertEqual(p_unreadable_refuse.returncode, 1, p_unreadable_refuse.stdout + p_unreadable_refuse.stderr)
        self.assertIn("Cannot verify whether the installed PlatformAgent CRD supports", p_unreadable_refuse.stdout + p_unreadable_refuse.stderr)
        self.assertNotIn("HELM:", p_unreadable_refuse.stdout)

        # 6. Older target chart schema lacking sizingProfile: warns when implicit, refuses when explicit, and survives unset DEFAULT_PLATFORM_AGENT_SIZING_PROFILE under set -u.
        for explicit, expect_rc in (("false", 0), ("true", 1)):
            with self.subTest(schema_without_sizing=True, explicit=explicit):
                with tempfile.TemporaryDirectory() as tmp:
                    bin_dir = pathlib.Path(tmp) / "bin"
                    bin_dir.mkdir()
                    k = bin_dir / "kubectl"
                    k.write_text(f"#!/usr/bin/env bash\nprintf '%s' {shlex.quote(with_field)}\nexit 0\n")
                    k.chmod(0o755)
                    helm = bin_dir / "helm"
                    helm.write_text(_HELM_ECHO_STUB)
                    helm.chmod(0o755)
                    schema_dir = pathlib.Path(tmp) / "charts" / "kube-agents"
                    schema_dir.mkdir(parents=True)
                    (schema_dir / "values.schema.json").write_text(
                        '{"properties":{"platformAgent":{"properties":{"deployment":{"properties":{}}}}}}'
                    )
                    script = (
                        f'set -u\nKUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                        f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                        'unset DEFAULT_PLATFORM_AGENT_SIZING_PROFILE\n'
                        f'{helm_retag_fn}\n'
                        f'repo_dir={shlex.quote(tmp)}\ntarget_namespace="kubeagents-system"\nPARAM_IMAGE_TAG="0.3.0"\n'
                        'HARNESS_RETAG_KEYS=("platformAgent.deployment.image.tag")\n'
                        'RETAG_VALUES_JSON="{}"\n'
                        f'sizing_profile_explicit={shlex.quote(explicit)}\n'
                        f'run_harness_prep() {{\n{prep_block}\n}}\n'
                        'run_harness_prep\n'
                        'helm_retag "${HARNESS_RETAG_KEYS[@]}"\n'
                    )
                    p_schema = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True, text=True,
                        env=get_isolated_test_env(overrides={"PLATFORM_AGENT_SIZING_PROFILE": ""}, bin_dir=str(bin_dir)),
                        cwd=str(_REPO_ROOT),
                    )
                    out = p_schema.stdout + p_schema.stderr
                    self.assertEqual(p_schema.returncode, expect_rc, out)
                    self.assertIn("does not declare platformAgent.deployment.sizingProfile", out)
                    self.assertNotIn("--set platformAgent.deployment.sizingProfile=", p_schema.stdout)
                    if expect_rc == 0:
                        self.assertIn("--set platformAgent.deployment.image.tag=0.3.0", p_schema.stdout)
                    else:
                        self.assertNotIn("HELM:", p_schema.stdout)

        # 7. Target checkout predating #6470 (installer_common.sh lacks crd_supports_platform_agent_sizing_profile
        #    and its helper constants): schema refusal must still fire when schema lacks sizingProfile, and
        #    inline CRD probe fallback must apply or refuse cleanly when schema declares sizingProfile.
        for schema_has_field, crd_json, explicit, expect_rc, want_msg, want_set in (
            (False, with_field, "true", 1, "does not declare platformAgent.deployment.sizingProfile", False),
            (False, with_field, "false", 0, "does not declare platformAgent.deployment.sizingProfile", False),
            (True, with_field, "true", 0, None, True),
            (True, without_field, "true", 1, "predates spec.deployment.sizingProfile", False),
            (True, without_field, "false", 0, "predates spec.deployment.sizingProfile", False),
            (True, "", "true", 1, "Cannot verify whether the installed PlatformAgent CRD supports", False),
        ):
            with self.subTest(legacy_target_checkout=True, schema_has_field=schema_has_field, crd_ok=(crd_json == with_field), explicit=explicit):
                with tempfile.TemporaryDirectory() as tmp:
                    bin_dir = pathlib.Path(tmp) / "bin"
                    bin_dir.mkdir()
                    k = bin_dir / "kubectl"
                    k_rc = 0 if crd_json else 1
                    k.write_text(f"#!/usr/bin/env bash\nprintf '%s' {shlex.quote(crd_json)}\nexit {k_rc}\n")
                    k.chmod(0o755)
                    helm = bin_dir / "helm"
                    helm.write_text(_HELM_ECHO_STUB)
                    helm.chmod(0o755)
                    schema_dir = pathlib.Path(tmp) / "charts" / "kube-agents"
                    schema_dir.mkdir(parents=True)
                    field_json = '{"sizingProfile":{"type":"string"}}' if schema_has_field else '{}'
                    (schema_dir / "values.schema.json").write_text(
                        f'{{"properties":{{"platformAgent":{{"properties":{{"deployment":{{"properties":{field_json}}}}}}}}}}}'
                    )
                    script = (
                        f'set -u\nKUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                        f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                        'unset -f crd_supports_platform_agent_sizing_profile\n'
                        'unset DEFAULT_PLATFORM_AGENT_SIZING_PROFILE\n'
                        'unset -f gke_context_name\n'
                        f'{helm_retag_fn}\n'
                        f'repo_dir={shlex.quote(tmp)}\ntarget_namespace="kubeagents-system"\nPARAM_IMAGE_TAG="0.3.0"\n'
                        'HARNESS_RETAG_KEYS=("platformAgent.deployment.image.tag")\n'
                        'RETAG_VALUES_JSON="{}"\n'
                        f'sizing_profile_explicit={shlex.quote(explicit)}\n'
                        'PLATFORM_AGENT_SIZING_PROFILE="fleet"\n'
                        f'run_harness_prep() {{\n{prep_block}\n}}\n'
                        'run_harness_prep\n'
                        'helm_retag "${HARNESS_RETAG_KEYS[@]}"\n'
                    )
                    p_old = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True, text=True,
                        env=get_isolated_test_env(bin_dir=str(bin_dir)),
                        cwd=str(_REPO_ROOT),
                    )
                    out = p_old.stdout + p_old.stderr
                    self.assertEqual(p_old.returncode, expect_rc, out)
                    if want_msg:
                        self.assertIn(want_msg, out)
                    if want_set:
                        self.assertIn("--set platformAgent.deployment.sizingProfile=fleet", p_old.stdout)
                    else:
                        self.assertNotIn("--set platformAgent.deployment.sizingProfile=", p_old.stdout)

    def test_validates_and_prints_without_default_var_or_helper_under_set_u(self):
        text = _UPGRADE_SH.read_text(encoding="utf-8")
        val_start = text.index('  _upgrade_validate_sizing_profile() {\n')
        val_end = text.index('  # A GITHUB_APP_ID', val_start)
        val_block = text[val_start:val_end]
        dry_marker = '    local dry_run_profile="'
        dry_start = text.index(dry_marker)
        echo_start = text.index('    echo -e "  • ${C_CYAN}Runtime Sizing Profile:', dry_start)
        dry_block = text[dry_start : text.index("\n", echo_start)]
        p_unset = subprocess.run(
            [
                "bash", "-c",
                f'set -u\nKUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                'unset DEFAULT_PLATFORM_AGENT_SIZING_PROFILE\n'
                'PLATFORM_AGENT_SIZING_PROFILE=""\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE="small"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"\n'
                'install_env_file="/tmp/install.env"\n'
                f'run_val() {{\n{val_block}\n}}\nrun_val\n'
                'unset PLATFORM_AGENT_SIZING_PROFILE\n'
                f'show_dry() {{\n{dry_block}\n}}\nshow_dry\n',
            ],
            capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )
        out = p_unset.stdout + p_unset.stderr
        self.assertEqual(p_unset.returncode, 0, out)
        self.assertIn("--sizing-profile='small' applies for this run only", out)
        self.assertIn("Runtime Sizing Profile:", out)
        self.assertIn("auto", out)

    def test_validates_without_helper_from_older_target_checkout_and_warns_on_override(self):
        text = _UPGRADE_SH.read_text(encoding="utf-8")
        val_start = text.index('  _upgrade_validate_sizing_profile() {\n')
        val_end = text.index('  # A GITHUB_APP_ID', val_start)
        val_block = text[val_start:val_end]
        p_bad = subprocess.run(
            [
                "bash", "-c",
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                'PLATFORM_AGENT_SIZING_PROFILE="small"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE="bogus"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"\n'
                f'run_val() {{\n{val_block}\n}}\nrun_val\n',
            ],
            capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )
        self.assertEqual(p_bad.returncode, 1)
        self.assertIn("--sizing-profile='bogus' is not valid", p_bad.stdout + p_bad.stderr)

        p_override = subprocess.run(
            [
                "bash", "-c",
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                'install_env_file="/tmp/install.env"\n'
                'PLATFORM_AGENT_SIZING_PROFILE="small"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE="fleet"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"\n'
                f'run_val() {{\n{val_block}\n}}\nrun_val\n',
            ],
            capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )
        self.assertEqual(p_override.returncode, 0, p_override.stdout + p_override.stderr)
        self.assertIn("--sizing-profile='fleet' overrides PLATFORM_AGENT_SIZING_PROFILE='small'", p_override.stdout + p_override.stderr)

    def test_operator_mode_refuses_sizing_profile_flag_and_marks_dry_run_and_resolves_project_number(self):
        text = _UPGRADE_SH.read_text(encoding="utf-8")
        mode_start = text.index('  case "$PARAM_UPGRADE_MODE" in\n')
        mode_end = text.index('  if [ "$PARAM_DRY_RUN" = "true" ] && [ "$PARAM_PLAN" = "true" ]; then\n', mode_start)
        mode_block = text[mode_start:mode_end]
        p_op = subprocess.run(
            [
                "bash", "-c",
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                'PARAM_UPGRADE_MODE="operator"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE="fleet"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"\n'
                f'check_mode() {{\n{mode_block}\n}}\ncheck_mode\n',
            ],
            capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )
        self.assertEqual(p_op.returncode, 1)
        self.assertIn("--sizing-profile does not apply to --upgrade-mode=operator", p_op.stdout + p_op.stderr)

        dry_start = text.index('    local dry_run_profile=')
        dry_end = text.index('    echo -e "  • ${C_CYAN}Secrets:', dry_start)
        dry_block = text[dry_start:dry_end]
        p_dry = subprocess.run(
            [
                "bash", "-c",
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                'PARAM_UPGRADE_MODE="operator"\n'
                'PLATFORM_AGENT_SIZING_PROFILE="fleet"\n'
                f'show_dry() {{\n{dry_block}\n}}\nshow_dry\n',
            ],
            capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
        )
        self.assertEqual(p_dry.returncode, 0, p_dry.stdout + p_dry.stderr)
        self.assertIn("fleet (not applied in --upgrade-mode=operator)", p_dry.stdout)

        proj_start = text.index('  if command -v gcloud >/dev/null 2>&1;')
        proj_end = text.index('  if declare -F report_cluster_sizing_guidance', proj_start)
        proj_block = text[proj_start:proj_end]
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            g = bin_dir / "gcloud"
            g.write_text('#!/usr/bin/env bash\nif [ "${1:-}" = "projects" ] && [ "${2:-}" = "describe" ]; then echo "987654321"; exit 0; fi\nexit 1\n')
            g.chmod(0o755)
            p_num = subprocess.run(
                [
                    "bash", "-c",
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                    'target_project="host-proj"\nPROJECT_NUMBER="111111"\n'
                    f'resolve_num() {{\n{proj_block}\n}}\nresolve_num\necho "PN=[$PROJECT_NUMBER]"\n',
                ],
                capture_output=True, text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)), cwd=str(_REPO_ROOT),
            )
            self.assertEqual(p_num.returncode, 0, p_num.stdout + p_num.stderr)
            self.assertIn("PN=[987654321]", p_num.stdout)

        note_start = text.index('  local effective_operator_sizing=')
        note_end = text.index('\n  if [ "$PARAM_PLAN" = "true" ]; then', note_start)
        note_block = text[note_start:note_end]
        for label, live_present, live_prof, env_prof, want in (
            ("pre-sizing-cr-default-auto", "true", "", "", "sizingProfile='auto'"),
            ("small-to-fleet", "true", "small", "fleet", "sizingProfile='fleet'"),
            ("already-auto", "true", "auto", "", None),
            ("no-live-cr", "false", "", "fleet", None),
        ):
            with self.subTest(operator_skip_note=label):
                p_note = subprocess.run(
                    [
                        "bash", "-c",
                        f'set -u\nKUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                        'PARAM_UPGRADE_MODE="operator"\n'
                        f'LIVE_CR_PRESENT={shlex.quote(live_present)}\n'
                        f'LIVE_CR_SIZING_PROFILE={shlex.quote(live_prof)}\n'
                        f'PLATFORM_AGENT_SIZING_PROFILE={shlex.quote(env_prof)}\n'
                        f'check_note() {{\n{note_block}\n}}\ncheck_note\n',
                    ],
                    capture_output=True, text=True,
                    env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
                )
                self.assertEqual(p_note.returncode, 0, p_note.stdout + p_note.stderr)
                if want is None:
                    self.assertNotIn("--upgrade-mode=operator only applies CRDs", p_note.stdout)
                else:
                    self.assertIn("--upgrade-mode=operator only applies CRDs", p_note.stdout)
                    self.assertIn(want, p_note.stdout)


class KanbanAdmissionPreflightTest(unittest.TestCase):
    """Pre-upgrade detection of kanban.admission memoryBudgetMiB < workerRssCapMiB on live CRs."""

    def _run_preflight(self, cr_json=None, extra_mock=""):
        env = get_isolated_test_env()
        assign = f"PLATFORM_AGENT_CR_JSON={shlex.quote(cr_json)}; " if cr_json is not None else ""
        cmd = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"; '
            f'DEFAULT_NAMESPACE="kubeagents-system"; '
            f'{extra_mock}'
            f'{assign}'
            f'warn_live_cr_kanban_admission "kubeagents-system"'
        )
        return subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True, text=True, env=env,
        )

    def test_warns_when_deployment_resources_override_leaves_budget_below_cap(self):
        import json

        cr = {
            "items": [{
                "metadata": {"name": "platform-agent", "namespace": "kubeagents-system"},
                "spec": {"deployment": {"resources": {"requests": {"memory": "512Mi"}}}},
            }]
        }
        proc = self._run_preflight(json.dumps(cr))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("memoryBudgetMiB=512MiB < workerRssCapMiB=1536MiB", proc.stdout)
        self.assertIn("spec.deployment.resources.requests.memory=512Mi", proc.stdout)
        self.assertIn("has no Helm chart value", proc.stdout)
        self.assertIn("at least 1536Mi", proc.stdout)
        self.assertNotIn('"/spec/deployment/resources"', proc.stdout)
        self.assertNotIn("failClosed: false", proc.stdout)

    def test_reads_live_cr_via_kubectl_when_env_unset(self):
        import json

        cr = {
            "items": [{
                "metadata": {"name": "pa-live", "namespace": "kubeagents-system"},
                "spec": {"deployment": {"resources": {"requests": {"memory": "512Mi"}}}},
            }]
        }
        mock = f"kubectl() {{ printf '%s' {shlex.quote(json.dumps(cr))}; return 0; }}; export -f kubectl; "
        proc = self._run_preflight(cr_json=None, extra_mock=mock)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PlatformAgent 'pa-live'", proc.stdout)
        self.assertIn("spec.deployment.resources.requests.memory=512Mi", proc.stdout)

    def test_warns_on_limits_only_and_clamped_or_si_or_fail_open_or_cap_oversized(self):
        import json

        cases = (
            (
                {"deployment": {"resources": {"limits": {"memory": "1Gi"}}}},
                "limits.memory=1Gi",
                "has no Helm chart value",
            ),
            (
                {"deployment": {"resources": {"requests": {"memory": "256Mi"}}}},
                "memoryBudgetMiB=512MiB",
                "at least 1536Mi",
            ),
            (
                {"deployment": {"resources": {"requests": {"memory": "1.5G"}}}},
                "memoryBudgetMiB=1430MiB",
                "at least 1536Mi",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "4Gi"}, "limits": {"memory": "8Gi"}}},
                    "harness": {"tuning": {"admission": {"memoryBudgetMiB": 1024}}},
                },
                "spec.harness.tuning.admission.memoryBudgetMiB=1024",
                "raise spec.harness.tuning.admission.memoryBudgetMiB to at least 1536 (or clear it to follow container memory request)",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "512Mi"}}},
                    "harness": {"tuning": {"admission": {"memoryBudgetMiB": 1024}}},
                },
                "spec.harness.tuning.admission.memoryBudgetMiB=1024",
                "raise spec.harness.tuning.admission.memoryBudgetMiB to at least 1536 (and raise spec.deployment.resources memory to at least 1536Mi if you want to clear admission)",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "512Mi"}}},
                    "harness": {"tuning": {"admission": {"failClosed": False}}},
                },
                "memoryBudgetMiB=512MiB < workerRssCapMiB=1536MiB",
                "has no Helm chart value",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "4Gi"}}},
                    "harness": {"tuning": {"admission": {"workerRssCapMiB": 5000}}},
                },
                "workerRssCapMiB=5000MiB",
                "lower spec.harness.tuning.admission.workerRssCapMiB to at most 4096, raise spec.harness.tuning.admission.memoryBudgetMiB to at least 5000, or set spec.deployment.resources memory to at least 5000Mi",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "4Gi"}}},
                    "harness": {"tuning": {"admission": {"memoryBudgetMiB": 2048, "workerRssCapMiB": 4096}}},
                },
                "workerRssCapMiB=4096MiB",
                "lower spec.harness.tuning.admission.workerRssCapMiB to at most 2048, or raise spec.harness.tuning.admission.memoryBudgetMiB to at least 4096 (or clear it to follow container memory request)",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "2Gi"}}},
                    "harness": {"tuning": {"admission": {"memoryBudgetMiB": 2048, "workerRssCapMiB": 4096}}},
                },
                "workerRssCapMiB=4096MiB",
                "lower spec.harness.tuning.admission.workerRssCapMiB to at most 2048, or raise spec.harness.tuning.admission.memoryBudgetMiB to at least 4096 via kubectl",
            ),
            (
                {
                    "deployment": {"resources": {"requests": {"memory": "512Mi"}}},
                    "harness": {"tuning": {"admission": {"workerRssCapMiB": 5000}}},
                },
                "workerRssCapMiB=5000MiB",
                "Raise memory under spec.deployment.resources to at least 5000Mi (or set spec.harness.tuning.admission.memoryBudgetMiB to at least 5000, or lower workerRssCapMiB to at most 512)",
            ),
        )
        for raw_spec, want_fragment, want_remedy in cases:
            with self.subTest(want_fragment=want_fragment):
                cr = {"items": [{"metadata": {"name": "pa", "namespace": "kubeagents-system"}, "spec": raw_spec}]}
                proc = self._run_preflight(json.dumps(cr))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("exceeds the pod's admission budget", proc.stdout)
                self.assertIn(want_fragment, proc.stdout)
                self.assertIn(want_remedy, proc.stdout)
                self.assertNotIn("failClosed: false", proc.stdout)
                admission = raw_spec.get("harness", {}).get("tuning", {}).get("admission", {})
                if admission.get("memoryBudgetMiB") == 2048:
                    self.assertNotIn("spec.deployment.resources", proc.stdout)
                if admission.get("workerRssCapMiB") == 5000:
                    self.assertNotIn("clear the sub-cap memory override", proc.stdout)
                if "Note: spec.deployment.resources has no Helm chart value" in proc.stdout and not admission:
                    self.assertNotIn("TF_VAR_extra_helm_values", proc.stdout)
                else:
                    self.assertIn("platformAgent.harness.tuning.admission", proc.stdout)
                    self.assertIn("TF_VAR_extra_helm_values", proc.stdout)

        # Malformed non-integer admission fields on one CR must not abort warnings for remaining CRs.
        mixed_cr = {
            "items": [
                {"metadata": {"name": "pa-malformed"}, "spec": {"harness": {"tuning": {"admission": {"workerRssCapMiB": "not-an-int"}}}}},
                {"metadata": {"name": "pa-subcap"}, "spec": {"deployment": {"resources": {"requests": {"memory": "512Mi"}}}}},
            ]
        }
        proc_mixed = self._run_preflight(json.dumps(mixed_cr))
        self.assertEqual(proc_mixed.returncode, 0, proc_mixed.stderr)
        self.assertIn("PlatformAgent 'pa-subcap'", proc_mixed.stdout)
        self.assertNotIn("TF_VAR_extra_helm_values", proc_mixed.stdout)

    def test_silent_when_valid_or_unreadable(self):
        import json

        for label, payload in (
            ("defaults", {"items": [{"metadata": {"name": "pa"}, "spec": {}}]}),
            ("equal boundary", {"items": [{"metadata": {"name": "pa"}, "spec": {"deployment": {"resources": {"requests": {"memory": "2Gi"}}}, "harness": {"tuning": {"admission": {"workerRssCapMiB": 2048}}}}}]}),
            ("SI 2G >= 1536", {"items": [{"metadata": {"name": "pa"}, "spec": {"deployment": {"resources": {"requests": {"memory": "2G"}}}}}]}),
            ("empty list", {"items": []}),
        ):
            with self.subTest(label=label):
                proc = self._run_preflight(json.dumps(payload))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("exceeds the pod's admission budget", proc.stdout)

        # Missing/unreadable kubectl output fails open silently.
        kubectl_fail = 'kubectl() { return 1; }; export -f kubectl; '
        proc = self._run_preflight(cr_json=None, extra_mock=kubectl_fail)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_preflight_runs_in_main_before_plan_and_mode_dispatch(self):
        text = _UPGRADE_SH.read_text()
        main = text[text.index("main() {"):]
        call_idx = main.index('warn_live_cr_kanban_admission "$target_namespace"')
        self.assertLess(main.index("write_tfvars_from_state"), call_idx)
        self.assertLess(call_idx, main.index('print_step "4. Planning (read-only)"'))
        self.assertLess(call_idx, main.index('case "$PARAM_UPGRADE_MODE" in', main.index('exit "$plan_status"')))

    def test_sourcing_upgrade_and_installer_common_has_no_readonly_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            env_file = tmp_path / "install.env"
            env_file.write_text('PROJECT_ID="ci-test-project"\nCLUSTER_NAME="ci-test-cluster"\nREGION="us-central1"\n')
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            for cmd in ("gcloud", "kubectl", "helm", "jq", "terraform"):
                stub = bin_dir / cmd
                stub.write_text("#!/usr/bin/env bash\nexit 0\n")
                stub.chmod(0o755)
            sha = subprocess.check_output(["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()
            env = get_isolated_test_env(bin_dir=str(bin_dir))
            env["KUBE_AGENTS_INSTALL_ENV"] = str(env_file)
            proc = subprocess.run(
                [
                    str(_UPGRADE_SH),
                    "--dry-run",
                    "-y",
                    "--upgrade-mode=full",
                    "--gcp-project-id=ci-test-project",
                    f"--image-tag={sha}",
                ],
                capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("Dry-Run Upgrade Plan Preview", proc.stdout)


class PostUpgradeHealthVerificationTest(unittest.TestCase):
    """Stage 5 rollout verification skips sandbox and credential-proxy waits in operator mode.

    An operator-only upgrade leaves workload images on the previous revision,
    so a newer operator can render probes (such as the credential broker's :8768
    readiness listener added in 0.24.0) that an older workload image cannot
    answer until --upgrade-mode=harness rolls it.
    """

    def _run_verify(self, mode, restarted_agent="false", fail_targets=(), missing_targets=()):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            log_file = tmp_path / "kubectl.log"
            fail_list = " ".join(shlex.quote(t) for t in fail_targets)
            missing_list = " ".join(shlex.quote(t) for t in missing_targets)
            kubectl_stub = bin_dir / "kubectl"
            kubectl_stub.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log_file))}\n"
                "if [ \"${1:-}\" = \"get\" ]; then\n"
                f"  for m in {missing_list}; do\n"
                "    if [ \"${2:-}/${3:-}\" = \"$m\" ]; then exit 1; fi\n"
                "  done\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"${1:-}\" = \"rollout\" ] && [ \"${2:-}\" = \"status\" ]; then\n"
                f"  for f in {fail_list}; do\n"
                "    if [ \"${3:-}\" = \"$f\" ]; then\n"
                "      echo \"error: timed out waiting for ${3}\" >&2\n"
                "      exit 1\n"
                "    fi\n"
                "  done\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n"
            )
            kubectl_stub.chmod(0o755)

            installer_common = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_UPGRADE_SH}"\n'
                f'source "{installer_common}"\n'
                f'PARAM_UPGRADE_MODE={shlex.quote(mode)}\n'
                'PARAM_IMAGE_TAG=""\n'
                f'verify_post_upgrade_health "kubeagents-system" {shlex.quote(restarted_agent)} "{_REPO_ROOT}"\n'
            )
            env = get_isolated_test_env(bin_dir=str(bin_dir))
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(_REPO_ROOT),
            )
            calls = log_file.read_text().splitlines() if log_file.exists() else []
            return proc, calls

    def test_operator_mode_skips_sandbox_and_broker_waits_even_when_broker_would_fail(self):
        proc, calls = self._run_verify(
            mode="operator",
            restarted_agent="false",
            fail_targets=(
                "statefulset/platform-agent-shell",
                "deployment/platform-agent-credential-proxy",
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rollouts = [c for c in calls if c.startswith("rollout status ")]
        self.assertEqual(len(rollouts), 1, rollouts)
        self.assertIn("deployment/kube-agents-controller-manager", rollouts[0])
        self.assertFalse(any("platform-agent-shell" in c for c in calls), calls)
        self.assertFalse(any("platform-agent-credential-proxy" in c for c in calls), calls)
        self.assertIn("Skipping platform-agent-shell and platform-agent-credential-proxy rollout waits in operator mode", proc.stdout)
        self.assertIn("--upgrade-mode=harness", proc.stdout)

    def test_operator_mode_with_restarted_agent_waits_for_operator_and_gateway_only(self):
        proc, calls = self._run_verify(
            mode="operator",
            restarted_agent="true",
            fail_targets=("deployment/platform-agent-credential-proxy",),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rollouts = [c for c in calls if c.startswith("rollout status ")]
        self.assertEqual(len(rollouts), 2, rollouts)
        self.assertIn("deployment/kube-agents-controller-manager", rollouts[0])
        self.assertIn("deployment/platform-agent-gateway", rollouts[1])
        self.assertFalse(any("platform-agent-shell" in c for c in calls), calls)
        self.assertFalse(any("platform-agent-credential-proxy" in c for c in calls), calls)
        self.assertIn("Skipping platform-agent-shell and platform-agent-credential-proxy rollout waits in operator mode", proc.stdout)

    def test_harness_mode_waits_for_gateway_sandbox_and_broker_and_propagates_failure(self):
        proc_ok, calls_ok = self._run_verify(mode="harness")
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        rollouts_ok = [c for c in calls_ok if c.startswith("rollout status ")]
        self.assertEqual(len(rollouts_ok), 3, rollouts_ok)
        self.assertIn("deployment/platform-agent-gateway", rollouts_ok[0])
        self.assertIn("statefulset/platform-agent-shell", rollouts_ok[1])
        self.assertIn("deployment/platform-agent-credential-proxy", rollouts_ok[2])
        self.assertNotIn("Skipping platform-agent-shell", proc_ok.stdout)

        proc_fail, calls_fail = self._run_verify(
            mode="harness",
            fail_targets=("deployment/platform-agent-credential-proxy",),
        )
        self.assertNotEqual(proc_fail.returncode, 0, proc_fail.stdout + proc_fail.stderr)
        self.assertTrue(
            any("rollout status deployment/platform-agent-credential-proxy" in c for c in calls_fail),
            calls_fail,
        )

    def test_full_mode_waits_for_operator_gateway_sandbox_and_broker_and_propagates_failure(self):
        proc_ok, calls_ok = self._run_verify(mode="full")
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        rollouts_ok = [c for c in calls_ok if c.startswith("rollout status ")]
        self.assertEqual(len(rollouts_ok), 4, rollouts_ok)
        self.assertIn("deployment/kube-agents-controller-manager", rollouts_ok[0])
        self.assertIn("deployment/platform-agent-gateway", rollouts_ok[1])
        self.assertIn("statefulset/platform-agent-shell", rollouts_ok[2])
        self.assertIn("deployment/platform-agent-credential-proxy", rollouts_ok[3])
        self.assertNotIn("Skipping platform-agent-shell", proc_ok.stdout)

        proc_fail, calls_fail = self._run_verify(
            mode="full",
            fail_targets=("deployment/platform-agent-credential-proxy",),
        )
        self.assertNotEqual(proc_fail.returncode, 0, proc_fail.stdout + proc_fail.stderr)
        self.assertTrue(
            any("rollout status deployment/platform-agent-credential-proxy" in c for c in calls_fail),
            calls_fail,
        )

    def test_harness_mode_skips_rollout_wait_when_sandbox_or_broker_object_is_missing(self):
        proc, calls = self._run_verify(
            mode="harness",
            missing_targets=(
                "statefulset/platform-agent-shell",
                "deployment/platform-agent-credential-proxy",
            ),
            fail_targets=(
                "statefulset/platform-agent-shell",
                "deployment/platform-agent-credential-proxy",
            ),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rollouts = [c for c in calls if c.startswith("rollout status ")]
        self.assertEqual(len(rollouts), 1, rollouts)
        self.assertIn("deployment/platform-agent-gateway", rollouts[0])
        self.assertTrue(any("get statefulset platform-agent-shell" in c for c in calls), calls)
        self.assertTrue(any("get deployment platform-agent-credential-proxy" in c for c in calls), calls)

    def test_main_invokes_verify_post_upgrade_health(self):
        text = _UPGRADE_SH.read_text()
        main = text[text.index("main() {"):]
        self.assertIn('verify_post_upgrade_health "$target_namespace" "$restarted_agent" "$repo_dir"', main)


if __name__ == "__main__":
    unittest.main()
