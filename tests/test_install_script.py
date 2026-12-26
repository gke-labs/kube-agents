"""Unit tests for install.sh validation and execution routines.

Tests pure numeric SemVer (X.Y.Z) references, 40-character commit SHAs,
piped stdin (curl | bash) execution, local script path resolution, the
NetworkPolicy enablement sequence install.sh runs against adopted clusters,
and that the helpers driving install.sh here detach from the controlling
terminal, so a prompt auto-selects its default instead of blocking the suite.
"""

import base64
import json
import os
import pathlib
import pty
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.test_installer_common as _installer_common_tests
from tests.testing import no_live_gcloud
from tests.testing.common import (
    INSTALLER_HELP_BANNER,
    INVALID_IMMUTABLE_REFS,
    MOCK_GOOGLE_CHAT_MODE,
    MOCK_SAMPLE_COMMIT_SHA,
    VALID_IMMUTABLE_REFS,
    create_minimal_tools_bin,
    create_mock_git_repo,
    get_isolated_test_env,
    installer_report_env,
)
from tests.testing.release import (
    MOCK_RELEASE_BUNDLE_VERSION,
    create_mock_release_bundle_marker,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_INSTALL_SH = _REPO_ROOT / "install.sh"
_PRINT_NO_CHAT_SH = _REPO_ROOT / "scripts" / "installer" / "print_instructions_no_chat.sh"
# The other two front doors, for the assertion that all three handlers share
# the subshell rule.
_FRONT_DOORS = (_INSTALL_SH, _REPO_ROOT / "upgrade.sh", _REPO_ROOT / "uninstall.sh")
_INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"
# Where main() generates terraform.tfvars when it is handed this checkout, and
# the two names its generator writes there.
_CHECKOUT_COMPOSE_DIR = _REPO_ROOT / "terraform" / "examples" / "full-install"
_GENERATED_TFVARS_NAMES = ("terraform.tfvars", "terraform.tfvars.tmp")
# Stubbed CLI names used by min-version floor tests so step 1 passes presence
# checks without touching host binaries or running auto_install_tool.
_MIN_VERSIONS_STUB_TOOLS = ("kubectl", "gh", "helm", "jq", "gke-gcloud-auth-plugin")
# Host environment variables that downgrade verify_local_source_ref refusals to
# warnings when exported in a developer's shell.
_LENIENT_SOURCE_ENV_KEYS = ("DRY_RUN", "ALLOW_UNVERIFIED_SOURCE")

# install.sh sources the shared helpers from the acquired workspace partway
# through main(), so a validator that leans on one is unreachable from a bare
# KUBE_AGENTS_SOURCE_ONLY source. Prepend this to reach it.
_SOURCE_INSTALLER_COMMON = f'source "{_INSTALLER_COMMON}"; '

# Bound on a sourced install.sh function run through _run_installer_bash.
# Each is a stub-backed call that takes a few seconds at most (the slowest
# measured, a run_menu_system save, takes about two), so a run that reaches
# this is stuck -- on a prompt, if the terminal detach ever slips -- and the
# bound turns that into a failure with output, not a hang.
_INSTALLER_RUN_TIMEOUT_SECONDS = 60
# install.sh's variable for the report file, a seam for tests, and the path a
# real install writes, which INSTALL.md and the install skill tell an agent to
# read.
_INSTALL_REPORT_FILE_ENV = "KUBE_AGENTS_INSTALL_REPORT_FILE"
_INSTALL_REPORT_DEFAULT_FILE = "/tmp/kube-agents-install-report.json"
# What `gcloud container clusters describe` prints for a cluster that does not
# exist, and for one it could not read.
_GCLOUD_CLUSTER_NOT_FOUND = "ERROR: (gcloud.container.clusters.describe) ResponseError: code=404, message=Not found: c."
_GCLOUD_CLUSTER_FORBIDDEN = (
    "ERROR: (gcloud.container.clusters.describe) ResponseError: code=403, message=Required container.clusters.get permission."
)


# For a test that runs the main of install.sh or of upgrade.sh with no dry run:
# bash that looks on the PATH for each tool that main would start for its work,
# or use to install a missing one. For the first one it finds, it prints this
# marker with the tool's name and exits, so main does not start. Such a test
# puts it before main and expects no marker.
_HOST_TOOL_MARKER = "host-tool="
_HOST_TOOL_PROBE = (
    "for tool in git gcloud kubectl helm terraform brew apt-get; do "
    f'command -v "$tool" >/dev/null && {{ echo "{_HOST_TOOL_MARKER}$tool"; exit 97; }}; done\n'
)


def _run_installer_bash(body, env, cwd=_REPO_ROOT):
    """Run a bash body that sources or runs install.sh, detached from any terminal.

    install.sh's prompts read /dev/tty whenever has_controlling_tty finds one,
    and /dev/tty resolves through the controlling terminal rather than stdin,
    so a child that only had stdin redirected still blocks a developer's run
    on the first prompt it reaches, forever, with the prompt captured and
    nothing on screen. start_new_session puts the child in a session with no
    controlling terminal, the branch CI's terminal-less runners already take,
    so every prompt auto-selects its default; stdin is closed for the same
    reason, and the timeout bounds whatever is left. The helpers whose runs
    the hang was traced to go through here, and
    InstallerHelpersDetachFromTheTerminalTest pins both that set and the
    detach itself; a new helper for a function that prompts belongs here too.
    """
    return subprocess.run(
        ["bash", "-c", body],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
        env=env,
        cwd=str(cwd),
    )


def setUpModule():
    # No test here runs the real gcloud: a gcloud call that a test leaves
    # unstubbed goes to a stand-in, and the stand-in fails the module.
    global _NO_GCLOUD
    _NO_GCLOUD = no_live_gcloud.install()


def tearDownModule():
    _NO_GCLOUD.uninstall()


class TestNoLiveGcloud(unittest.TestCase):
    def test_no_test_in_this_module_can_run_the_real_gcloud(self):
        no_live_gcloud.assert_in_force(self, _NO_GCLOUD)


def _checkout_generated_tfvars():
    """The generated tfvars of the checkout's Terraform composition: name, time and size.

    For a test that hands main() the real checkout as its repository: take
    this before the run and give it to _assert_checkout_tfvars_untouched
    after it. main() sources scripts/installer/installer_common.sh from the
    repository after a driver's stubs are defined, so a stub of a function
    that file defines does not hold. write_tfvars_from_state is one: the real
    one then writes terraform.tfvars into the composition directory, which in
    a developer's clone holds the generated file of a real install. A stub of
    tf_compose_dir holds, because install.sh defines it and is not sourced
    again: point it at a temporary directory.
    """
    found = {}
    for name in _GENERATED_TFVARS_NAMES:
        try:
            status = (_CHECKOUT_COMPOSE_DIR / name).stat()
        except FileNotFoundError:
            continue
        found[name] = (status.st_mtime_ns, status.st_size)
    return found


def _assert_checkout_tfvars_untouched(test, before):
    test.assertEqual(
        before, _checkout_generated_tfvars(), f"the run wrote tfvars into the checkout's {_CHECKOUT_COMPOSE_DIR.name}"
    )


class InstallScriptValidationTest(unittest.TestCase):
    def setUp(self):
        """Pin the install configuration to an empty file.

        install.sh loads install.env at source time, so a developer who has a
        real one in this checkout would have its values seeded into every
        PARAM_* these tests read -- and the suite would pass or fail depending
        on whose machine it ran on. Tests that are about the loading itself set
        KUBE_AGENTS_INSTALL_ENV themselves; everything else gets nothing.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._empty_install_env = pathlib.Path(tmp.name) / "install.env"
        self._empty_install_env.write_text("")

    def _run_install_func(self, func_call, env=None, cwd=None, bin_dir=None):
        """Source install.sh in test mode and run the given function call.

        `bin_dir` is prepended to PATH, for the calls that shell out.
        """
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
{func_call}
"""
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        overrides.update(env or {})
        full_env = get_isolated_test_env(
            overrides=overrides,
            bin_dir=bin_dir,
        )
        return _run_installer_bash(setup, full_env, cwd=cwd or _REPO_ROOT)

    # apply_minter_name_defaults (#3504): a name the operator gave wins; the
    # rest come from minter_name_defaults, stubbed here to known values.
    _MINTER_STUB = "minter_name_defaults() { printf 'derived-ring|derived-key|derived-gsa|derived-ksa\\n'; }"
    _MINTER_SHOW = 'echo "ring=$PARAM_KMS_KEYRING key=$PARAM_KMS_KEY gsa=$GITHUB_MINTER_GSA_NAME ksa=$GITHUB_MINTER_KSA_NAME"'

    def _apply_minter_names(self, env=None):
        return self._run_install_func(
            f"{self._MINTER_STUB}; apply_minter_name_defaults test-project ka-today-1; {self._MINTER_SHOW}", env=env)

    def test_a_new_install_naming_nothing_gets_the_per_install_names(self):
        proc = self._apply_minter_names()
        self.assertIn("ring=derived-ring key=derived-key gsa=derived-gsa ksa=derived-ksa", proc.stdout, proc.stderr)

    def test_minter_names_the_operator_gave_are_kept(self):
        """install.env or the environment naming them: never replaced, so an
        install that recorded its names keeps them."""
        proc = self._apply_minter_names(env={
            "KMS_KEYRING": "github-token-minter-keyring",
            "KMS_KEY": "github-token-minter-key",
            "GITHUB_MINTER_GSA_NAME": "kubeagents-github-minter-gsa",
            "GITHUB_MINTER_KSA_NAME": "kubeagents-github-minter",
        })
        self.assertIn("ring=github-token-minter-keyring key=github-token-minter-key gsa=kubeagents-github-minter-gsa"
                      " ksa=kubeagents-github-minter", proc.stdout, proc.stderr)

    def test_a_partly_named_minter_keeps_what_was_named(self):
        proc = self._apply_minter_names(env={"KMS_KEYRING": "my-ring"})
        self.assertIn("ring=my-ring key=derived-key gsa=derived-gsa ksa=derived-ksa", proc.stdout, proc.stderr)

    # confirm_minter_key_owner (#3504), with the state read and the owner read stubbed.
    def _confirm_owner(self, owner, owner_rc=0, state_names="", env=None, answer=None):
        script = (
            f"tf_state_minter_names() {{ printf '{state_names}'; }}; "
            f"minter_key_owner() {{ printf '%s' '{owner}'; return {owner_rc}; }}; "
            + ("has_controlling_tty() { return 0; }; PARAM_NON_INTERACTIVE=false; "
               f"prompt_read() {{ printf -v \"$2\" '%s' '{answer}'; }}; " if answer is not None else
               "PARAM_NON_INTERACTIVE=true; ")
            # In an `if`, as the call site's `|| exit 1` is: install.sh's ERR trap
            # would otherwise abort the shell on the refusal's return 1.
            + 'if confirm_minter_key_owner ring key us-central1 p cluster-b; then rc=0; else rc=1; fi; '
            + 'echo "rc=$rc shared=${MINTER_SHARED_KEY:-} adopt=${MINTER_ADOPT_KEY:-}"'
        )
        return self._run_install_func(script, env=env)

    def test_this_installs_own_key_needs_no_question(self):
        proc = self._confirm_owner("cluster-b/kubeagents-system")
        self.assertIn("rc=0 shared=", proc.stdout, proc.stderr)

    def test_another_installs_key_is_refused_without_a_terminal(self):
        proc = self._confirm_owner("cluster-a/kubeagents-system")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("belongs to install cluster-a/kubeagents-system", proc.stdout + proc.stderr)

    def test_an_unlabelled_key_is_refused_without_a_terminal(self):
        proc = self._confirm_owner("")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("carries no owner labels", proc.stdout + proc.stderr)

    def test_a_yes_at_the_terminal_shares_exactly_that_key(self):
        proc = self._confirm_owner("cluster-a/kubeagents-system", answer="y")
        self.assertIn("rc=0 shared=ring/key", proc.stdout, proc.stderr)

    def test_a_no_at_the_terminal_stops_the_install(self):
        proc = self._confirm_owner("", answer="n")
        self.assertIn("rc=1 shared=", proc.stdout, proc.stderr)

    def test_a_key_already_in_this_state_needs_no_question(self):
        proc = self._confirm_owner("cluster-a/kubeagents-system", state_names="ring|key|gsa")
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_an_unlabelled_key_named_explicitly_is_adopted_as_this_installs_own(self):
        """Naming the key is a choice, not the silent default adoption: adopted, and labelled at the apply."""
        proc = self._confirm_owner("", env={"KMS_KEYRING": "ring", "KMS_KEY": "key"})
        self.assertIn("rc=0 shared= adopt=ring/key", proc.stdout, proc.stderr)

    def test_labels_win_over_an_explicit_name(self):
        proc = self._confirm_owner("cluster-a/kubeagents-system", env={"KMS_KEYRING": "ring", "KMS_KEY": "key"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertNotIn("adopt=ring/key", proc.stdout)

    def test_half_a_name_is_not_an_explicit_choice(self):
        proc = self._confirm_owner("", env={"KMS_KEYRING": "ring"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_an_environment_rebuild_adopts_its_own_unlabelled_key(self):
        """rc and nightly: uninstall, then install.sh -y with the names in the environment.

        provision_environment.sh exports the project-wide names it gets from
        minter_environment_names.sh. The state holds no minter after the
        uninstall, and the key has no labels from before them; named explicitly
        in the environment, it is adopted.
        """
        proc = self._run_install_func(
            "tf_state_minter_names() { printf '||'; }; "
            "minter_key_owner() { return 0; }; PARAM_NON_INTERACTIVE=true; "
            'if confirm_minter_key_owner "$KMS_KEYRING" "$KMS_KEY" us-central1 p cluster-b; then rc=0; else rc=1; fi; '
            'echo "rc=$rc adopt=${MINTER_ADOPT_KEY:-}"',
            env={"KMS_KEYRING": "github-token-minter-keyring", "KMS_KEY": "github-token-minter-key",
                 "GITHUB_APP_ID": "12345"})
        self.assertIn("rc=0 adopt=github-token-minter-keyring/github-token-minter-key", proc.stdout, proc.stderr)

    def _minter_names_given(self, file_text, env=None):
        install_env = self._empty_install_env.parent / "minter-given.env"
        install_env.write_text(file_text)
        return self._run_install_func(
            'echo "ring_given=$PARAM_KMS_KEYRING_GIVEN key_given=$PARAM_KMS_KEY_GIVEN"',
            env={"KUBE_AGENTS_INSTALL_ENV": str(install_env), **(env or {})})

    def test_an_old_install_env_s_default_names_are_not_an_explicit_choice(self):
        """Written before per-install names, with no minter: turning one on must not adopt the shared default key."""
        proc = self._minter_names_given(
            "PROJECT_ID=p\nKMS_KEYRING=github-token-minter-keyring\nKMS_KEY=github-token-minter-key\n")
        self.assertIn("ring_given=false key_given=false", proc.stdout, proc.stderr)

    def test_with_no_defaults_file_a_recorded_name_waits_for_them(self):
        """A first curl | bash run has no install.defaults.env yet: a name the file records fails closed, not open."""
        script = ('minter_name_given my-ring "" true && echo given || echo not-given; '
                  'minter_name_given github-token-minter-keyring "" true && echo given || echo not-given; '
                  'minter_name_given my-ring "" false && echo given || echo not-given')
        proc = self._run_install_func(script)
        self.assertEqual(proc.stdout.split()[-3:], ["not-given", "not-given", "given"], proc.stderr)

    def test_names_the_file_records_are_settled_once_the_defaults_load(self):
        """curl | bash from outside the checkout: no defaults at source time, so the first reading failed closed."""
        script = ('PARAM_KMS_KEYRING=my-ring PARAM_KMS_KEY=my-key PARAM_KMS_KEYRING_GIVEN=false PARAM_KMS_KEY_GIVEN=false '
                  'INSTALL_ENV_RECORDS_KMS_KEYRING=true INSTALL_ENV_RECORDS_KMS_KEY=true INSTALL_ENV_RECORDS_GITHUB_APP=false; '
                  'settle_minter_names_given; '
                  'echo "ring_given=$PARAM_KMS_KEYRING_GIVEN key_given=$PARAM_KMS_KEY_GIVEN"; '
                  'PARAM_KMS_KEYRING=github-token-minter-keyring PARAM_KMS_KEYRING_GIVEN=false; '
                  'settle_minter_names_given; echo "default_given=$PARAM_KMS_KEYRING_GIVEN"')
        proc = self._run_install_func(script)
        self.assertIn("ring_given=true key_given=true", proc.stdout, proc.stderr)
        # The old project-wide default from the file still isn't a choice.
        self.assertIn("default_given=false", proc.stdout, proc.stderr)
        # And resolve_shared_defaults settles them before it fills the defaults in.
        text = _INSTALL_SH.read_text()
        body = text[text.index("resolve_shared_defaults() {"):]
        self.assertLess(body.index("settle_minter_names_given"),
                        body.index('PARAM_KMS_KEYRING="${PARAM_KMS_KEYRING:-$DEFAULT_KMS_KEYRING}"'))

    def test_a_recorded_app_does_not_make_the_file_s_default_names_a_choice(self):
        """An older install turning the minter on by adding GITHUB_APP_ID to its install.env by hand."""
        proc = self._minter_names_given(
            "GITHUB_APP_ID=12345\nKMS_KEYRING=github-token-minter-keyring\nKMS_KEY=github-token-minter-key\n")
        self.assertIn("ring_given=false key_given=false", proc.stdout, proc.stderr)

    def test_names_of_its_own_or_from_the_environment_are_explicit(self):
        proc = self._minter_names_given("KMS_KEYRING=my-ring\nKMS_KEY=my-key\n")
        self.assertIn("ring_given=true key_given=true", proc.stdout, proc.stderr)
        # An environment rebuild names the defaults in the environment, not the file.
        proc = self._minter_names_given(
            "PROJECT_ID=p\n", env={"KMS_KEYRING": "github-token-minter-keyring", "KMS_KEY": "github-token-minter-key"})
        self.assertIn("ring_given=true key_given=true", proc.stdout, proc.stderr)

    def test_both_interview_arms_check_the_key_owner(self):
        """A -y run takes the non-interactive arm, which must refuse another install's key too."""
        text = _INSTALL_SH.read_text()
        start = text.index('validate_non_interactive_minter_config "$github_app_id"')
        arm = text[start:text.index("# 9. Agent Permissions", start)]
        self.assertIn("confirm_minter_key_owner ", arm)
        self.assertEqual(text.count("confirm_minter_key_owner \"$kms_keyring\" \"$kms_key\""), 2)

    def test_a_key_already_named_as_shared_needs_no_question(self):
        proc = self._confirm_owner("cluster-a/kubeagents-system", env={"MINTER_SHARED_KEY": "ring/key"})
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_an_absent_or_undescribable_key_is_left_to_the_apply(self):
        proc = self._confirm_owner("", owner_rc=1)
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_validate_immutable_ref_accepts_valid_refs(self):
        for ref in VALID_IMMUTABLE_REFS:
            with self.subTest(ref=ref):
                cmd = f'validate_immutable_ref "{ref}"'
                proc = self._run_install_func(cmd)
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"install.sh: expected ref '{ref}' to be valid, stderr: {proc.stderr}",
                )

    def test_validate_immutable_ref_rejects_invalid_refs(self):
        for ref in INVALID_IMMUTABLE_REFS:
            with self.subTest(ref=ref):
                cmd = f'validate_immutable_ref "{ref}"'
                proc = self._run_install_func(cmd)
                self.assertNotEqual(
                    proc.returncode,
                    0,
                    f"install.sh: expected ref '{ref}' to be rejected",
                )

    def test_piped_stdin_executes_main(self):
        """Ensures piped curl | bash invocations execute main and do not exit early."""
        install_script_content = _INSTALL_SH.read_text()
        test_env = get_isolated_test_env(
            overrides={"KUBE_AGENTS_LOCK_FILE": str(self._empty_install_env.parent / "test.lock")},
        )
        proc = subprocess.run(
            ["bash", "-s", "--", "--help"],
            input=install_script_content,
            capture_output=True,
            text=True,
            env=test_env,
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, f"Piped execution failed: {proc.stderr}")
        self.assertIn(INSTALLER_HELP_BANNER, proc.stdout)

    def test_acquire_source_repo_resolves_script_directory(self):
        """Verifies acquire_source_repo finds local repo scripts via BASH_SOURCE."""
        cmd = 'out_dir=""; PARAM_ALLOW_UNVERIFIED_SOURCE=true acquire_source_repo out_dir ""; echo "DIR=$out_dir"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"DIR={_REPO_ROOT}", proc.stdout)

    @staticmethod
    def _git(*args, cwd):
        return subprocess.run(
            ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
        ).stdout.strip()

    def _existing_clone_fixture(self, checked_out_tag, full_clone=False):
        """Build the curl | bash situation: a clone of an earlier release under HOME.

        A bare "upstream" repository holds tags 0.2.0 and 0.3.0, each a
        revision that tracks install.sh (the marker refresh_existing_clone
        requires). HOME/kube-agents is cloned from it while only 0.2.0 exists,
        so a clone at 0.2.0 has never seen 0.3.0, the way a clone from an
        earlier install has never seen the next release; 0.3.0 is then pushed
        to the bare repository.

        By default the clone has the shape the fresh-clone arm of
        acquire_source_repo leaves: blobless, no checkout, one --depth=1 tag
        fetch, detached at the tag. `full_clone=True` is a developer's plain
        `git clone` instead, with complete history and the branch `main`.
        Either way the clone is left detached at `checked_out_tag`. Returns
        (home_dir, clone_dir, upstream_url, {tag: commit}).
        """
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp_dir.cleanup)
        base = pathlib.Path(temp_dir.name)
        work_dir = base / "work"
        bare_dir = base / "upstream.git"
        home_dir = base / "home"
        clone_dir = home_dir / "kube-agents"
        home_dir.mkdir()
        git = self._git

        work_dir.mkdir()
        git("init", "-b", "main", cwd=work_dir)
        git("config", "user.name", "Test", cwd=work_dir)
        git("config", "user.email", "test@example.com", cwd=work_dir)
        git("config", "commit.gpgsign", "false", cwd=work_dir)
        (work_dir / "install.sh").write_text("release 0.2.0\n")
        git("add", "install.sh", cwd=work_dir)
        git("commit", "-m", "release 0.2.0", cwd=work_dir)
        git("tag", "0.2.0", cwd=work_dir)
        git("clone", "--bare", "--quiet", str(work_dir), str(bare_dir), cwd=base)
        upstream_url = bare_dir.as_uri()
        if full_clone:
            git("clone", "--quiet", upstream_url, str(clone_dir), cwd=base)
        else:
            git("clone", "--quiet", "--filter=blob:none", "--no-checkout", upstream_url, str(clone_dir), cwd=base)

        (work_dir / "install.sh").write_text("release 0.3.0\n")
        (work_dir / "CHANGELOG.md").write_text("0.3.0\n")
        git("add", "install.sh", "CHANGELOG.md", cwd=work_dir)
        git("commit", "-m", "release 0.3.0", cwd=work_dir)
        git("tag", "0.3.0", cwd=work_dir)
        git("push", "--quiet", upstream_url, "main", "--tags", cwd=work_dir)
        commits = {tag: git("rev-parse", f"{tag}^{{commit}}", cwd=work_dir) for tag in ("0.2.0", "0.3.0")}

        if full_clone:
            if checked_out_tag == "0.3.0":
                git("fetch", "--quiet", upstream_url, "+refs/tags/0.3.0:refs/tags/0.3.0", cwd=clone_dir)
            git("checkout", "--quiet", "--detach", checked_out_tag, cwd=clone_dir)
        else:
            refspec = f"+refs/tags/{checked_out_tag}:refs/tags/{checked_out_tag}"
            git("fetch", "--quiet", "--depth=1", upstream_url, refspec, cwd=clone_dir)
            git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=clone_dir)
            self.assertEqual(git("rev-parse", "--is-shallow-repository", cwd=clone_dir), "true")
        return home_dir, clone_dir, upstream_url, commits

    def _acquire_from_outside(self, home_dir, upstream_url, requested_ref):
        """Run acquire_source_repo with install.sh copied outside any checkout.

        Neither the script's directory nor the working directory holds
        scripts/installer/, so acquire_source_repo takes the clone arm and
        looks under HOME. KUBE_AGENTS_REPO_URL is overridden after sourcing,
        because install.sh assigns it unconditionally.
        """
        outside_dir = home_dir.parent / "outside"
        outside_dir.mkdir(exist_ok=True)
        isolated_install_sh = outside_dir / "install.sh"
        isolated_install_sh.write_text(_INSTALL_SH.read_text())
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{isolated_install_sh}"
KUBE_AGENTS_REPO_URL="{upstream_url}"
out_dir=""; acquire_source_repo out_dir "{requested_ref}"; echo "RESOLVED=$out_dir"
"""
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env={
                "HOME": str(home_dir),
                "PATH": os.environ["PATH"],
                # A refused checkout ends in the ERR handler, which writes the report.
                **installer_report_env(),
            },
            cwd=str(outside_dir),
        )

    @staticmethod
    def _head_of(clone_dir):
        return subprocess.run(
            ["git", "-C", str(clone_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_acquire_source_repo_refuses_to_mutate_dirty_existing_repo(self):
        """A dirty clone already at the ref is left alone and verify_local_source_ref rejects it."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.sh").write_text("dirty changes\n")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.2.0")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Using existing repository", proc.stdout)
        self.assertIn("without modifying local changes", proc.stdout)
        self.assertIn("dirty checkout", proc.stdout)
        self.assertIn("--allow-unverified-source", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual((clone_dir / "install.sh").read_text(), "dirty changes\n")

    def test_acquire_source_repo_uses_clean_existing_repo_already_at_the_ref(self):
        """A clean clone already at the requested ref is used as-is, with no fetch."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.3.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn("Using existing repository", proc.stdout)
        self.assertIn("already at '0.3.0'", proc.stdout)
        self.assertNotIn("fetching", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        self.assertIn(f"RESOLVED={clone_dir}", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_acquire_source_repo_moves_clean_existing_repo_to_the_requested_ref(self):
        """A clean clone at an earlier release is fetched and detached at the requested tag."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn("Using existing repository", proc.stdout)
        self.assertIn("fetching '0.3.0'", proc.stdout)
        self.assertIn(f"Moved {clone_dir} from {commits['0.2.0']} to '0.3.0'", proc.stdout)
        self.assertIn(f"Verified install sources and image ref resolve to commit {commits['0.3.0']}", proc.stdout)
        self.assertIn(f"RESOLVED={clone_dir}", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual((clone_dir / "install.sh").read_text(), "release 0.3.0\n")
        self.assertEqual((clone_dir / "CHANGELOG.md").read_text(), "0.3.0\n")

    def test_acquire_source_repo_moves_clean_existing_repo_to_a_commit_sha(self):
        """A 40-hex ref goes through the object-name arm of fetch_source_ref and moves the clone.

        A complete clone, because a blobless one resolves an unknown commit by
        fetching it lazily through its promisor remote before fetch_source_ref
        is reached.
        """
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0", full_clone=True)

        proc = self._acquire_from_outside(home_dir, upstream_url, commits["0.3.0"])

        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn(f"fetching '{commits['0.3.0']}'", proc.stdout)
        self.assertIn(f"Moved {clone_dir} from {commits['0.2.0']} to '{commits['0.3.0']}'", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_acquire_source_repo_moves_a_full_clone_on_a_branch_without_making_it_shallow(self):
        """A developer's complete clone on a branch is moved to the detached tag with its history intact."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0", full_clone=True)
        self._git("checkout", "--quiet", "main", cwd=clone_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn(f"from branch 'main' ({commits['0.2.0']}) to '0.3.0' (detached HEAD)", proc.stdout)
        self.assertIn("untracked files such as install.env are kept", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])
        self.assertEqual(self._git("rev-parse", "main", cwd=clone_dir), commits["0.2.0"])
        self.assertEqual(self._git("rev-parse", "--is-shallow-repository", cwd=clone_dir), "false")
        self.assertEqual(self._git("rev-list", "--count", "HEAD", cwd=clone_dir), "2")

    def test_acquire_source_repo_checks_out_a_ref_the_clone_already_has_without_fetching(self):
        """A clone that already holds the tag is moved to it without reaching the network."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        self._git("fetch", "--quiet", "--depth=1", upstream_url, "+refs/tags/0.3.0:refs/tags/0.3.0", cwd=clone_dir)
        unreachable_url = (home_dir.parent / "no-such-upstream.git").as_uri()

        proc = self._acquire_from_outside(home_dir, unreachable_url, "0.3.0")

        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn(f"already has '0.3.0' ({commits['0.3.0']}); checking it out", proc.stdout)
        self.assertNotIn("fetching", proc.stdout)
        self.assertIn(f"Moved {clone_dir} from {commits['0.2.0']} to '0.3.0'", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.3.0"])

    def test_acquire_source_repo_leaves_a_plain_directory_inside_a_git_managed_home_alone(self):
        """A non-Git HOME/kube-agents inside a HOME that is itself a repository is not the clone."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        shutil.rmtree(clone_dir)
        clone_dir.mkdir()
        (clone_dir / "README.md").write_text("unpacked release archive\n")
        self._git("init", "-q", "-b", "main", cwd=home_dir)
        self._git("config", "user.name", "Test", cwd=home_dir)
        self._git("config", "user.email", "test@example.com", cwd=home_dir)
        self._git("config", "commit.gpgsign", "false", cwd=home_dir)
        (home_dir / ".bashrc").write_text("export EDITOR=vi\n")
        self._git("add", ".bashrc", cwd=home_dir)
        self._git("commit", "-q", "-m", "dotfiles", cwd=home_dir)
        home_head = self._head_of(home_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"Using existing repository at {clone_dir} as-is: it is not the root of a Git worktree", proc.stdout)
        self.assertNotIn("fetching", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        self.assertEqual(self._head_of(home_dir), home_head)
        self.assertEqual((home_dir / ".bashrc").read_text(), "export EDITOR=vi\n")
        self.assertEqual((clone_dir / "README.md").read_text(), "unpacked release archive\n")
        self.assertEqual(self._git("status", "--porcelain", "--untracked-files=no", cwd=home_dir), "")

    def test_acquire_source_repo_leaves_an_unrelated_repository_alone(self):
        """A clean repository that only shares the directory name is not fetched into or moved."""
        home_dir, clone_dir, upstream_url, _ = self._existing_clone_fixture("0.2.0")
        shutil.rmtree(clone_dir)
        clone_dir.mkdir()
        self._git("init", "-q", "-b", "main", cwd=clone_dir)
        self._git("config", "user.name", "Test", cwd=clone_dir)
        self._git("config", "user.email", "test@example.com", cwd=clone_dir)
        self._git("config", "commit.gpgsign", "false", cwd=clone_dir)
        (clone_dir / "notes.txt").write_text("my project\n")
        self._git("add", "notes.txt", cwd=clone_dir)
        self._git("commit", "-q", "-m", "notes", cwd=clone_dir)
        own_head = self._head_of(clone_dir)

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("its HEAD is not a kube-agents revision (no install.sh), so it was not moved", proc.stdout)
        self.assertNotIn("fetching", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), own_head)
        self.assertEqual((clone_dir / "notes.txt").read_text(), "my project\n")
        self.assertIn("'0.3.0' is not present in the current checkout", proc.stdout)

    def test_acquire_source_repo_falls_through_when_an_untracked_file_blocks_the_checkout(self):
        """An untracked file the new tree tracks makes the checkout fail; the clone and the file stay."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "CHANGELOG.md").write_text("my own notes\n")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("fetching '0.3.0'", proc.stdout)
        self.assertIn(f"Could not check out '0.3.0' in {clone_dir}; the checkout stays at {commits['0.2.0']}", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        self.assertIn("Source/image version mismatch", proc.stdout)
        self.assertIn("--allow-unverified-source", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual((clone_dir / "CHANGELOG.md").read_text(), "my own notes\n")

    def test_acquire_source_repo_leaves_a_dirty_existing_repo_at_an_older_ref_alone(self):
        """A dirty clone at an earlier release is neither fetched nor moved, and the run stops."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")
        (clone_dir / "install.sh").write_text("dirty changes\n")

        proc = self._acquire_from_outside(home_dir, upstream_url, "0.3.0")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("the checkout is dirty, so '0.3.0' was not fetched", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        # verify_local_source_ref checks for the ref before it checks for a clean
        # tree, so the refusal names the missing ref; the opt-out hint is the same.
        self.assertIn("'0.3.0' is not present in the current checkout", proc.stdout)
        self.assertIn("--allow-unverified-source", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])
        self.assertEqual((clone_dir / "install.sh").read_text(), "dirty changes\n")

    def test_acquire_source_repo_falls_through_when_the_ref_cannot_be_fetched(self):
        """A ref the upstream lacks leaves the clone where it was and the existing error names it."""
        home_dir, clone_dir, upstream_url, commits = self._existing_clone_fixture("0.2.0")

        proc = self._acquire_from_outside(home_dir, upstream_url, "9.9.9")

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("fetching '9.9.9'", proc.stdout)
        self.assertIn(f"Could not fetch '9.9.9' into {clone_dir}; the checkout stays at {commits['0.2.0']}", proc.stdout)
        self.assertIn("'9.9.9' is not present in the current checkout", proc.stdout)
        self.assertIn("--allow-unverified-source", proc.stdout)
        self.assertNotIn("Moved", proc.stdout)
        self.assertEqual(self._head_of(clone_dir), commits["0.2.0"])

    def test_verify_local_source_ref_dry_run_warning_does_not_claim_cluster_mutation(self):
        """Under --dry-run, an unverified mismatched checkout warns about dry-run continuing without claiming cluster mutation."""
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_dir = pathlib.Path(temp_dir) / "repo"
            repo_dir.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
            (repo_dir / "file.txt").write_text("initial\n")
            subprocess.run(["git", "add", "file.txt"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True)
            head_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True).stdout.strip()
            (repo_dir / "file.txt").write_text("second\n")
            subprocess.run(["git", "commit", "-am", "second"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "tag", "0.2.0"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "checkout", head_commit], cwd=str(repo_dir), check=True, capture_output=True)

            cmd = f'PARAM_DRY_RUN=true verify_local_source_ref "{repo_dir}" "0.2.0"'
            proc = self._run_install_func(cmd)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Continuing dry run with unverified install sources", proc.stdout)
            self.assertIn("preview is continuing", proc.stdout)
            self.assertNotIn("the cluster will get", proc.stdout)

            cmd_dry_allow = f'PARAM_DRY_RUN=true PARAM_ALLOW_UNVERIFIED_SOURCE=true verify_local_source_ref "{repo_dir}" "0.2.0"'
            proc_dry_allow = self._run_install_func(cmd_dry_allow)
            self.assertEqual(proc_dry_allow.returncode, 0, proc_dry_allow.stderr)
            self.assertIn("Continuing dry run with unverified install sources", proc_dry_allow.stdout)
            self.assertIn("--allow-unverified-source active", proc_dry_allow.stdout)

            cmd_real = f'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=true verify_local_source_ref "{repo_dir}" "0.2.0"'
            proc_real = self._run_install_func(cmd_real)
            self.assertEqual(proc_real.returncode, 0, proc_real.stderr)
            self.assertIn("Continuing with unverified install sources", proc_real.stdout)
            self.assertIn("the cluster will get this checkout's configuration", proc_real.stdout)

    def test_parse_args_google_chat_mode(self):
        """Verifies parse_args captures --google-chat-mode."""
        cmd = f'parse_args --google-chat-mode={MOCK_GOOGLE_CHAT_MODE}; echo "MODE=$PARAM_GOOGLE_CHAT_MODE"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"MODE={MOCK_GOOGLE_CHAT_MODE}", proc.stdout)

    def test_parse_args_generate_only(self):
        """Verifies parse_args captures --generate-only."""
        cmd = 'parse_args --generate-only; echo "GEN=$PARAM_GENERATE_ONLY"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("GEN=true", proc.stdout)

    def test_main_generate_only_and_dry_run_cannot_be_combined(self):
        """Verifies that combining --dry-run and --generate-only fails."""
        cmd = 'main --dry-run --generate-only || rc=$?; echo "RC=$rc"'
        proc = self._run_install_func(cmd)
        self.assertIn("RC=2", proc.stdout)
        self.assertIn("--dry-run and --generate-only are different modes and cannot be combined", proc.stdout)

    # ── require_min_go_version: the toolchain that builds the Minty CLI ──────

    def _run_with_go(
        self,
        go_stdout,
        func_call='rc=0; require_min_go_version || rc=$?; echo "rc=$rc"',
    ):
        """Run `func_call` with a stub `go` that prints `go_stdout` for any call.

        A stub rather than the host's Go: the check's whole job is to judge a
        version, so a suite that asked the developer's toolchain would pass or
        fail by whose machine it ran on.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bin_dir = pathlib.Path(tmp.name) / "bin"
        bin_dir.mkdir()
        go = bin_dir / "go"
        go.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{go_stdout}'\nexit 0\n")
        go.chmod(0o755)
        return self._run_install_func(func_call, bin_dir=str(bin_dir))

    def test_a_go_too_old_for_the_minty_cli_is_refused(self):
        """Debian 12's golang-go, which auto_install_tool happily installs.

        `command -v go` answers for it, so the installer used to call it a
        success and spend six `retry` attempts on a build that cannot satisfy
        the CLI's go.mod.
        """
        for version in ("go1.18.1", "go1.19.8", "go1.20.14"):
            with self.subTest(version=version):
                proc = self._run_with_go(f"go version {version} linux/amd64")
                self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
                self.assertIn("too old", proc.stdout)

    def test_a_go_that_can_fetch_the_toolchain_is_accepted(self):
        """1.21 is the floor because 1.21 is where toolchain downloads arrived.

        Pinning the CLI's own 1.24 here would refuse 1.22 and 1.23 hosts that
        fetch 1.24 themselves and build perfectly well.
        """
        for version in ("go1.21.0", "go1.22.11", "go1.26.0"):
            with self.subTest(version=version):
                proc = self._run_with_go(f"go version {version} linux/amd64")
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
                self.assertNotIn("too old", proc.stdout)

    def test_an_unreadable_go_version_warns_instead_of_refusing(self):
        # The same call the other two checks in min_versions.sh make: a regex
        # that missed must not be the reason an import is refused, because the
        # build reports an unusable toolchain anyway.
        proc = self._run_with_go("go: unknown command")
        self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
        self.assertIn("Could not determine the Go version", proc.stdout)

    def test_the_go_version_is_read_out_of_the_release_string(self):
        proc = self._run_with_go(
            "go version go1.26.0 linux/amd64", func_call="go_core_version"
        )
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "1.26.0", proc.stderr)

    def test_every_version_floor_resolves_when_installed_by_curl_pipe_bash(self):
        """install.sh alone, with no repository beside it — the documented one-liner.

        min_versions.sh cannot be sourced there, so the else arm hand-stubs the
        floors. The call sites are unguarded, which makes a floor the arm
        forgets not a skipped check but `command not found`; the caller's
        `|| return 1` then reports it as the operation failing, on a host where
        nothing was wrong. require_min_go_version shipped in exactly that state.

        The expected set is read out of install.sh rather than listed here, so
        a floor added later cannot satisfy this test by being absent from both
        the else arm and the assertion.
        """
        names = sorted(set(re.findall(r"\brequire_min_\w+", _INSTALL_SH.read_text())))
        self.assertGreaterEqual(len(names), 3, f"expected the known floors, found {names}")

        with tempfile.TemporaryDirectory() as tmp:
            outside = pathlib.Path(tmp) / "outside"
            outside.mkdir()
            # The copy is the point: no scripts/installer/ next to it, exactly
            # as when the script arrives over the wire.
            (outside / "install.sh").write_text(_INSTALL_SH.read_text())
            probe = "; ".join(f'echo "{n}=$(type -t {n})"' for n in names)
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source ./install.sh >/dev/null 2>&1; {probe}'],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
                env=get_isolated_test_env(),
                cwd=str(outside),
            )

        for name in names:
            self.assertIn(
                f"{name}=function",
                proc.stdout,
                f"{name} is undefined when install.sh runs outside a checkout; "
                f"add a stub to the else arm beside the source of min_versions.sh.\n"
                f"{proc.stdout}\n{proc.stderr}",
            )

    def test_the_go_floor_is_enforced_after_the_workspace_step_on_the_curl_pipe_bash_path(self):
        """Resolving to *something* is not the same as checking anything.

        The test above pins that no `require_min_*` is left undefined when
        install.sh arrives over the wire. That is the crash guard, and it was
        satisfied by a stub that returns 0 for every Go ever released -- so
        the floor that exists to catch the 1.19 `auto_install_tool` leaves on
        Debian 12 passed a 1.19 host, on the one path where auto_install_tool
        is the likely way Go got there at all.

        The stub is only meant to hold until the clone lands. This asserts the
        second half: that the workspace step replaces it, and the check the
        Minty CLI import makes at step 12 is the real one.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        outside = pathlib.Path(tmp.name) / "outside"
        outside.mkdir()
        # No scripts/installer/ beside it: the `curl … | bash` shape.
        (outside / "install.sh").write_text(_INSTALL_SH.read_text())

        bin_dir = pathlib.Path(tmp.name) / "bin"
        bin_dir.mkdir()
        go = bin_dir / "go"
        # Debian 12's golang-go, the exact toolchain the floor was written for.
        go.write_text("#!/usr/bin/env bash\nprintf '%s\\n' 'go version go1.19.8 linux/amd64'\nexit 0\n")
        go.chmod(0o755)

        script = (
            "KUBE_AGENTS_SOURCE_ONLY=true source ./install.sh >/dev/null 2>&1\n"
            'before=0; require_min_go_version >/dev/null 2>&1 || before=$?; echo "before=$before"\n'
            # The step-2 call, with this checkout standing in for the clone.
            f'source_provisioning_helpers "{_REPO_ROOT}" >/dev/null\n'
            'after=0; require_min_go_version || after=$?; echo "after=$after"\n'
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            env=get_isolated_test_env(
                overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)},
                bin_dir=str(bin_dir),
            ),
            cwd=str(outside),
        )

        details = f"\n{proc.stdout}\n{proc.stderr}"
        # Not an assertion about desired behaviour -- it records that the stub
        # is what answers before the clone, which is why the second half has
        # to be pinned at all.
        self.assertIn("before=0", proc.stdout, details)
        self.assertIn(
            "after=1",
            proc.stdout,
            "the Go floor is still the no-op stub after the workspace step; "
            "source_provisioning_helpers must source the clone's min_versions.sh"
            + details,
        )
        self.assertIn("too old to build the Minty CLI", proc.stdout, details)

    def test_gcloud_and_terraform_floors_are_enforced_after_workspace_step_on_curl_pipe_bash_path(self):
        """The standalone `curl | bash` path must enforce gcloud and terraform floors once the clone arrives.

        Outside a checkout there is no min_versions.sh beside install.sh at startup, so
        step 1 used to call no-op stubs and step 2 sourced min_versions.sh without ever
        re-running require_min_gcloud_version or require_min_terraform_version. Both
        floors must run immediately after source_provisioning_helpers (before step 3
        gcloud auth), while a normal checkout run must still check each tool only once.
        """
        def run_case(gcloud_ver, tf_ver, from_checkout=False):
            with tempfile.TemporaryDirectory(prefix="min-versions-floor-") as tmp:
                tmp_path = pathlib.Path(tmp)
                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                for tool in _MIN_VERSIONS_STUB_TOOLS:
                    stub = bin_dir / tool
                    stub.write_text("#!/usr/bin/env bash\nexit 0\n")
                    stub.chmod(0o755)
                gcloud_stub = bin_dir / "gcloud"
                gcloud_stub.write_text(
                    "#!/usr/bin/env bash\n"
                    'if [ "${1:-}" = "version" ]; then\n'
                    f"  printf '%s\\n' 'Google Cloud SDK {gcloud_ver}'\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 1\n"
                )
                gcloud_stub.chmod(0o755)
                tf_stub = bin_dir / "terraform"
                tf_stub.write_text(
                    "#!/usr/bin/env bash\n"
                    'if [ "${1:-}" = "version" ]; then\n'
                    f"  printf '%s\\n' 'Terraform v{tf_ver}'\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n"
                )
                tf_stub.chmod(0o755)

                if from_checkout:
                    run_cwd = _REPO_ROOT
                    source_path = str(_INSTALL_SH)
                else:
                    outside = tmp_path / "outside"
                    outside.mkdir()
                    (outside / "install.sh").write_text(_INSTALL_SH.read_text())
                    run_cwd = outside
                    source_path = "./install.sh"

                driver = (
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{source_path}"\n'
                    f'resolve_effective_image_tag() {{ printf -v "$1" "%s" "{MOCK_SAMPLE_COMMIT_SHA}"; }}\n'
                    f'acquire_source_repo() {{ printf -v "$1" "%s" "{_REPO_ROOT}"; }}\n'
                    "main --dry-run -y --gcp-project-id=test-proj --gke-cluster-name=test-cluster --gcp-region=us-central1\n"
                )
                env = get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)},
                    bin_dir=str(bin_dir),
                )
                return _run_installer_bash(driver, env, cwd=run_cwd)

        old_gcloud = run_case("500.0.0", "1.9.0", from_checkout=False)
        self.assertEqual(old_gcloud.returncode, 1, old_gcloud.stdout + old_gcloud.stderr)
        self.assertIn("Google Cloud SDK 500.0.0 is too old", old_gcloud.stdout)
        self.assertNotIn("3. Verifying Google Cloud Authentication", old_gcloud.stdout)

        old_tf = run_case("999.0.0", "1.4.9", from_checkout=False)
        self.assertEqual(old_tf.returncode, 1, old_tf.stdout + old_tf.stderr)
        self.assertIn("Terraform 1.4.9 is too old", old_tf.stdout)
        self.assertNotIn("3. Verifying Google Cloud Authentication", old_tf.stdout)

        good_piped = run_case("999.0.0", "1.9.0", from_checkout=False)
        piped_details = good_piped.stdout + good_piped.stderr
        gcloud_ok = "Google Cloud SDK 999.0.0 meets the minimum"
        tf_ok = "Terraform 1.9.0 meets the minimum"
        self.assertEqual(good_piped.stdout.count(gcloud_ok), 1, piped_details)
        self.assertEqual(good_piped.stdout.count(tf_ok), 1, piped_details)
        step2_piped = good_piped.stdout.index("2. Setting up Workspace Repository")
        step3_piped = good_piped.stdout.index("3. Verifying Google Cloud Authentication")
        self.assertLess(step2_piped, good_piped.stdout.index(gcloud_ok), piped_details)
        self.assertLess(good_piped.stdout.index(gcloud_ok), step3_piped, piped_details)
        self.assertLess(step2_piped, good_piped.stdout.index(tf_ok), piped_details)
        self.assertLess(good_piped.stdout.index(tf_ok), step3_piped, piped_details)

        good_checkout = run_case("999.0.0", "1.9.0", from_checkout=True)
        checkout_details = good_checkout.stdout + good_checkout.stderr
        self.assertEqual(good_checkout.stdout.count(gcloud_ok), 1, checkout_details)
        self.assertEqual(good_checkout.stdout.count(tf_ok), 1, checkout_details)
        step2_checkout = good_checkout.stdout.index("2. Setting up Workspace Repository")
        self.assertLess(good_checkout.stdout.index(gcloud_ok), step2_checkout, checkout_details)
        self.assertLess(good_checkout.stdout.index(tf_ok), step2_checkout, checkout_details)
        self.assertIn("3. Verifying Google Cloud Authentication", good_checkout.stdout)

    def test_a_missing_go_neither_refuses_a_dry_run_nor_installs_during_generate_only(self):
        """Step 8 must not reach auto_install_tool for Go.

        The interview runs inside step 8, which main crosses before both the
        --dry-run exit and the --generate-only exit. Neither mode imports a
        key, so neither has any business refusing over a toolchain or putting
        a package on the operator's machine -- yet auto_install_tool does
        exactly one of those in each.

        Two halves, because the defect had two: that the call is harmful where
        it stood, and that it is no longer there.
        """
        # Harmful: the refusal is real, and it ends the whole run.
        proc = self._run_install_func('PARAM_DRY_RUN=true auto_install_tool "go"')
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Dry-run validation will not install missing tools", proc.stdout)

        # Gone: the surviving call sits where the toolchain is about to be
        # used, which main reaches only past both exits.
        body = _INSTALL_SH.read_text().splitlines()
        start = next(i for i, line in enumerate(body) if line.startswith("import_github_pem() {"))
        end = next(i for i in range(start + 1, len(body)) if body[i] == "}")
        sites = [i for i, line in enumerate(body) if 'auto_install_tool "go"' in line]
        self.assertTrue(sites, "import_github_pem must still be able to install Go")
        for i in sites:
            self.assertTrue(
                start < i < end,
                f"install.sh:{i + 1} installs Go outside import_github_pem "
                f"(lines {start + 1}-{end + 1}); step 8 runs before --dry-run "
                f"and --generate-only exit, so a call there refuses the first "
                f"mode and mutates the host in the second.",
            )

    def test_parse_args_cluster_mode(self):
        """Verifies parse_args captures --gke-cluster-mode."""
        cmd = 'parse_args --gke-cluster-mode=autopilot; echo "MODE=$PARAM_CLUSTER_MODE"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MODE=autopilot", proc.stdout)

    def test_cluster_mode_defaults_to_unset(self):
        """An unpassed --gke-cluster-mode leaves the interview free to ask."""
        proc = self._run_install_func('echo "MODE=[$PARAM_CLUSTER_MODE]"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MODE=[]", proc.stdout)

    def test_require_creatable_cluster_mode_accepts_both_shapes(self):
        for mode in ("autopilot", "standard"):
            with self.subTest(mode=mode):
                proc = self._run_install_func(
                    f'{_SOURCE_INSTALLER_COMMON}require_creatable_cluster_mode "{mode}" us-central1'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_require_creatable_cluster_mode_rejects_an_unknown_shape(self):
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}require_creatable_cluster_mode autopiloot us-central1'
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        # install.sh's print_error writes to stdout.
        self.assertIn("autopiloot", proc.stdout)

    def test_require_creatable_cluster_mode_rejects_a_zone_for_autopilot(self):
        """Autopilot clusters are regional; the module rejects a zone at plan
        time, which is after the whole interview has been paid for."""
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}require_creatable_cluster_mode autopilot us-central1-a'
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("us-central1-a", proc.stdout)
        # Standard clusters are zonal-capable, so the same location is fine.
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}require_creatable_cluster_mode standard us-central1-a'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_resolve_creatable_cluster_mode_defaults_to_autopilot(self):
        """The line that decides what a bare ./install.sh builds.

        install.sh exports CLUSTER_MODE before the tfvars generator
        reads it, so installer_common.sh's own `:-$DEFAULT_CLUSTER_MODE` never
        decides anything for this front door. This is the assertion that goes
        red if the installer default is put back to standard.
        """
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}resolve_creatable_cluster_mode "" us-central1'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "autopilot")

    def test_resolve_creatable_cluster_mode_honours_an_explicit_request(self):
        for mode in ("standard", "autopilot"):
            with self.subTest(mode=mode):
                proc = self._run_install_func(
                    f'{_SOURCE_INSTALLER_COMMON}resolve_creatable_cluster_mode {mode} us-central1'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), mode)

    def test_resolve_creatable_cluster_mode_steps_aside_for_a_zone(self):
        """A defaulted Autopilot demotes rather than writing a config Terraform
        rejects. Reachable non-interactively via --gke-cluster-name, where nothing
        else checks the mode/location pair."""
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}resolve_creatable_cluster_mode "" us-central1-a'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "standard")

    def test_resolve_creatable_cluster_mode_does_not_rescue_an_explicit_autopilot(self):
        """An impossible request stays impossible: the demotion is for a shape
        nobody chose, not a way to silently build something else."""
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}resolve_creatable_cluster_mode autopilot us-central1-a'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "autopilot")

    def test_main_resolves_the_creatable_shape_through_the_resolver(self):
        """Pins the call site, not just the function.

        resolve_creatable_cluster_mode is covered directly above, but nothing
        made main() consult it: reverting the deciding line to the inline
        `cluster_mode="${cluster_mode:-standard}"` it replaced left every
        installer test green, so the headline behaviour of this change was
        unpinned. main() is the whole interview and is not drivable from a
        unit test, so this asserts on the source directly.
        """
        source = _INSTALL_SH.read_text()
        self.assertIn(
            'cluster_mode="$(resolve_creatable_cluster_mode "$cluster_mode" "$region")"',
            source,
            "install.sh's interview must resolve the creatable shape through "
            "resolve_creatable_cluster_mode: an inline default is untested and "
            "skips the zonal demotion entirely.",
        )
        self.assertNotRegex(
            source,
            r'cluster_mode="\$\{cluster_mode:-\w+\}"',
            "an inline `:-` default for cluster_mode is the exact shape this "
            "test exists to keep out.",
        )

    def test_cluster_shape_menu_is_ordered_by_the_resolver(self):
        """prompt_menu's enter default is option 1, so a hardcoded
        Autopilot-first order turns pressing enter into an *explicit*
        autopilot request -- which the resolver is then right to refuse to
        demote, aborting a zonal interactive install that used to build
        Standard. Deriving the order keeps the label, the enter key and the
        resolver in agreement at both kinds of location.
        """
        source = _INSTALL_SH.read_text()
        self.assertIn(
            'menu_default="$(resolve_creatable_cluster_mode "" "$region")"',
            source,
            "the cluster-shape menu must take its order from the resolver.",
        )
        # Whichever branch runs, the option carrying "(Default)" is option 1
        # and is the shape its own case arm assigns.
        self.assertRegex(
            source,
            r'"\$\{autopilot_option\} \(Default\)"[\s\S]{0,400}?1\) cluster_mode="autopilot"',
        )
        self.assertRegex(
            source,
            r'"\$\{standard_option\} \(Default\)"[\s\S]{0,400}?1\) cluster_mode="standard"',
        )

    def test_location_is_region_distinguishes_regions_from_zones(self):
        for location, expected in (
            ("us-central1", 0),
            ("europe-west4", 0),
            ("us-central1-a", 1),
            ("europe-west4-b", 1),
        ):
            with self.subTest(location=location):
                proc = self._run_install_func(
                    f'{_SOURCE_INSTALLER_COMMON}location_is_region {location}'
                )
                self.assertEqual(proc.returncode, expected, proc.stdout)

    def test_the_probed_cluster_shape_is_never_written_back(self):
        """There is no persist_effective_cluster_mode, and there must not be.

        It existed so that a later run would not rebuild a deleted cluster in
        the wrong shape, by recording the probe's answer over the interview's.
        That is unnecessary -- write_tfvars_from_state re-probes every run and
        every branch with a live cluster takes the mode from the probe, so a
        stale configured value can never reach a running cluster's tfvars --
        and it was the one place the installer wrote its own findings back into
        the file it reads as configuration. A file that is an input and an
        output at once is the property this refactor removes, so a
        reintroduction is a regression even though it would look like a fix.
        """
        source = _INSTALL_SH.read_text()
        # The name still appears, in the comment explaining why it is gone.
        # What must not come back is a definition or a call.
        # re.MULTILINE, or `^` anchors at offset 0 only and neither guard can
        # ever fail however the function comes back.
        self.assertNotRegex(
            source,
            re.compile(r"^\s*persist_effective_cluster_mode\s*\(\)", re.MULTILINE),
            "persist_effective_cluster_mode must not be redefined",
        )
        self.assertNotRegex(
            source,
            re.compile(r"^\s*persist_effective_cluster_mode\s+", re.MULTILINE),
            "persist_effective_cluster_mode must not be called",
        )
        self.assertNotIn(
            "save_var CLUSTER_MODE",
            source,
            "the probed shape must not be written back into the install "
            "configuration; the probe is authoritative on every run",
        )

    def test_the_installer_neither_writes_nor_reads_the_state_file(self):
        """k8s-operator/scripts/vars.sh is retired and never written, read, or inspected by install.sh."""
        source = _INSTALL_SH.read_text()
        self.assertNotIn(
            "write_state_var",
            source,
            "install.sh must not write vars.sh; install.env is the input and "
            "terraform.tfvars the only derived artifact",
        )
        self.assertNotIn(
            "load_legacy_vars_file",
            source,
            "install.sh must not source the legacy state file; install.env "
            "is the only configuration input",
        )
        self.assertNotIn(
            "k8s-operator/scripts/vars.sh",
            source,
            "install.sh must not reference k8s-operator/scripts/vars.sh",
        )
        # The runtime half does not reproduce a removed failure — there is no
        # longer any code for it to fail against — so it is a guard against the
        # lookup coming back: a checkout carrying the retired file, with the
        # bootstrap pointed at the install.env beside it and the run standing in
        # it, so a reintroduced read relative to either the target or the
        # working directory would put CLUSTER_NAME in the environment.
        #
        # install.sh is copied into that checkout and sourced from the copy,
        # rather than sourced from this repository. The source-time bootstrap
        # resolves install.env against `dirname "${BASH_SOURCE[0]}"` first and
        # $HOME/kube-agents last, so sourcing the tracked path with no explicit
        # pointer reads whichever install.env the developer keeps here — the run
        # would answer differently on different machines, and a real CLUSTER_NAME
        # would satisfy the assertion below for entirely the wrong reason. HOME
        # moves with it, for the last arm of the same resolution. The pointer
        # stays unset on purpose: with KUBE_AGENTS_INSTALL_ENV set, every shape
        # of this lookup the installer has ever had returned early.
        #
        # The read this PR removed was `${_state_repo_dir}/k8s-operator/scripts/
        # vars.sh`. The copy has no scripts/installer/installer_common.sh beside
        # it, so _resolve_repo_dir_for_state falls through to $HOME/kube-agents;
        # the retired file is staged there as well, and the run asserts that is
        # where the resolver points (_state_repo_dir itself is unset once the
        # source-time bootstrap is done), so the historical shape is exercised
        # rather than only reads relative to the script or the working directory.
        with tempfile.TemporaryDirectory() as tmpdir:
            checkout = pathlib.Path(tmpdir) / "checkout"
            home = pathlib.Path(tmpdir) / "home"
            checkout.mkdir()
            home.mkdir()
            for root in (checkout, home / "kube-agents"):
                retired = root / "k8s-operator" / "scripts" / "vars.sh"
                retired.parent.mkdir(parents=True)
                retired.write_text('export CLUSTER_NAME="from-retired-vars"\n')
            script_copy = checkout / "install.sh"
            shutil.copy(_INSTALL_SH, script_copy)
            missing_env = checkout / "install.env"
            env = get_isolated_test_env(overrides={"HOME": str(home)})
            for var in ("KUBE_AGENTS_INSTALL_ENV", "CLUSTER_NAME", "PROJECT_ID", "REGION"):
                env.pop(var, None)
            proc = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{script_copy}"\n'
                f'INSTALL_ENV_EXPLICIT="false"; bootstrap_install_env "{missing_env}"\n'
                'echo "STATE_REPO_DIR=$(_resolve_repo_dir_for_state)"\n'
                'echo "CLUSTER=${CLUSTER_NAME:-<unset>}"\n',
                env,
                cwd=checkout,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"STATE_REPO_DIR={home / 'kube-agents'}\n", proc.stdout)
            self.assertIn("CLUSTER=<unset>", proc.stdout)
            # The isolation itself, not just its consequence: the bootstrap
            # announces every file it reads, and this run has none to read.
            self.assertNotIn("Loaded install configuration from", proc.stderr)

    def test_parse_args_enable_google_chat(self):
        """Verifies parse_args captures --enable-google-chat."""
        cmd = 'parse_args --enable-google-chat; echo "CHAT=$PARAM_ENABLE_GOOGLE_CHAT"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("CHAT=true", proc.stdout)

    def test_parse_args_plugin_flags(self):
        """Verifies parse_args captures plugin enablement flags."""
        cmd = (
            'parse_args --enable-pubsub-platform --enable-stockout-investigator; '
            'echo "PUBSUB=$PARAM_ENABLE_PUBSUB_PLATFORM STOCKOUT=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PUBSUB=true STOCKOUT=true", proc.stdout)

    def test_parse_args_vertex_manage_serving_project_flag_is_read(self):
        """--vertex-manage-serving-project=false reaches its PARAM_ unchanged;
        normalisation to true/false happens where it is consumed."""
        cmd = (
            "parse_args --vertex-manage-serving-project=false; "
            'echo "MANAGE=$PARAM_VERTEX_MANAGE_SERVING_PROJECT"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MANAGE=false", proc.stdout)

    def test_parse_args_model_max_tokens_is_read(self):
        cmd = 'parse_args --model-max-tokens=4096; echo "MAX=$PARAM_MODEL_MAX_TOKENS"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MAX=4096", proc.stdout)

    def test_parse_args_litellm_redaction_flags_are_read(self):
        cmd = (
            "parse_args --litellm-redaction --litellm-redaction-ip-action=mask "
            "--litellm-redaction-ip-allow-cidrs=127.0.0.0/8,fd00::/8; "
            'echo "ON=$PARAM_LITELLM_REDACTION_ENABLED ACTION=$PARAM_LITELLM_REDACTION_IP_ACTION '
            'CIDRS=$PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ON=true ACTION=mask CIDRS=127.0.0.0/8,fd00::/8", proc.stdout)

    def test_parse_args_scoped_sa_pool_flags_are_read(self):
        cmd = (
            "parse_args --scoped-sa-pool-enabled --scoped-sa-pool-max-accounts=50; "
            'echo "ON=$PARAM_SCOPED_SA_POOL_ENABLED MAX=$PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ON=true MAX=50", proc.stdout)

    def test_model_max_tokens_defaults_to_unset(self):
        cmd = 'echo "MAX=[$PARAM_MODEL_MAX_TOKENS]"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MAX=[]", proc.stdout)

    def test_validate_model_max_tokens_accepts_whole_numbers_and_empty(self):
        for value in ("4096", "0", ""):
            with self.subTest(value=value):
                proc = self._run_install_func(
                    _SOURCE_INSTALLER_COMMON
                    + f"parse_args --model-max-tokens={value}; validate_model_max_tokens"
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_validate_model_max_tokens_rejects_anything_else(self):
        # The same helper the tfvars generator applies, so the interview and
        # upgrade.sh cannot disagree on what a valid value is.
        for value in ("4k", "-1", "4096.5", "+1"):
            with self.subTest(value=value):
                proc = self._run_install_func(
                    _SOURCE_INSTALLER_COMMON
                    + f"parse_args --model-max-tokens={value}; validate_model_max_tokens"
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(
                    "--model-max-tokens must be a whole number of tokens",
                    proc.stderr + proc.stdout,
                )
        # install.env's recorded value is checked too, not only the flag.
        proc = self._run_install_func(
            _SOURCE_INSTALLER_COMMON + 'MODEL_MAX_TOKENS="4k"; validate_model_max_tokens'
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_parse_args_vertex_location_overrides_the_default(self):
        """An explicit --vertex-location still wins over DEFAULT_VERTEX_LOCATION."""
        cmd = (
            "parse_args --vertex-location=us-east4; "
            'echo "LOC=$PARAM_VERTEX_LOCATION"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LOC=us-east4", proc.stdout)

    def test_parse_args_github_minter_flags(self):
        cmd = (
            'parse_args --github-app-id=123456 --github-pem-path=/tmp/app.pem '
            '--kms-keyring=custom-keyring --kms-key=custom-key; '
            'echo "APP_ID=$PARAM_GITHUB_APP_ID PEM=$PARAM_GITHUB_PEM_PATH '
            'KEYRING=$PARAM_KMS_KEYRING KEY=$PARAM_KMS_KEY"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "APP_ID=123456 PEM=/tmp/app.pem KEYRING=custom-keyring KEY=custom-key",
            proc.stdout,
        )

    def test_missing_github_pem_path_is_deferred_not_rejected_early(self):
        """A .pem deleted after a successful import must not abort the early preflight.

        The installer's own docs tell the operator to delete the file once it is
        in Cloud KMS, and install.env may still name it. Rejecting that path up
        front makes every later run unusable, so the decision belongs with the
        KMS lookup that can see the imported key.

        The run is expected to fail -- --dry-run makes the prerequisites step
        refuse to install the gcloud a sterile PATH cannot provide -- but it
        must fail *there*, past the PEM preflight, rather than on the missing
        file. stdin is closed so a regression that reintroduces a prompt fails
        the test instead of hanging it.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            bin_dir = create_minimal_tools_bin(tmp_dir)
            test_env = get_isolated_test_env(
                overrides={
                    "KUBE_AGENTS_LOCK_FILE": str(self._empty_install_env.parent / "test.lock"),
                    "PATH": str(bin_dir),
                },
            )
            proc = subprocess.run(
                [
                    "bash",
                    str(_INSTALL_SH),
                    "--image-tag=0.1.0",
                    "--dry-run",
                    "--github-pem-path=/tmp/nonexistent-pem-file-12345.pem",
                ],
                capture_output=True,
                text=True,
                env=test_env,
                cwd=str(_REPO_ROOT),
                stdin=subprocess.DEVNULL,
                timeout=120,
            )
            combined = proc.stdout + proc.stderr
            self.assertNotIn(
                "GitHub App private key PEM file does not exist",
                combined,
                f"the early preflight must not decide a missing .pem:\n{combined}",
            )
            self.assertIn(
                "Checking Prerequisites",
                combined,
                f"the run should have reached the prerequisites step:\n{combined}",
            )

    def test_the_missing_pem_decision_runs_after_the_kms_helpers_are_sourced(self):
        """The KMS-aware half of the PEM check must be *called* below source_provisioning_helpers.

        derive_kms_location and kms_key_enabled_version live in
        installer_common.sh, and DEFAULT_KMS_KEYRING in install.defaults.env,
        which a `curl | bash` run has no copy of. Calling either above the
        sourcing aborts the installer with `command not found` (127) or an
        unbound variable long before it can print anything useful, and it does
        so only on the runs that carry a PEM path -- which is why a green suite
        is not evidence here and this ordering is pinned instead.

        The marker is the call, not the body: resolve_missing_pem_against_kms
        is *defined* above main() like every other function in this file, so
        matching on its internals would compare a definition against a sourcing
        line and fail for the wrong reason. What the function does once called
        is covered by MissingPemAgainstKmsTest.
        """
        body = _INSTALL_SH.read_text()

        sourced_at = body.index('source_provisioning_helpers "$repo_dir"')
        called_at = body.index('resolve_missing_pem_against_kms "$region" "$project_id"')
        self.assertLess(
            sourced_at,
            called_at,
            "resolve_missing_pem_against_kms must be called after installer_common.sh is sourced",
        )

    def test_skipping_the_gitops_interview_keeps_the_minter_configuration(self):
        """"Skip for now" must not empty the four names that gate the minter.

        write_tfvars_from_state enables the minter only when GITOPS_ORG,
        GITOPS_REPO and GITHUB_APP_ID are all non-empty, so clearing them on
        the skip arm renders enable_github_minter = false and the apply removes
        a deployed minter -- its GSA, its Workload Identity binding, and the
        chart's Deployment, Service, NetworkPolicy and KSA -- on a re-run where
        the operator only meant to decline the questions.
        """
        body = _INSTALL_SH.read_text()

        marker = "GitOps repository connection skipped."
        # The arm's own `else` is found by its indentation, not by proximity.
        # The arm ends in an inner `if … else print_info "GitOps repository
        # connection skipped."`, so the nearest preceding `else` is that inner
        # one and anchoring on it narrows the slice to twenty-five characters
        # -- `else\n        print_info "` -- which no assignment could ever
        # appear in. The outer arm is the one indented by four spaces.
        arm_start = body.rindex("\n    else\n", 0, body.index(marker))
        arm = body[arm_start : body.index(marker)]

        # The anchor has to prove itself before the assertions below are worth
        # anything: an assertNotIn over the wrong slice passes in silence, and
        # that is exactly how this test used to miss the teardown it forbids.
        # Both landmarks sit inside the arm, one at each end of it.
        self.assertIn(
            "Deliberately not clearing",
            arm,
            f"the anchor no longer spans the skip arm (slice is {len(arm)} chars)",
        )
        self.assertIn(
            "GitOps interview skipped; keeping",
            arm,
            f"the anchor no longer reaches the end of the skip arm (slice is {len(arm)} chars)",
        )

        for cleared in (
            'github_org=""',
            'github_repo=""',
            'github_app_id=""',
            'github_pem_path=""',
        ):
            self.assertNotIn(
                cleared,
                arm,
                f"the skip arm must not clear {cleared!r}: it disables and removes a deployed minter",
            )

    def _ask_gitops_forge(self, menu_answers, read_answers, preset=""):
        """ask_gitops_forge on an interactive run: prompt_menu answers from
        `menu_answers` in order, echoing the menu it was shown, and prompt_read
        from `read_answers`, echoing each prompt. The validator is the real one."""
        quote = shlex.quote
        cmd = (
            'PARAM_NON_INTERACTIVE="false"\n'
            'PARAM_GITOPS_FORGE_GIVEN="false"\n'
            'PARAM_GITOPS_FORGE="github"\n'
            'GITOPS_INTERVIEW_DECLINED="false"\n'
            "has_controlling_tty() { return 0; }\n"
            "MENU=(" + " ".join(quote(a) for a in menu_answers) + ")\nMENU_AT=0\n"
            'prompt_menu() { local v="${!#}"; echo "MENU: $*"; printf -v "$v" "%s" "${MENU[$MENU_AT]}"; MENU_AT=$((MENU_AT + 1)); }\n'
            "READ=(" + " ".join(quote(a) for a in read_answers) + ")\nREAD_AT=0\n"
            'prompt_read() { echo "PROMPT: $1 default=[${3:-}]"; local val="${READ[$READ_AT]}"; if [ -z "$val" ] && [ -n "${3:-}" ]; then val="$3"; fi; printf -v "$2" "%s" "$val"; READ_AT=$((READ_AT + 1)); }\n'
            + preset
            + "ask_gitops_forge\n"
            'echo "DECLINED=$GITOPS_INTERVIEW_DECLINED FORGE=$PARAM_GITOPS_FORGE HOST=[${PARAM_GITOPS_HOST:-}] CA=[${PARAM_GITOPS_CA_FILE:-}] MENUS=$MENU_AT READS=$READ_AT SECRET=[${PARAM_GITOPS_CA_SECRET:-}]"\n'
        )
        return self._run_install_func(cmd)

    def test_the_forge_menu_offers_an_install_without_a_gitops_repository(self):
        """The first GitOps question has a way out. Before, "skip" lived one
        menu later, behind the GitHub answer, and an operator who picked
        Enterprise Server to look for it was asked for a hostname until Ctrl-C."""
        proc = self._ask_gitops_forge(["4"], [])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MENU: Where does the GitOps repository live?", proc.stdout)
        self.assertIn("Nowhere yet: install without a GitOps repository", proc.stdout)
        self.assertIn("DECLINED=true FORGE=github HOST=[] CA=[] MENUS=1 READS=0", proc.stdout)

    def test_a_refused_enterprise_server_answer_does_not_outlive_the_menu(self):
        """Option 2's host and CA file are this attempt's until the validator
        accepts them. Refused, they are put back before the menu returns, so
        github.com or no repository taken next does not carry a host or CA
        file into the later flag check, which would exit 1 over a flag the
        operator never gave; and a refused CA path does not leave a host
        behind that install.env would record as an Enterprise Server install."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = pathlib.Path(tmp) / "ca.pem"
            ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
            for name, menus, reads, expected in (
                ("scheme in the host, then no repository", ["2", "4"], ["https://ghe.example.com", ""],
                 "DECLINED=true FORGE=github HOST=[] CA=[] MENUS=2 READS=2"),
                ("upper-case host with a CA file, then github.com", ["2", "1"], ["GHE.Example.com", str(ca)],
                 "DECLINED=false FORGE=github HOST=[] CA=[] MENUS=2 READS=2"),
                ("good host, unreadable CA path, then no repository", ["2", "4"], ["ghe.example.com", f"{tmp}/missing.pem"],
                 "DECLINED=true FORGE=github HOST=[] CA=[] MENUS=2 READS=2"),
                ("refused host, then corrected on the second try", ["2", "2"], ["https://ghe.example.com", "", "ghe.example.com", ""],
                 "DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[] MENUS=2 READS=4"),
            ):
                with self.subTest(name):
                    proc = self._ask_gitops_forge(menus, reads)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(expected, proc.stdout, proc.stdout + proc.stderr)
            # After a refusal the hostname and CA prompts have no default: prompt_read
            # substitutes a default for an empty answer, so a refused host or
            # CA file offered again would make enter resubmit it.
            proc = self._ask_gitops_forge(["2", "2"], ["https://ghe.example.com", "", "ghe.example.com", ""])
            host_prompt = "PROMPT: GitHub Enterprise Server hostname (for example github.example.com) default=["
            self.assertEqual(proc.stdout.count(host_prompt + "]"), 2, proc.stdout)
            self.assertNotIn(host_prompt + "https://ghe.example.com]", proc.stdout)
            # With an exported CA file, a refused host resets ghes_ca_file="" so
            # the second attempt does not offer the CA file again as default. An
            # empty answer on the second attempt clears the derived Secret name.
            ca_refusal_preset = (
                f'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_FILE="{ca}"\n'
                'PARAM_GITOPS_CA_SECRET="github-forge-ca"\n'
            )
            proc = self._ask_gitops_forge(
                ["2", "2"],
                ["https://ghe.example.com", "", "ghe.example.com", ""],
                preset=ca_refusal_preset,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ca_first_prompt = f"PROMPT: PEM CA file that signed the instance's certificate (empty keeps the file; a path replaces it) default=[{ca}]"
            ca_second_prompt = "PROMPT: PEM CA file that signed the instance's certificate (empty if a public CA signed it) default=[]"
            self.assertIn(ca_first_prompt, proc.stdout)
            self.assertIn(ca_second_prompt, proc.stdout)
            self.assertIn("DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[] MENUS=2 READS=4 SECRET=[]", proc.stdout)
            # An operator-named Secret exported alongside a CA file is restored
            # if a subsequent attempt clears the default and is refused again.
            operator_ca_preset = (
                f'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_FILE="{ca}"\n'
                'PARAM_GITOPS_CA_SECRET="my-ca"\n'
            )
            proc = self._ask_gitops_forge(
                ["2", "2", "2"],
                ["https://ghe.example.com", "", "https://ghe.example.com", "", "ghe.example.com", str(ca)],
                preset=operator_ca_preset,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                f"DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[{ca}] MENUS=3 READS=6 SECRET=[my-ca]",
                proc.stdout,
                proc.stdout + proc.stderr,
            )
            # Typing a github.com spelling at option 2 drops an exported CA file and Secret name
            # without prompting for a CA file (since github.com uses public CAs).
            for g_host in ("github.com", "www.github.com", "ssh.github.com"):
                with self.subTest(g_host):
                    proc = self._ask_gitops_forge(
                        ["2"],
                        [g_host],
                        preset=ca_refusal_preset,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("DECLINED=false FORGE=github HOST=[] CA=[] MENUS=1 READS=1 SECRET=[]", proc.stdout)
                    self.assertNotIn("PEM CA file", proc.stdout)
            # On a first install with GITOPS_HOST exported and --gitops-ca-file
            # given, the early flag check derives the CA Secret's name before
            # the menu. No repository drops the name with the file: nothing
            # recorded it, and the later flag check would otherwise report it
            # dropped as a recorded one.
            proc = self._ask_gitops_forge(["4"], [], preset=(
                f'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_FILE="{ca}"\n'
                'PARAM_GITOPS_CA_FILE_FROM_FLAG="true"\nPARAM_GITOPS_CA_SECRET="github-forge-ca"\n'))
            self.assertIn("DECLINED=true FORGE=github HOST=[] CA=[] MENUS=1 READS=0 SECRET=[]", proc.stdout, proc.stdout + proc.stderr)
            # An exported GITOPS_HOST and GITOPS_CA_FILE reach a first
            # install's menu as answers. No repository, or github.com, names
            # no host, so neither keeps the CA file, and one given by flag is
            # dropped with a line rather than refused after the interview.
            exported = f'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_FILE="{ca}"\n'
            by_flag = exported + 'PARAM_GITOPS_CA_FILE_FROM_FLAG="true"\n'
            dropped = f"Dropping --gitops-ca-file '{ca}': this run's GitOps forge is github.com"
            for name, menus, preset, expected in (
                ("no repository drops the exported CA file", ["4"], exported, "DECLINED=true FORGE=github HOST=[] CA=[]"),
                ("github.com drops the exported CA file", ["1"], exported, "DECLINED=false FORGE=github HOST=[] CA=[]"),
                ("no repository drops a CA file given by flag, and says so", ["4"], by_flag, "DECLINED=true FORGE=github HOST=[] CA=[]"),
                ("github.com drops a CA file given by flag, and says so", ["1"], by_flag, "DECLINED=false FORGE=github HOST=[] CA=[]"),
            ):
                with self.subTest(name):
                    proc = self._ask_gitops_forge(menus, [], preset=preset)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(expected, proc.stdout, proc.stdout + proc.stderr)
                    if preset is by_flag:
                        self.assertIn(dropped, proc.stdout)
                    else:
                        self.assertNotIn("Dropping --gitops-ca-file", proc.stdout)

    def test_an_empty_enterprise_server_hostname_returns_to_the_forge_menu(self):
        """Enter at the hostname prompt shows the menu again, where option 4
        is the way out; it does not ask for the hostname a second time."""
        proc = self._ask_gitops_forge(["2", "4"], [""])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("needs the instance's hostname. Choose 'Nowhere yet'", proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("MENU: Where does the GitOps repository live?"), 2, proc.stdout)
        self.assertIn("DECLINED=true FORGE=github HOST=[] CA=[] MENUS=2 READS=1", proc.stdout)

    def test_an_enterprise_server_hostname_still_settles_the_forge(self):
        """The happy path of option 2 is unchanged: hostname, CA prompt, done."""
        proc = self._ask_gitops_forge(["2"], ["ghe.example.com", ""])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PROMPT: PEM CA file that signed the instance's certificate", proc.stdout)
        self.assertIn("Create the GitHub App on ghe.example.com, not on github.com", proc.stdout)
        self.assertIn("DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[] MENUS=1 READS=2", proc.stdout)

    def test_an_exported_ca_file_is_offered_as_option_2_default(self):
        """On a first install with GITOPS_HOST and GITOPS_CA_FILE exported,
        option 2 offers both as their prompt defaults and keeps the derived
        CA Secret name. Before, option 2 cleared the CA file and skipped the
        CA prompt because it read the derived name as a recorded Secret name,
        leaving a host, no CA file, and an unfulfilled Secret name (#4018)."""
        with tempfile.TemporaryDirectory() as tmp:
            ca = pathlib.Path(tmp) / "ca.pem"
            ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
            preset = (
                f'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_FILE="{ca}"\n'
                'PARAM_GITOPS_CA_SECRET="github-forge-ca"\n'
            )
            # Enter at both prompts keeps the exported host and CA file defaults.
            proc = self._ask_gitops_forge(["2"], ["", ""], preset=preset)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                f"PROMPT: PEM CA file that signed the instance's certificate (empty keeps the file; a path replaces it) default=[{ca}]",
                proc.stdout,
            )
            self.assertIn(
                f"DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[{ca}] MENUS=1 READS=2 SECRET=[github-forge-ca]",
                proc.stdout,
                proc.stdout + proc.stderr,
            )
            # When only GITOPS_HOST is exported (no CA file), the CA prompt has an
            # empty default and "(empty if a public CA signed it)". Enter leaves CA and Secret empty.
            host_only_preset = 'PARAM_GITOPS_HOST="ghe.example.com"\n'
            proc = self._ask_gitops_forge(["2"], ["", ""], preset=host_only_preset)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                "PROMPT: PEM CA file that signed the instance's certificate (empty if a public CA signed it) default=[]",
                proc.stdout,
            )
            self.assertIn(
                "DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[] MENUS=1 READS=2 SECRET=[]",
                proc.stdout,
                proc.stdout + proc.stderr,
            )
            # An operator-named Secret exported with no CA file is preserved on Enter.
            operator_secret_preset = 'PARAM_GITOPS_HOST="ghe.example.com"\nPARAM_GITOPS_CA_SECRET="operator-ca-secret"\n'
            proc = self._ask_gitops_forge(["2"], ["", ""], preset=operator_secret_preset)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(
                "PROMPT: PEM CA file that signed the instance's certificate (empty keeps Secret 'operator-ca-secret'; a path replaces it) default=[]",
                proc.stdout,
            )
            self.assertIn(
                "DECLINED=false FORGE=github HOST=[ghe.example.com] CA=[] MENUS=1 READS=2 SECRET=[operator-ca-secret]",
                proc.stdout,
                proc.stdout + proc.stderr,
            )

    def test_a_declined_forge_menu_skips_the_repository_menu_in_main(self):
        """main's step 8 does not ask the repository menu over an answer the
        forge menu already took: the declined flag picks "Skip for now", and
        the menu is the `else` of that test, not a call that follows it."""
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        asked = text.index("  ask_gitops_forge\n", main_start)
        head = 'if [ "$GITOPS_INTERVIEW_DECLINED" = "true" ]; then\n'
        test_at = text.index(head, main_start)
        self.assertLess(asked, test_at)
        indent = text.rindex("\n", 0, test_at) + 1
        block_end = text.index("\n" + text[indent:test_at] + "fi\n", test_at)
        block = text[test_at:block_end]
        menu = 'prompt_menu "Would you like to connect or create a GitOps repo for automated PRs?"'
        self.assertIn('gitops_choice="3"', block)
        self.assertIn("\n" + text[indent:test_at] + "else\n", block)
        self.assertLess(block.index("else\n"), block.index(menu), "the repository menu must sit in the else arm")
        self.assertEqual(text.count(menu, main_start), 1, "the repository menu is asked in one place")

    def test_preflight_rejects_directory_github_pem_path(self):
        """Preflight must fail fast when --github-pem-path is a directory instead of a file."""
        with tempfile.TemporaryDirectory() as tmp_dir, tempfile.TemporaryDirectory() as tools_dir:
            # The installer runs with no dry run. If this check did not stop
            # it, step one would start the host's git, gcloud and terraform,
            # and a package manager for a tool that is missing. The PATH has
            # none of them, and the runner keeps the terminal away from the
            # prompt that a missing tool gets.
            test_env = get_isolated_test_env(
                overrides={
                    "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
                    "KUBE_AGENTS_LOCK_FILE": str(self._empty_install_env.parent / "test.lock"),
                    "PATH": str(create_minimal_tools_bin(tools_dir, exclude=("git",))),
                }
            )
            proc = _run_installer_bash(
                _HOST_TOOL_PROBE
                + f"exec bash {shlex.quote(str(_INSTALL_SH))} --image-tag=0.1.0 --github-pem-path={shlex.quote(tmp_dir)}",
                test_env,
            )
            self.assertNotIn(_HOST_TOOL_MARKER, proc.stdout)
            self.assertEqual(proc.returncode, 1, f"Expected exit code 1, got {proc.returncode}:\n{proc.stdout}\n{proc.stderr}")
            combined = proc.stdout + proc.stderr
            self.assertIn("not a regular file", combined)

    def test_print_minter_restore_advice_names_the_restore_for_scheduled_versions(self):
        """A minter key whose versions a destroy scheduled needs a restore, not a
        re-import: the helper names gcloud's restore and enable and returns 0."""
        cmd = (
            f"{_SOURCE_INSTALLER_COMMON}"
            "kms_key_scheduled_version() { echo 3; }; "
            'if print_minter_restore_advice "minter-key" "minter-ring" "us-central1" "p1"; then echo rc=0; else echo rc=1; fi'
        )
        proc = self._run_install_func(cmd)
        out = proc.stdout + proc.stderr
        self.assertIn("rc=0", proc.stdout, out)
        self.assertIn("Its versions are scheduled for destruction, as a destroy of the key leaves them.", out)
        # gcloud's restore works in or out of Terraform state; adopt-kms would
        # need a checkout and state backend the installers do not have here.
        self.assertNotIn("adopt-kms", out)
        self.assertIn(
            "gcloud kms keys versions restore <version> --key minter-key --keyring minter-ring --location us-central1 --project p1",
            out,
        )

    def test_print_minter_restore_advice_is_silent_with_nothing_scheduled(self):
        """A key never imported, or a failed query, has nothing to restore: the
        helper prints nothing and returns 1, so the caller's import advice stands."""
        cmd = (
            f"{_SOURCE_INSTALLER_COMMON}"
            'kms_key_scheduled_version() { echo ""; }; '
            'kms_key_disabled_version() { echo ""; }; '
            'if print_minter_restore_advice "minter-key" "minter-ring" "us-central1" "p1"; then echo rc=0; else echo rc=1; fi'
        )
        proc = self._run_install_func(cmd)
        self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
        self.assertNotIn("scheduled for destruction", proc.stdout + proc.stderr)
        self.assertNotIn("disabled", proc.stdout + proc.stderr)

    def test_print_minter_restore_advice_names_the_enable_for_disabled_versions(self):
        """A restore leaves a version DISABLED until it is enabled: the helper names
        gcloud's enable, not a re-import, and returns 0."""
        cmd = (
            f"{_SOURCE_INSTALLER_COMMON}"
            'kms_key_scheduled_version() { echo ""; }; '
            "kms_key_disabled_version() { echo 1; }; "
            'if print_minter_restore_advice "minter-key" "minter-ring" "us-central1" "p1"; then echo rc=0; else echo rc=1; fi'
        )
        proc = self._run_install_func(cmd)
        out = proc.stdout + proc.stderr
        self.assertIn("rc=0", proc.stdout, out)
        self.assertIn("Its versions are disabled, as a restore leaves them.", out)
        self.assertIn(
            "gcloud kms keys versions enable <version> --key minter-key --keyring minter-ring --location us-central1 --project p1",
            out,
        )
        self.assertIn("If a version was disabled on purpose, for example a revoked App key, import the new App key into a new Cloud KMS key with install.sh --kms-key instead.", out)
        self.assertNotIn("versions restore", out)

    def test_print_minter_restore_advice_names_the_restore_when_versions_are_also_disabled(self):
        """Scheduled versions need the restore first; its advice already names the enable."""
        cmd = (
            f"{_SOURCE_INSTALLER_COMMON}"
            "kms_key_scheduled_version() { echo 2; }; "
            "kms_key_disabled_version() { echo 1; }; "
            'if print_minter_restore_advice "minter-key" "minter-ring" "us-central1" "p1"; then echo rc=0; else echo rc=1; fi'
        )
        proc = self._run_install_func(cmd)
        out = proc.stdout + proc.stderr
        self.assertIn("rc=0", proc.stdout, out)
        self.assertIn("Its versions are scheduled for destruction", out)
        self.assertNotIn("Its versions are disabled", out)

    def test_kms_key_scheduled_version_asks_for_destroy_scheduled_versions(self):
        """The query filters on DESTROY_SCHEDULED, and a failing gcloud reads as none."""
        asks = (
            f"{_SOURCE_INSTALLER_COMMON}"
            'gcloud() { case "$*" in *"state=DESTROY_SCHEDULED"*) echo 3 ;; *) echo wrong ;; esac; }; '
            'echo "v=[$(kms_key_scheduled_version minter-key minter-ring us-central1 p1)]"'
        )
        self.assertIn("v=[3]", self._run_install_func(asks).stdout)
        fails = (
            f"{_SOURCE_INSTALLER_COMMON}"
            "gcloud() { return 1; }; "
            'echo "v=[$(kms_key_scheduled_version minter-key minter-ring us-central1 p1)]"'
        )
        self.assertIn("v=[]", self._run_install_func(fails).stdout)

    def test_kms_key_disabled_version_asks_for_disabled_versions(self):
        """The query filters on DISABLED, and a failing gcloud reads as none."""
        asks = (
            f"{_SOURCE_INSTALLER_COMMON}"
            'gcloud() { case "$*" in *"state=DISABLED"*) echo 1 ;; *) echo wrong ;; esac; }; '
            'echo "v=[$(kms_key_disabled_version minter-key minter-ring us-central1 p1)]"'
        )
        self.assertIn("v=[1]", self._run_install_func(asks).stdout)
        fails = (
            f"{_SOURCE_INSTALLER_COMMON}"
            "gcloud() { return 1; }; "
            'echo "v=[$(kms_key_disabled_version minter-key minter-ring us-central1 p1)]"'
        )
        self.assertIn("v=[]", self._run_install_func(fails).stdout)

    def test_both_installers_name_the_restore_before_their_import_advice(self):
        """install.sh and upgrade.sh refuse a minter key with no ENABLED version; the
        restore advice comes first, and their own import advice only when it returns 1."""
        for script, refusal, advice in (
            (_INSTALL_SH, "but its KMS signing key still has no ENABLED version", 'print_info "Fix the App key import'),
            (_REPO_ROOT / "upgrade.sh", "but its KMS signing key has no ENABLED version", 'print_info "Import the App key with install.sh'),
        ):
            with self.subTest(script=script.name):
                text = script.read_text()
                # Anchor on the final refusal's own print_error, not the first
                # restore-advice call in the file: the helper runs three times
                # since #4570, and anchoring on the first left the final refusal
                # free to drop its advice with the test still green.
                start = text.index(refusal)
                window = text[start : text.index(advice, start)]
                # The opening quote matches the call, not upgrade.sh's
                # `declare -F print_minter_restore_advice` guard line.
                self.assertIn('print_minter_restore_advice "', window)
                self.assertIn(" ||\n", window)
        # upgrade.sh sources the target tree's helpers, which may predate this one.
        self.assertIn("declare -F print_minter_restore_advice", (_REPO_ROOT / "upgrade.sh").read_text())

    def test_validate_non_interactive_minter_config(self):
        """validate_non_interactive_minter_config enforces intent-driven validation."""
        # 1. No App ID and no PEM path -> succeeds (optional feature omitted)
        cmd1 = f'{_SOURCE_INSTALLER_COMMON}validate_non_interactive_minter_config "" "" "ring" "key" "us-central1" "p1" ""'
        proc1 = self._run_install_func(cmd1)
        self.assertEqual(proc1.returncode, 0, proc1.stderr)

        # 2. PEM path provided, but App ID is missing -> fails fast
        cmd2 = f'{_SOURCE_INSTALLER_COMMON}validate_non_interactive_minter_config "" "/tmp/key.pem" "ring" "key" "us-central1" "p1" "my-org"'
        proc2 = self._run_install_func(cmd2)
        self.assertEqual(proc2.returncode, 1, proc2.stderr)
        self.assertIn("--github-pem-path was provided, but --github-app-id is missing", proc2.stdout + proc2.stderr)

        # 3. App ID provided, but GitOps organization is missing -> fails fast
        cmd3 = f'{_SOURCE_INSTALLER_COMMON}validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" ""'
        proc3 = self._run_install_func(cmd3)
        self.assertEqual(proc3.returncode, 1, proc3.stderr)
        self.assertIn("provided in non-interactive mode, but --gitops-org is missing", proc3.stdout + proc3.stderr)

        # 4. App ID provided with org, but no KMS key and no PEM path -> fails fast
        cmd4 = (
            f'{_SOURCE_INSTALLER_COMMON}'
            'kms_key_enabled_version() { echo ""; }; '
            "gcloud() { return 1; }; "
            'validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" "my-org"'
        )
        proc4 = self._run_install_func(cmd4)
        self.assertEqual(proc4.returncode, 1, proc4.stderr)
        self.assertIn("provided in non-interactive mode, but no ENABLED KMS key exists", proc4.stdout + proc4.stderr)
        # Names this run didn't give: maybe an earlier run's default names, which
        # install.env doesn't keep as a choice (#3504). Named by flag, no such hint.
        self.assertIn("pass both again", proc4.stdout + proc4.stderr)
        proc4g = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}kms_key_enabled_version() {{ echo ""; }}; '
            "gcloud() { return 1; }; "
            'PARAM_KMS_KEYRING_GIVEN=true PARAM_KMS_KEY_GIVEN=true; '
            'validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" "my-org"')
        self.assertNotIn("pass both again", proc4g.stdout + proc4g.stderr)

        # 4b. The same, but the key's versions are scheduled for destruction -> the
        # restore is named instead of the import, and the run still stops.
        cmd4b = (
            f'{_SOURCE_INSTALLER_COMMON}'
            'kms_key_enabled_version() { echo ""; }; '
            'kms_key_scheduled_version() { echo 2; }; '
            'rc=0; validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" "my-org" || rc=$?; echo "rc=$rc"'
        )
        proc4b = self._run_install_func(cmd4b)
        out4b = proc4b.stdout + proc4b.stderr
        self.assertIn("rc=1", proc4b.stdout, out4b)
        self.assertIn("Its versions are scheduled for destruction", out4b)
        self.assertNotIn("for automated import, or pre-import", out4b)

        # 4c. The same, but a restore left the key's versions DISABLED -> the
        # enable is named instead of the import, and the run still stops.
        cmd4c = (
            f'{_SOURCE_INSTALLER_COMMON}'
            'kms_key_enabled_version() { echo ""; }; '
            'kms_key_scheduled_version() { echo ""; }; '
            'kms_key_disabled_version() { echo 1; }; '
            'rc=0; validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" "my-org" || rc=$?; echo "rc=$rc"'
        )
        proc4c = self._run_install_func(cmd4c)
        out4c = proc4c.stdout + proc4c.stderr
        self.assertIn("rc=1", proc4c.stdout, out4c)
        self.assertIn("Its versions are disabled", out4c)
        self.assertNotIn("for automated import, or pre-import", out4c)

        # 5. App ID provided with org and existing KMS key version (AOT path) -> succeeds
        cmd5 = (
            f'{_SOURCE_INSTALLER_COMMON}'
            'kms_key_enabled_version() { echo "1"; }; '
            'validate_non_interactive_minter_config "12345" "" "ring" "key" "us-central1" "p1" "my-org"'
        )
        proc5 = self._run_install_func(cmd5)
        self.assertEqual(proc5.returncode, 0, proc5.stderr)

        # 6. App ID provided with org and valid PEM file path (automated path) -> succeeds
        with tempfile.NamedTemporaryFile() as tf:
            cmd6 = (
                f'{_SOURCE_INSTALLER_COMMON}'
                'kms_key_enabled_version() { echo ""; }; '
                f'validate_non_interactive_minter_config "12345" "{tf.name}" "ring" "key" "us-central1" "p1" "my-org"'
            )
            proc6 = self._run_install_func(cmd6)
            self.assertEqual(proc6.returncode, 0, proc6.stderr)

        # 7. App ID provided with existing KMS key version, even if PEM path is non-existent -> succeeds (AOT takes precedence)
        cmd7 = (
            f'{_SOURCE_INSTALLER_COMMON}'
            'kms_key_enabled_version() { echo "1"; }; '
            'validate_non_interactive_minter_config "12345" "/path/to/deleted.pem" "ring" "key" "us-central1" "p1" "my-org"'
        )
        proc7 = self._run_install_func(cmd7)
        self.assertEqual(proc7.returncode, 0, proc7.stderr)

    def test_parse_args_migrate_node_pools(self):
        cmd = 'parse_args --migrate-node-pools; echo "MIGRATE=$PARAM_MIGRATE_NODE_POOLS"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MIGRATE=true", proc.stdout)

        cmd2 = 'parse_args --migrate-node-pools=false; echo "MIGRATE=$PARAM_MIGRATE_NODE_POOLS"'
        proc2 = self._run_install_func(cmd2)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("MIGRATE=false", proc2.stdout)

    def test_parse_args_enable_network_policy(self):
        cmd = 'parse_args --enable-network-policy; echo "NP=$PARAM_ENABLE_NETWORK_POLICY"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NP=true", proc.stdout)

        cmd2 = 'parse_args --enable-network-policy=false; echo "NP=$PARAM_ENABLE_NETWORK_POLICY"'
        proc2 = self._run_install_func(cmd2)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("NP=false", proc2.stdout)

    def test_parse_args_accept_no_network_policy(self):
        cmd = 'parse_args --accept-no-network-policy; echo "A=$PARAM_ACCEPT_NO_NETWORK_POLICY"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("A=true", proc.stdout)

        cmd2 = 'parse_args --accept-no-network-policy=false; echo "A=$PARAM_ACCEPT_NO_NETWORK_POLICY"'
        proc2 = self._run_install_func(cmd2)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("A=false", proc2.stdout)

    def test_validate_existing_cluster_opt_in_flags_rejects_both_network_policy_answers(self):
        # Enable Calico and record that it was not enabled: two answers to one
        # question, refused before the cluster is read.
        cmd = 'parse_args --enable-network-policy --accept-no-network-policy; validate_existing_cluster_opt_in_flags'
        proc = self._run_install_func(cmd)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("two answers to one question", proc.stderr + proc.stdout)

        cmd2 = 'parse_args --accept-no-network-policy=maybe; validate_existing_cluster_opt_in_flags'
        proc2 = self._run_install_func(cmd2)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("--accept-no-network-policy must be either true or false.", proc2.stderr + proc2.stdout)

        cmd3 = 'parse_args --accept-no-network-policy --enable-network-policy=false; validate_existing_cluster_opt_in_flags'
        proc3 = self._run_install_func(cmd3)
        self.assertEqual(proc3.returncode, 0, proc3.stderr + proc3.stdout)

    def test_a_flag_overrides_the_recorded_network_policy_answer_for_one_run(self):
        # The "confine it later" path: an install that recorded
        # ACCEPT_NO_NETWORK_POLICY=true re-run with --enable-network-policy
        # passed one flag and is not told it passed two.
        cmd = 'parse_args --enable-network-policy; validate_existing_cluster_opt_in_flags; echo "E=$PARAM_ENABLE_NETWORK_POLICY A=$PARAM_ACCEPT_NO_NETWORK_POLICY"'
        proc = self._run_install_func(cmd, env={"ACCEPT_NO_NETWORK_POLICY": "true"})
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("E=true A=false", proc.stdout)
        self.assertIn("overrides the ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout)

        cmd = 'parse_args --accept-no-network-policy; validate_existing_cluster_opt_in_flags; echo "E=$PARAM_ENABLE_NETWORK_POLICY A=$PARAM_ACCEPT_NO_NETWORK_POLICY"'
        proc = self._run_install_func(cmd, env={"ENABLE_NETWORK_POLICY": "true"})
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("E=false A=true", proc.stdout)

        # Both recorded, neither passed: nothing to prefer, so it is refused and
        # the message names the file as a source.
        cmd = 'validate_existing_cluster_opt_in_flags'
        proc = self._run_install_func(cmd, env={"ENABLE_NETWORK_POLICY": "true", "ACCEPT_NO_NETWORK_POLICY": "true"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("install.env", proc.stderr + proc.stdout)

    def test_validate_existing_cluster_opt_in_flags_refuses_web_console_without_network_policy(self):
        for cmd, env in (
            ("parse_args --accept-no-network-policy --enable-web-console; validate_existing_cluster_opt_in_flags", {}),
            ("parse_args --accept-no-network-policy; validate_existing_cluster_opt_in_flags", {"WEB_CONSOLE_ENABLED": "True"}),
        ):
            with self.subTest(cmd=cmd, env=env):
                proc = self._run_install_func(cmd, env=env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("cannot be combined with --accept-no-network-policy", proc.stderr + proc.stdout)
                self.assertIn(
                    "remove any stale ACCEPT_NO_NETWORK_POLICY=true from install.env",
                    proc.stderr + proc.stdout,
                )
        # When ACCEPT_NO_NETWORK_POLICY=true was only recorded in install.env
        # (not passed as a flag), validate_existing_cluster_opt_in_flags lets
        # the run proceed to check_existing_cluster_network_policy_preflight so
        # a cluster that has since enabled Dataplane V2 or Calico ("confine it
        # later") can enable the console and emit note_stale_network_policy_acceptance.
        proc = self._run_install_func(
            "parse_args --enable-web-console; validate_existing_cluster_opt_in_flags",
            env={"ACCEPT_NO_NETWORK_POLICY": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_validate_existing_cluster_opt_in_flags_rejects_typos(self):
        cmd = 'parse_args --enable-network-policy=ture; validate_existing_cluster_opt_in_flags'
        proc = self._run_install_func(cmd)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--enable-network-policy must be either true or false.", proc.stderr + proc.stdout)

        cmd2 = 'parse_args --migrate-node-pools=invalid; validate_existing_cluster_opt_in_flags'
        proc2 = self._run_install_func(cmd2)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("--migrate-node-pools must be either true or false.", proc2.stderr + proc2.stdout)

        cmd3 = 'parse_args --enable-network-policy=; validate_existing_cluster_opt_in_flags'
        proc3 = self._run_install_func(cmd3)
        self.assertNotEqual(proc3.returncode, 0)
        self.assertIn("--enable-network-policy must be either true or false.", proc3.stderr + proc3.stdout)

        cmd4 = 'PARAM_MIGRATE_NODE_POOLS="invalid"; validate_existing_cluster_opt_in_flags'
        proc4 = self._run_install_func(cmd4)
        self.assertNotEqual(proc4.returncode, 0)
        self.assertIn("--migrate-node-pools must be either true or false.", proc4.stderr + proc4.stdout)

    def test_parse_args_openai_compatible_flags(self):
        cmd = (
            "parse_args --model-provider=openai_compatible --model-default-name=m "
            "--openai-compatible-api-base=https://llm.internal/v1 --openai-compatible-target-port=8000 "
            "--openai-compatible-egress-cidrs=10.8.0.0/24,10.9.0.0/24 --openai-compatible-ca-secret-name=llm-ca "
            "--openai-compatible-api-key=k; "
            'echo "P=$PARAM_MODEL_PROVIDER M=$PARAM_MODEL_DEFAULT_NAME/$PARAM_MODEL_DEFAULT_NAME_PASSED '
            "B=$PARAM_OPENAI_COMPATIBLE_API_BASE T=$PARAM_OPENAI_COMPATIBLE_TARGET_PORT "
            "C=$PARAM_OPENAI_COMPATIBLE_EGRESS_CIDRS CA=$PARAM_OPENAI_COMPATIBLE_CA_SECRET_NAME "
            'K=$PARAM_OPENAI_COMPATIBLE_API_KEY"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "P=openai_compatible M=m/true B=https://llm.internal/v1 T=8000 "
            "C=10.8.0.0/24,10.9.0.0/24 CA=llm-ca K=k",
            proc.stdout,
        )

    def test_parse_args_litellm_env_secret_flag(self):
        cmd = (
            "parse_args --model-provider=sap --litellm-env-secret=sap-aicore; "
            'echo "P=$PARAM_MODEL_PROVIDER S=$PARAM_LITELLM_ENV_SECRET_NAME"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("P=sap S=sap-aicore", proc.stdout)

    def test_the_slug_prompt_gives_up_without_a_tty_instead_of_looping(self):
        # Without a tty prompt_read answers with the default every time, so a
        # prompt that waited for a valid answer would never return; the
        # function returns 1 and leaves the caller's variables alone. Interactive,
        # a typo is asked again (the pty case lives with the other prompt tests).
        cmd = (
            'source_provisioning_helpers "$PWD" >/dev/null; '
            'PARAM_NON_INTERACTIVE="false"; has_controlling_tty() { return 1; }; '
            'model_provider="v-llm"; model_default_name="m"; litellm_env_secret_name="s"; '
            'prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || rc=$?; '
            'echo "RC=${rc:-0} P=$model_provider M=$model_default_name S=$litellm_env_secret_name"; '
            'model_provider="azure"; model_default_name=""; rc=0; '
            'prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || rc=$?; '
            'echo "RC2=${rc:-0} P2=$model_provider M2=[$model_default_name]"; '
            'model_provider="sap"; model_default_name=""; rc=0; '
            'prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || rc=$?; '
            'echo "RC3=${rc:-0} P3=$model_provider M3=$model_default_name"; '
            # A keyed table provider typed at the slug prompt belongs to its own
            # entry: refused, variables untouched. prompt_read is stubbed to type
            # it, since the seed for a recorded gemini is sap.
            'typed() { case "$1" in *slug*) printf -v "$2" %s gemini;; *) printf -v "$2" %s "$3";; esac; }; '
            'real_prompt_read=$(declare -f prompt_read); eval "${real_prompt_read/prompt_read/orig_prompt_read}"; '
            'prompt_read() { typed "$@"; }; '
            'model_provider="gemini"; model_default_name="m"; rc=0; '
            'prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || rc=$?; '
            'echo "RC4=${rc:-0} P4=$model_provider M4=$model_default_name"; '
            'eval "${real_prompt_read}"; '
            # A Secret name Kubernetes would refuse: refused here, variables untouched.
            'model_provider="sap"; model_default_name="m"; litellm_env_secret_name="SAP-AICore"; rc=0; '
            'prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || rc=$?; '
            'echo "RC5=${rc:-0} P5=$model_provider M5=$model_default_name S5=$litellm_env_secret_name"'
        )
        proc = self._run_install_func(cmd)
        self.assertIn("RC=1 P=v-llm M=m S=s", proc.stdout, proc.stdout + proc.stderr)
        self.assertIn("is not a LiteLLM provider slug", proc.stdout + proc.stderr)
        self.assertIn("RC2=1 P2=azure M2=[]", proc.stdout)
        self.assertIn("A model name is required", proc.stdout + proc.stderr)
        self.assertIn("RC3=0 P3=sap M3=anthropic--claude-4.5-sonnet", proc.stdout)
        self.assertIn("RC4=1 P4=gemini M4=m", proc.stdout)
        self.assertIn("has its own entry in the provider menu", proc.stdout + proc.stderr)
        self.assertIn("RC5=1 P5=sap M5=m S5=SAP-AICore", proc.stdout)
        self.assertIn("is not a valid Kubernetes Secret name", proc.stdout + proc.stderr)

    def test_validate_openai_compatible_inputs_refuses_what_the_chart_or_operator_would(self):
        # The chart cannot render without these, and the operator drops the
        # whole egress rule over one bad CIDR, so the installer stops before
        # anything is built.
        svc = "http://llm.models.svc.cluster.local/v1"
        for args, message in (
            (f'openai_compatible "" {svc} 8000 "" ""', "has no default model"),
            ('openai_compatible m "" 8000 "" ""', "needs the server's base URL"),
            ('openai_compatible m llm.models.svc/v1 8000 "" ""', "is not an http:// or https:// URL"),
            ('openai_compatible m ftp://llm/v1 8000 "" ""', "is not an http:// or https:// URL"),
            ('openai_compatible m http://user:pw@llm.internal/v1 "" 10.0.0.0/24 ""', "no userinfo"),
            ('openai_compatible m "http://llm.internal?x=1" "" 10.0.0.0/24 ""', "no userinfo"),
            ('openai_compatible m http://llm.internal:80x/v1 "" 10.0.0.0/24 ""', "is not an http://"),
            ('openai_compatible m https://10.8.0.12/v1 "" "" ""', "names a private or IPv6 address"),
            ('openai_compatible m https://100.64.0.1/v1 "" "" ""', "names a private or IPv6 address"),
            ('openai_compatible m "https://[2001:db8::1]/v1" "" "" ""', "names a private or IPv6 address"),
            ('openai_compatible m http://llm.internal:99999/v1 "" 10.0.0.0/24 ""', "is not an http://"),
            (f'openai_compatible m {svc} "" "" ""', "names an in-cluster Service"),
            ('openai_compatible m http://llm/v1 "" "" ""', "names an in-cluster Service"),
            (f'openai_compatible m {svc} 8000/TCP "" ""', "is not a port"),
            (f'openai_compatible m {svc} 70000 "" ""', "is not a port"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" "" ""', "set --openai-compatible-egress-cidrs"),
            ('openai_compatible m http://llm.corp.example.com/v1 "" "" ""', "set --openai-compatible-egress-cidrs"),
            ('openai_compatible m https://llm.corp.example.com:8443/v1 "" "" ""', "reached on port 8443"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 10.8.0.12 ""', "is not in CIDR form"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 10.0.0.0/8 ""', "is broader than /12"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 0.0.0.0/0 ""', "is broader than /12"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 169.254.169.254/32 ""', "overlaps link-local"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 169.240.0.0/12 ""', "overlaps link-local"),
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 10.0.0.0/24,300.0.0.0/24 ""', "is not an IPv4 CIDR"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" fe80::/64 ""', "overlaps IPv6 link-local"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" ::/0 ""', "is broader than /48"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" fd20:ce::/48 ""', "holds the IPv6 metadata server"),
            # The chart refuses the metadata server's whole /48, not only the
            # ranges holding fd20:ce::254, and every IPv4-mapped block.
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" fd20:ce:0:1::/64 ""', "is inside fd20:ce::/48"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" ::ffff:a00:0/120 ""', "IPv4-mapped"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" ::ffff:0:0/80 ""', "IPv4-mapped"),
            # Go's parser, and so the operator, refuses a leading zero in an octet.
            ('openai_compatible m http://10.8.0.12:8000/v1 "" 010.8.0.0/24 ""', "is not in CIDR form"),
            # A trailing dot leaves an empty namespace label: not a Service.
            ('openai_compatible m http://llm./v1 8000 "" ""', "OPENAI_COMPATIBLE_TARGET_PORT is not used"),
            # The chart counts the empty label too, so this is a two-label host.
            ('openai_compatible m https://llm./v1 8000 "" ""', "write it as <svc>.<ns>.svc"),
            # Any host that is not a Service ignores a target port.
            ('openai_compatible m https://vllm.corp.internal/v1 8000 "" ""', "OPENAI_COMPATIBLE_TARGET_PORT is not used"),
            # Ends like a Service name, but has no namespace.
            ('openai_compatible m https://vllm.svc/v1 "" "" ""', "ends like an in-cluster Service name"),
            ('openai_compatible m https://llm.models.svc.k8s.cluster.local/v1 "" "" ""', "ends like an in-cluster Service name"),
            # A lone trailing colon leaves an empty hextet the chart refuses.
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" fd00::1:/64 ""', "is not an IPv6 CIDR"),
            # Two labels are a hostname, not <svc>.<ns>, even with a target port,
            # and the refusal points at the .svc spelling of a Service.
            ('openai_compatible m http://vllm.inference:8000/v1 "" "" ""',
             "If this is an in-cluster Service, write it as <svc>.<ns>.svc (vllm.inference.svc)."),
            ('openai_compatible m http://vllm.inference:8000/v1 8000 "" ""',
             "write it as <svc>.<ns>.svc (vllm.inference.svc)"),
            # On 443 too: the target port says a Service was meant.
            ('openai_compatible m https://vllm.inference/v1 8443 "" ""',
             "is a hostname, not an in-cluster Service"),
            ('openai_compatible m "http://[fd00::5]:8000/v1" "" 1::2::3/64 ""', "is not an IPv6 CIDR"),
            ('openai_compatible m https://llm.corp.example.com/v1 "" "" Bad_Name', "is not a valid Kubernetes Secret name"),
            ('openai_compatible m https://llm.corp.example.com/v1 abc "" ""', "is not a port"),
        ):
            with self.subTest(args=args):
                proc = self._run_install_func(f"{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs {args}")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(message, proc.stderr + proc.stdout)

    def test_only_a_two_label_host_gets_the_svc_hint(self):
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m http://llm.corp.example.com/v1 "" "" ""'
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("<svc>.<ns>.svc", proc.stderr + proc.stdout)

    def test_a_host_already_ending_in_svc_gets_no_svc_hint(self):
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m http://vllm.svc:8000/v1 "" "" ""'
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ends like an in-cluster Service name", proc.stderr + proc.stdout)
        self.assertNotIn("vllm.svc.svc", proc.stderr + proc.stdout)

    def test_plain_http_outside_the_cluster_warns_but_passes(self):
        warning = "is plain http to a server outside the cluster"
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m http://10.8.0.12:8000/v1 "" 10.8.0.0/24 ""'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(warning, proc.stderr + proc.stdout)
        for args in (
            'openai_compatible m http://llm.models.svc:80/v1 8000 "" ""',
            'openai_compatible m https://llm.example.com/v1 "" "" ""',
        ):
            with self.subTest(args=args):
                proc = self._run_install_func(f"{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs {args}")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn(warning, proc.stderr + proc.stdout)

    def test_validate_openai_compatible_inputs_refuses_more_cidrs_than_the_operator_takes(self):
        cidrs = ",".join(f"10.{i}.0.0/24" for i in range(51))
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m http://10.0.0.1/v1 "" "{cidrs}" ""'
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("lists 51 CIDRs", proc.stderr + proc.stdout)

    def test_validate_openai_compatible_inputs_accepts_each_egress_shape_and_ignores_other_providers(self):
        for args in (
            # An in-cluster Service, in each shape the chart reads one.
            'openai_compatible m http://llm.models.svc.cluster.local/v1 8000 "" ""',
            'openai_compatible m http://llm.models.svc:80/v1 8000 "" ""',
            'openai_compatible m http://llm/v1 8000 "" ""',
            # The absolute spelling of a Service, with its trailing dot.
            'openai_compatible m https://llm.models.svc.cluster.local./v1 8443 "" ""',
            # A private address, reached through the CIDRs.
            'openai_compatible m http://10.8.0.12:8000/v1 "" "10.8.0.0/24, 10.9.0.0/24" ""',
            'openai_compatible m "http://[fd00::5]:8000/v1" "" fd00::/64 ""',
            # A public endpoint on 443 rides the gateway's existing rule.
            'openai_compatible m https://llm.example.com/v1 "" "" llm-ca',
            'openai_compatible m http://llm.example.com:443/v1 "" "" ""',
            'openai_compatible m https://8.8.8.8/v1 "" "" ""',
            # A two-label host is a hostname, so a public one on 443 needs nothing.
            'openai_compatible m https://openrouter.ai/api/v1 "" "" ""',
            # A zero-padded port is the number, as the chart's atoi reads it.
            'openai_compatible m https://llm.example.com:0443/v1 "" "" ""',
            'openai_compatible m http://10.0.0.5:000080/v1 "" 10.0.0.0/24 ""',
            'openai_compatible m https://example.ai./v1 "" "" ""',
            # The chart lowercases the host before reading a namespace off it.
            'openai_compatible m http://LLM.Models.svc.cluster.local/v1 8000 "" ""',
            'gemini "" "" "" "" ""',
        ):
            with self.subTest(args=args):
                proc = self._run_install_func(
                    f"{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs {args}; echo rc=$?"
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("rc=0", proc.stdout, proc.stderr + proc.stdout)

    def test_the_openai_compatible_interview_asks_what_the_url_needs(self):
        # prompt_read stubbed to echo each question with what "[default: …]"
        # would show, and to keep the current value.
        stub = ('prompt_read() { echo "ASK: $1 [${5:-${3:-}}]"; }\n'
                f"{_SOURCE_INSTALLER_COMMON}")
        for url, asked, not_asked in (
            ("http://llm.models.svc.cluster.local/v1", "Server pod port", "Private ranges"),
            ("https://llm.corp.example.com/v1", "Private ranges", "Server pod port"),
            ("https://openrouter.ai/api/v1", "Private ranges", "Server pod port"),
        ):
            with self.subTest(url=url):
                proc = self._run_install_func(
                    stub + f'm=model u="{url}" p="" c="" k="sk-recorded" ca=""; '
                    "prompt_openai_compatible_settings m u p c k ca"
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(asked, proc.stdout)
                self.assertNotIn(not_asked, proc.stdout)
                # A recorded key is not echoed as the default.
                self.assertIn("Server API key (optional) [the current key]", proc.stdout)
                self.assertNotIn("sk-recorded", proc.stdout)

    def test_the_interview_clears_the_egress_value_the_url_does_not_use(self):
        # A target port kept from a Service URL would fail validation behind a
        # prompt that is never shown once the URL is a hostname, and the other
        # way round for CIDRs.
        stub = ('prompt_read() { :; }\n'
                f"{_SOURCE_INSTALLER_COMMON}")
        for url, expected in (
            ("https://openrouter.ai/api/v1", "p=[] c=[10.0.0.0/24]"),
            ("http://llm.models.svc/v1", "p=[8000] c=[]"),
        ):
            with self.subTest(url=url):
                proc = self._run_install_func(
                    stub + f'm=model u="{url}" p=8000 c=10.0.0.0/24 k="" ca=""; '
                    'prompt_openai_compatible_settings m u p c k ca; echo "p=[$p] c=[$c]"'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(expected, proc.stdout)

    def test_a_two_label_host_on_443_passes_with_the_svc_warning(self):
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m https://llm.models/v1 "" "" ""'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("write it as <svc>.<ns>.svc (llm.models.svc)", proc.stdout + proc.stderr)

    def test_a_url_carrying_userinfo_is_refused_without_echoing_it(self):
        proc = self._run_install_func(
            f'{_SOURCE_INSTALLER_COMMON}validate_openai_compatible_inputs openai_compatible m http://svc:sk-do-not-print@llm.models.svc/v1 8000 "" ""'
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no userinfo", proc.stdout + proc.stderr)
        self.assertNotIn("sk-do-not-print", proc.stdout + proc.stderr)

    def test_the_interview_clear_answer_empties_a_recorded_optional_value(self):
        # prompt_read stubbed to answer "-" to every optional question.
        stub = ('prompt_read() { case "$1" in *optional*|*Private*) printf -v "$2" %s -;; esac; }\n'
                f"{_SOURCE_INSTALLER_COMMON}")
        proc = self._run_install_func(
            stub + 'm=model u=https://llm.example.com/v1 p="" c=10.0.0.0/24 k=sk-old ca=llm-ca; '
            'prompt_openai_compatible_settings m u p c k ca; echo "c=[$c] k=[$k] ca=[$ca]"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # The key has no clear answer: the generator recovers an empty key from
        # the live Secret, so "-" is kept as typed rather than promising a clear.
        self.assertIn("c=[] k=[-] ca=[]", proc.stdout)

    def test_only_a_recorded_other_provider_drops_the_model_name(self):
        cases = (
            # A model from the environment with no provider recorded is kept.
            ("openai_compatible qwen false ''", "[qwen]"),
            # A model pinned for another recorded provider is dropped...
            ("openai_compatible gemini-3.7-flash false gemini", "[]"),
            # ...unless --model-default-name was typed this run.
            ("openai_compatible qwen true gemini", "[qwen]"),
            # A re-run of a recorded openai_compatible install keeps its model.
            ("openai_compatible qwen false openai_compatible", "[qwen]"),
            # Other providers are untouched.
            ("gemini gemini-3.7-flash false openai_compatible", "[gemini-3.7-flash]"),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                proc = self._run_install_func(f'echo "[$(openai_compatible_model_for_run {args})]"')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(expected, proc.stdout)

    def test_step_7_validates_openai_compatible_before_the_apply(self):
        # Fail fast means before step 12 builds anything, on both paths that
        # can switch the provider.
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {\n")
        check = text.index("validate_openai_compatible_inputs", text.index('print_step "7. AI Model Provider', main_start))
        self.assertLess(check, text.index('print_step "12. Applying the Install', main_start))
        arm = text.index('        print_step "Saving & Re-applying Configuration State"\n')
        menu_check = text.index("validate_openai_compatible_inputs", arm)
        self.assertLess(menu_check, text.index("save_env_var PROJECT_ID", arm))

    def test_validate_existing_cluster_opt_in_flags_accepts_valid_values(self):
        cmd = 'parse_args --enable-network-policy=true --migrate-node-pools=false; validate_existing_cluster_opt_in_flags'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        cmd2 = 'parse_args --enable-network-policy --migrate-node-pools; validate_existing_cluster_opt_in_flags'
        proc2 = self._run_install_func(cmd2)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        cmd3 = 'validate_existing_cluster_opt_in_flags'
        proc3 = self._run_install_func(cmd3)
        self.assertEqual(proc3.returncode, 0, proc3.stderr)

    def test_default_vertex_location_is_in_scope_for_install_sh(self):
        """install.sh resolves $DEFAULT_VERTEX_LOCATION at its own runtime.

        Both default sites live in run_menu_system/main, which a unit test
        cannot call, so this covers the half that can silently break: whether
        sourcing the helpers actually puts the constant in scope. Under
        `set -u` an unsourced constant would abort rather than expand empty.
        """
        cmd = (
            'source_provisioning_helpers "$PWD" >/dev/null; '
            'echo "LOC=$DEFAULT_VERTEX_LOCATION"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LOC=global", proc.stdout)

    def test_vertex_location_defaults_never_fall_back_to_the_region(self):
        """Every vertex_location default in install.sh uses the shared constant.

        Defaulting the Vertex location to the cluster region is the bug: the
        vertex_ai default model is not served from DEFAULT_REGION, and on a
        zonal cluster the region variable is not even a valid Vertex location.
        There are two such sites -- the main install path and the --menu
        reconfigure path -- and missing either leaves the broken value reachable.
        """
        defaults = [
            line.strip()
            for line in _INSTALL_SH.read_text().splitlines()
            if re.match(r"^\s*local vertex_location=", line)
        ]
        self.assertEqual(len(defaults), 2, f"unexpected vertex_location sites: {defaults}")
        for line in defaults:
            with self.subTest(line=line):
                self.assertIn("DEFAULT_VERTEX_LOCATION", line)
                self.assertNotIn("$region", line)

    def test_default_image_tag_returns_baked_release_version(self):
        """Verifies default_image_tag prioritizes BAKED_RELEASE_VERSION when defined."""
        cmd = 'BAKED_RELEASE_VERSION="0.2.0"; default_image_tag'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "0.2.0")

    def test_default_image_tag_label_returns_official_release(self):
        """Verifies default_image_tag_label formats baked release version label."""
        cmd = 'BAKED_RELEASE_VERSION="0.2.0"; default_image_tag_label'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "official release 0.2.0")

    def test_default_image_tag_falls_back_to_head_sha(self):
        """Verifies default_image_tag defaults to local HEAD SHA in developer checkouts."""
        cmd = 'BAKED_RELEASE_VERSION=""; default_image_tag'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(
            proc.stdout.strip(),
            r"^([0-9a-f]{40}|[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?)$",
            f"Expected valid 40-character SHA or SemVer tag, got: {proc.stdout.strip()}",
        )

    def _release_line_checkout(self, temp_dir):
        """A kube-agents checkout shaped like a release line: this branch's install.sh
        stamped 0.2.0 and tagged on A, a backport B on top of it, and an unrelated
        commit U, carrying the same stamped script, that descends from neither."""
        repo_path = pathlib.Path(temp_dir)
        git = lambda *args: subprocess.run(["git", *args], cwd=str(repo_path), check=True, capture_output=True, text=True).stdout.strip()

        def stamped_tree():
            (repo_path / "scripts" / "installer").mkdir(parents=True, exist_ok=True)
            (repo_path / "scripts" / "installer" / "installer_common.sh").write_text("# marker\n")
            text = _INSTALL_SH.read_text().replace('BAKED_RELEASE_VERSION=""', 'BAKED_RELEASE_VERSION="0.2.0"', 1)
            (repo_path / "install.sh").write_text(text)

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        git("config", "commit.gpgsign", "false")
        stamped_tree()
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
        stamped_tree()
        (repo_path / "other.txt").write_text("x\n")
        git("add", "-A")
        git("commit", "-q", "-m", "chore: unrelated")
        unrelated = git("rev-parse", "HEAD")
        git("switch", "-q", "release/0.2")
        return repo_path, git, stamp, backport, unrelated

    def _run_fixture_install_func(self, repo_path, func_call):
        """Source the fixture's own stamped install.sh, so BASH_SOURCE names it: the
        checkout's script is the one running, as when an operator runs ./install.sh."""
        setup = f"KUBE_AGENTS_SOURCE_ONLY=true source ./install.sh\n{func_call}\n"
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        return _run_installer_bash(setup, get_isolated_test_env(overrides=overrides), cwd=repo_path)

    def test_a_release_line_checkout_past_its_stamp_defaults_to_its_own_head(self):
        """The backport carries the previous release's baked version, but it is not that
        release: run from it, install.sh defaults the way a main checkout does, to its
        own HEAD, whose images the merge onto the line built, and verification passes on
        that tag. The stamp's own commit still defaults to the release, and an unrelated
        commit with the baked version still defaults to it and is refused as a source
        mismatch."""
        with tempfile.TemporaryDirectory(prefix="release-line-checkout-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)

            past = self._run_fixture_install_func(repo_path, 'default_image_tag "."; echo "label=$(default_image_tag_label ".")"')
            self.assertEqual(past.returncode, 0, past.stderr)
            lines = past.stdout.strip().splitlines()
            self.assertEqual(lines[0], backport)
            self.assertIn("release line 0.2 checkout", lines[1])
            self.assertIn("1 commit(s) past release 0.2.0", lines[1])

            resolved = self._run_fixture_install_func(
                repo_path,
                'tag=""; resolve_effective_image_tag tag "." "" && echo "tag=$tag" && verify_local_source_ref "." "$tag" && echo "verified"',
            )
            self.assertEqual(resolved.returncode, 0, resolved.stdout + resolved.stderr)
            self.assertIn(f"tag={backport}", resolved.stdout)
            self.assertIn("verified", resolved.stdout)
            self.assertNotIn("mismatch", resolved.stdout + resolved.stderr)

            # Asked for the release by name from the backport: refused, and told what the
            # checkout is rather than that it is unrelated.
            named = self._run_fixture_install_func(repo_path, 'verify_local_source_ref "." "0.2.0"')
            self.assertNotEqual(named.returncode, 0)
            self.assertIn("mismatch", named.stdout + named.stderr)
            self.assertIn(f"release line 0.2 at {backport[:7]}, 1 commit(s) past release 0.2.0", named.stdout + named.stderr)
            self.assertIn("with no --image-tag and IMAGE_TAG unset", named.stdout + named.stderr)
            self.assertIn(f"--image-tag {backport}", named.stdout + named.stderr)
            self.assertNotIn("neither that release's commit", named.stdout + named.stderr)

            git("switch", "-q", "--detach", stamp)
            at_stamp = self._run_fixture_install_func(repo_path, 'default_image_tag "."; default_image_tag_label "."')
            self.assertEqual(at_stamp.stdout.strip().splitlines(), ["0.2.0", "official release 0.2.0"])

            git("switch", "-q", "--detach", unrelated)
            off = self._run_fixture_install_func(
                repo_path, 'default_image_tag "."; tag=""; resolve_effective_image_tag tag "." "" && verify_local_source_ref "." "$tag"'
            )
            self.assertEqual(off.stdout.strip().splitlines()[0], "0.2.0")
            self.assertNotEqual(off.returncode, 0)
            self.assertIn("mismatch", off.stdout + off.stderr)
            # Tag present, history complete, own script running: no fetch would change
            # the answer, and the hint does not name one.
            self.assertIn("neither that release's commit nor a descendant of it", off.stdout + off.stderr)
            self.assertNotIn("git fetch", off.stdout + off.stderr)

    def test_a_line_checkout_in_a_release_named_directory_still_defaults_to_its_head(self):
        """The archive-directory rule (step 3) must not hand the release back once the
        checkout is recognised as a line past it: a clone named kube-agents-0.2.0, the
        name the rollback page uses, later moved onto the line, defaults to HEAD."""
        with tempfile.TemporaryDirectory(prefix="release-line-named-") as temp_dir:
            named = pathlib.Path(temp_dir) / "kube-agents-0.2.0"
            named.mkdir()
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(named)
            proc = self._run_fixture_install_func(repo_path, 'default_image_tag "."; default_image_tag_label "."')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = proc.stdout.strip().splitlines()
            self.assertEqual(lines[0], backport)
            self.assertIn("release line 0.2 checkout", lines[1])

    def test_a_line_checkouts_install_sh_run_from_inside_another_checkout_still_defaults_to_its_head(self):
        """The release-line read judges the script's own checkout, which is the tree
        acquire_source_repo installs from, not the working directory: one checkout's
        install.sh invoked by path from inside another kube-agents checkout resolves
        as it would from its own directory, and the source check passes on that tag."""
        with tempfile.TemporaryDirectory(prefix="release-line-elsewhere-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            other = pathlib.Path(temp_dir) / "other-checkout"
            (other / "scripts" / "installer").mkdir(parents=True)
            (other / "scripts" / "installer" / "installer_common.sh").write_text("# marker\n")
            (other / "install.sh").write_text(_INSTALL_SH.read_text())
            setup = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{repo_path}/install.sh"\n'
                'default_image_tag "."; echo "label=$(default_image_tag_label ".")"; '
                f'tag=""; resolve_effective_image_tag tag "." "" && verify_local_source_ref "{repo_path}" "$tag" && echo verified\n'
            )
            proc = _run_installer_bash(setup, get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}), cwd=other)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            lines = proc.stdout.strip().splitlines()
            self.assertEqual(lines[0], backport)
            self.assertIn("release line 0.2 checkout", lines[1])
            self.assertIn("verified", proc.stdout)
            self.assertNotIn("--image-tag and IMAGE_TAG unset", proc.stdout + proc.stderr)

    def test_a_piped_release_installer_keeps_its_release_whatever_checkout_it_resolves_to(self):
        """The baked version belongs to the running script. A release's install.sh that is
        not the checkout's own file (piped, or run from another directory) keeps its release
        as the default even when the checkout it resolves its sources to is a line past that
        release, and the source check then fetches or refuses as before."""
        with tempfile.TemporaryDirectory(prefix="release-line-piped-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            proc = self._run_install_func('BAKED_RELEASE_VERSION="0.2.0"; default_image_tag "."; default_image_tag_label "."', cwd=repo_path)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip().splitlines(), ["0.2.0", "official release 0.2.0"])
            # The refusal that follows says the running script is not this checkout's,
            # not to fetch anything: the tags are here.
            piped = self._run_install_func('BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "." "0.2.0"', cwd=repo_path)
            self.assertNotEqual(piped.returncode, 0)
            self.assertIn("is not this checkout's", piped.stdout + piped.stderr)
            self.assertIn("run its own ./install.sh", piped.stdout + piped.stderr)
            self.assertNotIn("git fetch", piped.stdout + piped.stderr)
            # Tagless but stamped: the piped installer still leads with "run the checkout's
            # own install.sh", naming the fetch that would also be needed, rather than a
            # fetch alone that leaves the piped copy unable to recognise the checkout.
            git("tag", "-d", "0.2.0")
            tagless = self._run_install_func('BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "." "0.2.0"', cwd=repo_path)
            self.assertNotEqual(tagless.returncode, 0)
            self.assertIn("run its own ./install.sh", tagless.stdout + tagless.stderr)
            self.assertIn("once you fetch the tags (git fetch --tags)", tagless.stdout + tagless.stderr)
            # Standing in a checkout that lacks the tag and the stamp, the piped installer's
            # refusal does not tell the operator their checkout's scripts carry the release.
            (repo_path / "install.sh").write_text(_INSTALL_SH.read_text())
            refused = self._run_install_func('BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "." "0.2.0"', cwd=repo_path)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("is not present in the current checkout", refused.stdout + refused.stderr)
            self.assertNotIn("release line", refused.stdout + refused.stderr)
            self.assertNotIn("git fetch --tags", refused.stdout + refused.stderr)

    def test_a_line_checkout_without_the_release_tag_is_refused_and_told_to_fetch_it(self):
        """Without the tag the shape cannot be recognised, so the baked default and the
        refusal stand; the refusal says why and what to do."""
        with tempfile.TemporaryDirectory(prefix="release-line-tagless-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            git("tag", "-d", "0.2.0")
            proc = self._run_fixture_install_func(
                repo_path, 'default_image_tag "."; tag=""; resolve_effective_image_tag tag "." "" && verify_local_source_ref "." "$tag"'
            )
            self.assertEqual(proc.stdout.strip().splitlines()[0], "0.2.0")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("git fetch --tags", proc.stdout + proc.stderr)
            self.assertNotIn("--unshallow", proc.stdout + proc.stderr)
            self.assertIn(f"--image-tag {backport}", proc.stdout + proc.stderr)

    def test_a_shallow_line_clone_is_told_to_unshallow_and_is_recognised_once_it_does(self):
        """`git fetch --tags` alone does not mend a --depth 1 clone of the line: the tag
        arrives but HEAD's parents stay behind the graft, so the ancestry walk fails and
        the run lands in the mismatch refusal. That refusal names the shallow history;
        after `git fetch --unshallow` the checkout is recognised."""
        with tempfile.TemporaryDirectory(prefix="release-line-shallow-") as temp_dir:
            repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
            shallow = pathlib.Path(temp_dir) / "shallow"
            subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "release/0.2", f"file://{repo_path}", str(shallow)], check=True)
            sgit = lambda *args: subprocess.run(["git", *args], cwd=str(shallow), check=True, capture_output=True, text=True).stdout.strip()
            probe = 'default_image_tag "."; tag=""; resolve_effective_image_tag tag "." "" && verify_local_source_ref "." "$tag"'

            tagless = self._run_fixture_install_func(shallow, probe)
            self.assertNotEqual(tagless.returncode, 0)
            self.assertIn("git fetch --tags", tagless.stdout + tagless.stderr)
            self.assertIn("git fetch --unshallow", tagless.stdout + tagless.stderr)

            sgit("fetch", "-q", "--tags", "origin")
            self.assertEqual(sgit("rev-parse", "--is-shallow-repository"), "true")
            tagged = self._run_fixture_install_func(shallow, probe)
            self.assertNotEqual(tagged.returncode, 0)
            self.assertIn("Source/image version mismatch", tagged.stdout + tagged.stderr)
            self.assertIn("git fetch --unshallow", tagged.stdout + tagged.stderr)
            self.assertNotIn("git fetch --tags", tagged.stdout + tagged.stderr)

            sgit("fetch", "-q", "--unshallow", "origin")
            deep = self._run_fixture_install_func(shallow, 'default_image_tag "."; verify_local_source_ref "." "$(default_image_tag ".")" && echo verified')
            self.assertEqual(deep.returncode, 0, deep.stdout + deep.stderr)
            self.assertEqual(deep.stdout.strip().splitlines()[0], backport)
            self.assertIn("verified", deep.stdout)

            # A shallow clone deep enough to hold the release is recognised, and asked
            # for the release by name it is told what it is, not to unshallow.
            enough = pathlib.Path(temp_dir) / "deep-enough"
            subprocess.run(["git", "clone", "-q", "--depth", "2", "--branch", "release/0.2", f"file://{repo_path}", str(enough)], check=True)
            subprocess.run(["git", "fetch", "-q", "--tags", "origin"], cwd=str(enough), check=True)
            self.assertEqual(subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=str(enough), capture_output=True, text=True).stdout.strip(), "true")
            recognised = self._run_fixture_install_func(enough, 'default_image_tag "."')
            self.assertEqual(recognised.stdout.strip(), backport)
            by_name = self._run_fixture_install_func(enough, 'verify_local_source_ref "." "0.2.0"')
            self.assertNotEqual(by_name.returncode, 0)
            self.assertIn("release line 0.2 at", by_name.stdout + by_name.stderr)
            self.assertNotIn("--unshallow", by_name.stdout + by_name.stderr)

    def test_the_stamp_line_is_read_with_the_same_grammar_as_upgrade_sh(self):
        """release_version_of_source_tree strips quotes and whitespace; install.sh reads the
        tree's stamp the same way, so one tree is a line checkout to both front doors."""
        for spelling in ("BAKED_RELEASE_VERSION='0.2.0'", 'BAKED_RELEASE_VERSION="0.2.0" ', "BAKED_RELEASE_VERSION=0.2.0"):
            with self.subTest(spelling=spelling), tempfile.TemporaryDirectory(prefix="release-line-grammar-") as temp_dir:
                repo_path, git, stamp, backport, unrelated = self._release_line_checkout(temp_dir)
                text = (repo_path / "install.sh").read_text().replace('BAKED_RELEASE_VERSION="0.2.0"', spelling, 1)
                (repo_path / "install.sh").write_text(text)
                git("commit", "-q", "-am", "chore: respell the stamp")
                head = git("rev-parse", "HEAD")
                proc = self._run_fixture_install_func(repo_path, 'default_image_tag "."')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), head)

    def test_default_image_tag_resolves_semver_when_multiple_tags_present(self):
        """Verifies default_image_tag prefers numeric SemVer tag over rc_*_validated tags on the same commit."""
        temp_dir, repo_dir, git = create_mock_git_repo()
        try:
            # Add installer_common.sh so repo is recognized as kube-agents
            scripts_dir = pathlib.Path(repo_dir) / "scripts" / "installer"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            (scripts_dir / "installer_common.sh").write_text("# mock installer_common.sh\n")
            git("add", "scripts/installer/installer_common.sh")
            git("commit", "-m", "chore: add installer_common.sh")

            # Apply both an rc_* tag and a 0.2.0 GA tag on the same commit
            git("tag", "rc_20260827_validated")
            git("tag", "0.2.0")

            cmd = 'BAKED_RELEASE_VERSION=""; default_image_tag'
            proc = self._run_install_func(cmd, cwd=repo_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "0.2.0")
        finally:
            temp_dir.cleanup()

    def test_default_image_tag_extracts_version_from_archive_directory(self):
        """Verifies default_image_tag resolves version from unpacked archive directory name."""
        import tempfile
        with tempfile.TemporaryDirectory(prefix="archive-test-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.2.0"
            archive_dir.mkdir(parents=True)
            scripts_dir = archive_dir / "scripts" / "installer"
            scripts_dir.mkdir(parents=True)
            (scripts_dir / "installer_common.sh").write_text("# mock installer_common.sh\n")

            cmd = 'BAKED_RELEASE_VERSION=""; default_image_tag'
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "0.2.0")

    def test_resolve_effective_image_tag_adopts_baked_release_without_prompt(self):
        """Verifies resolve_effective_image_tag adopts baked release version without prompting."""
        cmd = 'BAKED_RELEASE_VERSION="0.4.0"; resolve_effective_image_tag tag "." ""; echo "TAG=$tag"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TAG=0.4.0", proc.stdout)
        self.assertIn("Using container image tag (official release 0.4.0)", proc.stdout)

    def test_resolve_effective_image_tag_preserves_explicit_requested_tag(self):
        """Verifies resolve_effective_image_tag honors explicitly passed tag over default."""
        cmd = 'BAKED_RELEASE_VERSION="0.4.0"; resolve_effective_image_tag tag "." "0.3.0"; echo "TAG=$tag"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TAG=0.3.0", proc.stdout)

    def test_resolve_effective_image_tag_rejects_invalid_requested_tag(self):
        """Verifies resolve_effective_image_tag validates explicit tag and rejects mutable ref cleanly."""
        cmd = 'resolve_effective_image_tag tag "." "latest" || rc=$?; echo "RC=${rc:-0} TAG=$tag"'
        proc = self._run_install_func(cmd)
        self.assertIn("RC=1 TAG=", proc.stdout)
        self.assertIn("Mutable image/source ref 'latest' is not supported", proc.stdout)

    def test_resolve_effective_image_tag_fails_when_non_interactive_and_no_default(self):
        """Verifies resolve_effective_image_tag errors when non-interactive and no default tag exists."""
        with tempfile.TemporaryDirectory() as empty_dir:
            cmd = f'BAKED_RELEASE_VERSION=""; PARAM_NON_INTERACTIVE="true"; resolve_effective_image_tag tag "{empty_dir}" ""'
            proc = self._run_install_func(cmd)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--image-tag is required", proc.stdout)

    def test_resolve_effective_image_tag_fails_headless_without_tty_and_no_default(self):
        """Verifies resolve_effective_image_tag errors cleanly in headless environments without TTY."""
        with tempfile.TemporaryDirectory() as empty_dir:
            cmd = f'BAKED_RELEASE_VERSION=""; PARAM_NON_INTERACTIVE="false"; has_controlling_tty() {{ return 1; }}; resolve_effective_image_tag tag "{empty_dir}" "" || rc=$?; echo "RC=$rc TAG=$tag"'
            proc = self._run_install_func(cmd)
            self.assertIn("RC=1 TAG=", proc.stdout)
            self.assertIn("--image-tag is required", proc.stdout)

    def test_resolve_effective_image_tag_resolves_from_external_cwd(self):
        """Verifies resolve_effective_image_tag discovers repo root even when cwd is external."""
        with tempfile.TemporaryDirectory() as outside_dir:
            cmd = 'BAKED_RELEASE_VERSION=""; resolve_effective_image_tag tag "" ""; echo "TAG=$tag"'
            proc = self._run_install_func(cmd, cwd=outside_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(
                proc.stdout.strip(),
                r"TAG=([0-9a-fA-F]{40}|[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?)$",
            )

    def test_resolve_effective_image_tag_discovers_home_kube_agents_repo(self):
        """Verifies resolve_effective_image_tag adopts tag from HOME/kube-agents when standalone."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = pathlib.Path(temp_dir)
            home_dir = temp_path / "home"
            repo_dir = home_dir / "kube-agents"
            scripts_dir = repo_dir / "scripts" / "installer"
            scripts_dir.mkdir(parents=True)
            (scripts_dir / "installer_common.sh").write_text("# marker\n")

            subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
            (repo_dir / "file.txt").write_text("initial\n")
            subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True)
            subprocess.run(["git", "tag", "0.4.0"], cwd=str(repo_dir), check=True)

            outside_dir = temp_path / "outside"
            outside_dir.mkdir()
            isolated_install_sh = outside_dir / "install.sh"
            isolated_install_sh.write_text(_INSTALL_SH.read_text())

            cmd = 'BAKED_RELEASE_VERSION=""; resolve_effective_image_tag tag "." ""; echo "TAG=$tag"'
            setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{isolated_install_sh}"
{cmd}
"""
            full_env = get_isolated_test_env(overrides={"HOME": str(home_dir), "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)})
            proc = subprocess.run(
                ["bash", "-c", setup],
                capture_output=True,
                text=True,
                env=full_env,
                cwd=str(outside_dir),
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stderr}")
            self.assertIn("TAG=0.4.0", proc.stdout)
            self.assertIn("Using container image tag (release tag 0.4.0)", proc.stdout)

    def test_resolve_effective_image_tag_prompts_and_retries_on_invalid_ref(self):
        """Verifies resolve_effective_image_tag prompts interactively and loops until valid ref is entered."""
        with tempfile.TemporaryDirectory() as empty_dir:
            count_file = pathlib.Path(empty_dir) / "calls.txt"
            cmd = (
                'BAKED_RELEASE_VERSION=""; PARAM_NON_INTERACTIVE="false"; '
                'has_controlling_tty() { return 0; }; '
                f'CALL_FILE="{count_file}"; '
                'prompt_read() { '
                '  echo 1 >> "$CALL_FILE"; '
                '  local count; count="$(wc -l < "$CALL_FILE" | tr -d "[:space:]")"; '
                '  if [ "$count" -eq 1 ]; then printf -v "$2" "%s" "invalid_tag"; '
                '  else printf -v "$2" "%s" "0.4.0"; fi; '
                '}; '
                f'resolve_effective_image_tag tag "{empty_dir}" ""; '
                'echo "TAG=$tag CALLS=$(wc -l < "$CALL_FILE" | tr -d "[:space:]")"'
            )
            proc = self._run_install_func(cmd)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("TAG=0.4.0 CALLS=2", proc.stdout)
            self.assertIn("Image/source ref must be a full 40-character commit SHA", proc.stdout)

    def test_resolve_effective_image_tag_does_not_fire_err_trap_or_clobber_report(self):
        """Verifies failure in resolve_effective_image_tag does not trigger ERR trap or overwrite install report."""
        with tempfile.TemporaryDirectory() as temp_dir:
            report_file = pathlib.Path(temp_dir) / "install-report.json"
            report_file.write_text('{"status": "PREVIOUS_SUCCESS"}\n')
            cmd = f'''
set -Eeuo pipefail
REPORT_FILE="{report_file}"
write_json_report() {{
  echo "{{\\"status\\": \\"$1\\"}}" > "$REPORT_FILE"
}}
on_error() {{
  echo "INTERNAL_ERR_TRAP_FIRED" >&2
  write_json_report "FAILED"
}}
trap 'on_error' ERR
BAKED_RELEASE_VERSION=""
PARAM_NON_INTERACTIVE="true"
local_tag=""
resolve_effective_image_tag local_tag "{temp_dir}" "" || rc=$?
echo "RC=$rc"
'''
            proc = self._run_install_func(cmd)
            self.assertIn("RC=1", proc.stdout)
            self.assertNotIn("INTERNAL_ERR_TRAP_FIRED", proc.stderr)
            self.assertIn("--image-tag is required", proc.stdout)
            self.assertEqual(report_file.read_text(), '{"status": "PREVIOUS_SUCCESS"}\n')

    def test_run_menu_system_binds_param_image_tag_to_save_and_apply(self):
        """Verifies run_menu_system passes PARAM_IMAGE_TAG into option 6 (Save & Apply)."""
        cmd = """
has_controlling_tty() { return 0; }
prompt_menu() {
  local var="${!#}"
  printf -v "$var" "%s" "6"
}
verify_local_source_ref() {
  echo "VERIFIED_IMAGE_TAG=$2"
  exit 0
}
# The panel reads gVisor from the live install when install.env is silent
# (resolve_existing_install_gvisor), and it sources installer_common.sh
# itself, so a function stub would be overwritten. An explicit value wins
# and keeps that read off the gcloud on PATH (#5893's guard).
export ENABLE_GVISOR="false"
PROJECT_ID="test-project"
PARAM_IMAGE_TAG="0.4.0"
run_menu_system "."
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stderr}")
        self.assertIn("VERIFIED_IMAGE_TAG=0.4.0", proc.stdout)

    def test_run_menu_system_derives_chat_sub_name_on_save_and_apply(self):
        """Verifies run_menu_system derives CHAT_SUB_NAME from custom topic when saving."""
        cmd = """
has_controlling_tty() { return 0; }
prompt_menu() {
  local var="${!#}"
  printf -v "$var" "%s" "6"
}
resolve_effective_image_tag() { return 0; }
validate_immutable_ref() { return 0; }
verify_local_source_ref() { return 0; }
print_success() {
  if [[ "$1" == *"Updated configuration saved to"* ]]; then
    exit 0
  fi
}
tf_state_chat_subscription_name() { return 0; }
gcloud() { return 1; }

PROJECT_ID="test-project"
GOOGLE_CHAT_ENABLED="true"
CHAT_TOPIC_NAME="custom-topic"
export ENABLE_GVISOR="false"
run_menu_system "."
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stderr}")
        env_content = self._empty_install_env.read_text()
        self.assertIn("CHAT_SUB_NAME=custom-topic-sub", env_content)

    def test_run_menu_system_recovers_chat_sub_name_from_state_on_save_and_apply(self):
        """Verifies run_menu_system recovers existing subscription from state when saving."""
        cmd = """
has_controlling_tty() { return 0; }
prompt_menu() {
  local var="${!#}"
  printf -v "$var" "%s" "6"
}
resolve_effective_image_tag() { return 0; }
validate_immutable_ref() { return 0; }
verify_local_source_ref() { return 0; }
print_success() {
  if [[ "$1" == *"Updated configuration saved to"* ]]; then
    exit 0
  fi
}
gcloud() {
  if [ "$1" = "storage" ] && [ "$2" = "cat" ]; then
    cat <<'EOF'
{
  "resources": [
    {
      "mode": "managed",
      "type": "google_pubsub_subscription",
      "name": "chat_events",
      "instances": [
        {
          "attributes": {
            "name": "managed-state-sub"
          }
        }
      ]
    }
  ]
}
EOF
    return 0
  fi
  return 1
}

PROJECT_ID="test-project"
GOOGLE_CHAT_ENABLED="true"
CHAT_TOPIC_NAME="custom-topic"
export ENABLE_GVISOR="false"
run_menu_system "."
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stderr}")
        env_content = self._empty_install_env.read_text()
        self.assertIn("CHAT_SUB_NAME=managed-state-sub", env_content)

    def test_run_menu_system_rederives_when_recorded_sub_equals_default_and_state_empty(self):
        """Verifies run_menu_system re-derives custom-topic subscription if recorded sub is default and state is empty."""
        cmd = """
has_controlling_tty() { return 0; }
prompt_menu() {
  local var="${!#}"
  printf -v "$var" "%s" "6"
}
resolve_effective_image_tag() { return 0; }
validate_immutable_ref() { return 0; }
verify_local_source_ref() { return 0; }
print_success() {
  if [[ "$1" == *"Updated configuration saved to"* ]]; then
    exit 0
  fi
}
tf_state_chat_subscription_name() { return 0; }
gcloud() { return 1; }

PROJECT_ID="test-project"
GOOGLE_CHAT_ENABLED="true"
CHAT_TOPIC_NAME="custom-topic"
CHAT_SUB_NAME="platform-agent-chat-events-sub"
export ENABLE_GVISOR="false"
run_menu_system "."
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, f"Failed: {proc.stderr}")
        env_content = self._empty_install_env.read_text()
        self.assertIn("CHAT_SUB_NAME=custom-topic-sub", env_content)

    def test_verify_local_source_ref_accepts_baked_release_in_non_git_dir(self):
        """Verifies verify_local_source_ref succeeds for unpacked release archive without Git repository."""
        with tempfile.TemporaryDirectory(prefix="unpacked-release-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.2.0"
            archive_dir.mkdir(parents=True)

            cmd = f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{archive_dir}" "0.2.0"'
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Verified install sources match baked official release 0.2.0", proc.stdout)

    def test_verify_local_source_ref_accepts_release_bundle_marker_in_non_git_dir(self):
        """Verifies verify_local_source_ref logs bundle provenance attribution when .release-bundle matches baked version."""
        with tempfile.TemporaryDirectory(prefix="unpacked-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
            create_mock_release_bundle_marker(archive_dir)

            cmd = f'BAKED_RELEASE_VERSION="{MOCK_RELEASE_BUNDLE_VERSION}"; verify_local_source_ref "{archive_dir}" "{MOCK_RELEASE_BUNDLE_VERSION}"'
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"Verified install sources match official release bundle {MOCK_RELEASE_BUNDLE_VERSION}", proc.stdout)

    def test_verify_local_source_ref_rejects_unbaked_release_bundle_marker_without_override(self):
        """Verifies .release-bundle marker cannot bypass unversioned source directory rejection when baked version is empty."""
        with tempfile.TemporaryDirectory(prefix="unpacked-unbaked-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / f"kube-agents-{MOCK_RELEASE_BUNDLE_VERSION}"
            create_mock_release_bundle_marker(archive_dir)

            cmd = f'BAKED_RELEASE_VERSION=""; verify_local_source_ref "{archive_dir}" "{MOCK_RELEASE_BUNDLE_VERSION}"'
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Refusing to provision from an unversioned source directory", proc.stdout)

    def test_verify_local_source_ref_rejects_a_bundle_of_another_release(self):
        """A piped release script carries its own baked version wherever it runs.

        Standing in an unpacked 0.5.0 bundle and piping the 0.6.0 one-liner used
        to fall through matches_release_bundle_ref into "match baked official
        release 0.6.0", and then applied the old tree's Terraform and charts at
        the new tag. The directory says which release it is; that wins.
        """
        with tempfile.TemporaryDirectory(prefix="unpacked-older-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            create_mock_release_bundle_marker(archive_dir, version="0.5.0")

            cmd = (
                'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=false '
                f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            )
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertIn("--allow-unverified-source", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

            # Both lenient modes downgrade the mismatch to a warning and never claim Verified.
            for flag_assign in (
                "PARAM_DRY_RUN=true PARAM_ALLOW_UNVERIFIED_SOURCE=false",
                "PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=true",
            ):
                with self.subTest(flag=flag_assign):
                    lenient_cmd = (
                        f'{flag_assign} BAKED_RELEASE_VERSION="0.6.0"; '
                        f'verify_local_source_ref "{archive_dir}" "0.6.0"'
                    )
                    lenient_proc = self._run_install_func(lenient_cmd, cwd=archive_dir)
                    self.assertEqual(lenient_proc.returncode, 0, lenient_proc.stdout + lenient_proc.stderr)
                    self.assertIn("is release '0.5.0', not '0.6.0'", lenient_proc.stdout)
                    self.assertNotIn("Verified", lenient_proc.stdout)

    def test_verify_local_source_ref_rejects_a_tag_only_bundle_of_another_release(self):
        """A mismatched .release-bundle carrying only tag= must also be refused."""
        with tempfile.TemporaryDirectory(prefix="tag-only-older-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / ".release-bundle").write_text("name=kube-agents\ntag=0.5.0\n")

            cmd = (
                'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=false '
                f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            )
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_verify_local_source_ref_rejects_a_stale_tree_carrying_no_marker(self):
        """A bundle without .release-bundle still carries its stamped root scripts."""
        with tempfile.TemporaryDirectory(prefix="unmarked-older-tree-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / "install.sh").write_text('#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n')

            cmd = (
                'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=false '
                f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            )
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_verify_local_source_ref_rejects_a_tree_whose_own_install_sh_was_replaced(self):
        """The stamp cannot be read from install.sh first.

        `curl -o install.sh …/0.6.0/install.sh && ./install.sh` inside an
        unpacked 0.5.0 tree overwrites install.sh; upgrade.sh and uninstall.sh
        stay at 0.5.0 and must answer for the tree.
        """
        with tempfile.TemporaryDirectory(prefix="overwritten-install-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            for sibling in ("upgrade.sh", "uninstall.sh"):
                (archive_dir / sibling).write_text(
                    '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n'
                )
            (archive_dir / "install.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.6.0"\n'
            )

            cmd = (
                'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=false '
                f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            )
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_release_version_of_source_tree_skips_an_unstamped_sibling(self):
        """An empty BAKED_RELEASE_VERSION is the plain repository content, not an answer."""
        with tempfile.TemporaryDirectory(prefix="partly-stamped-tree-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / "upgrade.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION=""\n'
            )
            (archive_dir / "uninstall.sh").write_text(
                '#!/usr/bin/env bash\nBAKED_RELEASE_VERSION="0.5.0"\n'
            )

            cmd = f'release_version_of_source_tree "{archive_dir}"'
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "0.5.0")

    def test_verify_local_source_ref_accepts_a_marker_that_names_only_the_tag(self):
        """deploy/release-versioning.md promises a match on version *or* tag."""
        with tempfile.TemporaryDirectory(prefix="tag-only-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.6.0"
            archive_dir.mkdir(parents=True)
            (archive_dir / ".release-bundle").write_text("name=kube-agents\ntag=0.6.0\n")

            cmd = (
                'PARAM_DRY_RUN=false PARAM_ALLOW_UNVERIFIED_SOURCE=false '
                f'BAKED_RELEASE_VERSION="0.6.0"; verify_local_source_ref "{archive_dir}" "0.6.0"'
            )
            proc = self._run_install_func(cmd, cwd=archive_dir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Verified install sources match official release bundle 0.6.0", proc.stdout)

    def test_piped_install_sh_inside_older_unpacked_bundle_fails_acquire_source_repo(self):
        """Piping a newer stamped install.sh via stdin inside an older unpacked bundle fails loudly."""
        with tempfile.TemporaryDirectory(prefix="piped-in-older-bundle-") as outer_dir:
            archive_dir = pathlib.Path(outer_dir) / "kube-agents-0.5.0"
            (archive_dir / "scripts" / "installer").mkdir(parents=True)
            (archive_dir / "scripts" / "installer" / "installer_common.sh").write_text("# stub\n")
            create_mock_release_bundle_marker(archive_dir, version="0.5.0")

            stamped = _INSTALL_SH.read_text().replace(
                'BAKED_RELEASE_VERSION=""', 'BAKED_RELEASE_VERSION="0.6.0"', 1
            )
            script = stamped + '\nrepo_dir=""\nacquire_source_repo repo_dir "0.6.0"\n'
            proc = subprocess.run(
                ["bash"],
                input=script,
                capture_output=True,
                text=True,
                start_new_session=True,
                timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
                env=get_isolated_test_env(
                    overrides={
                        "KUBE_AGENTS_SOURCE_ONLY": "true",
                        "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
                    },
                    absent=_LENIENT_SOURCE_ENV_KEYS,
                ),
                cwd=str(archive_dir),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("it is release '0.5.0', not '0.6.0'", proc.stdout)
            self.assertNotIn("Verified", proc.stdout)

    def test_verify_local_source_ref_in_git_worktree_enforces_git_alignment_even_with_baked_version(self):
        """Verifies verify_local_source_ref strictly runs Git alignment in real Git checkouts even with baked version."""
        with tempfile.TemporaryDirectory(prefix="git-repo-") as repo_dir:
            repo_path = pathlib.Path(repo_dir)
            subprocess.run(["git", "init"], cwd=str(repo_path), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_path), check=True)
            (repo_path / "file.txt").write_text("initial\n")
            subprocess.run(["git", "add", "file.txt"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_path), check=True)
            subprocess.run(["git", "tag", "0.2.0"], cwd=str(repo_path), check=True)

            # Add an uncommitted modification to make working tree dirty
            (repo_path / "file.txt").write_text("dirty uncommitted change\n")

            cmd = f'BAKED_RELEASE_VERSION="0.2.0"; verify_local_source_ref "{repo_path}" "0.2.0"'
            proc = self._run_install_func(cmd, cwd=repo_path)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("dirty checkout", proc.stdout)

    def test_gvisor_defaults_to_on(self):
        """The agent runs model-authored commands; the sandbox is the default."""
        proc = self._run_install_func('echo "GVISOR=$PARAM_ENABLE_GVISOR"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("GVISOR=true", proc.stdout)

    def test_parse_args_keeps_an_empty_gvisor_value_empty(self):
        """`--enable-gvisor=` must reach main's validator rather than read as a default.

        main uses ${PARAM_ENABLE_GVISOR-true} for exactly this: parse_args
        leaves the empty string in place, the `:-` form would silently
        substitute it back to the default, and the validator rejects it.

        flag_bool_value has to preserve this too: the bare `--enable-gvisor`
        form yields true, and only the `=` form with nothing after it is empty.
        """
        cmd = 'parse_args --enable-gvisor=; echo "GVISOR=[$PARAM_ENABLE_GVISOR]"'
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("GVISOR=[]", proc.stdout)

    def test_prompt_menu_defaults_to_the_first_option(self):
        """The premise the gVisor prompt's ordering rests on.

        main lists the incoming value as option 1 and treats option 2 as "the
        other one", so that answering the prompt with nothing confirms what
        `--enable-gvisor` asked for and the `(Default)` label matches what that
        produces. It holds only while prompt_menu resolves an unanswered
        prompt to option 1; if that moves, the prompt starts inverting the
        caller's choice in silence.

        With no controlling TTY this takes prompt_read's auto-select branch
        rather than a literal empty line, but both resolve through the same
        default_val="1" that prompt_menu passes.
        """
        cmd = (
            'gvisor_choice=""; prompt_menu "Pick" "first" "second" gvisor_choice; '
            'echo "CHOICE=$gvisor_choice"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("CHOICE=1", proc.stdout)

    def test_prompt_menu_stores_the_answer_as_canonical_digits(self):
        """"04" is within bounds, and callers compare the stored answer as a
        string: the forge menu's `case` would read "04" as github.com rather
        than "Nowhere yet", and every `[ "$choice" = "2" ]` over a menu
        answer has the same hole."""
        cmd = (
            'has_controlling_tty() { return 1; }; prompt_read() { printf -v "$2" %s "04"; }; '
            'menu_choice=""; prompt_menu "Pick" "a" "b" "c" "d" menu_choice >/dev/null; echo "CHOICE=[$menu_choice]"'
        )
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("CHOICE=[4]", proc.stdout)

    def _run_with_kubectl_stub(self, func_call, kubectl_script, env=None):
        """Run `func_call` with a stub `kubectl` on PATH.

        `@COUNTER@` in either string becomes a scratch file private to this
        run, for a stub that has to answer differently on each call.

        The poll interval is flattened after sourcing rather than through the
        environment: install.sh assigns it outright, the way it does every
        other timing constant, so only a post-source assignment takes.
        """
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            counter = str(pathlib.Path(tmp) / "calls")
            kubectl = bin_dir / "kubectl"
            kubectl.write_text(
                "#!/usr/bin/env bash\n" + kubectl_script.replace("@COUNTER@", counter) + "\n"
            )
            kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
            return self._run_install_func(
                "DEPLOYMENT_POLL_INTERVAL_SECS=0\n" + func_call.replace("@COUNTER@", counter),
                env=env,
                bin_dir=str(bin_dir),
            )

    def test_wait_for_deployment_object_returns_once_it_exists(self):
        proc = self._run_with_kubectl_stub(
            'rc=0; wait_for_deployment_object dep ns 0 || rc=$?; echo "RC=$rc"',
            "exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)

    def test_wait_for_deployment_object_waits_for_a_late_deployment(self):
        """The reason the health check waits rather than asking once.

        The operator writes the agent Deployment after the apply returns, and
        later still when it has a RuntimeClass to resolve first, so a single
        unretried `kubectl get` reports a Deployment that is merely late as one
        that was never created.
        """
        stub = (
            'n=$(cat @COUNTER@ 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > @COUNTER@; '
            '[ "$n" -ge 3 ] && exit 0; exit 1'
        )
        proc = self._run_with_kubectl_stub(
            'rc=0; wait_for_deployment_object dep ns 30 || rc=$?; '
            'echo "RC=$rc TRIES=$(cat @COUNTER@)"',
            stub,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0 TRIES=3", proc.stdout)

    def test_wait_for_deployment_object_gives_up_after_the_budget(self):
        """A Deployment that is never coming still has to end the run."""
        proc = self._run_with_kubectl_stub(
            'rc=0; wait_for_deployment_object dep ns 0 || rc=$?; echo "RC=$rc"',
            "exit 1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=1", proc.stdout)

    def test_wait_for_deployment_object_passes_context(self):
        """Context argument must be forwarded as --context to kubectl."""
        stub = 'case "$*" in *"--context my-ctx"*) exit 0 ;; *) exit 1 ;; esac'
        proc = self._run_with_kubectl_stub(
            'rc=0; wait_for_deployment_object dep ns 0 my-ctx || rc=$?; echo "RC=$rc"',
            stub,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)

    def test_wait_for_rollout_passes_context(self):
        """Context argument must be forwarded as --context to kubectl rollout."""
        stub = 'case "$*" in *"--context my-ctx"*) exit 0 ;; *) exit 1 ;; esac'
        proc = self._run_with_kubectl_stub(
            'rc=0; wait_for_rollout dep ns 0 my-ctx || rc=$?; echo "RC=$rc"',
            stub,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)

    # A kubectl for settle_managed_otel_discovery: it logs every call, answers
    # the collector Service lookup with SVC_RC, and reports the PlatformAgent's
    # telemetry source as BEFORE until the operator is restarted and AFTER
    # from then on.
    _OTEL_SETTLE_STUB = (
        'echo "$*" >> @COUNTER@\n'
        'case "$*" in\n'
        '  "get service"*) exit SVC_RC ;;\n'
        '  "get platformagent"*)\n'
        '    if grep -q "^rollout restart" @COUNTER@; then echo "AFTER"; else echo "BEFORE"; fi ;;\n'
        'esac\n'
        'exit 0'
    )

    def _run_otel_settle(self, before, after, svc_rc=0, prelude=""):
        stub = (
            self._OTEL_SETTLE_STUB.replace("SVC_RC", str(svc_rc))
            .replace("BEFORE", before)
            .replace("AFTER", after)
        )
        return self._run_with_kubectl_stub(
            # main() has loaded installer_common.sh, which names the operator's
            # Deployment, by the time it reaches this step.
            "KUBE_AGENTS_OPERATOR_DEPLOYMENT=kube-agents-controller-manager\n"
            f"{prelude}rc=0; settle_managed_otel_discovery ns my-ctx || rc=$?; "
            'echo "RC=$rc"; echo "CALLS:"; cat @COUNTER@',
            stub,
        )

    def test_otel_settle_restarts_the_operator_when_the_agent_recorded_no_collector(self):
        """The race behind the dropped chat reply.

        The scope is set after the apply, so the operator has already cached
        "no collector" and would otherwise restart the agent minutes after the
        install reports done. The restart happens here instead, and the wait
        ends only once the PlatformAgent stops reporting None.
        """
        proc = self._run_otel_settle("None", "Discovered")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn(
            "get service opentelemetry-collector -n gke-managed-otel --context my-ctx", proc.stdout
        )
        self.assertIn(
            "rollout restart deployment/kube-agents-controller-manager -n ns --context my-ctx",
            proc.stdout,
        )
        self.assertIn("wired to the managed OpenTelemetry collector", proc.stdout)

    def test_otel_settle_leaves_the_operator_alone_when_there_is_nothing_to_pick_up(self):
        """An explicit endpoint, discovery off, or a collector already found."""
        for source in ("Discovered", "Spec", "Default"):
            with self.subTest(source=source):
                proc = self._run_otel_settle(source, source)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("RC=0", proc.stdout)
                self.assertNotIn("rollout restart", proc.stdout)
                self.assertNotIn("Could not read", proc.stdout + proc.stderr)

    def test_otel_settle_says_so_when_the_status_cannot_be_read(self):
        """An empty read is not "nothing to pick up": no restart, but a warning."""
        proc = self._run_otel_settle("", "", prelude="OTLP_SOURCE_READ_TIMEOUT_SECS=0\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertNotIn("rollout restart", proc.stdout)
        self.assertIn("Could not read the PlatformAgent's telemetry status", proc.stdout + proc.stderr)

    def test_otel_settle_retries_an_empty_status_read_before_giving_up(self):
        """One failed read must not skip the restart: the second read here
        answers None, and the operator is restarted on it."""
        stub = (
            'echo "$*" >> @COUNTER@\n'
            'case "$*" in\n'
            '  "get platformagent"*)\n'
            '    if grep -q "^rollout restart" @COUNTER@; then echo Discovered\n'
            '    elif [ "$(grep -c "^get platformagent" @COUNTER@)" -ge 2 ]; then echo None; fi ;;\n'
            'esac\n'
            'exit 0'
        )
        proc = self._run_with_kubectl_stub(
            "KUBE_AGENTS_OPERATOR_DEPLOYMENT=kube-agents-controller-manager\n"
            'rc=0; settle_managed_otel_discovery ns my-ctx || rc=$?; echo "RC=$rc"; cat @COUNTER@',
            stub,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("rollout restart deployment/kube-agents-controller-manager", proc.stdout)
        self.assertNotIn("Could not read", proc.stdout + proc.stderr)

    def test_otel_settle_does_not_take_a_failed_read_for_a_settled_agent(self):
        """After the restart an empty status is a read that failed, so the wait
        runs out its budget instead of announcing a collector nobody observed."""
        proc = self._run_otel_settle(
            "None", "", prelude="OTEL_DISCOVERY_SETTLE_TIMEOUT_SECS=0\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("did not record the collector within 0s", proc.stdout + proc.stderr)
        self.assertNotIn("wired to the managed OpenTelemetry collector", proc.stdout)

    def test_main_settles_otel_discovery_after_a_set_scope_and_before_the_rollout_checks(self):
        """The wiring the functions' own tests cannot see.

        The step runs only after a scope update that took, so an existing
        cluster never has its operator restarted, and it runs before the
        rollout loop, which is what waits out the gateway restart it causes.
        """
        source = _INSTALL_SH.read_text()
        main = source[source.index("\nmain() {") :]
        set_scope = main.index(
            '    if apply_managed_otel_scope "$project_id" "$cluster_name" "$region"; then\n'
            "      otel_scope_set=true\n"
        )
        settle = main.index(
            '  if [ "$otel_scope_set" = "true" ]; then\n'
            '    settle_managed_otel_discovery "$namespace" "$expected_ctx"\n'
        )
        rollouts = main.index("  local slow_rollouts=()")
        self.assertLess(main.index("  local otel_scope_set=false"), set_scope)
        self.assertLess(set_scope, settle)
        self.assertLess(settle, rollouts)
        self.assertEqual(
            source.count('settle_managed_otel_discovery "$namespace" "$expected_ctx"'), 1
        )
        self.assertEqual(source.count("otel_scope_set=true"), 1)

    def test_otel_settle_gives_up_on_a_collector_that_never_appears(self):
        """Best-effort: the install still completes, and says what happens later."""
        proc = self._run_otel_settle(
            "None", "Discovered", svc_rc=1, prelude="MANAGED_OTEL_COLLECTOR_TIMEOUT_SECS=0\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("did not appear within 0s", proc.stdout + proc.stderr)
        self.assertNotIn("rollout restart", proc.stdout)

    def test_otel_settle_gives_up_on_an_operator_that_never_records_the_collector(self):
        proc = self._run_otel_settle(
            "None", "None", prelude="OTEL_DISCOVERY_SETTLE_TIMEOUT_SECS=0\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("did not record the collector within 0s", proc.stdout + proc.stderr)

    def test_apply_managed_otel_scope_reports_whether_the_scope_was_set(self):
        """main() settles discovery only after an update that took."""
        for gcloud_rc in (0, 1):
            with self.subTest(gcloud_rc=gcloud_rc):
                proc = self._run_install_func(
                    f"gcloud() {{ return {gcloud_rc}; }}\n"
                    'rc=0; apply_managed_otel_scope proj cluster us-central1 || rc=$?; echo "RC=$rc"'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"RC={gcloud_rc}", proc.stdout)

    # main() is not callable from here -- reaching step 13 means provisioning a
    # cluster -- so its context gate is lifted out of the source and run in a
    # function of its own. The anchors are checked in _context_gate_body, so a
    # rewrite of the step fails loudly rather than leaving the two tests below
    # asserting against an empty string.
    _CONTEXT_GATE_START = '  local expected_ctx\n  expected_ctx="$(gke_context_name)"'
    _CONTEXT_GATE_END = "    exit 1\n  fi\n"

    def _context_gate_body(self):
        source = _INSTALL_SH.read_text()
        start = source.index(self._CONTEXT_GATE_START)
        end = source.index(self._CONTEXT_GATE_END, start) + len(self._CONTEXT_GATE_END)
        gate = source[start:end]
        self.assertIn("kubectl config current-context", gate)
        return (
            _SOURCE_INSTALLER_COMMON
            + '\nPROJECT_ID="a-project"; REGION="a-region"; CLUSTER_NAME="a-cluster"\n'
            + "context_gate() {\n"
            + gate
            + "}\n"
        )

    def test_the_health_check_refuses_a_kubectl_pointed_elsewhere(self):
        """Step 13 reads whatever context is current, so a get-credentials that
        did not take must end the run rather than grade another cluster."""
        proc = self._run_with_kubectl_stub(
            self._context_gate_body() + 'context_gate; echo "REACHED_HEALTH_CHECKS"',
            'echo "gke_another-project_another-region_another-cluster"',
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("REACHED_HEALTH_CHECKS", proc.stdout)
        combined = proc.stdout + proc.stderr
        self.assertIn("gke_another-project_another-region_another-cluster", combined)
        self.assertIn("gke_a-project_a-region_a-cluster", combined)

    def test_the_health_check_continues_on_the_expected_context(self):
        """The other half: the gate has to let the matching context through."""
        proc = self._run_with_kubectl_stub(
            self._context_gate_body() + 'context_gate; echo "REACHED_HEALTH_CHECKS"',
            'echo "gke_a-project_a-region_a-cluster"',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("REACHED_HEALTH_CHECKS", proc.stdout)

    def test_step_13_namespace_check_passes_context(self):
        """Step 13's namespace check must forward --context to avoid querying ambient context."""
        source = _INSTALL_SH.read_text()
        start = source.index(self._CONTEXT_GATE_START)
        end = source.index("wait_for_deployment_object", start)
        body = source[start:end]
        self.assertIn('kubectl get ns "$namespace" --context "$expected_ctx"', body)

    def test_print_generate_only_handoff_renders_required_commands(self):
        """Verifies print_generate_only_handoff prints all out-of-Terraform and lifecycle commands."""
        cmd = f"""
{_SOURCE_INSTALLER_COMMON}
PROJECT_ID="test-proj"
CLUSTER_NAME="test-cluster"
INSTALL_ENV_FILE="/tmp/test/install.env"
print_generate_only_handoff "/tmp/test-repo" "test-proj" "test-cluster" "us-central1" "/tmp/test-repo/terraform/examples/full-install/terraform.tfvars"
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        # Out-of-Terraform prerequisites
        self.assertIn("CMEK Database Encryption (pre-existing cluster without CMEK):", out)
        self.assertIn("gcloud services enable cloudkms.googleapis.com --project=test-proj", out)
        self.assertIn("gcloud beta services identity create --service=container.googleapis.com --project=test-proj", out)
        self.assertIn("gcloud kms keys add-iam-policy-binding", out)
        self.assertIn('--member="serviceAccount:service-$(gcloud projects describe test-proj --format=\'value(projectNumber)\')@container-engine-robot.iam.gserviceaccount.com" \\', out)
        self.assertIn('--role="roles/cloudkms.cryptoKeyEncrypterDecrypter" --project=test-proj --quiet', out)
        self.assertIn("gcloud container clusters update test-cluster --location us-central1 --database-encryption-key=", out)
        self.assertIn("Workload Identity Pool (pre-existing Standard cluster):", out)
        self.assertIn("gcloud container clusters update test-cluster --location us-central1 --project test-proj --workload-pool=test-proj.svc.id.goog", out)
        self.assertIn("NetworkPolicy Enforcement (pre-existing cluster without Dataplane V2):", out)
        self.assertIn("gcloud container clusters update test-cluster --location us-central1 --project test-proj --update-addons=NetworkPolicy=ENABLED", out)
        self.assertIn("gcloud container clusters update test-cluster --location us-central1 --project test-proj --enable-network-policy", out)
        self.assertIn("GitHub App PEM Import (before apply, when GitOps minter is enabled):", out)
        self.assertIn("gcloud kms keyrings create github-token-minter-keyring --location=us-central1 --project=test-proj", out)
        self.assertIn("gcloud kms keys create github-token-minter-key --keyring=github-token-minter-keyring", out)
        # Labelled for this install, or the handoff's lifecycle.sh apply refuses to adopt it (#3504).
        self.assertIn("--labels=kube-agents-cluster=test-cluster,kube-agents-namespace=kubeagents-system", out)
        self.assertIn("--purpose=asymmetric-signing", out)
        self.assertIn("--import-only --skip-initial-version-creation", out)
        self.assertIn("git clone --depth 1 --branch v2.7.1 https://github.com/abcxyz/github-token-minter.git /tmp/minty", out)
        self.assertIn("go run ./cmd/minty tools import-pk", out)
        # Lifecycle commands with bucket/prefix
        self.assertIn("cd /tmp/test-repo/terraform/examples/full-install", out)
        self.assertIn('KUBE_AGENTS_STATE_BUCKET="test-proj-kube-agents-tfstate" KUBE_AGENTS_STATE_PREFIX="kube-agents/test-cluster" ./lifecycle.sh apply', out)
        # spec.mode set before the CRD apply, with the installer's merge patch
        pin = "patch platformagents.kubeagents.x-k8s.io <name> -n <namespace> --type=merge -p '{\"spec\":{\"mode\":\"today\"}}'"
        self.assertIn(pin, out)
        self.assertLess(out.index(pin), out.index("apply --server-side --force-conflicts -f /tmp/test-repo/charts/kube-agents/crds/"))
        # Post-apply OTel scope
        self.assertIn("Managed OpenTelemetry Scope:", out)
        self.assertIn("gcloud container clusters update test-cluster --location us-central1 --project test-proj --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS", out)

    def test_a_relative_install_env_is_made_absolute_against_the_operators_directory(self):
        """Before any cd: a run with no checkout clones one and cds into it, and
        every later read, write and printed command must still name the
        operator's file."""
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp).resolve() / "work"
            work.mkdir()
            (work / "prod.env").write_text("PROJECT_ID=p\n")
            body = (f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}" >/dev/null 2>&1\n'
                    'echo "FILE=$INSTALL_ENV_FILE"\n')
            env = get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": "prod.env"})
            proc = subprocess.run(["bash", "-c", body], capture_output=True, text=True, env=env,
                                  cwd=str(work), stdin=subprocess.DEVNULL, timeout=_INSTALLER_RUN_TIMEOUT_SECONDS)
        self.assertIn(f"FILE={work}/prod.env", proc.stdout, proc.stderr)

    def test_print_generate_only_handoff_names_the_chat_checklist_after_the_apply(self):
        """The handoff is the last thing this route prints, and no apply it
        describes sets up the chat app."""
        call = ('print_generate_only_handoff "/tmp/test-repo" "test-proj" "test-cluster" "us-central1" '
                '"/tmp/test-repo/terraform/examples/full-install/terraform.tfvars"\n')
        base = (f'{_SOURCE_INSTALLER_COMMON}\nPROJECT_ID="test-proj"\nCLUSTER_NAME="test-cluster"\n'
                'INSTALL_ENV_FILE="/tmp/test/install.env"\n')
        ghes = 'GITOPS_HOST=ghe.example.com GITOPS_CA_SECRET=ghe-ca\n'
        printers = _INSTALLER_COMMON.parent
        gchat = f"KUBE_AGENTS_INSTALL_ENV=/tmp/test/install.env bash {printers}/print_instructions_gchat.sh"
        slack = f"KUBE_AGENTS_INSTALL_ENV=/tmp/test/install.env bash {printers}/print_instructions_slack.sh"
        for keys, step, shown in (
            ("GOOGLE_CHAT_ENABLED=yes SLACK_ENABLED=false\n", "4.", (gchat,)),
            ("GOOGLE_CHAT_ENABLED=true SLACK_ENABLED=true\n" + ghes, "5.", (gchat, slack)),
            ("GOOGLE_CHAT_ENABLED=false SLACK_ENABLED=false\n", None, ()),
        ):
            with self.subTest(keys=keys):
                proc = self._run_install_func(base + keys + call)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout
                if step is None:
                    self.assertNotIn("setup checklist", out)
                    self.assertNotIn("print_instructions_", out)
                    continue
                heading = out.index(f"{step} After the apply, the chat app's setup checklist")
                for command in shown:
                    self.assertLess(heading, out.index(command))
                for command in {gchat, slack} - set(shown):
                    self.assertNotIn(command, out)

    def test_write_json_report_includes_generate_only(self):
        """Verifies write_json_report outputs generate_only boolean."""
        cmd = """
PARAM_DRY_RUN="false"
PARAM_GENERATE_ONLY="true"
PARAM_NON_INTERACTIVE="true"
INSTALL_ENV_FILE="/tmp/install.env"
write_json_report "GENERATE_ONLY_SUCCESS" >/dev/null
cat "$KUBE_AGENTS_INSTALL_REPORT_FILE"
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"status": "GENERATE_ONLY_SUCCESS"', proc.stdout)
        self.assertIn('"generate_only": true', proc.stdout)

    def test_the_report_goes_to_the_documented_file_unless_a_test_names_another(self):
        """A real install writes the one file the docs name; only the variable
        moves it. Held by the source: a run of write_json_report with the
        variable unset would write that file."""
        source = _INSTALL_SH.read_text()
        self.assertEqual(
            source.count(_INSTALL_REPORT_DEFAULT_FILE), 1, "install.sh names the report path in one place"
        )
        self.assertEqual(
            source.count(
                f'  local report_file="${{{_INSTALL_REPORT_FILE_ENV}:-{_INSTALL_REPORT_DEFAULT_FILE}}}"\n'
            ),
            1,
            "write_json_report takes the variable, then the documented path",
        )
        self.assertIn(_INSTALL_REPORT_DEFAULT_FILE, (_REPO_ROOT / "INSTALL.md").read_text())

    def test_write_json_report_records_network_policy_enforcement(self):
        """The choice to install without enforcement outlives the terminal (#1682)."""
        cmd = """
PARAM_DRY_RUN="false"
PARAM_GENERATE_ONLY="false"
PARAM_NON_INTERACTIVE="true"
INSTALL_ENV_FILE="/tmp/install.env"
NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ABSENT_ACCEPTED"
write_json_report "SUCCESS" >/dev/null
cat "$KUBE_AGENTS_INSTALL_REPORT_FILE"
"""
        proc = self._run_install_func(cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"network_policy_enforcement": "absent-accepted"', proc.stdout)

        # Before a run has decided, the field is present and empty rather than
        # restating a default the run never applied.
        proc = self._run_install_func(cmd.replace('NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ABSENT_ACCEPTED"\n', ""))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"network_policy_enforcement": ""', proc.stdout)


class InstallEnvInputTest(unittest.TestCase):
    """install.env is an input, loaded before the parameter block.

    The ordering is the mechanism: every `PARAM_X="${VAR:-}"` seed already knew
    how to inherit from the environment, and loading the file into the
    environment first is what makes inheritance the default path rather than
    something each flag has to remember. That is what closes #1060 as a class
    instead of patching its eight instances, so these tests are about the
    inheritance itself, not about any one flag.
    """

    def _source_with_env_file(self, body, contents=None, env=None, path=None):
        """Source install.sh with KUBE_AGENTS_INSTALL_ENV pointing at a file.

        The explicit path rather than the beside-the-script discovery: a
        developer's real install.env would otherwise decide the result. The
        discovery itself is covered separately below.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / (path or "install.env")
            if contents is not None:
                env_file.write_text(contents)
            overrides = {"KUBE_AGENTS_INSTALL_ENV": str(env_file)}
            overrides.update(env or {})
            # Cleared so an exported value from the developer's own shell
            # cannot stand in for the file under test.
            full_env = get_isolated_test_env(overrides=overrides)
            for leaking in (
                "PROJECT_ID", "REGION", "CLUSTER_NAME", "MODEL_PROVIDER",
                "ENABLE_GVISOR", "MEMORY", "MEMORY_PROVIDER", "ALLOWED_USERS",
                "GOOGLE_CHAT_ENABLED", "API_SERVER_KEY", "ENABLE_WEBUI",
                "HERMES_DASHBOARD_ENABLED", "PLATFORM_AGENT_PERMISSION_SET",
            ):
                full_env.pop(leaking, None)
            full_env.update(overrides)
            setup = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{body}\n'
            return subprocess.run(
                ["bash", "-c", setup],
                capture_output=True,
                text=True,
                env=full_env,
                cwd=str(_REPO_ROOT),
            )

    def test_values_reach_the_parameter_block(self):
        """The whole point: a value in the file arrives as a PARAM_*."""
        proc = self._source_with_env_file(
            'echo "P=$PARAM_PROJECT_ID R=$PARAM_REGION M=$PARAM_MODEL_PROVIDER"',
            contents="PROJECT_ID=from-the-file\nREGION=europe-west4\nMODEL_PROVIDER=vertex_ai\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("P=from-the-file R=europe-west4 M=vertex_ai", proc.stdout)

    def test_a_flag_beats_the_file(self):
        """Order of authority: flag, then file, then default."""
        proc = self._source_with_env_file(
            'parse_args --gcp-project-id=from-the-flag; echo "P=$PARAM_PROJECT_ID"',
            contents="PROJECT_ID=from-the-file\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("P=from-the-flag", proc.stdout)

    def test_the_values_are_exported_not_merely_assigned(self):
        """write_tfvars_from_state and the TF_VAR_* handoff read the
        environment, so a value that parsed but did not export would reach
        neither. `set -a` around the source is what guarantees it."""
        proc = self._source_with_env_file(
            "bash -c 'echo EXPORTED=\"$PROJECT_ID\"'",
            contents="PROJECT_ID=travels-to-children\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("EXPORTED=travels-to-children", proc.stdout)

    def test_a_named_file_that_is_absent_is_an_error(self):
        """Only reachable through an explicit KUBE_AGENTS_INSTALL_ENV. Asking
        for a path by name and not getting it is a mistake, not a first
        install, and silently continuing would provision from defaults."""
        proc = self._source_with_env_file("true", contents=None)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("does not exist", proc.stdout + proc.stderr)

    def test_an_unparseable_file_is_reported_by_name(self):
        """Sourcing it would abort through the ERR trap with a bash parse
        error and no indication of which file was at fault."""
        proc = self._source_with_env_file("true", contents='PROJECT_ID="unclosed\n')
        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn("not valid shell", combined)

    def test_no_file_at_all_is_the_ordinary_first_install(self):
        """A first install has nothing to inherit and must not be blocked."""
        full_env = get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": ""})
        proc = subprocess.run(
            ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"; echo OK'],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(tempfile.gettempdir()),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)

    def test_loading_says_nothing_on_stdout(self):
        """Sourcing install.sh must leave stdout clean.

        The load happens at source time, before main(), so a message on stdout
        lands in front of whatever the caller captures next -- including a
        function's echoed return value, which is how most of this file's tests
        read install.sh. That made the suite pass or fail depending on whether
        the developer running it happened to have an install.env, which is the
        worst kind of flake: it looks like the change under test.
        """
        proc = self._source_with_env_file(
            'printf "%s" "ONLY-THIS"',
            contents="PROJECT_ID=noisy\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Byte-for-byte: a function that echoes its answer is read exactly this
        # way, so anything else on stdout corrupts it.
        self.assertEqual(proc.stdout, "ONLY-THIS")
        self.assertIn("Loaded install configuration", proc.stderr)

    def test_it_is_discovered_beside_the_script(self):
        """The documented location, and the one a curl | bash install into a
        working directory also finds."""
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            (home / "install.sh").write_text(_INSTALL_SH.read_text())
            (home / "install.env").write_text("PROJECT_ID=found-beside-the-script\n")
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{home}/install.sh"; '
                    'echo "P=$PARAM_PROJECT_ID"',
                ],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": ""}),
                cwd=str(home),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("P=found-beside-the-script", proc.stdout)


class NonInteractiveRerunInheritanceTest(unittest.TestCase):
    """The eight settings #1060 names, each checked for inheritance.

    Every one of these destroyed something when a non-interactive re-run
    omitted its flag: the Pub/Sub topic, kubeagents-litellm-gsa, the gVisor
    pool, the custom role list, a Hindsight deployment, the GitOps org, the
    allowlist that keeps the agent private, and the Secret every pod holds.
    """

    def _params(self, contents, body):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(contents)
            full_env = get_isolated_test_env(
                overrides={
                    "KUBE_AGENTS_INSTALL_ENV": str(env_file),
                    "MEMORY": "",
                    "MEMORY_PROVIDER": "",
                },
            )
            return subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{body}\n'],
                capture_output=True,
                text=True,
                env=full_env,
                cwd=str(_REPO_ROOT),
            )

    def test_google_chat_inherits_the_way_slack_already_did(self):
        """Google Chat inherits from the loaded configuration, as Slack does.

        The chat gate reads SLACK_ENABLED out of the file; PARAM_ENABLE_GOOGLE_CHAT
        taking the flag alone would revert Chat -- and only Chat -- to false and
        plan its Pub/Sub topic and subscription away. (see #1060)
        """
        proc = self._params(
            "GOOGLE_CHAT_ENABLED=true\n", 'echo "C=$PARAM_ENABLE_GOOGLE_CHAT"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("C=true", proc.stdout)

    def test_the_settings_that_seeded_from_their_own_name(self):
        """Model provider, gVisor, permission set and custom roles, GitOps org.
        These already read an environment variable of the right name; what they
        never had was a file to read it from."""
        proc = self._params(
            "MODEL_PROVIDER=vertex_ai\n"
            "ENABLE_GVISOR=true\n"
            "PLATFORM_AGENT_PERMISSION_SET=custom\n"
            "PLATFORM_AGENT_CUSTOM_ROLES=roles/container.viewer\n"
            "GITHUB_ORG=an-org\n"
            "GITHUB_REPO=a-repo\n",
            'echo "M=$PARAM_MODEL_PROVIDER G=$PARAM_ENABLE_GVISOR '
            'P=$PARAM_PERMISSION_SET C=$PARAM_CUSTOM_ROLES '
            'O=$PARAM_GITOPS_ORG R=$PARAM_GITOPS_REPO"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn(
            "M=vertex_ai G=true P=custom C=roles/container.viewer O=an-org R=a-repo",
            proc.stdout,
        )

    def test_memory_inherits_through_the_recorded_spelling(self):
        """--memory and the recorded setting are spelled differently.

        The flag is --memory (file|hindsight|off) and the install records
        MEMORY_PROVIDER, so a file written by a previous install carries only the
        second spelling. Without the translation, omitting --memory deletes a
        Hindsight API and its Postgres. (see #1060)
        """
        for provider, expected in (
            ("kube_agents_memory", "hindsight"),
            ("none", "off"),
            ("multiuser_memory", "file"),
        ):
            with self.subTest(provider=provider):
                proc = self._params(
                    f"MEMORY_PROVIDER={provider}\n", 'echo "M=$PARAM_MEMORY"'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn(f"M={expected}", proc.stdout)

    def test_memory_prefers_the_input_spelling_when_both_are_present(self):
        proc = self._params(
            "MEMORY=off\nMEMORY_PROVIDER=kube_agents_memory\n", 'echo "M=$PARAM_MEMORY"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("M=off", proc.stdout)

    # ── whether anybody actually stated a memory mode ───────────────────────
    #
    # install.sh's half of the Hindsight guard. The generator's live probe only
    # fires when install.sh hands it an empty MEMORY_PROVIDER, and it does that
    # only while PARAM_MEMORY_EXPLICIT is false. A change that sets the flag
    # unconditionally, or that restores the old unconditional
    # memory_provider_from_mode / DEFAULT_MEMORY_PROVIDER fallback ahead of the
    # generator, makes the probe dead code for the front door the guard is
    # about — and every other test in this file stays green.

    def test_a_configuration_with_no_memory_line_states_no_memory_mode(self):
        """The run the guard exists for: --non-interactive with an install.env
        that never mentions memory (or one copied from the example, where the
        MEMORY line is commented out)."""
        proc = self._params(
            "PROJECT_ID=p\n", 'echo "M=[$PARAM_MEMORY] E=$PARAM_MEMORY_EXPLICIT"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("M=[] E=false", proc.stdout)

    def test_either_recorded_spelling_states_a_memory_mode(self):
        for contents in ("MEMORY=file\n", "MEMORY_PROVIDER=kube_agents_memory\n"):
            with self.subTest(contents=contents.strip()):
                proc = self._params(contents, 'echo "E=$PARAM_MEMORY_EXPLICIT"')
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("E=true", proc.stdout)

    def test_the_memory_flag_states_a_memory_mode(self):
        """--memory= wins over a file that says nothing, and has to mark the
        answer as given: an operator who typed it must not have the cluster
        consulted behind their back."""
        proc = self._params(
            "PROJECT_ID=p\n",
            'parse_args --memory=file; echo "M=$PARAM_MEMORY E=$PARAM_MEMORY_EXPLICIT"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("M=file E=true", proc.stdout)

    def test_nothing_is_chosen_ahead_of_the_generator_when_no_mode_was_stated(self):
        """The gate that leaves MEMORY_PROVIDER empty for the generator.

        Pinned against the source because the block sits deep inside main(),
        after the whole interview. What matters is that the assignment is
        conditional on PARAM_MEMORY_EXPLICIT and that the generator is told to
        refuse rather than default when it cannot ask the cluster.
        """
        source = _INSTALL_SH.read_text()
        gate = '  if [ "$PARAM_MEMORY_EXPLICIT" = "true" ]; then\n' \
               '    memory_provider="$(memory_provider_from_mode "$memory_mode")"\n'
        self.assertIn(gate, source)
        self.assertIn("KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true \\\n", source)
        # And the answer the generator reaches is read back, so the summary and
        # the recorded install.env agree with the tfvars.
        self.assertIn('    memory_provider="${MEMORY_PROVIDER:-$DEFAULT_MEMORY_PROVIDER}"', source)

    def test_the_generators_hindsight_answer_is_what_install_env_records(self):
        """The read-back after write_tfvars_from_state, run rather than pinned.

        bootstrap_install_env_file records MEMORY from PARAM_MEMORY, which until
        this block still holds DEFAULT_MEMORY (`file`). If the generator's probe
        found Hindsight and generated kube_agents_memory, but PARAM_MEMORY kept
        `file`, the next run would read MEMORY=file as an explicit choice, skip
        the probe, and plan hindsight-postgresql away — the loss the guard
        exists to prevent, one run later. So the block is lifted out of main()
        and executed: an unstated mode that the generator resolved to Hindsight
        is recorded as `hindsight`; any other answer, or a stated mode, leaves
        PARAM_MEMORY alone.
        """
        source = _INSTALL_SH.read_text()
        opening = (
            '  if [ "$PARAM_MEMORY_EXPLICIT" != "true" ]; then\n'
            '    memory_provider="${MEMORY_PROVIDER:-$DEFAULT_MEMORY_PROVIDER}"\n'
        )
        self.assertEqual(source.count(opening), 1, "the read-back block moved or was duplicated")
        start = source.index(opening)
        block = source[start : source.index("\n  fi\n", start) + len("\n  fi\n")]
        cases = (
            # (PARAM_MEMORY_EXPLICIT, MEMORY_PROVIDER from the generator, expected PARAM_MEMORY)
            ("false", "kube_agents_memory", "hindsight"),
            ("false", "", "file"),
            ("true", "kube_agents_memory", "file"),
        )
        for explicit, generated, expected in cases:
            with self.subTest(explicit=explicit, generated=generated):
                proc = subprocess.run(
                    [
                        "bash",
                        "-c",
                        "set -u\n"
                        f'PARAM_MEMORY_EXPLICIT="{explicit}"; PARAM_MEMORY="file"; memory_mode="file"\n'
                        'DEFAULT_MEMORY_PROVIDER="multiuser_memory"\n'
                        + (f'MEMORY_PROVIDER="{generated}"\n' if generated else "unset MEMORY_PROVIDER\n")
                        + block
                        + 'echo "PARAM_MEMORY=${PARAM_MEMORY} MODE=${memory_mode}"\n',
                    ],
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"PARAM_MEMORY={expected} MODE={expected}\n", proc.stdout)

    def test_every_generator_call_that_is_followed_by_an_apply_asks_for_an_answer(self):
        """One call site carrying the opt-in is not the property that matters.

        The assertion above is a substring, so a second call site added without
        `KUBE_AGENTS_REQUIRE_MEMORY_ANSWER` keeps it green while walking
        straight into the default the guard exists to prevent — which is what
        happened to the Day-2 "Save & Apply" panel, whose next statement is a
        full `terraform apply`. So enumerate the call sites instead.

        `settle_network_policy_acceptance` is the one exemption, and it is not
        a hole: it re-renders after main()'s guarded call has already exported
        a settled `MEMORY_PROVIDER`, so the generator takes the explicit branch
        and never reaches the probe.
        """
        lines = _INSTALL_SH.read_text().splitlines()
        unguarded = []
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
            if "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true" in "\n".join(prefix):
                continue
            # Named by the function it sits in, not by a line number an edit
            # anywhere above would move.
            enclosing = next(
                (
                    lines[back][: lines[back].index("()")]
                    for back in range(index, -1, -1)
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\(\) \{$", lines[back])
                ),
                f"<top level, line {index + 1}>",
            )
            unguarded.append(enclosing)

        self.assertEqual(
            unguarded,
            ["settle_network_policy_acceptance"],
            "a generator call site gained or lost the memory opt-in; if the new one "
            "is followed by an apply it needs KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true",
        )

    def test_every_applying_generator_call_refuses_to_blank_a_secret_it_could_not_read(self):
        """#6126: a generator call whose tfvars get applied must carry
        KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true, or a failed read of the live
        Secret writes its keys empty over the live values. install.sh and
        upgrade.sh only apply, so every call site in either needs it; only
        uninstall.sh, which destroys, goes without.
        """
        unguarded = []
        for script in (_INSTALL_SH, _INSTALL_SH.parent / "upgrade.sh"):
            lines = script.read_text().splitlines()
            for index, line in enumerate(lines):
                code_line = line.split("#", 1)[0].strip()
                if not re.search(r"\bwrite_tfvars_from_state\b", code_line) or code_line.startswith("write_tfvars_from_state()"):
                    continue
                prefix, back = [line], index - 1
                while back >= 0 and lines[back].rstrip().endswith("\\"):
                    prefix.append(lines[back])
                    back -= 1
                if "KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true" not in "\n".join(prefix):
                    unguarded.append(f"{script.name}:{index + 1}")
        self.assertEqual(unguarded, [], "a generator call site that applies lacks KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true")

    def test_accepting_the_memory_prompts_unseeded_default_is_not_an_answer(self):
        """A bare enter on the memory menu must not count as a stated mode.

        resolve_shared_defaults puts DEFAULT_MEMORY (`file`) into PARAM_MEMORY
        before the interview, so the menu is seeded on option 1 and carries the
        "(Default)" tag even when nothing chose it — and prompt_menu returns
        that same 1 for enter as for a typed "1". Marking the answer explicit
        there skips live_hindsight_state in the generator, and a Hindsight
        install whose install.env predates the MEMORY key then has
        hindsight-postgresql and its database planned away by the apply that
        follows. Before this branch retired vars.sh, such a checkout seeded the
        prompt on option 2 out of the MEMORY_PROVIDER that file carried, so
        enter kept Hindsight; the probe is what replaced that seed, and the
        interactive path has to be able to reach it.

        Pinned against the source, and by enumeration rather than substring:
        the block sits inside main()'s interview behind a TTY, where the
        harness in this file cannot reach it, and a substring assertion stays
        green when a second, unconditional assignment is added beside the
        guarded one — which is exactly how the Day-2 panel above slipped
        through.
        """
        lines = _INSTALL_SH.read_text().splitlines()
        # The only two conditions under which an answer counts as stated.
        guards = {
            # Something set PARAM_MEMORY before the interview: install.env's
            # MEMORY or MEMORY_PROVIDER, or MEMORY in the environment.
            'if [ -n "$PARAM_MEMORY" ]; then',
            # The interview: a statement is either one that arrived before it,
            # or the operator moving off the option the seed put under them.
            'if [ "$PARAM_MEMORY_EXPLICIT" = "true" ] || '
            '[ "$memory_choice" != "$memory_seed_choice" ]; then',
        }
        # Any spelling that sets it true — quoted or not, exported, or sharing
        # a line with other statements — not only the one this was written
        # against. One that shares a line has no guard line of its own above
        # it, so it is reported rather than silently skipped.
        assignment = re.compile(r"""(?:^|[\s;])(?:export\s+)?PARAM_MEMORY_EXPLICIT=(["']?)true\1(?=\s|;|$)""")
        unguarded = []
        seen = 0
        for index, line in enumerate(lines):
            if line.lstrip().startswith("#") or not assignment.search(line):
                continue
            seen += 1
            if line.strip() != 'PARAM_MEMORY_EXPLICIT="true"':
                unguarded.append((index + 1, line.strip()))
                continue
            preceding = next(
                (
                    lines[back].strip()
                    for back in range(index - 1, -1, -1)
                    if lines[back].strip()
                ),
                "",
            )
            if preceding not in guards:
                unguarded.append((index + 1, preceding))

        self.assertGreater(seen, 0, "the enumerator found no assignment at all")
        self.assertEqual(
            unguarded,
            [],
            "PARAM_MEMORY_EXPLICIT is set true under a condition this test does not "
            "know. An answer counts as stated only when something stated it; "
            "otherwise the generator's live Hindsight probe is skipped on the one "
            "path it was added for",
        )

        # And the seed is taken before the menu renders, or the comparison
        # above compares the answer against itself and is always false.
        source = "\n".join(lines)
        self.assertIn('local memory_seed_choice="$memory_choice"', source)
        self.assertLess(
            source.index('local memory_seed_choice="$memory_choice"'),
            source.index(
                'prompt_menu "Should the agent remember things between conversations?"'
            ),
        )

    def test_the_dashboard_inherits_through_its_recorded_spelling_too(self):
        proc = self._params(
            "HERMES_DASHBOARD_ENABLED=true\n", 'echo "W=$PARAM_ENABLE_WEBUI"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("W=true", proc.stdout)

    def test_allowed_users_has_a_flag_and_inherits(self):
        """The allowlist survives a non-interactive re-run.

        An empty list allows every user, so losing it opens the agent rather
        than merely dropping a setting. (see #1060)
        """
        proc = self._params(
            "ALLOWED_USERS=a@example.com,b@example.com", 'echo "U=$PARAM_ALLOWED_USERS"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("U=a@example.com,b@example.com", proc.stdout)

        proc = self._params(
            "ALLOWED_USERS=from-the-file@example.com",
            'parse_args --google-chat-allowed-users=from-the-flag@example.com; '
            'echo "U=$PARAM_ALLOWED_USERS"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("U=from-the-flag@example.com", proc.stdout)

    def test_google_chat_home_channel_has_a_flag_and_inherits(self):
        proc = self._params(
            "GOOGLE_CHAT_HOME_CHANNEL=spaces/FROM_FILE",
            'echo "H=$PARAM_GOOGLE_CHAT_HOME_CHANNEL"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("H=spaces/FROM_FILE", proc.stdout)

        proc = self._params(
            "GOOGLE_CHAT_HOME_CHANNEL=spaces/FROM_FILE",
            'parse_args --google-chat-home-channel=spaces/FROM_FLAG; '
            'echo "H=$PARAM_GOOGLE_CHAT_HOME_CHANNEL"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("H=spaces/FROM_FLAG", proc.stdout)

    def test_the_gitops_repo_names_are_gitops_prefixed(self):
        """GITOPS_ORG / GITOPS_REPO are the installer's input names. (see #1026)

        The old pair collided with two other things: GH_ORG / GH_REPO on the rc
        and nightly environments name the *release* repository, and tests/e2e
        uses GITHUB_ORG / GITHUB_REPO for the repository a test acts on. Three
        repositories, two names.
        """
        proc = self._params(
            "GITOPS_ORG=an-org\nGITOPS_REPO=a-repo\n",
            'echo "O=$PARAM_GITOPS_ORG R=$PARAM_GITOPS_REPO"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("O=an-org R=a-repo", proc.stdout)

    def test_the_old_names_still_work_and_say_so(self):
        """A deprecation, not a break: an install.env or a CI environment still
        carrying GITHUB_ORG / GITHUB_REPO keeps working, and is told to rename."""
        proc = self._params(
            "GITHUB_ORG=an-org\nGITHUB_REPO=a-repo\n",
            'source scripts/installer/installer_common.sh; '
            'normalize_gitops_repo_vars; '
            'echo "O=$GITOPS_ORG R=$GITOPS_REPO"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("O=an-org R=a-repo", proc.stdout)
        combined = proc.stdout + proc.stderr
        self.assertIn("GITHUB_ORG is deprecated", combined)
        self.assertIn("GITOPS_ORG", combined)

    def test_the_new_names_win_over_the_old(self):
        """Both present is a mid-migration environment, not an error. The name
        that survives is the one being migrated to."""
        proc = self._params(
            "GITHUB_ORG=old-org\nGITOPS_ORG=new-org\n",
            'source scripts/installer/installer_common.sh; '
            'normalize_gitops_repo_vars; echo "O=$GITOPS_ORG"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("O=new-org", proc.stdout)

    def test_the_old_names_are_kept_in_step_for_one_release(self):
        """The agent runtime and the chart still speak GITHUB_*. They are
        exported FROM the GITOPS_* value rather than left as a second source of
        truth, so the two can never disagree."""
        proc = self._params(
            "GITOPS_ORG=new-org\nGITOPS_REPO=new-repo\n",
            'source scripts/installer/installer_common.sh; '
            'normalize_gitops_repo_vars; echo "O=$GITHUB_ORG R=$GITHUB_REPO"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("O=new-org R=new-repo", proc.stdout)

    def test_the_api_server_key_is_not_minted_by_install_sh(self):
        """API_SERVER_KEY is minted inside write_tfvars_from_state, after recovery.

        The generator's recovery loop skips any key already set, so a key
        exported before it shadows the live Secret: every run would replace the
        Secret and restart every pod. (see #1060)
        """
        source = _INSTALL_SH.read_text()
        self.assertNotIn(
            "openssl rand -hex 16",
            source,
            "install.sh must not mint an API_SERVER_KEY before the generator "
            "has had a chance to recover the live one",
        )
        self.assertIn(
            "KUBE_AGENTS_GENERATE_API_SERVER_KEY=true",
            source,
            "install.sh is the one front door entitled to mint a key, and says so",
        )

    def test_a_configured_api_server_key_is_carried_through(self):
        proc = self._params(
            "API_SERVER_KEY=deadbeefdeadbeef\n", 'echo "K=$API_SERVER_KEY"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("K=deadbeefdeadbeef", proc.stdout)

    def test_migrate_node_pools_inherits_from_install_env(self):
        proc = self._params(
            "MIGRATE_NODE_POOLS=true\n",
            'echo "M=$PARAM_MIGRATE_NODE_POOLS"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("M=true", proc.stdout)

    def test_enable_network_policy_inherits_from_install_env(self):
        proc = self._params(
            "ENABLE_NETWORK_POLICY=true\n",
            'echo "N=$PARAM_ENABLE_NETWORK_POLICY"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("N=true", proc.stdout)

    def test_accept_no_network_policy_inherits_from_install_env(self):
        # A standing decision about the cluster: a re-run that omits the flag
        # must not turn the accepted install back into a refusal.
        proc = self._params(
            "ACCEPT_NO_NETWORK_POLICY=true\n",
            'echo "A=$PARAM_ACCEPT_NO_NETWORK_POLICY"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("A=true", proc.stdout)


class SecretManagerAutoDiscoveryQuietTest(unittest.TestCase):
    """Verifies gcloud secrets versions access passes --quiet to avoid hangs."""

    def test_gcloud_secrets_versions_access_passes_quiet(self):
        source = _INSTALL_SH.read_text()
        matches = re.findall(r"gcloud secrets versions access[^\n]+", source)
        self.assertTrue(len(matches) >= 2, f"Expected at least 2 calls, found: {matches}")
        for match in matches:
            self.assertIn(
                "--quiet",
                match,
                f"gcloud secrets versions access must pass --quiet to avoid interactive prompts on disabled APIs: {match}",
            )


class EnsureExistingClusterNetworkPolicyTest(unittest.TestCase):
    """ensure_existing_cluster_network_policy's two-call enablement sequence.

    GKE rejects `--enable-network-policy` with HTTP 400 until the Calico addon
    is on the control plane, and gcloud refuses `--update-addons` and
    `--enable-network-policy` in one invocation, so the order of the two
    `clusters update` calls is the behaviour under test.
    """

    def _run(self, datapath="", legacy_np="", opt_in=True, status="RUNNING", accept=False, preset=""):
        """Run the function against a stub gcloud that records every call.

        Returns (CompletedProcess, [argv-strings in call order]). The stub
        answers `clusters describe` on the --format it is given: an empty
        string stands for a field gcloud did not print. `accept` stands for
        --accept-no-network-policy, the answer that leaves the cluster alone.
        """
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> '{log}'\n"
                'case "$*" in\n'
                f"  *datapathProvider,networkPolicy.enabled*) printf '{status},{datapath},{legacy_np}\\n' ;;\n"
                f"  *datapathProvider*) printf '{datapath}\\n' ;;\n"
                f"  *networkPolicy.enabled*) printf '{legacy_np}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            opt_in_line = (
                'PARAM_ENABLE_NETWORK_POLICY="true"\n' if opt_in else ""
            )
            if accept:
                opt_in_line += 'PARAM_ACCEPT_NO_NETWORK_POLICY="true"\n'
            if preset:
                opt_in_line += f'NETWORK_POLICY_ENFORCEMENT="{preset}"\n'
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f"{opt_in_line}"
                "ensure_existing_cluster_network_policy proj cluster region\n"
                'echo "RECORDED=$NETWORK_POLICY_ENFORCEMENT"\n'
            )
            proc = _run_installer_bash(
                body,
                get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)}, bin_dir=str(bin_dir)),
            )
            calls = log.read_text().splitlines() if log.exists() else []
            return proc, calls

    @staticmethod
    def _updates(calls):
        return [c for c in calls if "clusters update" in c]

    def test_addon_is_enabled_before_enforcement(self):
        # The bug: a lone --enable-network-policy against a cluster whose
        # addon is off fails with "The network policy addon must be enabled
        # before updating the nodes" (HTTP 400).
        proc, calls = self._run(opt_in=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        updates = self._updates(calls)
        self.assertEqual(len(updates), 2, updates)
        self.assertIn("--update-addons=NetworkPolicy=ENABLED", updates[0])
        self.assertIn("--enable-network-policy", updates[1])
        # Neither call may carry both flags: gcloud puts them in the same
        # "exactly one of these must be specified" group.
        self.assertNotIn("--enable-network-policy", updates[0])
        self.assertNotIn("--update-addons", updates[1])

    def test_skipped_without_opt_in(self):
        proc, calls = self._run(opt_in=False)
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertEqual(self._updates(calls), [])
        self.assertIn("Explicit opt-in was not provided", proc.stderr + proc.stdout)
        # The refusal names both ways forward; naming only the mutating one is
        # how an agent came to read it as the instruction (#1682).
        self.assertIn("--accept-no-network-policy", proc.stderr + proc.stdout)

    def test_accepted_absence_leaves_the_cluster_alone_and_is_recorded(self):
        # The third branch: no clusters update at all, exit 0, the decision
        # recorded where write_json_report reads it, and one line saying it is
        # proceeding as accepted -- the consequences were stated at the
        # preflight, which is the only way a run reaches this step accepted.
        proc, calls = self._run(opt_in=False, accept=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self._updates(calls), [])
        out = proc.stderr + proc.stdout
        self.assertIn("WITHOUT NetworkPolicy enforcement, as accepted above", out)
        self.assertNotIn("enforced by nothing", out)
        self.assertIn("RECORDED=absent-accepted", proc.stdout)

    def test_enforcement_the_install_enabled_is_recorded(self):
        proc, _ = self._run(opt_in=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RECORDED=enabled-by-install", proc.stdout)

    def test_accepting_on_a_cluster_that_enforces_changes_nothing(self):
        # accept is inert where there is nothing to accept: Dataplane V2 is
        # recorded as enforced, and no warning about a lost sandbox is printed.
        proc, calls = self._run(datapath="ADVANCED_DATAPATH", opt_in=False, accept=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._updates(calls), [])
        self.assertIn("RECORDED=enforced", proc.stdout)
        self.assertNotIn("WITHOUT NetworkPolicy enforcement", proc.stderr + proc.stdout)

    def test_addon_state_is_not_probed(self):
        # Skipping the addon call when it is already on would be free, but
        # addonsConfig.networkPolicyConfig.disabled cannot say so: GKE omits
        # false booleans, so "on" and "describe failed" both print nothing.
        # A gate on it either never fires or reintroduces the 400 — hence the
        # unconditional call, and hence this test, which fails if someone
        # reintroduces the probe.
        _, calls = self._run(opt_in=True)
        self.assertEqual(
            [c for c in calls if "networkPolicyConfig" in c], [], calls
        )

    def test_dataplane_v2_cluster_is_left_alone(self):
        _, calls = self._run(datapath="ADVANCED_DATAPATH", opt_in=True)
        self.assertEqual(self._updates(calls), [])

    def test_cluster_already_enforcing_is_left_alone(self):
        _, calls = self._run(legacy_np="True", opt_in=True)
        self.assertEqual(self._updates(calls), [])

    def test_refuses_when_cluster_unreadable(self):
        proc, calls = self._run(status="", opt_in=True)
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertEqual(self._updates(calls), [])
        self.assertIn("Could not query NetworkPolicy configuration", proc.stderr + proc.stdout)
        self.assertIn("Refusing to attempt cluster mutations", proc.stderr + proc.stdout)


class EnsureExistingClusterWorkloadIdentityTest(unittest.TestCase):
    """ensure_existing_cluster_workload_identity tests."""

    def _run(
        self,
        autopilot="false",
        workload_pool="",
        node_pools="",
        migrate_opt_in=False,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> '{log}'\n"
                'case "$*" in\n'
                f"  *autopilot.enabled*) printf '{autopilot}\\n' ;;\n"
                f"  *workloadIdentityConfig.workloadPool*) printf '{workload_pool}\\n' ;;\n"
                f"  *node-pools*list*) printf '{node_pools}\\n' ;;\n"
                "  *'node-pools update'*) printf 'op-1\\n' ;;\n"
                "  *'operations describe'*) printf 'DONE|||\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            opt_in_line = (
                'PARAM_MIGRATE_NODE_POOLS="true"\n' if migrate_opt_in else ""
            )
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f"{opt_in_line}"
                "ensure_existing_cluster_workload_identity proj cluster region\n"
            )
            proc = _run_installer_bash(body, get_isolated_test_env(bin_dir=str(bin_dir)))
            calls = log.read_text().splitlines() if log.exists() else []
            return proc, calls

    def test_autopilot_cluster_is_left_alone(self):
        proc, calls = self._run(autopilot="True")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        updates = [c for c in calls if "update" in c]
        self.assertEqual(updates, [])

    def test_cluster_without_workload_pool_updates_pool(self):
        proc, calls = self._run(
            autopilot="false",
            workload_pool="",
            node_pools="default-pool,GKE_METADATA",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cluster_updates = [c for c in calls if "clusters update" in c]
        self.assertEqual(len(cluster_updates), 1)
        self.assertIn("--workload-pool=proj.svc.id.goog", cluster_updates[0])
        node_updates = [c for c in calls if "node-pools update" in c]
        self.assertEqual(node_updates, [])

    def test_legacy_node_pool_refused_without_opt_in(self):
        proc, calls = self._run(
            autopilot="false",
            workload_pool="proj.svc.id.goog",
            node_pools="pool-1,GCE_METADATA",
            migrate_opt_in=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        node_updates = [c for c in calls if "node-pools update" in c]
        self.assertEqual(node_updates, [])
        self.assertIn("has node pool(s) 'pool-1' using the legacy GCE metadata server", proc.stderr + proc.stdout)
        self.assertIn("Aborting before making any cluster changes", proc.stderr + proc.stdout)

    def test_legacy_node_pool_migrated_with_opt_in(self):
        proc, calls = self._run(
            autopilot="false",
            workload_pool="proj.svc.id.goog",
            node_pools="pool-1,GCE_METADATA",
            migrate_opt_in=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        node_updates = [c for c in calls if "node-pools update" in c]
        self.assertEqual(len(node_updates), 1)
        self.assertIn("--workload-metadata=GKE_METADATA", node_updates[0])
        self.assertIn("pool-1", node_updates[0])
        self.assertIn("--async", node_updates[0])


class NodePoolMetadataMigrationPollingTest(unittest.TestCase):
    """Tests dynamic timeout scaling and GKE operation polling during node pool migration (#1286)."""

    def test_dynamic_timeout_scales_with_node_count(self):
        body = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            'for n in 0 1 5 6 9 12; do\n'
            '  echo "$n=$(calculate_node_pool_update_timeout $n)"\n'
            'done\n'
        )
        proc = subprocess.run(
            ["bash", "-c", body],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(),
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = "0=1800\n1=1800\n5=1800\n6=1800\n9=2700\n12=3600\n"
        self.assertEqual(proc.stdout, expected)

    def test_get_node_pool_node_count_prefers_igm_target_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            igm_urls = (
                "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instanceGroupManagers/igm-a;"
                "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-b/instanceGroupManagers/igm-b;"
                "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-c/instanceGroupManagers/igm-c"
            )
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *'node-pools describe'*) printf '1|3|{igm_urls}\\n' ;;\n"
                "  *'instance-groups managed describe'*) printf '3\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "get_node_pool_node_count p c us-central1 pool-9\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "9")

    def test_get_node_pool_node_count_falls_back_to_initial_count_when_igm_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '3|3|\\n' ;;\n"
                "  *'instance-groups managed describe'*) exit 1 ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "get_node_pool_node_count p c us-central1 pool-9\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "9")

    def test_get_node_pool_node_count_respects_zero_node_live_igm_target_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*)\n"
                "    printf '5|2|https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instanceGroupManagers/igm-a\\n'\n"
                "    ;;\n"
                "  *'instance-groups managed describe'*)\n"
                "    printf '0\\n'\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "get_node_pool_node_count p c us-central1 pool-zero\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "0")

    def test_get_node_pool_node_count_falls_back_on_partial_igm_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*)\n"
                "    printf '4|2|https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/instanceGroupManagers/igm-a;https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-b/instanceGroupManagers/igm-b\\n'\n"
                "    ;;\n"
                "  *'instance-groups managed describe'*'igm-a'*)\n"
                "    printf '4\\n'\n"
                "    ;;\n"
                "  *'instance-groups managed describe'*'igm-b'*)\n"
                "    exit 1\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "get_node_pool_node_count p c us-central1 pool-partial\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "8")

    def test_migration_polls_operation_until_done_and_extends_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            state_file = pathlib.Path(tmp) / "poll_count"
            state_file.write_text("0")
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '9|1|\\n' ;;\n"
                "  *'node-pools update'*) printf 'projects/p/zones/r/operations/op-1286\\n' ;;\n"
                "  *'operations describe'*)\n"
                f"    c=$(cat '{state_file}')\n"
                "    c=$((c + 1))\n"
                f"    printf '%s' \"$c\" > '{state_file}'\n"
                "    if [ \"$c\" -lt 4 ]; then\n"
                "      printf 'RUNNING|updating node %d of 9||\\n' \"$c\"\n"
                "    else\n"
                "      printf 'DONE|||\\n'\n"
                "    fi\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                "export NODE_POOL_UPDATE_MIN_TIMEOUT_SECS=2\n"
                "export NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS=0\n"
                "export NODE_POOL_UPDATE_EXTENSION_SECS=2\n"
                "export NODE_POOL_UPDATE_MAX_TIMEOUT_SECS=10\n"
                "export NODE_POOL_UPDATE_POLL_INTERVAL_SECS=1\n"
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-large\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("Polling operation 'op-1286' for node pool 'pool-large'", proc.stdout)
            self.assertIn("updating node 1 of 9", proc.stdout)
            self.assertIn("Operation 'op-1286' is still RUNNING after 2s; extending wait timeout to 4s", proc.stdout)
            self.assertIn("Node pool 'pool-large' metadata migration completed (operation 'op-1286')", proc.stdout)

    def test_migration_fails_when_operation_finishes_with_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '2|1|\\n' ;;\n"
                "  *'node-pools update'*) printf 'op-err-99\\n' ;;\n"
                "  *'operations describe'*) printf 'DONE|||Quota exceeded | in region\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                "export NODE_POOL_UPDATE_POLL_INTERVAL_SECS=0\n"
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-err\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("finished with error: Quota exceeded | in region", proc.stdout + proc.stderr)

    def test_migration_recovers_from_transient_describe_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            state_file = pathlib.Path(tmp) / "poll_count"
            state_file.write_text("0")
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '2|1|\\n' ;;\n"
                "  *'node-pools update'*) printf 'op-transient\\n' ;;\n"
                "  *'operations describe'*)\n"
                f"    c=$(cat '{state_file}')\n"
                "    c=$((c + 1))\n"
                f"    printf '%s' \"$c\" > '{state_file}'\n"
                "    if [ \"$c\" -le 2 ]; then\n"
                "      exit 1\n"
                "    else\n"
                "      printf 'DONE|||\\n'\n"
                "    fi\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                "export NODE_POOL_UPDATE_POLL_INTERVAL_SECS=0\n"
                "export NODE_POOL_UPDATE_POLL_MAX_RETRIES=3\n"
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-t\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("Transient error querying operation 'op-transient' (attempt 1/3)", proc.stdout)
            self.assertIn("Transient error querying operation 'op-transient' (attempt 2/3)", proc.stdout)
            self.assertIn("Node pool 'pool-t' metadata migration completed (operation 'op-transient')", proc.stdout)

    def test_migration_times_out_when_exceeding_max_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '2|1|\\n' ;;\n"
                "  *'node-pools update'*) printf 'op-stuck\\n' ;;\n"
                "  *'operations describe'*) printf 'RUNNING|still running||\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                "export NODE_POOL_UPDATE_MIN_TIMEOUT_SECS=1\n"
                "export NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS=0\n"
                "export NODE_POOL_UPDATE_EXTENSION_SECS=1\n"
                "export NODE_POOL_UPDATE_MAX_TIMEOUT_SECS=2\n"
                "export NODE_POOL_UPDATE_POLL_INTERVAL_SECS=1\n"
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-stuck\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Timed out after 2s waiting for GKE operation 'op-stuck'", proc.stdout + proc.stderr)

    def test_migration_fails_immediately_when_update_initiation_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*) printf '2|1|\\n' ;;\n"
                "  *'node-pools update'*) exit 1 ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-fail-init\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Failed to initiate metadata migration on node pool 'pool-fail-init'", proc.stdout + proc.stderr)

    def test_migration_verifies_live_mode_when_op_id_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'node-pools describe'*'workloadMetadataConfig.mode'*)\n"
                "    printf 'GCE_METADATA\\n'\n"
                "    ;;\n"
                "  *'node-pools describe'*)\n"
                "    printf '2|1|\\n'\n"
                "    ;;\n"
                "  *'node-pools update'*)\n"
                "    printf '\\n'\n"
                "    ;;\n"
                "  *'operations list'*)\n"
                "    printf '\\n'\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "migrate_node_pool_to_gke_metadata p c r pool-no-op\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("did not produce an operation ID and mode remains 'GCE_METADATA'", proc.stdout + proc.stderr)





class EnsureExistingClusterGatedOnCreateClusterTest(unittest.TestCase):
    """Verifies existing cluster out-of-band mutations are gated on TFVARS_CREATE_CLUSTER=false."""

    def test_mutations_gated_on_adoption(self):
        text = _INSTALL_SH.read_text()
        pattern = r'if \[ "\$\{TFVARS_CREATE_CLUSTER:-true\}" = "false" \]; then\s+ensure_existing_cluster_network_policy'
        self.assertRegex(text, pattern)


class CheckExistingClusterNodePoolsPreflightTest(unittest.TestCase):
    """check_existing_cluster_node_pools_preflight tests."""

    def _run(self, autopilot="false", node_pools="", opt_in=""):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *autopilot.enabled*) printf '{autopilot}\\n' ;;\n"
                f"  *node-pools*list*) printf '{node_pools}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            opt_in_line = f'PARAM_MIGRATE_NODE_POOLS="{opt_in}"\n' if opt_in else ""
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'TFVARS_CREATE_CLUSTER="false"\n'
                f"{opt_in_line}"
                "check_existing_cluster_node_pools_preflight p c r\n"
            )
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )

    def test_refuses_when_legacy_pools_and_no_opt_in(self):
        proc = self._run(autopilot="false", node_pools="default-pool,GCE_METADATA", opt_in="false")
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("has node pool(s) 'default-pool' using the legacy GCE metadata server", proc.stderr + proc.stdout)
        self.assertIn("Aborting before making any cluster changes. Pass --migrate-node-pools", proc.stderr + proc.stdout)

    def test_passes_when_opt_in_provided(self):
        proc = self._run(autopilot="false", node_pools="default-pool,GCE_METADATA", opt_in="true")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_passes_when_all_pools_gke_metadata(self):
        proc = self._run(autopilot="false", node_pools="default-pool,GKE_METADATA", opt_in="false")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_passes_when_autopilot(self):
        proc = self._run(autopilot="True", node_pools="default-pool,GCE_METADATA", opt_in="false")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)


class CheckExistingClusterNetworkPolicyPreflightTest(unittest.TestCase):
    """check_existing_cluster_network_policy_preflight tests."""

    def _run(self, dp="", legacy_np="", opt_in="", status="RUNNING", accept="", install_env=None):
        """`install_env`, when given, is the contents of a pre-existing install.env
        the run points INSTALL_ENV_FILE at; None means no file."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *datapathProvider,networkPolicy.enabled*) printf '{status},{dp},{legacy_np}\\n' ;;\n"
                f"  *datapathProvider*) printf '{dp}\\n' ;;\n"
                f"  *networkPolicy.enabled*) printf '{legacy_np}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            opt_in_line = f'PARAM_ENABLE_NETWORK_POLICY="{opt_in}"\n' if opt_in else ""
            if accept:
                opt_in_line += f'PARAM_ACCEPT_NO_NETWORK_POLICY="{accept}"\n'
            if install_env is not None:
                existing = pathlib.Path(tmp) / "existing.env"
                existing.write_text(install_env)
                existing.chmod(0o600)
                env_path = existing
                opt_in_line += f'INSTALL_ENV_FILE="{existing}"\n'
            else:
                env_path = empty_env
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'TFVARS_CREATE_CLUSTER="false"\n'
                f"{opt_in_line}"
                "check_existing_cluster_network_policy_preflight p c r\n"
                'echo "RECORDED=$NETWORK_POLICY_ENFORCEMENT"\n'
            )
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_path)}, bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT),
            )

    def test_refuses_when_lacking_both_and_no_opt_in(self):
        proc = self._run(dp="", legacy_np="False", opt_in="false")
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("enforces no NetworkPolicy", proc.stderr + proc.stdout)
        # Both answers are named, and the cost of each; an agent reading this
        # refusal is not handed one flag to pass.
        self.assertIn("--enable-network-policy", proc.stderr + proc.stdout)
        self.assertIn("--accept-no-network-policy", proc.stderr + proc.stdout)
        self.assertIn("may recreate node pools", proc.stderr + proc.stdout)
        self.assertIn("unconfined", proc.stderr + proc.stdout)

    def test_passes_when_opt_in_provided(self):
        proc = self._run(dp="", legacy_np="False", opt_in="true")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_passes_unchanged_when_absence_is_accepted(self):
        # The acceptance criterion of #1682: an agent-driven install onto a
        # cluster with no enforcement completes without modifying it, and not
        # silently -- the consequences are printed and the choice recorded.
        proc = self._run(dp="", legacy_np="False", opt_in="false", accept="true")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = proc.stderr + proc.stdout
        self.assertNotIn("REFUSED", out)
        self.assertIn("WITHOUT NetworkPolicy enforcement", out)
        self.assertIn("The cluster is not modified", out)
        self.assertIn("RECORDED=absent-accepted", proc.stdout)

    def test_the_preflight_repeats_the_unrecorded_key_note(self):
        # The settle step and the preflight each describe the cluster once. If
        # the first failed and this one succeeds, install.env was just written
        # without the key; the preflight asks the note again so the run says so.
        proc = self._run(dp="", legacy_np="False", accept="true", install_env="PROJECT_ID=p\n")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("Add ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout)

        proc = self._run(dp="", legacy_np="False", accept="true", install_env="ACCEPT_NO_NETWORK_POLICY=true\n")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotIn("Add ACCEPT_NO_NETWORK_POLICY", proc.stderr + proc.stdout)

    def test_acceptance_is_inert_where_enforcement_exists(self):
        proc = self._run(dp="ADVANCED_DATAPATH", legacy_np="False", accept="true")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("RECORDED=enforced", proc.stdout)
        self.assertNotIn("WITHOUT NetworkPolicy enforcement", proc.stderr + proc.stdout)

    def test_unreadable_cluster_is_refused_even_when_accepting(self):
        # Accepting the absence of enforcement is not accepting an unknown
        # cluster state; that refusal stands.
        proc = self._run(status="", accept="true")
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("Could not query NetworkPolicy configuration", proc.stderr + proc.stdout)

    def test_passes_when_dataplane_v2(self):
        proc = self._run(dp="ADVANCED_DATAPATH", legacy_np="False", opt_in="false")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_passes_when_calico_already_enabled(self):
        proc = self._run(dp="", legacy_np="True", opt_in="false")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_refuses_when_cluster_unreadable(self):
        proc = self._run(status="", opt_in="false")
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("Could not query NetworkPolicy configuration", proc.stderr + proc.stdout)
        self.assertNotIn("enforces no NetworkPolicy", proc.stderr + proc.stdout)

    def test_refuses_when_cluster_unreadable_even_with_opt_in(self):
        proc = self._run(status="", opt_in="true")
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("Could not query NetworkPolicy configuration", proc.stderr + proc.stdout)
        self.assertNotIn("enforces no NetworkPolicy", proc.stderr + proc.stdout)

    def test_refuses_web_console_when_absence_is_accepted_on_unenforced_cluster(self):
        proc = self._run(
            dp="",
            legacy_np="False",
            accept="true",
            install_env="PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=true\nWEB_CONSOLE_ENABLED=true\n",
        )
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        out = proc.stderr + proc.stdout
        self.assertIn("requires NetworkPolicy enforcement", out)
        self.assertIn("remove ACCEPT_NO_NETWORK_POLICY=true from install.env", out)

    def test_web_console_over_stale_acceptance_on_enforcing_cluster_proceeds_and_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'printf "RUNNING,ADVANCED_DATAPATH,False\\n"\n'
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=true\n")
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'INSTALL_ENV_FILE="{env_file}"\n'
                'TFVARS_CREATE_CLUSTER="false"\n'
                'parse_args --enable-web-console\n'
                'validate_existing_cluster_opt_in_flags\n'
                'check_existing_cluster_network_policy_preflight p c r\n'
                'note_stale_network_policy_acceptance "$INSTALL_ENV_FILE"\n'
                'echo "RECORDED=$NETWORK_POLICY_ENFORCEMENT"\n'
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file)},
                    bin_dir=str(bin_dir),
                ),
                cwd=str(_REPO_ROOT),
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = proc.stderr + proc.stdout
        self.assertIn("RECORDED=enforced", proc.stdout)
        self.assertIn("records ACCEPT_NO_NETWORK_POLICY=true", out)
        self.assertIn("Remove that line", out)

    def test_refuses_web_console_when_lacking_both_and_no_opt_in(self):
        proc = self._run(
            dp="",
            legacy_np="False",
            opt_in="false",
            install_env="PROJECT_ID=p\nWEB_CONSOLE_ENABLED=true\n",
        )
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        out = proc.stderr + proc.stdout
        self.assertIn("--accept-no-network-policy cannot be used", out)
        self.assertIn("--enable-web-console=false", out)


class GenerateOnlyCrossesTheExistingClusterConsentGatesTest(unittest.TestCase):
    """--generate-only is held to the same existing-cluster refusals as a real run.

    The mode's whole output is terraform.tfvars for an operator to apply, and
    tfvars for a cluster enforcing no NetworkPolicy cannot apply -- the
    gke-cluster module's postcondition rejects them. Reporting
    GENERATE_ONLY_SUCCESS over inputs already known to fail is worse than
    refusing, especially since the refusal names the opt-in flag the apply needs
    anyway. Exempting the mode also splits it from the interactive `g`, which
    install-kube-agents/SKILL.md calls the same choice.

    These read the source rather than running it: the gate is main()'s control
    flow, which the KUBE_AGENTS_SOURCE_ONLY harness cannot drive. The behaviour
    of the two functions themselves is covered by the two classes above.
    """

    _POOLS_CALL = 'check_existing_cluster_node_pools_preflight "$project_id" "$cluster_name" "$region"'
    _NETPOL_CALL = 'check_existing_cluster_network_policy_preflight "$project_id" "$cluster_name" "$region"'
    _PROMPT = "Proceed with automated GKE cluster & Platform Agent provisioning? (Y/n/g)"
    _MODE_BRANCH = "Generate-only: configuration files written"

    def test_neither_preflight_is_conditioned_on_the_mode(self):
        # self.fail rather than assertNotRegex: the latter prints the whole of
        # install.sh as the subject on failure, burying the one line at issue.
        gated = re.search(
            r'if \[ "\$PARAM_GENERATE_ONLY" != "true" \][^\n]*\n(?:[^\n]*\n)*?'
            r"\s*check_existing_cluster_(?:node_pools|network_policy)_preflight",
            _INSTALL_SH.read_text(),
        )
        if gated:
            self.fail(
                "the existing-cluster consent gates sit inside a --generate-only "
                f"exemption, which #1336 added them to prevent: {gated.group(0)!r}"
            )

    def test_both_preflights_run_above_the_confirmation_prompt(self):
        """Above the prompt is what makes the flag and the `g` answer the same choice."""
        text = _INSTALL_SH.read_text()
        pools = text.index(self._POOLS_CALL)
        netpol = text.index(self._NETPOL_CALL)
        prompt = text.index(self._PROMPT)
        mode_branch = text.index(self._MODE_BRANCH)
        self.assertLess(pools, prompt, "the node-pool gate must precede the (Y/n/g) prompt")
        self.assertLess(netpol, prompt, "the NetworkPolicy gate must precede the (Y/n/g) prompt")
        self.assertLess(prompt, mode_branch, "the prompt must precede the generate-only handoff")


class InteractiveNetworkPolicyPromptTest(unittest.TestCase):
    """prompt_existing_cluster_opt_ins on the path an interactive adoption takes.

    This is the prompt a real run reaches: main() calls it before the summary,
    against a Standard cluster with neither Dataplane V2 nor Calico, with no
    flag and no install.env answer. The three answers each have to land in
    the two PARAM_ variables the rest of the run reads.
    """

    def _run(self, answer, dp="", legacy_np="False", autopilot="False", preset=""):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *autopilot.enabled*) printf '{autopilot}\\n' ;;\n"
                "  *node-pools*list*) printf 'default-pool,GKE_METADATA\\n' ;;\n"
                f"  *datapathProvider,networkPolicy.enabled*) printf 'RUNNING,{dp},{legacy_np}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'PARAM_NON_INTERACTIVE="false"\n'
                'PARAM_DRY_RUN="false"\n'
                f"{preset}"
                "has_controlling_tty() { return 0; }\n"
                f'prompt_read() {{ echo "PROMPTED: $1"; printf -v "$2" "%s" "{answer}"; }}\n'
                "prompt_existing_cluster_opt_ins proj cluster region; echo \"rc=$?\"\n"
                'echo "E=${PARAM_ENABLE_NETWORK_POLICY:-unset} A=${PARAM_ACCEPT_NO_NETWORK_POLICY:-unset}"\n'
            )
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)}, bin_dir=str(bin_dir)
                ),
                cwd=str(_REPO_ROOT),
            )

    def test_accept_sets_the_accept_answer(self):
        proc = self._run("a")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("PROMPTED: Choose (e/a/N)", proc.stdout)
        self.assertIn("E=false A=true", proc.stdout)

    def test_enable_sets_the_enable_answer(self):
        proc = self._run("e")
        self.assertIn("E=true A=false", proc.stdout, proc.stderr)

    def test_the_default_answers_neither(self):
        proc = self._run("")
        self.assertIn("PROMPTED", proc.stdout, proc.stderr)
        self.assertIn("E=false A=false", proc.stdout)

    def test_a_recorded_answer_is_not_asked_again(self):
        proc = self._run("a", preset='PARAM_ACCEPT_NO_NETWORK_POLICY="true"\n')
        self.assertNotIn("PROMPTED", proc.stdout, proc.stderr)
        self.assertIn("E=unset A=true", proc.stdout)

    def test_an_enforcing_cluster_is_not_asked(self):
        for dp, legacy_np in (("ADVANCED_DATAPATH", "False"), ("", "True")):
            proc = self._run("a", dp=dp, legacy_np=legacy_np)
            self.assertNotIn("PROMPTED", proc.stdout, (dp, legacy_np, proc.stderr))
            self.assertIn("E=unset A=unset", proc.stdout)

    def test_web_console_removes_accept_choice_and_decline_writes_report(self):
        enable = self._run("e", preset='PARAM_ENABLE_WEB_CONSOLE="true"\n')
        self.assertEqual(enable.returncode, 0, enable.stderr + enable.stdout)
        self.assertIn("not available on this run", enable.stdout + enable.stderr)
        self.assertIn("PROMPTED: Choose (e/N)", enable.stdout)
        self.assertNotIn("Choose (e/a/N)", enable.stdout)
        self.assertIn("E=true A=false", enable.stdout)

        decline = self._run(
            "n",
            preset='PARAM_ENABLE_WEB_CONSOLE="true"\nwrite_json_report() { echo "REPORT=$1"; }\n',
        )
        self.assertEqual(decline.returncode, 1, decline.stderr + decline.stdout)
        self.assertIn("PROMPTED: Choose (e/N)", decline.stdout)
        self.assertIn("REPORT=REFUSED_MISSING_NETWORK_POLICY", decline.stdout)
        self.assertNotIn("rc=", decline.stdout)


class SettleNetworkPolicyAcceptanceTest(unittest.TestCase):
    """settle_network_policy_acceptance: the answer reaches the tfvars and the decision.

    Runs between the prompt and the install.env bootstrap. An accept answered
    at the prompt has to regenerate terraform.tfvars, since the generator ran
    before the prompt and the module's postcondition reads the variable; and
    what install.env then records is the decision from the probe, so a flag
    against an enforcing cluster records nothing and an unreadable cluster
    decides nothing.
    """

    def _run(self, param="", env_accept="", dp="", legacy_np="False", status="RUNNING"):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *datapathProvider,networkPolicy.enabled*) printf '{status},{dp},{legacy_np}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            preset = f'PARAM_ACCEPT_NO_NETWORK_POLICY="{param}"\n' if param else ""
            preset += f"export ACCEPT_NO_NETWORK_POLICY={env_accept}\n" if env_accept else ""
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                # The generator has run by then and found the cluster outside state.
                'TFVARS_CREATE_CLUSTER="false"\n'
                f"{preset}"
                'write_tfvars_from_state() { echo "REGENERATED $1 $2 accept=$ACCEPT_NO_NETWORK_POLICY key=${KUBE_AGENTS_GENERATE_API_SERVER_KEY:-}"; }\n'
                "settle_network_policy_acceptance proj cluster region /tmp/t.tfvars 0.5.0; echo \"rc=$?\"\n"
                'echo "DECISION=${NETWORK_POLICY_ENFORCEMENT:-none} ENV=${ACCEPT_NO_NETWORK_POLICY:-unset}"\n'
            )
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)}, bin_dir=str(bin_dir)
                ),
                cwd=str(_REPO_ROOT),
            )

    def test_an_answer_at_the_prompt_regenerates_and_records(self):
        proc = self._run(param="true")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("REGENERATED /tmp/t.tfvars 0.5.0 accept=true key=true", proc.stdout)
        self.assertIn("DECISION=absent-accepted ENV=true", proc.stdout)

    def test_a_flag_already_in_the_environment_does_not_regenerate(self):
        # The first generator pass already saw it.
        proc = self._run(param="true", env_accept="true")
        self.assertNotIn("REGENERATED", proc.stdout, proc.stderr)
        self.assertIn("DECISION=absent-accepted", proc.stdout)

    def test_no_answer_touches_nothing(self):
        proc = self._run()
        self.assertNotIn("REGENERATED", proc.stdout, proc.stderr)
        self.assertIn("DECISION=none ENV=unset", proc.stdout)

    def test_the_flag_against_an_enforcing_cluster_decides_nothing(self):
        for dp, legacy_np in (("ADVANCED_DATAPATH", "False"), ("", "True")):
            proc = self._run(param="true", dp=dp, legacy_np=legacy_np)
            self.assertIn("DECISION=none", proc.stdout, (dp, legacy_np, proc.stderr))

    def test_an_unreadable_cluster_decides_nothing(self):
        # The preflight refuses it a few steps on; recording an acceptance
        # for a cluster nobody read would be a waiver with no decision behind it.
        proc = self._run(param="true", status="")
        self.assertIn("DECISION=none", proc.stdout, proc.stderr)

    def test_web_console_refuses_before_bootstrap_writes_install_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                '  *autopilot.enabled*) printf "True\\n" ;;\n'
                '  *datapathProvider,networkPolicy.enabled*) printf "RUNNING,,False\\n" ;;\n'
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "empty.env"
            empty_env.write_text("")
            empty_env.chmod(0o600)
            install_env = pathlib.Path(tmp) / "install.env"
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'INSTALL_ENV_FILE="{install_env}"\n'
                'TFVARS_CREATE_CLUSTER="false"\n'
                'PARAM_NON_INTERACTIVE="true"\n'
                'PARAM_DRY_RUN="false"\n'
                'write_json_report() { echo "REPORT=$1"; }\n'
                'parse_args -y --enable-web-console\n'
                'prompt_existing_cluster_opt_ins proj cluster region\n'
                'settle_network_policy_acceptance proj cluster region /tmp/t.tfvars 0.5.0\n'
                'bootstrap_install_env_file "$INSTALL_ENV_FILE" 0.5.0\n'
            )
            first = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)},
                    bin_dir=str(bin_dir),
                ),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(first.returncode, 1, first.stderr + first.stdout)
            self.assertIn("REPORT=REFUSED_MISSING_NETWORK_POLICY", first.stdout)
            self.assertFalse(
                install_env.exists(),
                "a refused first install with --enable-web-console must not leave install.env behind",
            )
            # Because no stale install.env was written, a follow-up run with
            # --accept-no-network-policy (omitting --enable-web-console) succeeds.
            second_body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'INSTALL_ENV_FILE="{install_env}"\n'
                'TFVARS_CREATE_CLUSTER="false"\n'
                'parse_args -y --accept-no-network-policy\n'
                'validate_existing_cluster_opt_in_flags\n'
                'check_existing_cluster_network_policy_preflight proj cluster region\n'
                'echo "SECOND_OK=$NETWORK_POLICY_ENFORCEMENT"\n'
            )
            second = subprocess.run(
                ["bash", "-c", second_body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)},
                    bin_dir=str(bin_dir),
                ),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
            self.assertIn("SECOND_OK=absent-accepted", second.stdout)


class AcceptedAbsenceOutlivesTheRunTest(unittest.TestCase):
    """An accepted install without NetworkPolicy enforcement has to survive the run (#1682).

    Three things carry it. install.env, or upgrade.sh's generator emits
    accept_no_network_policy = false and the module refuses the plan the install
    already passed; terraform.tfvars, which the module's postcondition reads and
    which was generated before the interactive prompt could answer; and the
    PlatformAgent annotation the composition stamps. These read main()'s control
    flow, which the KUBE_AGENTS_SOURCE_ONLY harness cannot drive.
    """

    _OPT_IN_PROMPT_CALL = 'prompt_existing_cluster_opt_ins "$project_id" "$cluster_name" "$region"'
    _BOOTSTRAP_CALL = 'bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"'
    _SETTLE_CALL = 'settle_network_policy_acceptance "$project_id" "$cluster_name" "$region" "$tfvars_file" "$image_tag"'

    def test_the_answer_is_settled_between_the_prompt_and_the_bootstrap(self):
        """settle_network_policy_acceptance (behaviour: SettleNetworkPolicyAcceptanceTest)
        has to run after the prompt that can produce the answer and before the
        bootstrap that records it."""
        text = _INSTALL_SH.read_text()
        settle = text.index(self._SETTLE_CALL)
        self.assertLess(text.index(self._OPT_IN_PROMPT_CALL), settle)
        self.assertLess(settle, text.index(self._BOOTSTRAP_CALL))

    def _note(self, env_contents, decision, func="note_unrecorded_network_policy_acceptance"):
        """Run one of the install.env notes against a file with the given contents.

        `decision` is the value NETWORK_POLICY_ENFORCEMENT holds by then: the
        notes key off what the run decided, not off the flag, so that a flag
        passed against a cluster that already enforces records nothing.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(env_contents)
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'NETWORK_POLICY_ENFORCEMENT="{decision}"\n'
                f'{func} "{env_file}"\n'
            )
            # PARAM_NON_INTERACTIVE and no TTY: the agent-driven shape, which
            # is where the interview-answer warning deliberately stays silent.
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file)}),
                cwd=str(_REPO_ROOT),
            )

    def test_an_unrecorded_acceptance_is_reported_without_a_tty(self):
        """A pre-existing install.env without the key gets the warning, not silence."""
        proc = self._note("PROJECT_ID=p\n", "absent-accepted")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("Add ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout)

    def test_an_acceptance_the_file_records_as_false_is_reported(self):
        proc = self._note("PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=false\n", "absent-accepted")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("Add ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout)

    def test_a_recorded_acceptance_is_not_nagged(self):
        proc = self._note("PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=true\n", "absent-accepted")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotIn("Add ACCEPT_NO_NETWORK_POLICY", proc.stderr + proc.stdout)

    def test_a_flag_against_an_enforcing_cluster_records_nothing(self):
        # The decision, not the flag: enforced means nothing was accepted, so
        # the file is not asked to carry a standing waiver of the module's check.
        for decision in ("enforced", "enabled-by-install", ""):
            proc = self._note("PROJECT_ID=p\n", decision)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertNotIn("ACCEPT_NO_NETWORK_POLICY", proc.stderr + proc.stdout, decision)

    def test_a_stale_recorded_acceptance_is_reported_once_the_cluster_enforces(self):
        # The converse note, so the key retires: confined later, the file still
        # says accepted, and every later upgrade would waive the postcondition.
        for decision in ("enforced", "enabled-by-install"):
            proc = self._note(
                "PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=true\n", decision,
                func="note_stale_network_policy_acceptance",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("records ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout, decision)
            self.assertIn("Remove that line", proc.stderr + proc.stdout, decision)

    def test_the_stale_note_stays_quiet_while_the_acceptance_holds(self):
        for contents, decision in (
            ("PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=true\n", "absent-accepted"),
            ("PROJECT_ID=p\n", "enforced"),
            ("PROJECT_ID=p\nACCEPT_NO_NETWORK_POLICY=false\n", "enforced"),
        ):
            proc = self._note(contents, decision, func="note_stale_network_policy_acceptance")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertNotIn("Remove that line", proc.stderr + proc.stdout, (contents, decision))

    def test_the_stale_note_runs_after_the_preflight_and_after_calico_goes_on(self):
        text = _INSTALL_SH.read_text()
        first = text.index('note_stale_network_policy_acceptance "$INSTALL_ENV_FILE"')
        second = text.index('note_stale_network_policy_acceptance "$INSTALL_ENV_FILE"', first + 1)
        self.assertLess(text.index('check_existing_cluster_network_policy_preflight "$project_id"'), first)
        self.assertLess(text.index('ensure_existing_cluster_network_policy "$project_id"'), second)

    def test_install_env_bootstrap_records_the_calendar_mode_advice_key(self):
        """A fresh install.env carries ENABLE_CALENDAR_MODE_ADVICE: the default
        when nothing set it, the loaded value when install.env did. The key
        has no flag and no interview question, so this write is the one place
        a first install records it for the upgrades that follow."""
        for exported, expected in (("", "ENABLE_CALENDAR_MODE_ADVICE=false"), ("true", "ENABLE_CALENDAR_MODE_ADVICE=true")):
            with tempfile.TemporaryDirectory() as tmp:
                dest = pathlib.Path(tmp) / "install.env"
                body = (
                    f'source "{_INSTALLER_COMMON}"\n'
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                    'PARAM_DRY_RUN="false"\n'
                    + (f"export ENABLE_CALENDAR_MODE_ADVICE={exported}\n" if exported else "")
                    + f'bootstrap_install_env_file "{dest}" 0.5.0\n'
                )
                empty = pathlib.Path(tmp) / "loaded.env"
                empty.write_text("")
                proc = subprocess.run(
                    ["bash", "-c", body],
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty)}),
                    cwd=str(_REPO_ROOT),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn(expected, dest.read_text(), (exported, dest.read_text()))

    def test_install_env_bootstrap_records_the_decision_not_the_flag(self):
        """A fresh install.env carries the key only when enforcement was absent and accepted."""
        for decision, expected in (("absent-accepted", True), ("enforced", False), ("", False)):
            with tempfile.TemporaryDirectory() as tmp:
                dest = pathlib.Path(tmp) / "install.env"
                body = (
                    f'source "{_INSTALLER_COMMON}"\n'
                    f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                    'PARAM_DRY_RUN="false"\n'
                    "export ACCEPT_NO_NETWORK_POLICY=true\n"
                    f'NETWORK_POLICY_ENFORCEMENT="{decision}"\n'
                    f'bootstrap_install_env_file "{dest}" 0.5.0\n'
                )
                empty = pathlib.Path(tmp) / "loaded.env"
                empty.write_text("")
                proc = subprocess.run(
                    ["bash", "-c", body],
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty)}),
                    cwd=str(_REPO_ROOT),
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertTrue(dest.exists(), proc.stderr + proc.stdout)
                self.assertEqual(
                    "ACCEPT_NO_NETWORK_POLICY=true" in dest.read_text(), expected, (decision, dest.read_text())
                )


    def test_the_note_runs_when_install_env_already_exists(self):
        """Behaviour: bootstrap against a file that exists calls the note and writes nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "install.env"
            dest.write_text("PROJECT_ID=p\n")
            empty = pathlib.Path(tmp) / "loaded.env"
            empty.write_text("")
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'PARAM_DRY_RUN="false"\n'
                'NETWORK_POLICY_ENFORCEMENT="absent-accepted"\n'
                f'bootstrap_install_env_file "{dest}" 0.5.0\n'
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty)}),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("Add ACCEPT_NO_NETWORK_POLICY=true", proc.stderr + proc.stdout)
            self.assertEqual(dest.read_text(), "PROJECT_ID=p\n")

    def test_an_unset_answer_is_not_exported_as_false(self):
        """An exported "false" is an answer to the prompt gates, which read
        ${PARAM_...:-${ACCEPT_NO_NETWORK_POLICY:-}}: unconditional export silenced
        the interactive three-way prompt on every run without the flag."""
        text = _INSTALL_SH.read_text()
        self.assertNotIn('export ACCEPT_NO_NETWORK_POLICY="${PARAM_ACCEPT_NO_NETWORK_POLICY:-false}"', text)
        self.assertIn(
            'if [ -n "${PARAM_ACCEPT_NO_NETWORK_POLICY:-}" ]; then\n'
            '    export ACCEPT_NO_NETWORK_POLICY="$PARAM_ACCEPT_NO_NETWORK_POLICY"',
            text,
        )

    def test_the_composition_stamps_the_annotation_from_what_the_module_read(self):
        main_tf = (_REPO_ROOT / "terraform" / "examples" / "full-install" / "main.tf").read_text()
        self.assertIn('"kubeagents.x-k8s.io/network-policy-enforcement" = "absent-accepted"', main_tf)
        self.assertIn("module.gke_cluster.network_policy_enforced ? {}", main_tf)
        self.assertRegex(main_tf, r"accept_no_network_policy\s+= var\.accept_no_network_policy")


class SummarizeExistingClusterMutationsTest(unittest.TestCase):
    """summarize_existing_cluster_mutations outputs expected lines for adoption."""

    def _run(
        self,
        autopilot="false",
        enc_state="ENCRYPTED",
        pool="p.svc.id.goog",
        node_pools="p1,GKE_METADATA",
        dp="ADVANCED_DATAPATH",
        legacy_np="False",
        status="RUNNING",
        accept="",
        env_overrides=None,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f"  *autopilot.enabled*) printf '{autopilot}\\n' ;;\n"
                f"  *databaseEncryption.state*) printf '{enc_state}\\n' ;;\n"
                f"  *workloadIdentityConfig.workloadPool*) printf '{pool}\\n' ;;\n"
                f"  *node-pools*list*) printf '{node_pools}\\n' ;;\n"
                f"  *datapathProvider,networkPolicy.enabled*) printf '{status},{dp},{legacy_np}\\n' ;;\n"
                f"  *datapathProvider*) printf '{dp}\\n' ;;\n"
                f"  *networkPolicy.enabled*) printf '{legacy_np}\\n' ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            accept_line = f'PARAM_ACCEPT_NO_NETWORK_POLICY="{accept}"\n' if accept else ""
            body = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f"{accept_line}"
                "summarize_existing_cluster_mutations p c r true\n"
            )
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env), **(env_overrides or {})},
                    bin_dir=str(bin_dir),
                ),
                cwd=str(_REPO_ROOT),
            )

    def test_summary_reflects_probed_state(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("CMEK Database Encryption", proc.stdout)
        self.assertIn("Workload Identity Pool", proc.stdout)
        self.assertIn("Node Pool Metadata", proc.stdout)
        self.assertIn("NetworkPolicy Enforcement", proc.stdout)
        self.assertIn("gVisor Sandbox Node Pool", proc.stdout)

    def test_summary_reflects_refused_network_policy_when_missing(self):
        proc = self._run(dp="", legacy_np="False")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NetworkPolicy Enforcement: Refused", proc.stdout)
        self.assertIn("install will abort", proc.stdout)
        self.assertIn("--accept-no-network-policy", proc.stdout)

    def test_summary_reflects_accepted_absence(self):
        proc = self._run(dp="", legacy_np="False", accept="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NetworkPolicy Enforcement: Absent, accepted", proc.stdout)
        self.assertIn("cluster unchanged", proc.stdout)
        self.assertNotIn("install will abort", proc.stdout)

    def test_summary_reflects_refused_node_pool_migration_when_missing(self):
        proc = self._run(node_pools="default-pool,GCE_METADATA")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Node Pool Metadata Migration: Refused", proc.stdout)
        self.assertIn("install will abort", proc.stdout)

    def test_the_gvisor_line_names_the_sizing_inputs_not_a_fixed_shape(self):
        """The pool's shape is decided by the module's sizing inputs, which reach
        the apply as TF_VAR_ lines in install.env that this summary cannot see;
        a line that names a machine type misstates the pool for an install.env
        that sizes it."""
        for env_overrides in ({}, {"TF_VAR_sizing_profile": "fleet"}, {"TF_VAR_gvisor_machine_type": "n2-standard-4"}):
            with self.subTest(env_overrides=env_overrides):
                proc = self._run(env_overrides=env_overrides)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("gVisor Sandbox Node Pool: Will create 'gvisor-pool'", proc.stdout)
                self.assertIn("sizing_profile", proc.stdout)
                self.assertIn("install.env", proc.stdout)
                self.assertNotRegex(proc.stdout, r"[a-z][0-9]+[a-z]*-(standard|highmem|highcpu)-[0-9]+")

    def test_summary_reflects_unreadable_network_policy(self):
        proc = self._run(status="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("NetworkPolicy Enforcement: Skipped (could not query cluster network policy state)", proc.stdout)



class MissingPemAgainstKmsTest(unittest.TestCase):
    """resolve_missing_pem_against_kms, the step 8 decision on a .pem that is gone.

    The installer's own docs tell the operator to delete the private key once
    it is in Cloud KMS, and install.env keeps naming it, so a missing file has
    to mean "already imported" whenever the signing key can prove it and
    "nothing left to import with" when it cannot. Getting that backwards is
    silent in both directions: the wrong answer either aborts every re-run of a
    working install, or lets one proceed to an apply that will never have a key.

    Exercised directly rather than through main(): step 8 sits behind cluster
    creation, so nothing in this suite can reach it, and while this decision was
    a block inside main() an inverted test left all 398 tests passing.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp = pathlib.Path(tmp.name)
        self._empty_install_env = self._tmp / "install.env"
        self._empty_install_env.write_text("")
        self._probe_log = self._tmp / "probe.log"

    def _probe_args(self):
        """What the stubbed KMS lookup was asked, or "" if it was never called."""
        return self._probe_log.read_text() if self._probe_log.exists() else ""

    def _resolve(self, pem_path, enabled_version, region="us-central1-a", overrides=""):
        """Run the resolver over `pem_path` with the KMS probe stubbed.

        The stub records its arguments in a file rather than on stderr: the
        resolver wraps the lookup in `2>/dev/null` -- deliberately, so a re-run
        against a key that is not there yet stays quiet -- and that would
        swallow them. Recording them at all is what makes reading the wrong
        keyring, or skipping the zonal-to-regional reduction, visible here
        instead of only against a live project.
        """
        script = (
            f'{_SOURCE_INSTALLER_COMMON}'
            "kms_key_enabled_version() { "
            f'echo "key=$1 ring=$2 loc=$3 proj=$4" > "{self._probe_log}"; '
            f'echo "{enabled_version}"; '
            "}; "
            f'{overrides}'
            f'PARAM_GITHUB_PEM_PATH="{pem_path}"; '
            # install.sh runs under `set -Eeuo pipefail` with an ERR trap armed
            # at source time, so the call has to sit in an OR list: a bare one
            # that returns 1 aborts this harness with an abort banner before it
            # can report what the resolver did to the path.
            'rc=0; '
            f'resolve_missing_pem_against_kms "{region}" "p1" || rc=$?; '
            'echo "PEM=[$PARAM_GITHUB_PEM_PATH] RC=$rc"; '
            "exit $rc"
        )
        setup = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{script}\n'
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}),
            cwd=str(_REPO_ROOT),
            stdin=subprocess.DEVNULL,
            timeout=60,
        )

    def test_a_pem_that_is_still_on_disk_is_left_alone_without_asking_kms(self):
        """The common case must not spend a KMS round trip, nor rewrite the path."""
        pem = self._tmp / "app.pem"
        pem.write_text("key")
        proc = self._resolve(str(pem), "3")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"PEM=[{pem}] RC=0", proc.stdout)
        self.assertEqual("", self._probe_args(), "an existing file must not be checked against KMS")
        self.assertNotIn("ignoring missing local PEM path", proc.stdout)

    def test_an_empty_pem_path_is_not_treated_as_a_missing_file(self):
        """An install without the minter carries no path, and must not be failed for it."""
        proc = self._resolve("", "")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("PEM=[] RC=0", proc.stdout)
        self.assertEqual("", self._probe_args())

    def test_a_missing_pem_is_ignored_when_the_signing_key_has_an_enabled_version(self):
        """The re-run case: the key proves the import already happened.

        The path is cleared rather than kept, because everything downstream in
        step 8 copies it and would otherwise try to import a file that is gone.
        The probe's arguments are asserted too: the keyring and key have to be
        the minter's own, and a zonal --region has to arrive as a KMS location.
        """
        proc = self._resolve("/tmp/deleted-after-import-12345.pem", "3")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("PEM=[] RC=0", proc.stdout)
        self.assertIn("already has an ENABLED version (3)", proc.stdout)
        self.assertIn(
            "key=github-token-minter-key ring=github-token-minter-keyring loc=us-central1 proj=p1",
            self._probe_args(),
        )

    def test_a_missing_pem_is_fatal_when_the_signing_key_has_no_enabled_version(self):
        """Nothing to import and nothing imported: say so instead of continuing.

        The apply that follows enables the minter, whose Deployment cannot pass
        readiness without a key, and the composition's helm release waits on it
        -- so proceeding here buys a wedged install rather than a partial one.
        """
        proc = self._resolve("/tmp/never-existed-12345.pem", "", overrides="gcloud() { return 1; }; ")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("GitHub App private key PEM file does not exist", combined)
        self.assertIn("has no ENABLED version, so the import still needs that file", combined)
        self.assertIn("PEM=[/tmp/never-existed-12345.pem] RC=1", proc.stdout)

    def test_a_missing_pem_names_the_restore_when_the_key_versions_are_scheduled(self):
        """A key whose versions a destroy scheduled needs a restore, not the PEM again."""
        proc = self._resolve(
            "/tmp/never-existed-12345.pem", "",
            overrides='kms_key_scheduled_version() { echo 2; }; ',
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("Its versions are scheduled for destruction", combined)
        self.assertIn("gcloud kms keys versions restore <version> --key github-token-minter-key", combined)
        self.assertNotIn("the import still needs that file", combined)

    def test_a_missing_pem_names_the_enable_when_the_key_versions_are_disabled(self):
        """A key a restore left DISABLED needs an enable, not the PEM again."""
        proc = self._resolve(
            "/tmp/never-existed-12345.pem", "",
            overrides='kms_key_scheduled_version() { echo ""; }; kms_key_disabled_version() { echo 1; }; ',
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("Its versions are disabled", combined)
        self.assertIn("gcloud kms keys versions enable <version> --key github-token-minter-key", combined)
        self.assertNotIn("the import still needs that file", combined)

    def test_an_overridden_keyring_and_key_are_what_kms_is_asked_about(self):
        """--kms-keyring/--kms-key must reach the probe, or the fallback checks the wrong key."""
        proc = self._resolve(
            "/tmp/deleted-after-import-12345.pem",
            "7",
            overrides='PARAM_KMS_KEYRING="custom-ring"; PARAM_KMS_KEY="custom-key"; ',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("key=custom-key ring=custom-ring ", self._probe_args())
        self.assertIn("Cloud KMS key custom-ring/custom-key already has an ENABLED version (7)", proc.stdout)


class ImportGithubPemKmsKeyTest(unittest.TestCase):
    """The KMS signing key import_github_pem creates for the token minter.

    KMS refuses an import-only key created without
    --skip-initial-version-creation -- `INVALID_ARGUMENT: Import-only keys
    must skip initial version creation` -- which made the minter impossible
    to provision at all. The flag sits mid-way through a five-line wrapped
    invocation, so dropping it again would look like nothing in a diff.
    """

    # The version of the `go` stub each run gets unless the test names one. No
    # release of Go has it, so the line the installer prints for this version
    # tells the stub from a host's own Go, and it is above each minimum the
    # installer can ask for.
    _STUB_GO_VERSION = "1.99.0"
    # What the `git` stub says for a clone that the test did not ask to fail.
    _NO_CLONE_ASKED = "the git stub of this test: the run cloned, and the test did not pass git_clone_fails"

    def _run(self, creates_fail=False, describe_fails=True, go_version=_STUB_GO_VERSION, git_clone_fails=False,
             keyrings_fail_first=0, keys_fail_first=0, keys_describe_fail_first=0, fail_msg=None, env_overrides=None,
             cluster=""):
        """import_github_pem against a stub gcloud that records every call.

        By default the stub reports no ENABLED key version, so the import is
        not short-circuited, and fails `keys describe`, which takes the
        could-not-be-confirmed branch. That branch returns before the Minty
        CLI clone, which is what keeps this a unit test.

        creates_fail makes both `kms … create` calls exit non-zero on stderr,
        the way KMS answers a re-run once the keyring exists. That is the only
        path that exercises the error capture at all, so the default of 0
        leaves it untested -- see the ERR-trap test below.

        describe_fails=False confirms the key instead, which is the only way
        past that branch and into the import itself. The import shells out to
        two tools. Each run gets a `go` stub, and go_version is the version it
        prints: import_github_pem asks for `go` before it creates the key, so
        without the stub the host's Go decides the outcome, and a host with
        none gets auto_install_tool, which installs Go through Homebrew or apt
        where it can. Each run also gets a `git` stub whose clone fails:
        without it a real `git clone` would reach the network.
        git_clone_fails makes the stub fail as a remote that cannot be read; a
        run that clones without it gets _NO_CLONE_ASKED. The too-old Go and the
        failed clone are deliberate, not incidental -- the paths below exist
        precisely for when those tools disappoint.
        """
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            pem = pathlib.Path(tmp) / "app.pem"
            pem.write_text("-----BEGIN RSA PRIVATE KEY-----\n")
            create_case = (
                "  *'kms keyrings create'* | *'kms keys create'*)\n"
                "    echo 'ALREADY_EXISTS: it already exists' >&2; exit 1 ;;\n"
                if creates_fail
                else ""
            )
            describe_case = ""
            if keys_describe_fail_first > 0:
                describe_case = (
                    f'  *\'kms keys describe\'*)\n'
                    f'    d_count=$(grep -c "kms keys describe" "{log}" || true)\n'
                    f'    if [ "$d_count" -le {keys_describe_fail_first} ]; then\n'
                    f'      echo "{fail_msg or "ERROR: (gcloud.kms) Error 403: Google Cloud KMS API has not been used in project a-project before or it is disabled."}" >&2; exit 1\n'
                    f'    fi ;;\n'
                )
            elif describe_fails:
                describe_case = "  *'kms keys describe'*) exit 1 ;;\n"
            fail_403 = (
                fail_msg or
                "ERROR: (gcloud.kms) Error 403: Google Cloud KMS API "
                "has not been used in project a-project before or it is disabled."
            )
            keyrings_fail_block = ""
            if keyrings_fail_first > 0:
                keyrings_fail_block = (
                    f'  *\'kms keyrings create\'*)\n'
                    f'    kr_count=$(grep -c "kms keyrings create" "{log}" || true)\n'
                    f'    if [ "$kr_count" -le {keyrings_fail_first} ]; then\n'
                    f'      echo "{fail_403}" >&2; exit 1\n'
                    f'    fi ;;\n'
                )
            keys_fail_block = ""
            if keys_fail_first > 0:
                keys_fail_block = (
                    f'  *\'kms keys create\'*)\n'
                    f'    k_count=$(grep -c "kms keys create" "{log}" || true)\n'
                    f'    if [ "$k_count" -le {keys_fail_first} ]; then\n'
                    f'      echo "{fail_403}" >&2; exit 1\n'
                    f'    fi ;;\n'
                )
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' \"$*\" >> '{log}'\n"
                'case "$*" in\n'
                "  *'kms keys versions list'*) exit 0 ;;\n"
                f"{describe_case}"
                f"{keyrings_fail_block}"
                f"{keys_fail_block}"
                f"{create_case}"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            go = bin_dir / "go"
            go.write_text(
                "#!/usr/bin/env bash\n"
                f'[ "$1" = version ] && echo "go version go{go_version} linux/amd64" && exit 0\n'
                "exit 0\n"
            )
            go.chmod(go.stat().st_mode | stat.S_IEXEC)
            clone_error = "fatal: could not read from remote repository" if git_clone_fails else self._NO_CLONE_ASKED
            git = bin_dir / "git"
            git.write_text(
                "#!/usr/bin/env bash\n"
                "case \"$*\" in\n"
                f"  *clone*) echo '{clone_error}' >&2; exit 128 ;;\n"
                "esac\n"
                "exit 0\n"
            )
            git.chmod(git.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'source "{_INSTALLER_COMMON}"\n'
                "GITOPS_ORG=an-org GITOPS_REPO=a-repo GITHUB_APP_ID=12345 "
                f'GITHUB_PEM_PATH="{pem}" import_github_pem a-project us-central1-a {cluster}\n'
            )
            merged_env = {"KMS_API_PROPAGATION_WAIT_SECONDS": "0"}
            if env_overrides:
                merged_env.update(env_overrides)
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    bin_dir=str(bin_dir),
                    overrides=merged_env,
                    absent=["KMS_API_PROPAGATION_ATTEMPTS", "KMS_API_PROPAGATION_PATTERN"],
                ),
                cwd=str(_REPO_ROOT),
                timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
            )
            calls = log.read_text().splitlines() if log.exists() else []
            return proc, calls

    def test_the_go_the_import_asks_is_the_stub_whatever_the_host_has(self):
        """A run asks the `go` stub, with Go on the host or without: the installer names the stub's version."""
        proc, _ = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"Go {self._STUB_GO_VERSION} meets the minimum", proc.stdout + proc.stderr)

    def test_the_git_the_import_asks_is_the_stub_whatever_the_host_has(self):
        """A run that goes on to the clone asks the `git` stub: the host's git would clone over the network."""
        proc, _ = self._run(describe_fails=False)
        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, combined)
        self.assertIn(self._NO_CLONE_ASKED, combined)

    def test_the_key_is_created_with_this_installs_owner_labels(self):
        """The apply's adoption step refuses an unlabelled key it doesn't hold (#3504)."""
        proc, calls = self._run(cluster="ka-today-1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        creates = [c for c in calls if "kms keys create" in c]
        self.assertEqual(len(creates), 1, calls)
        self.assertIn("--labels=kube-agents-cluster=ka-today-1,kube-agents-namespace=kubeagents-system", creates[0])

    def test_the_import_only_key_is_created_skipping_the_initial_version(self):
        proc, calls = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        creates = [c for c in calls if "kms keys create" in c]
        self.assertEqual(
            len(creates), 1, f"expected exactly one `kms keys create`, got: {calls}"
        )
        create = creates[0]
        for flag in (
            "--skip-initial-version-creation",
            "--import-only",
            "--purpose=asymmetric-signing",
        ):
            self.assertIn(
                flag,
                create,
                f"`gcloud kms keys create` must pass {flag}; KMS rejects an "
                f"import-only key without --skip-initial-version-creation. Call: {create}",
            )

    def test_a_zonal_region_is_reduced_to_the_kms_region(self):
        """KMS locations are regional. The caller passes install.sh's --gcp-region,
        which may be a zone."""
        _, calls = self._run()
        creates = [c for c in calls if "kms keys create" in c]
        self.assertIn("--location=us-central1 ", creates[0] + " ", creates)

    def test_a_key_that_cannot_be_confirmed_warns_instead_of_importing(self):
        """The describe assertion, not the create, is what surfaces a failure.

        Without it the run continues to the PEM import and fails two steps
        later against a key that is not there.
        """
        proc, calls = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # install.sh's print_warning / print_info write to stdout.
        self.assertIn("could not be confirmed to exist", proc.stdout)
        self.assertIn("--skip-initial-version-creation", proc.stdout)
        self.assertEqual(
            [c for c in calls if "versions import" in c],
            [],
            "the PEM must not be imported into a key that could not be confirmed",
        )

    def test_a_failing_create_is_reported_without_a_spurious_abort_banner(self):
        """"Already exists" is the expected answer on a re-run, not an abort.

        install.sh:54 installs an ERR trap, and bash 3.2 -- macOS's /bin/bash,
        the curl|bash audience -- runs an inherited ERR trap inside a command
        substitution even when `|| true` handles the failure outside it. Without
        `trap - ERR` in the substitution the ordinary re-run prints on_error's
        fatal banner twice and leaves a FAILED install report behind, while the
        install carries on regardless.
        """
        proc, _ = self._run(creates_fail=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertNotIn(
            "Error encountered",
            combined,
            "a handled `gcloud kms ... create` failure must not fire the ERR trap; "
            "add `trap - ERR` inside the command substitution",
        )
        # The other half of the hunk's purpose: the captured stderr is surfaced
        # rather than discarded, which is what 2>/dev/null used to hide.
        self.assertIn("ALREADY_EXISTS: it already exists", proc.stdout)

    def test_the_manual_import_recipe_is_printed_before_go_is_installed(self):
        """auto_install_tool's exit is a dead end, so the recipe has to come first.

        On a host with neither brew nor apt -- which is exactly where the
        install cannot succeed -- auto_install_tool exhausts its branches and
        ends the run with `exit 1` from inside itself. Nothing after the call
        site runs, so an operator told "install go manually" is told nothing
        about the thing they were installing it for. The `minty tools
        import-pk` invocation is the one output that makes that host
        recoverable: the key can be imported from anywhere, including a
        machine that is not this one.

        Ordering is the assertion, not presence. A recipe printed after the
        call site is a recipe nobody sees.
        """
        with tempfile.TemporaryDirectory() as tmp:
            # No go, no brew, no apt-get, no sudo: the shape of a host
            # auto_install_tool has no route on. PATH is replaced rather than
            # prepended, so a developer's own Go toolchain cannot satisfy the
            # `command -v go` this test needs to fail.
            bin_dir = create_minimal_tools_bin(tmp)
            pem = pathlib.Path(tmp) / "app.pem"
            pem.write_text("-----BEGIN RSA PRIVATE KEY-----\n")
            gcloud = bin_dir / "gcloud"
            # Reports no ENABLED key version, so the import is not skipped.
            gcloud.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *'kms keys versions list'*) exit 0 ;;\n"
                "esac\n"
                "exit 0\n"
            )
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'source "{_INSTALLER_COMMON}"\n'
                # Non-interactive, because the interactive arm of
                # auto_install_tool prompts on /dev/tty and would hang here.
                # Its answer is the same "y" that arm assumes.
                "PARAM_NON_INTERACTIVE=true GITOPS_ORG=an-org GITOPS_REPO=a-repo "
                f'GITHUB_APP_ID=12345 GITHUB_PEM_PATH="{pem}" '
                "import_github_pem a-project us-central1-a\n"
            )
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=120,
                env=get_isolated_test_env(overrides={"PATH": str(bin_dir)}),
                cwd=str(_REPO_ROOT),
            )

        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, f"the run must stop here:\n{combined}")
        dead_end = proc.stdout.find("Tool 'go' is still missing")
        self.assertNotEqual(
            dead_end, -1, f"expected auto_install_tool to give up:\n{combined}"
        )
        recipe = proc.stdout.find("import the key by hand instead:")
        self.assertNotEqual(
            recipe,
            -1,
            "a host that cannot install Go must still be told how to import the "
            f"key: print the recipe before auto_install_tool.\n{combined}",
        )
        self.assertLess(
            recipe,
            dead_end,
            "the recipe is printed after the call that ends the run, so it never "
            f"reaches the operator.\n{combined}",
        )
        # The recipe has to be runnable: the real path, not the placeholder.
        self.assertIn("tools import-pk", proc.stdout)
        self.assertIn(f"-private-key=@{pem}", proc.stdout)
        self.assertNotIn("-private-key=@<path-to-pem>", proc.stdout)

    def test_a_go_too_old_for_the_cli_stops_the_import_instead_of_building(self):
        """The floor has to end the import, not warn and carry on.

        `apt-get install golang-go` leaves Go 1.19 behind on Debian 12 and
        Ubuntu 22.04, and auto_install_tool judges success by `command -v`,
        which such a toolchain answers. Continuing spends `retry 6 5` on a
        build that cannot satisfy the CLI's go.mod and then advises retrying
        the same command by hand.

        Asserted on the KMS calls too: returning here has to happen before the
        keyring and key are created, so a host that cannot import is not left
        holding an empty import-only key.
        """
        proc, calls = self._run(go_version="1.19.8")
        self.assertEqual(proc.returncode, 1, f"the import must fail:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("too old to build the Minty CLI", proc.stdout + proc.stderr)
        self.assertEqual(
            [],
            [c for c in calls if "kms keyrings create" in c or "kms keys create" in c],
            f"the floor must stop the import before it creates anything:\n{calls}",
        )

    def test_a_failed_minty_import_is_reported_as_a_failure(self):
        """A key that exists but holds nothing is the wedge this return prevents.

        main() turns this into `exit 1` before `terraform apply`, which is the
        point: the apply enables the minter, whose Deployment cannot pass
        readiness without an imported key, and the composition's helm release
        waits on every Deployment. Returning 0 here buys a hung apply instead
        of a named failure.

        The clone is stubbed to fail rather than the CLI itself -- the `go run`
        below it is wrapped in `retry 6 5`, so failing there would cost the
        suite half a minute of sleeps to reach the same branch.
        """
        proc, _ = self._run(describe_fails=False, go_version="1.22.0", git_clone_fails=True)
        self.assertEqual(proc.returncode, 1, f"the import must fail:\n{proc.stdout}\n{proc.stderr}")
        combined = proc.stdout + proc.stderr
        self.assertIn("PEM import failed", combined)
        # The operator is left with a runnable command, not the placeholder.
        self.assertIn("tools import-pk", combined)
        self.assertNotIn("-private-key=@<path-to-pem>", combined)

    def test_import_github_pem_retries_keyring_create_on_kms_propagation_403(self):
        """A Cloud KMS 403 on the keyring create is retried across the propagation window."""
        proc, calls = self._run(keyrings_fail_first=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        self.assertEqual(len(kr_creates), 2, f"expected retry on 403, got calls: {calls}")
        self.assertIn("Cloud KMS was enabled minutes ago and has not finished propagating", proc.stderr)

    def test_import_github_pem_retries_key_create_on_kms_propagation_403(self):
        """A Cloud KMS 403 on the key create is retried across the propagation window."""
        proc, calls = self._run(keys_fail_first=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        k_creates = [c for c in calls if "kms keys create" in c]
        self.assertEqual(len(k_creates), 2, f"expected retry on 403, got calls: {calls}")
        self.assertIn("Cloud KMS was enabled minutes ago and has not finished propagating", proc.stderr)

    def test_import_github_pem_retries_keys_describe_on_kms_propagation_403(self):
        """A Cloud KMS 403 on the key describe check is retried across the propagation window."""
        proc, calls = self._run(describe_fails=False, keys_describe_fail_first=1, git_clone_fails=True)
        # git clone fails after key describe succeeds, verifying it made it past describe check
        self.assertEqual(proc.returncode, 1)
        self.assertIn("PEM import failed", proc.stdout + proc.stderr)
        d_calls = [c for c in calls if "kms keys describe" in c]
        self.assertEqual(len(d_calls), 2, f"expected retry on describe 403, got calls: {calls}")
        self.assertIn("Cloud KMS was enabled minutes ago and has not finished propagating", proc.stderr)

    def test_import_github_pem_does_not_retry_unrelated_api_403(self):
        """A 403 from an unrelated API is not retried."""
        other_403 = (
            "Error 403: Kubernetes Engine API has not been used in "
            "project a-project before or it is disabled."
        )
        proc, calls = self._run(keyrings_fail_first=1, fail_msg=other_403)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        self.assertEqual(len(kr_creates), 1, "unrelated API 403 must not be retried")

    def test_import_github_pem_skips_key_create_when_keyring_create_exhausts_retries(self):
        """When keyring create exhausts its KMS 403 retries, keys create and describe are skipped."""
        proc, calls = self._run(
            keyrings_fail_first=5,
            env_overrides={"KMS_API_PROPAGATION_ATTEMPTS": "2"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        k_creates = [c for c in calls if "kms keys create" in c]
        k_describes = [c for c in calls if "kms keys describe" in c]
        self.assertEqual(len(kr_creates), 2, f"expected 2 attempts before exhaustion, got calls: {calls}")
        self.assertEqual(len(k_creates), 0, "keys create must be skipped after keyring exhaustion")
        self.assertEqual(len(k_describes), 0, "keys describe must be skipped after keyring exhaustion")
        self.assertIn("could not be confirmed to exist", proc.stdout)

    def test_import_github_pem_skips_describe_when_key_create_exhausts_retries(self):
        """When key create exhausts its KMS 403 retries, keys describe is skipped."""
        proc, calls = self._run(
            keys_fail_first=5,
            env_overrides={"KMS_API_PROPAGATION_ATTEMPTS": "2"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        k_creates = [c for c in calls if "kms keys create" in c]
        k_describes = [c for c in calls if "kms keys describe" in c]
        self.assertEqual(len(kr_creates), 1, f"expected 1 keyring attempt, got calls: {calls}")
        self.assertEqual(len(k_creates), 2, f"expected 2 key attempts before exhaustion, got calls: {calls}")
        self.assertEqual(len(k_describes), 0, "keys describe must be skipped after key exhaustion")
        self.assertIn("could not be confirmed to exist", proc.stdout)

    def test_main_turns_a_failed_import_into_a_hard_exit(self):
        """The two returns above are only fatal because main() makes them so.

        Reaching that call costs a live project and a cluster, so this pins the
        wiring rather than executing it: a bare `import_github_pem …` would let
        an install whose key never reached KMS walk into the apply, and the two
        tests above would still pass while it did.
        """
        body = _INSTALL_SH.read_text()
        self.assertIn(
            'import_github_pem "$project_id" "$region" "$cluster_name" || exit 1',
            body,
            "a failed PEM import must stop the run before terraform apply",
        )


class RetryKmsPropagationTest(unittest.TestCase):
    """Direct tests for retry_kms_create in scripts/installer/installer_common.sh."""

    _KMS_403 = (
        "Error: Error creating CryptoKey: googleapi: Error 403: Google Cloud KMS API "
        "has not been used in project 123 before or it is disabled."
    )
    _OLDER_KMS_403 = (
        "Error 403: Cloud Key Management Service (KMS) API has not been used in "
        "project 123 before or it is disabled."
    )

    def _run_cmd(self, script, env_overrides=None):
        merged = {"KMS_API_PROPAGATION_WAIT_SECONDS": "0"}
        if env_overrides:
            merged.update(env_overrides)
        body = f"""
source "{_INSTALLER_COMMON}"
{script}
"""
        return subprocess.run(
            ["bash", "-c", body],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides=merged,
                absent=["KMS_API_PROPAGATION_ATTEMPTS", "KMS_API_PROPAGATION_PATTERN"],
            ),
            cwd=str(_REPO_ROOT),
            timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
        )

    def test_retry_kms_create_retries_and_succeeds(self):
        script = f"""
log=$(mktemp)
stub() {{
  echo call >> "$log"
  count=$(wc -l < "$log")
  if [ "$count" -le 1 ]; then
    echo "{self._KMS_403}" >&2
    exit 1
  fi
  echo "key created"
  exit 0
}}
retry_kms_create stub
rm -f "$log"
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("key created", proc.stdout)
        self.assertIn("Cloud KMS was enabled minutes ago and has not finished propagating", proc.stderr)

    def test_retry_kms_create_retries_older_api_name(self):
        script = f"""
log=$(mktemp)
stub() {{
  echo call >> "$log"
  count=$(wc -l < "$log")
  if [ "$count" -le 1 ]; then
    echo "{self._OLDER_KMS_403}" >&2
    exit 1
  fi
  echo "key created"
  exit 0
}}
retry_kms_create stub
rm -f "$log"
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("key created", proc.stdout)

    def test_retry_kms_create_does_not_retry_other_api_403(self):
        script = """
count=0
stub() {
  count=$((count + 1))
  echo "Error 403: Container API has not been used in project 123 before or it is disabled." >&2
  exit 1
}
retry_kms_create stub
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("attempt 2", proc.stderr)

    def test_retry_kms_create_does_not_retry_already_exists(self):
        script = """
count=0
stub() {
  count=$((count + 1))
  echo "ALREADY_EXISTS: Resource already exists" >&2
  exit 1
}
retry_kms_create stub
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ALREADY_EXISTS", proc.stdout)
        self.assertNotIn("attempt 2", proc.stderr)

    def test_retry_kms_create_gives_up_after_budget(self):
        script = f"""
count=0
stub() {{
  count=$((count + 1))
  echo "{self._KMS_403}" >&2
  exit 1
}}
KMS_API_PROPAGATION_ATTEMPTS=3 retry_kms_create stub
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Cloud KMS still rejects requests 3 attempts after enabling it", proc.stderr)

    def test_retry_kms_create_non_integer_attempts_falls_back_to_default(self):
        for invalid_val in ["invalid", "99999999999999999999", "-1", "1.5"]:
            with self.subTest(attempts=invalid_val):
                script = f"""
count=0
stub() {{
  count=$((count + 1))
  echo "{self._KMS_403}" >&2
  exit 1
}}
KMS_API_PROPAGATION_ATTEMPTS="{invalid_val}" retry_kms_create stub
"""
                proc = self._run_cmd(script)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("Cloud KMS still rejects requests 5 attempts after enabling it", proc.stderr)

    def test_retry_kms_create_zero_attempts_runs_single_attempt_without_retry(self):
        """KMS_API_PROPAGATION_ATTEMPTS=0 makes one attempt and stops without retry, matching lifecycle.sh."""
        script = f"""
count=0
stub() {{
  count=$((count + 1))
  echo "stub attempt $count" >&2
  echo "{self._KMS_403}" >&2
  exit 1
}}
KMS_API_PROPAGATION_ATTEMPTS=0 retry_kms_create stub
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stub attempt 1", proc.stdout)
        self.assertNotIn("stub attempt 2", proc.stdout)
        self.assertIn("Cloud KMS still rejects requests 1 attempts after enabling it", proc.stderr)
        self.assertNotIn("Waiting", proc.stderr)

    def test_sourcing_installer_common_then_lifecycle_does_not_fail_on_readonly_pattern(self):
        """Sourcing installer_common.sh and then lifecycle.sh does not fail on KMS_API_PROPAGATION_PATTERN."""
        lifecycle_sh = _REPO_ROOT / "terraform" / "examples" / "full-install" / "lifecycle.sh"
        script = f"""
source "{_INSTALLER_COMMON}"
cd "{lifecycle_sh.parent}"
KUBE_AGENTS_SOURCE_ONLY=true source "{lifecycle_sh}"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(absent=["KMS_API_PROPAGATION_ATTEMPTS", "KMS_API_PROPAGATION_PATTERN"]),
            cwd=str(_REPO_ROOT),
            timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_sanitize_kms_int_warns_on_invalid_value(self):
        script = """
_sanitize_kms_int "invalid" 5 0 "TEST_KMS_KNOB"
_sanitize_kms_int "-1" 5 0 "TEST_KMS_KNOB_NEG"
_sanitize_kms_int "0" 5 0 "TEST_KMS_KNOB_ZERO"
"""
        proc = self._run_cmd(script)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("TEST_KMS_KNOB='invalid' is not a whole number >= 0; using default 5", proc.stderr)
        self.assertIn("TEST_KMS_KNOB_NEG='-1' is not a whole number >= 0; using default 5", proc.stderr)
        self.assertNotIn("TEST_KMS_KNOB_ZERO", proc.stderr)


class EnsureExistingClusterCmekKmsTest(unittest.TestCase):
    """ensure_existing_cluster_cmek retries KMS creates on first-enablement 403."""

    def test_cmek_creates_retry_on_kms_propagation_403(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> '{log}'
case "$*" in
  *'container clusters describe'*)
    echo "UNKNOWN" ;;
  *'projects describe'*)
    echo "12345" ;;
  *'kms keyrings create'*)
    kr_count=$(grep -c "kms keyrings create" "{log}" || true)
    if [ "$kr_count" -le 1 ]; then
      echo "Error 403: Google Cloud KMS API has not been used in project p1 before or it is disabled." >&2
      exit 1
    fi
    exit 0 ;;
  *'kms keys create'*)
    k_count=$(grep -c "kms keys create" "{log}" || true)
    if [ "$k_count" -le 1 ]; then
      echo "Error 403: Google Cloud KMS API has not been used in project p1 before or it is disabled." >&2
      exit 1
    fi
    exit 0 ;;
  *'kms keys add-iam-policy-binding'*)
    exit 0 ;;
  *)
    exit 0 ;;
esac
exit 0
""")
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
source "{_INSTALLER_COMMON}"
ensure_existing_cluster_cmek p1 c1 us-central1-a
"""
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    bin_dir=str(bin_dir),
                    overrides={"KMS_API_PROPAGATION_WAIT_SECONDS": "0"},
                    absent=["KMS_API_PROPAGATION_ATTEMPTS", "KMS_API_PROPAGATION_PATTERN"],
                ),
                cwd=str(_REPO_ROOT),
                timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
            )
            calls = log.read_text().splitlines() if log.exists() else []

        self.assertEqual(proc.returncode, 0, proc.stderr)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        k_creates = [c for c in calls if "kms keys create" in c]
        b_creates = [c for c in calls if "kms keys add-iam-policy-binding" in c]
        self.assertEqual(len(kr_creates), 2, f"expected retry on keyring create, got calls: {calls}")
        self.assertEqual(len(k_creates), 2, f"expected retry on key create, got calls: {calls}")
        self.assertEqual(len(b_creates), 1, f"expected single call on key binding, got calls: {calls}")
        self.assertIn("Cloud KMS was enabled minutes ago and has not finished propagating", proc.stderr)

    def test_cmek_skips_later_creates_when_keyring_create_exhausts_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> '{log}'
case "$*" in
  *'container clusters describe'*)
    echo "UNKNOWN" ;;
  *'projects describe'*)
    echo "12345" ;;
  *'kms keyrings create'*)
    echo "Error 403: Google Cloud KMS API has not been used in project p1 before or it is disabled." >&2
    exit 1 ;;
  *)
    exit 0 ;;
esac
exit 0
""")
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
source "{_INSTALLER_COMMON}"
ensure_existing_cluster_cmek p1 c1 us-central1-a
"""
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    bin_dir=str(bin_dir),
                    overrides={"KMS_API_PROPAGATION_WAIT_SECONDS": "0", "KMS_API_PROPAGATION_ATTEMPTS": "2"},
                    absent=["KMS_API_PROPAGATION_PATTERN"],
                ),
                cwd=str(_REPO_ROOT),
                timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
            )
            calls = log.read_text().splitlines() if log.exists() else []

        self.assertEqual(proc.returncode, 1)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        k_creates = [c for c in calls if "kms keys create" in c]
        b_creates = [c for c in calls if "kms keys add-iam-policy-binding" in c]
        self.assertEqual(len(kr_creates), 2)
        self.assertEqual(len(k_creates), 0, "key create should be skipped when keyring create exhausts retry budget")
        self.assertEqual(len(b_creates), 0, "binding should be skipped when keyring create exhausts retry budget")

    def test_cmek_skips_later_creates_when_key_create_exhausts_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            log = pathlib.Path(tmp) / "gcloud.log"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> '{log}'
case "$*" in
  *'container clusters describe'*)
    echo "UNKNOWN" ;;
  *'projects describe'*)
    echo "12345" ;;
  *'kms keyrings create'*)
    exit 0 ;;
  *'kms keys create'*)
    echo "Error 403: Google Cloud KMS API has not been used in project p1 before or it is disabled." >&2
    exit 1 ;;
  *)
    exit 0 ;;
esac
exit 0
""")
            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            body = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
source "{_INSTALLER_COMMON}"
ensure_existing_cluster_cmek p1 c1 us-central1-a
"""
            proc = subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    bin_dir=str(bin_dir),
                    overrides={"KMS_API_PROPAGATION_WAIT_SECONDS": "0", "KMS_API_PROPAGATION_ATTEMPTS": "2"},
                    absent=["KMS_API_PROPAGATION_PATTERN"],
                ),
                cwd=str(_REPO_ROOT),
                timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
            )
            calls = log.read_text().splitlines() if log.exists() else []

        self.assertEqual(proc.returncode, 1)
        kr_creates = [c for c in calls if "kms keyrings create" in c]
        k_creates = [c for c in calls if "kms keys create" in c]
        b_creates = [c for c in calls if "kms keys add-iam-policy-binding" in c]
        self.assertEqual(len(kr_creates), 1, "keyring create succeeds on first attempt")
        self.assertEqual(len(k_creates), 2, "key create retries up to budget")
        self.assertEqual(len(b_creates), 0, "binding should be skipped when key create exhausts retry budget")


class InstallEnvIsCreatedInTheCheckoutTest(unittest.TestCase):
    """The configuration file has to land where every other front door looks.

    Under `curl … | bash` -- Method 0 in INSTALL.md, the documented fastest
    install -- ${BASH_SOURCE[0]} names no file, so a script-relative path
    resolves to whatever directory the operator was standing in.
    acquire_source_repo then clones to $HOME/kube-agents and cd's there, while
    every other reader resolves ${repo_dir}/install.env
    (default_install_env_file). Freezing the invocation directory dropped the
    whole configuration -- API_SERVER_KEY and the plaintext model keys included
    -- somewhere no later run would look: upgrade.sh hit its fail-closed
    branch, and a re-run of the one-liner rebuilt every PARAM_* from defaults,
    which is the #1060 class this change exists to close.
    """

    def _resolved_paths(self, cwd, home, extra_env=None):
        """What install.sh picks for install.env.

        Piped into `bash -s` rather than sourced by path, because that is the
        whole point: `source /abs/path/install.sh` sets BASH_SOURCE and the
        script can see where it lives, while `curl … | bash` leaves the array
        empty and `${BASH_SOURCE[0]:-.}` collapses to the working directory.
        Sourcing by path here would exercise the one case that never had the
        bug.
        """
        overrides = {"HOME": str(home), "KUBE_AGENTS_SOURCE_ONLY": "true"}
        overrides.update(extra_env or {})
        # KUBE_AGENTS_INSTALL_ENV is what get_isolated_test_env normally pins;
        # these cases are about the fallback that runs when it is unset.
        full_env = get_isolated_test_env(overrides=overrides)
        if "KUBE_AGENTS_INSTALL_ENV" not in (extra_env or {}):
            full_env.pop("KUBE_AGENTS_INSTALL_ENV", None)
        script = _INSTALL_SH.read_text() + '\necho "ENV=$INSTALL_ENV_FILE"\n'
        return subprocess.run(
            ["bash", "-s"], input=script,
            capture_output=True, text=True, env=full_env, cwd=str(cwd),
        )

    def test_a_checkout_run_uses_the_checkout(self):
        """The ordinary `./install.sh` case, unchanged: the script sits in a
        checkout, so that checkout is where the file belongs."""
        with tempfile.TemporaryDirectory() as home:
            proc = self._resolved_paths(_REPO_ROOT, home)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"ENV={_REPO_ROOT}/install.env", proc.stdout)

    def test_a_piped_run_from_elsewhere_uses_the_clone_not_the_cwd(self):
        """Standing in a directory that is not a checkout, with no install.env to
        hand, the file must be destined for the clone acquire_source_repo will
        make -- not for the cwd."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            proc = self._resolved_paths(tmp, home)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"ENV={home}/kube-agents/install.env", proc.stdout)
            self.assertNotIn(f"ENV={tmp}/install.env", proc.stdout)

    def test_an_install_env_the_operator_placed_still_wins(self):
        """Backwards compatibility: putting the file in the directory you run
        from is a deliberate act and keeps working."""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            (pathlib.Path(tmp) / "install.env").write_text("PROJECT_ID=from-the-cwd\n")
            proc = self._resolved_paths(tmp, home)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # realpath: this path comes back through `pwd`, and on macOS the
            # temporary directory is /var/... symlinked to /private/var/...
            resolved = pathlib.Path(tmp).resolve()
            self.assertIn(f"ENV={resolved}/install.env", proc.stdout)

    def test_the_explicit_override_still_wins(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            named = pathlib.Path(tmp) / "named.env"
            named.write_text("PROJECT_ID=from-the-override\n")
            proc = self._resolved_paths(
                tmp, home, extra_env={"KUBE_AGENTS_INSTALL_ENV": str(named)}
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(f"ENV={named}", proc.stdout)


class ServiceAccountOwnershipIsCheckedOnEveryApplyDoorTest(unittest.TestCase):
    """The 409 check has to sit between the generator and each apply, and
    before the dry-run exit and the confirmation on the main path (#1294)."""

    def setUp(self):
        self.source = _INSTALL_SH.read_text()

    def test_the_main_path_checks_after_the_generator_and_before_the_summary(self):
        generator = self.source.index('write_tfvars_from_state "$tfvars_file" "$image_tag"')
        check = self.source.index("check_service_account_ownership || exit 1", generator)
        summary = self.source.index('print_step "11. Pre-Flight Configuration Summary"')
        self.assertLess(generator, check)
        self.assertLess(check, summary)

    def test_the_day2_menu_checks_before_its_re_apply(self):
        menu_generator = self.source.index(
            'write_tfvars_from_state "$(tf_compose_dir "$repo_dir")/terraform.tfvars" "$image_tag"')
        check = self.source.index("check_service_account_ownership || exit 1", menu_generator)
        apply = self.source.index("run_lifecycle_apply", menu_generator)
        self.assertLess(menu_generator, check)
        self.assertLess(check, apply)


class FootprintSummaryIsPrintedInTheStepElevenSummaryTest(unittest.TestCase):
    """The footprint and modeled-cost block is part of the step 11 summary: after the
    generator wrote the tfvars it reads, inside the summary, and before the dry-run exit
    and the confirmation, so the dry run and the real run both show it."""

    def setUp(self):
        self.source = _INSTALL_SH.read_text()

    def test_the_block_sits_between_the_summary_heading_and_the_dry_run_exit(self):
        generator = self.source.index('write_tfvars_from_state "$tfvars_file" "$image_tag"')
        summary = self.source.index('print_step "11. Pre-Flight Configuration Summary"', generator)
        call = self.source.index('print_footprint_summary "$repo_dir" "$tfvars_file"', summary)
        dry_run = self.source.index('if [ "$PARAM_DRY_RUN" = "true" ]; then', summary)
        confirm = self.source.index("Proceed with automated GKE cluster & Platform Agent provisioning?", summary)
        self.assertLess(summary, call)
        self.assertLess(call, dry_run)
        self.assertLess(dry_run, confirm)
        self.assertEqual(self.source.count("print_footprint_summary "), 1)


class FailedInitialReleaseIsClearedBeforeTheApplyTest(unittest.TestCase):
    """A retry after an apply that died inside the kube-agents release.

    Helm refuses to create a release whose name a failed one still holds, so
    the main path clears that one case -- on an existing cluster only, right
    before the apply -- and treats a failure to clear it as a stop.
    """

    def setUp(self):
        self.source = (_REPO_ROOT / "install.sh").read_text()

    def test_the_main_path_clears_it_after_the_cluster_steps_and_before_the_apply(self):
        cmek = self.source.index('ensure_existing_cluster_cmek "$project_id" "$cluster_name" "$region"')
        clear = self.source.index(
            'clear_failed_initial_helm_release "$KUBE_AGENTS_HELM_RELEASE" '
            '"${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1', cmek)
        apply = self.source.index('run_lifecycle_apply "$repo_dir" "$provisioning_log"', cmek)
        self.assertLess(cmek, clear)
        self.assertLess(clear, apply)

    def test_it_is_gated_on_the_cluster_existing_and_runs_on_the_context_fetched_before_the_summary(self):
        # Existing, not adopted: a cluster this state created on the attempt
        # that died exists with create_cluster = true, and its retry hits the
        # same Helm refusal. The generator fetched credentials on the adoption
        # path alone, so main() fetches them itself for any existing cluster,
        # once, before the step-11 summary (the scope check needs them there
        # too), and step 12's gate reuses that context rather than fetching
        # again.
        clear = self.source.index('clear_failed_initial_helm_release "$KUBE_AGENTS_HELM_RELEASE"')
        summary = self.source.index('print_step "11. Pre-Flight Configuration Summary"')
        gate = self.source.rfind(
            'if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ] && [ "$PARAM_DRY_RUN" != "true" ] && [ "$PARAM_GENERATE_ONLY" != "true" ]; then',
            0, summary)
        self.assertGreater(gate, 0)
        credentials = self.source.index('gcloud container clusters get-credentials "$cluster_name"', gate)
        self.assertLess(credentials, summary)
        self.assertLess(summary, clear)
        # The fetch reaches a DNS-endpoint-only cluster the way step 13's does;
        # a plain one fails there, and the context gate then skips the check.
        flag = self.source.index('gke_dns_endpoint_flag "$cluster_name" "$region" "$project_id"', gate)
        self.assertLess(flag, credentials)
        self.assertIn("$GKE_DNS_ENDPOINT_FLAG", self.source[credentials:summary])
        # Step 12 still gates the clear on the cluster existing, opens nothing
        # else before the call, and fetches nothing of its own.
        step12_gate = self.source.rfind('if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ]; then', 0, clear)
        self.assertGreater(step12_gate, summary)
        self.assertNotIn("\n  fi\n", self.source[step12_gate:clear])
        self.assertNotIn("get-credentials", self.source[step12_gate:clear])


class TheCloneDirectoryNeedsHomeOnlyWhenCloningTest(unittest.TestCase):
    """HOME is unset in some service environments (a systemd system unit, a
    container with no passwd entry). A run from a checkout never clones, so it
    must not need HOME at all under `set -u`; a run that does clone says what
    it needed."""

    def _run_without_home(self, tail):
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            env = get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)})
            env.pop("HOME", None)
            return subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{tail}'],
                capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT),
            )

    def test_a_checkout_run_sources_without_home(self):
        proc = self._run_without_home('echo sourced')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("sourced", proc.stdout)
        self.assertNotIn("HOME", proc.stderr)

    def test_the_clone_directory_names_home_when_it_is_missing(self):
        proc = self._run_without_home('kube_agents_clone_dir')
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HOME", proc.stderr)

    def test_the_clone_directory_is_under_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("")
            env = get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env), "HOME": "/h"})
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\nkube_agents_clone_dir'],
                capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT),
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "/h/kube-agents")


class TheMinterCliSourceIsSpelledOnceTest(unittest.TestCase):
    """The Minty CLI's repository and the manual recipe's clone directory are
    named at the top of install.sh; the two lines that use them read the names."""

    def test_the_repository_and_clone_directory_appear_only_as_constants(self):
        text = (_REPO_ROOT / "install.sh").read_text()
        for literal, constant in (("abcxyz/github-token-minter.git", "MINTY_CLI_REPO_URL="),
                                  ("/tmp/minty", "MINTY_CLI_MANUAL_CLONE_DIR=")):
            with self.subTest(literal=literal):
                inline = [line for line in text.splitlines()
                          if literal in line and not line.startswith(constant)]
                self.assertEqual(inline, [], f"name {literal} through {constant}")


class ShellNamespaceNeverReachesTheGeneratorTest(unittest.TestCase):
    """NAMESPACE is a name kubectl tooling exports; only install.env or flags may set it."""

    def _namespace_after_load(self, contents):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(contents)
            env_file.chmod(0o600)
            proc = subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'apply_agent_namespace_override\n'
                 'echo "NS=${NAMESPACE:-unset}"'],
                capture_output=True, text=True,
                env=get_isolated_test_env(overrides={
                    "KUBE_AGENTS_INSTALL_ENV": str(env_file),
                    "NAMESPACE": "stray-from-kubectl-tooling",
                }),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

    def test_a_shell_export_is_dropped(self):
        self.assertIn("NS=unset", self._namespace_after_load("PROJECT_ID=a-project\n"))

    def test_the_file_still_sets_it(self):
        self.assertIn("NS=from-the-file",
                      self._namespace_after_load("PROJECT_ID=a-project\nNAMESPACE=from-the-file\n"))


class BootstrapRecordsIdentityKeysOnlyWhenSetTest(unittest.TestCase):
    """The GSA and CMEK names are recorded in a new install.env only when the
    run set them. A default copied in would freeze at this release; a custom
    name dropped would rename -- replace -- the account on the next run. And
    NAMESPACE is never recorded from the environment: kubectl tooling exports
    that name, and freezing a stray value would move the release.
    """

    def _bootstrap(self, env):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "new.install.env"
            # An existing, empty input: install.sh refuses a KUBE_AGENTS_INSTALL_ENV
            # that names a missing file, and the point here is the file it
            # CREATES, not the one it loads.
            loaded = pathlib.Path(tmp) / "loaded.install.env"
            loaded.write_text("")
            loaded.chmod(0o600)
            proc = subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'source scripts/installer/installer_common.sh\n'
                 'resolve_shared_defaults\n'
                 'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n'
                 f'bootstrap_install_env_file "{dest}" some-tag >/dev/null\n'
                 f'cat "{dest}"'],
                capture_output=True, text=True,
                env=get_isolated_test_env(overrides={
                    "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                    "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
                    **env,
                }),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

    def test_a_configured_name_is_recorded(self):
        out = self._bootstrap({"PLATFORM_AGENT_GSA_NAME": "agent-two-gsa",
                               "CHAT_GSA_NAME": "chat-two-gsa",
                               "GKE_DB_KMS_KEYRING": "ring-two"})
        self.assertIn("PLATFORM_AGENT_GSA_NAME=agent-two-gsa\n", out)
        self.assertIn("CHAT_GSA_NAME=chat-two-gsa\n", out)
        self.assertIn("GKE_DB_KMS_KEYRING=ring-two\n", out)

    def test_an_unset_name_is_not_frozen_as_a_default(self):
        out = self._bootstrap({})
        for key in ("PLATFORM_AGENT_GSA_NAME", "GITHUB_MINTER_GSA_NAME", "LITELLM_GSA_NAME",
                    "CHAT_GSA_NAME", "GKE_DB_KMS_KEYRING", "GKE_DB_KMS_KEY", "NAMESPACE"):
            with self.subTest(key=key):
                # re.MULTILINE, or `^` anchors at offset 0 only -- which is the
                # file's comment header, so the assertion could never fail.
                self.assertNotRegex(out, re.compile(rf"^{key}=", re.MULTILINE), msg=out)

    def test_a_shell_exported_namespace_is_not_recorded(self):
        out = self._bootstrap({"NAMESPACE": "stray-from-kubectl-tooling"})
        self.assertNotRegex(out, re.compile(r"^NAMESPACE=", re.MULTILINE), msg=out)

    def test_the_negative_assertions_can_fail(self):
        """The guard the two tests above rely on: a key that IS written is
        seen by the same anchored pattern, so their silence means absence."""
        out = self._bootstrap({"GKE_DB_KMS_KEY": "key-two"})
        self.assertRegex(out, re.compile(r"^GKE_DB_KMS_KEY=key-two$", re.MULTILINE))


class PlatformAgentStorageSizePersistsThroughInstallEnvTest(unittest.TestCase):
    """A size a first install inherits from the shell is recorded in install.env.

    Every later run drops an inherited PLATFORM_AGENT_STORAGE_SIZE and reads
    the file alone, so a size the first run applied but did not record would
    read as the default on the next run, which drops the field and leaves
    the claims larger than the CR says. Unset, nothing is recorded, so later
    runs follow the default.
    """

    def _bootstrap_with_export(self, tmp, export_line):
        dest = pathlib.Path(tmp) / "new.install.env"
        loaded = pathlib.Path(tmp) / "loaded.install.env"
        loaded.write_text("")
        loaded.chmod(0o600)
        proc = subprocess.run(
            ["bash", "-c",
             f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
             'source scripts/installer/installer_common.sh\n'
             'resolve_shared_defaults\n'
             'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n'
             f'{export_line}\n'
             f'bootstrap_install_env_file "{dest}" some-tag >/dev/null'],
            capture_output=True, text=True,
            env=self._env({
                "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
            }),
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(dest.exists(), proc.stderr + proc.stdout)
        return dest

    @staticmethod
    def _env(overrides):
        env = get_isolated_test_env(overrides=overrides)
        env.pop("PLATFORM_AGENT_STORAGE_SIZE", None)
        env.update(overrides)
        return env

    def test_an_inherited_size_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, 'export PLATFORM_AGENT_STORAGE_SIZE="80Gi"')
            self.assertIn("PLATFORM_AGENT_STORAGE_SIZE=80Gi\n", dest.read_text())

    def test_an_unset_size_records_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for export_line in ("unset PLATFORM_AGENT_STORAGE_SIZE", 'export PLATFORM_AGENT_STORAGE_SIZE=""'):
                with self.subTest(export_line=export_line):
                    dest = self._bootstrap_with_export(tmp, export_line)
                    self.assertNotIn("PLATFORM_AGENT_STORAGE_SIZE", dest.read_text())
                    dest.unlink()

    def test_a_later_run_drops_an_inherited_size(self):
        # Sourcing install.sh over an install.env that exists unsets the
        # inherited value, as load_install_env does on the other front doors.
        with tempfile.TemporaryDirectory() as tmp:
            loaded = pathlib.Path(tmp) / "loaded.install.env"
            loaded.write_text("PROJECT_ID=p\n")
            loaded.chmod(0o600)
            proc = subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'echo "SIZE=[${PLATFORM_AGENT_STORAGE_SIZE:-}]"'],
                capture_output=True, text=True,
                env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(loaded), "PLATFORM_AGENT_STORAGE_SIZE": "80Gi"}),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("SIZE=[]", proc.stdout)


class PlatformAgentSizingProfilePersistsThroughInstallEnvTest(unittest.TestCase):
    """PLATFORM_AGENT_SIZING_PROFILE persistence, flag validation, and fleet Standard wiring."""

    @staticmethod
    def _env(overrides=None):
        env = get_isolated_test_env(overrides=overrides or {})
        env.pop("PLATFORM_AGENT_SIZING_PROFILE", None)
        env.pop("TF_VAR_sizing_profile", None)
        if overrides:
            env.update(overrides)
        return env

    def _bootstrap_with_export(self, tmp, export_line):
        dest = pathlib.Path(tmp) / "new.install.env"
        loaded = pathlib.Path(tmp) / "loaded.install.env"
        loaded.write_text("")
        loaded.chmod(0o600)
        proc = _run_installer_bash(
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            'source scripts/installer/installer_common.sh\n'
            'resolve_shared_defaults\n'
            'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n'
            f'{export_line}\n'
            f'bootstrap_install_env_file "{dest}" some-tag >/dev/null',
            env=self._env({
                "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
            }),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(dest.exists(), proc.stderr + proc.stdout)
        return dest

    def test_an_inherited_sizing_profile_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, 'export PLATFORM_AGENT_SIZING_PROFILE="medium"')
            self.assertIn("PLATFORM_AGENT_SIZING_PROFILE=medium\n", dest.read_text())

    def test_an_unset_sizing_profile_records_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for export_line in ("unset PLATFORM_AGENT_SIZING_PROFILE", 'export PLATFORM_AGENT_SIZING_PROFILE=""'):
                with self.subTest(export_line=export_line):
                    dest = self._bootstrap_with_export(tmp, export_line)
                    self.assertNotIn("PLATFORM_AGENT_SIZING_PROFILE", dest.read_text())
                    dest.unlink()

    def test_a_later_run_drops_an_inherited_sizing_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            loaded = pathlib.Path(tmp) / "loaded.install.env"
            loaded.write_text("PROJECT_ID=p\n")
            loaded.chmod(0o600)
            proc = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'echo "PROFILE=[${PLATFORM_AGENT_SIZING_PROFILE:-}]"',
                env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(loaded), "PLATFORM_AGENT_SIZING_PROFILE": "fleet"}),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("PROFILE=[]", proc.stdout)

    def test_sizing_profile_flag_and_help(self):
        help_proc = subprocess.run(
            ["bash", str(_INSTALL_SH), "--help"],
            capture_output=True, text=True, env=self._env(), cwd=str(_REPO_ROOT),
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--sizing-profile=PROFILE", help_proc.stdout)

        parse_proc = _run_installer_bash(
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            'source scripts/installer/installer_common.sh\n'
            'parse_args --sizing-profile=fleet\n'
            'is_valid_platform_agent_sizing_profile "$PARAM_PLATFORM_AGENT_SIZING_PROFILE"\n'
            'echo "PROFILE=[$PARAM_PLATFORM_AGENT_SIZING_PROFILE] PASSED=[$PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED]"\n'
            'echo "TYPED=[$INSTALL_ENV_FLAGS_TYPED]"',
            env=self._env(),
        )
        self.assertEqual(parse_proc.returncode, 0, parse_proc.stderr + parse_proc.stdout)
        self.assertIn("PROFILE=[fleet] PASSED=[true]", parse_proc.stdout)
        self.assertNotIn("PLATFORM_AGENT_SIZING_PROFILE", parse_proc.stdout.split("TYPED=[", 1)[1])

        # --menu rejects --sizing-profile with its own message (never as a "chat flag").
        with tempfile.TemporaryDirectory() as tmp:
            loaded = pathlib.Path(tmp) / "install.env"
            loaded.write_text("PROJECT_ID=p\n")
            menu_proc = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'run_menu_system() { echo "MENU"; }\n'
                'print_banner() { :; }\n'
                'parse_args --menu --sizing-profile=fleet\n'
                'main\n',
                env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(loaded)}),
            )
            self.assertEqual(menu_proc.returncode, 1)
            self.assertIn("--menu takes no --sizing-profile", menu_proc.stdout + menu_proc.stderr)
            self.assertNotIn("chat flag", menu_proc.stdout + menu_proc.stderr)

    def test_fleet_scan_on_new_standard_cluster_sets_and_persists_tf_var_sizing_profile(self):
        # Extract the exact scan+Standard auto-sizing snippet from install.sh main() so we
        # verify the production wiring against 26 stubbed clusters, interactive prompt_read,
        # pre-existing install.env queueing, and generate-only handoff.
        text = _INSTALL_SH.read_text(encoding="utf-8")
        self.assertNotIn("prompt_yes_no", text)
        marker = '  # Scan visible clusters in scope to report runtime/host/storage sizing\n'
        end_marker = '  # Written once, and only when there is nothing there.'
        block = text[text.index(marker) : text.index(end_marker, text.index(marker))]
        lines = "\\n".join(f"cluster-{i}\\tus-central1" for i in range(1, 27))
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            g = bin_dir / "gcloud"
            g.write_text(
                f'#!/usr/bin/env bash\nif [ "${{1:-}}" = "container" ] && [ "${{2:-}}" = "clusters" ] && [ "${{3:-}}" = "list" ]; then printf "{lines}\\n"; exit 0; fi\nexit 1\n'
            )
            g.chmod(g.stat().st_mode | stat.S_IEXEC)
            dest = pathlib.Path(tmp) / "install.env"
            loaded = pathlib.Path(tmp) / "loaded.env"
            loaded.write_text("")
            proc = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                f'bootstrap_install_env_file "{dest}" v1.2.3 >/dev/null\n'
                'print_generate_only_handoff "." "p" "c" "us-central1" "terraform.tfvars"\n'
                'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            out = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, out)
            self.assertIn("TFVAR=[fleet]", out)
            self.assertNotIn("GKE Standard host recommendation:", out)
            self.assertIn("TF_VAR_sizing_profile=fleet ./lifecycle.sh apply", out)
            self.assertIn("TF_VAR_sizing_profile=fleet\n", dest.read_text())

            # When install.env already exists without TF_VAR_sizing_profile, record_flags_into_install_env persists it on commit.
            existing = pathlib.Path(tmp) / "existing.env"
            existing.write_text("PROJECT_ID=p\nCLUSTER_NAME=c\n")
            existing.chmod(0o600)
            proc_existing = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'INSTALL_ENV_FILE="' + str(existing) + '"\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                'record_flags_into_install_env\n',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(existing),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            self.assertEqual(proc_existing.returncode, 0, proc_existing.stdout + proc_existing.stderr)
            self.assertIn("TF_VAR_sizing_profile=fleet\n", existing.read_text())

            # Existing Terraform-managed Standard cluster (TFVARS_CLUSTER_EXISTS=true, even though
            # TFVARS_CREATE_CLUSTER=true) MUST NOT auto-select/persist TF_VAR_sizing_profile=fleet
            # and MUST inspect the live CR.
            tf_managed = pathlib.Path(tmp) / "tf-managed.env"
            tf_managed.write_text("PROJECT_ID=p\nCLUSTER_NAME=c\n")
            tf_managed.chmod(0o600)
            k = bin_dir / "kubectl"
            cr_json = '{"items":[{"spec":{"deployment":{"sizingProfile":"auto"}},"status":{"usage":{"clustersRegistered":26,"clustersMonitored":26}}}]}'
            k.write_text(
                "#!/usr/bin/env bash\n"
                'if [ "${1:-}" = "config" ] && [ "${2:-}" = "get-contexts" ]; then exit 0; fi\n'
                'if [ "${1:-}" = "--context" ]; then shift 2; fi\n'
                'if [ "${1:-}" = "get" ] && [ "${2:-}" = "crd" ]; then exit 0; fi\n'
                f"printf '%s' {shlex.quote(cr_json)}\n"
            )
            k.chmod(k.stat().st_mode | stat.S_IEXEC)
            proc_managed = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'INSTALL_ENV_FILE="' + str(tf_managed) + '"\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_EXISTS="true"; TFVARS_CLUSTER_MODE="standard"\n'
                f'_test_scan_block() {{\n{block}\n'
                'echo "INC=[$sizing_include_cr] CREATE=[$sizing_is_create_cluster]"\n'
                '}\n_test_scan_block\n'
                'record_flags_into_install_env\n'
                'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(tf_managed),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            out_managed = proc_managed.stdout + proc_managed.stderr
            self.assertEqual(proc_managed.returncode, 0, out_managed)
            self.assertIn("INC=[true] CREATE=[false]", out_managed)
            self.assertIn("TFVAR=[]", out_managed)
            self.assertIn("26 visible via gcloud, 26 in live PlatformAgent status.usage", out_managed)
            self.assertIn("GKE Standard fleet host note:", out_managed)
            self.assertNotIn("Setting TF_VAR_sizing_profile=fleet", out_managed)
            self.assertNotIn("TF_VAR_sizing_profile", tf_managed.read_text())

            # Finding 1: TF_VAR_gvisor_machine_type alone MUST NOT suppress default-pool TF_VAR_sizing_profile=fleet.
            proc_gvisor_only = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                'export TF_VAR_gvisor_machine_type="n2-standard-8"\n'
                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            self.assertEqual(proc_gvisor_only.returncode, 0, proc_gvisor_only.stdout + proc_gvisor_only.stderr)
            self.assertIn("TFVAR=[fleet]", proc_gvisor_only.stdout)

            # Finding 3: explicit PLATFORM_AGENT_SIZING_PROFILE=small keeps runtime below fleet, so do not auto-select TF_VAR_sizing_profile=fleet.
            proc_pinned_small = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'export PLATFORM_AGENT_SIZING_PROFILE="small"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            self.assertEqual(proc_pinned_small.returncode, 0, proc_pinned_small.stdout + proc_pinned_small.stderr)
            self.assertIn("TFVAR=[]", proc_pinned_small.stdout)
            self.assertNotIn("Setting TF_VAR_sizing_profile=fleet", proc_pinned_small.stdout)

            # Finding 4: read-only install.env missing TF_VAR_sizing_profile fails early in apply mode and succeeds in dry-run.
            if os.geteuid() != 0:
                ro_env = pathlib.Path(tmp) / "readonly.env"
                ro_env.write_text("PROJECT_ID=p\nCLUSTER_NAME=c\n")
                ro_env.chmod(0o400)
                try:
                    for dry_run, non_interactive, want_rc in (
                        ("false", "true", 1),
                        ("false", "false", 1),
                        ("true", "true", 0),
                    ):
                        with self.subTest(read_only_dry_run=dry_run, non_interactive=non_interactive):
                            tfvars_stub = pathlib.Path(tmp) / f"ro-{dry_run}-{non_interactive}.tfvars"
                            tfvars_stub.write_text("# stale tfvars\n")
                            tty_stub = ""
                            if non_interactive == "false":
                                tty_stub = (
                                    'has_controlling_tty() { return 0; }\n'
                                    'prompt_read() { echo "PROMPT_CALLED"; return 1; }\n'
                                )
                            proc_ro = _run_installer_bash(
                                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                                'source scripts/installer/installer_common.sh\n'
                                'resolve_shared_defaults\n'
                                f'{tty_stub}'
                                f'INSTALL_ENV_FILE="{ro_env}"\n'
                                f'tfvars_file="{tfvars_stub}"\n'
                                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                                f'PARAM_NON_INTERACTIVE="{non_interactive}"; PARAM_DRY_RUN="{dry_run}"; PARAM_MEMORY="file"\n'
                                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                                'echo "KEYS=[$INSTALL_ENV_KEYS_TO_RECORD]"',
                                env=self._env({
                                    "KUBE_AGENTS_INSTALL_ENV": str(ro_env),
                                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                                }),
                            )
                            self.assertEqual(proc_ro.returncode, want_rc, proc_ro.stdout + proc_ro.stderr)
                            self.assertNotIn("PROMPT_CALLED", proc_ro.stdout + proc_ro.stderr)
                            if want_rc == 1:
                                self.assertIn("not writable", proc_ro.stdout + proc_ro.stderr)
                                self.assertFalse(tfvars_stub.exists())
                            else:
                                self.assertIn("KEYS=[]", proc_ro.stdout)
                                self.assertTrue(tfvars_stub.exists())
                finally:
                    ro_env.chmod(0o600)

            # Explicit TF_VAR_sizing_profile="" in install.env intentionally pins Standard node pools
            # to small and MUST NOT be overridden to fleet by Step 11.
            explicit_small_env = pathlib.Path(tmp) / "explicit-small.env"
            explicit_small_env.write_text('PROJECT_ID=p\nCLUSTER_NAME=c\nTF_VAR_sizing_profile=""\n')
            explicit_small_env.chmod(0o600)
            proc_explicit_small = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                f'INSTALL_ENV_FILE="{explicit_small_env}"\n'
                'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                'PARAM_NON_INTERACTIVE="true"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"\n',
                env=self._env({
                    "KUBE_AGENTS_INSTALL_ENV": str(explicit_small_env),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }),
            )
            self.assertEqual(proc_explicit_small.returncode, 0, proc_explicit_small.stdout + proc_explicit_small.stderr)
            self.assertIn("TFVAR=[]", proc_explicit_small.stdout)
            self.assertNotIn("Setting TF_VAR_sizing_profile=fleet", proc_explicit_small.stdout)

            # Interactive prompt_read branches (both y accept and n decline) under tty.
            for ans, want_fleet in (("y", True), ("n", False)):
                with self.subTest(interactive_ans=ans):
                    prompt_env = pathlib.Path(tmp) / f"interactive-{ans}.env"
                    prompt_env.write_text("PROJECT_ID=p\nCLUSTER_NAME=c\n")
                    prompt_env.chmod(0o600)
                    proc_interactive = _run_installer_bash(
                        f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                        'source scripts/installer/installer_common.sh\n'
                        'resolve_shared_defaults\n'
                        'has_controlling_tty() { return 0; }\n'
                        f'prompt_read() {{ printf -v "$2" "%s" "{ans}"; echo "PROMPT:$1"; }}\n'
                        f'INSTALL_ENV_FILE="{prompt_env}"\n'
                        'project_id="p"; cluster_name="c"; region="us-central1"; cluster_mode="standard"\n'
                        'PROJECT_ID="p"; CLUSTER_NAME="c"; REGION="us-central1"; CLUSTER_MODE="standard"\n'
                        'PARAM_NON_INTERACTIVE="false"; PARAM_DRY_RUN="false"; PARAM_MEMORY="file"\n'
                        'TFVARS_CREATE_CLUSTER="true"; TFVARS_CLUSTER_MODE="standard"\n'
                        f'_test_scan_block() {{\n{block}\n}}\n_test_scan_block\n'
                        'record_flags_into_install_env\n'
                        'echo "TFVAR=[${TF_VAR_sizing_profile:-}]"\n',
                        env=self._env({
                            "KUBE_AGENTS_INSTALL_ENV": str(prompt_env),
                            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        }),
                    )
                    out_i = proc_interactive.stdout + proc_interactive.stderr
                    self.assertEqual(proc_interactive.returncode, 0, out_i)
                    self.assertIn("PROMPT:Set TF_VAR_sizing_profile=fleet for the new Standard node pools", out_i)
                    if want_fleet:
                        self.assertIn("Set TF_VAR_sizing_profile=fleet for the new Standard cluster.", out_i)
                        self.assertIn("TFVAR=[fleet]", out_i)
                        self.assertIn("TF_VAR_sizing_profile=fleet\n", prompt_env.read_text())
                    else:
                        self.assertIn("Leaving Standard node pools at default machine types", out_i)
                        self.assertIn("TFVAR=[]", out_i)
                        self.assertNotIn("TF_VAR_sizing_profile", prompt_env.read_text())

            # Paused Step 11 handoff command preserves TF_VAR_sizing_profile=fleet when chosen.
            pause_start = text.index('        print_info "To launch provisioning later, run:')
            pause_line_start = text.rindex('        local paused_sizing_prefix=""\n', 0, pause_start)
            pause_end = text.index("\n", pause_start)
            pause_block = text[pause_line_start:pause_end]
            proc_pause = _run_installer_bash(
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'source scripts/installer/installer_common.sh\n'
                'resolve_shared_defaults\n'
                'TF_VAR_sizing_profile="fleet"\n'
                f'_test_pause() {{\n{pause_block}\n}}\n_test_pause\n',
                env=self._env(),
            )
            self.assertEqual(proc_pause.returncode, 0, proc_pause.stdout + proc_pause.stderr)
            self.assertIn("TF_VAR_sizing_profile=fleet ./lifecycle.sh apply", proc_pause.stdout)

    def test_validation_override_warning_and_summary_survive_older_defaults_under_set_u(self):
        text = _INSTALL_SH.read_text(encoding="utf-8")
        val_start = text.index("  _install_is_valid_sizing_profile() {\n")
        val_end = text.index("  # The chat flags against an existing install.env", val_start)
        val_block = text[val_start:val_end]
        sum_start = text.index('  local summary_sizing_profile="${PLATFORM_AGENT_SIZING_PROFILE:-')
        sum_end = text.index('  echo -e "  • ${C_CYAN}Cluster Footprint', sum_start)
        sum_block = text[sum_start:sum_end]
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\nPLATFORM_AGENT_SIZING_PROFILE=small\n")
            env_file.chmod(0o600)
            proc = _run_installer_bash(
                f'set -u\nKUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                'unset DEFAULT_PLATFORM_AGENT_SIZING_PROFILE\n'
                'INSTALL_ENV_FILE="' + str(env_file) + '"\n'
                'PLATFORM_AGENT_SIZING_PROFILE="medium"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE="fleet"\n'
                'PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"\n'
                f'_test_val() {{\n{val_block}\n}}\n_test_val\n'
                'unset PLATFORM_AGENT_SIZING_PROFILE\n'
                f'_test_sum() {{\n{sum_block}\n}}\n_test_sum\n',
                env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(env_file)}),
            )
            out = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, out)
            self.assertIn("overrides PLATFORM_AGENT_SIZING_PROFILE='small'", out)
            self.assertNotIn("medium", out)
            self.assertIn("Runtime Sizing Profile:", out)
            self.assertIn("auto", out)


class ModelMaxTokensPersistsThroughInstallEnvTest(unittest.TestCase):
    """The flag on the first run, the file on every later one.

    main() exports MODEL_MAX_TOKENS from the flag (or the loaded file),
    bootstrap_install_env_file records the export in a fresh install.env, and
    the next run seeds PARAM_MODEL_MAX_TOKENS from the file at source time.
    Dropping the write_env_var line, the ${MODEL_MAX_TOKENS:-} seed or the
    export leaves the flag and validator tests green while --model-max-tokens
    renders model_max_tokens = 0 on the next upgrade, so this walks the file
    the first run writes into a second run.
    """

    _RECORDED_VALUE = "4096"

    def _bootstrap_with_export(self, tmp, export_line):
        dest = pathlib.Path(tmp) / "new.install.env"
        loaded = pathlib.Path(tmp) / "loaded.install.env"
        loaded.write_text("")
        loaded.chmod(0o600)
        proc = subprocess.run(
            ["bash", "-c",
             f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
             'source scripts/installer/installer_common.sh\n'
             'resolve_shared_defaults\n'
             'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n'
             f'{export_line}\n'
             f'bootstrap_install_env_file "{dest}" some-tag >/dev/null'],
            capture_output=True, text=True,
            env=self._env({
                "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
            }),
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(dest.exists(), proc.stderr + proc.stdout)
        return dest

    def _read_back(self, env_file, body):
        proc = subprocess.run(
            ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{body}\n'],
            capture_output=True, text=True,
            env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(env_file)}),
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        return proc.stdout

    @staticmethod
    def _env(overrides):
        # A developer's own exported value must not stand in for the file.
        env = get_isolated_test_env(overrides=overrides)
        env.pop("MODEL_MAX_TOKENS", None)
        env.update(overrides)
        return env

    def test_the_first_run_records_the_export_and_the_next_run_reads_it_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(
                tmp, f'export MODEL_MAX_TOKENS="{self._RECORDED_VALUE}"'
            )
            self.assertIn(f"MODEL_MAX_TOKENS={self._RECORDED_VALUE}\n", dest.read_text())
            # The parameter block, and the exported environment the tfvars
            # generator reads (set -a around the load is what carries it).
            out = self._read_back(
                dest,
                'echo "PARAM=[$PARAM_MODEL_MAX_TOKENS]"; '
                "bash -c 'echo \"EXPORTED=[$MODEL_MAX_TOKENS]\"'",
            )
            self.assertIn(f"PARAM=[{self._RECORDED_VALUE}]", out)
            self.assertIn(f"EXPORTED=[{self._RECORDED_VALUE}]", out)

    def test_an_unset_value_is_recorded_empty_and_reads_back_empty(self):
        """Empty is what the generator turns into DEFAULT_MODEL_MAX_TOKENS, and
        the quoted empty string is the spelling the drift check knows."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, 'export MODEL_MAX_TOKENS=""')
            self.assertIn("MODEL_MAX_TOKENS=''\n", dest.read_text())
            out = self._read_back(dest, 'echo "PARAM=[$PARAM_MODEL_MAX_TOKENS]"')
            self.assertIn("PARAM=[]", out)

    def test_a_flag_on_a_later_run_beats_the_recorded_value(self):
        """Order of authority: flag, then file. 0 is non-empty to ${:-}, so a
        flag of 0 switches the budget off against a file that records one."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(
                tmp, f'export MODEL_MAX_TOKENS="{self._RECORDED_VALUE}"'
            )
            out = self._read_back(
                dest, 'parse_args --model-max-tokens=0; echo "PARAM=[$PARAM_MODEL_MAX_TOKENS]"'
            )
            self.assertIn("PARAM=[0]", out)

    def test_main_validates_then_exports_before_the_generator_and_the_bootstrap(self):
        """The KUBE_AGENTS_SOURCE_ONLY harness cannot drive main(), so the wiring
        between parse_args and the export block is pinned by text: the value
        main() exports is the flag-or-file one the validator checked, and the
        export comes before the two readers, write_tfvars_from_state and
        bootstrap_install_env_file."""
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        seed_line = 'local model_max_tokens="${PARAM_MODEL_MAX_TOKENS:-${MODEL_MAX_TOKENS:-}}"'
        validate_line = "validate_model_max_tokens || exit 1"
        export_line = 'export MODEL_MAX_TOKENS="$model_max_tokens"'
        for line in (seed_line, validate_line, export_line):
            self.assertIn(line, text[main_start:], f"main() no longer carries: {line}")
        seed = text.index(seed_line, main_start)
        validated = text.index(validate_line, main_start)
        exported = text.index(export_line, main_start)
        generator = text.index('write_tfvars_from_state "$tfvars_file" "$image_tag"', exported)
        bootstrap = text.index('bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"', exported)
        self.assertLess(seed, validated)
        self.assertLess(validated, exported)
        self.assertLess(exported, generator)
        self.assertLess(exported, bootstrap)


class AlertDailyLimitsRecordedInInstallEnvTest(unittest.TestCase):
    """A first install records all four ALERT_DAILY_LIMIT_* keys, empty included.

    No flag sets them, so the file is the only route. An empty line shows the
    operator where to set a ceiling, and a key exported only for the first run
    then also applies on every later upgrade.sh.
    """

    _KEYS = (
        "ALERT_DAILY_LIMIT_CRITICAL",
        "ALERT_DAILY_LIMIT_WARNING",
        "ALERT_DAILY_LIMIT_INFO",
        "ALERT_DAILY_LIMIT_DRIFT",
    )

    def _bootstrap(self, exported):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "new.install.env"
            loaded = pathlib.Path(tmp) / "loaded.install.env"
            loaded.write_text("")
            loaded.chmod(0o600)
            env = get_isolated_test_env(overrides={
                "KUBE_AGENTS_INSTALL_ENV": str(loaded),
                "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
            })
            # A developer's own exported value must not stand in for the test's.
            for key in self._KEYS:
                env.pop(key, None)
            env.update(exported)
            proc = subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'source scripts/installer/installer_common.sh\n'
                 'resolve_shared_defaults\n'
                 'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n'
                 f'bootstrap_install_env_file "{dest}" some-tag >/dev/null'],
                capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            return dest.read_text()

    def test_the_first_install_records_all_four_keys_empty(self):
        text = self._bootstrap({})
        for key in self._KEYS:
            with self.subTest(key=key):
                self.assertRegex(text, re.compile(rf"^{key}=''$", re.MULTILINE))

    def test_an_exported_key_is_recorded_with_its_value(self):
        text = self._bootstrap({"ALERT_DAILY_LIMIT_DRIFT": "20"})
        self.assertRegex(text, re.compile(r"^ALERT_DAILY_LIMIT_DRIFT=20$", re.MULTILINE))
        self.assertRegex(text, re.compile(r"^ALERT_DAILY_LIMIT_WARNING=''$", re.MULTILINE))


class LitellmBudgetPersistsThroughInstallEnvTest(unittest.TestCase):
    """The same walk for LITELLM_BUDGET_USD and LITELLM_BUDGET_PERIOD, which
    have no flag: the first run records what the environment exported, the
    next run's environment reads it back for the tfvars generator, and an
    unset pair is recorded empty, which the generator turns into the defaults
    (0, no ceiling; 1d)."""

    _bootstrap_with_export = ModelMaxTokensPersistsThroughInstallEnvTest._bootstrap_with_export
    _read_back = ModelMaxTokensPersistsThroughInstallEnvTest._read_back

    @staticmethod
    def _env(overrides):
        # Both keys are in SEEDED_INSTALLER_ENV_KEYS, so a developer's own
        # exported value never stands in for the file.
        return get_isolated_test_env(overrides=overrides)

    def test_the_first_run_records_the_export_and_the_next_run_reads_it_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, 'export LITELLM_BUDGET_USD="2.50" LITELLM_BUDGET_PERIOD="7d"')
            text = dest.read_text()
            self.assertIn("LITELLM_BUDGET_USD=2.50\n", text)
            self.assertIn("LITELLM_BUDGET_PERIOD=7d\n", text)
            out = self._read_back(dest, "bash -c 'echo \"USD=[$LITELLM_BUDGET_USD] PERIOD=[$LITELLM_BUDGET_PERIOD]\"'")
            self.assertIn("USD=[2.50] PERIOD=[7d]", out)

    def test_an_unset_pair_is_recorded_empty_and_reads_back_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, ":")
            text = dest.read_text()
            self.assertIn("LITELLM_BUDGET_USD=''\n", text)
            self.assertIn("LITELLM_BUDGET_PERIOD=''\n", text)
            out = self._read_back(dest, "bash -c 'echo \"USD=[$LITELLM_BUDGET_USD] PERIOD=[$LITELLM_BUDGET_PERIOD]\"'")
            self.assertIn("USD=[] PERIOD=[]", out)


class LitellmRedactionPersistsThroughInstallEnvTest(unittest.TestCase):
    """The same walk for the LITELLM_REDACTION_* keys: the first run records
    what main() exported, the next run's parameter block and environment read
    it back, and the rules survive the %q quoting as the JSON they were."""

    _bootstrap_with_export = ModelMaxTokensPersistsThroughInstallEnvTest._bootstrap_with_export
    _read_back = ModelMaxTokensPersistsThroughInstallEnvTest._read_back

    _RULES = '[{"name":"cluster-name","literal":"prod eu 1","action":"pseudonym"},{"name":"p","pattern":"a${b}\\\\d"}]'
    _EXPORTS = (
        'export LITELLM_REDACTION_ENABLED=true LITELLM_REDACTION_IP_ACTION=mask '
        'LITELLM_REDACTION_IP_ALLOW_CIDRS="127.0.0.0/8, fd00::/8"; '
        f"export LITELLM_REDACTION_RULES='{_RULES}'"
    )

    @staticmethod
    def _env(overrides):
        return get_isolated_test_env(
            overrides=overrides,
        )

    def test_the_first_run_records_the_export_and_the_next_run_reads_it_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, self._EXPORTS)
            out = self._read_back(
                dest,
                'echo "ON=[$PARAM_LITELLM_REDACTION_ENABLED] ACTION=[$PARAM_LITELLM_REDACTION_IP_ACTION]"; '
                'echo "CIDRS=[$PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS]"; '
                "bash -c 'printf \"RULES=[%s]\\n\" \"$LITELLM_REDACTION_RULES\"'",
            )
            self.assertIn("ON=[true] ACTION=[mask]", out)
            self.assertIn("CIDRS=[127.0.0.0/8, fd00::/8]", out)
            self.assertIn(f"RULES=[{self._RULES}]", out)

    def test_an_unset_value_is_recorded_as_the_default_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, ":")
            text = dest.read_text()
            # Unset, recorded empty: the chart's default (on). A recorded true
            # would read as an explicit opt-in, which keeps IP pseudonymisation
            # when no IP action is set (#8467).
            self.assertIn("LITELLM_REDACTION_ENABLED=''\n", text)
            self.assertNotIn("LITELLM_REDACTION_ENABLED=true", text)
            # Unset, recorded empty: the chart's default leaves IP literals alone (#8467).
            self.assertIn("LITELLM_REDACTION_IP_ACTION=''\n", text)
            self.assertIn("LITELLM_REDACTION_IP_ALLOW_CIDRS=''\n", text)
            self.assertIn("LITELLM_REDACTION_RULES=''\n", text)

    def test_a_flag_on_a_later_run_beats_the_recorded_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, self._EXPORTS)
            out = self._read_back(
                dest,
                "parse_args --litellm-redaction=false --litellm-redaction-ip-action=off; "
                'echo "ON=[$PARAM_LITELLM_REDACTION_ENABLED] ACTION=[$PARAM_LITELLM_REDACTION_IP_ACTION]"',
            )
            self.assertIn("ON=[false] ACTION=[off]", out)

    def test_the_ip_action_validator_names_the_flag_and_refuses_anything_else(self):
        for value, ok in (("pseudonym", True), ("mask", True), ("off", True), ("hash", False), ("OFF", False)):
            with self.subTest(value=value):
                proc = subprocess.run(
                    ["bash", "-c",
                     f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                     "source scripts/installer/installer_common.sh\n"
                     f"parse_args --litellm-redaction-ip-action={value}; validate_litellm_redaction_ip_action"],
                    capture_output=True, text=True, env=self._env({}), cwd=str(_REPO_ROOT),
                )
                if ok:
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                else:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("--litellm-redaction-ip-action must be one of", proc.stdout + proc.stderr)

    def test_an_empty_value_flag_is_refused_rather_than_replacing_the_recorded_one(self):
        for flag, key in (
            ("--litellm-redaction-ip-action", "LITELLM_REDACTION_IP_ACTION"),
            ("--litellm-redaction-ip-allow-cidrs", "LITELLM_REDACTION_IP_ALLOW_CIDRS"),
        ):
            with self.subTest(flag=flag):
                proc = subprocess.run(
                    ["bash", "-c",
                     f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                     f'parse_args {flag}=; echo "PASSED"'],
                    capture_output=True, text=True, env=self._env({key: "mask"}), cwd=str(_REPO_ROOT),
                )
                self.assertNotIn("PASSED", proc.stdout)
                self.assertIn(f"{flag}= was given an empty value", proc.stdout + proc.stderr)
                self.assertIn(f"set {key}= (empty) in install.env", proc.stdout + proc.stderr)

    def test_a_typed_ip_action_is_marked_so_main_checks_it_with_redaction_off(self):
        proc = subprocess.run(
            ["bash", "-c",
             f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
             "source scripts/installer/installer_common.sh\n"
             'parse_args --litellm-redaction-ip-action=hash; echo "PASSED=$PARAM_LITELLM_REDACTION_IP_ACTION_PASSED"\n'
             "validate_litellm_redaction_ip_action"],
            capture_output=True, text=True, env=self._env({}), cwd=str(_REPO_ROOT),
        )
        self.assertIn("PASSED=true", proc.stdout)
        self.assertNotEqual(proc.returncode, 0)

    def _bootstrap_over(self, tmp, recorded, script):
        existing = pathlib.Path(tmp) / "install.env"
        existing.write_text(recorded)
        existing.chmod(0o600)
        proc = subprocess.run(
            ["bash", "-c",
             f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
             "source scripts/installer/installer_common.sh\n"
             "resolve_shared_defaults\n"
             "PARAM_DRY_RUN=false; PARAM_MEMORY=file\n"
             f'{script}\nbootstrap_install_env_file "{existing}" some-tag'],
            capture_output=True, text=True, cwd=str(_REPO_ROOT),
            env=self._env({"KUBE_AGENTS_INSTALL_ENV": str(existing), "PROJECT_ID": "p",
                           "CLUSTER_NAME": "c", "REGION": "us-central1"}),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(existing.read_text(), recorded, "an existing install.env is never rewritten")
        return proc.stdout + proc.stderr

    def test_a_flag_over_a_file_that_does_not_record_it_warns_that_the_next_upgrade_reverts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(
                tmp, "PROJECT_ID=p\n",
                'PARAM_LITELLM_REDACTION_ENABLED=true; PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS="10.0.0.0/8 fd00::/8"',
            )
        # On over a file that records nothing, with no IP action: unrecorded
        # renders on, but leaves IP literals alone where an explicit true
        # pseudonymises them (#8467), so the next run undoes that part.
        self.assertIn("--litellm-redaction=true applies to this run only", out)
        self.assertIn("leaving IP literals alone unless the file sets LITELLM_REDACTION_IP_ACTION", out)
        self.assertIn("Set LITELLM_REDACTION_IP_ALLOW_CIDRS=10.0.0.0/8\\ fd00::/8 in", out)
        # With an IP action recorded the next run renders the same, and
        # nothing is said.
        with tempfile.TemporaryDirectory() as tmp:
            quiet = self._bootstrap_over(
                tmp, "LITELLM_REDACTION_IP_ACTION=mask\n",
                "PARAM_LITELLM_REDACTION_ENABLED=true; PARAM_LITELLM_REDACTION_IP_ACTION=mask",
            )
        self.assertNotIn("--litellm-redaction=true applies to this run only", quiet)
        with tempfile.TemporaryDirectory() as tmp:
            off = self._bootstrap_over(tmp, "PROJECT_ID=p\n", "PARAM_LITELLM_REDACTION_ENABLED=false")
        self.assertIn("--litellm-redaction=false applies to this run only", off)
        self.assertIn("records no LITELLM_REDACTION_ENABLED", off)
        self.assertIn("on when it records none", off)
        self.assertIn("so the next upgrade.sh or --menu apply can undo what this run set", off)
        self.assertIn("Set LITELLM_REDACTION_ENABLED=false in", off)

    def test_turning_redaction_off_over_an_empty_recorded_value_warns(self):
        # On by default (#8467): the generator reads an empty
        # LITELLM_REDACTION_ENABLED= as on, so --litellm-redaction=false over
        # it holds for one run, and the warning must not read "" as a
        # matching off.
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(tmp, "LITELLM_REDACTION_ENABLED=\n", "PARAM_LITELLM_REDACTION_ENABLED=false")
        self.assertIn("--litellm-redaction=false applies to this run only", out)
        self.assertIn("Set LITELLM_REDACTION_ENABLED=false in", out)
        self.assertIn("or repeat --litellm-redaction=false on", out)

    def test_enable_web_console_over_a_file_that_does_not_record_it_warns(self):
        # bootstrap_install_env_file never rewrites an existing install.env, so
        # the flag holds for one run; upgrade.sh and --menu regenerate tfvars
        # from the file and would remove the console again.
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(tmp, "PROJECT_ID=p\n", "PARAM_ENABLE_WEB_CONSOLE=true")
        self.assertIn("--enable-web-console=true applies to this run only", out)
        self.assertIn("records no WEB_CONSOLE_ENABLED", out)
        self.assertIn("upgrade.sh and --menu take no --enable-web-console", out)
        self.assertIn(
            "or repeat --enable-web-console on every later install.sh run.",
            out,
        )
        with tempfile.TemporaryDirectory() as tmp:
            quiet = self._bootstrap_over(tmp, "WEB_CONSOLE_ENABLED=true\n", "PARAM_ENABLE_WEB_CONSOLE=true")
        self.assertNotIn("applies to this run only", quiet)

    def test_a_run_that_agrees_with_the_file_is_silent(self):
        # PARAM_* is seeded from the file, and a recorded yes reads as true.
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(
                tmp, "LITELLM_REDACTION_ENABLED=yes\nLITELLM_REDACTION_IP_ACTION=mask\n",
                "PARAM_LITELLM_REDACTION_ENABLED=true; PARAM_LITELLM_REDACTION_IP_ACTION=mask",
            )
        self.assertNotIn("applies to this run only", out)

    def test_main_validates_then_exports_before_the_generator_and_the_bootstrap(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        seed_line = 'local redaction_ip_action="${PARAM_LITELLM_REDACTION_IP_ACTION:-$DEFAULT_LITELLM_REDACTION_IP_ACTION}"'
        validate_line = "validate_litellm_redaction_ip_action || exit 1"
        export_lines = (
            'export LITELLM_REDACTION_ENABLED="$redaction_enabled"',
            'export LITELLM_REDACTION_IP_ACTION="$redaction_ip_action"',
            'export LITELLM_REDACTION_IP_ALLOW_CIDRS="$PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS"',
        )
        rules_line = 'hcl_redaction_rules "$LITELLM_REDACTION_RULES" >/dev/null || exit 1'
        toggle_line = 'if [ -n "$redaction_enabled" ] && ! is_bool_spelling "$redaction_enabled"; then'
        gate_line = 'if [ "$redaction_on" = "true" ] || [ "${PARAM_LITELLM_REDACTION_IP_ACTION_PASSED:-false}" = "true" ]; then'
        for line in (seed_line, validate_line, rules_line, toggle_line, gate_line, *export_lines):
            self.assertIn(line, text[main_start:], f"main() no longer carries: {line}")
        # The early checks stop the run before the rest of the interview.
        gitops_step = text.index('print_step "8. GitOps Infrastructure Repository Setup"', main_start)
        for line in (toggle_line, gate_line, validate_line, rules_line):
            self.assertLess(text.index(line, main_start), gitops_step, line)
        seed = text.index(seed_line, main_start)
        validated = text.index(validate_line, main_start)
        generator = text.index('write_tfvars_from_state "$tfvars_file" "$image_tag"', main_start)
        bootstrap = text.index('bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"', main_start)
        self.assertLess(seed, validated)
        for line in export_lines:
            exported = text.index(line, main_start)
            self.assertLess(validated, exported)
            self.assertLess(exported, generator)
            self.assertLess(exported, bootstrap)


class ScopedSaPoolPersistsThroughInstallEnvTest(unittest.TestCase):
    """SCOPED_SA_POOL_ENABLED and SCOPED_SA_POOL_MAX_ACCOUNTS follow the gateway
    redaction keys: a first install records what it exported, the next run
    reads it back, a flag beats the file for one run and says so, and main()
    refuses a misspelt switch before anything is written."""

    _bootstrap_with_export = ModelMaxTokensPersistsThroughInstallEnvTest._bootstrap_with_export
    _read_back = ModelMaxTokensPersistsThroughInstallEnvTest._read_back
    _bootstrap_over = LitellmRedactionPersistsThroughInstallEnvTest._bootstrap_over

    @staticmethod
    def _env(overrides):
        env = get_isolated_test_env(overrides=overrides)
        for key in ("SCOPED_SA_POOL_ENABLED", "SCOPED_SA_POOL_MAX_ACCOUNTS"):
            env.pop(key, None)
        env.update(overrides)
        return env

    def test_the_first_run_records_the_export_and_the_next_run_reads_it_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(
                tmp, "export SCOPED_SA_POOL_ENABLED=true SCOPED_SA_POOL_MAX_ACCOUNTS=250"
            )
            text = dest.read_text()
            self.assertIn("SCOPED_SA_POOL_ENABLED=true\n", text)
            self.assertIn("SCOPED_SA_POOL_MAX_ACCOUNTS=250\n", text)
            out = self._read_back(
                dest, 'echo "ON=[$PARAM_SCOPED_SA_POOL_ENABLED] MAX=[$PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS]"'
            )
            self.assertIn("ON=[true] MAX=[250]", out)

    def test_an_unset_value_is_recorded_as_the_default_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = self._bootstrap_with_export(tmp, ":")
            text = dest.read_text()
            self.assertIn("SCOPED_SA_POOL_ENABLED=false\n", text)
            self.assertIn("SCOPED_SA_POOL_MAX_ACCOUNTS=''\n", text)

    def test_a_flag_over_a_file_that_does_not_record_it_warns_that_the_next_upgrade_reverts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(
                tmp, "PROJECT_ID=p\n",
                "PARAM_SCOPED_SA_POOL_ENABLED=true; PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS=250",
            )
        self.assertIn("--scoped-sa-pool-enabled=true applies to this run only", out)
        self.assertIn("records no SCOPED_SA_POOL_ENABLED", out)
        self.assertIn("Set SCOPED_SA_POOL_ENABLED=true in", out)
        # The consequence is read per direction: a typed =true is undone by the
        # next apply deleting the accounts, a typed =false by it recreating them.
        self.assertIn("accounts this run deleted are recreated and the broker re-armed", out)
        self.assertIn("--scoped-sa-pool-max-accounts=250 applies to this run only", out)
        self.assertIn("Set SCOPED_SA_POOL_MAX_ACCOUNTS=250 in", out)

    def test_a_run_that_agrees_with_the_file_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._bootstrap_over(
                tmp, "SCOPED_SA_POOL_ENABLED=yes\nSCOPED_SA_POOL_MAX_ACCOUNTS=250\n",
                "PARAM_SCOPED_SA_POOL_ENABLED=true; PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS=250",
            )
        self.assertNotIn("applies to this run only", out)

    def test_main_validates_then_exports_before_the_generator_and_the_bootstrap(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        seed_line = 'local scoped_sa_pool_enabled="${PARAM_SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}"'
        toggle_line = 'if ! is_bool_spelling "$scoped_sa_pool_enabled"; then'
        cap_line = 'require_scoped_sa_pool_max_accounts "$scoped_sa_pool_max_accounts" || exit 1'
        export_lines = (
            'export SCOPED_SA_POOL_ENABLED="$scoped_sa_pool_enabled"',
            'export SCOPED_SA_POOL_MAX_ACCOUNTS="$scoped_sa_pool_max_accounts"',
        )
        for line in (seed_line, toggle_line, cap_line, *export_lines):
            self.assertIn(line, text[main_start:], f"main() no longer carries: {line}")
        gitops_step = text.index('print_step "8. GitOps Infrastructure Repository Setup"', main_start)
        for line in (toggle_line, cap_line):
            self.assertLess(text.index(line, main_start), gitops_step, line)
        validated = text.index(cap_line, main_start)
        generator = text.index('write_tfvars_from_state "$tfvars_file" "$image_tag"', main_start)
        bootstrap = text.index('bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"', main_start)
        self.assertLess(text.index(seed_line, main_start), validated)
        for line in export_lines:
            exported = text.index(line, main_start)
            self.assertLess(validated, exported)
            self.assertLess(exported, generator)
            self.assertLess(exported, bootstrap)


class PlatformAgentModeKeyIsIgnoredTest(unittest.TestCase):
    """PLATFORM_AGENT_MODE once chose the component stack. Every install runs
    the A2A stack, so install.sh takes no --mode, unsets the key at source
    time, and says once at step 2 that a file still assigning it is not read
    (note_ignored_platform_agent_mode_key, tests/test_installer_common.py)."""

    @staticmethod
    def _env(overrides):
        env = get_isolated_test_env(overrides=overrides)
        env.pop("PLATFORM_AGENT_MODE", None)
        env.update(overrides)
        return env

    def _run(self, body, install_env=None, extra_env=None):
        """Source install.sh against install_env and installer_common.sh, then
        run body. With no install_env, install.sh is a copy alone in a
        directory that is not a checkout, under an empty HOME, so no
        install.env is found anywhere: sourcing the checkout's install.sh
        would land on <repo>/install.env, the file a developer who installs
        from this clone has."""
        env = {"KUBE_AGENTS_INSTALL_ENV": str(install_env)} if install_env else {}
        env.update(extra_env or {})
        with tempfile.TemporaryDirectory() as tmp:
            install_sh, cwd = _INSTALL_SH, _REPO_ROOT
            if not install_env:
                cwd = pathlib.Path(tmp) / "bare"
                home = pathlib.Path(tmp) / "home"
                cwd.mkdir()
                home.mkdir()
                install_sh = cwd / "install.sh"
                shutil.copy(_INSTALL_SH, install_sh)
                shutil.copy(_REPO_ROOT / "install.defaults.env", cwd / "install.defaults.env")
                env["HOME"] = str(home)
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{install_sh}"\n'
                f'source "{_REPO_ROOT / "scripts" / "installer" / "installer_common.sh"}"\n'
                f"{body}\n"
            )
            run_env = self._env(env)
            if not install_env:
                run_env.pop("KUBE_AGENTS_INSTALL_ENV", None)
            return subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True,
                env=run_env, cwd=str(cwd), stdin=subprocess.DEVNULL, check=False,
            )

    def _file(self, tmp, content):
        path = pathlib.Path(tmp) / "install.env"
        path.write_text(content)
        path.chmod(0o600)
        return path

    def test_a_recorded_or_exported_mode_is_unset_at_source_time_and_refuses_nothing(self):
        for content in ("PLATFORM_AGENT_MODE=today\n", "PLATFORM_AGENT_MODE=next\n", "PLATFORM_AGENT_MODE=\n", ""):
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    proc = self._run(
                        'echo "MODE=[${PLATFORM_AGENT_MODE:-}]"; parse_args --non-interactive; resolve_shared_defaults; '
                        'rc=0; check_flags_against_install_env || rc=$?; echo "rc=$rc"',
                        install_env=self._file(tmp, content), extra_env={"PLATFORM_AGENT_MODE": "next"},
                    )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("MODE=[]", proc.stdout)
                self.assertIn("rc=0", proc.stdout)

    def test_the_notice_is_printed_once_at_step_2_from_the_file_alone(self):
        for content, expected in (("PLATFORM_AGENT_MODE=today\n", 1), ("PLATFORM_AGENT_MODE=\n", 1), ("PROJECT_ID=p\n", 0)):
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    path = self._file(tmp, content)
                    proc = self._run(
                        'note_ignored_platform_agent_mode_key "$INSTALL_ENV_FILE"; '
                        'note_ignored_platform_agent_mode_key "$INSTALL_ENV_FILE"; echo "rc=$?"',
                        install_env=path, extra_env={"PLATFORM_AGENT_MODE": "next"},
                    )
                out = proc.stdout + proc.stderr
                self.assertIn("rc=0", proc.stdout, out)
                self.assertEqual(out.count("still sets PLATFORM_AGENT_MODE, which is no longer read"), expected, out)
                if expected:
                    self.assertIn(f"{path} still sets PLATFORM_AGENT_MODE", out)
                    self.assertIn("You may remove the key.", out)

    def test_mode_is_no_longer_a_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run('parse_args --mode=next; echo "went on"', install_env=self._file(tmp, ""))
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("went on", proc.stdout)
        text = _INSTALL_SH.read_text()
        self.assertNotIn("--mode=", text)
        self.assertNotIn("PARAM_PLATFORM_AGENT_MODE", text)
        self.assertNotIn("DEFAULT_PLATFORM_AGENT_MODE", text)

    def test_main_notes_the_ignored_key_at_step_2_before_the_flag_check(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        defaults = text.index("\n  resolve_shared_defaults\n", main_start)
        note = text.index('note_ignored_platform_agent_mode_key "${INSTALL_ENV_FILE:-}"', main_start)
        check = text.index("\n  check_flags_against_install_env || exit 1\n", main_start)
        self.assertLess(defaults, note)
        self.assertLess(note, check)
        # The bootstrap unsets the value before anything runs from the environment.
        bootstrap = text.index("bootstrap_install_env() {")
        self.assertIn("unset PLATFORM_AGENT_MODE", text[bootstrap:text.index("\n}\n", bootstrap)])

    def test_a_mirrored_install_is_not_told_the_bus_images_are_unmirrored(self):
        """The chart renders the bus's four images from a2aBus.images under
        global.thirdPartyImageRegistry, the same way it renders
        FLUENT_BIT_IMAGE, so the installer no longer warns that a third-party
        prefix leaves them on Docker Hub; the warning would be false."""
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        self.assertNotIn("still pulls the NATS bus", text[main_start:])
        self.assertNotIn("A2A_NATS_IMAGE", text[main_start:])
        # The prefix still reaches the composition.
        self.assertIn('export THIRD_PARTY_REGISTRY_PREFIX="$third_party_registry_prefix"', text[main_start:])

    def test_google_chat_is_never_said_to_go_unanswered(self):
        """The operator renders the hermes-bridge (#2603), so Chat is answered
        there and the installer must not say it goes unanswered."""
        text = _INSTALL_SH.read_text()
        self.assertNotIn("nothing answers it until a hermes-bridge sidecar", text)
        self.assertNotIn("$platform_agent_mode", text)


class GatewayHomeChannelUnsetWiringTest(unittest.TestCase):
    """Where install.sh calls the #3320 home-channel warning and its closing
    summary. The functions are tested in test_installer_common.py; these pin
    the call sites a review found wrong: the Day-2 menu read the home channel
    before exporting the one just typed, and two exits skipped the summary."""

    def setUp(self):
        self.text = _INSTALL_SH.read_text()

    def test_the_menu_exports_its_home_channel_before_warning(self):
        export = self.text.index('export GOOGLE_CHAT_HOME_CHANNEL="$google_chat_home_channel"')
        warn = self.text.index("warn_gateway_home_channel_unset_from_env\n", export)
        refuse = self.text.index("refuse_slack_gateway_settings_from_env || return 1")
        self.assertLess(export, refuse)
        self.assertLess(refuse, warn)
        self.assertLess(warn - refuse, 200, "the menu's warning moved away from its Slack check")

    def test_the_apply_path_warns_right_after_its_slack_check(self):
        # The route --dry-run and a non-interactive apply take (#3320).
        refuse = self.text.index("  elif ! refuse_slack_gateway_settings_from_env flags; then")
        warn = self.text.index("  warn_gateway_home_channel_unset_from_env flags\n", refuse)
        self.assertLess(warn - refuse, 600, "the apply path's warning moved away from its Slack check")
        self.assertLess(warn, self.text.index('print_success "Terraform input saved to: $tfvars_file"', refuse))

    def test_every_exit_that_warned_ends_on_the_summary(self):
        for report in ('write_json_report "DRY_RUN_SUCCESS"', 'write_json_report "PAUSED"',
                       'write_json_report "GENERATE_ONLY_SUCCESS"'):
            with self.subTest(exit=report):
                at = self.text.index(report)
                tail = self.text[at:self.text.index("exit 0", at)]
                self.assertIn("print_gateway_home_channel_unset_summary flags", tail)
        menu = self.text.index("    run_menu_system\n")
        self.assertIn("print_gateway_home_channel_unset_summary", self.text[menu:self.text.index("exit 0", menu)])
        main_end = self.text.index('\nif [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ]; then')
        self.assertIn("  print_gateway_home_channel_unset_summary flags\n}\n", self.text[main_end - 400:main_end + 1])


class SlackGatewaySettingsWiringTest(unittest.TestCase):
    """#2812 on install.sh. A run with Slack on, Chat on or off,
    hands Slack to the A2A gateway. It refuses an email in the allowlist, a
    home channel that is not a channel id, or a list of bot tokens.

    The step-6 call refuses as soon as the chat interview has settled those
    values, before the generator, install.env or any apply. A second call
    after the generator catches a bot token recovered from the live Secret,
    still before install.env and the apply. The menu's apply checks before
    it saves and again after its generator. The check itself is
    refuse_slack_gateway_settings (tests/test_installer_common.py)."""

    _CALL = (
        'refuse_slack_gateway_settings '
        '"$slack_enabled" "$google_chat_enabled" "$slack_allowed_users" "$slack_home_channel" "$slack_bot_token" '
        'flags || exit 1'
    )
    _STEP6_END = "\n  fi\n"
    _ENV_CALL_MAIN = "  elif ! refuse_slack_gateway_settings_from_env flags; then\n"
    _ENV_WARN_MAIN = '    refuse_slack_gateway_settings_from_env flags "$SCOPE_CHECK_MODE_WARN"\n'
    _ENV_CALL_MENU = "        refuse_slack_gateway_settings_from_env || return 1\n"
    _ENV_CALL_MENU_AFTER = "        if ! refuse_slack_gateway_settings_from_env; then\n"
    _GENERATOR = (
        "  KUBE_AGENTS_GENERATE_API_SERVER_KEY=true \\\n"
        "    KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true \\\n"
        "    KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true \\\n"
        '    write_tfvars_from_state "$tfvars_file" "$image_tag"\n'
    )
    _SAVED = '  print_success "Terraform input saved to: $tfvars_file"\n'
    _MENU_ARM = '      6)\n        print_step "Saving & Re-applying Configuration State"\n'
    _CHAT_STEP = '  print_step "6. Chat & Messaging Integrations Setup"\n'
    _env = staticmethod(PlatformAgentModeKeyIsIgnoredTest._env)
    _run = PlatformAgentModeKeyIsIgnoredTest._run
    _file = PlatformAgentModeKeyIsIgnoredTest._file

    def _chat_step(self):
        """main()'s step 6 through the refusal, as a function: the real
        interview code, run non-interactively, then the check."""
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        start = text.index(self._CHAT_STEP, main_start)
        end = text.index(self._STEP6_END, text.index(self._CALL, start)) + len(self._STEP6_END)
        return f"_chat_step() {{\n{text[start:end]}\n}}\n"

    def _step(self, flags, content):
        stubs = (
            "has_controlling_tty() { return 1; }\n"
            "gke_dns_endpoint_flag() { GKE_DNS_ENDPOINT_FLAG=\"\"; }\n"
            "tf_state_chat_subscription_name() { :; }\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, content)
            proc = self._run(
                f"{stubs}{self._chat_step()}parse_args --non-interactive {flags}\n"
                # As main's step 2 runs them.
                "resolve_shared_defaults\n"
                "check_flags_against_install_env || exit 1\n"
                # Set by steps 4 and 5; the no-chat arm prints them.
                "project_id=p region=r cluster_name=c\n"
                '_chat_step; echo "went on"',
                install_env=path,
            )
            after = path.read_text()
        self.assertEqual(after, content, "the refusal rewrote install.env")
        return proc

    def test_slack_on_the_gateway_refuses_each_setting_before_anything_is_written(self):
        token = "xoxb-1-secretpart"
        for flags, content, says in (
            ("--enable-slack --slack-allowed-users=U0123ABCD,alice@example.com", "",
             "SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com."),
            ("", "SLACK_ENABLED=true\nSLACK_ALLOWED_USERS=\"U0123ABCD, alice@example.com\"\n",
             "SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com."),
            ("--enable-slack --slack-home-channel=D0123ABCD", "",
             "SLACK_HOME_CHANNEL is 'D0123ABCD', which is not a Slack channel id (C... or G...)."),
            ("", "SLACK_ENABLED=true\nSLACK_HOME_CHANNEL=U0123ABCD\n",
             "SLACK_HOME_CHANNEL is 'U0123ABCD', which is not a Slack channel id (C... or G...)."),
            (f"--enable-slack --slack-bot-token={token},{token}", "",
             "SLACK_BOT_TOKEN holds 2 tokens"),
            ("", f"SLACK_ENABLED=true\nSLACK_BOT_TOKEN={token},{token}\n",
             "SLACK_BOT_TOKEN holds 2 tokens"),
            # Google Chat beside Slack shares the gateway, so it lifts nothing.
            ("--enable-google-chat --enable-slack --slack-home-channel=D0DM", "",
             "SLACK_HOME_CHANNEL is 'D0DM', which is not a Slack channel id (C... or G...)."),
            ("", f"GOOGLE_CHAT_ENABLED=true\nSLACK_ENABLED=true\nSLACK_BOT_TOKEN={token},{token}\n",
             "SLACK_BOT_TOKEN holds 2 tokens"),
        ):
            with self.subTest(flags=flags.replace("secretpart", "*"), content=content.replace("secretpart", "*")):
                proc = self._step(flags, content)
                out = proc.stdout + proc.stderr
                self.assertNotIn("went on", proc.stdout, out)
                self.assertEqual(proc.returncode, 1, out)
                self.assertIn(says, out)
                self.assertIn("in install.env or --slack-", out)
                self.assertNotIn("secretpart", out)

    def test_the_cases_the_refusal_leaves_alone_go_on(self):
        for flags, content in (
            # Member IDs, a channel id and one token.
            ("--enable-slack --slack-allowed-users=U0123ABCD,W0456EFGH --slack-home-channel=C0123ABCD", ""),
            ("", "SLACK_ENABLED=true\nSLACK_ALLOWED_USERS=U0123ABCD\nSLACK_HOME_CHANNEL=G0123ABCD\n"),
            # A leftover PLATFORM_AGENT_MODE is not read.
            ("", "PLATFORM_AGENT_MODE=today\nSLACK_ENABLED=true\nSLACK_ALLOWED_USERS=U0123ABCD\nSLACK_HOME_CHANNEL=G0123ABCD\n"),
            # Without Slack: the Slack keys are inert.
            ("", "SLACK_ENABLED=false\nSLACK_ALLOWED_USERS=alice@example.com\n"),
            # Chat and Slack, each setting one the gateway takes.
            ("--enable-google-chat --enable-slack --slack-allowed-users=U0123ABCD --slack-home-channel=C0123ABCD", ""),
        ):
            with self.subTest(flags=flags, content=content):
                proc = self._step(flags, content)
                out = proc.stdout + proc.stderr
                self.assertIn("went on", proc.stdout, out)
                self.assertNotIn("look like emails", out)
                self.assertNotIn("which is not a Slack channel id", out)
                self.assertNotIn("SLACK_BOT_TOKEN holds", out)

    def test_main_refuses_after_the_interview_and_again_after_recovery_before_any_write(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        self.assertEqual(text.count(self._CALL), 1)
        self.assertEqual(text.count(self._ENV_CALL_MAIN), 1)
        self.assertEqual(text.count(self._ENV_WARN_MAIN), 1)
        call = text.index(self._CALL, main_start)
        # After the Slack prompts settle the values, so an interactive answer
        # is checked too.
        self.assertLess(text.index("      _prompt_slack_settings\n      ;;\n    4)", main_start), call)
        self.assertLess(call, text.index('print_step "7. AI Model Provider Credentials"', main_start))
        # The second call follows the generator's Secret recovery.
        recovery = text.index("\n  require_slack_tokens_after_recovery\n", main_start)
        env_call = text.index(self._ENV_CALL_MAIN, main_start)
        self.assertLess(text.index('write_tfvars_from_state "$tfvars_file" "$image_tag"', main_start), env_call)
        self.assertLess(recovery, env_call)
        for later in (
            'bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"',
            "\n  record_flags_into_install_env\n",
            "\n    record_flags_into_install_env\n",
            'print_step "12. Applying the Install (Terraform + Helm)"',
        ):
            with self.subTest(later=later):
                self.assertLess(call, text.index(later, main_start))
                self.assertLess(env_call, text.index(later, main_start))

    def test_the_menu_apply_refuses_before_it_saves_and_after_its_generator(self):
        text = _INSTALL_SH.read_text()
        arm = text.index('        print_step "Saving & Re-applying Configuration State"\n')
        self.assertEqual(text.count(self._ENV_CALL_MENU), 1)
        self.assertEqual(text.count(self._ENV_CALL_MENU_AFTER), 1)
        first = text.index(self._ENV_CALL_MENU, arm)
        second = text.index(self._ENV_CALL_MENU_AFTER, arm)
        # After the export of the two toggles the menu edits, so the check
        # reads them.
        self.assertLess(text.index('export GOOGLE_CHAT_ENABLED="$google_chat_enabled" SLACK_ENABLED="$slack_enabled"', arm), first)
        self.assertLess(first, text.index("save_env_var PROJECT_ID", arm))
        generator = text.index('write_tfvars_from_state "$(tf_compose_dir "$repo_dir")/terraform.tfvars" "$image_tag"', arm)
        self.assertLess(generator, second)
        self.assertLess(second, text.index('run_lifecycle_apply "$repo_dir"', arm))


    # ── the interview re-asks rather than refusing after it ──

    def _interview(self, flags, content, answers, choice="2", locale=None):
        """Step 6 on an interactive run: prompt_menu picks `choice`, and
        prompt_read answers from `answers` in order, echoing each prompt."""
        stubs = (
            (f"export LC_ALL={locale}\n" if locale else "")
            + "has_controlling_tty() { return 0; }\n"
            "gke_dns_endpoint_flag() { GKE_DNS_ENDPOINT_FLAG=\"\"; }\n"
            "tf_state_chat_subscription_name() { :; }\n"
            f'prompt_menu() {{ local v="${{!#}}"; printf -v "$v" "%s" "{choice}"; }}\n'
            "ANSWERS=()\n"
            + "".join(f"ANSWERS+=({shlex.quote(a)})\n" for a in answers)
            + "ASKED=0\n"
            # The default is echoed as prompt_read prints it ("[default: …]",
            # the label over the value), so a secret shown there is caught.
            # An answer of "<enter>" takes the default, as an empty one does.
            'prompt_read() { echo "PROMPT: $1 [default: ${5:-${3:-}}]"; local a="${ANSWERS[$ASKED]}"; '
            '[ "$a" = "<enter>" ] && a="${3:-}"; printf -v "$2" "%s" "$a"; ASKED=$((ASKED + 1)); }\n'
        )
        # The values are main()'s locals, so they are echoed inside the slice.
        body, tail = self._chat_step().rsplit("\n}\n", 1)
        step = (
            body + '\n  echo "USERS=[$slack_allowed_users] HOME=[$slack_home_channel] '
            'TOKENS=$(slack_bot_token_list_count "$slack_bot_token")"\n}\n' + tail
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, content)
            proc = self._run(
                f"{stubs}{step}parse_args {flags}\n"
                "resolve_shared_defaults\n"
                "check_flags_against_install_env || exit 1\n"
                "project_id=p region=r cluster_name=c\n"
                '_chat_step; echo "went on ASKED=$ASKED"',
                install_env=path,
            )
        return proc

    def test_the_interview_asks_for_what_the_gateway_takes_and_re_asks_a_bad_answer(self):
        # Bot token, app token, allowlist, home channel, home name, with a
        # bad answer before each of the three the gateway checks.
        answers = ["xoxb-1-secretpart,xoxb-2-secretpart", "xoxb-1-secretpart", "xapp-1",
                   "U0123ABCD,alice@example.com", "U0123ABCD", "D0123ABCD", "C0123ABCD", "#ops"]
        proc = self._interview("", "", answers)
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=8", proc.stdout, out)
        self.assertIn("USERS=[U0123ABCD] HOME=[C0123ABCD] TOKENS=", proc.stdout)
        self.assertIn("PROMPT: Slack Bot Token (xoxb-..., one workspace: the A2A gateway takes a single token)", out)
        self.assertIn("PROMPT: Allowed Slack member IDs (comma-separated, such as U0123ABCD; not emails)", out)
        self.assertIn("PROMPT: Slack Home Channel ID (a channel ID such as C0123456789; alerts and reports post there)", out)
        self.assertNotIn("User IDs / Emails", out)
        self.assertNotIn("comma-separated for several workspaces", out)
        # Each bad answer is named and asked again, once.
        self.assertIn("SLACK_BOT_TOKEN holds 2 tokens. The A2A gateway takes one workspace's bot token; enter one.", out)
        self.assertIn("These look like emails: alice@example.com.", out)
        self.assertIn("'D0123ABCD' is not a Slack channel id (C... or G...).", out)
        self.assertEqual(out.count("PROMPT: Slack Bot Token"), 2)
        self.assertEqual(out.count("PROMPT: Allowed Slack member IDs"), 2)
        self.assertEqual(out.count("PROMPT: Slack Home Channel ID"), 2)
        self.assertNotIn("secretpart", out)

    def test_a_re_ask_offers_only_a_default_it_shows(self):
        # Bot token: a stray comma, then one token. Allowlist: emails, then
        # Enter, which keeps the refused list (an empty one would admit
        # everyone) under a default that shows it, then IDs. Home channel: a
        # DM, then Enter, which clears it, and a yes to going on without one
        # (#3320).
        answers = ["xoxb-1-secretpart,", "xoxb-1-secretpart", "xapp-1",
                   "U0123ABCD,alice@example.com", "<enter>", "U0123ABCD",
                   "D0123ABCD", "<enter>", "y", "#ops"]
        proc = self._interview("", "", answers)
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=10", proc.stdout, out)
        self.assertIn("USERS=[U0123ABCD] HOME=[] TOKENS=", proc.stdout)
        self.assertIn("SLACK_BOT_TOKEN holds a comma or space.", out)
        self.assertEqual(out.count("These look like emails: alice@example.com."), 2)
        self.assertIn("PROMPT: Allowed Slack member IDs (comma-separated, such as U0123ABCD; not emails) "
                      "[default: U0123ABCD,alice@example.com]", out)
        self.assertNotIn("[default: empty list]", out.split("These look like emails", 1)[1])
        self.assertIn("PROMPT: Slack Home Channel ID (a channel ID such as C0123456789; alerts and reports post there) [default: ]", out)
        self.assertNotIn("secretpart", out)

    def test_an_empty_home_channel_is_confirmed_or_asked_again(self):
        # #3320: the gateway posts alerts only to a home channel.
        # Declining the warning asks again; accepting keeps the empty answer.
        lead = ["xoxb-1-secretpart", "xapp-1", "U0123ABCD"]
        proc = self._interview("", "", lead + ["", "n", "C0123ABCD", "#ops"])
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=7", proc.stdout, out)
        self.assertIn("HOME=[C0123ABCD]", proc.stdout, out)
        self.assertIn("SLACK_HOME_CHANNEL is empty", out)
        self.assertIn("PROMPT: Continue without a home channel for now? (y/N)", out)
        proc = self._interview("", "", lead + ["", "y", "#ops"])
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=6", proc.stdout, out)
        self.assertIn("HOME=[]", proc.stdout, out)
        # A home channel given at once is not questioned.
        proc = self._interview("", "", lead + ["C0123ABCD", "#ops"])
        self.assertNotIn("Continue without a home channel", proc.stdout + proc.stderr)

    def test_a_home_channel_of_unicode_space_is_confirmed(self):
        # The operator trims with strings.TrimSpace, so such an answer is no
        # home channel at all; [[:space:]] misses it in the C locale.
        for locale in ("C", "en_US.UTF-8"):
            with self.subTest(locale=locale, platform="slack"):
                lead = ["xoxb-1-secretpart", "xapp-1", "U0123ABCD"]
                proc = self._interview("", "", lead + ["\u00a0", "n", "C0123ABCD", "#ops"], locale=locale)
                out = proc.stdout + proc.stderr
                self.assertIn("PROMPT: Continue without a home channel for now? (y/N)", out)
                self.assertIn("HOME=[C0123ABCD]", proc.stdout, out)
            with self.subTest(locale=locale, platform="google_chat"):
                proc = self._interview("", "", ["", "", "", "", "\u3000\u202f", "y"], choice="1", locale=locale)
                out = proc.stdout + proc.stderr
                self.assertIn("PROMPT: Continue without a home channel for now? (y/N)", out)
                self.assertIn("went on ASKED=6", proc.stdout, out)

    def test_the_google_chat_home_channel_is_confirmed_too(self):
        # #3320 on Chat, which the gateway takes whenever it is enabled under
        # next. Allowlist, Chat project ID, topic, subscription, then the home channel.
        lead = ["", "", "", ""]
        proc = self._interview("", "", lead + ["", "n", "spaces/AAA"], choice="1")
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=7", proc.stdout, out)
        self.assertIn("PROMPT: Google Chat Home Channel / Space ID (e.g. spaces/AAAA...; alerts and reports post there)", out)
        self.assertIn("GOOGLE_CHAT_HOME_CHANNEL is empty", out)
        self.assertIn("PROMPT: Continue without a home channel for now? (y/N)", out)
        proc = self._interview("", "", lead + ["", "y"], choice="1")
        self.assertIn("went on ASKED=6", proc.stdout, proc.stdout + proc.stderr)

    def test_choosing_both_asks_the_gateway_prompts(self):
        # Allowlist, Chat project ID, topic, subscription and home for Chat, then Slack's five.
        chat = ["", "", "", "", "spaces/AAA"]
        answers = ["xoxb-1-secretpart", "xapp-1", "U0123ABCD", "C0123ABCD", "#ops"]
        proc = self._interview("", "", chat + answers, choice="3")
        out = proc.stdout + proc.stderr
        self.assertIn("went on ASKED=10", proc.stdout, out)
        self.assertIn("PROMPT: Slack Bot Token (xoxb-..., one workspace: the A2A gateway takes a single token)", out)
        self.assertNotIn("comma-separated for several workspaces", out)

    def test_a_seeded_slack_home_that_is_not_an_id_names_no_platform(self):
        # Both on, Chat's home left empty, install.env seeding a Slack home the
        # gateway cannot arm: the Chat warning says the posts are kept for the
        # digest, not that they go to Slack's home channel.
        for seeded, there in (("#general", None), ("C0123ABCD", "Slack's home channel")):
            with self.subTest(seeded=seeded):
                chat = ["", "", "", "", "", "y"]
                answers = ["xoxb-1-secretpart", "xapp-1", "U0123ABCD", "C0123ABCD", "#ops"]
                proc = self._interview("", f"SLACK_HOME_CHANNEL={seeded}\n", chat + answers, choice="3")
                out = proc.stdout + proc.stderr
                warning = out.split("GOOGLE_CHAT_HOME_CHANNEL is empty", 1)[1].split("PROMPT:", 1)[0]
                if there:
                    self.assertIn(f"go to {there} meanwhile", warning, out)
                else:
                    self.assertIn("keeps them for one digest", warning, out)
                    self.assertNotIn("meanwhile", warning)

    # ── after the generator's Secret recovery ──

    def _after_generator(self, keys, dry_run=False):
        """main()'s run from the generator through "Terraform input saved",
        with the generator stubbed to write the tfvars and recover a bot
        token list from the live Secret, then a marker for the apply."""
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        start = text.index(self._GENERATOR, main_start)
        end = text.index(self._SAVED, start) + len(self._SAVED)
        with tempfile.TemporaryDirectory() as tmp:
            tfvars = pathlib.Path(tmp) / "terraform.tfvars"
            exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in keys.items())
            script = (
                "write_tfvars_from_state() { echo 'slack_bot_token = \"xoxb-a,xoxb-b\"' > \"$1\"; "
                "export SLACK_BOT_TOKEN='xoxb-1-secretpart,xoxb-2-secretpart'; "
                "print_info \"Recovered SLACK_BOT_TOKEN from the live Secret\"; }\n"
                f"{exports}"
                f'tfvars_file="{tfvars}" image_tag=0.9.0 PARAM_MEMORY_EXPLICIT=true PARAM_DRY_RUN={"true" if dry_run else "false"}\n'
                f"_after() {{\n{text[start:end]}\n}}\n"
                '_after; echo "APPLIED"\n'
            )
            proc = self._run(script)
            exists = tfvars.exists()
        return proc, exists

    def test_a_token_list_recovered_from_the_secret_is_refused_before_the_apply(self):
        proc, exists = self._after_generator({
            "SLACK_ENABLED": "true", "GOOGLE_CHAT_ENABLED": "false",
            "SLACK_APP_TOKEN": "xapp-1", "SLACK_BOT_TOKEN": "",
        })
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("Recovered SLACK_BOT_TOKEN", out)
        self.assertIn("SLACK_BOT_TOKEN holds 2 tokens", out)
        self.assertIn("in install.env or --slack-bot-token and run again", out)
        self.assertNotIn("APPLIED", out)
        self.assertNotIn("secretpart", out)
        # The tfvars rendered the refused token, so it is removed rather than
        # left for a --generate-only handoff or a manual lifecycle.sh apply.
        self.assertFalse(exists)
        self.assertIn("which carried the refused settings", out)

    def test_a_recovered_token_list_is_refused_with_google_chat_beside_slack(self):
        # The gateway takes Slack beside Google Chat, so Chat lifts nothing.
        proc, exists = self._after_generator({"PLATFORM_AGENT_MODE": "next", "SLACK_ENABLED": "true",
                                              "GOOGLE_CHAT_ENABLED": "true",
                                              "SLACK_APP_TOKEN": "xapp-1", "SLACK_BOT_TOKEN": ""})
        out = proc.stdout + proc.stderr
        self.assertNotIn("APPLIED", proc.stdout, out)
        self.assertIn("SLACK_BOT_TOKEN holds 2 tokens", out)
        self.assertFalse(exists)

    def test_a_dry_run_warns_instead_of_refusing(self):
        proc, exists = self._after_generator({
            "SLACK_ENABLED": "true", "SLACK_APP_TOKEN": "xapp-1", "SLACK_BOT_TOKEN": "",
            "SLACK_ALLOWED_USERS": "alice@example.com",
        }, dry_run=True)
        out = proc.stdout + proc.stderr
        self.assertIn("APPLIED", proc.stdout, out)
        self.assertIn("An applying run would be refused: SLACK_BOT_TOKEN holds 2 tokens", out)
        self.assertIn("An applying run would be refused: SLACK_ALLOWED_USERS holds entries that look like emails", out)
        self.assertTrue(exists)

    def test_a_dry_run_is_not_refused_at_the_interview(self):
        proc = self._step("--dry-run --enable-slack --slack-allowed-users=alice@example.com", "")
        self.assertIn("went on", proc.stdout, proc.stdout + proc.stderr)

    # ── the menu's Save & Apply ──

    _MENU_GENERATOR_RECOVERS_A_LIST = (
        "write_tfvars_from_state() { echo generated > \"$1\"; "
        "export SLACK_BOT_TOKEN='xoxb-1-secretpart,xoxb-2-secretpart'; }\n"
    )

    def _menu_apply(self, generator, call='rc=0; _menu_apply || rc=$?; echo "rc=$rc"\n'):
        """The menu's Save & Apply arm, run as a function with `generator`
        standing in for write_tfvars_from_state. mktemp records each file it
        makes, so a copy of install.env left behind can be found (macOS's
        mktemp ignores TMPDIR when given no template)."""
        text = _INSTALL_SH.read_text()
        start = text.index(self._MENU_ARM) + len("      6)\n")
        end = text.index("\n        ;;\n", start)
        names = ("allowed_users anthropic_api_key chat_sub_name chat_topic_name cluster_name custom_roles "
                 "enable_gvisor enable_webui gemini_api_key github_app_id github_org github_repo "
                 "google_chat_home_channel image_tag kms_key kms_keyring litellm_env_secret_name model_default_name "
                 "model_provider openai_api_key openai_compatible_api_base openai_compatible_api_key openai_compatible_ca_secret_name "
                 "openai_compatible_egress_cidrs openai_compatible_target_port permission_set project_id project_number region "
                 "repo_dir vertex_location vertex_project_id").split()
        stubs = (
            "resolve_effective_image_tag() { :; }\nvalidate_immutable_ref() { :; }\nverify_local_source_ref() { :; }\n"
            "tf_compose_dir() { printf '%s' \"$TF_DIR\"; }\n"
            f"{generator}"
            "check_service_account_ownership() { :; }\ngke_dns_endpoint_flag() { :; }\ngcloud() { :; }\n"
            "refuse_apply_over_undeclared_scope() { :; }\nrefuse_apply_dropping_live_gitops() { :; }\n"
            "check_scope_container_access() { :; }\nenable_scope_selector_apis() { :; }\n"
            'apply_crd_upgrades() { echo "APPLIED crds"; }\nrun_lifecycle_apply() { echo "APPLIED terraform"; }\n'
            # The arm's one prompt reads /dev/tty, which this runner does not
            # detach from.
            'prompt_read() { echo "PROMPTED $1"; }\n'
        )
        content = "PROJECT_ID=p\nREGION=r\nSLACK_ENABLED=true\nGOOGLE_CHAT_ENABLED=false\n"
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, content)
            tf_dir = pathlib.Path(tmp) / "tf"
            tf_dir.mkdir()
            made = pathlib.Path(tmp) / "mktemp.log"
            made.touch()
            script = (
                f"{stubs}"
                + "".join(f"{n}=v-{n}\n" for n in names)
                + 'permission_set=read-only slack_enabled=true google_chat_enabled=false\n'
                # An App ID is the App's number; the menu refuses anything else.
                + 'github_app_id=12345\n'
                f'TF_DIR="{tf_dir}" SLACK_BOT_TOKEN=""\n'
                f'mktemp() {{ local p; p="$(command mktemp "$@")" || return; echo "$p" >>"{made}"; printf "%s\\n" "$p"; }}\n'
                f"_menu_apply() {{\n{text[start:end]}\n}}\n"
                f"{call}"
            )
            proc = self._run(script, install_env=path)
            result = {
                "content": content,
                "after": path.read_text(),
                "mode": stat.S_IMODE(path.stat().st_mode),
                "tfvars_left": (tf_dir / "terraform.tfvars").exists(),
                "leftovers": [m for m in made.read_text().split() if pathlib.Path(m).exists()],
                "made": made.read_text().split(),
            }
        return proc, result

    def test_the_menu_puts_install_env_back_when_the_check_after_its_generator_refuses(self):
        proc, r = self._menu_apply(self._MENU_GENERATOR_RECOVERS_A_LIST)
        out = proc.stdout + proc.stderr
        self.assertIn("rc=1", proc.stdout, out)
        self.assertIn("SLACK_BOT_TOKEN holds 2 tokens", out)
        self.assertNotIn("APPLIED", out)
        self.assertNotIn("secretpart", out)
        self.assertEqual(r["after"], r["content"], "install.env was left with the refused Save & Apply's keys")
        self.assertEqual(r["mode"], 0o600)
        self.assertFalse(r["tfvars_left"])
        self.assertEqual(r["leftovers"], [], "the copy of install.env was left behind")
        self.assertIn("put back as it was before this Save & Apply", out)

    def test_the_menu_leaves_no_copy_of_install_env_when_its_generator_fails(self):
        # The generator's own failures (no memory answer, say) exit through
        # on_error, past both of the arm's clean-up paths. Called bare, as
        # the menu calls it: under `||` the ERR trap would not fire.
        proc, r = self._menu_apply("write_tfvars_from_state() { return 1; }\n",
                                   call='_menu_apply; echo "rc=$?"\n')
        out = proc.stdout + proc.stderr
        self.assertNotIn("APPLIED", out)
        self.assertNotIn("rc=0", proc.stdout, out)
        self.assertEqual(len(r["made"]), 1, out)
        self.assertEqual(r["leftovers"], [], "the copy of install.env, with its credentials, was left behind")

    def test_the_menu_leaves_no_copy_of_install_env_when_writing_it_fails(self):
        # A full $TMPDIR: mktemp succeeds and the write fails. The trap is
        # armed before the write, so the empty copy goes too.
        failing_cat = ('cat() { if [ "$#" -eq 1 ] && [ "$1" = "$INSTALL_ENV_FILE" ]; then return 1; fi; '
                       'command cat "$@"; }\n')
        proc, r = self._menu_apply(failing_cat + "write_tfvars_from_state() { echo generated > \"$1\"; }\n",
                                   call='_menu_apply; echo "rc=$?"\n')
        out = proc.stdout + proc.stderr
        self.assertNotIn("APPLIED", out)
        self.assertEqual(len(r["made"]), 1, out)
        self.assertEqual(r["leftovers"], [], "the copy of install.env was left behind")

    def test_the_menu_leaves_no_copy_of_install_env_after_a_clean_apply(self):
        proc, r = self._menu_apply("write_tfvars_from_state() { echo generated > \"$1\"; }\n")
        out = proc.stdout + proc.stderr
        self.assertIn("APPLIED terraform", out)
        self.assertEqual(r["leftovers"], [], out)


    _MENU_CLEAN_GENERATOR = "write_tfvars_from_state() { echo generated > \"$1\"; }\n"
    # Records what the arm hands the checklist helper, and prints what the
    # helper would: something only when a chat platform is on.
    _MENU_CHECKLIST_SPY = (
        'print_chat_setup_checklists() { echo "CHECKLIST args=[$*] number=[${PROJECT_NUMBER:-}]"; '
        'CHAT_SETUP_CHECKLIST_PRINTED=false; '
        'if is_truthy "${GOOGLE_CHAT_ENABLED:-}" || is_truthy "${SLACK_ENABLED:-}"; then CHAT_SETUP_CHECKLIST_PRINTED=true; fi; }\n'
        'gcloud() { if [ "$1 $2" = "projects describe" ]; then echo 123456789012; fi; }\n'
    )

    def _menu_checklist(self, setup):
        """The arm called bare, as the menu's case statement calls it."""
        proc, _ = self._menu_apply(self._MENU_CLEAN_GENERATOR,
                                   call=f'{self._MENU_CHECKLIST_SPY}{setup}\n_menu_apply; echo "rc=$?"\n')
        return proc.stdout + proc.stderr

    def test_the_menu_prints_the_chat_checklist_after_its_apply(self):
        # Google Chat on the A2A gateway, which holds the harness's Slack beside it.
        out = self._menu_checklist("google_chat_enabled=true")
        self.assertIn("rc=0", out)
        applied = out.index("APPLIED terraform")
        checklist = out.index("CHECKLIST args=[] number=[123456789012]")
        self.assertLess(applied, checklist)
        self.assertLess(checklist, out.index("kubectl rollout status deployment/platform-agent-a2a-gateway "))
        self.assertNotIn("kubectl rollout status deployment/platform-agent-gateway ", out)
        self.assertLess(checklist, out.index("PROMPTED Press Enter to return to the control panel"))

    def test_the_menu_names_the_deployment_that_answers_each_platform(self):
        for setup, waits, skips in (
            # The A2A gateway answers Google Chat and Slack, alone or together.
            ("google_chat_enabled=true slack_enabled=false",
             ("deployment/platform-agent-a2a-gateway ",), ("deployment/platform-agent-gateway ",)),
            ("google_chat_enabled=true slack_enabled=true",
             ("deployment/platform-agent-a2a-gateway ",), ("deployment/platform-agent-gateway ",)),
            ("google_chat_enabled=false slack_enabled=true",
             ("deployment/platform-agent-a2a-gateway ",), ("deployment/platform-agent-gateway ",)),
        ):
            with self.subTest(setup=setup):
                out = self._menu_checklist(setup)
                self.assertIn("rc=0", out)
                for deployment in waits:
                    self.assertIn(f"kubectl rollout status {deployment}", out)
                for deployment in skips:
                    self.assertNotIn(f"kubectl rollout status {deployment}", out)

    def test_the_menu_reads_the_project_number_instead_of_inheriting_it(self):
        out = self._menu_checklist('google_chat_enabled=true\nexport PROJECT_NUMBER=999\n'
                                   'gcloud() { return 1; }')
        self.assertIn("rc=0", out)
        self.assertIn("CHECKLIST args=[] number=[]", out)

    def test_the_menu_reads_the_chat_project_number_when_chat_project_id_is_set(self):
        out = self._menu_checklist(
            'google_chat_enabled=true\nexport CHAT_PROJECT_ID=workspace-chat-proj\n'
            'gcloud() { if [ "$1 $2 $3" = "projects describe workspace-chat-proj" ]; then echo 777888999; else echo 111222333; fi; }'
        )
        self.assertIn("rc=0", out)
        self.assertIn("CHECKLIST args=[] number=[777888999]", out)

    def test_the_menu_reads_google_chat_on_the_way_the_generator_does(self):
        out = self._menu_checklist("google_chat_enabled=yes slack_enabled=false")
        self.assertIn("number=[123456789012]", out)
        self.assertIn("PROMPTED", out)

    def test_the_menu_with_no_chat_platform_neither_waits_nor_reads_the_project(self):
        out = self._menu_checklist('google_chat_enabled=false slack_enabled=false project_number=""')
        self.assertIn("rc=0", out)
        self.assertIn("CHECKLIST args=[] number=[]", out)
        self.assertNotIn("PROMPTED", out)
        self.assertNotIn("rollout status", out)

    def test_the_menu_survives_end_of_input_at_its_prompt(self):
        # Ctrl-D: read fails, and a bare call under the ERR trap would turn a
        # finished apply into a failed run.
        out = self._menu_checklist('google_chat_enabled=true\nprompt_read() { return 1; }')
        self.assertIn("rc=0", out)

    def test_the_menu_prints_no_checklist_when_its_apply_is_refused(self):
        proc, _ = self._menu_apply(self._MENU_GENERATOR_RECOVERS_A_LIST,
                                   call=f'{self._MENU_CHECKLIST_SPY}'
                                        'rc=0; _menu_apply || rc=$?; echo "rc=$rc"\n')
        out = proc.stdout + proc.stderr
        self.assertIn("rc=1", out)
        self.assertNotIn("CHECKLIST", out)
        self.assertNotIn("PROMPTED", out)


class FrontDoorsAgreeOnTheRepositoryTest(unittest.TestCase):
    """Each front door clones the install sources before it has a checkout to
    read the URL from, so each carries the URL; this pins the three equal."""

    def test_every_front_door_names_the_same_clone_url(self):
        urls = {}
        for script in ("install.sh", "upgrade.sh", "uninstall.sh"):
            match = re.search(r'^KUBE_AGENTS_REPO_URL="([^"]+)"$',
                              (_REPO_ROOT / script).read_text(), re.MULTILINE)
            self.assertIsNotNone(match, f"{script} declares no KUBE_AGENTS_REPO_URL")
            urls[script] = match.group(1)
        self.assertEqual(len(set(urls.values())), 1, urls)

    def test_no_front_door_spells_the_url_inline(self):
        for script in ("install.sh", "upgrade.sh", "uninstall.sh"):
            with self.subTest(script=script):
                text = (_REPO_ROOT / script).read_text()
                inline = [line for line in text.splitlines()
                          if "github.com/gke-labs/kube-agents.git" in line
                          and not line.startswith("KUBE_AGENTS_REPO_URL=")]
                self.assertEqual(inline, [], "clone through $KUBE_AGENTS_REPO_URL")


class InstallEnvPermissionsTest(unittest.TestCase):
    """A copied install.env is a credential file at the operator's umask.

    install.env.example is tracked 100644 and the documented way to create the
    real file is to copy it, so a stock umask 022 yields 0644 -- and that file
    is where GEMINI_API_KEY, SLACK_BOT_TOKEN and API_SERVER_KEY end up. Nothing
    else reaches it: bootstrap_install_env_file returns the moment the
    destination exists, so its chmod 600 never runs, and save_env_var's is
    reachable only from the Day-2 menu. INSTALL.md meanwhile states flatly that
    the file is 0600, and the predecessor vars.sh always was.
    """

    def _load(self, mode):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=a-project\n")
            env_file.chmod(mode)
            proc = subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'echo "P=$PROJECT_ID"'],
                capture_output=True, text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file)}
                ),
                cwd=str(_REPO_ROOT),
            )
            return proc, stat.S_IMODE(env_file.stat().st_mode)

    def test_a_world_readable_configuration_is_tightened_on_load(self):
        proc, mode = self._load(0o644)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(0o600, mode, "install.sh must chmod 600 a 0644 install.env")
        self.assertIn("P=a-project", proc.stdout, "and still load it")
        self.assertIn("Tightened permissions", proc.stdout + proc.stderr)

    def test_a_group_readable_configuration_is_tightened_too(self):
        _, mode = self._load(0o640)
        self.assertEqual(0o600, mode)

    def test_an_already_private_file_is_left_alone_and_unannounced(self):
        proc, mode = self._load(0o600)
        self.assertEqual(0o600, mode)
        self.assertNotIn("Tightened permissions", proc.stdout + proc.stderr)

    def test_the_copy_recipe_tells_the_operator_to_chmod_it(self):
        """The tightening only helps from the next run onwards, so the recipe
        that creates the file has to say so itself."""
        example = (_REPO_ROOT / "install.env.example").read_text()
        self.assertIn("cp install.env.example install.env", example)
        self.assertIn("chmod 600 install.env", example)
        self.assertIn("chmod 600", (_REPO_ROOT / "INSTALL.md").read_text())


class ChatInterviewInheritsAndStillAsksTest(unittest.TestCase):
    """Inheriting the chat setting must pre-select the menu, not skip it.

    PARAM_ENABLE_GOOGLE_CHAT is now seeded from GOOGLE_CHAT_ENABLED, but the
    gate around the menu was still the one that decides whether to run the
    interview at all -- so it stopped distinguishing "asked for on this run"
    from "inherited from the file". An interactive re-run against a configured
    install never saw the four options, leaving no way to turn Chat off or to
    add Slack. Every other setting reworked here seeds its choice variable and
    still calls prompt_menu, whose default_choice exists for exactly this.
    """

    _SOURCE = _INSTALL_SH.read_text()

    def _chat_block(self):
        block = self._SOURCE.split("6. Chat & Messaging Platform Integration")[1]
        return block.split("local google_chat_enabled")[0]

    def test_the_menu_is_not_inside_the_inheritance_branch(self):
        """prompt_menu for the chat options must be reached unconditionally;
        the seeds above it only pre-select an answer.

        Checked structurally rather than by searching the text before the call.
        Slicing at `chat_block.index("prompt_menu")` cannot work: the slice
        stops at the first occurrence, so by construction it never contains the
        string the pattern needs, and the first occurrence here is the comment
        naming prompt_menu rather than the call. The property that actually
        distinguishes fixed from broken is nesting depth -- the defect had the
        call at four spaces inside an `else` arm, the fix has it at two, in the
        function body.
        """
        code = [
            line for line in self._chat_block().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        calls = [line for line in code if re.match(r"^\s*prompt_menu\b", line)]
        self.assertEqual(
            1, len(calls),
            "expected exactly one chat prompt_menu call in the block; "
            f"found {len(calls)}",
        )
        indent = len(calls[0]) - len(calls[0].lstrip())
        self.assertEqual(
            2, indent,
            "the chat menu must sit at function-body level, not nested in an "
            "if/else arm; seed chat_choice and let prompt_menu default to it",
        )
        previous = code[code.index(calls[0]) - 1].strip()
        self.assertNotEqual(
            "else", previous,
            "the chat menu must not be the else-arm of the inheritance check",
        )

    def test_all_four_options_are_still_offered(self):
        for option in ("Google Chat (Pub/Sub", "Slack (Socket Mode",
                       "Both Google Chat and Slack", "None (CLI & REST"):
            with self.subTest(option=option):
                self.assertIn(option, self._SOURCE)

    def test_a_configured_install_pre_selects_its_current_integration(self):
        """The seeds, which are what makes enter a no-op rather than a
        change."""
        chat_block = self._chat_block()
        self.assertIn('chat_choice="3"', chat_block)
        self.assertIn('chat_choice="1"', chat_block)
        self.assertIn('chat_choice="2"', chat_block)
        # And "None" is still what a non-interactive run with nothing
        # configured gets, rather than option 1.
        self.assertIn('chat_choice="${chat_choice:-4}"', chat_block)

    def test_choosing_both_prints_no_precedence_note(self):
        """Under spec.mode next the A2A gateway takes Google Chat and Slack
        together, so the menu's "Both" arm has no precedence to explain."""
        arms = self._SOURCE.split('case "$chat_choice" in', 1)
        self.assertEqual(2, len(arms), "the chat_choice case statement moved")
        both_arm = arms[1].split("    3)\n", 1)[1].split(";;", 1)[0]
        self.assertIn('slack_enabled="true"', both_arm)
        self.assertIn('google_chat_enabled="true"', both_arm)
        self.assertNotIn("holds the A2A gateway", both_arm)
        self.assertNotIn("Slack alone", both_arm)
        self.assertNotIn("print_info", both_arm)


class SlackPromptsKeepTheirCurrentValuesTest(unittest.TestCase):
    """Pressing enter through the Slack interview must not clear the install.

    prompt_read keeps a non-empty current value on the non-interactive path,
    but the interactive branch applies the default argument, and
    `[ -z "$input_val" ] && [ -n "$default_val" ]` is false when that default
    is empty -- so it falls through and assigns the empty string. Passing a
    bare "" therefore cleared SLACK_BOT_TOKEN, SLACK_APP_TOKEN,
    SLACK_HOME_CHANNEL and SLACK_HOME_CHANNEL_NAME, and replaced the Slack
    allowlist with the Google Chat one. The tokens are usually rescued by the
    Secret-recovery loop; the allowlist is not, and an empty slack_allowed_users
    means every workspace member may talk to the agent.

    This is the defect the change already fixed one screen lower, for the
    GitOps prompts, and left in place here.
    """

    _SOURCE = _INSTALL_SH.read_text()

    @staticmethod
    def _logical_lines(source):
        """Join backslash continuations, so a wrapped call is one line.

        Without this the scan below is vacuous for any prompt whose call is
        wrapped: the matched physical line ends in `\\` rather than in the
        argument, so a pattern anchored at end-of-line can never fire. Two of
        the four prompts named here are wrapped.
        """
        joined, buffer = [], ""
        for line in source.splitlines():
            buffer += line.rstrip("\\") if line.rstrip().endswith("\\") else line
            if not line.rstrip().endswith("\\"):
                joined.append(buffer)
                buffer = ""
        if buffer:
            joined.append(buffer)
        return joined

    def test_no_slack_prompt_passes_a_bare_empty_default(self):
        lines = self._logical_lines(self._SOURCE)
        for prompt in ("Slack Bot Token", "Slack App Token",
                       "Slack Home Channel ID", "Slack Home Channel Name"):
            with self.subTest(prompt=prompt):
                matched = [
                    line for line in lines
                    if prompt in line and "prompt_read" in line
                ]
                self.assertTrue(
                    matched,
                    f"no prompt_read call found for {prompt}; this scan would "
                    "otherwise pass by matching nothing",
                )
                for line in matched:
                    self.assertNotRegex(
                        line,
                        re.compile(r'"\s*"\s*(true|false)?\s*$'),
                        f"{prompt} passes an empty default, which clears it "
                        "when the operator presses enter",
                    )

    def test_each_slack_prompt_defaults_to_its_own_current_value(self):
        for var in ("slack_bot_token", "slack_app_token", "slack_allowed_users",
                    "slack_home_channel", "slack_home_channel_name"):
            with self.subTest(var=var):
                self.assertRegex(
                    self._SOURCE,
                    re.compile(rf'{var} "\${var}"'),
                    f"{var} must be prompted with itself as the default",
                )

    def test_the_slack_allowlist_is_not_seeded_from_the_chat_allowlist(self):
        """They are different lists for different platforms; arm 3 configures
        both at once and used the Chat one for Slack."""
        self.assertNotIn('slack_allowed_users "$allowed_users"', self._SOURCE)

    def test_the_tokens_are_not_echoed_back_as_a_visible_default(self):
        """prompt_read renders the default into the prompt text, so a secret
        passed as one would be printed. The label argument is what avoids it."""
        for var in ("slack_bot_token", "slack_app_token"):
            with self.subTest(var=var):
                self.assertRegex(
                    self._SOURCE,
                    re.compile(rf'{var} "\${var}" true "\$\w+_hint"'),
                    f"{var} must pass a label so the value is not displayed",
                )

    def test_both_arms_share_one_definition(self):
        """One helper, called by both arms that ask, so the two cannot drift."""
        self.assertEqual(
            1, self._SOURCE.count("_prompt_slack_settings() {"),
            "the Slack prompts must be defined exactly once",
        )
        self.assertEqual(
            2, len(re.findall(r'^\s*_prompt_slack_settings\s*$',
                              self._SOURCE, re.MULTILINE)),
            "both the Slack-only and the Both arms must call it",
        )

    def test_each_google_chat_prompt_defaults_to_its_own_current_value(self):
        for var in ("allowed_users", "chat_project_id", "chat_topic_name", "chat_sub_name", "google_chat_home_channel"):
            with self.subTest(var=var):
                self.assertRegex(
                    self._SOURCE,
                    re.compile(rf'{var} "\${var}"'),
                    f"{var} must be prompted with itself as the default",
                )

    def test_both_chat_arms_share_google_chat_definition(self):
        self.assertEqual(
            1, self._SOURCE.count("_prompt_google_chat_settings() {"),
            "the Google Chat prompts must be defined exactly once",
        )
        self.assertEqual(
            2, len(re.findall(r'^\s*_prompt_google_chat_settings\s*$',
                              self._SOURCE, re.MULTILINE)),
            "both the Google-Chat-only and the Both arms must call it",
        )


class ChatBooleansAreReadThroughIsTruthyTest(unittest.TestCase):
    """`install.env` is hand-authored, so its booleans arrive in any spelling.

    Every boolean the generator writes goes through `hcl_bool` -> `is_truthy`,
    which accepts `True`, `yes`, `y`, `1`, `on`. These two never reached it on
    install.sh's path: the chat gate string-compared against the lowercase
    literal. `GOOGLE_CHAT_ENABLED=True` therefore dropped `chat_choice` to 4 and
    planned the Pub/Sub topic away on the next `-y` run, while `upgrade.sh` read
    the same file as enabled — two front doors disagreeing about one file. The
    `^(true|false)$` validators run in `parse_args`, on what a caller typed on
    the command line, so a spelling seeded from `install.env` never reaches one.
    """

    def _chat_choice(self, contents):
        """The chat option install.sh resolves for a given install.env."""
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(contents)
            env_file.chmod(0o600)
            return subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 'source scripts/installer/installer_common.sh\n'
                 'resolve_shared_defaults\n'
                 'c=""\n'
                 'if is_truthy "$PARAM_ENABLE_GOOGLE_CHAT" && is_truthy "${SLACK_ENABLED:-false}"; then c=3\n'
                 'elif is_truthy "$PARAM_ENABLE_GOOGLE_CHAT"; then c=1\n'
                 'elif is_truthy "${SLACK_ENABLED:-false}"; then c=2\n'
                 'fi\n'
                 'echo "C=${c:-4}"'],
                capture_output=True, text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file)}
                ),
                cwd=str(_REPO_ROOT),
            )

    def test_the_gate_does_not_string_compare_against_the_lowercase_literal(self):
        """The source-level guard. A reintroduced `= "true"` here is the bug,
        and it is invisible to the behavioural cases below on a `true` file."""
        block = self._SOURCE_BLOCK()
        self.assertNotIn('"$PARAM_ENABLE_GOOGLE_CHAT" = "true"', block)
        self.assertNotIn('"${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}" = "true"', block)
        self.assertIn('is_truthy "$PARAM_ENABLE_GOOGLE_CHAT"', block)
        self.assertIn('is_truthy "${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}"', block)

    def _SOURCE_BLOCK(self):
        source = _INSTALL_SH.read_text()
        block = source.split("6. Chat & Messaging Platform Integration")[1]
        return block.split("local google_chat_enabled")[0]

    def test_every_truthy_spelling_enables_chat(self):
        for spelling in ("true", "True", "TRUE", "yes", "y", "1", "on", "On"):
            with self.subTest(spelling=spelling):
                proc = self._chat_choice(f"GOOGLE_CHAT_ENABLED={spelling}\n")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(
                    "C=1", proc.stdout,
                    f"GOOGLE_CHAT_ENABLED={spelling} must enable Google Chat; "
                    "resolving to None plans the Pub/Sub topic away",
                )

    def test_falsy_spellings_still_mean_off(self):
        for spelling in ("false", "False", "no", "0", "off", ""):
            with self.subTest(spelling=spelling):
                proc = self._chat_choice(f"GOOGLE_CHAT_ENABLED={spelling}\n")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("C=4", proc.stdout)

    def test_slack_reads_the_same_way(self):
        for spelling in ("True", "yes", "1"):
            with self.subTest(spelling=spelling):
                proc = self._chat_choice(f"SLACK_ENABLED={spelling}\n")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("C=2", proc.stdout)


class UnrecordedInterviewAnswersAreReportedTest(unittest.TestCase):
    """An interactive answer that `install.env` does not record must be named.

    `install.env` is an input the installer never rewrites, but the interview
    still runs on every interactive invocation and its answers reach
    `terraform.tfvars` and the cluster. So answering "None" at the chat menu
    destroys the Pub/Sub topic on this apply and the next run puts it back,
    because the file still says the integration is on. The only signal was
    "Kept your install configuration", which reads as reassurance. This
    warns instead, naming each key and the line to paste.
    """

    def _warn(self, recorded, env_overrides, non_interactive=False):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(recorded)
            env_file.chmod(0o600)
            assignments = "\n".join(
                f'export {k}={v!r}' .replace("'", '"')
                for k, v in env_overrides.items()
            )
            ni = "true" if non_interactive else "false"
            return subprocess.run(
                ["bash", "-c",
                 f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                 f'PARAM_NON_INTERACTIVE={ni}\n'
                 'PARAM_DRY_RUN=false\n'
                 'has_controlling_tty() { return 0; }\n'
                 f'{assignments}\n'
                 f'warn_unrecorded_interview_answers "{env_file}"'],
                capture_output=True, text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file)}
                ),
                cwd=str(_REPO_ROOT),
            )

    def test_a_changed_chat_answer_is_named(self):
        proc = self._warn(
            "GOOGLE_CHAT_ENABLED=true\n", {"GOOGLE_CHAT_ENABLED": "false"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("GOOGLE_CHAT_ENABLED=false", combined)

    def test_an_unchanged_answer_says_nothing(self):
        proc = self._warn(
            "GOOGLE_CHAT_ENABLED=true\n", {"GOOGLE_CHAT_ENABLED": "true"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_non_interactive_run_says_nothing(self):
        """A non-interactive run answered no prompt, so this warning stays quiet.

        The old premise, that such a run's answers "came from flags and this
        very file", was the bug in #2541: a flag that disagrees with the file
        is exactly the drift the next upgrade.sh reverts. The chat keys are no
        longer this function's to report: a chat flag that disagrees with the
        file is refused before the run gets here, and one whose key the file
        lacks is recorded (ChatFlagsAgreeWithInstallEnvTest). What is left
        silent is a non-chat key with a flag, MODEL_MAX_TOKENS here, which
        still applies for one run unwarned on a non-interactive run: the
        known gap the refusal has not been extended to.
        """
        proc = self._warn(
            "MODEL_MAX_TOKENS=4096\n", {"MODEL_MAX_TOKENS": "8192"},
            non_interactive=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_key_the_file_does_not_carry_is_not_reported(self):
        """Absent is not drift — the file inherits the default, and warning
        about every unset key would bury the ones that matter."""
        proc = self._warn("PROJECT_ID=a-project\n", {"MEMORY": "hindsight"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_quoted_empty_value_is_not_drift(self):
        """`write_env_var` serialises with `%q`, which spells the empty string
        as the two-character literal `''`.

        `bootstrap_install_env_file` writes seven keys unconditionally, and on a
        stock install — no Slack, no GitOps app — all seven are empty. Comparing
        the recorded `''` against an empty environment value found drift in
        every one of them, on every interactive run, and the line the banner
        printed for each (`KEY=`) changed nothing, so the next run said it
        again. That buries the genuinely changed MEMORY this warning exists for.
        """
        recorded = "".join(
            f"{key}=''\n"
            for key in (
                "ALLOWED_USERS", "GOOGLE_CHAT_HOME_CHANNEL", "SLACK_ALLOWED_USERS",
                "SLACK_HOME_CHANNEL", "SLACK_HOME_CHANNEL_NAME", "GITOPS_ORG",
                "GITHUB_APP_ID",
            )
        )
        proc = self._warn(recorded, {})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_percent_q_escaped_value_is_not_drift(self):
        """`%q` writes `#gke-alerts` as `\\#gke-alerts` and `a b` as `a\\ b`.

        Stripping only a surrounding pair of double quotes returned the escaped
        spelling, which never equals the value the interview holds.
        """
        proc = self._warn(
            "SLACK_HOME_CHANNEL=\\#gke-alerts\n"
            "SLACK_HOME_CHANNEL_NAME=alerts\\ channel\n",
            {
                "SLACK_HOME_CHANNEL": "#gke-alerts",
                "SLACK_HOME_CHANNEL_NAME": "alerts channel",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_hand_authored_quoted_value_is_not_drift(self):
        """The other half: an operator writes `"#gke-alerts"`, not `\\#gke-alerts`.

        Both spellings mean one value, which is why this unquotes rather than
        re-quoting the current value and comparing the quoted forms.
        """
        proc = self._warn(
            'SLACK_HOME_CHANNEL="#gke-alerts"\n'
            "SLACK_ALLOWED_USERS='someone@example.com'\n",
            {
                "SLACK_HOME_CHANNEL": "#gke-alerts",
                "SLACK_ALLOWED_USERS": "someone@example.com",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_quoted_value_that_really_changed_is_still_named(self):
        """Unquoting must not have made the warning unable to fire."""
        proc = self._warn(
            "SLACK_HOME_CHANNEL=\\#gke-alerts\n",
            {"SLACK_HOME_CHANNEL": "#gke-incidents"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("SLACK_HOME_CHANNEL=#gke-incidents", combined)

    def test_an_export_prefixed_key_is_still_compared(self):
        """`export K=V` is a spelling install.env.example calls harmless.

        Both greps here matched a bare `K=` only, so an `export`-prefixed key
        was skipped outright — and skipping is silent and in the direction of
        no warning. Every other reader of the file accepts the prefix:
        `save_env_var`, `scripts/live_test_lease.py` and
        `admin_console/project_config.py`.
        """
        proc = self._warn(
            "export GOOGLE_CHAT_ENABLED=true\n", {"GOOGLE_CHAT_ENABLED": "false"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("GOOGLE_CHAT_ENABLED=false", combined)

    def test_an_unchanged_export_prefixed_key_says_nothing(self):
        """Reading the prefix must not have turned every such key into drift."""
        proc = self._warn(
            "export GOOGLE_CHAT_ENABLED=true\n", {"GOOGLE_CHAT_ENABLED": "true"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_changed_memory_answer_is_named(self):
        """The case the whole warning matters most for, and the one an entry
        that reads `$MEMORY` cannot see.

        `install.sh` never re-exports `MEMORY` after the memory interview: the
        answer lands in `PARAM_MEMORY` and in `MEMORY_PROVIDER`, while `MEMORY`
        still holds whatever `install.env` set at startup. So comparing against
        `$MEMORY` always finds them equal. An operator with `MEMORY=file` who
        picks the searchable store gets Hindsight provisioned, no warning, and
        an unchanged file — and the next run derives `multiuser_memory` from it
        and tears the Hindsight API and its Postgres back down.
        """
        proc = self._warn(
            "MEMORY=file\n", {"PARAM_MEMORY": "hindsight"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("MEMORY=hindsight", combined)

    def test_an_unchanged_memory_answer_says_nothing(self):
        proc = self._warn("MEMORY=file\n", {"PARAM_MEMORY": "file"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_changed_max_tokens_answer_is_named(self):
        """A --model-max-tokens flag on a run against a file that records a
        different value: the file still says the old budget, and the next
        upgrade.sh would render it."""
        proc = self._warn("MODEL_MAX_TOKENS=4096\n", {"MODEL_MAX_TOKENS": "8192"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("MODEL_MAX_TOKENS=8192", combined)

    def test_an_unchanged_max_tokens_answer_says_nothing(self):
        proc = self._warn("MODEL_MAX_TOKENS=4096\n", {"MODEL_MAX_TOKENS": "4096"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("does not record", proc.stdout + proc.stderr)

    def test_a_switch_to_openai_compatible_names_its_keys_the_file_lacks(self):
        """A file written for gemini never records the OPENAI_COMPATIBLE_* keys.

        Skipping them as "not carried" told the operator to update only
        MODEL_PROVIDER and MODEL_DEFAULT_NAME, and the next upgrade.sh then
        stopped asking for the base URL the warning never mentioned.
        """
        proc = self._warn(
            "MODEL_PROVIDER=gemini\nMODEL_DEFAULT_NAME=gemini-2.5-pro\n",
            {
                "MODEL_PROVIDER": "openai_compatible",
                "MODEL_DEFAULT_NAME": "served-model",
                "OPENAI_COMPATIBLE_API_BASE": "http://vllm.models.svc:8000/v1",
                "OPENAI_COMPATIBLE_TARGET_PORT": "8000",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("does not record", combined)
        self.assertIn("MODEL_PROVIDER=openai_compatible", combined)
        self.assertIn("OPENAI_COMPATIBLE_API_BASE=http://vllm.models.svc:8000/v1", combined)
        self.assertIn("OPENAI_COMPATIBLE_TARGET_PORT=8000", combined)
        self.assertIn("OPENAI_COMPATIBLE_EGRESS_CIDRS=", combined)
        self.assertIn("OPENAI_COMPATIBLE_CA_SECRET_NAME=", combined)

    def test_another_provider_switch_does_not_name_openai_compatible_keys(self):
        proc = self._warn("MODEL_PROVIDER=gemini\n", {"MODEL_PROVIDER": "openai"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("MODEL_PROVIDER=openai", combined)
        self.assertNotIn("OPENAI_COMPATIBLE_", combined)

    def test_settings_with_no_interview_question_are_not_listed(self):
        """ENABLE_GKE_BACKUP_PLAN and GVISOR_POOL_NAME are deliberately kept out
        of the export block because nothing asks about them, so an entry for
        them here could only ever compare a value against itself."""
        source = _INSTALL_SH.read_text()
        body = source.split("warn_unrecorded_interview_answers() {")[1]
        # The key list itself, not the comment above it that names these two as
        # the examples of what to leave out. The list is an array so that the
        # cache priming and the loop read one copy of it, so this reads the
        # array literal rather than the `for` line.
        keys = body.split("local interview_keys=(")[1].split(")")[0]
        self.assertIn("MEMORY", keys, "sanity: the list was located")
        self.assertNotIn("ENABLE_GKE_BACKUP_PLAN", keys)
        self.assertNotIn("GVISOR_POOL_NAME", keys)

    def test_a_secret_is_named_without_its_value(self):
        proc = self._warn(
            "SLACK_BOT_TOKEN=xoxb-old\n", {"SLACK_BOT_TOKEN": "xoxb-brand-new"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("SLACK_BOT_TOKEN", combined)
        self.assertNotIn("xoxb-brand-new", combined)

    def test_it_is_reached_when_the_file_already_exists(self):
        """bootstrap_install_env_file returns early on an existing file; the
        warning has to sit before that return or it never runs at all."""
        source = _INSTALL_SH.read_text()
        early_return = source.split("bootstrap_install_env_file() {")[1]
        early_return = early_return.split("if [ \"$PARAM_DRY_RUN\"")[0]
        self.assertIn("warn_unrecorded_interview_answers", early_return)


class ChatFlagsAgreeWithInstallEnvTest(unittest.TestCase):
    """The chat flags against an install.env that already exists.

    upgrade.sh renders the chat integrations from install.env alone and takes
    none of these flags, so a flag that beat the file for one run was undone
    by the next full upgrade: `--enable-slack` turned the relay on and the
    next `upgrade.sh --upgrade-mode=full` turned it off again, with nothing
    said (#2541). Now a flag that disagrees with the key the file assigns is
    refused before anything is applied; one whose key the file does not assign
    is appended with the value the run applies, once the run commits; one that
    agrees changes nothing. Tokens are held to a key the file carries but are
    never written: their home is the live Secret.
    """

    @staticmethod
    def _env(overrides):
        # A developer's own exports must not answer for the file.
        return get_isolated_test_env(overrides=overrides, absent=(
            "SLACK_ENABLED", "GOOGLE_CHAT_ENABLED", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
            "SLACK_ALLOWED_USERS", "SLACK_HOME_CHANNEL", "SLACK_HOME_CHANNEL_NAME", "SLACK_HOME_CHANNEL_POLICY",
            "ALLOWED_USERS", "GOOGLE_CHAT_HOME_CHANNEL", "GOOGLE_CHAT_HOME_CHANNEL_POLICY", "GOOGLE_CHAT_MODE",
            "CHAT_TOPIC_NAME", "CHAT_SUB_NAME", "PERSIST_SECRETS_ON_DISK",
        ))

    def _run(self, body, install_env, extra_env=None):
        env = {"KUBE_AGENTS_INSTALL_ENV": str(install_env)}
        env.update(extra_env or {})
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            "source scripts/installer/installer_common.sh\n"
            f"{body}\n"
        )
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True,
            env=self._env(env), cwd=str(_REPO_ROOT), stdin=subprocess.DEVNULL,
        )

    def _file(self, tmp, content, name="install.env"):
        path = pathlib.Path(tmp) / name
        path.write_text(content)
        path.chmod(0o600)
        return path

    _CHECK = 'rc=0; check_flags_against_install_env || rc=$?; echo "rc=$rc QUEUED=[$INSTALL_ENV_KEYS_TO_RECORD]"'

    # What a toggle recorded true brings with it when the file lacks the
    # integration's settings and nothing in the test exported them.
    _EMPTY_COMPANIONS = {
        "SLACK_ENABLED": "SLACK_ALLOWED_USERS=''\nSLACK_HOME_CHANNEL=''\nSLACK_HOME_CHANNEL_NAME=''\nSLACK_HOME_CHANNEL_POLICY=''\n",
        "GOOGLE_CHAT_ENABLED": "ALLOWED_USERS=''\nCHAT_PROJECT_ID=''\nCHAT_MANAGE_PROJECT=''\nCHAT_TOPIC_NAME=''\nGOOGLE_CHAT_HOME_CHANNEL=''\nGOOGLE_CHAT_HOME_CHANNEL_POLICY=''\nGOOGLE_CHAT_MODE=''\n",
    }

    def _check(self, tmp, content, flags, extra_env=None):
        path = self._file(tmp, content)
        proc = self._run(f"parse_args {flags}; {self._CHECK}", path, extra_env)
        return path, proc, proc.stdout + proc.stderr

    # ── refusal ─────────────────────────────────────────────────────────────

    def test_a_toggle_that_disagrees_with_the_file_is_refused_and_the_file_is_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content, flags, flag_shown, says in (
                # The issue's case: the file install.sh itself wrote says false.
                ("PROJECT_ID=p\nSLACK_ENABLED=false\n", "-y --enable-slack", "--enable-slack=true", "records SLACK_ENABLED=false"),
                ("SLACK_ENABLED=true\n", "--enable-slack=false", "--enable-slack=false", "records SLACK_ENABLED=true"),
                # A hand-written spelling is read the way the generator reads it.
                ("SLACK_ENABLED=True\n", "--enable-slack=false", "--enable-slack=false", "records SLACK_ENABLED=True"),
                # Set empty: the generator renders the default, false.
                ("SLACK_ENABLED=\n", "--enable-slack", "--enable-slack=true", "records SLACK_ENABLED empty, which is false"),
                ("GOOGLE_CHAT_ENABLED=false\n", "--enable-google-chat", "--enable-google-chat=true", "records GOOGLE_CHAT_ENABLED=false"),
                ("GOOGLE_CHAT_ENABLED=true\n", "--google-chat=false", "--google-chat=false", "records GOOGLE_CHAT_ENABLED=true"),
                # Non-interactive: refused, not applied for one run in silence.
                ("GOOGLE_CHAT_ENABLED=true\n", "-y --enable-google-chat=false", "--enable-google-chat=false",
                 "records GOOGLE_CHAT_ENABLED=true"),
            ):
                with self.subTest(content=content, flags=flags):
                    path, proc, out = self._check(tmp, content, flags)
                    self.assertIn("rc=1 QUEUED=[]", proc.stdout, out)
                    self.assertIn(f"{flag_shown} disagrees with the install configuration, so it would hold for this run only", out)
                    self.assertIn(f"{path} {says}", out)
                    self.assertIn("every upgrade.sh, renders from the file", out)
                    # The menu edits the Google Chat toggle; it turns Slack on
                    # without the tokens, so it is not offered for Slack.
                    if "GOOGLE_CHAT" in content:
                        self.assertIn("or change it with './install.sh --menu'", out)
                    else:
                        self.assertNotIn("--menu", out)
                    if flag_shown == "--enable-slack=true":
                        self.assertIn("passing --slack-bot-token and --slack-app-token", out)
                    else:
                        self.assertNotIn("passing --slack-bot-token", out)
                    self.assertEqual(path.read_text(), content, "a refusal never touches the file")

    def test_a_chat_string_that_disagrees_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content, flags, key, shown in (
                # install.sh writes these empty on a first install, and the
                # empty value is a value: it is what upgrade.sh renders.
                ("SLACK_ALLOWED_USERS=''\n", "--slack-allowed-users=U1", "SLACK_ALLOWED_USERS", "--slack-allowed-users=U1"),
                ("SLACK_ALLOWED_USERS=U1\n", "--slack-allowed-users=", "SLACK_ALLOWED_USERS", "--slack-allowed-users=''"),
                ("SLACK_HOME_CHANNEL=C1\n", "--slack-home-channel=C2", "SLACK_HOME_CHANNEL", "--slack-home-channel=C2"),
                ("SLACK_HOME_CHANNEL_NAME=\\#a\n", "'--slack-home-channel-name=#b'", "SLACK_HOME_CHANNEL_NAME", "--slack-home-channel-name=\\#b"),
                ("SLACK_HOME_CHANNEL_POLICY=auto\n", "--slack-home-channel-policy=manual", "SLACK_HOME_CHANNEL_POLICY", "--slack-home-channel-policy=manual"),
                ("ALLOWED_USERS=a@example.com\n", "--google-chat-allowed-users=b@example.com", "ALLOWED_USERS", "--google-chat-allowed-users=b@example.com"),
                ("GOOGLE_CHAT_HOME_CHANNEL=spaces/A\n", "--google-chat-home-channel=spaces/B", "GOOGLE_CHAT_HOME_CHANNEL", "--google-chat-home-channel=spaces/B"),
                ("GOOGLE_CHAT_HOME_CHANNEL_POLICY=auto\n", "--google-chat-home-channel-policy=manual", "GOOGLE_CHAT_HOME_CHANNEL_POLICY", "--google-chat-home-channel-policy=manual"),
                # A topic rename is a destroy and re-create of the Pub/Sub topic.
                ("CHAT_TOPIC_NAME=topic-a\n", "--chat-topic-name=topic-b", "CHAT_TOPIC_NAME", "--chat-topic-name=topic-b"),
                ("GOOGLE_CHAT_MODE=default\n", "--google-chat-mode=debug", "GOOGLE_CHAT_MODE", "--google-chat-mode=debug"),
                # The allowlists compare as lists: a different member is a disagreement.
                ("ALLOWED_USERS=a@x.com,b@x.com\n", "--google-chat-allowed-users=a@x.com,c@x.com", "ALLOWED_USERS", "--google-chat-allowed-users=a@x.com\\,c@x.com"),
            ):
                with self.subTest(content=content, flags=flags):
                    path, proc, out = self._check(tmp, content, flags)
                    self.assertIn("rc=1 QUEUED=[]", proc.stdout, out)
                    self.assertIn(f"{shown} disagrees with the install configuration", out)
                    self.assertIn(f"{path} records {key}=", out)
                    self.assertEqual(path.read_text(), content)

    def test_an_empty_topic_or_mode_is_refused_as_empty_not_as_the_default(self):
        # Empty would become the default before the check, and the refusal
        # would then name, and tell the operator to adopt, a topic nobody typed.
        with tempfile.TemporaryDirectory() as tmp:
            for content, flag in (
                ("CHAT_TOPIC_NAME=my-topic\n", "--chat-topic-name"),
                ("GOOGLE_CHAT_MODE=debug\n", "--google-chat-mode"),
                ("PROJECT_ID=p\n", "--chat-topic-name"),
                ("PROJECT_ID=p\n", "--google-chat-mode"),
            ):
                with self.subTest(content=content, flag=flag):
                    path = self._file(tmp, content)
                    proc = self._run(f"parse_args {flag}= && resolve_shared_defaults && {self._CHECK}", path)
                    out = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, out)
                    self.assertIn(f"{flag}= was given an empty value.", out)
                    self.assertNotIn("platform-agent-chat-events", out)
                    self.assertNotIn("disagrees with the install configuration", out)
                    self.assertEqual(path.read_text(), content)

    def test_a_blank_topic_is_refused_as_empty_not_held_to_the_file_or_recorded(self):
        # A wrapper expanding a variable set to a blank passes
        # --chat-topic-name=" ". resolve_shared_defaults keeps it (":-" only
        # replaces the empty string), so the refusal would tell the operator to
        # adopt a blank topic, and over a file lacking the key the blank would
        # be queued and appended (review r4214064223 on #2553).
        with tempfile.TemporaryDirectory() as tmp:
            for content in ("CHAT_TOPIC_NAME=my-topic\n", "PROJECT_ID=p\n"):
                for blank in ("' '", "$'\\t'"):
                    with self.subTest(content=content, blank=blank):
                        path = self._file(tmp, content)
                        proc = self._run(
                            f"parse_args --chat-topic-name={blank} && resolve_shared_defaults && {self._CHECK}", path,
                        )
                        out = proc.stdout + proc.stderr
                        self.assertNotEqual(proc.returncode, 0, out)
                        self.assertIn("--chat-topic-name= was given an empty value.", out)
                        self.assertNotIn("disagrees with the install configuration", out)
                        self.assertNotIn("QUEUED=", out)
                        self.assertEqual(path.read_text(), content)

    def test_the_menu_is_offered_only_for_keys_it_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, slack_users = self._check(tmp, "SLACK_ALLOWED_USERS=U1\n", "--slack-allowed-users=U2")
            _, _, chat_users = self._check(tmp, "ALLOWED_USERS=a\n", "--google-chat-allowed-users=b")
            # Saved by the panel, but not something it lets you change.
            _, _, topic = self._check(tmp, "CHAT_TOPIC_NAME=topic-a\n", "--chat-topic-name=topic-b")
            _, _, slack_on = self._check(tmp, "SLACK_ENABLED=false\n", "--enable-slack")
        self.assertNotIn("--menu", slack_users)
        self.assertIn("or change it with './install.sh --menu'", chat_users)
        self.assertNotIn("--menu", topic)
        self.assertNotIn("--menu", slack_on)

    def test_the_menu_keys_are_the_ones_run_menu_system_saves(self):
        text = _INSTALL_SH.read_text()
        menu = text[text.index("\nrun_menu_system() {"):text.index("\nrequire_slack_tokens_after_recovery() {")]
        listed = re.search(r'^readonly INSTALL_ENV_KEYS_THE_MENU_SAVES="([^"]+)"$', text, re.MULTILINE).group(1).split()
        self.assertTrue(listed)
        for key in listed:
            with self.subTest(key=key):
                self.assertIn(f"save_env_var {key} ", menu)
        for key in ("SLACK_ALLOWED_USERS", "SLACK_HOME_CHANNEL", "SLACK_BOT_TOKEN"):
            with self.subTest(not_saved=key):
                self.assertNotIn(f"save_env_var {key} ", menu)
                self.assertNotIn(key, listed)
        # Saving a key is not editing it: each listed key is one the chat
        # screen asks for or turns on and off.
        screen = menu[menu.index('prompt_menu "Select Chat Integration:"'):]
        screen = screen[:screen.index("\n        esac\n")]
        edits = {
            "GOOGLE_CHAT_ENABLED": 'google_chat_enabled="true"',
            "ALLOWED_USERS": "allowed_users \"$allowed_users\"",
            "GOOGLE_CHAT_HOME_CHANNEL": "google_chat_home_channel \"$google_chat_home_channel\"",
        }
        self.assertEqual(sorted(listed), sorted(edits))
        for key, edit in edits.items():
            with self.subTest(edited=key):
                self.assertIn(edit, screen)
        # Saved as loaded, never asked; and on without the tokens.
        self.assertIn("save_env_var CHAT_TOPIC_NAME ", menu)
        self.assertNotIn("chat_topic_name", screen)
        self.assertIn('2) slack_enabled="true" ;;', screen)

    def test_every_disagreement_is_named_before_the_run_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, proc, out = self._check(
                tmp,
                "SLACK_ENABLED=false\nGOOGLE_CHAT_ENABLED=false\nSLACK_ALLOWED_USERS=U1\n",
                "--enable-slack --enable-google-chat --slack-allowed-users=U2",
            )
        self.assertIn("rc=1", proc.stdout, out)
        for key in ("SLACK_ENABLED=false", "GOOGLE_CHAT_ENABLED=false", "SLACK_ALLOWED_USERS=U1"):
            self.assertIn(f"records {key}", out)

    def test_a_token_that_disagrees_is_refused_without_printing_either_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, proc, out = self._check(
                tmp, "SLACK_BOT_TOKEN=xoxb-recorded\n", "--slack-bot-token=xoxb-typed",
            )
        self.assertIn("rc=1 QUEUED=[]", proc.stdout, out)
        self.assertIn(f"--slack-bot-token gives a different SLACK_BOT_TOKEN from the one {path} records", out)
        self.assertNotIn("xoxb-recorded", out)
        self.assertNotIn("xoxb-typed", out)

    def test_an_empty_token_flag_is_no_value_not_a_different_token(self):
        # scripts/release/provision_environment.sh passes
        # --slack-bot-token="${SLACK_BOT_TOKEN:-}", so an empty token flag is a
        # wrapper's unset variable, not a new token. It is read the way an
        # empty recorded token is: nothing to compare, and the generator
        # recovers the credential from the live Secret.
        with tempfile.TemporaryDirectory() as tmp:
            for flag, key in (("--slack-bot-token", "SLACK_BOT_TOKEN"), ("--slack-app-token", "SLACK_APP_TOKEN")):
                with self.subTest(flag=flag):
                    content = f"PERSIST_SECRETS_ON_DISK=true\n{key}=xoxb-recorded\n"
                    path, proc, out = self._check(tmp, content, f"{flag}=")
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)
                    self.assertNotIn("gives a different", out)
                    self.assertEqual(path.read_text(), content)

    def test_a_chat_mode_outside_the_enum_is_refused_before_the_file_is_consulted(self):
        # Refused at step 2 by the file check, the remedy would have the
        # operator write GOOGLE_CHAT_MODE=verbose into install.env, which
        # step 6 and variables.tf both refuse.
        with tempfile.TemporaryDirectory() as tmp:
            for content in ("GOOGLE_CHAT_MODE=default\n", "PROJECT_ID=p\n"):
                with self.subTest(content=content):
                    path = self._file(tmp, content)
                    proc = self._run(f"parse_args --google-chat-mode=verbose && {self._CHECK}", path)
                    out = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, out)
                    self.assertIn("--google-chat-mode must be either 'default' or 'debug'", out)
                    self.assertNotIn("GOOGLE_CHAT_MODE=verbose", out)
                    self.assertNotIn("QUEUED=", out)
                    self.assertEqual(path.read_text(), content)
            for mode in ("default", "debug"):
                with self.subTest(mode=mode):
                    path, proc, out = self._check(tmp, f"GOOGLE_CHAT_MODE={mode}\n", f"--google-chat-mode={mode}")
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)

    # ── the home channel policy ─────────────────────────────────────────────

    @staticmethod
    def _policy_check_call():
        # main()'s own call, so the tests run the line the source carries:
        # the text of main() from the call on, and the call itself.
        source = _INSTALL_SH.read_text()
        main = source[source.index("\nmain() {"):]
        start = main.index('require_slack_home_channel_policy "${PARAM_SLACK_HOME_CHANNEL_POLICY:-}"')
        end = main.index("|| exit 1", start) + len("|| exit 1")
        return main[start:], main[start:end]

    def test_the_policy_flag_is_checked_before_the_file_is_consulted(self):
        # main() runs require_slack_home_channel_policy before the file check,
        # so a flag outside the enum is refused as a bad value, not as a
        # disagreement with the file whose remedy would have the operator
        # record it. The helper itself is tested in test_installer_common.py.
        rest, call = self._policy_check_call()
        self.assertIn("check_flags_against_install_env || exit 1", rest)
        with tempfile.TemporaryDirectory() as tmp:
            for content in ("SLACK_HOME_CHANNEL_POLICY=manual\n", "PROJECT_ID=p\n"):
                with self.subTest(content=content):
                    path = self._file(tmp, content)
                    proc = self._run(
                        f"parse_args --slack-home-channel-policy=sometimes; {call}; {self._CHECK}", path)
                    out = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, out)
                    self.assertIn("SLACK_HOME_CHANNEL_POLICY is 'sometimes'", out)
                    self.assertIn("--slack-home-channel-policy", out)
                    self.assertNotIn("gives a different", out)
                    self.assertNotIn("QUEUED=", out)
                    self.assertEqual(path.read_text(), content)
            for value in ("", "auto", "manual"):
                with self.subTest(value=value):
                    path, proc, out = self._check(tmp, f"SLACK_HOME_CHANNEL_POLICY={value}\n", f"--slack-home-channel-policy={value}")
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)

    def test_the_google_chat_policy_is_checked_the_same_way(self):
        # main() runs require_google_chat_home_channel_policy beside Slack's,
        # before the file check, with the flag named only when this run typed it.
        source = _INSTALL_SH.read_text()
        main = source[source.index("\nmain() {"):]
        start = main.index('require_google_chat_home_channel_policy "${PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}"')
        call = main[start:main.index("|| exit 1", start) + len("|| exit 1")]
        self.assertIn("check_flags_against_install_env || exit 1", main[start:])
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, "PROJECT_ID=p\n")
            proc = self._run(f"parse_args --google-chat-home-channel-policy=sometimes; {call}; {self._CHECK}", path)
            out = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, out)
            self.assertIn("GOOGLE_CHAT_HOME_CHANNEL_POLICY is 'sometimes'", out)
            self.assertIn("--google-chat-home-channel-policy", out)
            self.assertNotIn("QUEUED=", out)
            path = self._file(tmp, "GOOGLE_CHAT_HOME_CHANNEL_POLICY=Manual\n")
            proc = self._run(f"parse_args; {call}; {self._CHECK}", path)
            out = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, out)
            self.assertIn("GOOGLE_CHAT_HOME_CHANNEL_POLICY is 'Manual'", out)
            self.assertIn("Set it in install.env and run again", out)
            self.assertNotIn("--google-chat-home-channel-policy", out)
            for value in ("", "auto", "manual"):
                with self.subTest(value=value):
                    path, proc, out = self._check(tmp, f"GOOGLE_CHAT_HOME_CHANNEL_POLICY={value}\n",
                                                  f"--google-chat-home-channel-policy={value}")
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)

    def test_a_bad_policy_this_run_did_not_type_is_sent_back_to_the_file(self):
        # The remedy names --slack-home-channel-policy only when this run typed
        # it. A flag cannot correct a value the file carries: the enum check
        # would pass and the file check would refuse the disagreement, two
        # refusals for one typo. A value from the file, or from the shell, is
        # sent back to the file.
        _, call = self._policy_check_call()
        with tempfile.TemporaryDirectory() as tmp:
            for content, extra_env in (
                ("SLACK_HOME_CHANNEL_POLICY=Manual\n", None),
                ("PROJECT_ID=p\n", {"SLACK_HOME_CHANNEL_POLICY": "Manual"}),
            ):
                with self.subTest(content=content, exported=extra_env is not None):
                    path = self._file(tmp, content)
                    proc = self._run(f"parse_args; {call}; {self._CHECK}", path, extra_env)
                    out = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, out)
                    self.assertIn("SLACK_HOME_CHANNEL_POLICY is 'Manual'", out)
                    self.assertIn("Set it in install.env and run again", out)
                    self.assertNotIn("--slack-home-channel-policy", out)
                    self.assertNotIn("QUEUED=", out)
                    self.assertEqual(path.read_text(), content)

    # ── agreement ───────────────────────────────────────────────────────────

    def test_a_flag_that_agrees_with_the_file_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content, flags in (
                ("SLACK_ENABLED=true\n", "--enable-slack"),
                ("SLACK_ENABLED=True\n", "--enable-slack=true"),
                ("export SLACK_ENABLED=yes\n", "--enable-slack"),
                ("SLACK_ENABLED=false\n", "--enable-slack=false"),
                ("SLACK_ENABLED=\n", "--enable-slack=false"),
                ("GOOGLE_CHAT_ENABLED=true\n", "--enable-google-chat"),
                ("GOOGLE_CHAT_ENABLED=false\n", "--google-chat=false"),
                ("SLACK_ALLOWED_USERS='U1,U2'\n", "--slack-allowed-users=U1,U2"),
                ("SLACK_HOME_CHANNEL_NAME=\\#gke\\ alerts\n", "'--slack-home-channel-name=#gke alerts'"),
                ("SLACK_BOT_TOKEN=xoxb-1\n", "--slack-bot-token=xoxb-1"),
                # The allowlists render through hcl_csv_list, so a different
                # spelling of the same list is the same list.
                ("ALLOWED_USERS='a@x.com,b@x.com'\n", "'--google-chat-allowed-users=a@x.com, b@x.com'"),
                ("SLACK_ALLOWED_USERS='U1 U2'\n", "--slack-allowed-users=U1,U2"),
                # The topic and the mode set empty render their defaults.
                ("CHAT_TOPIC_NAME=\n", "--chat-topic-name=platform-agent-chat-events"),
                ("GOOGLE_CHAT_MODE=\n", "--google-chat-mode=default"),
                # An empty recorded token is recovered from the Secret, as a
                # missing one is, so it is nothing to disagree with.
                ("SLACK_APP_TOKEN=\n", "--slack-app-token=xapp-1"),
            ):
                with self.subTest(content=content, flags=flags):
                    path = self._file(tmp, content)
                    proc = self._run(f"parse_args {flags}; {self._CHECK}; record_flags_into_install_env", path)
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, proc.stdout + proc.stderr)
                    self.assertEqual(path.read_text(), content)

    def test_no_chat_flag_checks_nothing(self):
        # A re-run that types no chat flag reads the file, as before.
        with tempfile.TemporaryDirectory() as tmp:
            path, proc, out = self._check(tmp, "SLACK_ENABLED=false\n", "-y")
        self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)

    def test_a_first_install_takes_every_flag(self):
        # No install.env yet: bootstrap_install_env_file records what the run
        # applies, so there is nothing to check and nothing to queue.
        with tempfile.TemporaryDirectory() as tmp:
            absent = pathlib.Path(tmp) / "absent.install.env"
            proc = self._run(
                f'INSTALL_ENV_FILE="{absent}"; parse_args --enable-slack --slack-allowed-users=U1; {self._CHECK}',
                self._file(tmp, ""),
            )
            self.assertIn("rc=0 QUEUED=[]", proc.stdout, proc.stdout + proc.stderr)
            self.assertFalse(absent.exists())

    # ── recording a key the file lacks ──────────────────────────────────────

    def test_a_missing_toggle_is_recorded_with_the_value_the_run_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content, flags, key, applied in (
                ("PROJECT_ID=p\n# SLACK_ENABLED=false\n", "-y --enable-slack", "SLACK_ENABLED", "true"),
                ("PROJECT_ID=p", "--enable-slack", "SLACK_ENABLED", "true"),  # no trailing newline
                ("PROJECT_ID=p\n", "--enable-google-chat", "GOOGLE_CHAT_ENABLED", "true"),
                ("PROJECT_ID=p\n", "--enable-slack=false", "SLACK_ENABLED", "false"),
                # An interactive run that typed --enable-slack and then chose
                # "None" at the chat menu applies false, and false is recorded.
                ("PROJECT_ID=p\n", "--enable-slack", "SLACK_ENABLED", "false"),
            ):
                with self.subTest(content=content, flags=flags, applied=applied):
                    path = self._file(tmp, content)
                    checked = self._run(f"parse_args {flags}; {self._CHECK}", path)
                    self.assertIn(f"rc=0 QUEUED=[{key}]", checked.stdout, checked.stdout + checked.stderr)
                    self.assertEqual(path.read_text(), content, "the check alone writes nothing")
                    # main exports what the run applies before either record site.
                    proc = self._run(
                        f"parse_args {flags}; {self._CHECK}; export {key}={applied}; record_flags_into_install_env",
                        path,
                    )
                    out = proc.stdout + proc.stderr
                    self.assertIn(f"Recorded {key}={applied} in {path}, which assigned no {key}", out)
                    expected = content if content.endswith("\n") else content + "\n"
                    companions = self._EMPTY_COMPANIONS[key] if applied == "true" else ""
                    self.assertEqual(path.read_text(), expected + companions + f"{key}={applied}\n")
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    param = "PARAM_ENABLE_SLACK" if key == "SLACK_ENABLED" else "PARAM_ENABLE_GOOGLE_CHAT"
                    again = self._run(f'echo "SEED=[${param}]"', path)
                    self.assertIn(f"SEED=[{applied}]", again.stdout, again.stderr)

    def test_a_missing_chat_string_is_recorded_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            for flag, key, value in (
                ("--slack-allowed-users", "SLACK_ALLOWED_USERS", "U1,U2"),
                ("--slack-home-channel", "SLACK_HOME_CHANNEL", "C0123"),
                ("--slack-home-channel-name", "SLACK_HOME_CHANNEL_NAME", "#gke alerts"),
                ("--slack-home-channel-policy", "SLACK_HOME_CHANNEL_POLICY", "manual"),
                ("--google-chat-allowed-users", "ALLOWED_USERS", "a@example.com b@example.com"),
                ("--chat-project-id", "CHAT_PROJECT_ID", "workspace-chat-proj"),
                ("--chat-manage-project", "CHAT_MANAGE_PROJECT", "false"),
                ("--google-chat-home-channel", "GOOGLE_CHAT_HOME_CHANNEL", "spaces/AAAA"),
                ("--google-chat-home-channel-policy", "GOOGLE_CHAT_HOME_CHANNEL_POLICY", "manual"),
                ("--chat-topic-name", "CHAT_TOPIC_NAME", "my-topic"),
                ("--google-chat-mode", "GOOGLE_CHAT_MODE", "debug"),
            ):
                with self.subTest(key=key):
                    path = self._file(tmp, "PROJECT_ID=p\n")
                    quoted = shlex.quote(f"{flag}={value}")
                    # Checked again in the same shell after the record: the
                    # recorded-value cache must not still say the key is absent.
                    proc = self._run(
                        f"parse_args {quoted}; {self._CHECK}; export {key}={shlex.quote(value)}; record_flags_into_install_env; "
                        f"{self._CHECK}",
                        path,
                    )
                    self.assertIn(f"rc=0 QUEUED=[{key}]", proc.stdout, proc.stdout + proc.stderr)
                    self.assertIn("rc=0 QUEUED=[]", proc.stdout, proc.stdout + proc.stderr)
                    again = self._run(f'printf "V=[%s]\\n" "${key}"', path)
                    self.assertIn(f"V=[{value}]", again.stdout, again.stderr)
                    # And a re-run repeating the flag now agrees.
                    rerun = self._run(f"parse_args {quoted}; {self._CHECK}", path)
                    self.assertIn("rc=0 QUEUED=[]", rerun.stdout, rerun.stdout + rerun.stderr)

    def test_a_token_the_file_lacks_is_never_recorded(self):
        # The live Secret is the token's home; write_tfvars_from_state
        # recovers it on every later run. With PERSIST_SECRETS_ON_DISK=false
        # nothing may write it to a file, and with it true there is no need.
        with tempfile.TemporaryDirectory() as tmp:
            for content in ("PROJECT_ID=p\n", "PROJECT_ID=p\nPERSIST_SECRETS_ON_DISK=false\n"):
                with self.subTest(content=content):
                    path = self._file(tmp, content)
                    proc = self._run(
                        "parse_args --enable-slack=true --slack-bot-token=xoxb-typed --slack-app-token=xapp-typed; "
                        f"{self._CHECK}; export SLACK_ENABLED=true SLACK_BOT_TOKEN=xoxb-typed SLACK_APP_TOKEN=xapp-typed; "
                        "record_flags_into_install_env",
                        path,
                    )
                    out = proc.stdout + proc.stderr
                    self.assertIn("rc=0 QUEUED=[SLACK_ENABLED]", proc.stdout, out)
                    self.assertEqual(
                        path.read_text(), content + self._EMPTY_COMPANIONS["SLACK_ENABLED"] + "SLACK_ENABLED=true\n",
                    )
                    self.assertNotIn("xoxb-typed", path.read_text())
                    self.assertNotIn("xapp-typed", out)

    def test_a_toggle_recorded_true_brings_the_integration_settings_the_file_lacks(self):
        # The allowlist typed at the prompt (or exported) is what the run
        # applied; recorded beside the toggle, the next upgrade renders it
        # rather than an empty list, which admits everyone.
        with tempfile.TemporaryDirectory() as tmp:
            for flags, applied, expected_lines, absent in (
                (
                    "--enable-slack",
                    "SLACK_ENABLED=true SLACK_ALLOWED_USERS=U1,U2 SLACK_HOME_CHANNEL=C1 "
                    "SLACK_HOME_CHANNEL_NAME='#gke alerts' SLACK_HOME_CHANNEL_POLICY=manual "
                    "SLACK_BOT_TOKEN=xoxb-typed SLACK_APP_TOKEN=xapp-typed",
                    ["SLACK_ALLOWED_USERS=U1\\,U2", "SLACK_HOME_CHANNEL=C1",
                     "SLACK_HOME_CHANNEL_NAME=\\#gke\\ alerts", "SLACK_HOME_CHANNEL_POLICY=manual", "SLACK_ENABLED=true"],
                    ("xoxb-typed", "xapp-typed"),
                ),
                (
                    "--enable-google-chat",
                    "GOOGLE_CHAT_ENABLED=true ALLOWED_USERS=a@example.com CHAT_PROJECT_ID=chat-proj "
                    "CHAT_MANAGE_PROJECT=false CHAT_TOPIC_NAME=my-topic "
                    "GOOGLE_CHAT_HOME_CHANNEL=spaces/A GOOGLE_CHAT_HOME_CHANNEL_POLICY=manual "
                    "GOOGLE_CHAT_MODE=debug CHAT_SUB_NAME=my-sub",
                    ["ALLOWED_USERS=a@example.com", "CHAT_PROJECT_ID=chat-proj",
                     "CHAT_MANAGE_PROJECT=false", "CHAT_TOPIC_NAME=my-topic",
                     "GOOGLE_CHAT_HOME_CHANNEL=spaces/A", "GOOGLE_CHAT_HOME_CHANNEL_POLICY=manual",
                     "GOOGLE_CHAT_MODE=debug", "GOOGLE_CHAT_ENABLED=true"],
                    ("CHAT_SUB_NAME",),
                ),
            ):
                with self.subTest(flags=flags):
                    path = self._file(tmp, "PROJECT_ID=p\n")
                    proc = self._run(
                        f"parse_args {flags}; {self._CHECK}; export {applied}; record_flags_into_install_env",
                        path,
                    )
                    out = proc.stdout + proc.stderr
                    self.assertEqual(path.read_text(), "PROJECT_ID=p\n" + "".join(f"{line}\n" for line in expected_lines), out)
                    # Neither the tokens nor the state-owned subscription name.
                    for text in absent:
                        self.assertNotIn(text, path.read_text())
                    self.assertNotIn("xoxb-typed", out)

    def test_a_companion_the_file_sets_is_left_and_a_false_toggle_brings_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            for content, flags, applied, appended in (
                # The file's own allowlist stays as written; only the missing keys come.
                ("SLACK_ALLOWED_USERS=U0\n", "--enable-slack", "SLACK_ENABLED=true SLACK_ALLOWED_USERS=U0 SLACK_HOME_CHANNEL=C1",
                 "SLACK_HOME_CHANNEL=C1\nSLACK_HOME_CHANNEL_NAME=''\nSLACK_HOME_CHANNEL_POLICY=''\nSLACK_ENABLED=true\n"),
                # A companion typed as a flag is recorded once, not twice.
                ("PROJECT_ID=p\n", "--enable-slack --slack-allowed-users=U9", "SLACK_ENABLED=true SLACK_ALLOWED_USERS=U9",
                 "SLACK_HOME_CHANNEL=''\nSLACK_HOME_CHANNEL_NAME=''\nSLACK_HOME_CHANNEL_POLICY=''\nSLACK_ALLOWED_USERS=U9\nSLACK_ENABLED=true\n"),
                # Off renders nothing of the integration, so nothing beside it is pinned.
                ("PROJECT_ID=p\n", "--enable-slack=false", "SLACK_ENABLED=false SLACK_ALLOWED_USERS=U1", "SLACK_ENABLED=false\n"),
                ("PROJECT_ID=p\n", "--enable-google-chat", "GOOGLE_CHAT_ENABLED=false ALLOWED_USERS=a", "GOOGLE_CHAT_ENABLED=false\n"),
            ):
                with self.subTest(content=content, flags=flags, applied=applied):
                    path = self._file(tmp, content)
                    proc = self._run(
                        f"parse_args {flags}; {self._CHECK}; export {applied}; record_flags_into_install_env",
                        path,
                    )
                    self.assertEqual(path.read_text(), content + appended, proc.stdout + proc.stderr)

    def test_the_toggle_is_the_last_line_the_record_appends(self):
        # A record that stops partway (Ctrl-C before the apply, a full disk)
        # leaves the settings without the toggle, which the next full run
        # renders off, never the toggle without its allowlist, which renders
        # on and admits everyone. And no re-run repairs the second: the flag
        # then agrees with the file, so nothing is queued.
        applied = "SLACK_ENABLED=true SLACK_ALLOWED_USERS=U1 GOOGLE_CHAT_ENABLED=true ALLOWED_USERS=a@example.com"
        toggles = {"SLACK_ENABLED=true", "GOOGLE_CHAT_ENABLED=true"}
        with tempfile.TemporaryDirectory() as tmp:
            for flags in ("--enable-slack", "--enable-google-chat", "--enable-slack --enable-google-chat",
                          "--slack-home-channel=C1 --enable-slack --slack-allowed-users=U1"):
                with self.subTest(flags=flags):
                    path = self._file(tmp, "PROJECT_ID=p\n")
                    proc = self._run(
                        f"parse_args {flags}; {self._CHECK}; export {applied}; record_flags_into_install_env",
                        path,
                    )
                    appended = path.read_text().splitlines()[1:]
                    typed = sum(1 for toggle in ("--enable-slack", "--enable-google-chat") if toggle in flags)
                    self.assertGreater(len(appended), typed, proc.stdout + proc.stderr)
                    self.assertEqual(set(appended[-typed:]), toggles & set(appended), appended)
                    self.assertFalse(toggles & set(appended[:-typed]), appended)
            # The interrupted write itself: the first append lands, the second dies.
            path = self._file(tmp, "PROJECT_ID=p\n")
            self._run(
                f"parse_args --enable-slack; {self._CHECK}; export {applied}; "
                "_writes=0; write_env_var() { _writes=$((_writes + 1)); [ \"$_writes\" -lt 2 ] || exit 130; "
                "printf '%s=%q\\n' \"$2\" \"$3\" >> \"$1\"; }; record_flags_into_install_env",
                path,
            )
            self.assertEqual(path.read_text(), "PROJECT_ID=p\nSLACK_ALLOWED_USERS=U1\n")

    def test_upgrade_keeps_the_allowlist_given_at_the_prompt_after_a_recorded_enable_slack(self):
        # The bot's walk: a hand-written file with section 3 commented out,
        # --enable-slack, the allowlist typed at the prompt, then upgrade.sh.
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, self._COORDINATES + "# SLACK_ENABLED=false\n# SLACK_ALLOWED_USERS=\n")
            proc = self._run(
                f"parse_args --enable-slack; {self._CHECK}; "
                "export SLACK_ENABLED=true SLACK_ALLOWED_USERS=U1,U2; record_flags_into_install_env",
                path,
            )
            self.assertIn("Recorded SLACK_ALLOWED_USERS=U1\\,U2", proc.stdout + proc.stderr)
            after, _ = self._upgrade_render(path)
            self.assertIn("enable_slack            = true", after)
            self.assertIn('slack_allowed_users     = ["U1", "U2"]', after)

    def test_a_dry_run_says_what_it_would_record_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, proc, out = self._check(tmp, "PROJECT_ID=p\n", "--dry-run --enable-slack")
            self.assertIn("rc=0 QUEUED=[SLACK_ENABLED]", proc.stdout, out)
            self.assertIn("a run without --dry-run records the SLACK_ENABLED it applies there, from --enable-slack", out)
            self.assertEqual(path.read_text(), "PROJECT_ID=p\n")

    @unittest.skipIf(os.geteuid() == 0, "root ignores the mode bits this test relies on")
    def test_a_file_the_run_cannot_write_is_refused_before_anything_when_a_key_would_be_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, "PROJECT_ID=p\n")
            path.chmod(0o400)
            try:
                proc = self._run(f"parse_args --enable-slack; {self._CHECK}", path)
            finally:
                path.chmod(0o600)
            out = proc.stdout + proc.stderr
            self.assertIn("rc=1", proc.stdout, out)
            self.assertIn(f"{path} assigns no SLACK_ENABLED, which this run would record there, and it is not writable", out)

    def test_a_read_only_file_that_agrees_is_accepted(self):
        # Nothing to record, nothing to write, so -w is never asked; this half
        # holds under root too.
        with tempfile.TemporaryDirectory() as tmp:
            agreeing = self._file(tmp, "SLACK_ENABLED=true\n", name="agreeing.env")
            agreeing.chmod(0o400)
            ok = self._run(f"parse_args --enable-slack; {self._CHECK}", agreeing)
            self.assertIn("rc=0 QUEUED=[]", ok.stdout, ok.stdout + ok.stderr)

    def test_the_subscription_name_flag_is_not_held(self):
        # On a running install the generator takes the subscription name from
        # Terraform state, ahead of both the flag and the file.
        with tempfile.TemporaryDirectory() as tmp:
            path, proc, out = self._check(tmp, "CHAT_SUB_NAME=sub-a\n", "--chat-sub-name=sub-b")
        self.assertIn("rc=0 QUEUED=[]", proc.stdout, out)

    def test_the_menu_refuses_a_chat_flag_it_would_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            for flag in (
                "--enable-slack",
                "--enable-google-chat=false",
                "--slack-allowed-users=U1",
                "--chat-topic-name=t",
                "--chat-project-id=chat-proj",
                "--chat-manage-project=false",
            ):
                with self.subTest(flag=flag):
                    proc = self._run(
                        f'run_menu_system() {{ echo "MENU RAN"; }}; print_banner() {{ :; }}; main --menu {flag}',
                        self._file(tmp, "SLACK_ENABLED=false\n"),
                    )
                    out = proc.stdout + proc.stderr
                    self.assertNotIn("MENU RAN", out)
                    self.assertIn("--menu takes no chat flag", out)
                    self.assertIn("turns Google Chat on or off and edits its allowlist and home channel", out)
                    self.assertNotEqual(proc.returncode, 0)

    # ── where main checks and records ───────────────────────────────────────

    # main's step-11 confirmation, run as it stands with the prompt and the
    # container preflight stubbed, then the record.
    _CONFIRM_START = '  if [ "$PARAM_GENERATE_ONLY" != "true" ] && [ "$PARAM_NON_INTERACTIVE" != "true" ]; then\n    local confirm_choice=""\n'
    _CONFIRM_END = "\n    esac\n  fi\n"
    _RECORD_HANDOFF = "\n    record_flags_into_install_env\n"
    _RECORD_APPLY = "\n  record_flags_into_install_env\n"
    _WARN_PAUSE = '\n        warn_install_env_keys_not_recorded\n        print_warning "Provisioning paused by user.'

    def test_a_declined_or_refused_run_leaves_the_file_and_a_committed_one_records(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        start = text.index(self._CONFIRM_START, main_start)
        block = text[start:text.index(self._CONFIRM_END, start) + len(self._CONFIRM_END)]
        self.assertIn("Provisioning paused by user", block)
        self.assertLess(len(block.splitlines()), 40, block)
        stubs = (
            'prompt_read() { printf -v "$2" "%s" "$ANSWER"; }\n'
            'check_scope_container_access() { [ "${1:-}" = "warn" ] || return "${SCOPE_RC:-0}"; }\n'
            "write_json_report() { :; }\n"
            f"_confirm() {{\n{block}  record_flags_into_install_env\n}}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            for flags, answer, scope_rc, records, goes_on in (
                # `n` is a decline as often as a hand-off: it records nothing,
                # and names the lines a hand-run apply needs instead.
                ("--enable-slack", "n", 0, False, False),
                ("--enable-slack", "y", 1, False, False),  # refused after the confirmation
                ("--enable-slack", "y", 0, True, True),
                ("--enable-slack", "g", 0, True, True),
                ("--enable-slack -y", "", 1, True, True),  # -y is refused above the summary, not here
                ("--enable-slack --generate-only", "", 0, True, True),
            ):
                with self.subTest(flags=flags, answer=answer, scope_rc=scope_rc):
                    path = self._file(tmp, "PROJECT_ID=p\n")
                    proc = self._run(
                        f"{stubs}parse_args {flags}; check_flags_against_install_env || exit 1\n"
                        "export SLACK_ENABLED=true SLACK_ALLOWED_USERS=U1 SLACK_BOT_TOKEN=xoxb-typed SLACK_APP_TOKEN=xapp-typed\n"
                        f'ANSWER="{answer}" SCOPE_RC={scope_rc} _confirm; echo "went on"',
                        path,
                    )
                    out = proc.stdout + proc.stderr
                    if goes_on:
                        self.assertIn("went on", proc.stdout, out)
                    else:
                        self.assertNotIn("went on", proc.stdout, out)
                    if records:
                        self.assertEqual(
                            path.read_text(),
                            "PROJECT_ID=p\nSLACK_ALLOWED_USERS=U1\nSLACK_HOME_CHANNEL=''\n"
                            "SLACK_HOME_CHANNEL_NAME=''\nSLACK_HOME_CHANNEL_POLICY=''\nSLACK_ENABLED=true\n",
                            out,
                        )
                    else:
                        self.assertEqual(path.read_text(), "PROJECT_ID=p\n")
                    if answer == "n":
                        self.assertEqual(proc.returncode, 0, out)
                        self.assertNotIn("Recorded ", out)
                        warning = out.index(
                            f"{path} assigns no SLACK_ALLOWED_USERS, SLACK_HOME_CHANNEL, SLACK_HOME_CHANNEL_NAME, SLACK_HOME_CHANNEL_POLICY, "
                            "SLACK_ENABLED, and pausing here did not record them: a run abandoned at this prompt "
                            "leaves the file as it was."
                        )
                        self.assertIn(
                            "If you go on to run lifecycle.sh apply by hand, first add these lines to "
                            f"{path}, so a later upgrade.sh renders what you applied:\n"
                            "    SLACK_ALLOWED_USERS=U1\n    SLACK_HOME_CHANNEL=''\n"
                            "    SLACK_HOME_CHANNEL_NAME=''\n    SLACK_HOME_CHANNEL_POLICY=''\n    SLACK_ENABLED=true\n",
                            out,
                        )
                        self.assertLess(warning, out.index("Provisioning paused by user"))
                        # After the lines to add: the printer reads them.
                        self.assertLess(out.index("first add these lines"),
                                        out.index(f"KUBE_AGENTS_INSTALL_ENV={path} bash "))
                        self.assertIn("/scripts/installer/print_instructions_slack.sh", out)
                        self.assertNotIn("print_instructions_gchat.sh", out)
                        # The file is as it was, so nothing says it was saved.
                        self.assertNotIn("saved", out)
                        for token in ("xoxb-typed", "xapp-typed", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
                            self.assertNotIn(token, out)
                    else:
                        self.assertNotIn("pausing here did not record", out)
                    if records:
                        # `g` and --generate-only apply nothing, so the line
                        # does not say the run applied.
                        self.assertIn(
                            f"Recorded SLACK_ENABLED=true in {path}, which assigned no SLACK_ENABLED, "
                            "so later runs and upgrade.sh render it.",
                            out,
                        )
                        self.assertNotIn("applied", out)

    def test_the_step_10_line_says_what_the_run_will_record(self):
        # Step 10 runs before the confirmation, so the file has not changed
        # yet; it is not "as you wrote it" by the end of a run that records.
        with tempfile.TemporaryDirectory() as tmp:
            for flags, says_record in (
                ("", False),
                ("--enable-slack", True),
                ("--enable-slack --dry-run", False),  # a dry run records nothing
            ):
                with self.subTest(flags=flags):
                    path = self._file(tmp, "PROJECT_ID=p\n")
                    proc = self._run(
                        f"parse_args {flags}; check_flags_against_install_env || exit 1\n"
                        "PARAM_NON_INTERACTIVE=true\n"
                        f'bootstrap_install_env_file "{path}" ""',
                        path,
                    )
                    out = proc.stdout + proc.stderr
                    self.assertEqual(proc.returncode, 0, out)
                    self.assertIn(f"Kept your install configuration: {path}", out)
                    self.assertNotIn("as you wrote it", out)
                    line = (
                        f"{path} assigns no SLACK_ENABLED: the values this run applies to them are "
                        "recorded there if it goes on to the apply or the handoff."
                    )
                    if says_record:
                        self.assertIn(line, out)
                    else:
                        self.assertNotIn("are recorded there", out)
                    self.assertEqual(path.read_text(), "PROJECT_ID=p\n")

    def test_main_checks_before_the_interview_and_records_last_on_each_route(self):
        text = _INSTALL_SH.read_text()
        main_start = text.index("\nmain() {")
        check = text.index("\n  check_flags_against_install_env || exit 1\n", main_start)
        # After the helpers that define is_truthy and the defaults, before the
        # first interview step and the chat step.
        self.assertLess(text.index("\n  resolve_shared_defaults\n", main_start), check)
        self.assertLess(check, text.index('print_step "3. Verifying Google Cloud Authentication"', main_start))
        self.assertLess(check, text.index('print_step "6. Chat & Messaging Integrations Setup"', main_start))
        self.assertEqual(text.count(self._RECORD_HANDOFF), 1)
        self.assertEqual(text.count(self._RECORD_APPLY), 1)
        handoff = text.index(self._RECORD_HANDOFF, main_start)
        apply_ = text.index(self._RECORD_APPLY, main_start)
        exported = text.index('export SLACK_ENABLED="$slack_enabled"', main_start)
        for gate in (
            'export GOOGLE_CHAT_ENABLED="$google_chat_enabled"',
            "require_slack_tokens_after_recovery\n",
            "check_service_account_ownership || exit 1",
            'write_json_report "DRY_RUN_SUCCESS"',
            'write_json_report "PAUSED"',
            "check_scope_container_access || exit 1",
            'check_github_org_is_organization "${GITOPS_ORG:-}"',
        ):
            for record in (handoff, apply_):
                with self.subTest(gate=gate, record=record):
                    self.assertLess(text.index(gate, main_start), record)
        self.assertLess(exported, handoff)
        # The step-11 pause records nothing (it is also a decline) and names
        # the keys instead, from the values the run exported, before it says
        # it paused.
        self.assertEqual(text.count(self._WARN_PAUSE), 1)
        pause = text.index(self._WARN_PAUSE, main_start)
        self.assertLess(exported, pause)
        self.assertLess(text.index("require_slack_tokens_after_recovery\n", main_start), pause)
        paused = text.index('write_json_report "PAUSED"', main_start)
        self.assertLess(pause, paused)
        arm = text[text.rindex("\n      *)\n", 0, pause):paused]
        self.assertNotIn("record_flags_into_install_env", arm)
        self.assertTrue(
            text[handoff + len(self._RECORD_HANDOFF):].startswith('    print_generate_only_handoff "$repo_dir"'),
            text[handoff:handoff + 200],
        )
        step_12 = text.index('print_step "12. Applying the Install', main_start)
        for gate in (
            'import_github_pem "$project_id" "$region" "$cluster_name" || exit 1',
            'clear_failed_initial_helm_release "$KUBE_AGENTS_HELM_RELEASE"',
            'apply_crd_upgrades "$repo_dir"',
        ):
            with self.subTest(apply_gate=gate):
                self.assertLess(step_12, text.index(gate, step_12))
                self.assertLess(text.index(gate, step_12), apply_)
        self.assertTrue(
            text[apply_ + len(self._RECORD_APPLY):].startswith('  run_lifecycle_apply "$repo_dir" "$provisioning_log"'),
            text[apply_:apply_ + 200],
        )

    def test_the_no_chat_banner_names_the_keys_not_only_the_flags(self):
        # The file a first install writes records both toggles as false, so
        # the flags alone would be refused on the next run.
        text = _INSTALL_SH.read_text()
        body = text[text.index("_prompt_no_chat_enabled() {"):]
        body = body[:body.index("\n  }\n")]
        echoes = [line for line in body.splitlines() if line.lstrip().startswith("echo ")]

        def the_line(marker):
            found = [line for line in echoes if marker in line]
            self.assertEqual(len(found), 1, (marker, found))
            return found[0]

        # Each toggle on its own line, with its allowlist beside it: the file
        # records both allowlists empty, and an empty one admits everyone.
        google_chat = the_line("Google Chat: ")
        slack = the_line("Slack: ")
        self.assertIn("GOOGLE_CHAT_ENABLED=true", google_chat)
        self.assertRegex(google_chat, r"[^_]ALLOWED_USERS=")
        self.assertIn("SLACK_ENABLED=true", slack)
        self.assertIn("SLACK_ALLOWED_USERS=", slack)
        # The tokens are never written to the file, so Slack names the flags.
        self.assertIn("--slack-bot-token", slack)
        self.assertIn("--slack-app-token", slack)
        # The Day-2 menu configures Google Chat only.
        self.assertIn("./install.sh --menu", google_chat)
        self.assertNotIn("--menu", slack)
        self.assertIn("An allowlist left empty admits every user.", the_line("admits every user"))

    # ── what upgrade.sh renders afterwards ──────────────────────────────────

    def _upgrade_render(self, install_env, extra_env=None):
        """upgrade.sh's half: load_install_env, then write_tfvars_from_state,
        through test_installer_common's hermetic harness, with a live Secret
        holding both Slack tokens on this install's own kube context."""
        bot_b64 = base64.b64encode(b"xoxb-live").decode()
        app_b64 = base64.b64encode(b"xapp-live").decode()
        kubectl_stub = (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            '  *"config current-context"*) printf "gke_test-project_us-central1_test-cluster" ;;\n'
            # One read of the whole Secret (-o json) holding both tokens.
            f'  *"get secret platform-agent-secrets"*"-o json"*) '
            f"printf '%s' '{{\"data\": {{\"SLACK_BOT_TOKEN\": \"{bot_b64}\", \"SLACK_APP_TOKEN\": \"{app_b64}\"}}}}' ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        dest = install_env.parent / "terraform.tfvars"
        env = {"API_SERVER_KEY": "k", "SLACK_ENABLED": "", "SLACK_BOT_TOKEN": "", "SLACK_APP_TOKEN": "",
               "PERSIST_SECRETS_ON_DISK": ""}
        env.update(extra_env or {})
        proc = _installer_common_tests.InstallerCommonTest._run(
            self,
            f'load_install_env "{install_env}"; write_tfvars_from_state "{dest}"; '
            'echo "rc=$? TFVAR_BOT=[$TF_VAR_slack_bot_token]"',
            env=env,
            kubectl_script=kubectl_stub,
            # The cluster exists (recovery runs only then); get-credentials succeeds.
            describe_stub="printf 'False\\n'; exit 0",
            gcloud_extra_cases="  *get-credentials*) exit 0 ;;\n",
        )
        self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
        return dest.read_text(), proc.stdout

    _COORDINATES = "PROJECT_ID=test-project\nCLUSTER_NAME=test-cluster\nREGION=us-central1\n"

    def test_upgrade_keeps_slack_on_after_a_recorded_enable_slack(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, self._COORDINATES)
            before, _ = self._upgrade_render(path)
            # The bug, at the render: a file that does not record Slack renders it off.
            self.assertIn("enable_slack            = false", before)
            proc = self._run(
                f"parse_args -y --enable-slack; {self._CHECK}; export SLACK_ENABLED=true; record_flags_into_install_env",
                path,
            )
            self.assertIn("rc=0 QUEUED=[SLACK_ENABLED]", proc.stdout, proc.stdout + proc.stderr)
            after, _ = self._upgrade_render(path)
            self.assertIn("enable_slack            = true", after)
            # The tokens were never written to the file; the generator recovers
            # them from the live Secret.
            self.assertNotIn("xoxb-live", path.read_text())
            self.assertIn('slack_bot_token         = "xoxb-live"', after)
            self.assertIn('slack_app_token         = "xapp-live"', after)

    def test_upgrade_recovers_the_slack_tokens_from_the_live_secret(self):
        """Already true on main, and pinned here because #2541 doubted it.

        install.env records Slack on and carries no token (the --enable-slack
        run never wrote one, and PERSIST_SECRETS_ON_DISK=true still writes
        tokens only on a first install). write_tfvars_from_state's recovery
        loop, the one that recovers API_SERVER_KEY and SESSION_KV_*, lists
        SLACK_BOT_TOKEN and SLACK_APP_TOKEN too.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, self._COORDINATES + "SLACK_ENABLED=true\n")
            tfvars, stdout = self._upgrade_render(path)
            self.assertIn("enable_slack            = true", tfvars)
            self.assertIn('slack_bot_token         = "xoxb-live"', tfvars)
            self.assertIn('slack_app_token         = "xapp-live"', tfvars)
            self.assertIn("TFVAR_BOT=[xoxb-live]", stdout)

    def test_with_persist_secrets_off_the_recovered_tokens_stay_off_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._file(tmp, self._COORDINATES + "PERSIST_SECRETS_ON_DISK=false\nSLACK_ENABLED=true\n")
            tfvars, stdout = self._upgrade_render(path)
            self.assertIn("enable_slack            = true", tfvars)
            self.assertNotIn("xoxb-live", tfvars)
            self.assertNotIn("xapp-live", tfvars)
            self.assertNotIn("slack_bot_token", tfvars)
            self.assertIn("TFVAR_BOT=[xoxb-live]", stdout)
            self.assertNotIn("xoxb-live", path.read_text())


class TfvarsTempFileIsCleanedUpTest(unittest.TestCase):
    """A partial `terraform.tfvars.tmp` holds every secret the run was given.

    `write_tfvars_from_state` writes `${dest}.tmp`, `chmod 600`s it and then
    `mv`s it. A failure in between used to be covered by a trap branch that
    removed any `$vars_file` ending in `.tmp`; the replacement removed only
    `${INSTALL_ENV_FILE}.tmp`, so the tfvars residue survived — mode 600, full
    of secrets, and named one character from the file the next reader opens.
    """

    def test_the_generator_publishes_and_clears_the_path(self):
        source = (_REPO_ROOT / "scripts" / "installer" / "installer_common.sh").read_text()
        self.assertIn('TFVARS_TMP_FILE="${dest}.tmp"', source)
        self.assertIn('TFVARS_TMP_FILE=""', source)
        # Published before the redirect, cleared after the mv, in that order.
        self.assertLess(
            source.index('TFVARS_TMP_FILE="${dest}.tmp"'),
            source.index('mv -f -- "${dest}.tmp" "$dest"'),
        )
        self.assertLess(
            source.index('mv -f -- "${dest}.tmp" "$dest"'),
            source.index('TFVARS_TMP_FILE=""'),
        )

    def test_every_front_door_removes_it_on_error(self):
        """All three run the same generator, so all three can leave the same
        residue."""
        for name in ("install.sh", "upgrade.sh", "uninstall.sh"):
            with self.subTest(name=name):
                source = (_REPO_ROOT / name).read_text()
                handler = source.split("on_error() {")[1].split("\n}")[0]
                self.assertIn(
                    "TFVARS_TMP_FILE", handler,
                    f"{name}'s ERR trap must remove a partial tfvars",
                )


class PrerequisiteToolsListTest(unittest.TestCase):
    """Verifies that install.sh pre-flights all required tools including gke-gcloud-auth-plugin."""

    def test_install_script_checks_gke_gcloud_auth_plugin(self):
        source = _INSTALL_SH.read_text()
        self.assertIn("gke-gcloud-auth-plugin", source)
        self.assertRegex(
            source,
            r"for tool in [^\n]*gke-gcloud-auth-plugin",
            "install.sh must pre-flight gke-gcloud-auth-plugin in its prerequisite tool check loop",
        )


class AutoInstallToolTest(unittest.TestCase):
    """Verifies that install.sh auto_install_tool handles various tool installation paths and flags."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._empty_install_env = pathlib.Path(tmp.name) / "install.env"
        self._empty_install_env.write_text("")

    def _run_func(self, func_call, env=None, bin_dir=None, strict_path=False):
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
{func_call}
"""
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        overrides.update(env or {})
        full_env = get_isolated_test_env(overrides=overrides, bin_dir=bin_dir)
        if strict_path and bin_dir:
            full_env["PATH"] = str(bin_dir)
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(_REPO_ROOT),
        )

    def test_dry_run_refuses_auto_install(self):
        proc = self._run_func(
            "PARAM_DRY_RUN=true auto_install_tool gke-gcloud-auth-plugin"
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Dry-run validation will not install missing tools", proc.stderr + proc.stdout)

    def test_auto_install_via_brew_runs_gcloud_component_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            log_file = tmp_path / "calls.log"

            brew_bin = bin_dir / "brew"
            brew_bin.write_text(f"#!/bin/bash\nprintf 'brew %s\\n' \"$*\" >> '{log_file}'\nexit 0\n")
            brew_bin.chmod(brew_bin.stat().st_mode | stat.S_IEXEC)

            plugin_path = bin_dir / "gke-gcloud-auth-plugin"
            gcloud_bin = bin_dir / "gcloud"
            gcloud_bin.write_text(
                f"#!/bin/bash\n"
                f"printf 'gcloud %s\\n' \"$*\" >> '{log_file}'\n"
                f"if [ \"$1\" = \"components\" ] && [ \"$2\" = \"install\" ] && [ \"$3\" = \"gke-gcloud-auth-plugin\" ]; then\n"
                f"  printf '#!/bin/bash\\nexit 0\\n' > '{plugin_path}'\n"
                f"  chmod +x '{plugin_path}'\n"
                f"fi\n"
                f"exit 0\n"
            )
            gcloud_bin.chmod(gcloud_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool gke-gcloud-auth-plugin",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("installed successfully", proc.stdout)
            logged = log_file.read_text()
            self.assertIn("gcloud components install gke-gcloud-auth-plugin -q", logged)

    def test_auto_install_via_apt_installs_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            log_file = tmp_path / "calls.log"

            plugin_path = bin_dir / "gke-gcloud-auth-plugin"
            apt_bin = bin_dir / "apt-get"
            apt_bin.write_text(
                f"#!/bin/bash\n"
                f"printf 'apt-get %s\\n' \"$*\" >> '{log_file}'\n"
                f"if [ \"$1\" = \"install\" ] && [ \"$2\" = \"-y\" ] && [ \"$3\" = \"google-cloud-cli-gke-gcloud-auth-plugin\" ]; then\n"
                f"  printf '#!/bin/bash\\nexit 0\\n' > '{plugin_path}'\n"
                f"  chmod +x '{plugin_path}'\n"
                f"fi\n"
                f"exit 0\n"
            )
            apt_bin.chmod(apt_bin.stat().st_mode | stat.S_IEXEC)

            sudo_bin = bin_dir / "sudo"
            sudo_bin.write_text('#!/bin/bash\nexec "$@"\n')
            sudo_bin.chmod(sudo_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool gke-gcloud-auth-plugin",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("installed successfully", proc.stdout)
            logged = log_file.read_text()
            self.assertIn("apt-get install -y google-cloud-cli-gke-gcloud-auth-plugin", logged)

    def test_auto_install_bare_gcloud_installs_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            log_file = tmp_path / "calls.log"

            plugin_path = bin_dir / "gke-gcloud-auth-plugin"
            gcloud_bin = bin_dir / "gcloud"
            gcloud_bin.write_text(
                f"#!/bin/bash\n"
                f"printf 'gcloud %s\\n' \"$*\" >> '{log_file}'\n"
                f"if [ \"$1\" = \"components\" ] && [ \"$2\" = \"install\" ] && [ \"$3\" = \"gke-gcloud-auth-plugin\" ]; then\n"
                f"  printf '#!/bin/bash\\nexit 0\\n' > '{plugin_path}'\n"
                f"  chmod +x '{plugin_path}'\n"
                f"fi\n"
                f"exit 0\n"
            )
            gcloud_bin.chmod(gcloud_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool gke-gcloud-auth-plugin",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("installed successfully", proc.stdout)
            logged = log_file.read_text()
            self.assertIn("gcloud components install gke-gcloud-auth-plugin -q", logged)

    def test_auto_install_go_via_brew(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            log_file = tmp_path / "calls.log"

            go_path = bin_dir / "go"
            brew_bin = bin_dir / "brew"
            brew_bin.write_text(
                f"#!/bin/bash\n"
                f"printf 'brew %s\\n' \"$*\" >> '{log_file}'\n"
                f"if [ \"$1\" = \"install\" ] && [ \"$2\" = \"go\" ]; then\n"
                f"  printf '#!/bin/bash\\nexit 0\\n' > '{go_path}'\n"
                f"  chmod +x '{go_path}'\n"
                f"fi\n"
                f"exit 0\n"
            )
            brew_bin.chmod(brew_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool go",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("installed successfully", proc.stdout)
            logged = log_file.read_text()
            self.assertIn("brew install go", logged)

    def test_auto_install_go_via_apt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)
            log_file = tmp_path / "calls.log"

            go_path = bin_dir / "go"
            apt_bin = bin_dir / "apt-get"
            apt_bin.write_text(
                f"#!/bin/bash\n"
                f"printf 'apt-get %s\\n' \"$*\" >> '{log_file}'\n"
                f"if [ \"$1\" = \"install\" ] && [ \"$2\" = \"-y\" ] && [ \"$3\" = \"golang-go\" ]; then\n"
                f"  printf '#!/bin/bash\\nexit 0\\n' > '{go_path}'\n"
                f"  chmod +x '{go_path}'\n"
                f"fi\n"
                f"exit 0\n"
            )
            apt_bin.chmod(apt_bin.stat().st_mode | stat.S_IEXEC)

            sudo_bin = bin_dir / "sudo"
            sudo_bin.write_text('#!/bin/bash\nexec "$@"\n')
            sudo_bin.chmod(sudo_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool go",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertEqual(proc.returncode, 0, f"Failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("installed successfully", proc.stdout)
            logged = log_file.read_text()
            self.assertIn("apt-get install -y golang-go", logged)

    def test_auto_install_fails_when_tool_remains_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(tmp_path)

            gcloud_bin = bin_dir / "gcloud"
            gcloud_bin.write_text("#!/bin/bash\nexit 0\n")
            gcloud_bin.chmod(gcloud_bin.stat().st_mode | stat.S_IEXEC)

            proc = self._run_func(
                "PARAM_NON_INTERACTIVE=true auto_install_tool gke-gcloud-auth-plugin",
                bin_dir=str(bin_dir),
                strict_path=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Tool 'gke-gcloud-auth-plugin' is still missing", proc.stderr + proc.stdout)


# How the error banner names the log's tee when that is the command it blames.
_TEE_NAMED_IN_BANNER = '): tee "'


class RunLifecycleApplyTrapTest(unittest.TestCase):
    """Verifies that run_lifecycle_apply does not trigger duplicate ERR traps or
    misleading 'tee' error banners when lifecycle.sh fails (#1298)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp_path = pathlib.Path(tmp.name)
        self._empty_install_env = self._tmp_path / "install.env"
        self._empty_install_env.write_text("")
        # Where _run_func sends the report: a file of this test.
        self._report_file = self._tmp_path / "report.json"

    def _run_func(self, func_call, cwd=None):
        setup = f"""
source "{_INSTALLER_COMMON}"
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
{func_call}
"""
        overrides = {
            "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
            "KUBE_AGENTS_INSTALL_REPORT_FILE": str(self._report_file),
        }
        full_env = get_isolated_test_env(overrides=overrides)
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(cwd or _REPO_ROOT),
        )

    def test_failed_apply_reports_only_command_and_not_tee(self):
        repo_dir = self._tmp_path / "mock-repo"
        compose_dir = repo_dir / "terraform" / "examples" / "full-install"
        compose_dir.mkdir(parents=True)
        lifecycle_sh = compose_dir / "lifecycle.sh"
        lifecycle_sh.write_text("#!/bin/bash\necho 'Terraform error' >&2\nexit 1\n")
        lifecycle_sh.chmod(0o755)

        log_file = self._tmp_path / "provision.log"
        proc = self._run_func(f'run_lifecycle_apply "{repo_dir}" "{log_file}"')

        self.assertNotEqual(proc.returncode, 0)
        # on_error names the frame that called it: install.sh itself, in the
        # dispatcher, since the failure is reported from there.
        self.assertIn(f"Error encountered at {_INSTALL_SH}:", proc.stderr)
        self.assertIn(" in handle_pipeline_status (exit code 1): ", proc.stderr)
        self.assertIn("./lifecycle.sh apply -auto-approve -input=false", proc.stderr)
        self.assertNotIn('tee "$log_file"', proc.stderr)
        self.assertNotIn("tee ", proc.stderr)

    def test_only_an_explicit_gvisor_off_confirms_the_pool_destroy(self):
        # guard_gvisor_pool_teardown reads KUBEAGENTS_ALLOW_NODE_POOL_DESTROY.
        # An explicit --enable-gvisor=false or "No" at the interview's prompt
        # (both set PARAM_ENABLE_GVISOR_EXPLICIT) confirms it; ENABLE_GVISOR=false
        # from install.env alone does not (#5824).
        repo_dir = self._tmp_path / "mock-repo"
        compose_dir = repo_dir / "terraform" / "examples" / "full-install"
        compose_dir.mkdir(parents=True)
        lifecycle_sh = compose_dir / "lifecycle.sh"
        lifecycle_sh.write_text('#!/bin/bash\necho "ALLOW=${KUBEAGENTS_ALLOW_NODE_POOL_DESTROY:-unset}"\n')
        lifecycle_sh.chmod(0o755)
        log_file = self._tmp_path / "provision.log"
        cases = (
            ("export ENABLE_GVISOR=false; PARAM_ENABLE_GVISOR_EXPLICIT=true", "ALLOW=true"),
            ("export ENABLE_GVISOR=false", "ALLOW=unset"),
            ("export ENABLE_GVISOR=true; PARAM_ENABLE_GVISOR_EXPLICIT=true", "ALLOW=unset"),
        )
        for setup, want in cases:
            with self.subTest(setup=setup):
                proc = self._run_func(
                    f'unset KUBEAGENTS_ALLOW_NODE_POOL_DESTROY; {setup}; run_lifecycle_apply "{repo_dir}" "{log_file}"')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(want, log_file.read_text())

    def test_the_interviews_no_marks_gvisor_explicit(self):
        text = _INSTALL_SH.read_text()
        start = text.index('prompt_menu "$gvisor_prompt" "${gvisor_yes} (Default)"')
        yes_default = text[start:]
        yes_default = yes_default[: yes_default.index("    else\n")]
        self.assertIn('enable_gvisor="false"', yes_default)
        self.assertIn('PARAM_ENABLE_GVISOR_EXPLICIT="true"', yes_default)
        # No as the default (install.env already false), kept at the prompt:
        # the operator affirmed it, so it confirms the destroy too.
        no_default = text[text.index('prompt_menu "$gvisor_prompt" "${gvisor_no} (Default)"'):]
        no_default = no_default[: no_default.index("    fi\n")]
        self.assertIn("else", no_default)
        self.assertIn('PARAM_ENABLE_GVISOR_EXPLICIT="true"', no_default[no_default.index("else"):])

    def test_the_enable_gvisor_flag_marks_the_choice_explicit(self):
        for flag, want in (("--enable-gvisor=false", "M=[true]"), ("--enable-gvisor=true", "M=[true]")):
            with self.subTest(flag=flag):
                proc = self._run_func(f'parse_args {flag}; echo "M=[${{PARAM_ENABLE_GVISOR_EXPLICIT:-}}]"')
                self.assertIn(want, proc.stdout, proc.stderr)
        proc = self._run_func('parse_args; echo "M=[${PARAM_ENABLE_GVISOR_EXPLICIT:-}]"')
        self.assertIn("M=[]", proc.stdout, proc.stderr)

    def test_the_control_panel_reads_gvisor_from_the_live_install(self):
        text = _INSTALL_SH.read_text()
        panel = text[text.index("run_menu_system() {"):]
        panel = panel[: panel.index("\n}\n")]
        self.assertIn('enable_gvisor="$(resolve_existing_install_gvisor "$project_id" "$cluster_name" "$region")"', panel)
        self.assertNotIn("${ENABLE_GVISOR:-false}", panel)

    def test_successful_apply_writes_log_file_and_succeeds(self):
        repo_dir = self._tmp_path / "mock-repo"
        compose_dir = repo_dir / "terraform" / "examples" / "full-install"
        compose_dir.mkdir(parents=True)
        lifecycle_sh = compose_dir / "lifecycle.sh"
        lifecycle_sh.write_text("#!/bin/bash\necho 'Apply complete'\nexit 0\n")
        lifecycle_sh.chmod(0o755)

        log_file = self._tmp_path / "provision.log"
        proc = self._run_func(f'run_lifecycle_apply "{repo_dir}" "{log_file}"')

        self.assertEqual(proc.returncode, 0, f"Stderr: {proc.stderr}")
        self.assertTrue(log_file.exists())
        self.assertIn("Apply complete", log_file.read_text())

    def _wait_for(self, condition, what, proc):
        deadline = time.monotonic() + _INSTALLER_RUN_TIMEOUT_SECONDS
        while not condition():
            # A run that ended cannot meet the condition later: say so at once.
            if proc.poll() is not None and not condition():
                raise AssertionError(f"{what}: the run ended with {proc.returncode} first")
            if time.monotonic() > deadline:
                os.killpg(proc.pid, signal.SIGKILL)
                raise AssertionError(f"{what} within {_INSTALLER_RUN_TIMEOUT_SECONDS}s")
            time.sleep(0.05)

    def test_one_ctrl_c_lets_the_apply_shut_down_and_log_it(self):
        """Ctrl-C reaches every process in the foreground group. The tee that
        copies the apply to the log must outlive it, or the next line
        lifecycle.sh prints meets a closed pipe and SIGPIPE ends the apply
        before Terraform has saved state and released the lock (#6902).

        The stub lifecycle.sh stands in for that shutdown: it holds a lock
        file, traps INT, and after the signal prints, removes the lock and
        prints again. It writes nothing after the signal until the test lets
        it, so on a tee that dies of SIGINT the pipe is closed by then."""
        repo_dir = self._tmp_path / "mock-repo"
        compose_dir = repo_dir / "terraform" / "examples" / "full-install"
        compose_dir.mkdir(parents=True)
        lock = self._tmp_path / "state.lock"
        trapped = self._tmp_path / "trapped"
        release = self._tmp_path / "release"
        wait_fifo = self._tmp_path / "wait.fifo"
        lifecycle_sh = compose_dir / "lifecycle.sh"
        # Wait for SIGINT via a shell-builtin `read` on a self-opened FIFO
        # rather than a foreground `sleep` loop: while bash waits for an
        # external child (`sleep`), it runs the `INT` trap only if the child
        # reports `WIFSIGNALED` with `SIGINT`, so a signal arriving as `sleep`
        # exits normally with status 0 is discarded under load (#7512).
        lifecycle_sh.write_text(f"""#!/bin/bash
interrupted=""
trap 'interrupted=1' INT
mkfifo "{wait_fifo}"
exec 3<>"{wait_fifo}"
: > "{lock}"
echo "apply started"
while [ -z "$interrupted" ]; do read -r -t 1 <&3 || true; done
: > "{trapped}"
while [ ! -e "{release}" ]; do sleep 0.1; done
echo "Interrupt received. Gracefully shutting down..."
rm -f "{lock}"
echo "state saved, lock released"
exit 1
""")
        lifecycle_sh.chmod(0o755)
        log_file = self._tmp_path / "provision.log"
        script = f"""
source "{_INSTALLER_COMMON}"
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
run_lifecycle_apply "{repo_dir}" "{log_file}"
"""
        env = get_isolated_test_env(overrides={
            "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
            "KUBE_AGENTS_INSTALL_REPORT_FILE": str(self._report_file),
        })
        out_path = self._tmp_path / "stdout"
        err_path = self._tmp_path / "stderr"
        with open(out_path, "w") as out, open(err_path, "w") as err:
            # A process group of its own, so the signal reaches what a
            # terminal's Ctrl-C reaches and not the test runner. SIGINT at its
            # default: a runner started with it ignored (a `&` job of a
            # non-interactive shell) would hand that on, and nothing here
            # would then see the signal.
            proc = subprocess.Popen(
                ["bash", "-c", script], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                env=env, cwd=str(_REPO_ROOT), start_new_session=True,
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
            )
            try:
                self._wait_for(
                    lambda: log_file.exists() and "apply started" in log_file.read_text(),
                    "the apply's first line never reached the log", proc)
                os.killpg(proc.pid, signal.SIGINT)
                self._wait_for(trapped.exists, "the stub never saw SIGINT", proc)
                # Only how surely an unfixed tee is gone before the stub's next
                # write depends on this pause; a tee that ignores SIGINT is
                # there however long it is.
                time.sleep(0.5)
                release.write_text("")
                returncode = proc.wait(timeout=_INSTALLER_RUN_TIMEOUT_SECONDS)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
        log = log_file.read_text()
        stderr = err_path.read_text()
        self.assertFalse(lock.exists(), f"the apply died holding the lock; log:\n{log}\nstderr:\n{stderr}")
        self.assertIn("Gracefully shutting down", log)
        self.assertIn("state saved, lock released", log)
        self.assertIn("state saved, lock released", out_path.read_text())
        # The interrupted apply is reported as the failed command, as any
        # other apply that exits non-zero is.
        self.assertEqual(returncode, 1, stderr)
        self.assertIn("(exit code 1): ./lifecycle.sh apply -auto-approve -input=false", stderr)
        self.assertNotIn(_TEE_NAMED_IN_BANNER, stderr)

    def test_a_failure_inside_a_sourced_library_names_its_file_and_function(self):
        """The abort banner points at the frame that failed.

        $LINENO counts from the top of whichever file the failing command sat
        in. Printed alone, a failure inside a sourced helper read as a line of
        install.sh, where that line is unrelated code (#1798). The banner now
        carries the file and the function; the JSON report is unchanged and
        still records the status alone.
        """
        lib = self._tmp_path / "helper_lib.sh"
        lib.write_text("library_probe() {\n  false\n}\n")
        report_file = self._report_file
        proc = self._run_func(f'source "{lib}"\nlibrary_probe\necho "NOT_REACHED"')

        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertNotIn("NOT_REACHED", proc.stdout)
        self.assertIn(f"Error encountered at {lib}:", proc.stderr)
        self.assertIn(" in library_probe (exit code 1): false", proc.stderr)
        # The report the handler wrote on the way out.
        self.assertTrue(report_file.exists(), proc.stderr)
        report = json.loads(report_file.read_text())
        self.assertEqual(report["status"], "FAILED")
        for absent in ("message", "line", "line_no", "command", "function", "source_file"):
            self.assertNotIn(absent, report)
        for value in report.values():
            self.assertNotIn("library_probe", str(value))
            self.assertNotIn("Error encountered", str(value))

    def test_a_failure_in_a_piped_script_names_install_sh_not_bash(self):
        """The curl | bash entry has no file for bash to name a frame after.

        Read from stdin, BASH_SOURCE for this script's own frames is `main` on
        bash 5.2, `$0` on bash 5.3 (`bash`, or the path the shell was invoked
        by) and unset on bash 3.2. The banner names the script instead, so the
        line number has a file to belong to. Run through `bash` and through
        its absolute path, the two spellings 5.3 gives, and once from a
        directory holding an executable script named `bash`, which a lookup
        of `$0` in the working directory would mistake for the frame's file;
        the script prints the label the running bash gave, so the subtest
        says which arm of the fold it exercised (a 5.2 runner reaches only the
        `main` arm, a 5.3 host the `$0` arm; test_a_failure_in_a_script_run_
        from_a_file_keeps_the_files_path reaches the `$0` arm on every bash).
        """
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            'piped_step() {\n  echo "LABEL=${BASH_SOURCE[0]:-unset}"\n  false\n}\n'
            "piped_step\n"
        )
        decoy_dir = self._tmp_path / "cwd-with-a-script-named-bash"
        decoy_dir.mkdir()
        decoy = decoy_dir / "bash"
        decoy.write_text('#!/bin/sh\nexec /usr/bin/bash "$@"\n')
        decoy.chmod(0o755)
        for shell, cwd in (("bash", _REPO_ROOT), (shutil.which("bash"), _REPO_ROOT), ("bash", decoy_dir)):
            with self.subTest(shell=shell, cwd=cwd.name):
                proc = subprocess.run(
                    [shell],
                    input=script,
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(
                        overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
                    ),
                    cwd=str(cwd),
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                label = re.search(r"^LABEL=(.*)$", proc.stdout, re.MULTILINE)
                self.assertIsNotNone(label, proc.stdout)
                # The label this bash gave the frame: one of the three the
                # fold reads, and never the file the banner must not name.
                self.assertIn(label.group(1), ("main", "unset", shell), label.group(1))
                self.assertIn("Error encountered at install.sh:", proc.stderr)
                self.assertIn(" in piped_step (exit code 1): false", proc.stderr)
                self.assertNotIn(" at bash:", proc.stderr)
                self.assertNotIn(f" at {shell}:", proc.stderr)
                self.assertNotIn(" at main:", proc.stderr)

    def test_a_failure_in_a_script_run_from_a_file_keeps_the_files_path(self):
        """A frame run from a file carries $0 in BASH_SOURCE on every bash,
        and that $0 is the script, not the shell: the banner keeps its path,
        which is the `$0` arm's other half and the one a 5.2 runner can
        reach. With and without a shebang, and by absolute path, `./` and
        bare name: none of those is what tells a script from the shell.
        """
        body = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            "file_step() {\n  false\n}\n"
            "file_step\n"
        )
        with_shebang = self._tmp_path / "driver.sh"
        with_shebang.write_text("#!/usr/bin/env bash\n" + body)
        without_shebang = self._tmp_path / "run.sh"
        without_shebang.write_text(body)
        for driver, spelling in (
            (with_shebang, str(with_shebang)),
            (without_shebang, str(without_shebang)),
            (with_shebang, f"./{with_shebang.name}"),
            (without_shebang, without_shebang.name),
        ):
            with self.subTest(spelling=spelling):
                proc = subprocess.run(
                    ["bash", spelling],
                    capture_output=True,
                    text=True,
                    env=get_isolated_test_env(
                        overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
                    ),
                    cwd=str(driver.parent),
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(f"Error encountered at {spelling}:", proc.stderr)
                self.assertIn(" in file_step (exit code 1): false", proc.stderr)
                self.assertNotIn(" at install.sh:", proc.stderr)

    def test_each_front_door_folds_the_same_frames(self):
        """The three handlers read the frame the same way: the fold from
        `local source_file=` to `esac` is one text apart from the script
        name each prints, and carries the `$0` arm bash 5.3 needs. A textual
        check, because which arm a run reaches depends on the bash it runs
        under (the piped-script test above says which it got).
        """
        folds = {}
        for path in _FRONT_DOORS:
            source = path.read_text()
            handler = source[source.index("\non_error() {") :]
            handler = handler[: handler.index("\n}\n")]
            fold = handler[handler.index("  local source_file=") :]
            fold = fold[: fold.index("  esac\n") + len("  esac\n")]
            folds[path.name] = re.sub(r"\$(?:INSTALL|UPGRADE|UNINSTALL)_SCRIPT_NAME", "$SCRIPT_NAME", fold)
        self.assertIn('    "$0")\n', folds["install.sh"])
        self.assertIn('    ""|main) source_file="$SCRIPT_NAME" ;;\n', folds["install.sh"])
        for name, fold in folds.items():
            with self.subTest(file=name):
                self.assertEqual(fold, folds["install.sh"])

    def test_a_handled_miss_inside_a_substitution_prints_no_banner_and_no_report(self):
        """A probe whose miss the caller handles is not an abort.

        `set -E` hands the ERR trap to the `$(...)`, and bash 3.2 fires it
        there before the caller's `if !` is consulted (#1798). The handler
        exits the subshell silently and leaves the verdict to the parent, which
        handles the miss: no banner, no report. bash 4.4 and 5.x never fire the
        inherited trap in this shape, so there this asserts the contract
        without exercising the check; the unhandled case below does.
        """
        report = self._report_file
        proc = self._run_func(
            "probe() { false; }\n"
            'step() { if ! x="$(probe)"; then echo "handled"; fi; }\n'
            "step\n"
            'echo "done"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("handled", proc.stdout)
        self.assertIn("done", proc.stdout)
        self.assertNotIn("Error encountered", proc.stderr)
        self.assertFalse(report.exists())

    def test_an_unhandled_failure_inside_a_substitution_prints_one_banner_from_the_parent(self):
        """A real failure inside a `$(...)` is reported once, by the parent.

        Every bash fires the inherited trap inside an unhandled substitution.
        The subshell's handler exits at the failing command rather than
        printing: command substitution does not inherit errexit, so a handler
        that merely returned would let the probe run on past its failure and
        hand the caller a clean exit. The parent's trap then fires at the
        assignment and prints the one banner.
        """
        report_file = self._report_file
        proc = self._run_func(
            'probe() { false; echo "NOT_REACHED_IN_PROBE"; }\n'
            'x="$(probe)"\n'
            'echo "NOT_REACHED x=[$x]"'
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertNotIn("NOT_REACHED", proc.stdout)
        self.assertEqual(proc.stderr.count("Error encountered"), 1, proc.stderr)
        self.assertIn(' in main (exit code 1): x="$(probe)"', proc.stderr)
        self.assertTrue(report_file.exists(), proc.stderr)
        report = json.loads(report_file.read_text())
        self.assertEqual(report["status"], "FAILED")

    def test_each_front_door_handler_exits_a_subshell_silently(self):
        """The three handlers share the rule, and apply it before they print."""
        check = 'if [ "${BASH_SUBSHELL:-0}" -gt 0 ]; then\n    exit "$exit_code"\n  fi'
        for path in _FRONT_DOORS:
            with self.subTest(file=path.name):
                source = path.read_text()
                handler = source[source.index("\non_error() {") :]
                handler = handler[: handler.index("\n}\n")]
                self.assertIn(check, handler)
                self.assertLess(handler.index(check), handler.index("echo -e"))

    def test_pipeline_status_handles_empty_array_safely_under_set_u(self):
        source = _INSTALL_SH.read_text()
        self.assertIn(
            'handle_pipeline_status "./lifecycle.sh apply -auto-approve -input=false" "$log_file" ${ps[@]+"${ps[@]}"}',
            source,
        )
        self.assertNotIn(
            'handle_pipeline_status "./lifecycle.sh apply -auto-approve -input=false" "$log_file" "${ps[@]}"',
            source,
        )


class RunWithSpinnerAndRolloutTest(unittest.TestCase):
    """Verifies run_with_spinner, wait_for_rollout, and dry-run validation error propagation."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp_path = pathlib.Path(tmp.name)
        self._empty_install_env = self._tmp_path / "install.env"
        self._empty_install_env.write_text("")

    def _run_func(self, func_call, env=None, cwd=None, bin_dir=None):
        setup = f"""
source "{_INSTALLER_COMMON}"
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
{func_call}
"""
        overrides = {
            "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
            "KUBE_AGENTS_INSTALL_REPORT_FILE": str(self._tmp_path / "report.json"),
        }
        overrides.update(env or {})
        full_env = get_isolated_test_env(overrides=overrides, bin_dir=bin_dir)
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(cwd or _REPO_ROOT),
        )

    def test_run_with_spinner_non_tty_streams_output_and_returns_zero(self):
        log_file = self._tmp_path / "test.log"
        script = f"""
mock_cmd() {{
  echo "streamed line 1"
  echo "streamed line 2"
  return 0
}}
run_with_spinner "Step A" "{log_file}" mock_cmd
"""
        proc = self._run_func(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Step A...", proc.stdout)
        self.assertIn("streamed line 1", proc.stdout)
        self.assertIn("streamed line 2", proc.stdout)
        self.assertTrue(log_file.exists())
        self.assertIn("streamed line 1\nstreamed line 2", log_file.read_text())

    def test_run_with_spinner_non_tty_propagates_nonzero_exit_code_and_log(self):
        log_file = self._tmp_path / "test.log"
        script = f"""
mock_failing_cmd() {{
  echo "failing message" >&2
  return 42
}}
rc=0
run_with_spinner "Step B" "{log_file}" mock_failing_cmd || rc=$?
echo "RC=$rc"
"""
        proc = self._run_func(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=42", proc.stdout)
        self.assertTrue(log_file.exists())
        self.assertIn("failing message", log_file.read_text())

    def test_wait_for_rollout_succeeds_when_kubectl_succeeds(self):
        bin_dir = self._tmp_path / "bin"
        bin_dir.mkdir(parents=True)
        kubectl = bin_dir / "kubectl"
        kubectl.write_text("#!/bin/bash\necho 'deployment successfully rolled out'\nexit 0\n")
        kubectl.chmod(0o755)

        script = 'rc=0; wait_for_rollout test-dep test-ns 5 || rc=$?; echo "RC=$rc"'
        proc = self._run_func(script, bin_dir=str(bin_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=0", proc.stdout)
        self.assertIn("test-dep rolled out in", proc.stdout)

    def test_wait_for_rollout_fails_and_echoes_tail_when_kubectl_fails(self):
        bin_dir = self._tmp_path / "bin"
        bin_dir.mkdir(parents=True)
        kubectl = bin_dir / "kubectl"
        kubectl.write_text("#!/bin/bash\necho 'error: deadline exceeded' >&2\nexit 1\n")
        kubectl.chmod(0o755)

        script = 'rc=0; wait_for_rollout test-dep test-ns 5 || rc=$?; echo "RC=$rc"'
        proc = self._run_func(script, bin_dir=str(bin_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=1", proc.stdout)
        self.assertIn("error: deadline exceeded", proc.stdout + proc.stderr)

    def test_dry_run_validation_fails_fast_when_terraform_init_fails(self):
        bin_dir = self._tmp_path / "bin"
        bin_dir.mkdir(parents=True)
        terraform = bin_dir / "terraform"
        counter = self._tmp_path / "validate_counter.txt"
        terraform.write_text(f"""#!/bin/bash
if [ "$1" = "init" ]; then
  echo "init failed" >&2
  exit 2
fi
if [ "$1" = "validate" ]; then
  echo "called" >> "{counter}"
  exit 0
fi
exit 0
""")
        terraform.chmod(0o755)

        # No local definition of validate_tf_config: install.sh defines it at file
        # scope, so _run_func sources the real one. Redeclaring it here would assert
        # that this file's copy short-circuits, which is true of any string and
        # stays green when install.sh's own chaining is removed.
        script = f"""
tf_log="{self._tmp_path}/tf.log"
rc=0
run_with_spinner "Validating Terraform configuration" "$tf_log" validate_tf_config || rc=$?
echo "RC=$rc"
"""
        proc = self._run_func(script, bin_dir=str(bin_dir))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RC=2", proc.stdout)
        self.assertFalse(counter.exists(), "terraform validate must not be invoked if terraform init fails")

    def test_rollout_warning_reports_measured_elapsed_not_the_timeout_constant(self):
        """The warning carries how long the wait actually ran, never the budget.

        Naming ROLLOUT_TIMEOUT_SECS asserted 300s even when the rollout failed in
        three; ROLLOUT_ELAPSED_SECS is measured by wait_for_rollout, so a fast
        ProgressDeadlineExceeded reads differently from an exhausted budget.
        """
        source = _INSTALL_SH.read_text()
        self.assertIn('print_warning "$deployment did not report ready (after ${ROLLOUT_ELAPSED_SECS}s)."', source)
        self.assertIn("ROLLOUT_ELAPSED_SECS=$((SECONDS - started))", source)
        self.assertNotIn('print_warning "$deployment did not report ready within ${ROLLOUT_TIMEOUT_SECS}s."', source)


class DryRunClearsStaleImportOverridesTest(unittest.TestCase):
    """The dry run's bare `terraform validate` and `terraform plan` read the
    composition directly, in the checkout acquire_source_repo reuses from run
    to run, so a lifecycle.sh import killed by a signal its EXIT trap cannot see
    would otherwise hand them the two override files it writes around an
    import. install.sh clears them first, through lifecycle.sh's own
    drop_override, so the file names have one home."""

    # What lifecycle.sh writes around an import and removes afterwards: the helm
    # provider placeholder beside the composition, and the scope resolver pin
    # inside that module's directory.
    _PROVIDER_OVERRIDE = "providers_lifecycle_override.tf"
    _SCOPE_OVERRIDE = "scope_resolver_lifecycle_override.tf"
    _SCOPE_RESOLVER_SOURCE_RE = re.compile(r'module "scope_resolver" \{\s*source\s*=\s*"([^"]+)"')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp_path = pathlib.Path(tmp.name)
        self._empty_install_env = self._tmp_path / "install.env"
        self._empty_install_env.write_text("")

    def _scratch_composition(self):
        """A copy of lifecycle.sh in a tree shaped like the checkout's, so the
        stale files are planted in a scratch module directory and never in the
        checkout's."""
        full_install = _REPO_ROOT / "terraform" / "examples" / "full-install"
        comp = self._tmp_path / "terraform" / "examples" / "full-install"
        comp.mkdir(parents=True)
        shutil.copy(full_install / "lifecycle.sh", comp / "lifecycle.sh")
        shutil.copy(_REPO_ROOT / "install.defaults.env", self._tmp_path / "install.defaults.env")
        helpers = self._tmp_path / "scripts" / "installer"
        helpers.mkdir(parents=True)
        shutil.copy(_REPO_ROOT / "scripts" / "installer" / "gke_dns_endpoint.sh", helpers)
        match = self._SCOPE_RESOLVER_SOURCE_RE.search((full_install / "main.tf").read_text())
        assert match, "main.tf no longer sources a scope_resolver module"
        module_dir = (comp / match.group(1)).resolve()
        module_dir.mkdir(parents=True)
        return comp, comp / self._PROVIDER_OVERRIDE, module_dir / self._SCOPE_OVERRIDE

    def _run_in(self, comp, body):
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
cd "{comp}"
{body}
"""
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        return _run_installer_bash(setup, get_isolated_test_env(overrides=overrides), cwd=comp)

    def test_the_function_removes_both_stale_overrides_and_leaves_the_caller_as_it_was(self):
        comp, provider_override, scope_override = self._scratch_composition()
        provider_override.write_text('provider "helm" {}\n')
        scope_override.write_text('output "members" { value = {} }\n')

        proc = self._run_in(comp, 'drop_stale_import_overrides; echo "pwd=$(pwd)"; echo "unset=${NOT_SET_ANYWHERE:-still-lenient}"')

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(provider_override.exists(), "the provider override survived")
        self.assertFalse(scope_override.exists(), "the scope override survived")
        # The engine's `cd` and `set -u` stayed inside the subshell.
        self.assertIn(f"pwd={comp}", proc.stdout)
        self.assertIn("unset=still-lenient", proc.stdout)

    def test_the_function_is_quiet_with_nothing_to_remove(self):
        comp, provider_override, scope_override = self._scratch_composition()
        captured = self._tmp_path / "function-stderr.txt"
        proc = self._run_in(comp, f'drop_stale_import_overrides 2>"{captured}"; echo "rc=$?"')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("rc=0", proc.stdout)
        self.assertEqual(captured.read_text(), "")

    def test_the_dry_run_clears_them_before_its_validate_and_its_plan_and_names_neither_file(self):
        text = _INSTALL_SH.read_text()
        dry_run = text.index('if [ "$PARAM_DRY_RUN" = "true" ]; then\n    # A real resource preview')
        cd_into = text.index('cd "$(tf_compose_dir "$repo_dir")"', dry_run)
        drop = text.index("drop_stale_import_overrides\n", dry_run)
        validate = text.index('run_with_spinner "Validating Terraform configuration" "$tf_log" validate_tf_config', dry_run)
        plan = text.index("terraform plan -input=false -lock=false", dry_run)
        self.assertLess(dry_run, cd_into)
        self.assertLess(cd_into, drop)
        self.assertLess(drop, validate)
        self.assertLess(validate, plan)
        # One home for the names: a rename in lifecycle.sh reaches the dry run
        # through drop_override, not through a second copy here.
        self.assertNotIn(self._PROVIDER_OVERRIDE, text)
        self.assertNotIn(self._SCOPE_OVERRIDE, text)


class ChatSubscriptionDerivationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._empty_install_env = pathlib.Path(tmp.name) / "install.env"
        self._empty_install_env.write_text("")

    def _run_install_func(self, func_call, env=None):
        setup = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
source_provisioning_helpers . >/dev/null
{func_call}
"""
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        overrides.update(env or {})
        full_env = get_isolated_test_env(overrides=overrides)
        return subprocess.run(
            ["bash", "-c", setup],
            capture_output=True,
            text=True,
            env=full_env,
            cwd=str(_REPO_ROOT),
        )

    def test_default_topic_derives_default_subscription(self):
        proc = self._run_install_func('echo "SUB=$(derive_chat_sub_name)"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=platform-agent-chat-events-sub", proc.stdout)

    def test_custom_topic_derives_matching_subscription(self):
        proc = self._run_install_func('echo "SUB=$(derive_chat_sub_name "my-custom-topic")"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=my-custom-topic-sub", proc.stdout)

    def test_custom_topic_with_empty_sub_derives(self):
        proc = self._run_install_func(
            'echo "SUB=$(derive_chat_sub_name "my-custom-topic" "")"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=my-custom-topic-sub", proc.stdout)

    def test_custom_topic_with_explicit_default_sub_is_preserved(self):
        proc = self._run_install_func(
            'echo "SUB=$(derive_chat_sub_name "my-custom-topic" "platform-agent-chat-events-sub")"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=platform-agent-chat-events-sub", proc.stdout)

    def test_explicit_custom_subscription_wins(self):
        proc = self._run_install_func(
            'echo "SUB=$(derive_chat_sub_name "my-custom-topic" "explicit-sub-name")"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=explicit-sub-name", proc.stdout)

    def test_custom_topic_ignores_ambient_chat_sub_name_when_not_passed(self):
        proc = self._run_install_func(
            'echo "SUB=$(derive_chat_sub_name "my-custom-topic")"',
            env={"CHAT_SUB_NAME": "stale-env-sub"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=my-custom-topic-sub", proc.stdout)

    def test_parse_args_supports_chat_sub_name_flag(self):
        proc = self._run_install_func(
            'parse_args --chat-sub-name=custom-sub; echo "SUB=$PARAM_CHAT_SUB_NAME"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=custom-sub", proc.stdout)

    def test_resolve_shared_defaults_leaves_chat_sub_name_empty_when_unset(self):
        proc = self._run_install_func(
            'PARAM_CHAT_TOPIC_NAME="custom-events"; resolve_shared_defaults; echo "SUB=${PARAM_CHAT_SUB_NAME:-EMPTY}"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=EMPTY", proc.stdout)

    def test_resolve_shared_defaults_starts_the_gitops_interview_as_not_declined(self):
        """main's step 8 reads GITOPS_INTERVIEW_DECLINED under `set -u`, and
        only the forge menu's no-repository answer sets it. The initializer
        in resolve_shared_defaults is what every other interactive install
        relies on to reach step 8 at all."""
        proc = self._run_install_func(
            'unset GITOPS_INTERVIEW_DECLINED; resolve_shared_defaults; echo "DECLINED=$GITOPS_INTERVIEW_DECLINED"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DECLINED=false", proc.stdout)

    def test_resolve_shared_defaults_preserves_explicit_chat_sub_name(self):
        proc = self._run_install_func(
            'PARAM_CHAT_TOPIC_NAME="custom-events"; PARAM_CHAT_SUB_NAME="my-sub"; resolve_shared_defaults; echo "SUB=$PARAM_CHAT_SUB_NAME"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SUB=my-sub", proc.stdout)

    def test_prompt_google_chat_settings_rederives_when_flag_unset(self):
        body = pathlib.Path(_INSTALL_SH).read_text().split("_prompt_google_chat_settings() {")[1].split('case "$chat_choice" in')[0].strip()
        proc = self._run_install_func(f"""
prompt_read() {{
  local prompt="$1" var="$2" default_val="${{3:-}}"
  if [ "$var" = "chat_topic_name" ]; then
    eval "$var=\\"operator-custom-topic\\""
  else
    eval "$var=\\"$default_val\\""
  fi
}}
allowed_users="" allowed_users_hint="" chat_topic_name="platform-agent-chat-events" chat_sub_name="" PARAM_CHAT_SUB_NAME="" google_chat_home_channel=""
_prompt_google_chat_settings() {{
{body}
_prompt_google_chat_settings
echo "DERIVED_SUB=$chat_sub_name"
""")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DERIVED_SUB=operator-custom-topic-sub", proc.stdout)

    def test_prompt_google_chat_settings_preserves_explicit_flag(self):
        body = pathlib.Path(_INSTALL_SH).read_text().split("_prompt_google_chat_settings() {")[1].split('case "$chat_choice" in')[0].strip()
        proc = self._run_install_func(f"""
prompt_read() {{
  local prompt="$1" var="$2" default_val="${{3:-}}"
  if [ "$var" = "chat_topic_name" ]; then
    eval "$var=\\"operator-custom-topic\\""
  else
    eval "$var=\\"$default_val\\""
  fi
}}
gcloud() {{ return 1; }}
allowed_users="" allowed_users_hint="" chat_topic_name="platform-agent-chat-events" chat_sub_name="pinned-sub" PARAM_CHAT_SUB_NAME="pinned-sub" google_chat_home_channel="" project_id="p" cluster_name="c"
_prompt_google_chat_settings() {{
{body}
_prompt_google_chat_settings
echo "DERIVED_SUB=$chat_sub_name"
""")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DERIVED_SUB=pinned-sub", proc.stdout)

    def test_prompt_google_chat_settings_rederives_when_param_is_recorded_default(self):
        body = pathlib.Path(_INSTALL_SH).read_text().split("_prompt_google_chat_settings() {")[1].split('case "$chat_choice" in')[0].strip()
        proc = self._run_install_func(f"""
prompt_read() {{
  local prompt="$1" var="$2" default_val="${{3:-}}"
  if [ "$var" = "chat_topic_name" ]; then
    eval "$var=\\"operator-custom-topic\\""
  else
    eval "$var=\\"$default_val\\""
  fi
}}
gcloud() {{ return 1; }}
allowed_users="" allowed_users_hint="" chat_topic_name="platform-agent-chat-events" chat_sub_name="platform-agent-chat-events-sub" PARAM_CHAT_SUB_NAME="platform-agent-chat-events-sub" google_chat_home_channel="" project_id="p" cluster_name="c"
_prompt_google_chat_settings() {{
{body}
_prompt_google_chat_settings
echo "DERIVED_SUB=$chat_sub_name"
""")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DERIVED_SUB=operator-custom-topic-sub", proc.stdout)

    def test_prompt_google_chat_settings_recovers_state_subscription(self):
        body = pathlib.Path(_INSTALL_SH).read_text().split("_prompt_google_chat_settings() {")[1].split('case "$chat_choice" in')[0].strip()
        proc = self._run_install_func(f"""
prompt_read() {{
  local prompt="$1" var="$2" default_val="${{3:-}}"
  if [ "$var" = "chat_topic_name" ]; then
    eval "$var=\\"operator-custom-topic\\""
  else
    eval "$var=\\"$default_val\\""
  fi
}}
tf_state_chat_subscription_name() {{
  echo "legacy-managed-sub"
}}
allowed_users="" allowed_users_hint="" chat_topic_name="platform-agent-chat-events" chat_sub_name="" PARAM_CHAT_SUB_NAME="" google_chat_home_channel="" project_id="p" cluster_name="c"
_prompt_google_chat_settings() {{
{body}
_prompt_google_chat_settings
echo "DERIVED_SUB=$chat_sub_name"
""")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DERIVED_SUB=legacy-managed-sub", proc.stdout)


class PtyChildTestMixin:
    """Shared plumbing for a test that forks a child under a controlling terminal.

    The parent drains the pty for the child's life (a child that writes more
    than the pty buffers blocks otherwise), kills the child's whole group and
    reaps it on cleanup, and reads the child's outcome from a file it writes,
    since the pty carries the child's screen, not its result.
    """

    _READY_TIMEOUT_SECS = 30
    _POLL_INTERVAL_SECS = 0.1

    def _watch_pty_child(self, pid, fd):
        drain = threading.Thread(target=self._drain, args=(fd,), daemon=True)
        drain.start()
        self.addCleanup(self._cleanup_pty, pid)

    @staticmethod
    def _drain(fd):
        """Read the pty until the child's side closes, then close the descriptor.

        Only this thread closes the descriptor. If the cleanup closes it, its
        number is free while this thread can still be between two reads. On a
        loaded runner the scheduler can hold this thread there until a later
        test runs. This thread's next read then takes bytes from the file that
        the later test opened with the same number. For install.sh it takes all
        of them, and the later test's read_text() returns an empty string.
        """
        while True:
            try:
                if not os.read(fd, 4096):
                    break
            except OSError:
                break
        try:
            os.close(fd)
        except OSError:
            pass

    @staticmethod
    def _cleanup_pty(pid):
        for killer in (lambda: os.killpg(os.getpgid(pid), signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
            try:
                killer()
            except OSError:
                pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass

    def _await_file(self, path, what):
        deadline = time.monotonic() + self._READY_TIMEOUT_SECS
        while time.monotonic() < deadline:
            if path.exists() and path.read_text().strip():
                return path.read_text().strip()
            time.sleep(self._POLL_INTERVAL_SECS)
        self.fail(f"timed out after {self._READY_TIMEOUT_SECS}s waiting for {what} at {path}")


@unittest.skipUnless(hasattr(pty, "fork"), "the mixin under test forks a child under a pty")
class PtyChildDrainClosesThePtyTest(PtyChildTestMixin, unittest.TestCase):
    """The drain thread closes the pty descriptor, and the cleanup does not.

    This test holds the drain thread between two reads, as a loaded runner can,
    and runs the cleanup. The descriptor must still name the pty after the
    cleanup, so that no file a later test opens can get its number.
    """

    def test_a_drain_held_between_reads_keeps_the_pty_open_through_the_cleanup(self):
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - runs in the forked child
            try:
                os.write(pty.STDOUT_FILENO, b"ready\n")
                time.sleep(self._READY_TIMEOUT_SECS)
            finally:
                os._exit(0)
        held, release = threading.Event(), threading.Event()
        test_thread = threading.current_thread()
        drain_reads = []
        real_read = os.read

        def read(read_fd, size):
            # Holds the drain thread before its second read of the pty.
            if read_fd == fd and threading.current_thread() is not test_thread:
                drain_reads.append(threading.current_thread())
                if len(drain_reads) == 2:
                    held.set()
                    release.wait(self._READY_TIMEOUT_SECS)
            return real_read(read_fd, size)

        with mock.patch.object(os, "read", read):
            self._watch_pty_child(pid, fd)
            try:
                self.assertTrue(held.wait(self._READY_TIMEOUT_SECS), "the drain thread did not come back for a second read")
                self.doCleanups()
                try:
                    still_the_pty = stat.S_ISCHR(os.fstat(fd).st_mode)
                except OSError:
                    still_the_pty = False
            finally:
                release.set()
            drain_reads[0].join(self._READY_TIMEOUT_SECS)
        self.assertTrue(still_the_pty, "the cleanup closed the pty while the drain thread could still read it")
        self.assertFalse(drain_reads[0].is_alive(), "the drain thread did not stop after the child was gone")
        with self.assertRaises(OSError, msg="the drain thread left the pty open"):
            os.fstat(fd)


@unittest.skipUnless(hasattr(pty, "fork"), "run_with_spinner's terminal branch needs a pty")
class SpinnerTerminalBranchTest(PtyChildTestMixin, unittest.TestCase):
    """run_with_spinner on a real terminal, the branch no piped test reaches.

    Every other test in this file runs under a subprocess pipe, so `[ ! -t 1 ]`
    diverts it to the fallback and the spinner loop, the cursor calls, the
    background job and the interrupt traps never execute at all. On a terminal
    -- where an operator actually meets them -- they all do, so these drive one.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp_path = pathlib.Path(tmp.name)

    def _spawn_on_pty(self, script):
        """Run script under bash with a controlling terminal. Returns its pid."""
        env = get_isolated_test_env(
            overrides={"KUBE_AGENTS_INSTALL_REPORT_FILE": str(self._tmp_path / "report.json")}
        )
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(str(_REPO_ROOT))
                os.execvpe("bash", ["bash", "-c", script], env)
            finally:  # pragma: no cover - only on execvpe failure
                os._exit(127)
        # The spinner redraws continuously, so the pty buffer fills and the child
        # blocks on write unless someone is reading.
        self._watch_pty_child(pid, fd)
        return pid

    def test_the_spinner_loop_keeps_errexit_out_of_its_interruptible_commands(self):
        """The loop's forked children must not be able to fire the ERR trap.

        SIGINT from a terminal goes to the whole foreground group, so the loop's
        own `sleep` and the `tail | tr | cut` pipeline die of it and report 130.
        Unguarded under `set -Ee` that fires the global ERR trap at install.sh:96,
        and on_error exits before bash dispatches the pending INT trap -- so the
        interrupt handler never runs, the worker is orphaned, the cursor stays
        hidden, and a cancellation is written to the report as "FAILED".

        Asserted on the source. The behaviour needs a signal delivered inside a
        specific instruction window, which is measurable but not reliably
        reproducible in a unit test; see this PR's Live validation for the
        out-of-tree probe that measured it.
        """
        source = _INSTALL_SH.read_text()
        self.assertIn('sleep "$SPINNER_INTERVAL_SECS" || true', source)
        self.assertIn(
            '''status_line="$(tail -n 1 "$log_file" 2>/dev/null | tr -d '\\r' | cut -c1-"$status_width")" || status_line=""''',
            source,
        )

    def test_the_interrupt_traps_arm_before_the_job_they_reap_exists(self):
        """Arming after the `&` leaves the worker running with SIGINT at default here.

        In that window the shell dies on Ctrl-C while the worker -- which
        inherited SIG_IGN for SIGINT as a `&` child -- survives it with nothing
        left to reap it. The order is the fix, so the order is what is pinned.
        """
        source = _INSTALL_SH.read_text()
        arm = source.index("trap 'on_spinner_interrupt 130' INT")
        start = source.index('"$@" >"$log_file" 2>&1 &')
        assign = source.index("task_pid=$!")
        self.assertLess(arm, start, "the INT trap must be armed before the job is backgrounded")
        self.assertLess(start, assign)
        self.assertIn('if [ "$task_pid" -ne 0 ]; then', source)

    def test_terminal_branch_returns_the_wrapped_command_status(self):
        """The spinner branch must propagate the exit code, not the spinner's own."""
        log_file = self._tmp_path / "rc.log"
        rc_file = self._tmp_path / "rc.out"
        script = f"""
source "{_INSTALLER_COMMON}"
KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"
fail_with_42() {{ echo "the wrapped output"; return 42; }}
rc=0
run_with_spinner "working" "{log_file}" fail_with_42 || rc=$?
echo "$rc" > "{rc_file}"
"""
        self._spawn_on_pty(script)
        self.assertEqual("42", self._await_file(rc_file, "the wrapped command's exit status"))
        self.assertIn("the wrapped output", log_file.read_text())


def _env_without_ambient_drift_keys(overrides=None, asked_for=None):
    """get_isolated_test_env, minus the two keys the drift guards read.

    get_isolated_test_env starts from os.environ, so anything exported in the
    shell that runs pytest reaches the script under test. For most keys that
    is harmless. These two are the guards' own inputs: an exported
    ENABLE_DRIFT_DETECTOR arrives at parse_args indistinguishable from an
    operator's choice, and every assertion below about the unset default then
    turns on whose machine is running. Dropped unless the caller asked for
    them, in which case the caller's value is the point of the test.
    """
    return get_isolated_test_env(
        overrides=overrides,
        absent=("TF_VAR_enable_drift_pubsub",),
    )


class DomainScopedFlagsTest(unittest.TestCase):
    """The CLI surface issue #1540 defines.

    Three things are asserted here and nowhere else: that the legacy spellings
    are GONE rather than quietly still accepted, that every `--enable-*` toggle
    means the same thing bare as it does with `=true`, and that the flags which
    had no CLI at all before this reach the variables the install actually
    reads.
    """

    def _parse(self, args, body, contents="", env=None):
        """parse_args the given args, then run `body`, with an install.env.

        installer_common.sh is sourced too, in the order main() does it:
        source_provisioning_helpers runs at step 2, so every function reached
        below has is_truthy and the DEFAULT_* set by the time it runs.

        stdin is /dev/null for the reason _run_installer_bash gives, applied
        ahead of the need: the reader executes install.env, so a line of it
        that reads standard input would block a developer running this module
        from a shell while CI, whose fd 0 is already closed, stayed green. No
        QUOTING_SPELLINGS row does -- the two ending in `cat` are pipelines,
        where `cat` reads the pipe and gets EOF when the assignment exits --
        but a row that did would hang forty evaluations deep with nothing on
        screen.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text(contents)
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                f"parse_args {args}\n{body}\n"
            )
            overrides = {"KUBE_AGENTS_INSTALL_ENV": str(env_file)}
            overrides.update(env or {})
            return subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                env=_env_without_ambient_drift_keys(overrides, env),
                cwd=str(_REPO_ROOT),
            )

    # Every flag the issue removes, with no alias fallback. A rename that left
    # the old spelling working would pass every other test in this file.
    LEGACY_FLAGS = [
        "--project-id=p",
        "--region=r",
        "--cluster-name=c",
        "--cluster-mode=autopilot",
        "--gvisor=false",
        "--allowed-users=a@example.com",
        "--enable-web-ui",
        "--enable-web-ui=true",
        "--enable-webui",
        "--enable-webui=true",
        "--webui",
        "--webui=true",
    ]

    def test_every_legacy_flag_is_rejected(self):
        for flag in self.LEGACY_FLAGS:
            with self.subTest(flag=flag):
                proc = self._parse(flag, 'echo "REACHED"')
                self.assertNotIn("REACHED", proc.stdout)
                self.assertIn("Unknown parameter", proc.stdout + proc.stderr)

    # flag -> (PARAM variable, value to pass)
    RENAMED_FLAGS = {
        "--gcp-project-id": ("PARAM_PROJECT_ID", "my-project"),
        "--gcp-region": ("PARAM_REGION", "europe-west1"),
        "--gke-cluster-name": ("PARAM_CLUSTER_NAME", "my-cluster"),
        "--gke-cluster-mode": ("PARAM_CLUSTER_MODE", "standard"),
        "--agent-namespace": ("PARAM_AGENT_NAMESPACE", "my-namespace"),
        "--google-chat-allowed-users": ("PARAM_ALLOWED_USERS", "a@example.com"),
        "--slack-bot-token": ("PARAM_SLACK_BOT_TOKEN", "xoxb-1"),
        "--slack-app-token": ("PARAM_SLACK_APP_TOKEN", "xapp-1"),
        "--slack-allowed-users": ("PARAM_SLACK_ALLOWED_USERS", "U123,U456"),
        "--slack-home-channel": ("PARAM_SLACK_HOME_CHANNEL", "C01234567"),
        "--slack-home-channel-name": ("PARAM_SLACK_HOME_CHANNEL_NAME", "#gke-alerts"),
        "--slack-home-channel-policy": ("PARAM_SLACK_HOME_CHANNEL_POLICY", "manual"),
        "--google-chat-home-channel-policy": ("PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY", "manual"),
        "--scope-projects": ("PARAM_SCOPE_PROJECTS", "payments-prod,payments-staging"),
        "--scope-folders": ("PARAM_SCOPE_FOLDERS", "123456789012"),
        "--scope-organizations": ("PARAM_SCOPE_ORGANIZATIONS", "987654321098"),
        "--scope-shared-vpc-hosts": ("PARAM_SCOPE_SHARED_VPC_HOSTS", "shared-net-host"),
        "--scope-metrics-scopes": ("PARAM_SCOPE_METRICS_SCOPES", "observability-hub"),
        "--scope-max-projects": ("PARAM_SCOPE_MAX_PROJECTS", "250"),
        "--scope-exclude-projects": ("PARAM_SCOPE_EXCLUDE_PROJECTS", "*-sandbox"),
        "--scope-exclude-clusters": ("PARAM_SCOPE_EXCLUDE_CLUSTERS", "payments-staging/us-central1/scratch"),
        "--scoped-sa-pool-max-accounts": ("PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS", "50"),
    }

    def test_each_value_flag_reaches_its_variable(self):
        for flag, (var, value) in self.RENAMED_FLAGS.items():
            with self.subTest(flag=flag):
                proc = self._parse(f"{flag}={shlex.quote(value)}", f'echo "V=${var}"')
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn(f"V={value}", proc.stdout)

    TOGGLES = {
        "--enable-gvisor": "PARAM_ENABLE_GVISOR",
        "--enable-hermes-dashboard": "PARAM_ENABLE_WEBUI",
        "--enable-web-console": "PARAM_ENABLE_WEB_CONSOLE",
        "--enable-gke-backup-plan": "PARAM_ENABLE_GKE_BACKUP_PLAN",
        "--disallow-secrets-read": "PARAM_DISALLOW_SECRETS_READ",
        "--enable-pubsub-platform": "PARAM_ENABLE_PUBSUB_PLATFORM",
        "--enable-stockout-investigator": "PARAM_ENABLE_STOCKOUT_INVESTIGATOR",
        "--enable-drift-detector": "PARAM_ENABLE_DRIFT_DETECTOR",
        "--enable-google-chat": "PARAM_ENABLE_GOOGLE_CHAT",
        "--enable-slack": "PARAM_ENABLE_SLACK",
    }

    def test_bare_and_explicit_boolean_forms_agree(self):
        """`--flag` and `--flag=true` are the same answer, for every toggle.

        The old parser was inconsistent about this -- `--enable-gvisor` took only the
        `=` form, `--enable-google-chat` only the bare one -- so an automated
        caller had to know which was which per flag.
        """
        for flag, var in self.TOGGLES.items():
            with self.subTest(flag=flag):
                bare = self._parse(flag, f'echo "V=${var}"')
                self.assertEqual(bare.returncode, 0, bare.stderr + bare.stdout)
                self.assertIn("V=true", bare.stdout)

                explicit = self._parse(f"{flag}=true", f'echo "V=${var}"')
                self.assertEqual(explicit.returncode, 0, explicit.stderr + explicit.stdout)
                self.assertIn("V=true", explicit.stdout)

                off = self._parse(f"{flag}=false", f'echo "V=${var}"')
                self.assertEqual(off.returncode, 0, off.stderr + off.stdout)
                self.assertIn("V=false", off.stdout)

    def test_a_flag_still_beats_install_env_for_the_new_names(self):
        """The precedence install.defaults.env documents, on the renamed flags.

        parse_args runs after install.env is sourced, which is what makes this
        true; a seed added in the wrong place would silently invert it.
        """
        proc = self._parse(
            "--gcp-project-id=from-the-flag",
            'echo "P=$PARAM_PROJECT_ID"',
            contents="PROJECT_ID=from-the-file\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("P=from-the-flag", proc.stdout)

    def test_slack_settings_inherit_from_install_env(self):
        """A re-run that repeats no --slack-* flag keeps the recorded settings.

        Same contract the Google Chat seeds have: losing SLACK_ALLOWED_USERS on
        a silent re-run would widen the allowlist to the whole workspace rather
        than merely dropping a setting.
        """
        proc = self._parse(
            "--enable-slack",
            'echo "T=$PARAM_SLACK_BOT_TOKEN U=$PARAM_SLACK_ALLOWED_USERS"',
            contents="SLACK_BOT_TOKEN=xoxb-from-the-file\nSLACK_ALLOWED_USERS=U999\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("T=xoxb-from-the-file U=U999", proc.stdout)

    def test_agent_namespace_survives_the_unset_namespace_guard(self):
        """--agent-namespace must reach NAMESPACE despite bootstrap_install_env.

        That function unsets NAMESPACE before reading install.env, so an
        inherited kubectl variable cannot redirect an install -- which is what
        the seeded NAMESPACE below stands in for. A flag is a deliberate act and
        has to get through anyway.

        Calls install.sh's own apply_agent_namespace_override rather than a copy
        of its body: a test that re-implements the export passes just as well
        once the export is deleted from the script, while --agent-namespace
        silently stops reaching write_tfvars_from_state.
        """
        proc = self._parse(
            "--agent-namespace=chosen-ns",
            'apply_agent_namespace_override; echo "N=$NAMESPACE"',
            env={"NAMESPACE": "inherited-from-kubectl"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("N=chosen-ns", proc.stdout)

    def test_the_ambient_namespace_alone_still_does_not_get_through(self):
        """The other half of the same guard: no flag, no override.

        A function that exported $NAMESPACE rather than PARAM_AGENT_NAMESPACE
        would pass the test above and undo the guard entirely.
        """
        proc = self._parse(
            "--gcp-project-id=p",
            'apply_agent_namespace_override; echo "N=[${NAMESPACE:-}]"',
            env={"NAMESPACE": "inherited-from-kubectl"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("N=[]", proc.stdout)

    def test_agent_namespace_seeds_from_install_env(self):
        """install.env key NAMESPACE seeds PARAM_AGENT_NAMESPACE and reaches NAMESPACE."""
        proc = self._parse(
            "--gcp-project-id=p",
            'apply_agent_namespace_override; echo "N=[${NAMESPACE:-}]"',
            contents="NAMESPACE=recorded-ns\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("N=[recorded-ns]", proc.stdout)


    def test_both_entry_paths_apply_the_namespace_override(self):
        """main() and the control panel each have to apply it after their unset.

        The behavioural test above can only prove the function does what it
        says; it cannot notice the call going missing. main() applies it once
        parse_args has run, and run_menu_system applies it again because
        load_install_env unsets NAMESPACE a second time on its way in -- a menu
        that lost the flag would open on the default namespace and write tfvars
        for that one.
        """
        text = _INSTALL_SH.read_text()
        main_at = text.index("\nmain() {")
        self.assertIn(
            'parse_args "$@"\n  apply_agent_namespace_override',
            text[main_at:],
            "main() must apply the override immediately after parse_args",
        )
        menu = text[text.index("run_menu_system() {") : main_at]
        load_at = menu.find('load_install_env "$INSTALL_ENV_FILE"')
        reapply_at = menu.find("apply_agent_namespace_override")
        self.assertNotEqual(load_at, -1, "the menu's install.env reload is missing")
        self.assertNotEqual(
            reapply_at, -1, "run_menu_system never re-applies --agent-namespace"
        )
        self.assertLess(load_at, reapply_at)

    def test_a_namespace_the_flag_chose_is_recorded_for_the_next_run(self):
        """Otherwise the flag applies to exactly one run and says nothing.

        install.env is the only thing a later install.sh, upgrade.sh or --menu
        run reads. Without the key they resolve ${NAMESPACE:-$DEFAULT_NAMESPACE}
        back to kubeagents-system, render tfvars for it, look for the recovered
        Secret there, and are refused by lifecycle.sh's guard_release_namespace.

        $NAMESPACE on its own must still not be recorded: it is a variable
        kubectl tooling exports, and freezing a stray value would move the
        release on the next apply.
        """
        for args, expected in (("--agent-namespace=chosen-ns", True), ("", False)):
            with self.subTest(args=args):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = pathlib.Path(tmp) / "written.env"
                    proc = self._parse(
                        args,
                        f'bootstrap_install_env_file "{destination}" v1.2.3',
                        env={"NAMESPACE": "inherited-from-kubectl"},
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    written = destination.read_text()
                    if expected:
                        self.assertIn("NAMESPACE=chosen-ns", written)
                    else:
                        self.assertNotIn("\nNAMESPACE=", written)
                        self.assertNotIn("inherited-from-kubectl", written)

    def test_the_flag_says_so_when_it_cannot_be_recorded(self):
        """An install.env that already exists is never rewritten.

        That is the file's contract, so the second install passing the flag by
        hand is the one case nothing can record for the operator. Silence there
        is the trap the test above describes, arriving one run later.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--agent-namespace=chosen-ns",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("chosen-ns", combined)
            self.assertIn(
                "repeat --agent-namespace on every later install.sh, upgrade.sh and --menu run",
                combined,
            )
            self.assertEqual(
                destination.read_text(),
                "PROJECT_ID=p\n",
                "an install.env that already exists must be left alone",
            )

    def test_the_backup_plan_flag_says_so_when_it_beats_a_recorded_value(self):
        """Reversing this one destroys a BackupPlan rather than moving a release.

        The recorded value is what a later run re-reads, so a re-run that omits
        the flag plans the BackupPlan's destruction — and once a backup has been
        taken the API refuses that destroy, leaving a half-applied install.
        Nothing else says so: bootstrap_install_env_file will not rewrite an
        existing file, the menu has no entry for the key, and
        warn_unrecorded_interview_answers deliberately excludes it because it
        has no interview question.

        The recorded value is named, not merely contradicted: "applies to this
        run only" against a file the operator believes says true is a warning
        they will read as spurious.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_GKE_BACKUP_PLAN=false\n")
            proc = self._parse(
                "--enable-gke-backup-plan",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("ENABLE_GKE_BACKUP_PLAN=false", combined)
            self.assertIn("BackupPlan", combined)
            self.assertIn(
                "repeat --enable-gke-backup-plan on every later install.sh run",
                combined,
            )
            self.assertNotIn("upgrade.sh", combined)
            self.assertNotIn("--menu", combined)

    def test_the_backup_plan_warning_fires_non_interactively(self):
        """-y is the route these flags were added for, not an exemption.

        warn_unrecorded_interview_answers returns early on -y, because its
        answers came from flags and the file and there is no third source to
        surprise anyone. Here the flag IS the surprise, so a copy of that early
        return would silence the warning on every run that can hit the trap.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "-y --enable-gke-backup-plan",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("records no ENABLE_GKE_BACKUP_PLAN", combined)

    def test_the_drift_detector_flag_says_so_when_it_beats_a_recorded_value(self):
        """Reversing this one destroys the audit-log ingress and its backlog.

        ENABLE_DRIFT_DETECTOR is the one key write_tfvars_from_state writes two
        tfvars keys from, and the only boolean it omits rather than writing
        false. A later run without it therefore writes neither key,
        enable_drift_pubsub falls back to its default, and the apply destroys
        the sink, topic and subscription along with whatever the subscription
        was still retaining. install.sh applies with -auto-approve, so that
        plan is never put in front of anyone.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=false\n")
            proc = self._parse(
                "--enable-drift-detector",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("ENABLE_DRIFT_DETECTOR=false", combined)
            self.assertIn("subscription", combined)
            # Destruction, not merely a stopped detector: this install has no
            # TF_VAR_enable_drift_pubsub line, so dropping the two tfvars keys
            # takes the ingress with them. The test below is the same run with
            # that line present, and the two strings have to differ.
            self.assertIn("the apply destroys", combined)
            self.assertIn(
                "repeat --enable-drift-detector on every later install.sh run",
                combined,
            )
            # The remedy has to name upgrade.sh, because it takes no
            # --enable-drift-detector: an operator who reads "repeat the flag"
            # and does exactly that keeps the ingress across install.sh re-runs
            # and loses it on their first upgrade, which is the run this
            # warning exists to head off.
            self.assertIn("upgrade.sh takes no such flag", combined)
            # And it has to say what upgrade.sh regenerates from, correctly.
            # "from the file alone" was wrong: write_tfvars_from_state reads
            # ${ENABLE_DRIFT_DETECTOR:-...} out of the environment, and
            # upgrade.sh clears only PROJECT_ID, CLUSTER_NAME and REGION before
            # sourcing install.env over whatever it inherited, so an exported
            # value provisions the sink, topic and subscription on that front
            # door with no guard on it at all -- and the next upgrade from a
            # shell without the export destroys them. Telling the operator that
            # route does not exist is the one thing this sentence must not do.
            # test_an_exported_value_survives_the_file_load_into_the_tfvars in
            # tests/test_installer_common.py pins the behaviour it describes.
            self.assertIn("whatever the calling shell still exports", combined)
            self.assertNotIn("from the file alone", combined)

    def test_an_exported_on_over_a_silent_file_is_what_the_install_does_anyway(self):
        """The warning this used to produce was the old default's, and the
        hazard behind it is the one flipping the default removed.

        `ENABLE_DRIFT_DETECTOR=true ./install.sh` over a file predating the key
        provisions the sink, topic and subscription and records nothing. While
        DEFAULT_ENABLE_DRIFT_DETECTOR was false, the next upgrade.sh from a
        shell without that export read the file alone, wrote neither tfvars key
        and destroyed the trio under -auto-approve -- so this run was a
        reversal waiting to happen and the guard said so.

        With the default true that run falls to the default, writes both keys
        and keeps the trio. The export now agrees with what every later run
        does from any shell, so there is no reversal left to announce and the
        guard says nothing. Warning here anyway would hand the operator a
        destructive consequence for a run that takes nothing from them, which
        is how the next warning gets discounted.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "-y",
                "resolve_shared_defaults\n"
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"ENABLE_DRIFT_DETECTOR": "true"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertNotIn("ENABLE_DRIFT_DETECTOR", combined)
            self.assertNotIn("applies to this run only", combined)

    def test_the_drift_detector_warning_still_reaches_an_exported_value(self):
        """The environment is a supported route and must stay visible to the
        guard, which the test above no longer proves on its own.

        installer_common.sh documents precedence as install.defaults.env → an
        exported environment variable → install.env → a flag, and install.env
        only outranks the export for a key it actually assigns. A guard keyed
        on "was the flag typed" cannot see the export at all; the one above is
        silent for a reason that would also hold if the guard were blind, so
        the export needs a case where it still produces a warning.

        This is that case, and it only works because the cascade reads the
        export by emptiness rather than truthiness. The shell exports `false`
        and the flag says true, so a later run from this shell re-reads the
        export and destroys the trio -- but an exported `false` read as
        "nobody said anything" would fall through to the default, conclude
        that a later run turns the detector on, and stay silent about exactly
        the reversal this guard exists for.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--enable-drift-detector",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"ENABLE_DRIFT_DETECTOR": "false"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("records no ENABLE_DRIFT_DETECTOR", combined)
            self.assertIn("the apply destroys", combined)
            # The export named as the source, not the file and not the
            # default: it is what a later run from this shell reads back, and
            # it is not a line the operator can edit in install.env.
            self.assertIn("the ENABLE_DRIFT_DETECTOR=false this shell exports", combined)

    def test_turning_it_off_over_a_silent_file_warns_that_the_default_undoes_it(self):
        """The reversal the flipped default created, and the one case here
        that is silent in the wrong direction if nobody thinks about it.

        `--enable-drift-detector=false` over an install.env that records no
        ENABLE_DRIFT_DETECTOR used to be the harmless arm: this run wrote
        neither tfvars key and so would every later run, so there was nothing
        to announce and the call site deliberately blanked the chosen value to
        keep the guard quiet.

        With the default true that is exactly backwards. This function never
        rewrites an existing file, so the =false is recorded nowhere; the next
        install.sh or upgrade.sh finds the file still silent, falls to
        DEFAULT_ENABLE_DRIFT_DETECTOR and provisions the Log Router sink, the
        drift-audit topic and its subscription. The operator's opt-out expires
        without a word, on the front door that takes no flag to repeat it.
        Leaving the old blanking in place is a change nobody can see until
        their audit records start being exported again.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("records no ENABLE_DRIFT_DETECTOR", combined)
            # The default named as what brings it back, because the operator
            # cannot act on "a later run": there is no line in their file to
            # edit and no export to drop, so the remedy is to write one.
            self.assertIn("the shipped ENABLE_DRIFT_DETECTOR default (true)", combined)
            self.assertIn("provisions them again, empty", combined)
            self.assertIn("Set ENABLE_DRIFT_DETECTOR=false in", combined)
            self.assertIn("upgrade.sh takes no such flag", combined)
            # Hedged, not asserted. The other two turning-off strings are
            # about a trio something asked for; here nothing ever did, so on
            # the first run after the default flipped there is none to destroy
            # and promising its loss is a claim the apply does not support.
            self.assertIn("if a run since the detector became the default", combined)

    def test_turning_it_off_over_a_blank_line_warns_the_same_way(self):
        """A file line with no value is the silent file's other spelling, and
        the two readers of it have to agree.

        write_tfvars_from_state takes the key as ${ENABLE_DRIFT_DETECTOR:-...},
        so `ENABLE_DRIFT_DETECTOR=` resolves to the default and the next run
        provisions the sink, topic and subscription -- the same reversal the
        test above pins for a file that omits the key. install_env_records_key
        answers yes for a key assigned empty, though, so without
        empty_is_unrecorded the guard read that "" as a recorded `false`,
        agreed with the flag and printed nothing: the one shape of the
        turning-off case it could not see.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\nENABLE_DRIFT_DETECTOR=\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            # Not "records ENABLE_DRIFT_DETECTOR=", which is what the recorded
            # branch would print and would name an empty value as the reason.
            self.assertIn("records no ENABLE_DRIFT_DETECTOR", combined)
            self.assertIn("the shipped ENABLE_DRIFT_DETECTOR default (true)", combined)
            self.assertIn("Set ENABLE_DRIFT_DETECTOR=false in", combined)

    def test_a_blank_line_for_a_default_false_key_is_still_read_as_off(self):
        """empty_is_unrecorded is opt-in, and this is what it must not change.

        ENABLE_GKE_BACKUP_PLAN defaults to false, so a blank line really does
        resolve to off and a --enable-gke-backup-plan=false agrees with it.
        Warning there would report a reversal that cannot happen.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\nENABLE_GKE_BACKUP_PLAN=\n")
            proc = self._parse(
                "--enable-gke-backup-plan=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertNotIn("ENABLE_GKE_BACKUP_PLAN", combined)

    def test_turning_it_on_over_a_silent_file_says_nothing_now(self):
        """The other half of the swap: the arm that used to warn and must not.

        While the default was false, `--enable-drift-detector` over a file
        recording nothing was a reversal -- this run provisioned the trio and
        the next run without the flag destroyed it -- and the guard's whole
        reason for existing was to say so. The default now does what the flag
        does, so the flag changes nothing about any later run and there is no
        consequence to report.

        Pinned because the failure is invisible: a warning left here tells
        every operator who passes the flag that their audit records are about
        to be destroyed by a run that will in fact keep them.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--enable-drift-detector",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertNotIn("ENABLE_DRIFT_DETECTOR", combined)
            self.assertNotIn("applies to this run only", combined)

    def test_turning_the_drift_detector_off_says_this_apply_destroys_them(self):
        """The consequence is not symmetrical, and the timing inverts with it.

        Turning the key on leaves the loss for a later run. Turning it off over
        a file that records it on does the destroying in THIS apply -- the run
        writes neither tfvars key -- and the later run re-reads the file and
        provisions them again, empty. Told the deferred story here, the
        operator reads "a later run destroys it" at the moment it is going.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=true\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("this apply destroys", combined)
            self.assertNotIn("a later run without it writes neither", combined)

    def test_turning_it_off_repeats_the_flag_with_the_value_that_was_typed(self):
        """A bare boolean flag means true, so the remedy has to carry =false.

        flag_bool_value reads --enable-drift-detector with no `=` as true.
        "repeat --enable-drift-detector on every later install.sh run" therefore
        told an operator who had just typed =false to do the opposite: following
        it re-provisions the ingress this very run dropped, and the file, still
        recording true, leaves the guard silent the next time round.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=true\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("repeat --enable-drift-detector=false on", combined)
            self.assertNotIn("repeat --enable-drift-detector on", combined)

    def test_the_repeated_flag_carries_its_value_for_every_boolean_key(self):
        """The fix belongs to the helper, not to the drift call site.

        ENABLE_GKE_BACKUP_PLAN is the other boolean through here and had the
        same inverted remedy. Asserting it is what stops a later reader moving
        the value-rendering into bootstrap_install_env_file's drift branch,
        where the next boolean key added would inherit the bug again.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_GKE_BACKUP_PLAN=true\n")
            proc = self._parse(
                "--enable-gke-backup-plan=false",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("repeat --enable-gke-backup-plan=false on", combined)
            self.assertNotIn("repeat --enable-gke-backup-plan on", combined)

    def test_the_repeated_flag_is_canonical_even_when_the_value_is_not(self):
        """The remedy has to be a command the installer accepts.

        The chosen value does not have to arrive as a flag. PARAM_* is seeded
        from the environment verbatim, so `ENABLE_GKE_BACKUP_PLAN=no
        ./install.sh` reaches here as the string `no` -- which is_truthy reads
        as off, and which validate_bool_flag_value refuses: it matches only the
        literals `true` and `false` and exits 1 with "must be either true or
        false". Pasting the spelling back would print a remedy that aborts the
        run it is telling the operator to make. The warning line above already
        names what was given; this line renders the canonical spelling of it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("NAMESPACE=kubeagents-system\n")
            proc = self._parse(
                "",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"ENABLE_GKE_BACKUP_PLAN": "no"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("records no ENABLE_GKE_BACKUP_PLAN", combined)
            self.assertIn("repeat --enable-gke-backup-plan=false on", combined)
            self.assertNotIn("repeat --enable-gke-backup-plan=no", combined)

    def test_a_hand_written_tf_var_ingress_is_not_reported_as_destroyed(self):
        """Nothing is destroyed on the one install most likely to read this.

        TF_VAR_enable_drift_pubsub=true in install.env was the only front-door
        route to the ingress before this key existed, and it still works:
        write_tfvars_from_state omits both drift keys rather than writing
        false, deliberately, and a tfvars key beats TF_VAR_. So dropping them
        stops the detector and leaves the sink, topic and subscription
        standing. Telling that operator their audit records are about to be
        deleted is how a warning gets discounted.

        The guard reads the line out of the file. load_install_env is called
        here anyway because the real run reaches the guard with the same value
        already in the environment — bootstrap_install_env sources install.env
        at startup, and the interactive path reloads it with load_install_env
        before opening the panel, both under `set -a`. So this is the call
        order where the two sources agree, and the test below is the one where
        they do not.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text(
                "ENABLE_DRIFT_DETECTOR=false\nTF_VAR_enable_drift_pubsub=true\n"
            )
            proc = self._parse(
                "--enable-drift-detector",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            # The source is named between the two halves of this clause now:
            # a later run reads the key back from the file here, but from the
            # shell or the shipped default when the file is silent, and the
            # operator cannot act on the warning without being told which.
            self.assertIn("a later run without it re-reads", combined)
            self.assertIn("writes neither and stops the detector", combined)
            self.assertIn("keeps the Log Router sink", combined)
            self.assertNotIn("destroys", combined)

    def test_a_commented_tf_var_ingress_line_is_read_the_way_bash_reads_it(self):
        """A trailing `# comment` is not part of the value, and bash agrees.

        install.env is sourced, so `TF_VAR_enable_drift_pubsub=true # keeps
        the ingress on` puts `true` in the environment and Terraform sees the
        ingress asked for. Reading everything after the first `=` gives
        `true # keeps the ingress on`, is_truthy strips all whitespace and
        matches the whole string, and the guard falls to the destroyed-ingress
        consequence -- telling the operator whose sink survives that their
        audit records are going. That is the falsehood the round before this
        one removed, arriving back through the reader.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text(
                "ENABLE_DRIFT_DETECTOR=false\n"
                "TF_VAR_enable_drift_pubsub=true # keeps the ingress on\n"
            )
            proc = self._parse(
                "--enable-drift-detector",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("keeps the Log Router sink", combined)
            self.assertNotIn("destroys", combined)

    def test_a_commented_recorded_value_does_not_invent_a_reversal(self):
        """The same read, the other way round, on the key the guard compares.

        `ENABLE_DRIFT_DETECTOR=true # on` is `true` to bash, so a run that
        passes --enable-drift-detector agrees with the file and there is
        nothing to announce. Read with the comment attached, the recorded value
        is off, the chosen value is on, and the guard warns about a reversal
        the next run cannot perform.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=true # on\n")
            proc = self._parse(
                "--enable-drift-detector",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertNotIn("applies to this run only", combined)

    # Every spelling a review round found, as (key, what the file says). The
    # reader sources the file rather than parsing it, so this no longer has to
    # anticipate anything -- it is the regression record of what a parser got
    # wrong, kept because a future reader that stops sourcing would have to
    # rediscover the whole list.
    #
    # Three groups. A to K are where the value ends: a '#' starts a comment
    # only at the start of a word, not mid-word, inside either quote, or
    # backslash-escaped, which is how %q writes SLACK_HOME_CHANNEL="#gke-alerts".
    # L to AD are whether bash assigns at all: a word after the value can make
    # the assignment a one-command prefix and leave the key unset (P to S, AC),
    # unless the word is a second assignment (T) or an argument to `export`
    # (U, W); a redirection leaves it standing but does not end the command, so
    # a pipeline or a background job after one still takes it away (X, Y); and
    # `&>` and `>&` are single operators, not the `&` that backgrounds (Z, AB).
    # AE onwards are the ones only a shell can answer: expansions, substitution,
    # a reassignment further down, `declare` and `readonly`, a continued line,
    # and two keys off one `export`.
    #
    # AL stays here although an install.env spelled that way never finishes a
    # run: `main` exports the resolved value of every key it owns, and the
    # export fails on a readonly name. This table is about the reader agreeing
    # with bash, not about what the front door will run, so the row is right
    # where the recorded-spellings list next to
    # test_a_spelling_only_bash_sees_still_counts_as_recorded leaves it out.
    #
    # AS is the one only *this* shell can answer. install.defaults.env is
    # sourced without `set -a`, so DEFAULT_* are unexported, and a reader that
    # evaluates the file in a `bash -c` child reads AS empty where both live
    # readers read `true`.
    #
    # `&>>` is left out. bash 4 reads it as one operator and bash 3.2 -- which
    # is what macOS ships -- as `&>` followed by a stray `>`, a syntax error
    # that aborts the source at that line and takes every row after it with it.
    # The reader and load_install_env still agree about such a file, because
    # both of them source it and both stop in the same place; what cannot go in
    # this table is a row whose effect is the rest of the table.
    #
    # AE expands KUBE_AGENTS_INSTALL_ENV rather than HOME for that same reason.
    # The class it is here for is "an exported variable the calling shell
    # holds", and HOME is that variable on a developer's machine and not in
    # every runner: a systemd system unit or a container with no passwd entry
    # has none, install.sh runs under `set -u`, and `$HOME` then aborts the
    # source at AE and empties every row below it -- so the failure surfaces as
    # a mismatch at AS rather than as anything naming HOME.
    # TheCloneDirectoryNeedsHomeOnlyWhenCloningTest is where that environment
    # is the subject; here it was only the carrier. _parse puts
    # KUBE_AGENTS_INSTALL_ENV in the child's environment on every call, so the
    # row tests the same expansion against a variable this suite guarantees.
    QUOTING_SPELLINGS = [
        ("A", "A=true # comment"),
        ("B", "B=#hash"),
        ("C", "C=x#y"),
        ("D", 'D="a # b"'),
        ("E", "E=x\\#y"),
        ("F", "F='a # b'"),
        ("G", "G=true   "),
        ("H", 'H="a "'),
        ("I", "I=trailing\\ space\\ "),
        ("J", "J='a' # after a quote"),
        ("K", "K=  "),
        ("L", "L=true; export L"),
        ("M", "M=true && true"),
        ("N", "N=true > /dev/null"),
        ("O", "O=true 2>/dev/null"),
        ("P", "P= true"),
        ("Q", "Q=true true"),
        ("R", "R=true | cat"),
        ("S", "S=true &"),
        ("T", "T=true SECOND_ASSIGNMENT=2"),
        ("U", "export U=true ANOTHER_ASSIGNMENT=2"),
        ("W", "export W=true ANOTHER_ASSIGNMENT"),
        ("X", "X=true 2>/dev/null | cat"),
        ("Y", "Y=true >/dev/null &"),
        ("Z", "Z=true &>/dev/null"),
        ("AB", "AB=true >&2"),
        ("AC", "AC=true THIRD_ASSIGNMENT=2 true"),
        ("AD", "AD=a>/dev/null"),
        ("AE", "AE=$KUBE_AGENTS_INSTALL_ENV"),
        ("AF", 'AF="${NOPE:-true}"'),
        ("AG", "AG=$(printf true)"),
        ("AH", "AH=`printf true`"),
        ("AJ", "AJ=first\nAJ=true"),
        ("AK", "declare -x AK=true"),
        ("AL", "readonly AL=true"),
        ("AM", "AM=one\\\ntwo"),
        ("AN", "AN=~"),
        ("AQ", "export AQ=true AR=2"),
        ("AR", "export AQ=true AR=2"),
        ("AS", "AS=$DEFAULT_ENABLE_GVISOR"),
    ]

    def test_the_recorded_value_is_what_sourcing_the_file_would_assign(self):
        """bash is the authority, because bash is the other reader.

        load_install_env sources install.env, so every guard that compares a
        recorded value against a chosen one is comparing against what bash put
        in the environment. recorded_install_env_value sources it too, which is
        what makes the two agree on the spelling nobody thought of; this is the
        test that the sourcing stays sourcing, and it fails on the day someone
        replaces it with a parser that is right about the table and wrong about
        the next line anyone writes.

        The yardstick is load_install_env itself rather than a `source` this
        test writes, because a reader can match a `source` and still miss what
        the install reads back. Both live readers source inside a function, and
        `declare -x K=v` there is a local that is gone when the function
        returns — so a top-level yardstick and a top-level reader agree on
        `true` for a line the install never sees.
        """
        keys = [key for key, _ in self.QUOTING_SPELLINGS]
        # dict.fromkeys: AQ and AR are two keys off one line, and writing that
        # line twice would be harmless but puzzling to read.
        lines = list(dict.fromkeys(line for _, line in self.QUOTING_SPELLINGS))
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "spellings.env"
            env_file.write_text("\n".join(lines) + "\n")
            body = "\n".join(
                [
                    f'for k in {" ".join(keys)}; do',
                    f'  printf "READER\\t%s\\t[%s]\\n" "$k" "$(recorded_install_env_value \'{env_file}\' "$k")"',
                    "done",
                    # Unset first, as the reader does inside its subshell, so
                    # that an exported P or R in the shell running pytest
                    # cannot answer for a row whose whole point is that it
                    # assigns nothing. Without this the yardstick reads the
                    # ambient environment and the row fails against a reader
                    # that was right. Nothing here is readonly yet: AL becomes
                    # so only when the next line sources the file.
                    f'unset {" ".join(keys)}',
                    # load_install_env, not a top-level `source`. The scope is
                    # part of the answer: `declare -x AK=true` is a global at
                    # the top level of a script and a local inside a function,
                    # so a top-level yardstick agrees with a top-level reader
                    # about a key that neither live reader ever leaves behind.
                    f"load_install_env '{env_file}'",
                    f'for k in {" ".join(keys)}; do',
                    # ${!k-}, not ${!k}: install.sh runs under set -u, and P
                    # through S, X, Y and AC are spellings that leave the key
                    # unset, which is the point of them. Empty is also what the
                    # reader returns for a key the file never mentions, so the
                    # comparison below is between the same two answers.
                    '  printf "BASH\\t%s\\t[%s]\\n" "$k" "${!k-}"',
                    "done",
                ]
            )
            proc = self._parse("", body)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        seen = {"READER": {}, "BASH": {}}
        for line in proc.stdout.splitlines():
            if "\t" in line and line.split("\t", 1)[0] in seen:
                which, key, value = line.split("\t", 2)
                seen[which][key] = value
        for key in keys:
            with self.subTest(spelling=key):
                self.assertIn(key, seen["BASH"], proc.stdout)
                self.assertEqual(
                    seen["BASH"][key],
                    seen["READER"].get(key),
                    f"recorded_install_env_value disagrees with sourcing the file for {key}",
                )
        # Pinned separately, because agreement alone does not catch the way
        # this went wrong: move the reader back to a top-level `source` and a
        # top-level yardstick moves with it, both reporting `true` for a line
        # whose value dies with the function that read it. `declare -x` is the
        # one row in the table where the scope decides the answer.
        self.assertEqual(
            "[]",
            seen["BASH"]["AK"],
            "a `declare -x` line assigns a function-local, so neither live "
            f"reader keeps it: {proc.stdout}",
        )
        # AS is the row that fails if the reader ever evaluates the file in a
        # child process again, and it only carries that weight while the
        # yardstick is non-empty: DEFAULT_ENABLE_GVISOR has to be a variable
        # this shell holds and does not export. Asserted rather than assumed,
        # because a default that moved would leave the row agreeing on empty
        # and testing nothing.
        self.assertNotEqual(
            "[]",
            seen["BASH"]["AS"],
            "AS tests nothing unless install.defaults.env still sets "
            f"DEFAULT_ENABLE_GVISOR: {proc.stdout}",
        )

    def test_reading_many_keys_evaluates_the_file_once(self):
        """install.env is shell, so an evaluation can cost a network call.

        A value that is a command substitution fetching a secret is a
        documented shape, and the interview guard asks about twenty-three
        keys. A reader that sources per key ran that command twenty-three
        times per interactive re-run, with the exit swallowed and the value
        silently empty on any one of them that failed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "counting.env"
            marks = pathlib.Path(tmp) / "marks"
            env_file.write_text(f'printf x >> "{marks}"\nA=1\nB=2\nC=3\n')
            # D is the key that makes this test reach the live callers' shape.
            # Asking for exactly the keys the file defines leaves every one of
            # them answered, and a reader that evaluates the file a second
            # time for the unanswered ones would short-circuit before doing
            # it -- so the assertion below would hold for a reader that does
            # evaluate twice. Both real callers ask about a key the file will
            # often not have: bootstrap_install_env_file asks for
            # TF_VAR_enable_drift_pubsub alongside ENABLE_DRIFT_DETECTOR, and
            # install.sh writes no TF_VAR_ key at all;
            # warn_unrecorded_interview_answers asks for
            # PLATFORM_AGENT_CUSTOM_ROLES, which install.sh writes only when
            # PLATFORM_AGENT_PERMISSION_SET is `custom`.
            keys = "A B C D"
            proc = self._parse(
                "",
                "\n".join(
                    [
                        f"read_recorded_install_env_values '{env_file}' {keys}",
                        f"for k in {keys}; do",
                        f"  printf '%s\\n' "
                        f'"$(recorded_install_env_value \'{env_file}\' "$k")"',
                        f'  install_env_records_key \'{env_file}\' "$k" '
                        '|| printf "unrecorded %s\\n" "$k"',
                        "done",
                    ]
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(
                ["unrecorded D"],
                [l for l in proc.stdout.splitlines() if l.startswith("unrecorded")],
                f"only D is absent from the file: {proc.stdout}",
            )
            self.assertEqual(
                "x",
                marks.read_text(),
                "four values and four presence tests, one of them for a key "
                "the file does not assign, and one evaluation of the file: "
                f"{proc.stdout}",
            )

    def test_a_second_file_is_not_answered_from_the_first_ones_cache(self):
        """The cache is keyed on the file, and nothing else would notice.

        No caller in install.sh reads two files in one run today: the drift
        branch and the interview guard are both handed the same path. That is
        what makes this worth pinning rather than dropping -- a cache whose
        invalidation is never exercised is a cache that answers the wrong
        file's value on the day a third caller arrives, and the failure is a
        guard quietly comparing against a file the operator did not name.

        Each read is primed in this shell first, because that is the shape
        that can go wrong: a bare `$(recorded_install_env_value ...)` primes
        inside a subshell that then exits, so it would re-evaluate the right
        file every time and pass with the invalidation deleted.
        """
        with tempfile.TemporaryDirectory() as tmp:
            first = pathlib.Path(tmp) / "first.env"
            second = pathlib.Path(tmp) / "second.env"
            first.write_text("A=from-first\n")
            second.write_text("A=from-second\n")
            proc = self._parse(
                "",
                "\n".join(
                    [
                        line
                        for path in (first, second, first)
                        for line in (
                            f"read_recorded_install_env_values '{path}' A",
                            f"printf '%s\\n' \"$(recorded_install_env_value '{path}' A)\"",
                        )
                    ]
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(
                ["from-first", "from-second", "from-first"],
                proc.stdout.split(),
                f"the cache outlived the file it was keyed on: {proc.stdout}",
            )

    def test_a_line_that_expands_its_own_key_still_records(self):
        """The unset and `set -u` are each right and together wrong.

        The reader unsets every requested key before sourcing, so that what it
        reports is what the file assigns rather than what the caller's
        environment already held. install.sh runs under `set -u`, which the
        subshell inherits. A file line that expands a key before assigning it
        -- `K="$K,extra"`, the documented way to append to a list -- is then
        the one place in the install where that key is unbound: the live
        readers do not unset, so the same line is answered by whatever the
        operator exported and the install carries on with a value.

        Left under -u the assignment fails and the key stays unset, so the
        reader reports the file as recording no K while the install is using
        the K it records -- and every guard built on it inverts. The interview
        guard stops warning about an answer the file really does not pin,
        bootstrap_install_env_file stops seeing a detector the operator wrote
        down, and nothing says why.

        The neighbours are in the file because the batch is the unit: one
        evaluation answers every key asked for, and a failure that aborted the
        source would take the keys around it down too. It does not -- an
        unbound expansion under -u fails that command, not the shell -- and
        pinning BEFORE and AFTER is what would catch a fix that bought the
        self-referential line by making the rest unreadable.
        """
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "self-referential.env"
            env_file.write_text('BEFORE=1\nSELF="$SELF,extra"\nAFTER=1\n')
            keys = "BEFORE SELF AFTER"
            proc = self._parse(
                "",
                "\n".join(
                    [
                        # Exported into the sourcing shell on purpose: this is
                        # the state the live readers are in, and it is what
                        # makes the unset the only reason SELF is unbound. A
                        # reader that stopped unsetting would pass this test
                        # while reporting the caller's value instead of the
                        # file's, which the value assertion below catches.
                        "export SELF=from-the-environment",
                        f"read_recorded_install_env_values '{env_file}' {keys}",
                        f"for k in {keys}; do",
                        f'  install_env_records_key \'{env_file}\' "$k" '
                        '&& printf "records %s=[%s]\\n" "$k" '
                        f'"$(recorded_install_env_value \'{env_file}\' "$k")" '
                        '|| printf "unrecorded %s\\n" "$k"',
                        "done",
                    ]
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(
                [],
                [l for l in proc.stdout.splitlines() if l.startswith("unrecorded")],
                f"the file assigns all three: {proc.stdout}",
            )
            # Empty-then-appended, not `from-the-environment,extra`: the unset
            # is still in force, so what is reported is the file's own answer
            # with nothing standing behind it. That is the honest one -- a line
            # spelled this way pins no value, and the interview guard warning
            # that this run's answer is unrecorded is correct rather than
            # spurious.
            self.assertIn(
                "records SELF=[,extra]",
                proc.stdout,
                f"the unset must survive the fix for -u: {proc.stdout}",
            )

    def test_turning_it_off_on_a_tf_var_ingress_says_the_detector_stops(self):
        """Both axes at once: the destroying is now, and nothing is destroyed.

        The direction says this apply is where the change lands, and the
        TF_VAR_ line says what lands is a stopped detector over an ingress that
        goes on retaining records nothing reads. Either half alone gets the
        sentence wrong.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text(
                "ENABLE_DRIFT_DETECTOR=true\nTF_VAR_enable_drift_pubsub=true\n"
            )
            proc = self._parse(
                "--enable-drift-detector=false",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("it stops the detector now", combined)
            self.assertIn("keeps the Log Router sink", combined)
            self.assertNotIn("destroys", combined)
            self.assertNotIn("a later run without it writes neither", combined)

    def test_an_exported_tf_var_ingress_is_still_reported_as_destroyed(self):
        """The environment is not the file, and only the file survives the run.

        An operator who provisioned the ingress with
        `TF_VAR_enable_drift_pubsub=true ./install.sh` and recorded nothing has
        the variable in this shell, indistinguishable from the sourced line --
        nothing unsets TF_VAR_* between the two. But their next upgrade.sh from
        a clean shell has neither the export nor a tfvars key, so
        write_tfvars_from_state omits both, enable_drift_pubsub falls to its
        false default, and the apply destroys the sink, topic and subscription
        with the records retained there. A guard reading the environment would
        promise that operator the opposite, and cite a line their install.env
        does not contain.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=false\n")
            proc = self._parse(
                "--enable-drift-detector",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"TF_VAR_enable_drift_pubsub": "true"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("the apply destroys", combined)
            self.assertNotIn("keeps the Log Router sink", combined)

    # The case that was here -- `=false` over a file with no
    # ENABLE_DRIFT_DETECTOR line -- asserted silence, on the reasoning that
    # this run writes neither tfvars key and so would every later run. The
    # second half stopped being true when DEFAULT_ENABLE_DRIFT_DETECTOR
    # flipped. It is now
    # test_turning_it_off_over_a_silent_file_warns_that_the_default_undoes_it,
    # in this class, asserting the warning.

    def test_turning_it_off_over_an_exported_value_is_still_a_reversal(self):
        """A silent file is not the same as nobody asking for the detector.

        install.sh seeds PARAM_ENABLE_DRIFT_DETECTOR from an exported
        ENABLE_DRIFT_DETECTOR (`PARAM_ENABLE_DRIFT_DETECTOR="${ENABLE_DRIFT_DETECTOR:-}"`,
        with the rest of the PARAM defaults), which is the documented route that predates the
        flag, so an operator can have provisioned the ingress from a shell
        export with nothing in install.env to show for it. Typing `=false` over
        that is the reversal this guard exists to announce and the worst one it
        has: the =false binds this run only, and the next run from the same
        shell re-reads the export, writes both keys and provisions the sink,
        topic and subscription again -- empty, billing, and nothing said. The
        recorded value alone cannot see it, so the test above (which withholds
        the value when the file never asked) must not swallow this one.

        The snippet re-exports ENABLE_DRIFT_DETECTOR from the chosen value
        before calling the guard because main() does, a hundred lines before
        it reaches bootstrap_install_env_file. Without that line the test
        passes on a guard that reads the live environment, and production --
        where the export has already landed -- stays silent on the one
        population this branch exists for.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                'export ENABLE_DRIFT_DETECTOR="$PARAM_ENABLE_DRIFT_DETECTOR"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"ENABLE_DRIFT_DETECTOR": "true"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("this apply destroys", combined)
            # Named, because "a later run without the flag" is ambiguous when
            # the file is silent: the operator has to be told it is their own
            # shell that brings the detector back, not a line they can edit.
            self.assertIn("this shell exports", combined)

    def test_turning_it_off_on_an_exported_tf_var_ingress_names_the_export(self):
        """Whether this apply destroys the trio is a question about this apply.

        Terraform reads TF_VAR_ out of the environment the front door hands it,
        and nothing between here and the apply unsets TF_VAR_* -- load_install_env
        clears NAMESPACE and the five SCOPE_ keys, upgrade.sh three more. So an
        exported TF_VAR_enable_drift_pubsub keeps the sink, topic and
        subscription through this run exactly as a file line would, and telling
        that operator their audit records are being deleted is false. The
        turning-on direction is the contrast and stays as it was
        (test_an_exported_tf_var_ingress_is_still_reported_as_destroyed) --
        that sentence is about a later run from an unknown shell, where only
        the file line counts.

        No caveat here, and that is the assertion. The file records the
        detector on, so the run from a clean shell the caveat warned about
        re-reads that line, writes both drift tfvars keys and provisions the
        ingress -- which is what the rest of this same sentence promises when
        it says a later run starts the detector again. There is no longer any
        arrangement in which the caveat holds, because a clean-shell run that
        finds the file silent now falls to DEFAULT_ENABLE_DRIFT_DETECTOR and
        provisions the trio too; the test below is the arrangement it used to
        hold for, asserting its absence.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("ENABLE_DRIFT_DETECTOR=true\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={"TF_VAR_enable_drift_pubsub": "true"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("it stops the detector now", combined)
            self.assertIn("keeps the Log Router sink", combined)
            self.assertIn("this shell's environment", combined)
            self.assertNotIn("records neither key as on", combined)
            self.assertNotIn("destroys them", combined)

    def test_the_shell_holding_up_both_halves_no_longer_gets_a_caveat(self):
        """The arrangement the caveat was written for, and why it has none now.

        Nothing in install.env: the detector is on because this shell exports
        ENABLE_DRIFT_DETECTOR, and the ingress stands because the same shell
        exports TF_VAR_enable_drift_pubsub. While DEFAULT_ENABLE_DRIFT_DETECTOR
        was false this was the one arrangement where the next clean shell
        really did take the trio -- it read neither key, wrote neither tfvars
        key, and enable_drift_pubsub fell to its false default -- so the
        warning carried a caveat saying exactly that.

        The default is true now, so that clean-shell run falls to it, writes
        both drift tfvars keys and provisions the trio. "The first run from a
        shell exporting neither destroys them" is therefore false on the only
        path that could still reach it, and it was spliced in front of a clause
        promising that a later run starts the detector again -- the warning
        would have contradicted itself in consecutive sentences. The caveat is
        gone rather than reworded: with the default on, no arrangement is left
        in which dropping the exports loses the trio.

        What survives is the rest of the sentence, which was always true and
        still is: this run stops the detector, the TF_VAR_ export keeps the
        trio standing through this apply, and a later run re-reads the export
        and starts the detector again.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            proc = self._parse(
                "--enable-drift-detector=false",
                f'load_install_env "{destination}"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
                env={
                    "ENABLE_DRIFT_DETECTOR": "true",
                    "TF_VAR_enable_drift_pubsub": "true",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("it stops the detector now", combined)
            self.assertIn("this shell's environment", combined)
            self.assertIn("this shell exports", combined)
            # Every fragment the caveat was made of, pinned as absent. Asserted
            # piecewise rather than as one string so that reinstating any part
            # of it -- including the earlier wording that named the TF_VAR_
            # export alone -- fails here rather than passing on a reword.
            self.assertNotIn("records neither key as on", combined)
            self.assertNotIn("keeping either ENABLE_DRIFT_DETECTOR", combined)
            self.assertNotIn("exporting neither destroys them", combined)
            self.assertNotIn("from a shell without that export", combined)

    def test_an_unchosen_drift_detector_key_stays_empty_and_says_nothing(self):
        """Empty through resolve_shared_defaults is what keeps this quiet.

        warn_flag_beats_unrecorded_file_value reads an empty value as "nobody
        chose". PARAM_ENABLE_GKE_BACKUP_PLAN relies on that and nothing fills
        it; this key is deliberately left out of resolve_shared_defaults for
        the same reason. Filled with DEFAULT_ENABLE_DRIFT_DETECTOR, it would
        fire the destroyed-ingress warning on every install over a file
        predating the key, which is every install there is.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("PROJECT_ID=p\n")
            # The emptiness is read out of the same run that asserts the
            # silence, rather than from a second subprocess: _parse already
            # sources install.sh with the environment this needs -- the drift
            # keys scrubbed, and KUBE_AGENTS_INSTALL_ENV pinned so that
            # INSTALL_ENV_FILE cannot fall to the install.env beside install.sh
            # and be sourced under `set -a` before the PARAM is seeded.
            #
            # Printed between the two calls, because bootstrap_install_env_file
            # is downstream of the question: what is asserted is what
            # resolve_shared_defaults left, not what survived the write.
            #
            # The marker carries the value and not the key's name, so the
            # silence assertion below still reads the whole of stdout.
            proc = self._parse(
                "-y",
                "resolve_shared_defaults\n"
                'printf "unchosen=[%s]\\n" "$PARAM_ENABLE_DRIFT_DETECTOR"\n'
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn(
                "unchosen=[]",
                proc.stdout,
                f"resolve_shared_defaults must leave this one empty: {proc.stdout}",
            )
            self.assertNotIn("ENABLE_DRIFT_DETECTOR", proc.stdout + proc.stderr)

    def test_the_drift_detector_warning_reads_both_sides_as_booleans(self):
        """A recorded `True` and a flagged `true` agree, and say nothing.

        The key travels the same routes ENABLE_GKE_BACKUP_PLAN does — a
        hand-written install.env, and a GitHub variable copied in verbatim by
        render_install_env.sh — so a string comparison would hand the operator
        a destroyed-ingress warning for a reversal that cannot happen.
        """
        for recorded in ("True", "yes", "1", "on"):
            with self.subTest(recorded=recorded):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = pathlib.Path(tmp) / "existing.env"
                    destination.write_text(f"ENABLE_DRIFT_DETECTOR={recorded}\n")
                    proc = self._parse(
                        "--enable-drift-detector=true",
                        f'bootstrap_install_env_file "{destination}" v1.2.3',
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    combined = proc.stdout + proc.stderr
                    self.assertNotIn("ENABLE_DRIFT_DETECTOR", combined)

    def test_a_spelling_only_bash_sees_still_counts_as_recorded(self):
        """One reader decides both "does the file record it" and "as what".

        These three lines all assign the key. Two of them defeat the
        `^[[:space:]]*(export[[:space:]]+)?KEY=` pattern the guard used to test
        presence with: the key second on one `export`, and a plain assignment
        after a `;`. While the value came from sourcing and presence came from
        that pattern, a file spelled either way and recording exactly the
        flagged value earned `records no ENABLE_DRIFT_DETECTOR` on every
        flagless run, followed by the destroyed-ingress consequence for a
        reversal the next run cannot perform — it re-reads the same line.

        The third, a leading-whitespace assignment, does match that pattern:
        `^[[:space:]]*` admits it. It is in the list anyway, because the claim
        is that one reader answers both halves for every spelling bash accepts
        — which has to include the spellings the grep already got right. A
        reader that bought the first two by losing this one would not be an
        improvement, and nothing else here would catch that.

        Three spellings are deliberately not in the list, for three reasons.
        `declare -x` assigns a local inside the function both live readers
        source from, so the file really does not record it, and the reader
        agreeing with the pattern there is correct rather than lucky.
        `readonly` does record it — it makes a global, and the parity table's
        AL row pins the reader reading it back — but a file spelled that way
        never reaches this guard: `main` exports the resolved value later
        (`export ENABLE_DRIFT_DETECTOR=...`), which fails on a readonly name
        and, under `set -e`, aborts the run. That is true of every key the
        install exports, ENABLE_PUBSUB_PLATFORM included, so it is a property
        of install.env rather than of this flag — but certifying the spelling
        here would say the front door accepts a file it stops on.

        The third is `: ${ENABLE_DRIFT_DETECTOR:=true}`, and the reason is the
        reader's own `unset`. Neither live reader unsets the key, so the `:=`
        fires only when the calling shell has not already set it: over an
        exported ENABLE_DRIFT_DETECTOR the install reads the export and the
        reader reads `true`, and certifying the spelling here would say the
        two agree where they do not.
        test_the_reader_and_the_install_diverge_on_a_default_assignment pins
        that divergence rather than hiding it, and the `unset` comment in
        install.sh says why the reader keeps it anyway.

        Nothing is warned about and the value is read back as `true`, which is
        the second half of the claim: a reader that found the line and mis-read
        the value would clear the presence assertion alone.
        """
        for line in (
            "export TF_VAR_enable_drift_pubsub=true ENABLE_DRIFT_DETECTOR=true",
            "PROJECT_ID=p; ENABLE_DRIFT_DETECTOR=true",
            "  ENABLE_DRIFT_DETECTOR=true",
        ):
            with self.subTest(line=line):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = pathlib.Path(tmp) / "existing.env"
                    destination.write_text(line + "\n")
                    proc = self._parse(
                        "--enable-drift-detector=true",
                        f'bootstrap_install_env_file "{destination}" v1.2.3\n'
                        f"printf 'VALUE=[%s]\\n' "
                        f"\"$(recorded_install_env_value '{destination}' ENABLE_DRIFT_DETECTOR)\"",
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    self.assertNotIn(
                        "records no ENABLE_DRIFT_DETECTOR",
                        proc.stdout + proc.stderr,
                    )
                    self.assertIn("VALUE=[true]", proc.stdout, proc.stdout + proc.stderr)

    def test_the_reader_and_the_install_diverge_on_a_default_assignment(self):
        """The one class the reader's `unset` answers differently, pinned.

        `read_recorded_install_env_values` unsets each key before sourcing, so
        that a value coming back means the *file* assigned it rather than the
        caller's shell — the distinction the drift guard is built on. Neither
        live reader does that: `bootstrap_install_env` and `load_install_env`
        source over whatever the shell already holds. For every spelling whose
        result does not depend on the key's prior state the two agree, which is
        what the parity table asserts across its rows. For `:=` and `:-` they
        cannot: the expansion fires in the reader, whose subshell just unset
        the key, and does not fire in the install, which still holds the
        export.

        So the reader answers what a later run from a shell that does not set
        the key will read from the file, and that is the question the guard
        asks — a later run is from an unknown shell. It is not the same as what
        *this* run read, and install.sh's contract comment no longer says it
        is.

        Asserted rather than fixed. Dropping the `unset` would make an exported
        key indistinguishable from a recorded line, which is the defect the
        first round of this branch's review opened with; keeping both answers
        needs two evaluations and a caller that knows which it wants, and that
        is a change with its own argument. What must not happen silently is
        someone reading the parity table as covering this: every row there is
        compared with the key unset on both sides, so the table agrees on
        exactly the condition the live install does not establish.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text(": ${ENABLE_DRIFT_DETECTOR:=true}\n")
            proc = self._parse(
                "-y",
                f'printf \'READER=[%s]\\n\' "$(recorded_install_env_value '
                f"'{destination}' ENABLE_DRIFT_DETECTOR)\"\n"
                f'load_install_env "{destination}" >/dev/null 2>&1\n'
                "printf 'INSTALL=[%s]\\n' \"${ENABLE_DRIFT_DETECTOR-}\"",
                env={"ENABLE_DRIFT_DETECTOR": "false"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            # The file's `:=` fires for the reader, which unset the key first.
            self.assertIn("READER=[true]", combined, combined)
            # And does not for the install, which sources over the export.
            self.assertIn("INSTALL=[false]", combined, combined)

    def test_a_flag_that_agrees_with_the_recorded_value_is_not_warned_about(self):
        """Nothing is overridden, so there is nothing to lose by omitting it.

        A warning here would fire on every re-run of a correctly recorded
        install, which is the way a real warning gets ignored.

        The non-canonical spellings are the case that matters. A flag's value is
        always `true` or `false`; install.env is hand-written, and CI's
        render_install_env.sh copies the GitHub variable in verbatim while
        provision_environment.sh canonicalises the same variable onto the flag.
        So an environment typed `True` disagrees on spelling and agrees on
        meaning, and comparing the two as strings warned about a destroyed
        BackupPlan on every rebuild.
        """
        for key, flag in (
            ("ENABLE_GKE_BACKUP_PLAN=true", "--enable-gke-backup-plan=true"),
            ("ENABLE_GKE_BACKUP_PLAN=True", "--enable-gke-backup-plan=true"),
            ("ENABLE_GKE_BACKUP_PLAN=yes", "--enable-gke-backup-plan"),
            ("ENABLE_GKE_BACKUP_PLAN=1", "--enable-gke-backup-plan=true"),
            ("ENABLE_GKE_BACKUP_PLAN=on", "--enable-gke-backup-plan=true"),
            ("ENABLE_GKE_BACKUP_PLAN=off", "--enable-gke-backup-plan=false"),
            ("ENABLE_GKE_BACKUP_PLAN=no", "--enable-gke-backup-plan=false"),
            ("NAMESPACE=chosen-ns", "--agent-namespace=chosen-ns"),
        ):
            with self.subTest(key=key, flag=flag):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = pathlib.Path(tmp) / "existing.env"
                    destination.write_text(f"{key}\n")
                    proc = self._parse(
                        flag,
                        f'bootstrap_install_env_file "{destination}" v1.2.3',
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    self.assertNotIn(
                        "applies to this run only", proc.stdout + proc.stderr
                    )

    def test_a_non_canonical_recorded_value_still_warns_when_it_disagrees(self):
        """Comparing by meaning must not turn the warning off altogether.

        Both directions, because they are different branches of the comparison
        and each is a reversal: a recorded `no` against the bare flag, and a
        recorded `True` against `=false`, which is the run that turns a backup
        plan off for itself and leaves the file saying otherwise.
        """
        for recorded, flag in (
            ("no", "--enable-gke-backup-plan"),
            ("True", "--enable-gke-backup-plan=false"),
        ):
            with self.subTest(recorded=recorded, flag=flag):
                with tempfile.TemporaryDirectory() as tmp:
                    destination = pathlib.Path(tmp) / "existing.env"
                    destination.write_text(f"ENABLE_GKE_BACKUP_PLAN={recorded}\n")
                    proc = self._parse(
                        flag,
                        f'bootstrap_install_env_file "{destination}" v1.2.3',
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    combined = proc.stdout + proc.stderr
                    self.assertIn("applies to this run only", combined)
                    # The operator's own spelling, not a canonicalised one: they
                    # have to find the line in the file.
                    self.assertIn(f"ENABLE_GKE_BACKUP_PLAN={recorded}", combined)

    def test_a_recorded_spelling_warns_about_nothing_when_no_flag_was_passed(self):
        """The case that reaches this function without anyone typing a flag.

        `PARAM_ENABLE_GKE_BACKUP_PLAN` is seeded from the loaded
        `ENABLE_GKE_BACKUP_PLAN`, so on a re-run that says nothing about the
        backup plan the "flag value" this function is handed is the file's own
        spelling. Canonicalising one side and not the other therefore reported
        the file as disagreeing with itself, and printed the BackupPlan's
        destruction as the consequence of a flag nobody passed.

        The file loaded and the file written to are the same one here, as they
        are in the real call: `bootstrap_install_env_file "$INSTALL_ENV_FILE"`.
        """
        for recorded in ("true", "false", "True", "yes", "1", "on", "off", "no"):
            with self.subTest(recorded=recorded):
                proc = self._parse(
                    "",
                    'bootstrap_install_env_file "$KUBE_AGENTS_INSTALL_ENV" v1.2.3',
                    contents=f"ENABLE_GKE_BACKUP_PLAN={recorded}\n",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertNotIn(
                    "applies to this run only", proc.stdout + proc.stderr
                )

    def test_the_namespace_flag_is_compared_literally(self):
        """NAMESPACE is a string, and `true`/`false` are legal namespace names.

        Routing it through is_truthy as well would read a recorded `yes` and a
        flagged `true` as agreement and skip a warning about a release moving.
        """
        with tempfile.TemporaryDirectory() as tmp:
            destination = pathlib.Path(tmp) / "existing.env"
            destination.write_text("NAMESPACE=yes\n")
            proc = self._parse(
                "--agent-namespace=true",
                f'bootstrap_install_env_file "{destination}" v1.2.3',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            combined = proc.stdout + proc.stderr
            self.assertIn("applies to this run only", combined)
            self.assertIn("NAMESPACE=yes", combined)

    def test_empty_gvisor_value_is_not_read_back_as_true(self):
        """`--enable-gvisor=` stays empty so the validator can reject it.

        flag_bool_value returns true only for the BARE form. Collapsing the two
        would send the empty string back as the default and lose the rejection.
        """
        proc = self._parse("--enable-gvisor=", 'echo "G=[$PARAM_ENABLE_GVISOR]"')
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("G=[]", proc.stdout)

    def test_flag_bool_value_handles_a_value_containing_equals(self):
        """Only the FIRST `=` separates the flag from its value."""
        proc = self._parse(
            "--slack-home-channel-name=a=b",
            'echo "V=$PARAM_SLACK_HOME_CHANNEL_NAME"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("V=a=b", proc.stdout)

    def test_several_slack_bot_tokens_reach_the_variable_unsplit(self):
        """One token per workspace, comma-separated, is a supported shape.

        SlackRelay splits SLACK_BOT_TOKEN on commas and keys a client per
        team_id, which is how one install serves several Slack workspaces. The
        flag is the only new way in, and it must hand the value over whole:
        splitting, trimming to the first token, or rejecting the comma as a
        malformed secret would each remove multi-workspace support while every
        other test stayed green.
        """
        tokens = "xoxb-workspace-one,xoxb-workspace-two"
        proc = self._parse(
            f"--slack-bot-token={tokens}",
            'echo "T=[$PARAM_SLACK_BOT_TOKEN]"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn(f"T=[{tokens}]", proc.stdout)

    def test_the_help_text_says_the_gateway_takes_one_bot_token(self):
        """The A2A gateway authenticates one bot token, with Google Chat or without,
        so a list fails there with nothing in the PlatformAgent's status. The help
        text is where a caller choosing the tokens reads the flag."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ["bash", str(_INSTALL_SH), "--help"],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_LOCK_FILE": str(pathlib.Path(tmp) / "test.lock")}),
                cwd=str(_REPO_ROOT),
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        help_text = " ".join((proc.stdout + proc.stderr).split())
        self.assertIn(
            "gateway serves one workspace, with or without Google Chat: a comma-separated list is refused",
            help_text,
        )

    def test_chat_project_id_and_chat_manage_project_flags_reach_parameters(self):
        """--chat-project-id and --chat-manage-project populate their PARAM_* vars."""
        proc = self._parse(
            "--chat-project-id=chat-host-proj --chat-manage-project=false",
            'echo "P=[$PARAM_CHAT_PROJECT_ID] M=[$PARAM_CHAT_MANAGE_PROJECT]"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("P=[chat-host-proj] M=[false]", proc.stdout)


class SlackRequiresTokensNonInteractivelyTest(unittest.TestCase):
    """--enable-slack with nobody to ask for the tokens is refused.

    The socket-mode relay cannot connect without both, and the failure would
    otherwise appear as a CrashLoopBackOff long after a successful-looking
    apply.

    One guard does this, require_slack_tokens_after_recovery, and it runs after
    write_tfvars_from_state -- the only thing that can still supply the tokens
    -- and before the apply. It is a function, so these exercise it; the two
    ordering tests read the file, because reaching that point in main() needs a
    cluster.
    """

    _REFUSAL = "--enable-slack needs a bot token and an app token"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._install_env = pathlib.Path(tmp.name) / "install.env"
        self._install_env.write_text("")

    def _run_deferred_check(self, bot="", app="", enabled="true", before=""):
        """Execute require_slack_tokens_after_recovery on a given recovery.

        The variables are assigned after the source rather than exported into
        the environment, because install.sh seeds its own copies at file scope
        and would overwrite them.
        """
        script = (
            f'source "{_INSTALLER_COMMON}"\n'
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f"SLACK_ENABLED={shlex.quote(enabled)}\n"
            f"SLACK_BOT_TOKEN={shlex.quote(bot)}\n"
            f"SLACK_APP_TOKEN={shlex.quote(app)}\n"
            'PARAM_NON_INTERACTIVE="true"\n'
            f"{before}\n"
            "require_slack_tokens_after_recovery\n"
            'echo "REACHED_THE_APPLY"\n'
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._install_env)}
            ),
            cwd=str(_REPO_ROOT),
        )

    def test_the_deferred_check_refuses_when_the_recovery_found_nothing(self):
        """The run this guard exists for: both tokens still missing after it."""
        proc = self._run_deferred_check()
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("REACHED_THE_APPLY", proc.stdout)
        combined = proc.stdout + proc.stderr
        self.assertIn("--slack-bot-token (SLACK_BOT_TOKEN)", combined)
        self.assertIn("--slack-app-token (SLACK_APP_TOKEN)", combined)

    def test_the_deferred_check_refuses_on_one_token_and_names_only_it(self):
        """Half a recovery is still a relay that cannot open a socket."""
        proc = self._run_deferred_check(bot="xoxb-recovered")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("--slack-app-token (SLACK_APP_TOKEN)", combined)
        self.assertNotIn("--slack-bot-token (SLACK_BOT_TOKEN)", combined)

    def test_a_recovery_that_found_both_tokens_proceeds(self):
        """The unattended PERSIST_SECRETS_ON_DISK=false re-run this unblocks."""
        proc = self._run_deferred_check(bot="xoxb-recovered", app="xapp-recovered")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("REACHED_THE_APPLY", proc.stdout)

    def test_an_install_without_slack_is_never_asked_for_tokens(self):
        proc = self._run_deferred_check(enabled="false")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("REACHED_THE_APPLY", proc.stdout)

    def test_the_deferred_check_reads_the_recovered_tokens_not_the_flags(self):
        """PARAM_SLACK_* is what the operator passed; SLACK_* is what exists.

        write_tfvars_from_state exports the tokens it recovered from the live
        Secret under the unprefixed names, and this check runs on those. Reading
        PARAM_SLACK_* instead would let a run whose recovery found nothing reach
        the apply and CrashLoop, which is the whole failure the guard prevents.
        """
        proc = self._run_deferred_check(
            before='PARAM_SLACK_BOT_TOKEN="xoxb-1"; PARAM_SLACK_APP_TOKEN="xapp-1"'
        )
        self.assertNotEqual(
            proc.returncode,
            0,
            "the flag variables must not stand in for a recovery that failed",
        )
        self.assertNotIn("REACHED_THE_APPLY", proc.stdout)

    def test_the_guard_names_both_tokens(self):
        text = _INSTALL_SH.read_text()
        self.assertIn("--slack-bot-token (SLACK_BOT_TOKEN)", text)
        self.assertIn("--slack-app-token (SLACK_APP_TOKEN)", text)

    def test_an_interactive_run_without_tokens_is_still_refused_after_recovery(self):
        """Even with a TTY, missing tokens after recovery cannot reach apply.

        The interview prompts for the tokens, but an empty response against an
        empty default leaves them empty; if the live Secret recovery also finds
        nothing, proceeding would CrashLoop the relay.
        """
        proc = self._run_deferred_check(
            before='PARAM_NON_INTERACTIVE="false"; has_controlling_tty() { return 0; }'
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("REACHED_THE_APPLY", proc.stdout)
        self.assertIn(self._REFUSAL, proc.stdout + proc.stderr)

    def test_nothing_refuses_slack_before_the_recovery_has_run(self):
        """There is one guard, and it is the one that runs after the recovery.

        A second, earlier copy is the tempting change -- refusing in the chat
        step that asks for Slack reads as failing faster. It is not: the
        Secret-recovery loop inside write_tfvars_from_state can still supply
        both tokens off the live Secret, and it is gated on kubectl's context,
        not on PERSIST_SECRETS_ON_DISK. An earlier copy keyed on that setting
        therefore refuses the fresh-clone adoption the loop exists to serve,
        and buys nothing, because the surviving guard already lands before
        anything is provisioned.

        Counting the refusal is what catches the copy coming back; asserting
        the surviving one is present would not.
        """
        text = _INSTALL_SH.read_text()
        self.assertEqual(
            text.count(self._REFUSAL),
            1,
            "the Slack refusal must exist exactly once, in "
            "require_slack_tokens_after_recovery",
        )
        refusal_at = text.find(self._REFUSAL)
        function_at = text.find("require_slack_tokens_after_recovery() {")
        self.assertNotEqual(function_at, -1)
        self.assertLess(function_at, refusal_at, "the refusal moved out of the guard")

    def test_the_deferred_check_runs_after_the_recovery_and_before_the_apply(self):
        """The guard's position: after the recovery that answers it, before the apply."""
        text = _INSTALL_SH.read_text()
        write_at = text.find('write_tfvars_from_state "$tfvars_file"')
        deferred_at = text.find("\n  require_slack_tokens_after_recovery")
        apply_at = text.find("run_lifecycle_apply \"$repo_dir\" \"$provisioning_log\"")
        self.assertNotEqual(deferred_at, -1, "the deferred Slack check is missing")
        self.assertNotEqual(apply_at, -1)
        self.assertLess(write_at, deferred_at)
        self.assertLess(deferred_at, apply_at)


class ToggleValuesAreValidatedTest(unittest.TestCase):
    """Every --enable-* toggle rejects a value that is not a boolean.

    flag_bool_value extracts what a toggle carries without checking it, and
    every read of the result goes through is_truthy, where anything that is not
    "true" is false. Unchecked, `--enable-slack=ture` provisions an install with
    Slack off and says nothing until the integration is missed.
    """

    def _validate(self, flag, value):
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f'validate_bool_flag_value "{flag}" "{value}"\n'
            'echo "PASSED"\n'
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(),
            cwd=str(_REPO_ROOT),
        )

    def test_a_typo_is_rejected_and_names_the_flag(self):
        proc = self._validate("--enable-slack", "ture")
        self.assertNotIn("PASSED", proc.stdout)
        self.assertIn(
            "--enable-slack must be either true or false",
            proc.stdout + proc.stderr,
        )

    def test_booleans_pass(self):
        for value in ("true", "false"):
            with self.subTest(value=value):
                proc = self._validate("--enable-slack", value)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("PASSED", proc.stdout)

    def test_an_empty_value_is_refused_and_suggests_the_three_spellings(self):
        """`--enable-slack=` is not "nobody chose"; nobody chose is no flag.

        Only the `=` form reaches here empty — the bare flag yields "true" — so
        the empty string is always something a caller typed, and taking it as
        "leave the setting alone" is what made it dangerous.
        """
        proc = self._validate("--enable-slack", "")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("PASSED", proc.stdout)
        combined = proc.stdout + proc.stderr
        self.assertIn("empty value", combined)
        self.assertIn("--enable-slack=true", combined)
        self.assertIn("--enable-slack=false", combined)

    # Every toggle validate_bool_flag_value judges at parse time.
    # --enable-gvisor is absent: it has a validator of its own further down in
    # main(), reached because resolve_shared_defaults applies its default with
    # ${VAR-...} and so leaves an empty assignment empty.
    # --enable-hermes-dashboard is here as well as in main() because its default
    # is applied with ${VAR:-...}, which reads the empty assignment as "unset".
    PARSE_TIME_CHECKED_TOGGLES = [
        "--enable-google-chat",
        "--chat-manage-project",
        "--enable-slack",
        "--enable-gke-backup-plan",
        "--disallow-secrets-read",
        "--enable-pubsub-platform",
        "--enable-stockout-investigator",
        "--enable-drift-detector",
        "--enable-hermes-dashboard",
        "--enable-web-console",
        "--litellm-redaction",
        "--scoped-sa-pool-enabled",
    ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._empty_install_env = pathlib.Path(tmp.name) / "install.env"
        self._empty_install_env.write_text("")

    def _parse_args(self, *args, **env_overrides):
        """Run parse_args with these arguments, under these environment keys."""
        quoted = " ".join(shlex.quote(a) for a in args)
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f"parse_args {quoted}\n"
            'echo "PASSED"\n'
        )
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env)}
        overrides.update(env_overrides)
        env = get_isolated_test_env(
            overrides=overrides,
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(_REPO_ROOT),
        )

    def test_every_toggle_rejects_a_typo_at_parse_time(self):
        """A toggle nothing checks is a toggle that fails silently.

        The check lives in parse_args rather than main() because that is the
        last point the value is known to have come from the command line.
        """
        for flag in self.PARSE_TIME_CHECKED_TOGGLES:
            with self.subTest(flag=flag):
                proc = self._parse_args(f"{flag}=ture")
                self.assertNotIn("PASSED", proc.stdout)
                self.assertIn(
                    f"{flag} must be either true or false",
                    proc.stdout + proc.stderr,
                )

    # The environment key each toggle is seeded from, before parse_args runs.
    SEEDED_TOGGLE_ENV_KEYS = {
        "--enable-google-chat": "GOOGLE_CHAT_ENABLED",
        "--chat-manage-project": "CHAT_MANAGE_PROJECT",
        "--enable-slack": "SLACK_ENABLED",
        "--enable-gke-backup-plan": "ENABLE_GKE_BACKUP_PLAN",
        "--disallow-secrets-read": "DISALLOW_SECRETS_READ",
        "--enable-pubsub-platform": "ENABLE_PUBSUB_PLATFORM",
        "--enable-stockout-investigator": "ENABLE_STOCKOUT_INVESTIGATOR",
        "--enable-drift-detector": "ENABLE_DRIFT_DETECTOR",
        "--enable-web-console": "WEB_CONSOLE_ENABLED",
        "--litellm-redaction": "LITELLM_REDACTION_ENABLED",
        "--scoped-sa-pool-enabled": "SCOPED_SA_POOL_ENABLED",
    }

    def test_a_spelling_seeded_from_install_env_is_never_judged(self):
        """`install.env` is hand-written, and is_truthy takes True/yes/y/1/on.

        Every PARAM_* these flags write is also seeded from the loaded
        configuration before parse_args runs. Judging the seeded value with
        ^(true|false)$ in parse_args or later in main() would abort a re-run
        over a spelling the rest of the pipeline honours, naming a flag the
        operator never passed — and CI exports four of these keys from GitHub
        vars.
        """
        for flag, key in self.SEEDED_TOGGLE_ENV_KEYS.items():
            for value in ("True", "yes", "on", "1"):
                with self.subTest(flag=flag, value=value):
                    script = (
                        f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                        f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
                        "parse_args\n"
                        "resolve_shared_defaults\n"
                        "validate_existing_cluster_opt_in_flags\n"
                        'echo "PASSED"\n'
                    )
                    env = get_isolated_test_env(
                        overrides={
                            "KUBE_AGENTS_INSTALL_ENV": str(self._empty_install_env),
                            key: value,
                        },
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script],
                        capture_output=True,
                        text=True,
                        env=env,
                        cwd=str(_REPO_ROOT),
                    )
                    self.assertIn(
                        "PASSED",
                        proc.stdout,
                        f"{key}={value} was rejected: {proc.stdout + proc.stderr}",
                    )
        # And main() itself must not re-judge any of these seeded PARAM_*
        # variables with `=~ ^(true|false)$` or a literal "true"/"false" check
        # after resolve_shared_defaults.
        main_body = _INSTALL_SH.read_text().split("\nmain() {\n", 1)[1]
        judged_in_main = set(
            re.findall(r'\[\[\s*!\s*"\$([A-Za-z0-9_]+)"\s*=~\s*\^\(true\|false\)\$\s*\]\]', main_body)
        )
        self.assertEqual(
            judged_in_main,
            {"enable_gvisor", "PARAM_ENABLE_WEBUI", "vertex_manage_serving_project"},
            f"main() must not regex-judge seeded toggle PARAMs: {judged_in_main}",
        )
        seeded_params = [
            "PARAM_ENABLE_GOOGLE_CHAT",
            "PARAM_CHAT_MANAGE_PROJECT",
            "PARAM_ENABLE_SLACK",
            "PARAM_ENABLE_GKE_BACKUP_PLAN",
            "PARAM_DISALLOW_SECRETS_READ",
            "PARAM_ENABLE_PUBSUB_PLATFORM",
            "PARAM_ENABLE_STOCKOUT_INVESTIGATOR",
            "PARAM_ENABLE_DRIFT_DETECTOR",
            "PARAM_ENABLE_WEB_CONSOLE",
            "PARAM_LITELLM_REDACTION_ENABLED",
            "PARAM_SCOPED_SA_POOL_ENABLED",
        ]
        for line in main_body.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for param in seeded_params:
                if param in stripped:
                    self.assertNotRegex(
                        stripped,
                        r'true\|false|(!=|==|=)\s*"?(true|false)"?|^case\s',
                        f"main() must not compare seeded {param} against literal true/false: {stripped}",
                    )
        # Drive main() itself on a non-interactive dry-run with all seeded
        # toggle keys set to "True" in install.env to prove main() reaches the
        # end of the run without rejecting any of them.
        with tempfile.TemporaryDirectory() as tmp:
            seeded_env = pathlib.Path(tmp) / "install.env"
            seeded_env.write_text(
                "\n".join(f"{k}=True" for k in self.SEEDED_TOGGLE_ENV_KEYS.values())
                + "\nSLACK_BOT_TOKEN=xoxb-test\nSLACK_APP_TOKEN=xapp-test\n",
                encoding="utf-8",
            )
            seeded_env.chmod(0o600)
            # main() asks kubectl for its current context; the developer's
            # default kubeconfig must not be what answers.
            kubeconfig = pathlib.Path(tmp) / "kubeconfig"
            kubeconfig.touch()
            # The run generates terraform.tfvars; it must land here and not in
            # the checkout (see _checkout_generated_tfvars). The stubs below of
            # write_tfvars_from_state and check_service_account_ownership do
            # not hold: main() sources the file that defines the real ones.
            tf_dir = pathlib.Path(tmp) / "full-install"
            tf_dir.mkdir()
            driver = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                "command() { return 0; }\n"
                "require_min_gcloud_version() { return 0; }\n"
                "require_min_terraform_version() { return 0; }\n"
                f'acquire_source_repo() {{ printf -v "$1" "%s" "{_REPO_ROOT}"; }}\n'
                f'tf_compose_dir() {{ echo "{tf_dir}"; }}\n'
                "gcloud() {\n"
                '  case "$*" in\n'
                '    *"config get-value account"*) echo "user@example.com" ;;\n'
                '    *"projects describe"*) echo "123456" ;;\n'
                '    *"application-default print-access-token"*) return 1 ;;\n'
                '    *"clusters describe"*) echo "NOT_FOUND" >&2; return 1 ;;\n'
                "  esac\n"
                "  return 0\n"
                "}\n"
                'write_tfvars_from_state() { : > "$1"; }\n'
                "check_service_account_ownership() { return 0; }\n"
                "bootstrap_install_env_file() { return 0; }\n"
                "drop_stale_import_overrides() { :; }\n"
                "run_with_spinner() { return 0; }\n"
                'write_json_report() { echo "REPORT=$1"; }\n'
                "main --dry-run -y --gcp-project-id=test-proj --gke-cluster-name=test-cluster --gcp-region=us-central1\n"
            )
            tfvars_before = _checkout_generated_tfvars()
            proc = subprocess.run(
                ["bash", "-c", driver],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(
                    overrides={"KUBE_AGENTS_INSTALL_ENV": str(seeded_env), "KUBECONFIG": str(kubeconfig)},
                ),
                cwd=str(_REPO_ROOT),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("REPORT=DRY_RUN_SUCCESS", proc.stdout)
            _assert_checkout_tfvars_untouched(self, tfvars_before)

    def test_every_toggle_refuses_an_empty_value_against_a_seed(self):
        """`--enable-slack=` with SLACK_ENABLED=true recorded is the bad case.

        The seed is set here deliberately: waving the empty string through as
        "nobody chose" is only tempting while the run has nothing to lose, and
        this is the run that has something to lose. A wrapper expanding an
        unset variable produces exactly this, so the flag arrives without
        anyone having chosen to turn the integration off.
        """
        for flag, key in self.SEEDED_TOGGLE_ENV_KEYS.items():
            with self.subTest(flag=flag):
                proc = self._parse_args(f"{flag}=", **{key: "true"})
                self.assertNotIn("PASSED", proc.stdout)
                self.assertIn(
                    f"{flag}= was given an empty value",
                    proc.stdout + proc.stderr,
                )

    def test_an_empty_toggle_resolves_to_the_default_not_the_recorded_value(self):
        """Why the refusal above is a refusal and not a shrug.

        PARAM_ENABLE_SLACK is seeded from SLACK_ENABLED so a re-run that says
        nothing about Slack keeps the relay. The read is
        `${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}`, and `:-` treats empty
        as unset — so an empty assignment does not restate the recorded value,
        it falls through to the default. Were the validator to accept it, the
        run would disable a working relay and say nothing.
        """
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            'echo "SEEDED=${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}"\n'
            'PARAM_ENABLE_SLACK=""\n'
            'echo "EMPTIED=${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}"\n'
        )
        env = get_isolated_test_env()
        env["SLACK_ENABLED"] = "true"
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("SEEDED=true", proc.stdout)
        self.assertIn("EMPTIED=false", proc.stdout)

    def test_an_empty_hermes_dashboard_value_is_refused_against_a_seed(self):
        """The dashboard toggle reaches the same trap by the same route.

        It is not in SEEDED_TOGGLE_ENV_KEYS because main() does judge its seeded
        value with ^(true|false)$, so the claim that test makes does not hold
        for it. What does hold is the half that bites: PARAM_ENABLE_WEBUI is
        seeded from HERMES_DASHBOARD_ENABLED and resolved with `:-`, so an empty
        assignment fell through to DEFAULT_ENABLE_WEBUI and main() saw a
        well-formed "false" -- a running dashboard taken down by a wrapper
        expanding an unset variable.
        """
        proc = self._parse_args(
            "--enable-hermes-dashboard=", HERMES_DASHBOARD_ENABLED="true"
        )
        self.assertNotIn("PASSED", proc.stdout)
        self.assertIn(
            "--enable-hermes-dashboard= was given an empty value",
            proc.stdout + proc.stderr,
        )

    def test_an_empty_hermes_dashboard_value_would_resolve_to_the_default(self):
        """Why the refusal above is a refusal and not a shrug.

        `:-` here, `-` for --enable-gvisor: the gvisor toggle keeps an empty
        assignment empty so main()'s validator rejects it, and the dashboard's
        does not. Driven through resolve_shared_defaults rather than by
        restating the expansion, which would assert a fact about bash and stay
        green whatever install.sh does with it.
        """
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            'PARAM_ENABLE_WEBUI=""\n'
            "resolve_shared_defaults\n"
            'echo "RESOLVED=[$PARAM_ENABLE_WEBUI]"\n'
        )
        env = get_isolated_test_env()
        env["HERMES_DASHBOARD_ENABLED"] = "true"
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        # Not "[]": the empty assignment reaches main() as a well-formed
        # "false", which is what makes it silent.
        self.assertIn("RESOLVED=[false]", proc.stdout)

    def test_an_empty_memory_value_is_refused_against_a_seed(self):
        """`--memory=` out of a wrapper expanding an unset variable must fail at parse_args.

        Without the parse-time check, `--memory=` sets PARAM_MEMORY="" AND
        PARAM_MEMORY_EXPLICIT="true", and resolve_shared_defaults then turns ""
        into DEFAULT_MEMORY ("file") before main()'s validator runs -- both
        overwriting a recorded MEMORY=hindsight and telling
        write_tfvars_from_state not to probe the live cluster before planning
        hindsight-postgresql away.
        """
        proc = self._parse_args("--memory=", MEMORY="hindsight")
        self.assertNotIn("PASSED", proc.stdout)
        self.assertIn(
            "--memory= was given an empty value",
            proc.stdout + proc.stderr,
        )

    def test_an_empty_memory_value_would_resolve_to_the_default_with_explicit_true(self):
        """Why the refusal above must live in parse_args and not wait for main().

        Driven through resolve_shared_defaults with PARAM_MEMORY="" and
        PARAM_MEMORY_EXPLICIT="true": `${PARAM_MEMORY:-$DEFAULT_MEMORY}` turns
        the empty string into "file", which main()'s validator accepts while
        PARAM_MEMORY_EXPLICIT stays "true".
        """
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f'source "{_REPO_ROOT}/scripts/installer/installer_common.sh"\n'
            'PARAM_MEMORY=""\n'
            'PARAM_MEMORY_EXPLICIT="true"\n'
            "resolve_shared_defaults\n"
            'echo "RESOLVED=[$PARAM_MEMORY] EXPLICIT=[$PARAM_MEMORY_EXPLICIT]"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            empty_env = pathlib.Path(tmp) / "install.env"
            empty_env.write_text("", encoding="utf-8")
            env = get_isolated_test_env(
                overrides={
                    "HOME": tmp,
                    "KUBE_AGENTS_INSTALL_ENV": str(empty_env),
                    "MEMORY": "hindsight",
                }
            )
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                env=env,
                cwd=tmp,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("RESOLVED=[file] EXPLICIT=[true]", proc.stdout)


class InstallerHelpersDetachFromTheTerminalTest(PtyChildTestMixin, unittest.TestCase):
    """The helpers that run install.sh functions must not hand them a terminal.

    _run_installer_bash's docstring says why: a prompt reads /dev/tty whenever
    has_controlling_tty finds one, so an attached child hangs a developer's run
    while CI, whose runners have no terminal, stays green. Two halves pin it.
    The runner is proved under pty.fork, which gives this process the terminal
    a developer's shell has: the predicate run bare must see it, or the check
    proves nothing, and run through the runner it must not. Then each helper
    the hang was traced to is shown to call that runner, so dropping the
    detach from one of them fails here, in CI, at once.
    """

    # The pty child runs two bounded bash calls; waiting longer than both lets
    # the child's TimeoutExpired, which names the command and carries its
    # output, reach the report instead of a bare "timed out" from the parent.
    _CHILD_OVERHEAD_SECS = 10
    _READY_TIMEOUT_SECS = 2 * _INSTALLER_RUN_TIMEOUT_SECONDS + _CHILD_OVERHEAD_SECS
    _PROBE = "has_controlling_tty && echo TTY=yes || echo TTY=no"

    def test_the_runner_hides_the_controlling_terminal(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        result_path = pathlib.Path(tmp.name) / "result.json"
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - runs in the forked child
            self._probe_in_child(result_path)
        self._watch_pty_child(pid, fd)
        result = json.loads(self._await_file(result_path, "the pty child's result"))
        self.assertNotIn("error", result, result.get("error"))
        self.assertEqual(
            "TTY=yes",
            result["bare"],
            f"the forked test process has no controlling terminal, so nothing is checked: {result}",
        )
        self.assertEqual(
            "TTY=no",
            result["runner"],
            f"_run_installer_bash handed install.sh the controlling terminal: {result}",
        )

    def test_every_helper_that_can_prompt_uses_the_runner(self):
        """The three helpers the terminal hang was traced to; the set the fix covers."""
        validation = InstallScriptValidationTest()
        validation.setUp()
        self.addCleanup(validation.doCleanups)
        helpers = {
            "InstallScriptValidationTest._run_install_func": lambda: validation._run_install_func("true"),
            "EnsureExistingClusterNetworkPolicyTest._run": lambda: EnsureExistingClusterNetworkPolicyTest()._run(),
            "EnsureExistingClusterWorkloadIdentityTest._run": lambda: EnsureExistingClusterWorkloadIdentityTest()._run(),
        }
        for name, call in helpers.items():
            with self.subTest(helper=name):
                with mock.patch.object(sys.modules[__name__], "_run_installer_bash") as runner:
                    call()
                self.assertEqual(runner.call_count, 1, f"{name} did not go through _run_installer_bash")
                body = runner.call_args.args[0]
                self.assertIn(f'source "{_INSTALL_SH}"', body, f"{name} handed the runner a body that does not source install.sh")

    @classmethod
    def _probe_in_child(cls, result_path):
        """In the pty child: run the probe bare, then through the runner; record both; exit."""
        result = {}
        try:
            os.chdir(str(_REPO_ROOT))
            with tempfile.TemporaryDirectory() as tmp:
                empty_env = pathlib.Path(tmp) / "install.env"
                empty_env.write_text("")
                env = get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty_env)})
                body = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{cls._PROBE}'
                bare = subprocess.run(
                    ["bash", "-c", body],
                    capture_output=True,
                    text=True,
                    timeout=_INSTALLER_RUN_TIMEOUT_SECONDS,
                    env=env,
                    cwd=str(_REPO_ROOT),
                )
                runner = _run_installer_bash(body, env)
            result = {
                "bare": bare.stdout.strip(),
                "runner": runner.stdout.strip(),
                "runner_stderr": runner.stderr,
            }
        except BaseException as exc:  # the parent reports it
            result = {"error": repr(exc)}
        finally:
            try:
                # Written whole then renamed, so the parent's poll never reads a
                # half-written file.
                staging = result_path.with_suffix(".partial")
                staging.write_text(json.dumps(result))
                os.replace(staging, result_path)
            finally:
                os._exit(0)


class NoChatTerminalAccessTest(unittest.TestCase):
    """The installer names a way in when no chat platform is chosen.

    Both chat platforms default off, so this is the common install, and nothing
    else in a run tells the operator how to reach the agent.

    These read install.sh rather than running it: the code is inside main(),
    which the KUBE_AGENTS_SOURCE_ONLY harness cannot drive.
    """

    _FUNCTION = "  _prompt_no_chat_enabled() {"
    _SIBLINGS = ("  _prompt_google_chat_settings() {", "  _prompt_slack_settings() {")
    _HEADING = "--- [Talking to the Agent from a Terminal] ---"
    _GET_CREDENTIALS = "gcloud container clusters get-credentials ${cluster_name}"
    _EXEC = "kubectl exec -it deploy/${PLATFORM_AGENT_DEPLOYMENT}"
    _FLAG_RESOLUTION = 'gke_dns_endpoint_flag "$cluster_name" "$region" "$project_id"'

    @classmethod
    def setUpClass(cls):
        cls.source = _INSTALL_SH.read_text()

    def test_the_none_arm_delegates_to_the_function(self):
        """Arm 4 handles the no-chat case, and delegates rather than inlining."""
        self.assertIn(self._FUNCTION, self.source)
        self.assertRegex(self.source, r"\n    4\)\n      _prompt_no_chat_enabled\n      ;;")

    def test_the_completion_banner_prints_it_too(self):
        """Chat and Slack instruct at the end of the run, and so does this.

        By then the chat step is a Terraform plan away. Arm 4 alone would leave
        the feature looking present while nobody sees it, so the second call is
        pinned separately from the first.
        """
        banner = self.source.index('\n  print_chat_setup_checklists\n')
        self.assertLess(
            banner,
            self.source.rindex("_prompt_no_chat_enabled"),
            "the no-chat block must also print beside the two chat printers",
        )
        self.assertIn('if [ "$chat_choice" = "4" ]; then', self.source)

    def test_it_is_defined_beside_the_arms_it_is_a_sibling_of(self):
        for sibling in self._SIBLINGS:
            self.assertIn(sibling, self.source)
        self.assertLess(
            max(self.source.index(s) for s in self._SIBLINGS),
            self.source.index(self._FUNCTION),
            "the four chat outcomes are read together, so keep their handlers together",
        )

    def test_nothing_reconstructs_the_no_chat_case_from_the_toggles(self):
        """The case statement decided it; a second derivation could disagree.

        Re-testing the toggles later has to be revisited for every platform
        added, and when it is not, an install with working chat is told it has
        none.
        """
        self.assertNotIn("any_chat_enabled", self.source)

    def test_it_prints_both_commands(self):
        body = self._function_body()
        self.assertIn(self._HEADING, body)
        self.assertIn(self._GET_CREDENTIALS, body)
        self.assertIn(self._EXEC, body)

    def test_the_exec_names_the_container_and_the_profile(self):
        # Without -c, kubectl picks the first of the pod's three containers.
        # Without -p, the session is the Planning Agent, not the Platform Agent.
        body = self._function_body()
        self.assertIn("-c ${PLATFORM_AGENT_CONTAINER}", body)
        self.assertIn("hermes -p ${PLATFORM_AGENT_HERMES_PROFILE}", body)

    def test_the_namespace_is_the_one_the_install_uses(self):
        # A literal kubeagents-system would print a command that fails on the
        # installs that passed --agent-namespace.
        self.assertIn(
            "-n ${NAMESPACE:-$DEFAULT_NAMESPACE}",
            self._function_body(),
        )

    def test_the_dns_endpoint_flag_is_the_resolved_one(self):
        # gcloud rejects --dns-endpoint on clusters without an external DNS
        # endpoint, so the printed flag has to be the resolved one -- which
        # means gke_dns_endpoint_flag has to run first.
        body = self._function_body()
        printed = body.index(self._GET_CREDENTIALS)
        self.assertIn("${GKE_DNS_ENDPOINT_FLAG:+ ${GKE_DNS_ENDPOINT_FLAG}}", body)
        self.assertLess(
            body.index(self._FLAG_RESOLUTION),
            printed,
            "the command reads GKE_DNS_ENDPOINT_FLAG, so it must be resolved above it",
        )
        self.assertNotIn(
            " --dns-endpoint",
            body[printed : printed + 400],
            "the printed flag must be the resolved one",
        )

    def test_it_says_how_to_add_a_chat_platform_later(self):
        body = self._function_body()
        self.assertIn("--enable-google-chat", body)
        self.assertIn("--enable-slack", body)

    def _function_body(self):
        """The function's text alone.

        Some of these strings also appear in the completion banner, so matching
        against the whole file would pass on a body that had lost the line.
        """
        start = self.source.index(self._FUNCTION)
        return self.source[start : self.source.index("\n  }\n", start)]


class BannerColourVariablesAreDefinedTest(unittest.TestCase):
    """Every C_* install.sh interpolates is one install.sh itself defines.

    install.sh does not source scripts/installer/common.sh, which declares a
    wider palette (C_WHITE among it). Under `set -Eeuo pipefail` naming one of
    those is not a cosmetic slip: the unset variable aborts the run at the line
    that reads it, and most of this palette is used in the completion banner --
    so the failure lands after a successful apply, on the last thing an
    operator sees.
    """

    def test_no_undefined_colour_is_interpolated(self):
        source = _INSTALL_SH.read_text()
        used = set(re.findall(r"\$\{(C_[A-Z_]+)\}", source))
        used |= set(re.findall(r"\$(C_[A-Z_]+)\b", source))
        defined = set(re.findall(r"\b(C_[A-Z_]+)=", source))
        self.assertEqual(
            sorted(used - defined),
            [],
            "install.sh interpolates colour variables it does not define; "
            "they come from scripts/installer/common.sh, which it does not source",
        )


class ScopeKeysAreRecordedAndWarnedTest(unittest.TestCase):
    """The scope flags follow the install.env contract every other key does.

    A first install records the five keys, empty included, so the file says
    where a project is declared. A re-run never rewrites the file, so a flag
    that disagrees with it gets the same one-run warning --agent-namespace and
    --enable-gke-backup-plan get, naming the line to add and the consequence:
    the next full upgrade regenerates from the file and drops the project.
    """

    def _run(self, script, env=None):
        return subprocess.run(
            ["bash", "-c",
             f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
             'source scripts/installer/installer_common.sh\n'
             'resolve_shared_defaults\n'
             'PARAM_DRY_RUN=false; PARAM_MEMORY=file\n' + script],
            capture_output=True, text=True,
            # The drift keys scrubbed for the same reason DomainScopedFlagsTest
            # scrubs them: this class drives bootstrap_install_env_file over a
            # file recording only scope keys, and the silence-asserting cases
            # here would see the new drift branch warn about a flag the shell
            # supplied. No case in this class passes either key through `env=`.
            env=_env_without_ambient_drift_keys({
                "PROJECT_ID": "p", "CLUSTER_NAME": "c", "REGION": "us-central1",
                **(env or {}),
            }, env),
            cwd=str(_REPO_ROOT),
        )

    def test_a_first_install_records_the_eight_keys_even_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "new.install.env"
            loaded = pathlib.Path(tmp) / "loaded.install.env"
            loaded.write_text("")
            loaded.chmod(0o600)
            # Exported after the load, as main() exports the flags' values: the
            # loader drops an inherited key once an install.env exists.
            proc = self._run(
                'export SCOPE_PROJECTS="payments-prod payments-staging" SCOPE_FOLDERS="123456789012" SCOPE_ORGANIZATIONS="" SCOPE_SHARED_VPC_HOSTS="shared-net-host" SCOPE_METRICS_SCOPES="" SCOPE_EXCLUDE_PROJECTS="" SCOPE_EXCLUDE_CLUSTERS=""\n'
                f'bootstrap_install_env_file "{dest}" some-tag >/dev/null\ncat "{dest}"',
                env={"KUBE_AGENTS_INSTALL_ENV": str(loaded)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_PROJECTS=payments-prod\\ payments-staging$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_FOLDERS=123456789012$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_ORGANIZATIONS=''$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_SHARED_VPC_HOSTS=shared-net-host$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_METRICS_SCOPES=''$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_MAX_PROJECTS=''$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_EXCLUDE_PROJECTS=''$", re.MULTILINE))
            self.assertRegex(proc.stdout, re.compile(r"^SCOPE_EXCLUDE_CLUSTERS=''$", re.MULTILINE))

    def test_an_inherited_scope_key_is_dropped_once_install_env_exists(self):
        # The hazard load_install_env closes for the other front doors: a
        # shell-exported value applied for one run over a file that does not
        # record it is dropped again by the next run. A file that carries the
        # key sets it; a first install (no file) keeps the environment.
        probe = ('echo "P=${PARAM_SCOPE_PROJECTS:-unset} F=${PARAM_SCOPE_FOLDERS:-unset} O=${PARAM_SCOPE_ORGANIZATIONS:-unset} '
                 'H=${PARAM_SCOPE_SHARED_VPC_HOSTS:-unset} M=${PARAM_SCOPE_METRICS_SCOPES:-unset} '
                 'X=${PARAM_SCOPE_EXCLUDE_PROJECTS:-unset} C=${PARAM_SCOPE_EXCLUDE_CLUSTERS:-unset}"')
        stray = {"SCOPE_PROJECTS": "stray-project", "SCOPE_FOLDERS": "111", "SCOPE_ORGANIZATIONS": "222",
                 "SCOPE_SHARED_VPC_HOSTS": "stray-host", "SCOPE_METRICS_SCOPES": "stray-scope",
                 "SCOPE_EXCLUDE_PROJECTS": "*-stray", "SCOPE_EXCLUDE_CLUSTERS": "s/l/c"}
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\n")
            env_file.chmod(0o600)
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{probe}'],
                capture_output=True, text=True, cwd=str(_REPO_ROOT),
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file), **stray}),
            )
            self.assertIn("P=unset F=unset O=unset H=unset M=unset X=unset C=unset", proc.stdout, proc.stderr)
            env_file.write_text("PROJECT_ID=p\nSCOPE_PROJECTS=from-the-file\n")
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{probe}'],
                capture_output=True, text=True, cwd=str(_REPO_ROOT),
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(env_file), **stray}),
            )
            self.assertIn("P=from-the-file F=unset O=unset H=unset M=unset X=unset C=unset", proc.stdout, proc.stderr)
        # No file: a first install seeds from the environment and records it.
        with tempfile.TemporaryDirectory() as tmp:
            script_copy = pathlib.Path(tmp) / "install.sh"
            script_copy.write_text(_INSTALL_SH.read_text())
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{script_copy}"\n{probe}'],
                capture_output=True, text=True, cwd=tmp,
                env=get_isolated_test_env(overrides={"HOME": tmp, **stray}),
            )
            self.assertIn("P=stray-project F=111 O=222 H=stray-host M=stray-scope X=*-stray C=s/l/c", proc.stdout, proc.stderr)

    def test_a_flag_that_disagrees_with_the_recorded_file_warns_and_names_the_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = pathlib.Path(tmp) / "install.env"
            existing.write_text("SCOPE_PROJECTS=payments-prod\n")
            existing.chmod(0o600)
            proc = self._run(
                'PARAM_SCOPE_PROJECTS="payments-prod,payments-staging"\n'
                f'bootstrap_install_env_file "{existing}" some-tag',
                env={"KUBE_AGENTS_INSTALL_ENV": str(existing)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout + proc.stderr
            self.assertIn("--scope-projects=payments-prod,payments-staging applies to this run only", out)
            self.assertIn("records SCOPE_PROJECTS=payments-prod", out)
            self.assertIn("retired over the reconcile's next two clean runs", out)
            # Spelled as install.env records it (%q), so the line pastes back as is.
            self.assertIn("Set SCOPE_PROJECTS=payments-prod\\,payments-staging in", out)
            self.assertEqual(existing.read_text(), "SCOPE_PROJECTS=payments-prod\n")
        # A folder flag gets the same warning against a file that records none.
        with tempfile.TemporaryDirectory() as tmp:
            existing = pathlib.Path(tmp) / "install.env"
            existing.write_text("SCOPE_PROJECTS=payments-prod\n")
            existing.chmod(0o600)
            proc = self._run(
                'PARAM_SCOPE_FOLDERS="123456789012"\n'
                f'bootstrap_install_env_file "{existing}" some-tag',
                env={"KUBE_AGENTS_INSTALL_ENV": str(existing)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout + proc.stderr
            self.assertIn("--scope-folders=123456789012 applies to this run only", out)
            self.assertIn("Set SCOPE_FOLDERS=123456789012 in", out)

    def test_the_remedy_for_a_space_separated_flag_pastes_back_as_one_assignment(self):
        # The scope keys are the first list-valued values through the warning;
        # printed bare, `Set SCOPE_PROJECTS=a b in ...` would source as the
        # command `b` with SCOPE_PROJECTS=a in its environment.
        with tempfile.TemporaryDirectory() as tmp:
            existing = pathlib.Path(tmp) / "install.env"
            existing.write_text("SCOPE_PROJECTS=payments-prod\n")
            existing.chmod(0o600)
            proc = self._run(
                'PARAM_SCOPE_PROJECTS="payments-prod payments-staging"\n'
                f'bootstrap_install_env_file "{existing}" some-tag',
                env={"KUBE_AGENTS_INSTALL_ENV": str(existing)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout + proc.stderr
            # The value carries a backslash-escaped space, so the remedy is one
            # assignment, pinned verbatim as printed.
            remedy = "SCOPE_PROJECTS=payments-prod\\ payments-staging"
            self.assertIn(f"Set {remedy} in ", out)
            # And the assignment as printed round-trips through a sourcing shell.
            check = subprocess.run(
                ["bash", "-c", f'set -eu; {remedy}; printf "%s" "$SCOPE_PROJECTS"'],
                capture_output=True, text=True,
            )
            self.assertEqual(check.stdout, "payments-prod payments-staging")

    def test_a_run_without_a_scope_flag_over_a_recorded_file_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = pathlib.Path(tmp) / "install.env"
            existing.write_text("SCOPE_PROJECTS=payments-prod\nSCOPE_EXCLUDE_CLUSTERS=p/l/c\n")
            existing.chmod(0o600)
            proc = self._run(
                f'bootstrap_install_env_file "{existing}" some-tag',
                env={"KUBE_AGENTS_INSTALL_ENV": str(existing)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("applies to this run only", proc.stdout + proc.stderr)

    def test_an_empty_scope_flag_is_refused_at_parse_time(self):
        # Applied, an empty flag would drop every scoped project for one run
        # while install.env still named them; the file is where a scope is
        # emptied on purpose.
        for flag, key in (("--scope-projects", "SCOPE_PROJECTS"),
                          ("--scope-folders", "SCOPE_FOLDERS"),
                          ("--scope-organizations", "SCOPE_ORGANIZATIONS"),
                          ("--scope-shared-vpc-hosts", "SCOPE_SHARED_VPC_HOSTS"),
                          ("--scope-metrics-scopes", "SCOPE_METRICS_SCOPES"),
                          ("--scope-max-projects", "SCOPE_MAX_PROJECTS"),
                          ("--scope-exclude-projects", "SCOPE_EXCLUDE_PROJECTS"),
                          ("--scope-exclude-clusters", "SCOPE_EXCLUDE_CLUSTERS"),
                          ("--scoped-sa-pool-max-accounts", "SCOPED_SA_POOL_MAX_ACCOUNTS")):
            for value in ("", ",", " ", " , "):
                with self.subTest(flag=flag, value=value):
                    proc = subprocess.run(
                        ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\nparse_args {shlex.quote(flag + "=" + value)}\necho REACHED'],
                        capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
                    )
                    self.assertNotIn("REACHED", proc.stdout)
                    out = proc.stdout + proc.stderr
                    self.assertIn(f"{flag}= was given an empty value", out)
                    # The remedy names the flag's own key: an operator clearing an
                    # exclusion must not be told to empty the project list.
                    self.assertIn(f"set {key}= (empty) in install.env", out)

    def test_the_flags_are_in_the_help_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ["bash", str(_INSTALL_SH), "--help"],
                capture_output=True, text=True, cwd=str(_REPO_ROOT),
                env=get_isolated_test_env(overrides={"KUBE_AGENTS_LOCK_FILE": str(pathlib.Path(tmp) / "test.lock")}),
            )
        help_text = proc.stdout + proc.stderr
        for flag in ("--scope-projects=IDS", "--scope-folders=IDS", "--scope-organizations=IDS",
                     "--scope-shared-vpc-hosts=IDS", "--scope-metrics-scopes=IDS", "--scope-max-projects=N",
                     "--scope-exclude-projects=IDS", "--scope-exclude-clusters=TRIPLES",
                     "--scoped-sa-pool-enabled[=BOOL]", "--scoped-sa-pool-max-accounts=N"):
            with self.subTest(flag=flag):
                self.assertIn(flag, help_text)


class ScopeCheckWiringTest(unittest.TestCase):
    """install.sh runs the pre-apply scope check where it is about to apply
    and can read: before the step-11 summary and the confirmation, after its
    own credentials fetch, for a run that will apply (a first install has no
    cluster; --dry-run and --generate-only apply nothing); and the Day-2
    menu's Save & Apply, which fetches a context of its own first. The CRD
    apply sits at step 12 and in the menu, after the check and before the apply."""

    def setUp(self):
        self.text = _INSTALL_SH.read_text()

    def test_the_check_runs_after_a_fetch_and_before_the_summary_only_for_an_applying_run(self):
        ownership = self.text.index("check_service_account_ownership || exit 1\n  # For the same reason")
        gate = self.text.index('if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ] && [ "$PARAM_DRY_RUN" != "true" ] && [ "$PARAM_GENERATE_ONLY" != "true" ]; then')
        fetch = self.text.index('gcloud container clusters get-credentials "$cluster_name" --location "$region" \\\n      --project "$project_id" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || true\n    isolate_kubeconfig || true\n    refuse_apply_over_undeclared_scope')
        check = self.text.index('refuse_apply_over_undeclared_scope "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1\n  fi\n')
        summary = self.text.index('print_step "11. Pre-Flight Configuration Summary"')
        self.assertLess(ownership, gate)
        self.assertLess(gate, fetch)
        self.assertLess(fetch, check)
        self.assertLess(check, summary)

    def test_the_container_preflight_mode_follows_the_route(self):
        # A first install has no cluster to read a CR from, but it does bind a
        # declared folder with this identity, so the container preflight is
        # outside the existing-cluster gate and skipped only by --dry-run. A
        # run that will apply is refused, a run that hands the apply to
        # lifecycle.sh only warns, and the interactive run is checked at the
        # (Y/n/g) prompt, where its route is known, so the g answer is the same
        # choice as the flag and a Y still refuses before step 12.
        gate_end = self.text.index('refuse_apply_over_undeclared_scope "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1\n  fi\n')
        # The sink preflight rides the same route, one line under each call.
        preflight = self.text.index(
            'if [ "$PARAM_DRY_RUN" != "true" ]; then\n'
            '    if [ "$PARAM_GENERATE_ONLY" = "true" ]; then\n'
            '      check_scope_container_access "$SCOPE_CHECK_MODE_WARN"\n'
            '      check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"\n'
            '    elif [ "$PARAM_NON_INTERACTIVE" = "true" ]; then\n'
            '      check_scope_container_access || exit 1\n'
            '      check_scope_export_sink_access || exit 1\n'
            '    fi\n'
            '  fi\n')
        summary = self.text.index('print_step "11. Pre-Flight Configuration Summary"')
        self.assertLess(gate_end, preflight)
        self.assertLess(preflight, summary)
        prompt = self.text.index('prompt_read "\\nProceed with automated GKE cluster & Platform Agent provisioning? (Y/n/g)"')
        yes = self.text.index('      [Yy])\n', prompt)
        yes_check = self.text.index('check_scope_container_access || exit 1\n        check_scope_export_sink_access || exit 1\n', yes)
        g = self.text.index('      [Gg])\n', prompt)
        g_check = self.text.index('check_scope_container_access "$SCOPE_CHECK_MODE_WARN"\n        check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"\n', g)
        step12 = self.text.index('print_step "12. Applying the Install (Terraform + Helm)"')
        self.assertLess(summary, prompt)
        self.assertLess(yes, yes_check)
        self.assertLess(yes_check, g)
        self.assertLess(g, g_check)
        self.assertLess(g_check, step12)

    def test_the_crds_are_applied_at_step_12_before_the_apply_on_the_one_fetched_context(self):
        # INSTALL.md names a re-run and the menu as the way to change
        # configuration; Helm never upgrades CRDs, so a field the served schema
        # lacked would be pruned from the CR, and stay pruned. The context is
        # the one fetched before the summary: main() fetches once for an
        # existing cluster, not again at step 12.
        step12 = self.text.index('print_step "12. Applying the Install (Terraform + Helm)"')
        clear = self.text.index('clear_failed_initial_helm_release "$KUBE_AGENTS_HELM_RELEASE" "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1')
        crds = self.text.index('apply_crd_upgrades "$repo_dir"\n  fi\n')
        apply = self.text.index('run_lifecycle_apply "$repo_dir" "$provisioning_log"')
        self.assertLess(step12, clear)
        self.assertLess(clear, crds)
        self.assertLess(crds, apply)
        self.assertNotIn("refuse_apply_over_undeclared_scope", self.text[step12:apply])
        main_fetch = 'gcloud container clusters get-credentials "$cluster_name" --location "$region" \\\n      --project "$project_id" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || true'
        self.assertEqual(self.text.count(main_fetch), 1)

    def test_the_menu_fetches_a_context_then_checks_then_applies_the_crds_before_its_apply(self):
        menu = self.text[self.text.index("run_menu_system()"):]
        fetch = menu.index('gcloud container clusters get-credentials "$cluster_name" --location "$REGION"')
        check = menu.index('refuse_apply_over_undeclared_scope "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1')
        preflight = menu.index('check_scope_container_access || exit 1')
        sinks = menu.index('check_scope_export_sink_access || exit 1')
        crds = menu.index('apply_crd_upgrades "$repo_dir"')
        apply = menu.index('run_lifecycle_apply "$repo_dir" "/tmp/kube-agents-apply-')
        self.assertLess(fetch, check)
        self.assertLess(check, preflight)
        self.assertLess(preflight, sinks)
        self.assertLess(sinks, crds)
        self.assertLess(crds, apply)

    def test_the_selector_apis_are_enabled_where_the_apply_is_about_to_run(self):
        # The plan-time resolution of a Shared VPC host or Metrics Scope reads
        # three APIs the apply is what enables, so a first install enables
        # them first: after the generate-only route has left, before the
        # apply; and in the menu's re-apply, after the checks, before the CRDs.
        handoff = self.text.index('print_generate_only_handoff "$repo_dir" "$project_id" "$cluster_name" "$region" "$tfvars_file"')
        step12 = self.text.index('print_step "12. Applying the Install (Terraform + Helm)"')
        enable = self.text.index('enable_scope_selector_apis "$project_id"')
        apply = self.text.index('run_lifecycle_apply "$repo_dir" "$provisioning_log"')
        self.assertLess(handoff, step12)
        self.assertLess(step12, enable)
        self.assertLess(enable, apply)
        menu_check = self.text.index('        check_scope_container_access || exit 1\n        check_scope_export_sink_access || exit 1\n        enable_scope_selector_apis "$PROJECT_ID"\n        apply_crd_upgrades "$repo_dir"')
        self.assertLess(menu_check, handoff)

    def test_the_dry_run_plan_goes_through_lifecycle_s_filter(self):
        # A dry run against an existing install plans the helm_release, whose
        # metadata repeats every chart value; a failed refresh prints the
        # values in a diagnostic on stderr. The plan runs through lifecycle.sh's
        # run_redacted, which filters both streams, as every other plan does.
        plan = self.text.index('print_info "Previewing the resources a real run would create (terraform plan)..."')
        block = self.text[plan:self.text.index("\n        )\n", plan)]
        self.assertIn("KUBE_AGENTS_SOURCE_ONLY=true source ./lifecycle.sh", block)
        self.assertIn("run_redacted terraform plan -input=false -lock=false", block)
        self.assertNotIn("\n          terraform plan", block)

    def test_lifecycle_s_filter_sources_cleanly_inside_the_installer(self):
        # Sourced in the dry run's subshell after install.sh, lifecycle.sh must
        # not trip over a readonly name install.sh already set, and its
        # run_redacted must filter a diagnostic on stderr.
        fake = "fake-dry-run-key-13579"
        diag = (
            "\u2577\n"
            "\u2502 Error: Provider produced inconsistent result after apply\n"
            "\u2502 When applying changes to helm_release.kube_agents[0], provider\n"
            "\u2502 new value: .metadata.values: was\n"
            f'\u2502 cty.StringVal("{{\\"api_key\\":\\"{fake}\\"}}")\n'
            "\u2575\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            errors = pathlib.Path(tmp) / "diag.txt"
            errors.write_text(diag)
            comp = _REPO_ROOT / "terraform" / "examples" / "full-install"
            script = (
                f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
                f'( cd "{comp}"; KUBE_AGENTS_SOURCE_ONLY=true source ./lifecycle.sh; '
                f'run_redacted bash -c \'cat "{errors}" >&2; exit 3\' ) || echo "rc=$?"\n'
            )
            result = _run_installer_bash(script, get_isolated_test_env(), cwd=_REPO_ROOT)
        both = result.stdout + result.stderr
        self.assertIn("rc=3", result.stdout, both)
        self.assertNotIn(fake, both)
        self.assertIn("hidden by lifecycle.sh", both)

    def test_the_dry_run_skips_its_plan_while_a_selector_api_is_off(self):
        # A dry run enables nothing, so with a selector declared and one of
        # the three APIs off its plan would be refused for a reason the real
        # run, which enables them prior to apply, does not have: it skips the
        # plan with the command instead, beside the other known-postcondition
        # skips, and a listing that failed lets the plan speak.
        # Gated on the helper that knows every read the plan makes, so a pool
        # armed beside a folder (which reads the Asset API) is covered too.
        branch = self.text.index('elif [ -n "$(scope_selector_apis)" ] \\\n        && missing_apis="$(scope_selector_apis_missing "$project_id")" && [ -n "$missing_apis" ]; then')
        node_pools = self.text.index('elif ! is_existing_cluster_node_pools_satisfied "$project_id" "$cluster_name" "$region"; then')
        plan = self.text.index('print_info "Previewing the resources a real run would create (terraform plan)..."')
        self.assertLess(node_pools, branch)
        self.assertLess(branch, plan)
        self.assertIn('print_warning "Dry-run: skipping terraform plan because ${missing_apis// /, } is not enabled in project', self.text[branch:plan])
        self.assertIn('$(scope_selector_apis_reason)', self.text[branch:plan],
                      "the dry-run warning does not take its reason from the helper, so it names only the selectors")
        self.assertIn('gcloud services enable ${missing_apis} --project=${project_id}', self.text[branch:plan])

    def test_the_generate_only_handoff_names_the_asset_api_when_the_pool_is_armed_beside_a_folder(self):
        # The plan lists a folder's members for the pool through the Asset
        # API, which the apply is what enables, so the handoff names it like
        # the selectors' APIs, and only then.
        cmd_template = """
{source}
PROJECT_ID="test-proj"
CLUSTER_NAME="test-cluster"
INSTALL_ENV_FILE="/tmp/test/install.env"
export SCOPE_FOLDERS="123456789012"
export SCOPED_SA_POOL_ENABLED="{armed}"
print_generate_only_handoff "/tmp/test-repo" "test-proj" "test-cluster" "us-central1" "/tmp/test-repo/terraform/examples/full-install/terraform.tfvars"
"""
        line = "gcloud services enable cloudasset.googleapis.com --project=test-proj"
        with tempfile.TemporaryDirectory() as tmp:
            empty = pathlib.Path(tmp) / "install.env"
            empty.write_text("")
            def run(armed):
                setup = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n' + cmd_template.format(source=_SOURCE_INSTALLER_COMMON, armed=armed)
                return _run_installer_bash(setup, get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty)}), cwd=_REPO_ROOT)
            proc = run("true")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(line, proc.stdout, proc.stderr)
            self.assertIn("scoped service account pool", proc.stdout)
            proc = run("false")
            self.assertNotIn("cloudasset", proc.stdout, proc.stderr)

    def test_the_generate_only_handoff_names_the_selector_apis_only_when_a_selector_is_declared(self):
        cmd_template = """
{source}
PROJECT_ID="test-proj"
CLUSTER_NAME="test-cluster"
INSTALL_ENV_FILE="/tmp/test/install.env"
export SCOPE_METRICS_SCOPES="{scope}"
print_generate_only_handoff "/tmp/test-repo" "test-proj" "test-cluster" "us-central1" "/tmp/test-repo/terraform/examples/full-install/terraform.tfvars"
"""
        # A Metrics Scope alone: the two APIs its reads use, not the Compute API a host's would.
        line = "gcloud services enable cloudresourcemanager.googleapis.com monitoring.googleapis.com --project=test-proj"
        with tempfile.TemporaryDirectory() as tmp:
            empty = pathlib.Path(tmp) / "install.env"
            empty.write_text("")
            def run(scope):
                setup = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n' + cmd_template.format(source=_SOURCE_INSTALLER_COMMON, scope=scope)
                return _run_installer_bash(setup, get_isolated_test_env(overrides={"KUBE_AGENTS_INSTALL_ENV": str(empty)}), cwd=_REPO_ROOT)
            proc = run("observability-hub")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(line, proc.stdout)
            self.assertIn("enable them first, or the plan is refused", proc.stdout)
            # Above the apply it has to precede, for an operator pasting top to bottom.
            self.assertLess(proc.stdout.index(line), proc.stdout.index("./lifecycle.sh apply"))
            proc = run("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(line, proc.stdout)

    def test_the_menu_refuses_a_scope_flag(self):
        # The pool flags are refused the same way: the menu regenerates from
        # install.env after the pool keys are unset, so a typed
        # --scoped-sa-pool-enabled=true would be validated and then dropped
        # without a word, the operator believing the pool armed.
        for flag in ("--scope-projects=p", "--scoped-sa-pool-enabled=true", "--scoped-sa-pool-max-accounts=7"):
            proc = subprocess.run(
                ["bash", "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\nparse_args --menu {flag}\necho "PASSED=$SCOPE_FLAG_PASSED"'],
                capture_output=True, text=True, env=get_isolated_test_env(), cwd=str(_REPO_ROOT),
            )
            self.assertIn("PASSED=true", proc.stdout, f"{flag}: {proc.stderr}")
        self.assertIn("--scoped-sa-pool-enabled", self.text[self.text.index("--menu takes no --scope-* flag"):][:600],
                      "the menu refusal does not name the pool flags it refuses")
        dispatch = self.text.index('if [ "${PARAM_MENU_MODE:-false}" = "true" ]; then')
        refusal = self.text.index("--menu takes no --scope-* flag")
        run = self.text.index("    run_menu_system\n    print_gateway_home_channel_unset_summary\n    exit 0")
        self.assertLess(dispatch, refusal)
        self.assertLess(refusal, run)

    def test_the_generate_only_handoff_says_the_check_does_not_run_there(self):
        # The one applying route with no live-scope check: the sentence is the
        # only guard, so it names every key the apply renders, not just the
        # projects, and says what to do.
        self.assertIn("The live-scope check does not run here", self.text)
        handoff = self.text[self.text.index("The live-scope check does not run here"):]
        handoff = handoff[:handoff.index("3. Out-of-Terraform post-apply steps")]
        for phrase in ("SCOPE_PROJECTS, SCOPE_FOLDERS,", "SCOPE_ORGANIZATIONS, SCOPE_SHARED_VPC_HOSTS, SCOPE_METRICS_SCOPES, SCOPE_MAX_PROJECTS and the two exclusions",
                       "the reconcile", "retires what it drops", "record it first", "preflight above does not refuse on this route"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, handoff)

    def test_the_generate_only_handoff_applies_the_crds_before_the_apply(self):
        # lifecycle.sh applies no CRDs; on an existing install a field the
        # served schema lacks would be pruned from the CR and never re-sent.
        handoff = self.text[self.text.index('2. Apply via lifecycle.sh'):]
        fetch = handoff.index("gcloud container clusters get-credentials ${cluster_name} --location ${region} --project ${project_id}")
        crds = handoff.index("kubectl --context $(gke_context_name) apply --server-side --force-conflicts -f ${repo_dir}/charts/kube-agents/crds/")
        apply = handoff.index("./lifecycle.sh apply")
        self.assertLess(fetch, crds)
        self.assertLess(crds, apply)
        # Before the CRDs, spec.mode for an operator before 0.32.0, as
        # apply_crd_upgrades sets it: the new CRD defaults an absent one to next.
        listing = handoff.index("kubectl --context $(gke_context_name) get ${PLATFORM_AGENT_CRD_NAME} --all-namespaces ")
        pin = handoff.index("kubectl --context $(gke_context_name) patch ${PLATFORM_AGENT_CRD_NAME} <name> -n <namespace> "
                            "--type=merge -p '${PLATFORM_AGENT_MODE_TODAY_PATCH}'")
        self.assertLess(fetch, listing)
        self.assertLess(listing, pin)
        self.assertLess(pin, crds)
        # Never the current context: every CRD apply this change ships names the install's own.
        self.assertNotIn("\n  kubectl apply --server-side", handoff[:apply])

    def test_python3_is_a_required_tool(self):
        self.assertIn("for tool in git gcloud kubectl gh helm jq terraform gke-gcloud-auth-plugin python3; do", self.text)


class EmptyArrayExpansionsAreGuardedTest(unittest.TestCase):
    """Three arrays that can be empty are expanded in the form bash 3.2 accepts.

    Under `set -u`, bash before 4.4 (macOS's /bin/bash is 3.2) reads the
    expansion of an empty array as an unbound variable. The behavioural tests
    for these sites cannot see the guard missing on the bash CI runs, so this
    pins the shape for the arrays named here, and for no other array: every
    `${name[@]}` or `${name[*]}` is the inner half of `${name[@]+"${name[@]}"}`.
    """

    # (file, array).
    GUARDED_ARRAYS = (
        (_INSTALL_SH, "ctx_flag"),
        (_INSTALL_SH, "segs"),
        (_REPO_ROOT / "uninstall.sh", "dispatch_args"),
    )

    def test_each_expansion_of_these_arrays_is_guarded(self):
        for path, array in self.GUARDED_ARRAYS:
            source = path.read_text()
            guarded = source.count(f'${{{array}[@]+"${{{array}[@]}}"}}')
            expansions = len(re.findall(rf"\$\{{{array}\[[@*]\]\}}", source))
            with self.subTest(file=path.name, array=array):
                self.assertGreaterEqual(guarded, 1)
                self.assertEqual(expansions, guarded, f"{path.name}: a bare expansion of {array} is back")


class StockoutInvestigatorPromptTest(unittest.TestCase):
    """Interactive prompt, menu toggle, summary, and default parity for Stockout Investigator."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._install_env = pathlib.Path(self._tmp.name) / "install.env"
        self._install_env.write_text("", encoding="utf-8")
        self._install_env.chmod(0o600)

    def _run_bash(self, body, extra_env=None, source_common=True):
        common_line = f"{_SOURCE_INSTALLER_COMMON}\n" if source_common else ""
        script = (
            f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n'
            f"{common_line}"
            f"{body}\n"
        )
        overrides = {"KUBE_AGENTS_INSTALL_ENV": str(self._install_env)}
        if extra_env:
            overrides.update(extra_env)
        env = get_isolated_test_env(overrides=overrides)
        return _run_installer_bash(script, env=env, cwd=_REPO_ROOT)

    def test_interactive_defaults_yes_when_home_channel_configured(self):
        cases = (
            ("gchat", "true", "spaces/AAAA1234", "false", ""),
            ("slack", "false", "", "true", "C01234567"),
        )
        for label, g_on, g_home, s_on, s_home in cases:
            with self.subTest(platform=label):
                proc = self._run_bash(
                    f"""
resolve_shared_defaults
has_controlling_tty() {{ return 0; }}
PARAM_NON_INTERACTIVE=false
prompt_read() {{
  local prompt="$1" var="$2" default="${{3:-}}"
  echo "PROMPT=$prompt DEFAULT=$default"
  printf -v "$var" '%s' "$default"
}}
prompt_stockout_investigator "{g_on}" "{g_home}" "{s_on}" "{s_home}" "proj-1"
echo "RESULT=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
"""
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("(Y/n)", proc.stdout)
                self.assertIn("DEFAULT=y", proc.stdout)
                self.assertIn("RESULT=true", proc.stdout)

    def test_interactive_defaults_no_without_enabled_home_channel(self):
        cases = (
            ("no_chat", "false", "", "false", ""),
            ("gchat_without_space", "true", "", "false", ""),
            ("chat_disabled_with_stale_home", "false", "spaces/AAAA1234", "false", "C01234567"),
        )
        for label, g_on, g_home, s_on, s_home in cases:
            with self.subTest(case=label):
                proc = self._run_bash(
                    f"""
resolve_shared_defaults
has_controlling_tty() {{ return 0; }}
PARAM_NON_INTERACTIVE=false
prompt_read() {{
  local prompt="$1" var="$2" default="${{3:-}}"
  echo "PROMPT=$prompt DEFAULT=$default"
  printf -v "$var" '%s' "$default"
}}
prompt_stockout_investigator "{g_on}" "{g_home}" "{s_on}" "{s_home}" "proj-1"
echo "RESULT=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
"""
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("(y/N)", proc.stdout)
                self.assertIn("DEFAULT=n", proc.stdout)
                self.assertIn("RESULT=false", proc.stdout)

    def test_interactive_accepts_explicit_override_and_skipped_with_flag_or_non_interactive(self):
        # Explicit 'y' without home channel enables; explicit 'n' with home channel disables.
        proc = self._run_bash(
            """
resolve_shared_defaults
has_controlling_tty() { return 0; }
PARAM_NON_INTERACTIVE=false
prompt_read() { printf -v "$2" '%s' "y"; }
prompt_stockout_investigator "false" "" "false" "" "proj-1"
echo "NO_HOME_YES=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
prompt_read() { printf -v "$2" '%s' "n"; }
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET=false
prompt_stockout_investigator "true" "spaces/AAAA1234" "false" "" "proj-1"
echo "HOME_NO=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("NO_HOME_YES=true", proc.stdout)
        self.assertIn("HOME_NO=false", proc.stdout)

        # CLI flag skips prompt; non-interactive keeps DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR=false.
        proc_skip = self._run_bash(
            """
has_controlling_tty() { return 0; }
prompt_read() { echo "UNEXPECTED_PROMPT"; return 1; }
parse_args --enable-stockout-investigator=false
resolve_shared_defaults
PARAM_NON_INTERACTIVE=false
prompt_stockout_investigator "true" "spaces/AAAA1234" "false" "" "proj-1"
echo "FLAG_FALSE=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"

PARAM_ENABLE_STOCKOUT_INVESTIGATOR=""
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED=false
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET=false
parse_args --non-interactive
resolve_shared_defaults
prompt_stockout_investigator "true" "spaces/AAAA1234" "false" "" "proj-1"
echo "NON_INTERACTIVE_RAW=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
echo "NON_INTERACTIVE_EFFECTIVE=${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}"
"""
        )
        self.assertEqual(proc_skip.returncode, 0, proc_skip.stderr + proc_skip.stdout)
        self.assertNotIn("UNEXPECTED_PROMPT", proc_skip.stdout)
        self.assertIn("FLAG_FALSE=false", proc_skip.stdout)
        self.assertIn("NON_INTERACTIVE_RAW=\n", proc_skip.stdout)
        self.assertIn("NON_INTERACTIVE_EFFECTIVE=false", proc_skip.stdout)

    def test_loaded_install_env_setting_sets_prompt_default(self):
        self._install_env.write_text("ENABLE_STOCKOUT_INVESTIGATOR=false\n", encoding="utf-8")
        proc = self._run_bash(
            """
resolve_shared_defaults
has_controlling_tty() { return 0; }
PARAM_NON_INTERACTIVE=false
prompt_read() {
  echo "DEFAULT=$3"
  printf -v "$2" '%s' "$3"
}
prompt_stockout_investigator "true" "spaces/AAAA1234" "false" "" "proj-1"
echo "RESULT=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("DEFAULT=n", proc.stdout)
        self.assertIn("RESULT=false", proc.stdout)

    def test_interactive_retries_on_invalid_input(self):
        proc = self._run_bash(
            """
resolve_shared_defaults
has_controlling_tty() { return 0; }
PARAM_NON_INTERACTIVE=false
ATTEMPT=0
prompt_read() {
  ATTEMPT=$((ATTEMPT + 1))
  case "$ATTEMPT" in
    1) printf -v "$2" '%s' "maybe" ;;
    2) printf -v "$2" '%s' "y" ;;
  esac
}
prompt_stockout_investigator "false" "" "false" "" "proj-1"
echo "RESULT=$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
"""
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("Please enter y or n.", proc.stdout + proc.stderr)
        self.assertIn("RESULT=true", proc.stdout)

    def test_day2_menu_toggles_and_saves_stockout_investigator(self):
        for initial, toggled, expected_msg in (
            ("false", "true", "GKE Stockout Investigator enabled!"),
            ("true", "false", "GKE Stockout Investigator disabled."),
        ):
            with self.subTest(initial=initial, toggled=toggled):
                self._install_env.write_text(
                    "PROJECT_ID=p\n"
                    "CLUSTER_NAME=c\n"
                    "REGION=us-central1\n"
                    "PLATFORM_AGENT_PERMISSION_SET=custom\n"
                    "PLATFORM_AGENT_CUSTOM_ROLES=roles/container.viewer\n"
                    f"ENABLE_STOCKOUT_INVESTIGATOR={initial}\n",
                    encoding="utf-8",
                )
                with tempfile.TemporaryDirectory() as repo_tmp:
                    proc = self._run_bash(
                        f"""
gcloud() {{ return 0; }}
has_controlling_tty() {{ return 0; }}
resolve_effective_image_tag() {{ return 0; }}
validate_immutable_ref() {{ return 0; }}
verify_local_source_ref() {{ return 0; }}
tf_state_chat_subscription_name() {{ return 0; }}
print_success() {{
  echo "$1"
  if [[ "$1" == *"Updated configuration saved to"* ]]; then
    exit 0
  fi
}}
STEP=0
prompt_menu() {{
  local var="${{!#}}"
  STEP=$((STEP + 1))
  case "$STEP" in
    1) printf -v "$var" '%s' "4" ;;
    2) printf -v "$var" '%s' "3" ;;
    3) printf -v "$var" '%s' "6" ;;
  esac
}}
export ENABLE_GVISOR="false"
run_menu_system "{repo_tmp}"
""",
                        source_common=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    self.assertIn(expected_msg, proc.stdout)
                    saved = self._install_env.read_text(encoding="utf-8")
                    self.assertIn(f"ENABLE_STOCKOUT_INVESTIGATOR={toggled}", saved)
                    self.assertIn("PLATFORM_AGENT_PERMISSION_SET=custom", saved)
                    self.assertIn("PLATFORM_AGENT_CUSTOM_ROLES=roles/container.viewer", saved)

    def test_step11_preflight_summary_shows_stockout_status(self):
        # Run Step 11 (dry-run main) both off (default non-interactive) and on (--enable-stockout-investigator)
        # with an isolated TemporaryDirectory for terraform artifacts so nothing writes into the checkout.
        # Step 13 completion summary coverage lives in test_step13_completion_summary_executes_stockout_status_branches.
        for enabled, expected in (
            (
                False,
                "Disabled (enable later with --enable-stockout-investigator, ENABLE_STOCKOUT_INVESTIGATOR=true in install.env, or ./install.sh --menu)",
            ),
            (True, "Enabled (Pub/Sub adapter + noScaleUp sink)"),
        ):
            with self.subTest(enabled=enabled):
                with tempfile.TemporaryDirectory() as kc_dir, tempfile.TemporaryDirectory() as tf_dir:
                    kubeconfig = pathlib.Path(kc_dir) / "kubeconfig"
                    kubeconfig.touch()
                    flag = "--enable-stockout-investigator" if enabled else ""
                    tfvars_before = _checkout_generated_tfvars()
                    proc = self._run_bash(
                        f"""
command() {{ return 0; }}
require_min_gcloud_version() {{ return 0; }}
require_min_terraform_version() {{ return 0; }}
acquire_source_repo() {{ printf -v "$1" "%s" "{_REPO_ROOT}"; }}
tf_compose_dir() {{ echo "{tf_dir}"; }}
gcloud() {{
  case "$*" in
    *"config get-value account"*) echo "user@example.com" ;;
    *"projects describe"*) echo "123456" ;;
    *"application-default print-access-token"*) return 1 ;;
    *"clusters describe"*) echo "NOT_FOUND" >&2; return 1 ;;
  esac
  return 0
}}
write_tfvars_from_state() {{ : > "$1"; }}
check_service_account_ownership() {{ return 0; }}
bootstrap_install_env_file() {{ return 0; }}
drop_stale_import_overrides() {{ :; }}
run_with_spinner() {{ return 0; }}
write_json_report() {{ echo "REPORT=$1"; }}
main --dry-run -y --gcp-project-id=test-proj --gke-cluster-name=test-cluster --gcp-region=us-central1 {flag}
""",
                        extra_env={"KUBECONFIG": str(kubeconfig)},
                        source_common=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    _assert_checkout_tfvars_untouched(self, tfvars_before)
                    self.assertIn("GKE Stockout Investigator:", proc.stdout)
                    self.assertIn(expected, proc.stdout)

    def test_step13_completion_summary_executes_stockout_status_branches(self):
        # Extract and directly execute the Step 13 summary snippet in bash so enabled and disabled lines are tested at runtime.
        install_text = _INSTALL_SH.read_text(encoding="utf-8")
        step13_full = install_text.split("# 13. Installation Summary & Next Steps", 1)[1]
        step13_summary = step13_full.split("  print_chat_setup_checklists", 1)[0]
        for enabled, expected in (
            ("true", "Enabled (monitoring cluster-autoscaler noScaleUp events)"),
            (
                "false",
                "Disabled (enable with --enable-stockout-investigator, ENABLE_STOCKOUT_INVESTIGATOR=true in install.env, or ./install.sh --menu)",
            ),
        ):
            with self.subTest(enabled=enabled):
                proc = self._run_bash(
                    f"""
project_id="proj-1"
project_number="123456"
cluster_name="cluster-1"
region="us-central1"
TFVARS_CLUSTER_MODE="autopilot"
cluster_mode="autopilot"
enable_gvisor="true"
model_provider="gemini"
model_default_name="gemini-2.5-pro"
permission_set="read-only"
google_chat_enabled="false"
slack_enabled="false"
PARAM_ENABLE_WEBUI="false"
PARAM_ENABLE_WEB_CONSOLE="false"
WEB_CONSOLE_ENABLED="false"
PARAM_ENABLE_STOCKOUT_INVESTIGATOR="{enabled}"
{step13_summary}
""",
                    source_common=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertIn("GKE Stockout Investigator:", proc.stdout)
                self.assertIn(expected, proc.stdout)

    def test_warn_unrecorded_interview_answers_reports_stockout_drift(self):
        # Recorded false -> true drifts; omitted -> true also drifts (absent resolves to false).
        for label, contents, expected_drift in (
            ("recorded_false_drifts_to_true", "ENABLE_STOCKOUT_INVESTIGATOR=false\n", True),
            ("omitted_key_drifts_to_true", "PROJECT_ID=p\n", True),
        ):
            with self.subTest(case=label):
                self._install_env.write_text(contents, encoding="utf-8")
                proc = self._run_bash(
                    f"""
has_controlling_tty() {{ return 0; }}
PARAM_NON_INTERACTIVE=false
PARAM_DRY_RUN=false
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED=false
export ENABLE_STOCKOUT_INVESTIGATOR=true
warn_unrecorded_interview_answers "{self._install_env}"
"""
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                if expected_drift:
                    self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=true", proc.stdout + proc.stderr)

        # Omitted key with false stays silent (matches default false); empty recorded key resolves to false too.
        for label, contents in (
            ("omitted_key_with_false", "PROJECT_ID=p\n"),
            ("empty_recorded_key_with_false", "ENABLE_STOCKOUT_INVESTIGATOR=\n"),
        ):
            with self.subTest(case=label):
                self._install_env.write_text(contents, encoding="utf-8")
                proc_silent = self._run_bash(
                    f"""
has_controlling_tty() {{ return 0; }}
PARAM_NON_INTERACTIVE=false
PARAM_DRY_RUN=false
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED=false
export ENABLE_STOCKOUT_INVESTIGATOR=false
warn_unrecorded_interview_answers "{self._install_env}"
"""
                )
                self.assertEqual(proc_silent.returncode, 0, proc_silent.stderr + proc_silent.stdout)
                self.assertNotIn("ENABLE_STOCKOUT_INVESTIGATOR", proc_silent.stdout + proc_silent.stderr)

        # Empty recorded key with interactive Yes drifts; interactive No over exported true + omitted key also drifts.
        for label, contents, shell_val, chosen_val, expected_line in (
            (
                "empty_recorded_drifts_to_true",
                "ENABLE_STOCKOUT_INVESTIGATOR=\n",
                "",
                "true",
                "ENABLE_STOCKOUT_INVESTIGATOR=true",
            ),
            (
                "interactive_no_over_exported_true_drifts",
                "PROJECT_ID=p\n",
                "true",
                "false",
                "ENABLE_STOCKOUT_INVESTIGATOR=false",
            ),
        ):
            with self.subTest(case=label):
                self._install_env.write_text(contents, encoding="utf-8")
                proc_drift = self._run_bash(
                    f"""
has_controlling_tty() {{ return 0; }}
PARAM_NON_INTERACTIVE=false
PARAM_DRY_RUN=false
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED=false
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE=true
SHELL_ENABLE_STOCKOUT_INVESTIGATOR="{shell_val}"
export ENABLE_STOCKOUT_INVESTIGATOR="{chosen_val}"
warn_unrecorded_interview_answers "{self._install_env}"
"""
                )
                self.assertEqual(proc_drift.returncode, 0, proc_drift.stderr + proc_drift.stdout)
                self.assertIn(expected_line, proc_drift.stdout + proc_drift.stderr)

    def test_warn_flag_beats_unrecorded_file_value_for_stockout_flag(self):
        # Passing --enable-stockout-investigator over an omitted or false install.env warns in bootstrap_install_env_file.
        for label, contents, args in (
            ("flag_true_over_omitted", "PROJECT_ID=p\n", "--enable-stockout-investigator"),
            ("flag_true_over_false", "ENABLE_STOCKOUT_INVESTIGATOR=false\n", "--enable-stockout-investigator"),
            ("flag_false_over_true", "ENABLE_STOCKOUT_INVESTIGATOR=true\n", "--enable-stockout-investigator=false"),
        ):
            with self.subTest(case=label):
                self._install_env.write_text(contents, encoding="utf-8")
                proc = self._run_bash(
                    f"""
parse_args -y {args}
resolve_shared_defaults
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
                )
                combined = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, combined)
                self.assertIn("--enable-stockout-investigator=", combined)
                self.assertIn("upgrade.sh takes no such flag", combined)
                self.assertNotIn("every later install.sh and upgrade.sh run", combined)

        # --enable-stockout-investigator=false over an omitted key agrees with default false -> silent.
        self._install_env.write_text("PROJECT_ID=p\n", encoding="utf-8")
        proc_false_omitted = self._run_bash(
            f"""
parse_args -y --enable-stockout-investigator=false
resolve_shared_defaults
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
        )
        self.assertEqual(proc_false_omitted.returncode, 0, proc_false_omitted.stderr + proc_false_omitted.stdout)
        self.assertNotIn("ENABLE_STOCKOUT_INVESTIGATOR", proc_false_omitted.stdout + proc_false_omitted.stderr)
        self.assertNotIn("applies to this run only", proc_false_omitted.stdout + proc_false_omitted.stderr)

        # Exported ENABLE_STOCKOUT_INVESTIGATOR=true on non-interactive run over omitted key (even on a TTY) MUST warn once.
        self._install_env.write_text("PROJECT_ID=p\n", encoding="utf-8")
        proc_exported_on = self._run_bash(
            f"""
has_controlling_tty() {{ return 0; }}
parse_args -y
resolve_shared_defaults
export ENABLE_STOCKOUT_INVESTIGATOR="$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
            extra_env={"ENABLE_STOCKOUT_INVESTIGATOR": "true"},
        )
        combined_exp = proc_exported_on.stdout + proc_exported_on.stderr
        self.assertEqual(proc_exported_on.returncode, 0, combined_exp)
        self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=true applies to this run only", combined_exp)
        self.assertIn("records no ENABLE_STOCKOUT_INVESTIGATOR", combined_exp)
        self.assertIn("deletes the Log Router sink", combined_exp)
        self.assertNotIn("This run applied answers", combined_exp)

        # --enable-stockout-investigator=true over exported false + omitted key attributes the shell export.
        self._install_env.write_text("PROJECT_ID=p\n", encoding="utf-8")
        proc_true_over_export_false = self._run_bash(
            f"""
has_controlling_tty() {{ return 0; }}
parse_args -y --enable-stockout-investigator
resolve_shared_defaults
export ENABLE_STOCKOUT_INVESTIGATOR="$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
            extra_env={"ENABLE_STOCKOUT_INVESTIGATOR": "false"},
        )
        combined_true_exp_false = proc_true_over_export_false.stdout + proc_true_over_export_false.stderr
        self.assertEqual(proc_true_over_export_false.returncode, 0, combined_true_exp_false)
        self.assertIn("--enable-stockout-investigator=true applies to this run only", combined_true_exp_false)
        self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=false this shell exports", combined_true_exp_false)
        self.assertNotIn("This run applied answers", combined_true_exp_false)

        # --enable-stockout-investigator=false over an exported ENABLE_STOCKOUT_INVESTIGATOR=true MUST warn.
        self._install_env.write_text("PROJECT_ID=p\n", encoding="utf-8")
        proc_false_over_export = self._run_bash(
            f"""
has_controlling_tty() {{ return 0; }}
parse_args -y --enable-stockout-investigator=false
resolve_shared_defaults
export ENABLE_STOCKOUT_INVESTIGATOR="$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
            extra_env={"ENABLE_STOCKOUT_INVESTIGATOR": "true"},
        )
        combined_false_exp = proc_false_over_export.stdout + proc_false_over_export.stderr
        self.assertEqual(proc_false_over_export.returncode, 0, combined_false_exp)
        self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=true this shell exports", combined_false_exp)

        # No flag passed over an omitted key must remain silent even after resolve_shared_defaults.
        self._install_env.write_text("PROJECT_ID=p\n", encoding="utf-8")
        proc_quiet = self._run_bash(
            f"""
parse_args -y
resolve_shared_defaults
bootstrap_install_env_file "{self._install_env}" v1.2.3
""",
        )
        self.assertEqual(proc_quiet.returncode, 0, proc_quiet.stderr + proc_quiet.stdout)
        self.assertNotIn("ENABLE_STOCKOUT_INVESTIGATOR", proc_quiet.stdout + proc_quiet.stderr)

    def test_menu_rejects_enable_stockout_investigator_flag(self):
        for flag in ("--enable-stockout-investigator", "--enable-stockout-investigator=false"):
            with self.subTest(flag=flag):
                proc = self._run_bash(
                    f"""
run_menu_system() {{ echo "SHOULD_NOT_RUN"; }}
main --menu {flag}
""",
                )
                combined = proc.stdout + proc.stderr
                self.assertNotEqual(proc.returncode, 0, combined)
                self.assertIn("--menu takes no --enable-stockout-investigator", combined)
                self.assertIn("Option 4 -> Option 3", combined)
                self.assertNotIn("SHOULD_NOT_RUN", combined)


class EventWatcherSummaryTest(unittest.TestCase):
    """The closing summary's lines on alerts: whether the event watcher runs,
    and the daily alert ceilings in force with the keys that change them."""

    _CEILING_KEYS = ("ALERT_DAILY_LIMIT_CRITICAL", "ALERT_DAILY_LIMIT_WARNING", "ALERT_DAILY_LIMIT_DRIFT")
    _SESSION_SERVER = _REPO_ROOT / "agents" / "platform" / "scripts" / "session_kv_server.py"
    _CEILING_PAGE = _REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "concepts" / "chatops.md"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._install_env = pathlib.Path(self._tmp.name) / "install.env"
        self._install_env.write_text("", encoding="utf-8")
        self._install_env.chmod(0o600)

    def _run_bash(self, body, ceilings=None):
        script = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_INSTALL_SH}"\n{_SOURCE_INSTALLER_COMMON}\n{body}\n'
        env = get_isolated_test_env(
            overrides={"KUBE_AGENTS_INSTALL_ENV": str(self._install_env), "KUBECONFIG": os.devnull, **(ceilings or {})},
            absent=self._CEILING_KEYS,
        )
        return _run_installer_bash(script, env=env, cwd=_REPO_ROOT)

    _DRIFT_ON = "platform-agent||true||"
    _DRIFT_OFF = "platform-agent||||"

    def _summary(self, state=_DRIFT_ON, ceilings=None):
        """state is live_event_watcher_state's answer: name|watcher|drift|exclude entry|exclude list."""
        proc = self._run_bash(f"print_event_watcher_summary {shlex.quote(state)}", ceilings)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _summary_lines(self, state):
        """The lines of the summary alone, from its first line on."""
        lines = self._summary(state).splitlines()
        return lines[next(index for index, line in enumerate(lines) if "Event Watcher:" in line):]

    def test_names_the_watcher_the_ceilings_their_defaults_and_their_keys(self):
        out = self._summary()
        self.assertIn(
            "Event Watcher: On (PlatformAgent platform-agent: Warning and Critical events in every watched cluster "
            "raise alerts)",
            out,
        )
        self.assertIn(
            "Daily Alert Ceiling (install.env): Critical 10 (default), Warning 5 (default), GitOpsDrift 20 (default) "
            "alerts a day, counted across all clusters",
            out,
        )
        self.assertIn("does not go to chat, and no triage starts. The count resets at 00:00 UTC.", out)
        self.assertIn(
            "Change a ceiling with ALERT_DAILY_LIMIT_CRITICAL, ALERT_DAILY_LIMIT_WARNING or ALERT_DAILY_LIMIT_DRIFT "
            "in install.env: https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling",
            out,
        )

    def test_a_key_that_is_set_replaces_its_default(self):
        out = self._summary(ceilings={"ALERT_DAILY_LIMIT_CRITICAL": "25", "ALERT_DAILY_LIMIT_WARNING": "0",
                                      "ALERT_DAILY_LIMIT_DRIFT": "08"})
        self.assertIn("Critical 25, Warning no cap, GitOpsDrift 8 alerts a day", out)
        self.assertNotIn("(default)", out)

    def test_only_an_explicit_false_reads_off(self):
        off = self._summary("my-agent|false|||")
        # The line names the PlatformAgent that the run read.
        self.assertIn("Event Watcher: Off (spec.harness.eventWatcher.enabled is false on the PlatformAgent my-agent,", off)
        self.assertIn("Event Watcher: On (PlatformAgent my-agent: ", self._summary("my-agent|true|||"))
        self.assertIn("Event Watcher: On (PlatformAgent my-agent: ", self._summary("my-agent||||"))
        unread = self._summary("unread")
        self.assertIn("Event Watcher: On by default (this run could not read its state", unread)
        # The Critical and Warning ceilings do not depend on the read of the watcher.
        for out in (off, unread):
            self.assertIn("Daily Alert Ceiling (install.env): Critical 10 (default)", out)

    def test_an_empty_answer_prints_the_lines_of_a_failed_read(self):
        """A kubectl that ends with status 0 and prints nothing read no PlatformAgent."""
        self.assertEqual(self._summary(""), self._summary("unread"))
        empty = self._summary("", ceilings={"ALERT_DAILY_LIMIT_DRIFT": "7"})
        self.assertIn("Event Watcher: On by default (this run could not read its state", empty)
        self.assertIn("Warning 5 (default), GitOpsDrift 7 alerts a day", empty)
        self.assertNotIn("PlatformAgent :", empty)
        self.assertNotIn("The drift detector is", empty)

    def test_the_drift_ceiling_and_its_key_follow_the_drift_field(self):
        not_set = "The drift detector is not set to run"
        is_set = "The drift detector is set to run on the PlatformAgent platform-agent.\n"
        says_it_runs = r"detector (runs|is running|does not run)"
        # The field is absent; the field is false; the watcher off and the field absent.
        for state in (self._DRIFT_OFF, "platform-agent||false||", "platform-agent|false|||"):
            with self.subTest(state=state):
                out = self._summary(state, ceilings={"ALERT_DAILY_LIMIT_DRIFT": "7"})
                self.assertIn("Critical 10 (default), Warning 5 (default) alerts a day, counted across all clusters", out)
                self.assertNotIn("GitOpsDrift 7", out)
                self.assertIn(
                    f"{not_set} on the PlatformAgent platform-agent (ENABLE_DRIFT_DETECTOR in install.env), so no alert "
                    "counts against a GitOpsDrift ceiling.\n",
                    out,
                )
                # The key hint does not name the key of a ceiling that counts nothing.
                self.assertIn("Change a ceiling with ALERT_DAILY_LIMIT_CRITICAL or ALERT_DAILY_LIMIT_WARNING in install.env:", out)
                self.assertNotIn("ALERT_DAILY_LIMIT_DRIFT", out)
                self.assertNotIn(is_set, out)
                self.assertNotRegex(out, says_it_runs)
        # The field sets the detector to run, also with the watcher off. A failed read says nothing
        # about the detector: the ceiling and its key stay, and no line speaks of the detector.
        for state in (self._DRIFT_ON, "platform-agent|false|true||", "unread"):
            with self.subTest(state=state):
                out = self._summary(state, ceilings={"ALERT_DAILY_LIMIT_DRIFT": "7"})
                self.assertIn("Warning 5 (default), GitOpsDrift 7 alerts a day", out)
                self.assertNotIn(not_set, out)
                self.assertIn("ALERT_DAILY_LIMIT_WARNING or ALERT_DAILY_LIMIT_DRIFT in install.env:", out)
                # The words say "is set to run"; they do not say that the operator started the detector.
                self.assertEqual(is_set in out, state != "unread", out)
                self.assertNotRegex(out, says_it_runs)

    def test_the_lines_keep_their_order(self):
        ceiling = "  • Daily Alert Ceiling (install.env): "
        last_two = ["    An alert past its ceiling ", "    Change a ceiling with "]
        cases = (
            (self._DRIFT_ON, ["  • Event Watcher: On (", ceiling, "    The drift detector is set to run "] + last_two),
            (self._DRIFT_OFF, ["  • Event Watcher: On (", ceiling, "    The drift detector is not set to run "] + last_two),
            ("platform-agent|false|true||", ["  • Event Watcher: Off (", ceiling, "    The drift detector is set to run "] + last_two),
            ("unread", ["  • Event Watcher: On by default (", ceiling] + last_two),
        )
        for state, starts in cases:
            with self.subTest(state=state):
                lines = self._summary_lines(state)
                self.assertEqual(len(lines), len(starts), lines)
                for line, start in zip(lines, starts):
                    self.assertTrue(line.startswith(start), (line, start))

    def test_each_field_of_the_read_reaches_its_line(self):
        """A stand-in kubectl fills each field of the template with a value by its path. A swap of two
        fields in the template prints other lines, also when the expected arguments of
        test_the_live_read_asks_for_the_fields_and_reports_a_failed_read change with it."""
        template = re.search(
            r"^readonly EVENT_WATCHER_STATE_JSONPATH='(.*)'$", _INSTALL_SH.read_text(encoding="utf-8"), re.M
        ).group(1)
        fields = re.findall(r"\{[^{}]*\}", template)
        self.assertEqual("|".join(fields), template)

        def summary(watcher, drift, exclude):
            by_path = {
                "{.items[0].metadata.name}": "agent-by-path",
                "{.items[0].spec.harness.eventWatcher.enabled}": watcher,
                "{.items[0].spec.harness.driftDetector.enabled}": drift,
                '{.items[0].spec.deployment.env[?(@.name=="WATCHER_ALERT_EXCLUDE")].name}': "WATCHER_ALERT_EXCLUDE",
                "{.items[0].spec.harness.eventWatcher.alertExclude}": exclude,
            }
            answer = "|".join(by_path[field] for field in fields)
            proc = self._run_bash(
                f"kubectl() {{ printf '%s' {shlex.quote(answer)}; }}\n"
                'print_event_watcher_summary "$(live_event_watcher_state kubeagents-system ctx-1)"'
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        # The watcher off, the drift field true, one rule in the list.
        off = summary("false", "true", '[{"namespace":"load-test"}]')
        self.assertIn("Event Watcher: Off (spec.harness.eventWatcher.enabled is false on the PlatformAgent agent-by-path,", off)
        self.assertIn("Warning 5 (default), GitOpsDrift 20 (default) alerts a day", off)
        self.assertIn("The drift detector is set to run on the PlatformAgent agent-by-path.\n", off)
        # The watcher on, the drift field false, an empty list: the entry of spec.deployment.env applies.
        on = summary("true", "false", "[]")
        self.assertIn(
            "Event Watcher: On (PlatformAgent agent-by-path: Warning and Critical events raise alerts, except the "
            "events that the WATCHER_ALERT_EXCLUDE entry of spec.deployment.env excludes)",
            on,
        )
        self.assertIn("The drift detector is not set to run on the PlatformAgent agent-by-path ", on)

    def test_an_alert_exclusion_changes_the_on_line(self):
        rules = '[{"namespace":"load-test"},{"cluster":{"clusterName":"dev-cluster"},"reason":"a|b"}]'
        head = "platform-agent||true|"
        by_list = self._summary(f"{head}|{rules}")
        self.assertIn(
            "Event Watcher: On (PlatformAgent platform-agent: Warning and Critical events raise alerts, except the "
            "events that a spec.harness.eventWatcher.alertExclude rule matches)",
            by_list,
        )
        self.assertNotIn("every watched cluster", by_list)
        # The exclude list is the last field: a | in it does not reach the drift field.
        self.assertIn("Warning 5 (default), GitOpsDrift 20 (default) alerts a day", by_list)
        # With no list, the operator takes a WATCHER_ALERT_EXCLUDE entry of spec.deployment.env.
        by_entry = self._summary(f"{head}WATCHER_ALERT_EXCLUDE|")
        self.assertIn(
            "Event Watcher: On (PlatformAgent platform-agent: Warning and Critical events raise alerts, except the "
            "events that the WATCHER_ALERT_EXCLUDE entry of spec.deployment.env excludes)",
            by_entry,
        )
        # With a list, the operator does not take the entry, and the line names the list.
        self.assertIn("alertExclude rule matches", self._summary(f"{head}WATCHER_ALERT_EXCLUDE|{rules}"))
        self.assertIn("in every watched cluster raise alerts", self._summary(f"{head}|[]"))
        self.assertIn("the WATCHER_ALERT_EXCLUDE entry", self._summary(f"{head}WATCHER_ALERT_EXCLUDE|[]"))
        off = self._summary(f"platform-agent|false||WATCHER_ALERT_EXCLUDE|{rules}")
        self.assertIn("Event Watcher: Off (", off)
        self.assertNotIn("except the events", off)

    def test_the_live_read_asks_for_the_fields_and_reports_a_failed_read(self):
        # The probe drops the stub's stderr, so the stub records its arguments in a file.
        args_file = pathlib.Path(self._tmp.name) / "kubectl-args"
        rules = '[{"namespace":"load-test"}]'
        with_rules = "platform-agent||true|WATCHER_ALERT_EXCLUDE|" + rules
        cases = (
            ("printf 'platform-agent|false|||'", "platform-agent|false|||"),
            (f"printf '%s' {shlex.quote(with_rules)}", with_rules),
            ("printf 'platform-agent||||'", "platform-agent||||"),
            (":", ""),
            ("return 1", "unread"),
        )
        for kubectl_body, want in cases:
            with self.subTest(kubectl=kubectl_body):
                proc = self._run_bash(
                    f'kubectl() {{ printf "%s" "$*" > {shlex.quote(str(args_file))}; {kubectl_body}; }}\n'
                    'echo "state=[$(live_event_watcher_state kubeagents-system ctx-1)]"'
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"state=[{want}]", proc.stdout)
                self.assertEqual(
                    args_file.read_text(encoding="utf-8"),
                    "--context ctx-1 --request-timeout=10s get platformagents.kubeagents.x-k8s.io -n kubeagents-system "
                    "-o jsonpath={.items[0].metadata.name}|{.items[0].spec.harness.eventWatcher.enabled}|"
                    "{.items[0].spec.harness.driftDetector.enabled}|"
                    '{.items[0].spec.deployment.env[?(@.name=="WATCHER_ALERT_EXCLUDE")].name}|'
                    "{.items[0].spec.harness.eventWatcher.alertExclude}",
                )

    def test_the_defaults_are_the_session_servers(self):
        """session_kv_server.py is the home of the defaults; the summary's copies follow it."""
        server = self._SESSION_SERVER.read_text(encoding="utf-8")
        drift = re.search(r"^DEFAULT_ALERT_DAILY_LIMIT_DRIFT = (\d+)$", server, re.M).group(1)
        self.assertIn('_alert_daily_limit("ALERT_DAILY_LIMIT_DRIFT", DEFAULT_ALERT_DAILY_LIMIT_DRIFT)', server)
        want = {
            "CRITICAL": re.search(r'_alert_daily_limit\("ALERT_DAILY_LIMIT_CRITICAL", (\d+)\)', server).group(1),
            "WARNING": re.search(r'_alert_daily_limit\("ALERT_DAILY_LIMIT_WARNING", (\d+)\)', server).group(1),
            "DRIFT": drift,
        }
        source = _INSTALL_SH.read_text(encoding="utf-8")
        for bucket, value in want.items():
            self.assertIn(f"readonly ALERT_DAILY_LIMIT_DEFAULT_{bucket}={value}\n", source)

    def test_the_closing_summary_prints_it_and_its_link_has_a_heading(self):
        source = _INSTALL_SH.read_text(encoding="utf-8")
        summary = source[source.index('echo -e "${C_BOLD}Component Status Summary:${C_RESET}"'):]
        self.assertIn(
            '  print_event_watcher_summary "$(live_event_watcher_state "$namespace" "$expected_ctx")"\n',
            summary[:summary.index("print_chat_setup_checklists")],
        )
        self.assertIn("\n### Daily alert ceiling\n", self._CEILING_PAGE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
