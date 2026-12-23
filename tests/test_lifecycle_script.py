"""Unit tests for terraform/examples/full-install/lifecycle.sh.

Tests safety guards in lifecycle.sh before terraform apply:
- guard_gsa_identity: prevents accidental GSA destruction and replace-under-auto-approve
  when agent_service_account_id override goes missing or changes against existing state.
- guard_cluster_ownership: prevents cluster destruction when create_cluster is false
  against a state that manages the cluster.
- guard_kms_identity: prevents the CMEK key ring or key being replaced (and the live
  key's versions scheduled for destruction) when GKE_DB_KMS_KEYRING / GKE_DB_KMS_KEY
  disagree with state.
- guard_standard_node_count: prevents the Standard cluster's replacement when
  standard_node_count (its ForceNew initial_node_count) disagrees with state.
- guard_node_pool_shape: prevents a lost or blanked sizing line in install.env from
  recreating every node of a Standard pool onto the small profile; a sizing input
  the operator named lets the resize through.
"""

import os
import pathlib
import pty
import re
import select
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_LIFECYCLE_SH = _REPO_ROOT / "terraform" / "examples" / "full-install" / "lifecycle.sh"
_FULL_INSTALL = _LIFECYCLE_SH.parent

# The two files lifecycle.sh writes around a `terraform import` and removes
# afterwards: the helm provider placeholder beside the composition, and the
# scope resolver pin inside that module's own directory.
_PROVIDER_OVERRIDE = "providers_lifecycle_override.tf"
_SCOPE_OVERRIDE = "scope_resolver_lifecycle_override.tf"
# How long a Ctrl-C test waits for the stub apply to start, and then to exit.
_SIGINT_DEADLINE_SECONDS = 10
# Linux's per-process signal state: the SigIgn line is a hex mask of ignored
# signals, bit (signal number - 1) set for each.
_PROC_STATUS = "/proc/{pid}/status"
_PROC_SIGIGN_KEY = "SigIgn:"
_HEX = 16
_SCOPE_RESOLVER_SOURCE_RE = re.compile(r'module "scope_resolver" \{\s*source\s*=\s*"([^"]+)"')
_OVERRIDE_DATA_RE = re.compile(r'^data "(\w+)" "(\w+)"', re.MULTILINE)
_OVERRIDE_OUTPUT_RE = re.compile(r'^output "(\w+)"', re.MULTILINE)
# The members pin is keyed on the module's own variables (var.<name>) under
# the selector names the module's output uses (<prefix>/${...}).
_OVERRIDE_VAR_RE = re.compile(r"\bvar\.(\w+)")
_OVERRIDE_KEY_RE = re.compile(r'"(\w+)/\$\{')
# The README's hand-run import recipe writes the scope override itself: the
# path it writes to, and the heredoc body up to the terminator.
_README_SCOPE_OVERRIDE_RE = re.compile(
    r"^\s*cat > (\S+" + re.escape(_SCOPE_OVERRIDE) + r") <<'EOF'\n(.*?)^\s*EOF$",
    re.MULTILINE | re.DOTALL,
)


def _scope_resolver_source():
    """The path main.tf sources the scope resolver module from, relative to the composition."""
    match = _SCOPE_RESOLVER_SOURCE_RE.search((_FULL_INSTALL / "main.tf").read_text())
    assert match, "main.tf no longer sources a scope_resolver module"
    return match.group(1)


def _override_body(text):
    """An override's lines less comments and blank lines, each stripped."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _scratch_composition(root):
    """A copy of lifecycle.sh in a tree shaped like the checkout's.

    What the script resolves relative to its own directory is there: the
    install defaults and the endpoint helper three levels up, and the scope
    resolver module's directory where main.tf sources it, so an import
    override lands in the scratch tree and never in the checkout's module.
    """
    comp = root / "terraform" / "examples" / "full-install"
    comp.mkdir(parents=True)
    shutil.copy(_LIFECYCLE_SH, comp / "lifecycle.sh")
    shutil.copy(_REPO_ROOT / "install.defaults.env", root / "install.defaults.env")
    helpers = root / "scripts" / "installer"
    helpers.mkdir(parents=True)
    shutil.copy(_REPO_ROOT / "scripts" / "installer" / "gke_dns_endpoint.sh", helpers)
    (comp / _scope_resolver_source()).resolve().mkdir(parents=True)
    return comp


# The six explicit shape inputs guard_node_pool_shape reads, unset, and the
# module's resolved-shape outputs at the small profile, as the stub answers
# them unless a test says otherwise.
_UNSET_POOL_SHAPES = {
    "standard_machine_type": "null",
    "standard_disk_size_gb": "null",
    "standard_disk_type": "null",
    "gvisor_machine_type": "null",
    "gvisor_disk_size_gb": "null",
    "gvisor_disk_type": "null",
}
_SMALL_MODULE_OUTPUTS = {
    "standard_machine_type": '"e2-standard-4"',
    "standard_disk_size_gb": "100",
    "standard_disk_type": '"pd-balanced"',
    "gvisor_machine_type": '"e2-standard-4"',
    "gvisor_disk_size_gb": "100",
    "gvisor_disk_type": '"pd-balanced"',
}
# Lines the stub's `state show` prints after the resource text, for the test
# of a reader that stops at its first match. At about 40 bytes a line this is
# more than 2 MiB: more than a pipe holds (64 KiB by default on Linux, 1 MiB at
# most for an unprivileged process), so the stub cannot finish its write
# before the reader has taken the value.
_LONG_STATE_SHOW_LINES = 65536


class LifecycleScriptGuardTest(unittest.TestCase):
    def _run_guard(self, func_call, state_list="", state_show="", tfvar_agent_sa="null",
                   tfvar_create_cluster="true", gcloud_stub="exit 1",
                   tfvar_namespace='"kubeagents-system"',
                   tfvar_kms_keyring='"platform-agent-keyring"',
                   tfvar_kms_key='"k8s-secret-encryption-key"',
                   tfvar_cluster_name="null",
                   tfvar_enable_minter="false",
                   tfvar_minter_shared_key='""',
                   tfvar_minter_adopt_key='""',
                   gcloud_key_version="",
                   gcloud_scheduled_version="",
                   gcloud_scheduled_fail=False,
                   gcloud_disabled_version="",
                   gcloud_disabled_fail=False,
                   gcloud_kms_fail=False,
                   gcloud_kms_error="ERROR: permission denied",
                   gcloud_kms_notice="",
                   tfvar_enable_google_chat="true",
                   tfvar_chat_project_id='""',
                   tfvar_chat_manage_project="true",
                   tfvar_chat_sub_name='"platform-agent-chat-events-sub"',
                   tfvar_chat_topic_name='"platform-agent-chat-events"',
                   tfvar_enable_drift_pubsub="false",
                   tfvar_drift_topic='"platform-agent-drift-audit"',
                   tfvar_drift_sub='"platform-agent-drift-audit-sub"',
                   tfvar_drift_sink='"platform-agent-drift-audit-sink"',
                   tfvar_enable_stockout="false",
                   tfvar_stockout_topic='"gke-stockout-alerts-topic"',
                   tfvar_stockout_sub='"gke-stockout-alerts-sub"',
                   tfvar_stockout_sink='"gke-stockout-alerts-sink"',
                   tfvar_standard_node_count="1",
                   tfvar_sizing_profile="null",
                   tfvar_enable_gvisor="true",
                   tfvar_pool_shapes=None,
                   module_outputs=None,
                   recorded_outputs=None,
                   state_show_by_address=None,
                   output_stderr_noise="",
                   output_stub=None,
                   console_fail_var="",
                   console_transient_fails=0,
                   console_transient_error=None,
                   apply_stub="exit 0",
                   show_rc=0,
                   untaint_stub="exit 0",
                   stdout_path=None,
                   sigint_after=None,
                   tee_fails=False,
                   extra_env=None):
        """Run a lifecycle.sh function against stubbed terraform and gcloud commands."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            if gcloud_kms_fail:
                kms_behavior = f"echo '{gcloud_kms_error}' >&2; exit 1"
            else:
                # gcloud_kms_notice models a warning written to stderr on a zero exit.
                notice = f"echo '{gcloud_kms_notice}' >&2; " if gcloud_kms_notice else ""
                kms_behavior = f"{notice}echo '{gcloud_key_version}'; exit 0"
            # The guard's second list asks for DESTROY_SCHEDULED versions only.
            # Answered apart only when a test sets it: restore_key_versions sends
            # the same filter, and its tests read the answer from gcloud_key_version.
            scheduled_clause = ""
            if gcloud_scheduled_version or gcloud_scheduled_fail:
                scheduled_behavior = ("exit 1" if gcloud_scheduled_fail
                                      else f"echo '{gcloud_scheduled_version}'; exit 0")
                scheduled_clause = (
                    'if [[ "$*" == *"kms keys versions list"* && "$*" == *"state=DESTROY_SCHEDULED"* ]]; then\n'
                    f"    {scheduled_behavior}\nfi\n")
            # The guard's third list, DISABLED versions, asked only when none is scheduled.
            if gcloud_disabled_version or gcloud_disabled_fail:
                disabled_behavior = ("exit 1" if gcloud_disabled_fail
                                     else f"echo '{gcloud_disabled_version}'; exit 0")
                scheduled_clause += (
                    'if [[ "$*" == *"kms keys versions list"* && "$*" == *"state=DISABLED"* ]]; then\n'
                    f"    {disabled_behavior}\nfi\n")
            gcloud.write_text(f"""#!/usr/bin/env bash
set -e
{scheduled_clause}if [[ "$*" == *"kms keys versions list"* ]]; then
    {kms_behavior}
fi
{gcloud_stub}
""")
            gcloud.chmod(0o755)

            # What `terraform console` answers for the six explicit shape inputs
            # (var.<pool>_<attr>; null unless a test names one) and for the
            # gke-cluster module's resolved-shape outputs
            # (module.gke_cluster.<pool>_<attr>; the small profile unless a test
            # says otherwise). Strings quoted and numbers bare, as console prints.
            pool_shapes = dict(_UNSET_POOL_SHAPES)
            pool_shapes.update(tfvar_pool_shapes or {})
            outputs = dict(_SMALL_MODULE_OUTPUTS)
            outputs.update(module_outputs or {})
            pool_shape_case = "\n".join(
                f"        {name}) echo '{answer}'; exit 0 ;;" for name, answer in pool_shapes.items())
            module_output_case = "\n".join(
                f"        {name}) echo '{answer}'; exit 0 ;;" for name, answer in outputs.items())
            # Quoted: a state address carries `[0]`, a bracket expression in
            # an unquoted case pattern.
            state_show_case = "\n".join(
                f"        \"{addr}\") cat << 'EOF'\n{text}\nEOF\n        exit 0 ;;"
                for addr, text in (state_show_by_address or {}).items())

            # What `terraform output -raw <name>` answers: the root outputs the
            # last apply recorded in state. A name not in recorded_outputs gets
            # the binary's not-found error (exit 1), the shape a state from
            # before the output was declared gives; output_stub replaces the
            # whole branch for the other shapes (a state with no outputs at all
            # exits 0 and prints nothing; a backend failure exits 1 otherwise).
            # output_stderr_noise is written to stderr first, on every answer:
            # what TF_LOG in the operator's shell, or a provider warning, adds
            # to a read that still exits 0.
            recorded_output_case = "\n".join(
                f"        {name}) echo '{answer}'; exit 0 ;;"
                for name, answer in (recorded_outputs or {}).items())
            noise = f"echo '{output_stderr_noise}' >&2\n    " if output_stderr_noise else ""
            if output_stub is None:
                output_stub = f"""{noise}name="${{@: -1}}"
    case "$name" in
{recorded_output_case}
    esac
    echo "Error: Output \\"$name\\" not found" >&2
    echo "The output variable requested could not be found in the state file." >&2
    exit 1"""

            # Stub terraform CLI to return configured state list, state show, and console outputs
            # The transient answer console_transient_fails gives: Terraform's own
            # wording and the Cloud Storage JSON body, as the kube-agents#5349 job
            # log showed them, unless a test hands in another error text.
            if console_transient_error is None:
                console_transient_error = self._STATE_BACKEND_503
            terraform_stub = bin_dir / "terraform"
            terraform_stub.write_text(f"""#!/usr/bin/env bash
set -e
cmd="${{1:-}}"
if [[ "$cmd" == "state" && "${{2:-}}" == "list" ]]; then
    # One line per read, for the test that counts them.
    echo "state list" >> "${{TF_STUB_LOG:-/dev/null}}"
    cat << 'EOF'
{state_list}
EOF
    exit 0
elif [[ "$cmd" == "state" && "${{2:-}}" == "show" ]]; then
    # The address is the last argument (`state show -no-color <addr>`). One
    # named in state_show_by_address gets its own text; any other gets state_show.
    case "${{@: -1}}" in
{state_show_case}
    esac
    cat << 'EOF'
{state_show}
EOF
    exit 0
elif [[ "$cmd" == "output" ]]; then
    {output_stub}
elif [[ "$cmd" == "console" ]]; then
    read -r expr
    # One line per read, for the tests that count the attempts tfvar makes.
    echo "console $expr" >> "${{TF_STUB_LOG:-/dev/null}}"
    # console_transient_fails models the state backend answering a transient
    # error -- the Cloud Storage 503 that ended kube-agents#5349's provision --
    # for the first N console reads of the run, whichever variable they ask
    # for; the reads after that answer normally. The count lives in
    # TF_STUB_LOG, so a test that sets console_transient_fails runs through
    # _run_with_stub_log; without the log every read would fail.
    if [[ {console_transient_fails} -gt 0 && -n "${{TF_STUB_LOG:-}}" && $(grep -c "^console" "$TF_STUB_LOG") -le {console_transient_fails} ]]; then
        cat >&2 << 'EOF'
{console_transient_error}
EOF
        exit 1
    fi
    # console_fail_var models a terraform console that cannot answer -- a state
    # lock, a missing provider, a syntax error in the configuration -- for the
    # one variable named. Checked before every other branch so it wins.
    if [[ -n "{console_fail_var}" && "$expr" == *"{console_fail_var}"* ]]; then
        echo 'Error: could not load the configuration' >&2
        exit 1
    fi
    if [[ "$expr" == "var.sizing_profile" ]]; then
        echo '{tfvar_sizing_profile}'
        exit 0
    elif [[ "$expr" == module.gke_cluster.* ]]; then
        case "${{expr#module.gke_cluster.}}" in
{module_output_case}
        esac
        echo "unknown module output $expr" >&2
        exit 1
    elif [[ " {' '.join(pool_shapes)} " == *" ${{expr#var.}} "* ]]; then
        case "${{expr#var.}}" in
{pool_shape_case}
        esac
    fi
    if [[ "$expr" == *"agent_service_account_id"* ]]; then
        echo '{tfvar_agent_sa}'
        exit 0
    elif [[ "$expr" == *"create_cluster"* ]]; then
        echo '{tfvar_create_cluster}'
        exit 0
    elif [[ "$expr" == *"github_minter_shared_kms_key"* ]]; then
        echo '{tfvar_minter_shared_key}'
        exit 0
    elif [[ "$expr" == *"github_minter_adopt_unlabelled_kms_key"* ]]; then
        echo '{tfvar_minter_adopt_key}'
        exit 0
    elif [[ "$expr" == *"namespace"* ]]; then
        echo '{tfvar_namespace}'
        exit 0
    elif [[ "$expr" == *"kms_keyring_name"* ]]; then
        echo '{tfvar_kms_keyring}'
        exit 0
    elif [[ "$expr" == *"kms_key_name"* ]]; then
        echo '{tfvar_kms_key}'
        exit 0
    elif [[ "$expr" == *"cluster_name"* ]]; then
        echo '{tfvar_cluster_name}'
        exit 0
    elif [[ "$expr" == *"enable_github_minter"* ]]; then
        echo '{tfvar_enable_minter}'
        exit 0
    elif [[ "$expr" == *"github_minter_kms_keyring"* ]]; then
        echo '"github-token-minter-keyring"'
        exit 0
    elif [[ "$expr" == *"github_minter_kms_key"* ]]; then
        echo '"github-token-minter-key"'
        exit 0
    elif [[ "$expr" == *"chat_project_id"* ]]; then
        echo '{tfvar_chat_project_id}'
        exit 0
    elif [[ "$expr" == *"chat_manage_project"* ]]; then
        echo '{tfvar_chat_manage_project}'
        exit 0
    elif [[ "$expr" == *"project_id"* ]]; then
        echo '"test-project"'
        exit 0
    elif [[ "$expr" == *"location"* ]]; then
        echo '"us-central1-c"'
        exit 0
    elif [[ "$expr" == *"enable_google_chat"* ]]; then
        echo '{tfvar_enable_google_chat}'
        exit 0
    elif [[ "$expr" == *"chat_subscription_name"* ]]; then
        echo '{tfvar_chat_sub_name}'
        exit 0
    elif [[ "$expr" == *"chat_topic_name"* ]]; then
        echo '{tfvar_chat_topic_name}'
        exit 0
    elif [[ "$expr" == *"enable_drift_pubsub"* ]]; then
        echo '{tfvar_enable_drift_pubsub}'
        exit 0
    elif [[ "$expr" == *"drift_pubsub_topic"* ]]; then
        echo '{tfvar_drift_topic}'
        exit 0
    elif [[ "$expr" == *"drift_pubsub_subscription"* ]]; then
        echo '{tfvar_drift_sub}'
        exit 0
    elif [[ "$expr" == *"drift_pubsub_sink"* ]]; then
        echo '{tfvar_drift_sink}'
        exit 0
    elif [[ "$expr" == *"enable_stockout_investigator"* ]]; then
        echo '{tfvar_enable_stockout}'
        exit 0
    elif [[ "$expr" == *"stockout_pubsub_topic"* ]]; then
        echo '{tfvar_stockout_topic}'
        exit 0
    elif [[ "$expr" == *"stockout_pubsub_subscription"* ]]; then
        echo '{tfvar_stockout_sub}'
        exit 0
    elif [[ "$expr" == *"stockout_pubsub_sink"* ]]; then
        echo '{tfvar_stockout_sink}'
        exit 0
    elif [[ "$expr" == *"standard_node_count"* ]]; then
        echo '{tfvar_standard_node_count}'
        exit 0
    elif [[ "$expr" == *"enable_gvisor_node_pool"* ]]; then
        echo '{tfvar_enable_gvisor}'
        exit 0
    fi
    echo 'null'
    exit 0
elif [[ "$cmd" == "show" ]]; then
    # The one read load_tainted makes for the tainted list; state_show stands
    # in for the whole state, header lines included.
    echo "show" >> "${{TF_STUB_LOG:-/dev/null}}"
    cat << 'EOF'
{state_show}
EOF
    exit {show_rc}
elif [[ "$cmd" == "untaint" ]]; then
    # The address is the last argument; -no-color precedes it.
    echo "untaint ${{@: -1}}" >> "${{TF_STUB_LOG:-/dev/null}}"
    {untaint_stub}
elif [[ "$cmd" == "import" ]]; then
    # The address, for the adoption tests (`import -input=false -no-color <addr> <id>`).
    echo "import ${{@: -2:1}}" >> "${{TF_STUB_LOG:-/dev/null}}"
elif [[ "$cmd" == "apply" ]]; then
    # One line per attempt, for the retry tests; apply_stub decides the outcome.
    echo "apply ${{@:2}}" >> "${{TF_STUB_LOG:-/dev/null}}"
    {apply_stub}
fi
exit 0
""")
            terraform_stub.chmod(0o755)
            if tee_fails:
                # A tee whose file write failed: POSIX has it keep copying to
                # stdout and exit non-zero, as on a TMPDIR that filled.
                tee_stub = bin_dir / "tee"
                tee_stub.write_text("#!/usr/bin/env bash\ncat\nexit 1\n")
                tee_stub.chmod(0o755)

            script = f"""
KUBE_AGENTS_SOURCE_ONLY=true source "{_LIFECYCLE_SH}"
{func_call}
"""
            # The retry knobs come from the test line, never from a shell that
            # has been trying them out by hand.
            env = get_isolated_test_env(
                bin_dir=str(bin_dir),
                absent=["STATE_BACKEND_ATTEMPTS", "STATE_BACKEND_WAIT_SECONDS",
                        "KUBEAGENTS_ALLOW_NODE_POOL_DESTROY"],
            )
            env.update(extra_env or {})
            cwd = str(_REPO_ROOT / "terraform" / "examples" / "full-install")
            if stdout_path is not None:
                # stdout a regular file, as `./lifecycle.sh apply > apply.log`
                # leaves it; appended, so a line written before the call is
                # there to be preserved or clobbered. With sigint_after, the
                # run gets its own process group and Ctrl-C (SIGINT to the
                # group, as a terminal sends it) once that text has reached
                # the file. SIGINT at its default in the child: a runner
                # started with it ignored (a `&` job of a non-interactive
                # shell) would hand that on, and bash cannot trap a signal it
                # started with ignored.
                with open(stdout_path, "a") as out:
                    if sigint_after is None:
                        return subprocess.run(
                            ["bash", "-c", script], stdout=out, stderr=subprocess.PIPE,
                            text=True, env=env, cwd=cwd,
                        )
                    proc = subprocess.Popen(
                        ["bash", "-c", script], stdout=out, stderr=subprocess.PIPE,
                        text=True, env=env, cwd=cwd, start_new_session=True,
                        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                    )
                    deadline = time.time() + _SIGINT_DEADLINE_SECONDS
                    while sigint_after not in pathlib.Path(stdout_path).read_text():
                        if time.time() > deadline:
                            proc.kill()
                            raise AssertionError(f"{sigint_after!r} never reached stdout")
                        time.sleep(0.1)
                    os.killpg(proc.pid, signal.SIGINT)
                    _, err = proc.communicate(timeout=_SIGINT_DEADLINE_SECONDS)
                    return subprocess.CompletedProcess(proc.args, proc.returncode, None, err)
            return subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                env=env,
                cwd=cwd,
            )

    def test_guard_gsa_identity_no_op_when_gsa_not_in_state(self):
        """When GSA is not in state (first apply), guard_gsa_identity is a silent no-op."""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list="",
            tfvar_agent_sa="null",
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")

    def test_guard_gsa_identity_passes_when_override_matches_state(self):
        """When state has an override GSA and the run resolves the same override, apply proceeds."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """# module.kube_agents_iam.google_service_account.agent:
resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa-2"
    project      = "test-proj"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa='"kubeagents-platform-gsa-2"',
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertEqual(proc.stderr, "")

    def test_guard_gsa_identity_passes_when_default_name_matches_state(self):
        """When state has the default GSA and variable is unset (null), apply proceeds."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """# module.kube_agents_iam.google_service_account.agent:
resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa"
    project      = "test-proj"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa="null",
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertEqual(proc.stderr, "")

    def test_guard_gsa_identity_reads_a_typed_null_as_the_default(self):
        """terraform console prints an unset nullable variable as tostring(null).
        Read as a name, it disagreed with every state and refused every apply
        whose tfvars left the variable alone -- the autopush deploys after #1309."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """# module.kube_agents_iam.google_service_account.agent:
resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa"
    project      = "test-proj"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa="tostring(null)",
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertEqual(proc.stderr, "")

    def test_a_typed_null_still_refuses_a_lost_override(self):
        """When state has an override GSA but variable resolves to a typed null,
        the fallback default name still disagrees with state and refuses destruction."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa-2"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa="tostring(null)",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("agent_service_account_id resolved to 'kubeagents-platform-gsa', but this state manages GSA 'kubeagents-platform-gsa-2'", proc.stderr)
        self.assertIn("Applying now would plan the service account's DESTRUCTION and recreation under -auto-approve.", proc.stderr)

    def test_tfvar_reads_a_typed_null_as_empty(self):
        """tfvar should normalize typed nulls (tostring(null)) to empty string."""
        proc = self._run_guard(
            'printf "[%s]" "$(tfvar agent_service_account_id)"',
            tfvar_agent_sa="tostring(null)",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "[]")

    def test_tfvar_reads_bare_null_as_empty(self):
        """tfvar should normalize bare null to empty string."""
        proc = self._run_guard(
            'printf "[%s]" "$(tfvar agent_service_account_id)"',
            tfvar_agent_sa="null",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "[]")

    def test_tfvar_ignores_state_lock_messages(self):
        """tfvar should ignore acquiring and releasing state lock messages."""
        lock_output = (
            "Acquiring state lock. This may take a few moments...\n"
            '"custom-sa"\n'
            "Releasing state lock. This may take a few moments..."
        )
        proc = self._run_guard(
            'printf "[%s]" "$(tfvar agent_service_account_id)"',
            tfvar_agent_sa=lock_output,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "[custom-sa]")

    def test_the_default_gsa_name_comes_from_the_defaults_file(self):
        """lifecycle.sh sources install.defaults.env rather than spelling the
        name a third time; a guard against the module default is only right
        while the two agree, which the defaults file is what keeps true."""
        proc = self._run_guard('printf "%s" "$DEFAULT_PLATFORM_AGENT_GSA_NAME"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "kubeagents-platform-gsa")

    def test_guard_gsa_identity_refuses_when_override_lost_and_resolves_to_default(self):
        """When state has override GSA but variable resolves to default, apply refuses before terraform runs."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """# module.kube_agents_iam.google_service_account.agent:
resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa-2"
    project      = "test-proj"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa="null",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("agent_service_account_id resolved to 'kubeagents-platform-gsa', but this state manages GSA 'kubeagents-platform-gsa-2'", proc.stderr)
        self.assertIn("Applying now would plan the service account's DESTRUCTION and recreation under -auto-approve.", proc.stderr)
        self.assertIn('PLATFORM_AGENT_GSA_NAME="kubeagents-platform-gsa-2"', proc.stderr)

    def test_guard_gsa_identity_refuses_when_override_differs_from_state(self):
        """When state has one override GSA and variable resolves to a different override, apply refuses."""
        state_list = "module.kube_agents_iam.google_service_account.agent"
        state_show = """# module.kube_agents_iam.google_service_account.agent:
resource "google_service_account" "agent" {
    account_id   = "kubeagents-platform-gsa-1"
    project      = "test-proj"
}
"""
        proc = self._run_guard(
            "guard_gsa_identity",
            state_list=state_list,
            state_show=state_show,
            tfvar_agent_sa='"kubeagents-platform-gsa-2"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("agent_service_account_id resolved to 'kubeagents-platform-gsa-2', but this state manages GSA 'kubeagents-platform-gsa-1'", proc.stderr)
        self.assertIn('PLATFORM_AGENT_GSA_NAME="kubeagents-platform-gsa-1"', proc.stderr)

    def test_guard_cluster_ownership_refuses_when_create_cluster_false_against_managed_cluster(self):
        """When create_cluster is false but state manages cluster, apply refuses destruction."""
        state_list = "module.gke_cluster.google_container_cluster.standard[0]"
        proc = self._run_guard(
            "guard_cluster_ownership",
            state_list=state_list,
            tfvar_create_cluster='"false"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("create_cluster is false, but this state already manages the cluster", proc.stderr)
        self.assertIn("Applying now would plan the cluster's DESTRUCTION", proc.stderr)

    def test_guard_cluster_ownership_names_a_shared_prefix_when_the_state_holds_another_cluster(self):
        """Under a shared custom KUBE_AGENTS_STATE_PREFIX the managed entry can be
        some other cluster; "set create_cluster = true" would then plan that
        one's replacement, so the remedy is the prefix, not the variable."""
        proc = self._run_guard(
            "guard_cluster_ownership",
            state_list="module.gke_cluster.google_container_cluster.autopilot[0]",
            state_show='resource "google_container_cluster" "autopilot" {\n    name = "other-cluster"\n}',
            tfvar_create_cluster='"false"',
            tfvar_cluster_name='"this-cluster"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("manages a DIFFERENT cluster, 'other-cluster'", proc.stderr)
        self.assertIn("KUBE_AGENTS_STATE_PREFIX", proc.stderr)
        self.assertNotIn("Set create_cluster = true", proc.stderr)

    def test_the_state_list_is_read_once_until_something_writes_state(self):
        with tempfile.NamedTemporaryFile(delete=False) as log:
            log_path = log.name
        try:
            proc = self._run_guard(
                f'export TF_STUB_LOG="{log_path}"; load_state; load_state; in_state x || true; '
                'state_changed; load_state'
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            reads = pathlib.Path(log_path).read_text().count("state list")
        finally:
            os.unlink(log_path)
        self.assertEqual(reads, 2, "two reads: the first, and the one after state_changed")

    def test_guard_cluster_ownership_passes_a_create_when_no_cluster_exists(self):
        proc = self._run_guard("guard_cluster_ownership", state_list="", tfvar_create_cluster="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_cluster_ownership_passes_a_create_the_state_already_manages(self):
        proc = self._run_guard(
            "guard_cluster_ownership",
            state_list="module.gke_cluster.google_container_cluster.autopilot[0]",
            tfvar_create_cluster="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_cluster_ownership_refuses_a_create_over_a_live_cluster_outside_state(self):
        """The 409 a retry after an interrupted install hits, refused before the apply (#1296)."""
        proc = self._run_guard(
            "guard_cluster_ownership",
            state_list="",
            tfvar_create_cluster="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("create_cluster is true, but cluster", proc.stderr)
        self.assertIn("this state does not manage it", proc.stderr)
        self.assertIn("uninstall.sh", proc.stderr)

    def test_unmanaged_cluster_kms_is_forgotten_before_an_adoption_apply(self):
        """State an interrupted install leaves holds the adopted CMEK key; with
        create_cluster = false the module would destroy it (#1296)."""
        proc = self._run_guard(
            "forget_unmanaged_cluster_kms",
            state_list="module.gke_cluster.google_kms_crypto_key.gke_key[0]\nmodule.gke_cluster.google_kms_key_ring.gke_keyring[0]",
            tfvar_create_cluster='"false"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("forgetting module.gke_cluster.google_kms_crypto_key.gke_key[0]", proc.stdout)
        self.assertIn("forgetting module.gke_cluster.google_kms_key_ring.gke_keyring[0]", proc.stdout)

    def test_destroy_forgets_the_shared_kms_grant_with_the_key(self):
        """Installs in a project that use the same cluster key share the key's
        one grant to the GKE service agent, so destroying the grant cut off the
        other clusters (#4261). The cluster itself is still destroyed."""
        kms = [
            "module.gke_cluster.google_kms_crypto_key.gke_key[0]",
            "module.gke_cluster.google_kms_key_ring.gke_keyring[0]",
            "module.gke_cluster.google_kms_crypto_key_iam_member.gke_kms_binding[0]",
            "module.gke_cluster.google_project_service_identity.gke_service_agent[0]",
            "module.github_minter[0].google_kms_crypto_key.minter",
            "module.github_minter[0].google_kms_key_ring.minter",
        ]
        cluster = "module.gke_cluster.google_container_cluster.standard[0]"
        proc = self._run_guard("forget_kms", state_list="\n".join(kms + [cluster]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for address in kms:
            self.assertIn(f"forgetting {address} ", proc.stdout)
        self.assertNotIn(f"forgetting {cluster}", proc.stdout)

    def test_forget_kms_skips_what_is_not_in_state(self):
        proc = self._run_guard(
            "forget_kms",
            state_list="module.gke_cluster.google_kms_crypto_key_iam_member.gke_kms_binding[0]",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("forgetting "), 1, proc.stdout)

    def test_cluster_kms_is_kept_when_this_state_creates_the_cluster(self):
        proc = self._run_guard(
            "forget_unmanaged_cluster_kms",
            state_list="module.gke_cluster.google_kms_crypto_key.gke_key[0]",
            tfvar_create_cluster='"true"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("forgetting", proc.stdout)

    def test_guard_kms_identity_no_op_when_the_state_manages_no_kms(self):
        proc = self._run_guard("guard_kms_identity", state_list="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_kms_identity_passes_when_configuration_matches_state(self):
        proc = self._run_guard(
            "guard_kms_identity",
            state_list="module.gke_cluster.google_kms_crypto_key.gke_key[0]",
            state_show='resource "google_kms_crypto_key" "gke_key" {\n    name = "k8s-secret-encryption-key"\n}',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_kms_identity_refuses_a_renamed_key(self):
        """name is ForceNew on google_kms_crypto_key: a changed GKE_DB_KMS_KEY
        plans the live key's destruction, which schedules its versions for
        destruction and leaves etcd unreadable."""
        proc = self._run_guard(
            "guard_kms_identity",
            state_list="module.gke_cluster.google_kms_crypto_key.gke_key[0]",
            state_show='resource "google_kms_crypto_key" "gke_key" {\n    name = "k8s-secret-encryption-key"\n}',
            tfvar_kms_key='"k8s-secret-encryption-key-v2"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("kms_key_name resolved to 'k8s-secret-encryption-key-v2', but this state manages the CMEK resource 'k8s-secret-encryption-key'", proc.stderr)
        self.assertIn('GKE_DB_KMS_KEY="k8s-secret-encryption-key"', proc.stderr)

    def test_guard_kms_identity_refuses_a_renamed_key_ring(self):
        proc = self._run_guard(
            "guard_kms_identity",
            state_list="module.gke_cluster.google_kms_key_ring.gke_keyring[0]",
            state_show='resource "google_kms_key_ring" "gke_keyring" {\n    name = "platform-agent-keyring"\n}',
            tfvar_kms_keyring='"ring-two"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("kms_keyring_name resolved to 'ring-two'", proc.stderr)
        self.assertIn('GKE_DB_KMS_KEYRING="platform-agent-keyring"', proc.stderr)

    def test_guard_kms_identity_stands_down_on_an_adoption_apply(self):
        """create_cluster = false manages no CMEK: forget_unmanaged_cluster_kms
        owns that shape, and a name check there would refuse the forget."""
        proc = self._run_guard(
            "guard_kms_identity",
            state_list="module.gke_cluster.google_kms_crypto_key.gke_key[0]",
            state_show='resource "google_kms_crypto_key" "gke_key" {\n    name = "k8s-secret-encryption-key"\n}',
            tfvar_kms_key='"k8s-secret-encryption-key-v2"',
            tfvar_create_cluster='"false"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_release_namespace_no_op_when_release_not_in_state(self):
        proc = self._run_guard("guard_release_namespace", state_list="")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_release_namespace_passes_when_configuration_matches_state(self):
        proc = self._run_guard(
            "guard_release_namespace",
            state_list="helm_release.kube_agents",
            state_show='resource "helm_release" "kube_agents" {\n    name      = "kube-agents"\n    namespace = "kubeagents-system"\n}',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_release_namespace_refuses_a_release_move(self):
        """helm_release.namespace is ForceNew: a changed NAMESPACE plans destroy-and-recreate.

        The release has a count (install_helm_releases), so a state written since
        holds it at [0]; a state from before holds the unindexed address until
        the apply runs the moved block, and this guard runs before that apply.
        Both must be refused."""
        for address in ("helm_release.kube_agents[0]", "helm_release.kube_agents"):
            with self.subTest(address=address):
                proc = self._run_guard(
                    "guard_release_namespace",
                    state_list=address,
                    state_show='resource "helm_release" "kube_agents" {\n    name      = "kube-agents"\n    namespace = "kubeagents-system"\n}',
                    tfvar_namespace='"agents-two"',
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("namespace resolved to 'agents-two', but this state's release runs in 'kubeagents-system'", proc.stderr)
                self.assertIn(f"({address})", proc.stderr)
                self.assertIn('NAMESPACE="kubeagents-system"', proc.stderr)

    # terraform state show prints a number bare and the top-level attributes
    # before the nested blocks; the node_pool block repeats the name.
    _STANDARD_CLUSTER_STATE = (
        'resource "google_container_cluster" "standard" {\n'
        '    initial_node_count = 1\n'
        '    name               = "fleet-host"\n'
        '    node_pool {\n'
        '        initial_node_count = 1\n'
        '        name               = "default-pool"\n'
        '    }\n'
        '}'
    )

    def test_guard_standard_node_count_no_op_without_a_standard_cluster_in_state(self):
        """An Autopilot install, or an adopted cluster, has no standard[0] to replace."""
        proc = self._run_guard(
            "guard_standard_node_count",
            state_list="module.gke_cluster.google_container_cluster.autopilot[0]",
            tfvar_standard_node_count="3",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_standard_node_count_passes_when_configuration_matches_state(self):
        proc = self._run_guard(
            "guard_standard_node_count",
            state_list="module.gke_cluster.google_container_cluster.standard[0]",
            state_show=self._STANDARD_CLUSTER_STATE,
            tfvar_standard_node_count="1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_standard_node_count_refuses_a_changed_count(self):
        """initial_node_count is ForceNew on the cluster: a changed count plans its destroy-and-recreate."""
        proc = self._run_guard(
            "guard_standard_node_count",
            state_list="module.gke_cluster.google_container_cluster.standard[0]",
            state_show=self._STANDARD_CLUSTER_STATE,
            tfvar_standard_node_count="2",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("standard_node_count resolved to '2', but this state's cluster was created with 1 node(s) per zone", proc.stderr)
        self.assertIn("cluster's DESTRUCTION", proc.stderr)
        self.assertIn("TF_VAR_standard_node_count=1", proc.stderr)

    # terraform state show on the Standard cluster: attributes first, then the
    # nested blocks sorted, so cluster_autoscaling (whose
    # auto_provisioning_defaults carries its own disk_type) precedes
    # node_config, and node_pool repeats the pool's node_config after it.
    @staticmethod
    def _standard_cluster_state(machine_type, disk_size_gb, disk_type):
        return (
            'resource "google_container_cluster" "standard" {\n'
            '    initial_node_count = 1\n'
            '    name               = "fleet-host"\n'
            '    cluster_autoscaling {\n'
            '        enabled = false\n'
            '        auto_provisioning_defaults {\n'
            '            disk_size = 100\n'
            '            disk_type = "pd-ssd"\n'
            '        }\n'
            '    }\n'
            '    node_config {\n'
            f'        disk_size_gb = {disk_size_gb}\n'
            f'        disk_type    = "{disk_type}"\n'
            f'        machine_type = "{machine_type}"\n'
            '        workload_metadata_config {\n'
            '            mode = "GKE_METADATA"\n'
            '        }\n'
            '    }\n'
            '    node_pool {\n'
            '        initial_node_count = 1\n'
            '        name               = "default-pool"\n'
            '        node_config {\n'
            f'            disk_size_gb = {disk_size_gb}\n'
            f'            disk_type    = "{disk_type}"\n'
            f'            machine_type = "{machine_type}"\n'
            '        }\n'
            '    }\n'
            '}'
        )

    @staticmethod
    def _gvisor_pool_state(machine_type, disk_size_gb, disk_type):
        return (
            'resource "google_container_node_pool" "gvisor" {\n'
            '    initial_node_count = 1\n'
            '    name               = "gvisor-pool"\n'
            '    node_config {\n'
            f'        disk_size_gb = {disk_size_gb}\n'
            f'        disk_type    = "{disk_type}"\n'
            f'        machine_type = "{machine_type}"\n'
            '        sandbox_config {\n'
            '            type = "GVISOR"\n'
            '        }\n'
            '    }\n'
            '}'
        )

    # The fleet profile's gVisor shape, and the same pool built with an
    # explicit gvisor_machine_type beside the profile.
    _FLEET_GVISOR_SHAPE = ("n2-standard-4", 150, "pd-balanced")
    _FLEET_GVISOR_SHAPE_EXPLICIT_MACHINE = ("n2-standard-8", 150, "pd-balanced")
    _FLEET_GVISOR_OUTPUTS = {"gvisor_machine_type": '"n2-standard-4"', "gvisor_disk_size_gb": "150"}
    _FLEET_STANDARD_OUTPUTS = {"standard_machine_type": '"n2-standard-8"', "standard_disk_size_gb": "200"}
    _STANDARD_ADDRESS = "module.gke_cluster.google_container_cluster.standard[0]"
    _GVISOR_ADDRESS = "module.gke_cluster.google_container_node_pool.gvisor[0]"

    def test_guard_node_pool_shape_no_op_without_a_standard_pool_in_state(self):
        """An Autopilot install has neither pool; a first Standard apply has none in state yet."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list="module.gke_cluster.google_container_cluster.autopilot[0]",
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_node_pool_shape_passes_when_the_resolved_shape_matches_state(self):
        """A small host with nothing named: the recorded shape is the resolved one. The
        cluster_autoscaling block's pd-ssd must not be read as the pool's disk type."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_node_pool_shape_refuses_a_lost_profile_line(self):
        """A fleet host whose TF_VAR_sizing_profile line is gone resolves the small shape;
        with no sizing input named, the apply that would recreate every node is refused."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced"),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "standard_machine_type resolved to 'e2-standard-4', but this state's cluster runs the default pool on 'n2-standard-8'",
            proc.stderr)
        self.assertIn("recreate EVERY node of the default pool", proc.stderr)
        self.assertIn("TF_VAR_sizing_profile=<profile>", proc.stderr)
        self.assertIn("TF_VAR_standard_machine_type=n2-standard-8", proc.stderr)

    def test_guard_node_pool_shape_treats_a_blanked_profile_line_as_lost(self):
        """TF_VAR_sizing_profile= exports "", which the module reads as small; so does the guard."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced"),
            tfvar_sizing_profile='""',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no sizing input asks for the change", proc.stderr)

    def test_guard_node_pool_shape_passes_a_resize_the_profile_names(self):
        """sizing_profile set to a profile other than the one the last apply recorded, small
        included, is the operator asking for the shape."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced"),
            tfvar_sizing_profile='"small"',
            recorded_outputs={"sizing_profile": "fleet"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_node_pool_shape_passes_a_profile_set_on_a_state_that_recorded_none(self):
        """A state from before the composition recorded the profile (terraform output says the
        output is not found): a profile set now names the shape, as any first setting does."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_STANDARD_OUTPUTS,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_node_pool_shape_treats_a_state_with_no_outputs_as_recording_none(self):
        """terraform output prints nothing and exits 0 when the state carries no output at all."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_STANDARD_OUTPUTS,
            output_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_node_pool_shape_refuses_a_lost_explicit_line_beside_a_kept_profile(self):
        """A fleet host built with TF_VAR_gvisor_machine_type=n2-standard-8 beside
        TF_VAR_sizing_profile=fleet, the explicit line lost and the profile kept: the profile is
        the one the last apply recorded, so it names no change, and the apply that would recreate
        the gVisor pool's nodes onto the profile's n2-standard-4 is refused."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE_EXPLICIT_MACHINE),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_GVISOR_OUTPUTS,
            recorded_outputs={"sizing_profile": "fleet"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "gvisor_machine_type resolved to 'n2-standard-4', but this state's cluster runs the gVisor pool on 'n2-standard-8'",
            proc.stderr)
        self.assertIn("sizing_profile is 'fleet', the profile the last apply recorded", proc.stderr)
        self.assertIn("TF_VAR_gvisor_machine_type=n2-standard-8", proc.stderr)

    # The host the fleet sizing guide's `mode: next` row describes, as the
    # installer builds it: both pools on the small profile, the gVisor pool's
    # machine type set beside it by an explicit TF_VAR_gvisor_machine_type line,
    # and the last apply's two root outputs recording that.
    _SMALL_STANDARD_SHAPE = ("e2-standard-4", 100, "pd-balanced")
    _SMALL_GVISOR_SHAPE_EXPLICIT_MACHINE = ("n2-standard-8", 100, "pd-balanced")
    _FLEET_OUTPUTS = {**_FLEET_STANDARD_OUTPUTS, **_FLEET_GVISOR_OUTPUTS}
    _SMALL_HOST_RECORDED_OUTPUTS = {"sizing_profile": "small",
                                    "node_pool_shape_inputs": "gvisor_machine_type"}

    def _small_host_state(self):
        return {
            self._STANDARD_ADDRESS: self._standard_cluster_state(*self._SMALL_STANDARD_SHAPE),
            self._GVISOR_ADDRESS: self._gvisor_pool_state(*self._SMALL_GVISOR_SHAPE_EXPLICIT_MACHINE),
        }

    def test_guard_node_pool_shape_refuses_a_lost_explicit_line_beside_a_changed_profile(self):
        """That host upsized to the fleet profile from a shell or clone without the gVisor
        line: the changed profile names the default pool's resize, which goes through, and
        nothing about the gVisor pool's machine type, which the last apply recorded as an
        explicit input; the apply that would recreate the gVisor pool's nodes onto the
        profile's n2-standard-4 is refused with the line to put back."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=f"{self._STANDARD_ADDRESS}\n{self._GVISOR_ADDRESS}",
            state_show_by_address=self._small_host_state(),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_OUTPUTS,
            recorded_outputs=self._SMALL_HOST_RECORDED_OUTPUTS,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "gvisor_machine_type resolved to 'n2-standard-4', but this state's cluster runs the gVisor pool on 'n2-standard-8'",
            proc.stderr)
        self.assertIn("a shape the last apply set", proc.stderr)
        self.assertIn("through TF_VAR_gvisor_machine_type", proc.stderr)
        self.assertIn("Put back TF_VAR_gvisor_machine_type=n2-standard-8", proc.stderr)
        self.assertNotIn("standard_machine_type resolved", proc.stderr)

    def test_guard_node_pool_shape_passes_a_changed_profile_beside_a_kept_explicit_line(self):
        """The same upsizing with the gVisor line still in place: the profile names the resize
        of every attribute it decides, the default pool's and the gVisor disk's, and the
        explicit machine type resolves to the shape in state, so nothing is refused."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=f"{self._STANDARD_ADDRESS}\n{self._GVISOR_ADDRESS}",
            state_show_by_address=self._small_host_state(),
            tfvar_sizing_profile='"fleet"',
            tfvar_pool_shapes={"gvisor_machine_type": '"n2-standard-8"'},
            module_outputs={**self._FLEET_OUTPUTS, "gvisor_machine_type": '"n2-standard-8"'},
            recorded_outputs=self._SMALL_HOST_RECORDED_OUTPUTS,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_node_pool_shape_refuses_a_recorded_explicit_line_before_reading_the_profile(self):
        """A kept profile beside a lost explicit line the last apply recorded: the refusal names
        the recorded line rather than the profile, which is read only for an attribute no
        explicit input decided."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE_EXPLICIT_MACHINE),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_GVISOR_OUTPUTS,
            recorded_outputs={"sizing_profile": "fleet",
                              "node_pool_shape_inputs": "gvisor_machine_type"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("a shape the last apply set", proc.stderr)
        self.assertNotIn("the profile the last apply recorded", proc.stderr)

    def test_guard_node_pool_shape_lets_a_dropped_explicit_line_go_when_the_shape_matches(self):
        """An explicit line dropped once the profile renders the same shape asks for no change:
        the resolved shape is the recorded one, so no output is consulted and the next apply
        records the input as unset."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_GVISOR_OUTPUTS,
            recorded_outputs={"sizing_profile": "fleet",
                              "node_pool_shape_inputs": "gvisor_machine_type gvisor_disk_size_gb"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_node_pool_shape_reads_the_recorded_profile_past_stderr_noise(self):
        """The same lost explicit line beside a kept profile, with terraform output writing a
        TF_LOG line to stderr before the value it prints: the recorded profile is the value
        alone, so the profile still names no change and the apply is still refused."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE_EXPLICIT_MACHINE),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_GVISOR_OUTPUTS,
            recorded_outputs={"sizing_profile": "fleet"},
            output_stderr_noise="2026-11-04T08:00:00.000Z [INFO]  Terraform version: 1.15.8",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sizing_profile is 'fleet', the profile the last apply recorded", proc.stderr)

    def test_guard_gvisor_pool_teardown_no_op_without_a_pool_in_state(self):
        proc = self._run_guard("guard_gvisor_pool_teardown", state_list="", tfvar_enable_gvisor="false")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_gvisor_pool_teardown_passes_a_kept_pool(self):
        proc = self._run_guard("guard_gvisor_pool_teardown", state_list=self._GVISOR_ADDRESS,
                               tfvar_enable_gvisor="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_gvisor_pool_teardown_refuses_a_pool_the_flag_drops(self):
        """The upgrade that read a missing ENABLE_GVISOR as false planned the pool's destroy."""
        proc = self._run_guard("guard_gvisor_pool_teardown", state_list=self._GVISOR_ADDRESS,
                               tfvar_enable_gvisor="false")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("this state's cluster runs the gVisor pool", proc.stderr)
        self.assertIn("would DESTROY that pool", proc.stderr)
        self.assertIn('set ENABLE_GVISOR="true" in install.env', proc.stderr)
        self.assertIn("--allow-node-pool-destroy", proc.stderr)

    def test_guard_gvisor_pool_teardown_lets_a_confirmed_destroy_go(self):
        proc = self._run_guard("guard_gvisor_pool_teardown", state_list=self._GVISOR_ADDRESS,
                               tfvar_enable_gvisor="false",
                               extra_env={"KUBEAGENTS_ALLOW_NODE_POOL_DESTROY": "true"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("as KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true confirms", proc.stderr)

    def test_guard_gvisor_pool_teardown_runs_on_apply(self):
        text = (_REPO_ROOT / "terraform/examples/full-install/lifecycle.sh").read_text()
        apply = text[text.index("  apply)\n"):]
        apply = apply[: apply.index("log \"terraform apply\"")]
        self.assertIn("guard_gvisor_pool_teardown", apply)

    def test_guard_node_pool_shape_lets_a_gvisor_pool_being_removed_go(self):
        """enable_gvisor_node_pool off with the pool still in state is the apply that destroys
        it, not one that recreates its nodes: the pool's shape is not read, whatever it was
        built with, and the lost explicit line beside it asks for nothing to be put back."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE_EXPLICIT_MACHINE),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_GVISOR_OUTPUTS,
            recorded_outputs={"sizing_profile": "fleet"},
            tfvar_enable_gvisor="false",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_node_pool_shape_refuses_a_kept_profile_whose_shape_changed(self):
        """When medium gets a shape of its own, a host on a kept TF_VAR_sizing_profile=medium
        line asked for nothing; the resize waits until an input names it."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
            tfvar_sizing_profile='"medium"',
            module_outputs=self._FLEET_STANDARD_OUTPUTS,
            recorded_outputs={"sizing_profile": "medium"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sizing_profile is 'medium', the profile the last apply recorded", proc.stderr)

    def test_guard_node_pool_shape_fails_closed_when_the_recorded_profile_cannot_be_read(self):
        """A terraform output that fails for any reason but a missing output is the backend's
        failure, and the guard refuses rather than reading it as a first setting. The first
        output read is the recorded inputs, so that is the read the refusal names."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
            tfvar_sizing_profile='"fleet"',
            module_outputs=self._FLEET_STANDARD_OUTPUTS,
            output_stub="echo 'Error: Failed to load state: storage: object does not exist' >&2; exit 1",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not read output node_pool_shape_inputs", proc.stderr)
        self.assertIn("Failed to load state", proc.stderr)

    def test_guard_node_pool_shape_passes_a_resize_the_explicit_input_names(self):
        """An explicit standard_machine_type beside a lost profile line changes that one
        attribute deliberately; the disks still match the small state, so nothing else trips."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced"),
            tfvar_pool_shapes={"standard_machine_type": '"n2-standard-8"'},
            module_outputs={"standard_machine_type": '"n2-standard-8"'},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_node_pool_shape_refuses_a_changed_gvisor_disk(self):
        """The gVisor pool is read too, and a number attribute (state show prints it bare)."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._GVISOR_ADDRESS,
            state_show=self._gvisor_pool_state(*self._FLEET_GVISOR_SHAPE),
            module_outputs={"gvisor_machine_type": '"n2-standard-4"'},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "gvisor_disk_size_gb resolved to '100', but this state's cluster runs the gVisor pool on '150'",
            proc.stderr)
        self.assertIn("TF_VAR_gvisor_disk_size_gb=150", proc.stderr)

    def test_guard_node_pool_shape_refuses_an_older_default_pools_disk_type_until_named(self):
        """A default pool created when GKE defaulted to pd-standard: the module resolves
        pd-balanced, a rolling node recreation, so the move waits for standard_disk_type."""
        state = self._standard_cluster_state("e2-standard-4", 100, "pd-standard")
        refused = self._run_guard(
            "guard_node_pool_shape", state_list=self._STANDARD_ADDRESS, state_show=state)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("standard_disk_type resolved to 'pd-balanced'", refused.stderr)
        named = self._run_guard(
            "guard_node_pool_shape", state_list=self._STANDARD_ADDRESS, state_show=state,
            tfvar_pool_shapes={"standard_disk_type": '"pd-balanced"'})
        self.assertEqual(named.returncode, 0, named.stderr)

    def test_guard_node_pool_shape_reads_a_typed_null_number_as_unset(self):
        """terraform console prints an unset number input as tonumber(null); read raw, it
        would count as a named input and let the shrink through. The machine type matches
        the small output so the guard, which refuses on the first mismatch, reaches the
        disk size, the one attribute whose input is a number."""
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 200, "pd-balanced"),
            tfvar_pool_shapes={"standard_disk_size_gb": "tonumber(null)"},
            tfvar_sizing_profile="tostring(null)",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("standard_disk_size_gb resolved to '100'", proc.stderr)

    def test_guard_node_pool_shape_reads_a_state_show_that_writes_past_the_value(self):
        """node_config_attr's filter stops at its first match. A `state show` piped
        straight into it still has output to write, meets a closed pipe and dies of
        SIGPIPE, and pipefail ends the apply with 141 and no message. The stub's output
        is longer than a pipe holds, so no timing decides the result: the first run
        catches the 141 on a shape that matches, the second that the value read from
        the long output is the recorded one."""
        padding = "\n".join(
            f"# line {number:05d} after the resource text" for number in range(_LONG_STATE_SHOW_LINES))
        proc = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("e2-standard-4", 100, "pd-balanced") + "\n" + padding,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

        lost_line = self._run_guard(
            "guard_node_pool_shape",
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced") + "\n" + padding,
        )
        self.assertEqual(lost_line.returncode, 1)
        self.assertIn(
            "standard_machine_type resolved to 'e2-standard-4', but this state's cluster runs the default pool on 'n2-standard-8'",
            lost_line.stderr)

    def test_guard_node_pool_shape_ends_on_a_state_show_that_fails(self):
        """The guard skips an attribute that state does not have, so a state show that
        fails must not read as one: the run ends with terraform's status, as it did
        when the filter was on the pipe."""
        proc = self._run_guard(
            'terraform() { [[ "${1:-} ${2:-}" == "state show" ]] && return 7; command terraform "$@"; }; '
            'guard_node_pool_shape; echo "the guard returned"',
            state_list=self._STANDARD_ADDRESS,
            state_show=self._standard_cluster_state("n2-standard-8", 200, "pd-balanced"),
        )
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertNotIn("the guard returned", proc.stdout)

    def test_guard_pubsub_subscription_no_op_when_chat_disabled(self):
        """A subscription in state whose feature is switched off is a teardown, not a rename."""
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list="module.chat_pubsub[0].google_pubsub_subscription.chat_events",
            state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n}',
            tfvar_enable_google_chat="false",
            tfvar_chat_sub_name='"custom-chat-events-sub"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_no_op_when_subscription_not_in_state(self):
        proc = self._run_guard("guard_pubsub_subscription", state_list="")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_passes_when_matches_state(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list="module.chat_pubsub[0].google_pubsub_subscription.chat_events",
            state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n}',
            tfvar_chat_sub_name='"platform-agent-chat-events-sub"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_differs_from_state(self):
        for addr in (
            "module.chat_pubsub[0].google_pubsub_subscription.chat_events[0]",
            "module.chat_pubsub[0].google_pubsub_subscription.chat_events",
        ):
            with self.subTest(addr=addr):
                proc = self._run_guard(
                    "guard_pubsub_subscription",
                    state_list=addr,
                    state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n}',
                    tfvar_chat_sub_name='"custom-chat-events-sub"',
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("chat_subscription_name resolved to 'custom-chat-events-sub', but this state manages Pub/Sub subscription 'platform-agent-chat-events-sub'", proc.stderr)
                self.assertIn('CHAT_SUB_NAME="platform-agent-chat-events-sub"', proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_topic_differs_from_state(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list="module.chat_pubsub[0].google_pubsub_subscription.chat_events",
            state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n    topic = "projects/test-proj/topics/platform-agent-chat-events"\n}',
            tfvar_chat_sub_name='"platform-agent-chat-events-sub"',
            tfvar_chat_topic_name='"renamed-chat-topic"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("chat_topic_name resolved to 'renamed-chat-topic', but this state's Pub/Sub subscription is attached to topic 'platform-agent-chat-events'", proc.stderr)
        self.assertIn('CHAT_TOPIC_NAME="platform-agent-chat-events"', proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_chat_project_or_manage_differs_from_state(self):
        for addr in (
            "module.chat_pubsub[0].google_pubsub_subscription.chat_events[0]",
            "module.chat_pubsub[0].google_pubsub_subscription.chat_events",
        ):
            with self.subTest(addr=addr, case="project"):
                proc = self._run_guard(
                    "guard_pubsub_subscription",
                    state_list=addr,
                    state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n    project = "workspace-chat-proj"\n    topic = "projects/workspace-chat-proj/topics/platform-agent-chat-events"\n}',
                    tfvar_chat_project_id='""',
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn(
                    "Google Chat project resolved to 'test-project', but this state's Pub/Sub subscription lives in project 'workspace-chat-proj'",
                    proc.stderr,
                )
                self.assertIn('CHAT_PROJECT_ID="workspace-chat-proj"', proc.stderr)

            with self.subTest(addr=addr, case="manage_false"):
                proc = self._run_guard(
                    "guard_pubsub_subscription",
                    state_list=addr,
                    state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n    project = "workspace-chat-proj"\n    topic = "projects/workspace-chat-proj/topics/platform-agent-chat-events"\n}',
                    tfvar_chat_project_id='"workspace-chat-proj"',
                    tfvar_chat_manage_project="false",
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn(
                    "chat_manage_project resolved to 'false', but this state manages the Google Chat Pub/Sub subscription",
                    proc.stderr,
                )
                self.assertIn("terraform state rm 'module.chat_pubsub[0]' 'google_project_service.chat_project'", proc.stderr)

            with self.subTest(addr=addr, case="matches_custom_chat_project"):
                proc = self._run_guard(
                    "guard_pubsub_subscription",
                    state_list=addr,
                    state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n    project = "workspace-chat-proj"\n    topic = "projects/workspace-chat-proj/topics/platform-agent-chat-events"\n}',
                    tfvar_chat_project_id='"workspace-chat-proj"',
                    tfvar_chat_manage_project="true",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    # The drift and stockout subscriptions are the same resource type with the
    # same ForceNew name and topic, so the guard covers them too. A drift
    # recreate drops the audit records the detector exists to report, and the
    # detector stays Ready either way.
    _DRIFT_SUB_ADDRESS = "module.drift_pubsub[0].google_pubsub_subscription.drift_audit"
    _DRIFT_SUB_STATE = (
        'resource "google_pubsub_subscription" "drift_audit" {\n'
        '    name = "platform-agent-drift-audit-sub"\n'
        '    topic = "projects/test-proj/topics/platform-agent-drift-audit"\n}'
    )
    _STOCKOUT_SUB_ADDRESS = "google_pubsub_subscription.stockout_alerts[0]"
    _STOCKOUT_SUB_STATE = (
        'resource "google_pubsub_subscription" "stockout_alerts" {\n'
        '    name = "gke-stockout-alerts-sub"\n'
        '    topic = "projects/test-proj/topics/gke-stockout-alerts-topic"\n}'
    )

    def test_guard_pubsub_subscription_passes_when_drift_matches_state(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_no_op_when_drift_not_in_state(self):
        """Chat in state and clean, drift renamed but absent: only what state manages is checked."""
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list="module.chat_pubsub[0].google_pubsub_subscription.chat_events",
            state_show='resource "google_pubsub_subscription" "chat_events" {\n    name = "platform-agent-chat-events-sub"\n}',
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_sub='"renamed-drift-audit-sub"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_drift_subscription_differs(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_sub='"renamed-drift-audit-sub"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("drift_pubsub_subscription resolved to 'renamed-drift-audit-sub', but this state manages Pub/Sub subscription 'platform-agent-drift-audit-sub'", proc.stderr)
        self.assertIn("unacknowledged GKE audit records", proc.stderr)
        # No install.env key carries this name, so the advice names the passthrough
        # the front doors do read rather than inventing a key.
        self.assertIn("No install.env key carries this subscription name", proc.stderr)
        self.assertIn('TF_VAR_drift_pubsub_subscription="platform-agent-drift-audit-sub"', proc.stderr)
        self.assertNotIn("record it in install.env", proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_drift_topic_differs(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_topic='"renamed-drift-audit"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("drift_pubsub_topic resolved to 'renamed-drift-audit', but this state's Pub/Sub subscription is attached to topic 'platform-agent-drift-audit'", proc.stderr)
        self.assertIn("No install.env key carries this topic name", proc.stderr)
        self.assertIn('TF_VAR_drift_pubsub_topic="platform-agent-drift-audit"', proc.stderr)

    def test_guard_pubsub_subscription_refuses_a_blanked_name(self):
        """`TF_VAR_drift_pubsub_subscription=` in install.env exports "", which beats the default."""
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_sub='""',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("An empty resolution is a blanked variable rather than a rename", proc.stderr)
        self.assertIn('TF_VAR_drift_pubsub_subscription="platform-agent-drift-audit-sub"', proc.stderr)

    def test_guard_pubsub_subscription_refuses_a_blanked_topic(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_topic='""',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("drift_pubsub_topic resolved to ''", proc.stderr)
        self.assertIn("An empty resolution is a blanked variable rather than a rename", proc.stderr)

    def test_guard_pubsub_subscription_no_op_when_drift_disabled(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="false",
            tfvar_drift_sub='"renamed-drift-audit-sub"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_the_flag_cannot_be_read(self):
        """A terraform console that cannot answer stops the apply rather than
        reading as "feature disabled".

        The flag is assigned to a local before it is compared for this reason:
        tfvar ends in `exit 1`, which inside $( ) kills only the subshell, so
        `[[ "$(tfvar "$flag")" == "true" ]] || continue` would skip the row and
        let the rename through. Every other flag read in lifecycle.sh still has
        that inline shape, so this pins the one that does not.
        """
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_sub='"renamed-drift-audit-sub"',
            console_fail_var="enable_drift_pubsub",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("could not evaluate var.enable_drift_pubsub", proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_stockout_subscription_differs(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._STOCKOUT_SUB_ADDRESS,
            state_show=self._STOCKOUT_SUB_STATE,
            tfvar_enable_stockout="true",
            tfvar_stockout_sub='"renamed-stockout-sub"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stockout_pubsub_subscription resolved to 'renamed-stockout-sub', but this state manages Pub/Sub subscription 'gke-stockout-alerts-sub'", proc.stderr)
        self.assertIn("unacknowledged stockout alerts", proc.stderr)

    def test_guard_pubsub_subscription_refuses_when_stockout_topic_differs(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._STOCKOUT_SUB_ADDRESS,
            state_show=self._STOCKOUT_SUB_STATE,
            tfvar_enable_stockout="true",
            tfvar_stockout_topic='"renamed-stockout-topic"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stockout_pubsub_topic resolved to 'renamed-stockout-topic', but this state's Pub/Sub subscription is attached to topic 'gke-stockout-alerts-topic'", proc.stderr)

    def test_guard_pubsub_subscription_no_op_when_stockout_disabled(self):
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list=self._STOCKOUT_SUB_ADDRESS,
            state_show=self._STOCKOUT_SUB_STATE,
            tfvar_enable_stockout="false",
            tfvar_stockout_sub='"renamed-stockout-sub"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_guard_pubsub_subscription_checks_every_subscription_in_state(self):
        """Chat clean and drift renamed in one state: the loop must not stop at the first row.

        The terraform stub answers `state show` with the same body whatever address it
        is given, so the chat variables are pointed at that body's names to make the
        chat row compare equal and the loop reach the drift one.
        """
        proc = self._run_guard(
            "guard_pubsub_subscription",
            state_list="module.chat_pubsub[0].google_pubsub_subscription.chat_events\n" + self._DRIFT_SUB_ADDRESS,
            state_show=self._DRIFT_SUB_STATE,
            tfvar_chat_sub_name='"platform-agent-drift-audit-sub"',
            tfvar_chat_topic_name='"platform-agent-drift-audit"',
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_sub='"renamed-drift-audit-sub"',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("drift_pubsub_subscription resolved to 'renamed-drift-audit-sub'", proc.stderr)

    def test_guard_minter_key_no_op_when_minter_disabled(self):
        """When enable_github_minter is false, guard_minter_key passes cleanly."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"false"',
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertEqual(proc.stderr, "")

    def test_guard_minter_key_passes_when_key_version_enabled(self):
        """When enable_github_minter is true and key version exists in ENABLED state, apply proceeds."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/1",
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertEqual(proc.stderr, "")

    def test_guard_minter_key_refuses_when_no_enabled_key_version(self):
        """When enable_github_minter is true but key has no ENABLED version, apply refuses to prevent wedged helm wait."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("enable_github_minter is true, but KMS signing key 'us-central1/github-token-minter-keyring/github-token-minter-key' has no ENABLED version.", proc.stderr)
        self.assertIn("Applying now would deploy the minter and wedge waiting on its readiness probe.", proc.stderr)
        # A key never imported has nothing to restore: the import advice stands.
        self.assertIn("Import the GitHub App private key before applying", proc.stderr)
        self.assertNotIn("adopt-kms", proc.stderr)

    def test_guard_minter_key_names_the_restore_when_versions_are_scheduled_for_destruction(self):
        """A raw terraform destroy leaves the key's versions DESTROY_SCHEDULED.

        The apply is still refused (the guard runs before adopt_kms, so a refused
        apply changes no state), but the message names the restore adopt-kms does
        instead of sending the operator to re-import the private key.
        """
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_scheduled_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/1",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("has no ENABLED version.", proc.stderr)
        self.assertIn("Its versions are scheduled for destruction", proc.stderr)
        self.assertIn("Run './lifecycle.sh adopt-kms'", proc.stderr)
        self.assertNotIn("Import the GitHub App private key", proc.stderr)

    def test_guard_minter_key_names_the_gcloud_restore_when_the_key_is_still_in_state(self):
        """adopt_kms restores only a key it imports or untaints, so for a key still in
        state the guard names the gcloud restore, not adopt-kms, which would change nothing."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_scheduled_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/1",
            state_list="module.github_minter[0].google_kms_crypto_key.minter",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Its versions are scheduled for destruction", proc.stderr)
        self.assertIn("The key is still in Terraform state", proc.stderr)
        self.assertIn("gcloud kms keys versions restore <version> --key github-token-minter-key", proc.stderr)
        self.assertNotIn("adopt-kms", proc.stderr)

    def test_guard_minter_key_names_the_enable_when_versions_are_only_disabled(self):
        """A restore leaves a version DISABLED until it is enabled: the guard names the
        gcloud enable, in state or out of it, not a re-import."""
        for state_list in ("", "module.github_minter[0].google_kms_crypto_key.minter"):
            with self.subTest(state_list=state_list):
                proc = self._run_guard(
                    "guard_minter_key",
                    tfvar_enable_minter='"true"',
                    gcloud_key_version="",
                    gcloud_disabled_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/1",
                    state_list=state_list,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("has no ENABLED version.", proc.stderr)
                self.assertIn("Its versions are disabled, as a restore leaves them.", proc.stderr)
                self.assertIn(
                    "gcloud kms keys versions enable <version> --key github-token-minter-key --keyring github-token-minter-keyring --location us-central1 --project test-project",
                    proc.stderr,
                )
                self.assertIn(
                    "import the new App key into this key and set githubMinter.kms.keyVersion to its version in extra_helm_values instead.",
                    proc.stderr,
                )
                self.assertNotIn("versions restore", proc.stderr)
                self.assertNotIn("adopt-kms", proc.stderr)
                self.assertNotIn("Import the GitHub App private key before applying", proc.stderr)

    def test_guard_minter_key_names_the_restore_when_versions_are_scheduled_and_disabled(self):
        """Scheduled versions need the restore first; its advice already names the enable."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_scheduled_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/2",
            gcloud_disabled_version="projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring/cryptoKeys/github-token-minter-key/cryptoKeyVersions/1",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Its versions are scheduled for destruction", proc.stderr)
        self.assertNotIn("Its versions are disabled", proc.stderr)

    def test_guard_minter_key_keeps_the_import_advice_when_the_disabled_query_fails(self):
        """If the DISABLED list fails, nothing says a version can be enabled, so the import advice stands."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_disabled_fail=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Import the GitHub App private key before applying", proc.stderr)
        self.assertNotIn("Its versions are disabled", proc.stderr)

    def test_guard_minter_key_keeps_the_import_advice_when_the_scheduled_query_fails(self):
        """If the second list fails, nothing says the versions are restorable, so the import advice stands."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_scheduled_fail=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Import the GitHub App private key before applying", proc.stderr)
        self.assertNotIn("adopt-kms", proc.stderr)

    def test_guard_minter_key_warns_and_proceeds_when_gcloud_fails(self):
        """When enable_github_minter is true but gcloud command fails, guard_minter_key logs warning and allows apply."""
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_kms_fail=True,
        )
        self.assertEqual(proc.returncode, 0, f"unexpected failure: {proc.stderr}")
        self.assertIn("could not verify Cloud KMS signing key 'us-central1/github-token-minter-keyring/github-token-minter-key' for GitHub minter", proc.stderr)
        self.assertIn("Proceeding with apply", proc.stderr)

    def test_guard_minter_key_refuses_when_key_does_not_exist_yet(self):
        """A NOT_FOUND keyring or key is the first-apply wedge itself, so the guard refuses rather than proceeding.

        Terraform creates the keyring and key import-only, so before the first apply
        neither exists and `gcloud kms keys versions list` exits non-zero with
        NOT_FOUND. Treating that like an unreachable API would let the apply build
        the cluster and then hang forever on the minter's readiness probe.
        """
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_kms_fail=True,
            gcloud_kms_error="ERROR: (gcloud.kms.keys.versions.list) NOT_FOUND: KeyRing projects/test-project/locations/us-central1/keyRings/github-token-minter-keyring not found.",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("KMS signing key 'us-central1/github-token-minter-keyring/github-token-minter-key' does not exist yet.", proc.stderr)
        self.assertIn("Applying now would deploy the minter and wedge waiting on its readiness probe.", proc.stderr)
        self.assertNotIn("Proceeding with apply", proc.stderr)
        # The first-install wedge: nothing to restore, so the import advice stands.
        self.assertIn("Import the GitHub App private key before applying", proc.stderr)
        self.assertNotIn("adopt-kms", proc.stderr)

    def test_guard_minter_key_refuses_when_cloud_kms_is_not_enabled_yet(self):
        """A disabled Cloud KMS API is the same first-apply state as an absent key.

        main.tf enables cloudkms.googleapis.com as part of the very apply this
        guard runs ahead of, so on a genuinely fresh project the probe comes back
        SERVICE_DISABLED rather than NOT_FOUND. Reading only NOT_FOUND let the
        first apply -- the wedge the guard exists for -- fall into warn-and-proceed.
        """
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_kms_fail=True,
            gcloud_kms_error="ERROR: (gcloud.kms.keys.versions.list) FAILED_PRECONDITION: Cloud Key Management Service (KMS) API has not been used in project 123 before or it is disabled.",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("does not exist yet.", proc.stderr)
        self.assertNotIn("Proceeding with apply", proc.stderr)

    def test_guard_minter_key_ignores_a_gcloud_notice_on_stderr(self):
        """A warning gcloud writes to stderr on a zero exit must not be read back as a key version.

        The version list and stderr are captured separately for this reason: merged,
        `head -1` takes the notice, the guard sees a non-empty "version" and passes
        against a key that has none -- the exact wedge it exists to prevent.
        """
        proc = self._run_guard(
            "guard_minter_key",
            tfvar_enable_minter='"true"',
            gcloud_key_version="",
            gcloud_kms_notice="WARNING: Your active project does not match the quota project.",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("has no ENABLED version.", proc.stderr)

    # The drift trio. adopt_kms must never import it, and guard_drift_adoption
    # refuses the apply that would. create_cluster is false throughout so the
    # cluster CMEK half adds no adoption targets, and the minter and stockout
    # flags stay off, so what either function does with the trio is all that is
    # left. gcloud exits 0 for "every describe finds its resource", 1 for none.

    def test_adopt_kms_never_imports_the_drift_pubsub_trio(self):
        """Adoption is by name and cannot tell a leftover from the trio another
        live install owns, so this one is refused rather than adopted."""
        proc = self._run_guard(
            "adopt_kms",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("drift-audit", proc.stdout)
        self.assertNotIn("drift_pubsub", proc.stdout)
        self.assertIn("resource adoption complete: 0 imported", proc.stdout)

    def test_adopt_kms_never_imports_the_stockout_pubsub_trio(self):
        """Like the drift trio, the stockout trio is never imported by adopt_kms."""
        proc = self._run_guard(
            "adopt_kms",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("stockout", proc.stdout)
        self.assertIn("resource adoption complete: 0 imported", proc.stdout)

    # A tainted KMS resource in state. Cloud KMS answers 403 "API has not been
    # used in project ... before or it is disabled" to some requests for a few
    # minutes after a project's first enablement, including the read-back of a
    # create that succeeded. Terraform then taints the resource, the next apply
    # plans its replacement, and the create 409s because GCP cannot delete a key
    # ring or key. adopt_kms untaints what exists rather than letting that run.

    _KEYRING = "module.gke_cluster.google_kms_key_ring.gke_keyring[0]"
    _KEY = "module.gke_cluster.google_kms_crypto_key.gke_key[0]"

    def _run_with_stub_log(self, func_call, **kwargs):
        """_run_guard with TF_STUB_LOG exported; returns (proc, log text)."""
        with tempfile.NamedTemporaryFile(delete=False) as log:
            log_path = log.name
        try:
            proc = self._run_guard(f'export TF_STUB_LOG="{log_path}"; {func_call}', **kwargs)
            return proc, pathlib.Path(log_path).read_text()
        finally:
            os.unlink(log_path)

    def test_adopt_kms_untaints_a_tainted_key_ring_that_exists(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f'# {self._KEYRING}: (tainted)\nresource "google_kms_key_ring" "gke_keyring" {{\n    name = "platform-agent-keyring"\n}}',
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"untainting {self._KEYRING}", proc.stdout)
        self.assertIn(f"untaint {self._KEYRING}", log)
        # The key is in state and sound, so it is neither untainted nor imported.
        self.assertNotIn(f"untaint {self._KEY}", log)
        self.assertNotIn("adopting", proc.stdout)
        self.assertIn("resource adoption complete: 0 imported, 1 untainted", proc.stdout)

    def test_adopt_kms_untaints_without_asking_gcloud(self):
        """gcloud's describe can draw the same 403 in the same window; a
        "does not exist" from it must not let the replacement run."""
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=self._KEYRING,
            state_show=f"# {self._KEYRING}: (tainted)",
            gcloud_stub="exit 1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"untaint {self._KEYRING}", log)

    _STOCKOUT_TOPIC = "google_pubsub_topic.stockout_alerts[0]"

    def test_adopt_kms_leaves_a_tainted_deletable_resource_to_its_replacement(self):
        """`terraform taint` is how an operator rebuilds a stockout topic;
        only what GCP cannot delete is untainted."""
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=self._STOCKOUT_TOPIC,
            state_show=f"# {self._STOCKOUT_TOPIC}: (tainted)",
            tfvar_enable_stockout="true",
            gcloud_stub="exit 1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("untaint", log)
        self.assertIn("0 imported, 0 untainted", proc.stdout)

    def test_a_failed_show_is_said_rather_than_read_as_nothing_tainted(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=self._KEYRING,
            state_show="",
            show_rc=1,
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("could not read the state for tainted resources", proc.stderr)
        self.assertNotIn("untaint", log)

    def test_a_header_read_before_show_failed_is_still_a_taint(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEYRING}: (tainted)",
            show_rc=1,
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("could not read the state for tainted resources", proc.stderr)
        self.assertIn(f"untaint {self._KEYRING}", log)

    # The minter's ownership check (#3504): adopt_kms imports a minter key ring
    # or key this state doesn't hold only when it is this install's own, or the
    # one github_minter_shared_kms_key names.
    _MINTER_KEYRING = "module.github_minter[0].google_kms_key_ring.minter"
    _MINTER_KEY = "module.github_minter[0].google_kms_crypto_key.minter"

    @staticmethod
    def _minter_gcloud(labels: str | None, key_exists: bool = True, labels_fail: bool = False) -> str:
        """gcloud for the adoption: the ring exists, the key exists or not, and
        `kms keys describe --format=value(labels)` prints the labels (or fails)."""
        if labels_fail:
            labels_behavior = "exit 1"
        else:
            labels_behavior = f"echo '{labels or ''}'; exit 0"
        return (
            'if [[ "$*" == *"kms keys describe"* && "$*" == *"value(labels)"* ]]; then\n'
            f"    {labels_behavior}\n"
            'elif [[ "$*" == *"kms keys describe"* ]]; then\n'
            f"    exit {0 if key_exists else 1}\n"
            "fi\n"
            "exit 0"
        )

    def _adopt_minter(self, labels, **kwargs):
        kwargs.setdefault("tfvar_cluster_name", '"cluster-b"')
        return self._run_with_stub_log(
            "adopt_kms",
            state_list="",
            tfvar_create_cluster="false",
            tfvar_enable_minter="true",
            tfvar_enable_google_chat="false",
            gcloud_stub=self._minter_gcloud(labels, **{k: kwargs.pop(k) for k in ("key_exists", "labels_fail") if k in kwargs}),
            **kwargs,
        )

    def test_another_installs_minter_key_is_refused(self):
        proc, log = self._adopt_minter("kube-agents-cluster=cluster-a;kube-agents-namespace=kubeagents-system")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("belongs to install cluster-a/kubeagents-system", proc.stderr)
        self.assertIn("github_minter_shared_kms_key", proc.stderr)
        self.assertNotIn("import ", log)

    def test_an_unlabelled_minter_key_is_refused(self):
        """A key from before the labels may be another install's: refused, not guessed."""
        proc, log = self._adopt_minter("")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("carries no owner labels", proc.stderr)
        self.assertNotIn("import ", log)
        # The way out for an install's own key from before the labels, on the
        # paths that never ran the interview (upgrade.sh, the Day-2 menu).
        self.assertIn("MINTER_ADOPT_KEY=github-token-minter-keyring/github-token-minter-key in install.env", proc.stderr)

    def test_this_installs_own_minter_key_is_adopted(self):
        proc, log = self._adopt_minter("kube-agents-cluster=cluster-b;kube-agents-namespace=kubeagents-system")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("its owner labels name this install", proc.stdout)
        self.assertIn(f"import {self._MINTER_KEYRING}", log)
        self.assertIn(f"import {self._MINTER_KEY}", log)

    def test_the_same_cluster_in_another_namespace_is_another_install(self):
        proc, log = self._adopt_minter("kube-agents-cluster=cluster-b;kube-agents-namespace=team-two")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("belongs to install cluster-b/team-two", proc.stderr)

    def test_the_key_named_as_shared_is_adopted_whatever_its_labels(self):
        proc, log = self._adopt_minter(
            "", tfvar_minter_shared_key='"github-token-minter-keyring/github-token-minter-key"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("names it as shared on purpose", proc.stdout)
        self.assertIn(f"import {self._MINTER_KEY}", log)

    def test_an_unlabelled_key_named_explicitly_is_adopted_as_this_installs_own(self):
        """The installer names it when KMS_KEYRING and KMS_KEY were given; the apply then labels it."""
        proc, log = self._adopt_minter(
            "", tfvar_minter_adopt_key='"github-token-minter-keyring/github-token-minter-key"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("carries no owner labels and was named explicitly", proc.stdout)
        self.assertIn(f"import {self._MINTER_KEY}", log)

    def test_labels_win_over_an_explicit_name(self):
        proc, log = self._adopt_minter(
            "kube-agents-cluster=cluster-a;kube-agents-namespace=kubeagents-system",
            tfvar_minter_adopt_key='"github-token-minter-keyring/github-token-minter-key"')
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("import ", log)

    def test_a_shared_key_naming_another_key_adopts_nothing(self):
        """The opt-in names one resource; it isn't a switch that lets any key in."""
        proc, log = self._adopt_minter(
            "kube-agents-cluster=cluster-a;kube-agents-namespace=kubeagents-system",
            tfvar_minter_shared_key='"github-token-minter-keyring/some-other-key"')
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("import ", log)

    def test_a_ring_whose_key_does_not_exist_yet_is_adopted(self):
        proc, log = self._adopt_minter("", key_exists=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"import {self._MINTER_KEYRING}", log)
        self.assertNotIn(f"import {self._MINTER_KEY}", log)

    def test_unreadable_owner_labels_refuse_rather_than_adopt(self):
        proc, log = self._adopt_minter(None, labels_fail=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Could not read the owner labels", proc.stderr)
        self.assertNotIn("import ", log)

    def test_a_minter_key_already_in_state_is_not_checked(self):
        """An existing install's own key is in its state: no describe, no refusal."""
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._MINTER_KEYRING}\n{self._MINTER_KEY}",
            tfvar_create_cluster="false",
            tfvar_enable_minter="true",
            tfvar_enable_google_chat="false",
            gcloud_stub=self._minter_gcloud(None, labels_fail=True),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("owner labels", proc.stderr)

    def test_the_tainted_list_is_not_read_when_no_kms_resource_is_in_state(self):
        proc, log = self._run_with_stub_log("adopt_kms", state_list="", gcloud_stub="exit 1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("show", log)

    def test_the_tainted_list_is_read_by_adopt_kms_alone(self):
        """terraform show loads every provider schema; the guards do not pay for it."""
        proc, log = self._run_with_stub_log(
            "guard_kms_identity; guard_cluster_ownership",
            state_list=self._KEYRING,
            state_show=f"# {self._KEYRING}:",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("show", log)

    def test_a_failed_untaint_is_warned_and_the_apply_goes_on(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEYRING}: (tainted)",
            untaint_stub="exit 1",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"untaint {self._KEYRING}", log)
        self.assertIn(f"could not untaint {self._KEYRING}", proc.stderr)
        self.assertIn("0 imported, 0 untainted", proc.stdout)

    def test_the_tainted_list_is_read_once_for_every_target(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEYRING}: (tainted)\n# {self._KEY}: (tainted)",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log.count("show"), 1, log)
        self.assertEqual(log.count("untaint "), 2, log)

    def test_adopt_kms_does_not_touch_a_sound_resource_in_state(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEYRING}:",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("untaint", log)
        self.assertNotIn("adopting", proc.stdout)
        self.assertIn("resource adoption complete: 0 imported, 0 untainted", proc.stdout)

    def test_adopt_kms_restores_the_versions_of_an_untainted_key(self):
        proc, log = self._run_with_stub_log(
            "adopt_kms",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEY}: (tainted)",
            gcloud_stub="exit 0",
            gcloud_key_version="1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"untaint {self._KEY}", log)
        self.assertIn("restoring key version k8s-secret-encryption-key/1", proc.stdout)

    # run_apply: the apply is retried, after a wait, when it failed on that same
    # propagation 403, and on nothing else.

    _KMS_403 = (
        "Error: Error creating CryptoKey: googleapi: Error 403: Google Cloud KMS API "
        "has not been used in project 123 before or it is disabled."
    )

    _STATE_BACKEND_503 = """╷
│ Error: Failed to open state file at gs://test-tfstate/kube-agents/test/default.tfstate: Get "https://storage.googleapis.com/storage/v1/b/test-tfstate/o/default.tfstate?alt=json": googleapi: got HTTP response code 503 with body: {
│   "error": {
│     "code": 503,
│     "message": "Authentication backend unavailable.",
│     "status": "UNAVAILABLE"
│   }
│ }
╵"""

    # The Google front end answers a 502 with an HTML page, not the API's JSON.
    _STATE_BACKEND_502_HTML = """╷
│ Error: Failed to open state file at gs://test-tfstate/kube-agents/test/default.tfstate: Get "https://storage.googleapis.com/storage/v1/b/test-tfstate/o/default.tfstate?alt=json": googleapi: got HTTP response code 502 with body: <!DOCTYPE html>
│ <html lang=en><title>Error 502 (Server Error)!!1</title>
╵"""

    # A 403 reads the same the second time: the identity lacks the role.
    _STATE_BACKEND_403 = """╷
│ Error: Failed to open state file at gs://test-tfstate/kube-agents/test/default.tfstate: googleapi: Error 403: sa@project.iam.gserviceaccount.com does not have storage.objects.get access to the Google Cloud Storage object., forbidden
│   "error": {
│     "code": 403,
│     "status": "PERMISSION_DENIED"
│   }
╵"""

    def _apply_stub_failing_first(self, times, message):
        """A terraform apply that fails `times` times with `message`, then succeeds."""
        return (
            f'if [[ $(grep -c "^apply" "$TF_STUB_LOG") -le {times} ]]; then '
            f'echo "{message}" >&2; exit 1; fi; echo "Apply complete!"; exit 0'
        )

    def test_run_apply_continues_after_a_cloud_kms_propagation_failure(self):
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(1, self._KMS_403),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 2, log)
        self.assertIn("Apply complete!", proc.stdout)
        self.assertIn("Cloud KMS", proc.stderr)
        self.assertIn("attempt 2 of", proc.stderr)

    def test_run_apply_retries_on_the_older_name_of_the_api(self):
        older = (
            "Error 403: Cloud Key Management Service (KMS) API has not been used in "
            "project 123 before or it is disabled."
        )
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(1, older),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 2, log)

    def test_run_apply_untaints_between_attempts(self):
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            state_list=f"{self._KEYRING}\n{self._KEY}",
            state_show=f"# {self._KEYRING}: (tainted)",
            gcloud_stub="exit 0",
            apply_stub=self._apply_stub_failing_first(1, self._KMS_403),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(log.index("apply"), log.index(f"untaint {self._KEYRING}"), log)
        self.assertLess(log.index(f"untaint {self._KEYRING}"), log.rindex("apply"), log)

    def test_run_apply_does_not_retry_another_api_s_identical_403(self):
        other_api = (
            "Error 403: Kubernetes Engine API has not been used in project 123 before "
            "or it is disabled."
        )
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(1, other_api),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 1, log)

    def test_run_apply_does_not_retry_any_other_failure(self):
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(1, "Error: Error creating Cluster: googleapi: Error 409"),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 1, log)
        self.assertNotIn("attempt", proc.stderr)

    def test_run_apply_gives_up_after_its_attempt_budget(self):
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 KMS_API_PROPAGATION_ATTEMPTS=3 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(99, self._KMS_403),
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 3, log)
        self.assertIn("run it again", proc.stderr)

    def test_tfvar_retries_a_transient_state_backend_error(self):
        """kube-agents#5349: the pre-apply guards read some fifty variables
        through terraform console, each read opens the remote state, and one
        Cloud Storage 503 ended the whole provision. A transient answer is
        retried; the value comes back and the caller never sees the blip."""
        proc, log = self._run_with_stub_log(
            "STATE_BACKEND_WAIT_SECONDS=0 tfvar cluster_name",
            tfvar_cluster_name='"platform-agent-host"',
            console_transient_fails=2,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "platform-agent-host")
        self.assertEqual(log.count("console var.cluster_name"), 3, log)
        self.assertIn("attempt 2 of 4", proc.stderr)
        self.assertIn("attempt 3 of 4", proc.stderr)
        self.assertNotIn("could not evaluate", proc.stderr)

    def test_tfvar_gives_up_after_its_attempt_budget(self):
        """A backend that stays down is still a failure, and the terraform
        error is printed, not swallowed: the operator reads what the backend
        said, then how many times it was asked."""
        proc, log = self._run_with_stub_log(
            "STATE_BACKEND_WAIT_SECONDS=0 STATE_BACKEND_ATTEMPTS=3 tfvar cluster_name",
            console_transient_fails=99,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("console var.cluster_name"), 3, log)
        self.assertIn('"code": 503', proc.stderr)
        self.assertIn("could not evaluate var.cluster_name", proc.stderr)
        self.assertIn("attempt 3 of 3", proc.stderr)
        self.assertNotIn("attempt 4 of", proc.stderr)

    def test_tfvar_does_not_retry_a_configuration_error(self):
        """A console that cannot load the configuration reads the same the
        second time; only the backend's transient answers are retried."""
        proc, log = self._run_with_stub_log(
            "STATE_BACKEND_WAIT_SECONDS=0 tfvar enable_drift_pubsub",
            console_fail_var="enable_drift_pubsub",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("console var.enable_drift_pubsub"), 1, log)
        self.assertIn("could not evaluate var.enable_drift_pubsub", proc.stderr)
        self.assertNotIn("attempt", proc.stderr)

    def test_tfvar_retries_a_transient_error_whose_body_is_not_json(self):
        """The Google front end serves an HTML page for a 502; only the
        `got HTTP response code` wrapper says what happened."""
        proc, log = self._run_with_stub_log(
            "STATE_BACKEND_WAIT_SECONDS=0 tfvar cluster_name",
            tfvar_cluster_name='"platform-agent-host"',
            console_transient_fails=1,
            console_transient_error=self._STATE_BACKEND_502_HTML,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "platform-agent-host")
        self.assertEqual(log.count("console var.cluster_name"), 2, log)
        self.assertIn("attempt 2 of 4", proc.stderr)

    def test_tfvar_does_not_retry_a_permanent_backend_error(self):
        """A 403 from the state bucket is the closest shape to the transient
        answer -- same wrapper, same JSON body -- and must not be retried."""
        proc, log = self._run_with_stub_log(
            "STATE_BACKEND_WAIT_SECONDS=0 tfvar cluster_name",
            console_transient_fails=99,
            console_transient_error=self._STATE_BACKEND_403,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(log.count("console var.cluster_name"), 1, log)
        self.assertIn("could not evaluate var.cluster_name", proc.stderr)
        self.assertIn("Error 403", proc.stderr)
        self.assertNotIn("attempt", proc.stderr)

    def test_run_apply_keeps_a_log_file_that_stdout_points_at(self):
        """`lifecycle.sh apply > apply.log`: what the guards wrote before the
        apply stays, and the apply's output follows it. A capture through
        /dev/fd/N re-opens and truncates the file on Linux."""
        with tempfile.NamedTemporaryFile(delete=False) as out:
            out_path = out.name
        try:
            proc = self._run_guard(
                "echo before-the-apply; run_apply -auto-approve -input=false",
                apply_stub='echo "Apply complete!"; exit 0',
                stdout_path=out_path,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text = pathlib.Path(out_path).read_text()
        finally:
            os.unlink(out_path)
        self.assertLess(text.index("before-the-apply"), text.index("Apply complete!"), text)
        self.assertNotIn("\0", text)

    def test_run_apply_lets_terraform_finish_after_ctrl_c(self):
        """Ctrl-C reaches the whole pipeline. The filter already ignores it
        (test_the_filter_outlives_ctrl_c_so_terraform_can_shut_down); tee must
        too, or terraform's next write hits a closed pipe and SIGPIPE kills it
        before it has saved state."""
        with tempfile.NamedTemporaryFile(delete=False) as out:
            out_path = out.name
        apply_stub = (
            'trap \'echo "Interrupt received."; exit 1\' INT; '
            'echo "apply started"; sleep 20; echo "apply finished"; exit 0'
        )
        try:
            proc = self._run_guard(
                "run_apply -auto-approve -input=false",
                apply_stub=apply_stub,
                stdout_path=out_path,
                sigint_after="apply started",
            )
            text = pathlib.Path(out_path).read_text()
        finally:
            os.unlink(out_path)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Interrupt received.", text)

    def test_run_apply_returns_terraforms_code_when_tee_cannot_write_its_copy(self):
        proc, log = self._run_with_stub_log(
            "run_apply -auto-approve -input=false",
            apply_stub='echo "Apply complete!"; exit 0',
            tee_fails=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Apply complete!", proc.stdout)
        self.assertIn("could not keep a full copy of the apply output", proc.stderr)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 1, log)

    def test_run_apply_does_not_retry_from_a_copy_tee_could_not_keep(self):
        """The apply failed on the 403 but tee kept no copy of it; the
        decision reads the copy, not the stream, so no retry."""
        proc, log = self._run_with_stub_log(
            "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
            apply_stub=self._apply_stub_failing_first(99, self._KMS_403),
            tee_fails=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not keep a full copy", proc.stderr)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 1, log)

    def test_run_apply_does_not_retry_an_apply_the_operator_interrupted(self):
        """Terraform traps SIGINT and exits 1 after printing what it had
        collected, a 403 included; its own interrupt line is the stop."""
        with tempfile.NamedTemporaryFile(delete=False) as out:
            out_path = out.name
        # A second invocation exits at once, so a regression fails on the
        # apply count below rather than on the harness deadline with a
        # sleeping stub left behind.
        apply_stub = (
            'if [[ $(grep -c "^apply" "$TF_STUB_LOG") -gt 1 ]]; then echo "second apply"; exit 1; fi; '
            'trap \'echo "Interrupt received."; echo "' + self._KMS_403 + '"; exit 1\' INT; '
            'echo "apply started"; sleep 20; echo "apply finished"; exit 0'
        )
        try:
            proc, log = self._run_with_stub_log(
                "KMS_API_PROPAGATION_WAIT_SECONDS=0 run_apply -auto-approve -input=false",
                apply_stub=apply_stub,
                stdout_path=out_path,
                sigint_after="apply started",
            )
        finally:
            os.unlink(out_path)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(log.count("apply -auto-approve -input=false"), 1, log)
        self.assertNotIn("attempt 2", proc.stderr)

    def test_run_apply_passes_a_clean_apply_through_once(self):
        proc, log = self._run_with_stub_log(
            "run_apply -auto-approve -input=false",
            apply_stub='echo "Apply complete!"; exit 0',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(log.count("apply"), 1, log)
        self.assertIn("Apply complete!", proc.stdout)

    def test_guard_drift_adoption_refuses_a_trio_this_state_does_not_manage(self):
        """A second install in the project reaches the apply with all three
        already there; importing them takes over whichever install owns them."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Pub/Sub topic 'platform-agent-drift-audit' already exists", proc.stderr)
        self.assertIn("Pub/Sub subscription 'platform-agent-drift-audit-sub' already exists", proc.stderr)
        self.assertIn("Log Router sink 'platform-agent-drift-audit-sink' already exists", proc.stderr)

    def test_guard_drift_adoption_names_every_way_out(self):
        """Rename, import, delete, or go without -- and which one applies
        depends on the thing the guard cannot see: whose trio this is. So it
        prints all four, with the commands for the three that have any.

        The count is the assertion. A refusal that names three of them reads
        as complete to the operator it stops, who then takes the closest fit
        rather than the right one -- deleting a trio they could have imported
        is the expensive direction."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('TF_VAR_drift_pubsub_topic="<a-different-name>"', proc.stderr)
        self.assertIn('TF_VAR_drift_pubsub_subscription="<a-different-name>"', proc.stderr)
        self.assertIn('TF_VAR_drift_pubsub_sink="<a-different-name>"', proc.stderr)
        self.assertIn("gcloud pubsub topics delete platform-agent-drift-audit --project test-project", proc.stderr)
        self.assertIn("gcloud pubsub subscriptions delete platform-agent-drift-audit-sub --project test-project", proc.stderr)
        self.assertIn("gcloud logging sinks delete platform-agent-drift-audit-sink --project test-project", proc.stderr)
        self.assertIn(
            "terraform import 'module.drift_pubsub[0].google_pubsub_topic.drift_audit' "
            "projects/test-project/topics/platform-agent-drift-audit",
            proc.stderr,
        )
        self.assertIn("ENABLE_DRIFT_DETECTOR=false", proc.stderr)
        # The source sinks a scoped install owns in the projects it lists, which the guard
        # does not probe: the refusal names the address and the import ID, both derived from
        # the names this state would create.
        self.assertIn(
            "terraform import 'module.drift_pubsub[0].google_logging_project_sink.source_drift_audit[\"<listed project>\"]' "
            "projects/<listed project>/sinks/platform-agent-drift-audit-sink-test-project",
            proc.stderr,
        )

    def test_guard_drift_adoption_checks_the_names_this_state_would_create(self):
        """A second install that already named its own trio must pass: the
        guard reads the drift_pubsub_* variables, never the module defaults,
        so the first install's default-named trio is not what it looks for."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            tfvar_drift_topic='"second-drift-audit"',
            tfvar_drift_sub='"second-drift-audit-sub"',
            tfvar_drift_sink='"second-drift-audit-sink"',
            gcloud_stub='if [[ "$*" == *"second-drift-audit"* ]]; then exit 1; fi; exit 0',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_drift_adoption_passes_on_a_trio_already_in_state(self):
        """The steady-state apply, and the one shape that proves this install
        owns the three."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="module.drift_pubsub[0].google_pubsub_topic.drift_audit\n"
                       "module.drift_pubsub[0].google_pubsub_subscription.drift_audit\n"
                       "module.drift_pubsub[0].google_logging_project_sink.drift_audit",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_drift_adoption_passes_on_a_first_install(self):
        """Nothing of the three exists, which is every install into a project
        that has none -- the common case, and it must stay silent."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_drift_adoption_refuses_on_one_of_the_three(self):
        """A teardown that reached two of them leaves one, and creating that
        one still 409s -- so a partial match is refused like a full one."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub='if [[ "$*" == *"logging sinks"* ]]; then exit 0; fi; exit 1',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Log Router sink 'platform-agent-drift-audit-sink' already exists", proc.stderr)
        self.assertNotIn("Pub/Sub topic", proc.stderr)

    def test_guard_drift_adoption_is_a_no_op_when_the_flag_is_off(self):
        """An install with the detector off creates none of the three, so a
        name collision with something else in the project is not its business."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="false",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_drift_adoption_prints_an_import_per_foreign_resource(self):
        """The other way to reach this refusal is a single install whose state
        went missing, where deleting the trio is the lossy answer and importing
        it is the right one. Only the resources actually found get a line: an
        import for something that is not there fails, and a reader who copies
        all three cannot tell which."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub='if [[ "$*" == *"logging sinks"* ]]; then exit 0; fi; exit 1',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            "terraform import 'module.drift_pubsub[0].google_logging_project_sink.drift_audit' "
            "projects/test-project/sinks/platform-agent-drift-audit-sink",
            proc.stderr,
        )
        self.assertNotIn("google_pubsub_topic.drift_audit'", proc.stderr)
        self.assertNotIn("google_pubsub_subscription.drift_audit'", proc.stderr)

    def test_guard_drift_adoption_import_ids_match_each_resource_type(self):
        """projects/<project>/<collection>/<name>, and the collection differs
        per resource. A single wrong one is a command that errors at the end of
        a refusal, where nobody will read it as the guard's fault."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("projects/test-project/topics/platform-agent-drift-audit", proc.stderr)
        self.assertIn("projects/test-project/subscriptions/platform-agent-drift-audit-sub", proc.stderr)
        self.assertIn("projects/test-project/sinks/platform-agent-drift-audit-sink", proc.stderr)

    def test_guard_drift_adoption_refuses_when_the_console_cannot_answer(self):
        """A terraform console that cannot evaluate enable_drift_pubsub must
        stop the run, not read as "not enabled" and wave the apply through.
        tfvar's own `exit 1` only kills a command substitution's subshell,
        which is why the guard assigns the value before comparing it."""
        proc = self._run_guard(
            "guard_drift_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_drift_pubsub="true",
            gcloud_stub="exit 0",
            console_fail_var="enable_drift_pubsub",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not evaluate var.enable_drift_pubsub", proc.stderr)

    def test_guard_stockout_adoption_refuses_a_trio_this_state_does_not_manage(self):
        """A second install in the project reaches apply with the stockout trio already there."""
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Pub/Sub topic 'gke-stockout-alerts-topic' already exists", proc.stderr)
        self.assertIn("Pub/Sub subscription 'gke-stockout-alerts-sub' already exists", proc.stderr)
        self.assertIn("Log Router sink 'gke-stockout-alerts-sink' already exists", proc.stderr)

    def test_guard_stockout_adoption_names_every_way_out(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('TF_VAR_stockout_pubsub_topic="<a-different-name>"', proc.stderr)
        self.assertIn('TF_VAR_stockout_pubsub_subscription="<a-different-name>"', proc.stderr)
        self.assertIn('TF_VAR_stockout_pubsub_sink="<a-different-name>"', proc.stderr)
        self.assertIn("gcloud pubsub topics delete gke-stockout-alerts-topic --project test-project", proc.stderr)
        self.assertIn("gcloud pubsub subscriptions delete gke-stockout-alerts-sub --project test-project", proc.stderr)
        self.assertIn("gcloud logging sinks delete gke-stockout-alerts-sink --project test-project", proc.stderr)
        self.assertIn(
            "terraform import 'google_pubsub_topic.stockout_alerts[0]' "
            "projects/test-project/topics/gke-stockout-alerts-topic",
            proc.stderr,
        )
        self.assertIn(
            "terraform import 'google_pubsub_subscription.stockout_alerts[0]' "
            "projects/test-project/subscriptions/gke-stockout-alerts-sub",
            proc.stderr,
        )
        self.assertIn(
            "terraform import 'google_logging_project_sink.stockout_alerts[0]' "
            "projects/test-project/sinks/gke-stockout-alerts-sink",
            proc.stderr,
        )
        self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=false", proc.stderr)
        self.assertNotIn("source_drift_audit", proc.stderr)

    def test_guard_stockout_adoption_checks_the_names_this_state_would_create(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            tfvar_stockout_topic='"second-stockout-alerts"',
            tfvar_stockout_sub='"second-stockout-alerts-sub"',
            tfvar_stockout_sink='"second-stockout-alerts-sink"',
            gcloud_stub='if [[ "$*" == *"second-stockout-alerts"* ]]; then exit 1; fi; exit 0',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_stockout_adoption_passes_on_a_trio_already_in_state(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="google_pubsub_topic.stockout_alerts[0]\n"
                       "google_pubsub_subscription.stockout_alerts[0]\n"
                       "google_logging_project_sink.stockout_alerts[0]",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_stockout_adoption_passes_on_a_first_install(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_stockout_adoption_refuses_on_one_of_the_three(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub='if [[ "$*" == *"logging sinks"* ]]; then exit 0; fi; exit 1',
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Log Router sink 'gke-stockout-alerts-sink' already exists", proc.stderr)
        self.assertNotIn("Pub/Sub topic", proc.stderr)
        self.assertIn(
            "terraform import 'google_logging_project_sink.stockout_alerts[0]' "
            "projects/test-project/sinks/gke-stockout-alerts-sink",
            proc.stderr,
        )
        self.assertNotIn("google_pubsub_topic.stockout_alerts", proc.stderr)

    def test_guard_stockout_adoption_is_a_no_op_when_the_flag_is_off(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="false",
            gcloud_stub="exit 0",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_guard_stockout_adoption_refuses_when_the_console_cannot_answer(self):
        proc = self._run_guard(
            "guard_stockout_adoption",
            state_list="",
            tfvar_create_cluster='"false"',
            tfvar_enable_stockout="true",
            gcloud_stub="exit 0",
            console_fail_var="enable_stockout_investigator",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("could not evaluate var.enable_stockout_investigator", proc.stderr)



class DeleteAgentCrEndpointTest(unittest.TestCase):
    """delete_agent_cr has to reach the cluster over the endpoint that answers.

    Its own guard cannot catch a wrong one. `get-credentials` is a describe plus
    a file write, neither of which touches the control plane, so it exits 0
    having written a kubeconfig naming an unroutable IP. The kubectl after it
    then reports an unreachable cluster and a namespace holding no
    PlatformAgent identically, and teardown returns success over the
    cluster-scoped RBAC the finalizer would have removed.
    """

    def _run_delete(self, dns_endpoint="gke-abc.us-central1.gke.goog",
                    allow_external="True", supports_flag=True, wedged=False,
                    agent_name="agent"):
        """Run delete_agent_cr against stubbed gcloud, kubectl and terraform.

        Returns (completed process, recorded get-credentials invocation).
        """
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            record = pathlib.Path(tmp) / "fetch.args"
            kubectl_record = pathlib.Path(tmp) / "kubectl.args"
            help_text = "--dns-endpoint" if supports_flag else "--internal-ip"
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(f"""#!/usr/bin/env bash
case "$*" in
  *"get-credentials --help"*) printf -- '{help_text}\\n'; exit 0 ;;
  *"clusters describe"*) printf '{dns_endpoint}\\t{allow_external}\\n'; exit 0 ;;
  *get-credentials*) printf '%s\\n' "$*" >> '{record}'; exit 0 ;;
esac
exit 0
""")
            gcloud.chmod(0o755)

            # No PlatformAgent in the namespace: the function logs and returns,
            # which is all these assertions need. What is under test is the
            # command that ran before it, not the deletion itself.
            kubectl = bin_dir / "kubectl"
            # wedged: one PlatformAgent whose delete times out, which walks the
            # finalizer patch, RBAC deletes, and JetStream PVC delete as well.
            kubectl.write_text(f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> '{kubectl_record}'
if [[ "{wedged}" == True ]]; then
  case "$*" in
    *"get platformagent"*) echo platformagent.kubeagents.x-k8s.io/{agent_name} ;;
    *"delete platformagent"*) exit 1 ;;
  esac
fi
exit 0
""")
            kubectl.chmod(0o755)

            terraform = bin_dir / "terraform"
            terraform.write_text("""#!/usr/bin/env bash
if [[ "${1:-}" == "console" ]]; then
    read -r expr
    case "$expr" in
        *cluster_name*) echo '"test-cluster"' ;;
        *project_id*)   echo '"test-project"' ;;
        *location*)     echo '"us-central1"' ;;
        *namespace*)    echo '"kubeagents-system"' ;;
        *)              echo 'null' ;;
    esac
fi
exit 0
""")
            terraform.chmod(0o755)

            script = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_LIFECYCLE_SH}"\ndelete_agent_cr\n'
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(_REPO_ROOT / "terraform" / "examples" / "full-install"),
            )
            self.kubectl_args = kubectl_record.read_text() if kubectl_record.exists() else ""
            return proc, (record.read_text() if record.exists() else "")

    def test_kubectl_names_the_context_it_fetched(self):
        # Not the kubeconfig's current context, which another get-credentials
        # sharing the file can move while the teardown runs.
        proc, _ = self._run_delete(wedged=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.kubectl_args.splitlines()
        # get, delete, patch, three RBAC deletes, the bus StatefulSet's
        # delete, and one JetStream claim delete per bus server ordinal
        # (0, 1, 2).
        self.assertEqual(len(calls), 10, self.kubectl_args)
        for call in calls:
            self.assertTrue(call.startswith("--context gke_test-project_us-central1_test-cluster "), call)

    def test_the_bus_statefulset_goes_before_its_claims(self):
        # A claim deleted while the StatefulSet still creates pods is
        # recreated with one and outlives it, pinned to that pod's zone; so
        # the StatefulSet is marked for deletion first, in the foreground. The
        # mark alone stops it creating pods, so nothing waits for them.
        proc, _ = self._run_delete(wedged=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls = self.kubectl_args.splitlines()
        sts = [i for i, c in enumerate(calls) if " delete statefulset " in c]
        pvcs = [i for i, c in enumerate(calls) if " delete pvc " in c]
        self.assertEqual(len(sts), 1, self.kubectl_args)
        self.assertTrue(pvcs and sts[0] < min(pvcs), self.kubectl_args)
        self.assertIn("--field-selector metadata.name=agent-a2a-nats", calls[sts[0]])
        self.assertIn("--cascade=foreground", calls[sts[0]])
        self.assertIn("--wait=false", calls[sts[0]])

    def test_wedged_finalizer_cleans_tokenreview_callout_rbac_and_jetstream_pvc(self):
        # When the operator's finalizer fails to clear in time, the script strips
        # the finalizer and manually cleans cluster-scoped RBAC (minimal,
        # tokenreview, callout tokenreview) and the next-mode JetStream PVC (#2795).
        # PVC deletion uses --wait=false to avoid blocking teardown, and both the
        # A2A callout ClusterRoleBinding and JetStream PVC filter on the instance
        # label to mirror the controller's ownership checks.
        proc, _ = self._run_delete(wedged=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "delete clusterrolebinding kubeagents:minimal:kubeagents-system:agent kubeagents:tokenreview:kubeagents-system:agent --ignore-not-found",
            self.kubectl_args,
        )
        self.assertIn(
            "delete clusterrolebinding -l app.kubernetes.io/instance=kubeagents-system-agent --field-selector metadata.name=kubeagents:a2a-callout-tokenreview:kubeagents-system:agent --ignore-not-found",
            self.kubectl_args,
        )
        self.assertIn(
            "delete clusterrole kubeagents:minimal:kubeagents-system:agent kubeagents:tokenreview:kubeagents-system:agent --ignore-not-found",
            self.kubectl_args,
        )
        # One claim per bus server: a three-server bus has three.
        for ordinal in (0, 1, 2):
            self.assertIn(
                f"delete pvc -n kubeagents-system -l app.kubernetes.io/instance=kubeagents-system-agent --field-selector metadata.name=data-agent-a2a-nats-{ordinal} --ignore-not-found --wait=false",
                self.kubectl_args,
            )

    def test_wedged_finalizer_truncates_long_instance_label_for_pvc(self):
        # Ensure that instanceLabel (>63 chars) is properly truncated to 63 chars
        # and trailing dashes/dots/underscores are trimmed as instanceLabel does.
        cases = [
            (
                "alphanumeric_cut_only",
                "a" * 60 + "-xyz",
                "kubeagents-system-" + ("a" * 45),
                63,
            ),
            (
                "trailing_dash_trimmed",
                "a" * 44 + "-" + "b" * 20,
                "kubeagents-system-" + ("a" * 44),
                62,
            ),
            (
                "multiple_trailing_punctuation_trimmed",
                "a" * 42 + "-.-" + "b" * 20,
                "kubeagents-system-" + ("a" * 42),
                60,
            ),
        ]
        for name, long_agent, expected_label, expected_len in cases:
            with self.subTest(name=name):
                proc, _ = self._run_delete(wedged=True, agent_name=long_agent)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(len(expected_label), expected_len)
                self.assertIn(
                    f"delete clusterrolebinding -l app.kubernetes.io/instance={expected_label} --field-selector metadata.name=kubeagents:a2a-callout-tokenreview:kubeagents-system:{long_agent} --ignore-not-found",
                    self.kubectl_args,
                )
                self.assertIn(
                    f"delete pvc -n kubeagents-system -l app.kubernetes.io/instance={expected_label} --field-selector metadata.name=data-{long_agent}-a2a-nats-0 --ignore-not-found --wait=false",
                    self.kubectl_args,
                )

    def test_it_uses_the_dns_endpoint_when_one_accepts_external_traffic(self):
        proc, args = self._run_delete()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("--dns-endpoint", args)

    def test_it_leaves_an_ordinary_cluster_on_its_ip_endpoint(self):
        # gcloud rejects the flag on a cluster with no externally reachable DNS
        # endpoint, so passing it blind would break the teardowns that work.
        for dns_endpoint, allow_external, supports_flag, why in (
            ("gke-abc.us-central1.gke.goog", "False", True, "external traffic is off"),
            ("", "True", True, "no DNS endpoint is published"),
            ("gke-abc.us-central1.gke.goog", "True", False, "this gcloud has no such flag"),
        ):
            with self.subTest(why=why):
                proc, args = self._run_delete(dns_endpoint, allow_external, supports_flag)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn("--dns-endpoint", args)
                self.assertIn("get-credentials test-cluster", args)


class UninstallHelmReleasesTest(unittest.TestCase):
    """uninstall_helm_releases removes the releases before terraform destroy (#2246).

    hashicorp/helm 3.x's Delete returns early, reporting success, whenever its
    existence check fails for any reason, so a destroy whose provider cannot
    reach the cluster leaves the release running. On a cluster this state did
    not create nothing else removes it, so the step uninstalls the releases this
    state installed with the helm CLI, and stops the destroy when it cannot.
    """

    # The release has a count (install_helm_releases); a state from before it
    # holds the unindexed address until an apply runs the moved block.
    _KUBE_AGENTS = "helm_release.kube_agents[0]"
    _KUBE_AGENTS_LEGACY = "helm_release.kube_agents"
    _CERT_MANAGER = "helm_release.cert_manager[0]"
    _CONTEXT = "gke_test-project_us-central1_test-cluster"

    def _run(self, state=(_KUBE_AGENTS,), helm=True, credentials_rc=0,
             list_output=None, list_rc=0, uninstall_rc=0, show_rc=0, list_stderr=""):
        """Run uninstall_helm_releases against stubbed terraform, gcloud and helm.

        `list_output` is what `helm list` prints; by default it names the
        release it was asked about, i.e. the release is still installed.
        Returns (completed process, helm calls one per line).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(root)
            calls = root / "helm.calls"
            bash = shutil.which("bash")

            state_list = "\n".join(state)
            # Shaped like `terraform state show` on a helm 3.x release: the
            # metadata attribute repeats name and namespace ahead of the
            # top-level ones, with the same values.
            (bin_dir / "terraform").write_text(f"""#!{bash}
case "$1" in
  state)
    case "$2" in
      list) printf '%b\\n' '{state_list}' ;;
      show)
        [[ {show_rc} == 0 ]] || exit {show_rc}
        case "$*" in
          *cert_manager*) name=cert-manager ns=cert-manager ;;
          *) name=kube-agents ns=kubeagents-system ;;
        esac
        printf '    metadata = {{\\n        name = "%s"\\n        namespace = "%s"\\n    }}\\n' "$name" "$ns"
        printf '    name = "%s"\\n    namespace = "%s"\\n' "$name" "$ns" ;;
    esac ;;
  console)
    read -r expr
    case "$expr" in
      *cluster_name*) echo '"test-cluster"' ;;
      *project_id*)   echo '"test-project"' ;;
      *location*)     echo '"us-central1"' ;;
      *)              echo 'null' ;;
    esac ;;
esac
exit 0
""")
            (bin_dir / "gcloud").write_text(f"""#!{bash}
case "$*" in
  *"get-credentials --help"*) exit 0 ;;
  *"clusters describe"*) exit 1 ;;
  *get-credentials*) exit {credentials_rc} ;;
esac
exit 0
""")
            list_cmd = (f"printf '%s\\n' '{list_output}'" if list_output is not None
                        else 'for a; do [[ "$prev" == --filter ]] && { a=${a#^}; echo "${a%$}"; }; prev=$a; done')
            if helm:
                (bin_dir / "helm").write_text(f"""#!{bash}
echo "helm $*" >> "{calls}"
case "$1" in
  list) {list_cmd}; [[ -z '{list_stderr}' ]] || echo '{list_stderr}' >&2; exit {list_rc} ;;
  uninstall) [[ {uninstall_rc} == 0 ]] || echo "Error: context deadline exceeded" >&2; exit {uninstall_rc} ;;
esac
exit 0
""")
            for stub in ("terraform", "gcloud", "helm"):
                if (bin_dir / stub).exists():
                    (bin_dir / stub).chmod(0o755)

            script = f'KUBE_AGENTS_SOURCE_ONLY=true source "{_LIFECYCLE_SH}"\nuninstall_helm_releases\n'
            proc = subprocess.run(
                [bash, "-c", script],
                capture_output=True,
                text=True,
                env={"PATH": str(bin_dir), "HOME": str(root)},
                cwd=str(_FULL_INSTALL),
                timeout=60,
            )
            return proc, calls.read_text() if calls.exists() else ""

    def _uninstalls(self, calls):
        return [line.split() for line in calls.splitlines() if line.startswith("helm uninstall")]

    def test_it_uninstalls_kube_agents_then_cert_manager_in_the_cluster_it_fetched(self):
        proc, calls = self._run(state=(self._CERT_MANAGER, self._KUBE_AGENTS))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        uninstalls = self._uninstalls(calls)
        # kube-agents first: its Certificate and Issuer are cert-manager kinds,
        # removed while cert-manager is still running.
        self.assertEqual([u[2] for u in uninstalls], ["kube-agents", "cert-manager"], calls)
        for uninstall, namespace in zip(uninstalls, ("kubeagents-system", "cert-manager")):
            self.assertIn(f"-n {namespace}", " ".join(uninstall))
            # Named, not the kubeconfig's current context, which another
            # get-credentials sharing it can move mid-teardown.
            self.assertIn(f"--kube-context {self._CONTEXT}", " ".join(uninstall))
            self.assertIn("--wait", uninstall)

    def test_a_state_from_before_the_count_still_uninstalls_kube_agents(self):
        proc, calls = self._run(state=(self._CERT_MANAGER, self._KUBE_AGENTS_LEGACY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([u[2] for u in self._uninstalls(calls)], ["kube-agents", "cert-manager"], calls)

    def test_a_cert_manager_this_state_did_not_install_is_left_alone(self):
        proc, calls = self._run(state=(self._KUBE_AGENTS,))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([u[2] for u in self._uninstalls(calls)], ["kube-agents"], calls)
        self.assertNotIn("cert-manager", calls)

    def test_a_cluster_this_state_created_is_left_to_terraform(self):
        # Destroying the cluster removes everything in it.
        for cluster in ("module.gke_cluster.google_container_cluster.autopilot[0]",
                        "module.gke_cluster.google_container_cluster.standard[0]"):
            with self.subTest(cluster=cluster):
                proc, calls = self._run(state=(cluster, self._KUBE_AGENTS), list_rc=1)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(calls, "")

    def test_nothing_in_state_calls_nothing(self):
        proc, calls = self._run(state=())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(calls, "")

    def test_a_release_already_gone_is_not_uninstalled(self):
        # A destroy re-run after one that stopped between the two steps.
        proc, calls = self._run(list_output="")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("helm list", calls)
        self.assertEqual(self._uninstalls(calls), [])
        self.assertIn("already gone", proc.stdout)

    def test_a_warning_on_stderr_is_not_a_release(self):
        proc, calls = self._run(list_output="", list_stderr="WARNING: Kubernetes configuration file is group-readable")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._uninstalls(calls), [])
        self.assertIn("already gone", proc.stdout)

    def test_a_warning_on_stderr_does_not_hide_a_release_that_is_there(self):
        proc, calls = self._run(list_stderr="WARNING: Kubernetes configuration file is group-readable")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual([u[2] for u in self._uninstalls(calls)], ["kube-agents"], calls)

    def test_a_host_without_helm_warns_and_leaves_it_to_terraform(self):
        proc, _ = self._run(helm=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("helm is not installed", proc.stderr)

    def test_a_cluster_without_credentials_warns_and_calls_no_helm(self):
        proc, calls = self._run(credentials_rc=1)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(calls, "")
        self.assertIn("could not fetch credentials", proc.stderr)

    def test_a_state_read_that_fails_stops_the_destroy_and_says_why(self):
        proc, calls = self._run(show_rc=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(calls, "")
        self.assertIn("terraform state show failed", proc.stderr)

    def test_helm_failing_stops_the_destroy_with_the_hand_run_command(self):
        # Going on would report success over a release that is still running.
        for why, kwargs in (("helm list failed", {"list_rc": 1}),
                            ("helm uninstall failed", {"uninstall_rc": 1})):
            with self.subTest(why=why):
                proc, _ = self._run(**kwargs)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(
                    f"helm uninstall kube-agents -n kubeagents-system --kube-context {self._CONTEXT} --wait",
                    proc.stderr,
                )


class MissingEndpointHelperTest(unittest.TestCase):
    """The fallback for a checkout with no scripts/installer/gke_dns_endpoint.sh.

    Nothing else reaches it. Every other test sources the checkout's own
    lifecycle.sh, and the script cd's to its own directory before resolving the
    helper three levels up, so the file is always there and the arm below never
    runs. It matters because it runs under `set -euo pipefail` at load time: a
    slip in its syntax, or a rename of `warn`, fails the whole teardown on
    exactly the incomplete checkout the arm exists to keep working.
    """

    def _source_without_helper(self, probe):
        """Source a copy of lifecycle.sh from a tree that has no helper."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            composition = root / "terraform" / "examples" / "full-install"
            composition.mkdir(parents=True)
            copied = composition / "lifecycle.sh"
            shutil.copy(_LIFECYCLE_SH, copied)
            # Three levels up, where the script looks. Copied because their
            # absence is a hard failure by design; this is about the helper.
            shutil.copy(_REPO_ROOT / "install.defaults.env", root / "install.defaults.env")
            # scripts/installer/gke_dns_endpoint.sh is deliberately not created.
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = f'KUBE_AGENTS_SOURCE_ONLY=true source "{copied}"\n{probe}'
            return subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(composition),
            )

    def test_a_checkout_without_the_helper_still_loads(self):
        # The arm runs at load time under `set -euo pipefail`. Broken, it takes
        # the teardown with it -- and only on the tree it was written for.
        proc = self._source_without_helper('echo "kind=$(type -t gke_dns_endpoint_flag)"')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("kind=function", proc.stdout, proc.stderr)

    def test_the_stub_leaves_the_flag_empty_so_teardown_dials_the_ip_endpoint(self):
        # delete_agent_cr splices the flag unquoted, so the stub's one job is to
        # leave nothing behind to splice.
        proc = self._source_without_helper(
            'GKE_DNS_ENDPOINT_FLAG=--stale\n'
            'gke_dns_endpoint_flag some-cluster us-central1 some-project\n'
            'echo "flag=[${GKE_DNS_ENDPOINT_FLAG}]"'
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("flag=[]", proc.stdout, proc.stderr)

    def test_it_warns_rather_than_falling_back_in_silence(self):
        proc = self._source_without_helper("true")
        self.assertIn("gke_dns_endpoint.sh", proc.stderr)
        self.assertIn("IP endpoint", proc.stderr)


# Terraform's own colouring, so the fixtures exercise the escape stripping the
# filter needs on a real CI stream.
_ESC = "\x1b"
_BOLD, _RESET, _YELLOW, _RED = f"{_ESC}[1m", f"{_ESC}[0m", f"{_ESC}[33m", f"{_ESC}[31m"

# Shaped like the helm_release diff CI printed, with fake values. The inner
# `}` lines sit deeper than metadata's own closing brace, which is what the
# filter must not stop at.
_FAKE_KEY = "fake-api-server-key-0123456789"
_FAKE_PEM = "-----BEGIN OPENSSH PRIVATE KEY-----"


def _helm_metadata_block(marker, colour, closing_suffix):
    # Terraform right-aligns action symbols in three columns ("  ~", "-/+"),
    # so an attribute name, and the brace that closes it, never move.
    sym = " " * (3 - len(marker)) + f"{colour}{marker}{_RESET}{_RESET}"
    return [
        f"    {sym} metadata                   = {{",
        f"        {sym} notes          = <<-EOT",
        "                NOTE: uninstalling needs the finalizer cleared first",
        f"            EOT{closing_suffix}",
        f"          {sym} values         = jsonencode(",
        "              {",
        "                  credentials = {",
        "                      data = {",
        f'                          API_SERVER_KEY          = "{_FAKE_KEY}"',
        "                          SANDBOX_SSH_PRIVATE_KEY = <<-EOT",
        f"                              {_FAKE_PEM}",
        "                          EOT",
        "                      }",
        "                  }",
        "              }",
        "          )",
        f"        }}{closing_suffix}",
    ]


_UPDATE_PLAN = "\n".join([
    "Terraform will perform the following actions:",
    "",
    f"{_BOLD}  # helm_release.kube_agents{_RESET} will be updated in-place",
    f'{_RESET}  {_YELLOW}~{_RESET}{_RESET} resource "helm_release" "kube_agents" {{',
    f'      {_YELLOW}~{_RESET}{_RESET} id                         = "kube-agents" -> (known after apply)',
    *_helm_metadata_block("~", _YELLOW, " -> (known after apply)"),
    f"      {_YELLOW}~{_RESET}{_RESET} values                     = (sensitive value)",
    "        # (26 unchanged attributes hidden)",
    "    }",
    "",
    f"{_BOLD}Plan:{_RESET} 0 to add, 1 to change, 0 to destroy.",
]) + "\n"

_DESTROY_PLAN = "\n".join([
    f"{_BOLD}  # helm_release.kube_agents{_RESET} will be {_BOLD}{_RED}destroyed{_RESET}",
    f'{_RESET}  {_RED}-{_RESET}{_RESET} resource "helm_release" "kube_agents" {{',
    *_helm_metadata_block("-", _RED, " -> null"),
    f'      {_RED}-{_RESET}{_RESET} name                       = "kube-agents" -> null',
    "    }",
    "",
    f"{_BOLD}Plan:{_RESET} 0 to add, 0 to change, 1 to destroy.",
]) + "\n"

# Real terraform puts the replace symbol on the resource line only, at column
# 0; the attributes inside carry their own action.
_REPLACE_PLAN = "\n".join([
    f'{_RED}-{_RESET}/{_YELLOW}+{_RESET} resource "helm_release" "kube_agents" {{',
    *_helm_metadata_block("~", _YELLOW, " -> (known after apply)"),
    '      ~ namespace = "old" -> "new" # forces replacement',
    "    }",
]) + "\n"

# google_compute_instance has a metadata map of its own. It is not chart
# values, and hiding it would hide a real diff from the operator.
_OTHER_RESOURCE_PLAN = "\n".join([
    f'{_RESET}  {_YELLOW}~{_RESET}{_RESET} resource "google_compute_instance" "bastion" {{',
    f"      {_YELLOW}~{_RESET}{_RESET} metadata = {{",
    '          ~ "enable-oslogin" = "FALSE" -> "TRUE"',
    "        }",
    "    }",
]) + "\n"

# `terraform show` prints attributes with no action symbol at all. This is
# Terraform 1.9.5 with helm provider 3.3.0 rendering a state that holds these
# fake values, byte for byte.
_SHOW_HELM_BODY = [
    '    chart     = "kube-agents"',
    '    id        = "kube-agents"',
    "    metadata  = {",
    '        app_version    = "0.7.0"',
    '        chart          = "kube-agents"',
    "        first_deployed = 1",
    "        last_deployed  = 2",
    '        name           = "kube-agents"',
    '        namespace      = "kubeagents-system"',
    "        notes          = <<-EOT",
    "            NOTE: uninstalling needs the finalizer cleared first",
    "        EOT",
    "        revision       = 7",
    "        values         = jsonencode(",
    "            {",
    "                credentials = {",
    "                    data = {",
    f'                        API_SERVER_KEY          = "{_FAKE_KEY}"',
    "                        SANDBOX_SSH_PRIVATE_KEY = <<-EOT",
    f"                            {_FAKE_PEM}",
    "                            abc",
    "                        EOT",
    "                    }",
    "                }",
    "            }",
    "        )",
    '        version        = "0.7.0"',
    "    }",
    '    name      = "kube-agents"',
    '    namespace = "kubeagents-system"',
    "    values    = (sensitive value)",
]
_SHOW_OUTPUT = "\n".join([
    "# helm_release.kube_agents:",
    'resource "helm_release" "kube_agents" {',
    *_SHOW_HELM_BODY,
    "}",
]) + "\n"

# A plan that imports the release has no action to show either, so its body
# carries no symbol; only the indent differs from `terraform show`.
_IMPORT_PLAN = "\n".join([
    "  # helm_release.kube_agents will be imported",
    '    resource "helm_release" "kube_agents" {',
    *("    " + line for line in _SHOW_HELM_BODY),
    "    }",
    "",
    "Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.",
]) + "\n"

_OTHER_RESOURCE_SHOW = "\n".join([
    "# google_compute_instance.bastion:",
    'resource "google_compute_instance" "bastion" {',
    "    metadata  = {",
    '        "enable-oslogin" = "TRUE"',
    "    }",
    "}",
]) + "\n"


# The helm provider's "inconsistent result after apply" diagnostic, in the
# shape Terraform prints it: inside the box frame, with the release's values as
# one cty.StringVal of escaped JSON hard-wrapped across many lines, so a secret
# can sit alone on a continuation line, and a blank box line before the "but
# now" half. Every value is fake.
_INCONSISTENT_RESULT = "\n".join([
    "helm_release.kube_agents[0]: Modifying... [id=kube-agents]",
    "\u2577",
    "\u2502 Error: Provider produced inconsistent result after apply",
    "\u2502 ",
    "\u2502 When applying changes to helm_release.kube_agents[0], provider",
    '\u2502 "provider[\\"registry.terraform.io/hashicorp/helm\\"]" produced an unexpected',
    "\u2502 new value: .metadata.values: was",
    '\u2502 cty.StringVal("{\\"credentials\\":{\\"data\\":{\\"api_key\\":\\"',
    f"\u2502 {_FAKE_KEY}\\\",\\\"ssh\\\":\\\"",
    f"\u2502 {_FAKE_PEM}",
    '\u2502 \\"}}}"),',
    "\u2502 ",
    f'\u2502 but now cty.StringVal("{{\\"credentials\\":{{\\"data\\":{{\\"api_key\\":\\"{_FAKE_KEY}\\"}}}}}}").',
    "\u2502 ",
    "\u2502 This is a bug in the provider, which should be reported in the provider's own",
    "\u2502 issue tracker.",
    "\u2575",
    "\u2577",
    "\u2502 Error: Provider produced inconsistent result after apply",
    "\u2502 ",
    "\u2502 When applying changes to helm_release.kube_agents[0], provider",
    '\u2502 "provider[\\"registry.terraform.io/hashicorp/helm\\"]" produced an unexpected',
    "\u2502 new value: .metadata.revision: was cty.NumberIntVal(7), but now cty.NumberIntVal(8).",
    "\u2575",
    "upgrade.sh: the full apply failed",
]) + "\n"


def _plain(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _source(call):
    return f'KUBE_AGENTS_SOURCE_ONLY=true source "{_LIFECYCLE_SH}"\n{call}\n'


def _ignored_signals(pid):
    """The signals pid ignores, or None where /proc does not say (macOS)."""
    try:
        status = pathlib.Path(_PROC_STATUS.format(pid=pid)).read_text()
    except OSError:
        return None
    for line in status.splitlines():
        if line.startswith(_PROC_SIGIGN_KEY):
            mask = int(line.split()[1], _HEX)
            return {sig for sig in signal.valid_signals() if mask >> (sig - 1) & 1}
    return None


def _read_until(fd, needle, timeout):
    """Bytes read from fd until needle shows up or timeout passes."""
    buf = b""
    deadline = time.monotonic() + timeout
    while needle not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            break
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            # A terminal whose other side has closed reads as EIO on Linux.
            break
        if not chunk:
            break
        buf += chunk
    return buf


class RedactHelmReleaseMetadataTest(unittest.TestCase):
    """helm_release's metadata repeats every chart value, which may include secrets.

    The helm provider does not mark it sensitive, so a plan that touches the
    release -- and every destroy -- prints the old values in full. The filter
    keeps that block out of terraform's output, and so out of any log of it.
    """

    def _filter(self, text):
        proc = subprocess.run(
            ["bash", "-c", _source("redact_helm_release_metadata")],
            input=text,
            capture_output=True,
            text=True,
            env=get_isolated_test_env(),
            cwd=str(_LIFECYCLE_SH.parent),
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def _assert_hidden(self, out, marker):
        plain = _plain(out)
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)
        self.assertNotIn("NOTE: uninstalling", plain)
        self.assertEqual(plain.count("hidden by lifecycle.sh"), 1, plain)
        self.assertIn(f"    {marker:>3} metadata = (hidden by lifecycle.sh", plain)

    def test_an_update_hides_the_old_values_and_keeps_the_rest_of_the_diff(self):
        out = self._filter(_UPDATE_PLAN)
        self._assert_hidden(out, "~")
        plain = _plain(out)
        # Everything past metadata's own closing brace is still there, so the
        # skip ended at that brace and not at one of the nested ones.
        self.assertIn('id                         = "kube-agents"', plain)
        self.assertIn("values                     = (sensitive value)", plain)
        self.assertIn("# (26 unchanged attributes hidden)", plain)
        self.assertIn("Plan: 0 to add, 1 to change, 0 to destroy.", plain)
        self.assertNotIn("} -> (known after apply)", plain)

    def test_a_destroy_hides_the_values_it_is_about_to_delete(self):
        out = self._filter(_DESTROY_PLAN)
        self._assert_hidden(out, "-")
        plain = _plain(out)
        self.assertIn('name                       = "kube-agents" -> null', plain)
        self.assertIn("Plan: 0 to add, 0 to change, 1 to destroy.", plain)

    def test_a_replacement_hides_them_too(self):
        out = self._filter(_REPLACE_PLAN)
        self._assert_hidden(out, "~")
        self.assertIn("# forces replacement", _plain(out))

    def test_a_replace_symbol_on_the_attribute_itself_is_hidden(self):
        # Not what terraform prints today; a renderer change must not reopen it.
        for marker in ("-/+", "+/-"):
            with self.subTest(marker=marker):
                header = '  ~ resource "helm_release" "kube_agents" {'
                block = "\n".join([header, *_helm_metadata_block(marker, _YELLOW, ""), "    }"])
                self._assert_hidden(self._filter(block + "\n"), marker)

    def test_the_list_form_of_older_providers_is_hidden(self):
        # helm provider v2 rendered metadata as a list of one object.
        lines = [
            '  - resource "helm_release" "kube_agents" {',
            "      - metadata = [",
            "          - {",
            f'              - values = "{_FAKE_KEY}"',
            "            },",
            "        ] -> null",
            '      - name = "kube-agents" -> null',
            "    }",
        ]
        plain = _plain(self._filter("\n".join(lines) + "\n"))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertIn("- metadata = (hidden by lifecycle.sh", plain)
        self.assertIn('- name = "kube-agents" -> null', plain)

    def test_crlf_line_endings_are_hidden_as_well(self):
        out = self._filter(_UPDATE_PLAN.replace("\n", "\r\n"))
        self._assert_hidden(out, "~")
        self.assertIn("Plan: 0 to add, 1 to change, 0 to destroy.", _plain(out))

    def test_lines_outside_the_block_pass_through_byte_for_byte(self):
        # Colour included: the filter matches on a stripped copy and prints the
        # original, so CI keeps its highlighting.
        out = self._filter(_UPDATE_PLAN)
        kept = [line for line in _UPDATE_PLAN.splitlines()
                if line.startswith(f"{_BOLD}  # helm_release") or "(sensitive value)" in line]
        self.assertEqual(len(kept), 2)
        for line in kept:
            self.assertIn(line, out.splitlines())

    def test_another_resource_s_metadata_is_left_alone(self):
        for text in (_OTHER_RESOURCE_PLAN, _OTHER_RESOURCE_SHOW):
            with self.subTest(text=text.splitlines()[0]):
                self.assertEqual(self._filter(text), text)

    def test_terraform_show_prints_the_block_without_a_symbol_and_it_is_hidden(self):
        # `terraform show` and `terraform state show` render state, where no
        # attribute carries an action; the block has to be found without one.
        plain = _plain(self._filter(_SHOW_OUTPUT))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)
        self.assertNotIn("NOTE: uninstalling", plain)
        self.assertEqual(plain.count("hidden by lifecycle.sh"), 1, plain)
        self.assertIn("\n    metadata = (hidden by lifecycle.sh", plain)
        # The skip ended at metadata's own brace: what follows it is intact.
        self.assertIn('    name      = "kube-agents"\n', plain)
        self.assertIn("    values    = (sensitive value)\n}\n", plain)

    def test_an_import_plan_prints_it_without_a_symbol_too(self):
        plain = _plain(self._filter(_IMPORT_PLAN))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)
        self.assertEqual(plain.count("hidden by lifecycle.sh"), 1, plain)
        self.assertIn("\n        metadata = (hidden by lifecycle.sh", plain)
        self.assertIn('        name      = "kube-agents"\n', plain)
        self.assertIn("Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.", plain)

    def test_the_helm_state_ends_at_the_next_resource(self):
        # Only the helm block is hidden; the instance after it keeps its diff.
        out = _plain(self._filter(_UPDATE_PLAN + _OTHER_RESOURCE_PLAN))
        self.assertEqual(out.count("hidden by lifecycle.sh"), 1, out)
        self.assertIn('"enable-oslogin" = "FALSE" -> "TRUE"', out)

    def test_the_helm_state_ends_at_a_data_source_too(self):
        data = "\n".join([
            ' <= data "google_compute_instance" "bastion" {',
            "      + metadata = {",
            '          + "enable-oslogin" = "TRUE"',
            "        }",
            "    }",
        ]) + "\n"
        out = _plain(self._filter(_UPDATE_PLAN + data))
        self.assertEqual(out.count("hidden by lifecycle.sh"), 1, out)
        self.assertIn('+ "enable-oslogin" = "TRUE"', out)

    def test_an_inconsistent_result_diagnostic_hides_the_release_values(self):
        # The values run over many wrapped lines, and a blank box line sits
        # between the "was" and "but now" halves, so the hide runs from the
        # .metadata line to the diagnostic's closing corner.
        plain = _plain(self._filter(_INCONSISTENT_RESULT))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)
        self.assertNotIn("cty.StringVal", plain)
        self.assertNotIn("api_key", plain)
        lines = plain.splitlines()
        # What the operator needs to act on stays: the error, the resource, the
        # frame, and everything after it.
        self.assertEqual(lines.count("\u2502 Error: Provider produced inconsistent result after apply"), 2, plain)
        self.assertIn("\u2502 When applying changes to helm_release.kube_agents[0], provider", lines)
        self.assertEqual(lines.count("\u2575"), 2, plain)
        self.assertEqual(lines[-1], "upgrade.sh: the full apply failed")
        self.assertEqual(plain.count("hidden by lifecycle.sh"), 2, plain)

    def test_a_diagnostic_carrying_a_values_string_is_hidden_whatever_its_resource(self):
        # Fails closed: a quoted JSON object in a diagnostic is treated as
        # values even when the resource line naming helm_release is missing.
        no_address = _INCONSISTENT_RESULT.replace("helm_release.kube_agents[0], provider", "the resource, provider")
        plain = _plain(self._filter(no_address))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)

    def test_another_resource_s_diagnostic_is_left_alone(self):
        # A diagnostic for anything but a helm_release, with no values string
        # in it, is not this filter's to touch.
        other = "\n".join([
            "\u2577",
            "\u2502 Error: Provider produced inconsistent result after apply",
            "\u2502 ",
            "\u2502 When applying changes to kubernetes_namespace.agents, provider",
            "\u2502 new value: .metadata[0].labels: was null, but now cty.MapValEmpty(cty.String).",
            "\u2575",
        ]) + "\n"
        self.assertEqual(self._filter(other), other)

    def test_a_coloured_diagnostic_is_hidden_too(self):
        coloured = _INCONSISTENT_RESULT.replace("\u2502 ", "\x1b[31m\u2502\x1b[0m ")
        plain = _plain(self._filter(coloured))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)

    def test_a_values_diagnostic_that_never_closes_hides_the_rest_and_says_so(self):
        # Without its closing corner (output cut short, or printed unframed),
        # there is no way to tell where the values stop.
        cut = _INCONSISTENT_RESULT.split("\u2575")[0]
        plain = _plain(self._filter(cut + "\u2502 more\nPlan: 0 to add\n"))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn(_FAKE_PEM, plain)
        self.assertNotIn("Plan: 0 to add", plain)
        self.assertIn("never closed", plain.splitlines()[-1])

    def test_a_helm_diagnostic_s_non_json_value_is_hidden(self):
        # Any cty value inside a helm_release diagnostic, not only a JSON one:
        # values can be a YAML string, and other attributes repeat them too.
        diag = "\n".join([
            "\u2577",
            "\u2502 Error: Provider produced inconsistent result after apply",
            "\u2502 ",
            "\u2502 When applying changes to helm_release.kube_agents[0], provider",
            '\u2502 new value: .values[0]: was cty.StringVal("auth:\\n  token:',
            f'\u2502 {_FAKE_KEY}\\n"), but now cty.StringVal("").',
            "\u2575",
            "after",
        ]) + "\n"
        plain = _plain(self._filter(diag))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertIn("after", plain.splitlines())

    def test_a_plan_line_naming_metadata_after_a_helm_header_is_kept(self):
        # Outside a diagnostic, a plan's own lines pass: a helm_release header
        # followed by an unrelated line naming .metadata hides nothing.
        plan = "\n".join([
            "  # helm_release.kube_agents[0] will be updated in-place",
            "Changes to Outputs:",
            '  ~ ns = "kubernetes_namespace.agents.metadata[0].name"',
            "Plan: 0 to add, 1 to change, 0 to destroy.",
        ]) + "\n"
        self.assertEqual(self._filter(plan), plan)

    def test_a_wrapped_line_starting_with_a_corner_does_not_end_the_hide(self):
        # Only a bare closing corner ends a diagnostic: a value wrapped so that
        # a line opens with the corner character is still inside it.
        wrapped = _INCONSISTENT_RESULT.replace(
            f"\u2502 {_FAKE_PEM}", f"\u2575{_FAKE_PEM}\nsecond line {_FAKE_PEM}", 1)
        plain = _plain(self._filter(wrapped))
        self.assertNotIn(_FAKE_PEM, plain)

    def test_an_unframed_helm_diagnostic_hides_the_rest_and_says_so(self):
        # Printed without the box (-no-color does), a diagnostic has no closing
        # corner, so from the values on everything is hidden.
        unframed = "\n".join([
            "Error: Provider produced inconsistent result after apply",
            "",
            "When applying changes to helm_release.kube_agents[0], provider",
            "new value: .metadata.values: was",
            f'cty.StringVal("{{\\"api_key\\":\\"{_FAKE_KEY}\\"}}")',
            "upgrade.sh: the full apply failed",
        ]) + "\n"
        plain = _plain(self._filter(unframed))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertIn("Error: Provider produced inconsistent result after apply", plain)
        self.assertIn("never closed", plain.splitlines()[-1])

    def test_a_second_diagnostic_does_not_end_an_unclosed_one(self):
        # A new corner line while hiding is not the closing corner: the values
        # of the first could run on into it.
        cut = _INCONSISTENT_RESULT.split("\u2575")[0]
        tail = "\u2577\n\u2502 Error: something else\n" + f"\u2502 {_FAKE_KEY}\n" + "\u2575\n"
        plain = _plain(self._filter(cut + tail))
        self.assertNotIn(_FAKE_KEY, plain)

    def test_a_hidden_helm_diagnostic_does_not_carry_into_the_lines_after_it(self):
        # Once a hidden diagnostic closes, its helm_release flag goes with it:
        # a later plan line naming .metadata or holding a cty value is not a
        # diagnostic and hides nothing.
        after = "\n".join([
            "Changes to Outputs:",
            '  ~ ns = "kubernetes_namespace.agents.metadata[0].name"',
            '  ~ note = "cty.StringVal(x)"',
            "Plan: 0 to add, 1 to change, 0 to destroy.",
        ]) + "\n"
        plain = _plain(self._filter(_INCONSISTENT_RESULT + after))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertTrue(plain.endswith(after), plain)
        self.assertNotIn("never closed", plain)

    def test_a_block_that_never_closes_hides_the_rest_and_says_so(self):
        # Fails closed: a missing closer must not let the values through.
        closer = "        } -> (known after apply)"
        self.assertIn(closer, _UPDATE_PLAN.splitlines())
        unclosed = _UPDATE_PLAN.replace(closer + "\n", "")
        plain = _plain(self._filter(unclosed))
        self.assertNotIn(_FAKE_KEY, plain)
        self.assertNotIn("Plan: 0 to add", plain)
        self.assertIn("metadata block never closed", plain.splitlines()[-1])

    def test_the_filter_outlives_ctrl_c_so_terraform_can_shut_down(self):
        # Ctrl-C reaches the whole process group. Were the filter to die of it,
        # terraform's graceful-shutdown output would hit a closed pipe and
        # SIGPIPE would kill it before it saved state and released the lock.
        # SIGINT at its default in the child: inherited ignored from the
        # runner, it would pass even with the function's own ignore gone.
        proc = subprocess.Popen(
            ["bash", "-c", _source("redact_helm_release_metadata")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=get_isolated_test_env(),
            cwd=str(_LIFECYCLE_SH.parent),
            start_new_session=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
        try:
            proc.stdin.write(b"applying\n")
            proc.stdin.flush()
            self.assertIn(b"applying", _read_until(proc.stdout.fileno(), b"applying", 10))
            # The shell that runs the function must ignore the signals itself,
            # not only awk: a bash that has forked awk but not yet reached its
            # wait dies of SIGINT, and whether it has got there by now is timing.
            # awk has echoed a line, so the function is past the point where it
            # sets the ignore.
            ignored = _ignored_signals(proc.pid)
            if ignored is not None:
                self.assertLessEqual({signal.SIGINT, signal.SIGTERM}, ignored)
            os.killpg(proc.pid, signal.SIGINT)
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "the filter died of SIGINT")
            proc.stdin.write(b"Interrupt received. Gracefully shutting down...\n")
            proc.stdin.close()
            rest = proc.stdout.read()
            self.assertEqual(proc.wait(timeout=10), 0, proc.stderr.read())
            self.assertIn(b"Gracefully shutting down", rest)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()

    def test_each_line_streams_before_the_next_arrives_on_every_awk_present(self):
        # A helm wait runs ten minutes; a filter that buffers makes CI look
        # hung. mawk buffers its input despite fflush() and needs -W interactive.
        variants = {
            "gawk": ["gawk"],
            "mawk": ["mawk"],
            "original-awk": ["original-awk"],
            "busybox": ["busybox", "awk"],
            # The awk the system ships: on macOS the one true awk, and the
            # only awk a stock Mac has.
            "system": ["/usr/bin/awk"],
        }
        tested = 0
        for name, cmd in variants.items():
            if not shutil.which(cmd[0]):
                continue
            tested += 1
            with self.subTest(awk=name), tempfile.TemporaryDirectory() as tmp:
                awk = pathlib.Path(tmp) / "awk"
                awk.write_text(f'#!/bin/sh\nexec {" ".join(cmd)} "$@"\n')
                awk.chmod(0o755)
                proc = subprocess.Popen(
                    ["bash", "-c", _source("redact_helm_release_metadata")],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=get_isolated_test_env(bin_dir=tmp),
                    cwd=str(_LIFECYCLE_SH.parent),
                )
                try:
                    proc.stdin.write(b"Still creating... [10m0s elapsed]\n")
                    proc.stdin.flush()
                    # The pipe stays open: the line has to come out on its own.
                    got = _read_until(proc.stdout.fileno(), b"elapsed]", 5)
                    self.assertIn(b"elapsed]", got, f"{name} held the line back")
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=10)
                    proc.stdout.close()
                    proc.stderr.close()
        self.assertGreater(tested, 0, "no awk found to test")


class RedactedErrorPathsTest(unittest.TestCase):
    """The two other places terraform's diagnostics reach the operator.

    disable_deletion_protection discards apply's stdout but not its stderr, and
    import_resource echoes a failed import's output as a warning. Each goes
    through the filter, so a helm_release diagnostic's values stay hidden.
    """

    def _run(self, call, errors=_INCONSISTENT_RESULT):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir = create_minimal_tools_bin(root)
            errors_text = errors
            errors = root / "errors.txt"
            errors.write_text(errors_text)
            bash = shutil.which("bash")
            (bin_dir / "terraform").write_text(
                f"#!{bash}\n"
                'case "$1 ${2:-}" in\n'
                '  "state list") echo "module.gke_cluster.google_container_cluster.autopilot[0]"; exit 0 ;;\n'
                '  "state show"*) echo "  deletion_protection = true"; exit 0 ;;\n'
                "esac\n"
                'case "$1" in\n'
                f'  apply|import) echo "Acquiring state lock."; cat "{errors}" >&2; exit 1 ;;\n'
                "esac\n"
                "exit 0\n"
            )
            (bin_dir / "terraform").chmod(0o755)
            env = get_isolated_test_env()
            env["PATH"] = str(bin_dir)
            proc = subprocess.run(
                [bash, "-c", _source(call)],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(_LIFECYCLE_SH.parent),
                timeout=60,
            )
            return _plain(proc.stdout + proc.stderr)

    def _assert_hidden(self, out):
        self.assertNotIn(_FAKE_KEY, out)
        self.assertNotIn(_FAKE_PEM, out)
        self.assertIn("Provider produced inconsistent result after apply", out)
        self.assertIn("hidden by lifecycle.sh", out)

    def test_clearing_deletion_protection_filters_apply_s_errors(self):
        self._assert_hidden(self._run("disable_deletion_protection || true"))

    def test_a_failed_import_with_no_error_line_is_filtered_too(self):
        # The fallback, when the output has no "Error" line to start from,
        # prints the whole output: it goes through the filter as well.
        no_error = _INCONSISTENT_RESULT.replace("Error: ", "Failure: ")
        out = self._run("import_resource 'helm_release.kube_agents[0]' kubeagents-system/kube-agents || true",
                        errors=no_error)
        self.assertNotIn(_FAKE_KEY, out)
        self.assertNotIn(_FAKE_PEM, out)

    def test_a_failed_import_s_warning_is_filtered(self):
        self._assert_hidden(self._run("import_resource 'helm_release.kube_agents[0]' kubeagents-system/kube-agents || true"))


class LifecycleSubcommandFilterTest(unittest.TestCase):
    """Each subcommand, run as a command, gets the filter it claims to.

    The filter tests above prove the function; these prove the wiring -- that
    plan, apply and destroy actually pipe through it and keep terraform's
    exit code. Each run uses a copy of the script in a scratch tree, a PATH of
    basic tools plus stubs, and an environment with nothing from the host.
    Nothing in the checkout is read or written beyond that copy.
    """

    def _sandbox(self, root, output, tf_rc, errors=""):
        """A scratch tree with lifecycle.sh, and a PATH of basic tools and stubs.

        terraform prints `output` for plan/apply/destroy, then `errors` on
        stderr, where terraform writes its diagnostics, and exits `tf_rc`; an
        apply without -auto-approve first asks, as terraform does, and applies
        only on "yes".
        Returns the composition directory, the environment, and the file
        every stub call is logged to.
        """
        comp = _scratch_composition(root)
        bin_dir = create_minimal_tools_bin(root)
        fixture = root / "terraform-output.txt"
        fixture.write_text(output)
        errors_fixture = root / "terraform-errors.txt"
        errors_fixture.write_text(errors)
        calls = root / "calls"
        bash = shutil.which("bash")
        # An empty state, and a console that answers null: every guard and
        # adoption step stands down, and the run reaches terraform itself.
        (bin_dir / "terraform").write_text(
            f"#!{bash}\n"
            f'echo "terraform $*" >> "{calls}"\n'
            'case "$1" in\n'
            "  state) exit 0 ;;\n"
            "  console) read -r _; echo null; exit 0 ;;\n"
            f'  plan|destroy) cat "{fixture}"; cat "{errors_fixture}" >&2; exit {tf_rc} ;;\n'
            f'  apply) cat "{fixture}"\n'
            f'    case " $* ${{TF_CLI_ARGS_apply:-}} " in *" -auto-approve "*) cat "{errors_fixture}" >&2; exit {tf_rc} ;; esac\n'
            "    printf '  Enter a value: '; read -r answer\n"
            f'    cat "{errors_fixture}" >&2\n'
            f'    [ "$answer" = yes ] && exit {tf_rc}; exit 1 ;;\n'
            "esac\n"
            "exit 0\n"
        )
        # gcloud and kubectl answer "not found": the cluster is unreachable,
        # there is no backup plan, no key ring to adopt.
        for tool in ("gcloud", "kubectl"):
            (bin_dir / tool).write_text(f'#!{bash}\necho "{tool} $*" >> "{calls}"\nexit 1\n')
        for stub in ("terraform", "gcloud", "kubectl"):
            (bin_dir / stub).chmod(0o755)
        return comp, {"PATH": str(bin_dir), "HOME": str(root)}, calls

    def _run_lifecycle(self, args, output="", tf_rc=0, errors=""):
        """Run lifecycle.sh with terraform printing `output` for plan/apply/destroy.

        Returns the completed process and every stub call, one per line.
        """
        with tempfile.TemporaryDirectory() as tmp:
            comp, env, calls = self._sandbox(pathlib.Path(tmp), output, tf_rc, errors)
            proc = subprocess.run(
                [shutil.which("bash"), str(comp / "lifecycle.sh"), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(comp),
                timeout=60,
            )
            return proc, calls.read_text() if calls.exists() else ""

    def _terraform_call(self, calls, subcommand):
        calls_of = [line.split() for line in calls.splitlines()]
        matches = [call for call in calls_of if call[:2] == ["terraform", subcommand]]
        self.assertEqual(len(matches), 1, calls)
        return matches[0]

    def _assert_hidden(self, out, marker):
        RedactHelmReleaseMetadataTest._assert_hidden(self, out, marker)

    def test_plan_keeps_the_detailed_exit_code_through_the_filter(self):
        # upgrade.sh reads exit 2 as "changes pending". A pipe without pipefail
        # would report the filter's 0 instead, and the plan would read as clean.
        proc, calls = self._run_lifecycle(["plan", "-detailed-exitcode"], _UPDATE_PLAN, tf_rc=2)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("-detailed-exitcode", self._terraform_call(calls, "plan"))
        self._assert_hidden(proc.stdout, "~")

    def test_apply_is_filtered(self):
        proc, calls = self._run_lifecycle(["apply", "-auto-approve"], _UPDATE_PLAN)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._assert_hidden(proc.stdout, "~")
        self.assertIn("-auto-approve", self._terraform_call(calls, "apply"))

    def test_plan_apply_and_destroy_remove_a_stale_import_override_first(self):
        """A lifecycle.sh killed mid-import leaves both override files behind.

        Merged into a plan or apply, the scope one resolves every declared
        selector to no members and plans the removal of their bindings, so the
        script removes the pair before any subcommand reads the configuration.
        """
        for args in (["plan"], ["apply", "-auto-approve"], ["destroy", "-auto-approve"]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                comp, env, calls = self._sandbox(pathlib.Path(tmp), _UPDATE_PLAN, 0)
                stale = [
                    comp / _PROVIDER_OVERRIDE,
                    comp / _scope_resolver_source() / _SCOPE_OVERRIDE,
                ]
                for path in stale:
                    path.write_text("# left behind by an interrupted import\n")
                proc = subprocess.run(
                    [shutil.which("bash"), str(comp / "lifecycle.sh"), *args],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=str(comp),
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"terraform {args[0]}", calls.read_text())
                for path in stale:
                    self.assertFalse(path.exists(), f"{path.name} survived {args[0]}")

    def _run_with_a_terminal(self, args, stdin_is_terminal=True, answer=None, extra_env=None, errors="", then_rest=False):
        """Run lifecycle.sh with stdout and stderr on a terminal.

        With `answer`, returns what printed before it was typed, or with
        `then_rest` everything printed; without one, everything printed. Also
        returns the exit code.
        """
        with tempfile.TemporaryDirectory() as tmp:
            comp, env, _ = self._sandbox(pathlib.Path(tmp), _UPDATE_PLAN, 0, errors)
            env.update(extra_env or {})
            master, slave = pty.openpty()
            proc = None
            try:
                proc = subprocess.Popen(
                    [shutil.which("bash"), str(comp / "lifecycle.sh"), *args],
                    stdin=slave if stdin_is_terminal else subprocess.DEVNULL,
                    stdout=slave,
                    stderr=slave,
                    env=env,
                    cwd=str(comp),
                )
                os.close(slave)
                slave = None
                if answer is None:
                    out = _read_until(master, b"\0", 30)
                else:
                    out = _read_until(master, b"Enter a value: ", 10)
                    os.write(master, answer.encode() + b"\n")
                    if then_rest:
                        out += _read_until(master, b"\0", 30)
                rc = proc.wait(timeout=30)
            finally:
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for fd in (master, slave):
                    if fd is not None:
                        os.close(fd)
        return out.decode(errors="replace"), rc

    def test_an_apply_that_will_ask_at_a_terminal_is_left_as_is_so_its_prompt_shows(self):
        # Terraform's closing "Enter a value: " has no newline: through the
        # line-based filter it would wait unseen until the answer was typed.
        before, rc = self._run_with_a_terminal(["apply"], answer="yes")
        self.assertIn("Enter a value: ", before)
        self.assertEqual(rc, 0, before)

    def test_an_approved_apply_at_a_terminal_is_still_filtered(self):
        # upgrade.sh passes -auto-approve: nothing will be asked, and the whole
        # diff prints, so there is nothing to leave unfiltered for.
        for args, extra_env in (
            (["apply", "-auto-approve"], {}),
            (["apply"], {"TF_CLI_ARGS_apply": "-auto-approve"}),
        ):
            with self.subTest(args=args, extra_env=extra_env):
                out, rc = self._run_with_a_terminal(args, extra_env=extra_env)
                self.assertEqual(rc, 0, out)
                self._assert_hidden(out, "~")

    def test_an_apply_with_no_terminal_to_answer_from_is_filtered(self):
        # stdout on a terminal but stdin not (a pty in CI): no one can answer,
        # so terraform's question ends the run, and the diff before it is a log.
        out, rc = self._run_with_a_terminal(["apply"], stdin_is_terminal=False)
        self.assertEqual(rc, 1, out)
        self._assert_hidden(out, "~")

    def test_an_apply_piped_from_a_terminal_is_still_filtered(self):
        # `./lifecycle.sh apply | tee apply.log`: a terminal on stdin says
        # nothing about stdout, which here is a log.
        with tempfile.TemporaryDirectory() as tmp:
            comp, env, _ = self._sandbox(pathlib.Path(tmp), _UPDATE_PLAN, 0)
            master, slave = pty.openpty()
            try:
                # Typed ahead: the terminal holds the answer until it is read.
                os.write(master, b"yes\n")
                proc = subprocess.run(
                    [shutil.which("bash"), str(comp / "lifecycle.sh"), "apply"],
                    stdin=slave,
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=str(comp),
                    timeout=60,
                )
            finally:
                os.close(master)
                os.close(slave)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._assert_hidden(proc.stdout, "~")

    def test_a_failed_apply_fails_the_script(self):
        proc, _ = self._run_lifecycle(["apply", "-auto-approve"], _UPDATE_PLAN, tf_rc=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn(_FAKE_KEY, proc.stdout)

    def test_destroy_is_filtered(self):
        proc, calls = self._run_lifecycle(["destroy", "-auto-approve"], _DESTROY_PLAN)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._assert_hidden(proc.stdout, "-")
        call = self._terraform_call(calls, "destroy")
        self.assertIn("-var=deletion_protection=false", call)
        self.assertIn("-auto-approve", call)
        self.assertIn("done. The KMS key rings remain", proc.stdout)

    def test_a_failed_destroy_stops_before_reporting_done(self):
        proc, _ = self._run_lifecycle(["destroy", "-auto-approve"], _DESTROY_PLAN, tf_rc=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn(_FAKE_KEY, proc.stdout)
        self.assertNotIn("done. The KMS key rings remain", proc.stdout)

    def test_terraform_s_diagnostics_on_stderr_are_filtered_too(self):
        # Terraform writes its diagnostics, the inconsistent-result one among
        # them, to stderr. Each subcommand routes stderr through the filter as
        # well, on the exit code terraform returned.
        for args in (["plan"], ["apply", "-auto-approve"], ["destroy", "-auto-approve"]):
            with self.subTest(args=args):
                proc, _ = self._run_lifecycle(args, "", tf_rc=1, errors=_INCONSISTENT_RESULT)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                both = _plain(proc.stdout + proc.stderr)
                self.assertNotIn(_FAKE_KEY, both)
                self.assertNotIn(_FAKE_PEM, both)
                self.assertIn("Provider produced inconsistent result after apply", both)

    def test_an_apply_that_asks_at_a_terminal_still_filters_its_errors(self):
        # The asking apply keeps stdout on the terminal for its prompt; its
        # diagnostics, on stderr, still go through the filter.
        # The diff before the prompt stays unfiltered on purpose (see the test
        # above), so the diagnostic carries a key of its own to look for.
        own_key = "fake-diagnostic-key-9876543210"
        errors = _INCONSISTENT_RESULT.replace(_FAKE_KEY, own_key).replace(_FAKE_PEM, own_key)
        out, rc = self._run_with_a_terminal(["apply"], answer="yes", errors=errors, then_rest=True)
        self.assertEqual(rc, 0, out)
        plain = _plain(out)
        self.assertIn("Enter a value: ", plain)
        self.assertIn("Provider produced inconsistent result after apply", plain)
        self.assertNotIn(own_key, plain)

    def test_usage_prints_the_whole_header_and_no_code(self):
        # The usage arm prints a fixed line range of this file; the header grew
        # with the redaction paragraph, so the range has to follow it.
        proc, _ = self._run_lifecycle([])
        self.assertEqual(proc.returncode, 1)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertTrue(lines[0].startswith("Makes `apply` and `destroy` repeatable"), lines[:1])
        self.assertIn("`plan`, `apply` and `destroy` hide helm_release's `metadata` block", proc.stdout)
        self.assertEqual(lines[-1], "times STATE_BACKEND_WAIT_SECONDS (15) apart.")
        self.assertNotIn("set -euo pipefail", proc.stdout)


class TeamsBackendSubcommandTest(unittest.TestCase):
    """`lifecycle.sh teams-backend`: the value the resolved extra_helm_values
    gives the chart's platformAgent.integration.teams.backend, alone on stdout,
    for upgrade.sh to read before a full upgrade applies the new CRDs. It only
    reads: an init without a backend and `terraform console`, with no
    argument. It makes no state bucket and asks for none. Each run uses a copy
    of the script in a scratch tree and a PATH of basic tools plus stubs.
    """

    _EXPRESSION = 'try(var.extra_helm_values.platformAgent.integration.teams.backend, "")'
    _INIT = "terraform [init] [-backend=false] [-input=false]"

    def _run(self, console, extra_env=None, init_fails=False):
        """Run the subcommand with a terraform whose `console` runs the bash
        lines in `console`. Returns the process and every stub call, one per
        line, each argument in brackets."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            comp = _scratch_composition(root)
            bin_dir = create_minimal_tools_bin(root)
            calls = root / "calls"
            bash = shutil.which("bash")
            (bin_dir / "terraform").write_text(
                f"#!{bash}\n"
                f'{{ printf "terraform"; printf " [%s]" "$@"; printf "\\n"; }} >> "{calls}"\n'
                + ('[ "$1" != init ] || { echo "Error: Failed to query available provider packages" >&2; exit 1; }\n'
                   if init_fails else "")
                + '[ "$1" = console ] || exit 0\n'
                "read -r expr\n"
                f'echo "expression $expr" >> "{calls}"\n'
                f"{console}\n"
            )
            (bin_dir / "gcloud").write_text(f'#!{bash}\necho "gcloud $*" >> "{calls}"\nexit 1\n')
            for stub in ("terraform", "gcloud"):
                (bin_dir / stub).chmod(0o755)
            proc = subprocess.run(
                [bash, str(comp / "lifecycle.sh"), "teams-backend"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env={"PATH": str(bin_dir), "HOME": str(root), **(extra_env or {})},
                cwd=str(comp),
                timeout=60,
            )
            return proc, (calls.read_text().splitlines() if calls.exists() else [])

    def test_the_value_is_alone_on_stdout_and_nothing_but_an_init_and_a_console_runs(self):
        for answer, printed in (('"gateway"', "gateway\n"), ('""', "\n"), ('"hermes"', "hermes\n")):
            with self.subTest(answer=answer):
                proc, calls = self._run(f"echo '{answer}'")
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, printed)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(calls, [self._INIT, "terraform [console]", f"expression {self._EXPRESSION}"])

    def test_the_console_call_gets_no_argument_and_reads_its_own_variable(self):
        # upgrade.sh hands the -var and -var-file words of TF_CLI_ARGS_apply
        # over in TF_CLI_ARGS_console, which `terraform console` reads on its
        # own. The stand-in answers with what it sees there.
        handed = "'-var-file=/srv/my vars/extra.tfvars'"
        proc, calls = self._run(
            'printf "%s\\n" "$TF_CLI_ARGS_console"', extra_env={"TF_CLI_ARGS_console": handed}
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, handed + "\n")
        self.assertEqual(calls, [self._INIT, "terraform [console]", f"expression {self._EXPRESSION}"])

    def test_a_terraform_that_reports_a_refused_value_and_still_evaluates_gives_the_value(self):
        # Terraform 1.16: the diagnostic on stderr, a warning on stdout, then
        # the value, and exit 0.
        proc, _ = self._run(
            "echo 'Error: Module output value precondition failed' >&2\n"
            "echo 'Warning: Due to the problems above, some expressions may produce unexpected results.'\n"
            "echo\n"
            "echo '\"hermes\"'"
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "hermes\n")

    def test_a_terraform_that_cannot_evaluate_fails_with_its_error_shown(self):
        proc, _ = self._run("echo 'Error: Error acquiring the state lock' >&2; exit 1")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Error: Error acquiring the state lock", proc.stderr)
        self.assertIn(f"could not evaluate {self._EXPRESSION}", proc.stderr)

    def test_an_init_that_fails_stops_before_the_console(self):
        proc, calls = self._run("echo '\"gateway\"'", init_fails=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Error: Failed to query available provider packages", proc.stderr)
        self.assertIn("terraform init -backend=false failed; run it by hand to see why", proc.stderr)
        self.assertEqual(calls, [self._INIT])

    def test_no_state_bucket_is_created(self):
        # With a state bucket named and none there, an apply makes it and a
        # plan stops. This subcommand reads the variable from the
        # configuration: it gives the value and asks gcloud nothing.
        proc, calls = self._run("echo '\"gateway\"'", extra_env={"KUBE_AGENTS_STATE_BUCKET": "auto"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "gateway\n")
        self.assertEqual([call for call in calls if call.startswith("gcloud ")], [])
        self.assertEqual(calls, [self._INIT, "terraform [console]", f"expression {self._EXPRESSION}"])


class ImportOverrideTest(unittest.TestCase):
    """What adopt_kms and adopt_pubsub write around each `terraform import`.

    `terraform import` evaluates the whole configuration with every resource
    not yet in state unknown, and two things in it refuse that walk: the helm
    provider built from the cluster's endpoint, and the scope resolver module's
    monitored-project lookup, whose for_each is keyed on a read the walk never
    makes. lifecycle.sh writes an override for each, the second into the
    module's own directory, for the duration of the import, and removes both
    afterwards whether the import succeeded or not. Every run here uses a
    scratch copy of the tree, so the module override is written beside a
    scratch module directory and never into the checkout's.
    """

    # What a failed import prints, shaped like Terraform's: the lines a
    # successful import prints too, then the error box.
    _IMPORT_PREAMBLE = [
        'module.m.google_kms_key_ring.k[0]: Importing from ID "projects/p/locations/l/keyRings/r"...',
        "module.m.google_kms_key_ring.k[0]: Import prepared!",
        "  Prepared google_kms_key_ring for import",
        "module.m.google_kms_key_ring.k[0]: Refreshing state... [id=projects/p/locations/l/keyRings/r]",
    ]
    _IMPORT_ERROR = "Error: Invalid for_each argument (stub)"
    _IMPORT_ERROR_DETAIL = "on ../../modules/kube-agents-scope-resolver/main.tf line 249 (stub)"
    _IMPORT_FAILURE = [*_IMPORT_PREAMBLE, "|", f"| {_IMPORT_ERROR}", "|", f"|   {_IMPORT_ERROR_DETAIL}", "|"]

    def _run(
        self,
        func_call,
        import_rc=0,
        create_cluster="true",
        enable_chat="false",
        chat_project_id='""',
        chat_manage_project="true",
        state_lines=(),
        import_output=None,
    ):
        """Run one adoption function against stubs that record each import.

        Returns the process, one line per `terraform import` with its
        arguments and whether each override file existed at that moment, the
        scope override's text as the last import saw it, and the two paths the
        files were at. A failing import prints `import_output` (the realistic
        transcript above by default) to stderr before exiting `import_rc`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            comp = _scratch_composition(root)
            bin_dir = create_minimal_tools_bin(root)
            bash = shutil.which("bash")
            imports = root / "imports"
            captured = root / "captured-scope-override.tf"
            failure = root / "import-failure.txt"
            failure.write_text("".join(f"{line}\n" for line in (import_output or self._IMPORT_FAILURE)))
            state_file = root / "state-list.txt"
            state_file.write_text("".join(f"{line}\n" for line in state_lines))
            provider_override = comp / _PROVIDER_OVERRIDE
            scope_override = (comp / _scope_resolver_source() / _SCOPE_OVERRIDE).resolve()
            # An empty state; a console that enables cluster KMS (two
            # adopt_kms imports: keyring and key) or Chat (an adopt_pubsub
            # import) and leaves every other flag at null; an import that
            # records what it saw and exits as told. Both drift and stockout
            # trios stay guarded rather than adopted.
            (bin_dir / "terraform").write_text(
                f"#!{bash}\n"
                'case "$1" in\n'
                f'  state) cat "{state_file}"; exit 0 ;;\n'
                "  console) read -r expr\n"
                '    case "${expr#var.}" in\n'
                "      project_id) echo '\"test-project\"' ;;\n"
                "      location) echo '\"us-central1\"' ;;\n"
                f"      create_cluster) echo '\"{create_cluster}\"' ;;\n"
                "      enable_database_encryption) echo '\"true\"' ;;\n"
                "      kms_keyring_name) echo '\"platform-agent-keyring\"' ;;\n"
                "      kms_key_name) echo '\"k8s-secret-encryption-key\"' ;;\n"
                f"      enable_google_chat) echo '{enable_chat}' ;;\n"
                f"      chat_project_id) echo '{chat_project_id}' ;;\n"
                f"      chat_manage_project) echo '{chat_manage_project}' ;;\n"
                "      chat_topic_name) echo '\"platform-agent-chat-events\"' ;;\n"
                "      chat_subscription_name) echo '\"platform-agent-chat-events-sub\"' ;;\n"
                "      *) echo null ;;\n"
                "    esac ;;\n"
                "  import)\n"
                f'    provider=no; [ -f "{provider_override}" ] && provider=yes\n'
                f'    scope=no; [ -f "{scope_override}" ] && scope=yes\n'
                f'    echo "import ${{*:2}} provider=$provider scope=$scope" >> "{imports}"\n'
                f'    [ -f "{scope_override}" ] && cp "{scope_override}" "{captured}"\n'
                f'    [ {import_rc} -eq 0 ] || cat "{failure}" >&2\n'
                f"    exit {import_rc} ;;\n"
                "esac\n"
                "exit 0\n"
            )
            # Every describe succeeds: each candidate exists and is adopted.
            (bin_dir / "gcloud").write_text(f"#!{bash}\nexit 0\n")
            for stub in ("terraform", "gcloud"):
                (bin_dir / stub).chmod(0o755)
            proc = subprocess.run(
                [bash, "-c", f'KUBE_AGENTS_SOURCE_ONLY=true source ./lifecycle.sh\n{func_call}\n'],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env={"PATH": str(bin_dir), "HOME": str(root)},
                cwd=str(comp),
                timeout=60,
            )
            seen = imports.read_text().splitlines() if imports.exists() else []
            text = captured.read_text() if captured.exists() else ""
            left = [path.name for path in (provider_override, scope_override) if path.exists()]
            return proc, seen, text, left

    def test_both_overrides_exist_for_every_import_and_neither_survives_it(self):
        for func_call, expected_imports, summary in (
            ("adopt_kms", 2, "resource adoption complete: 2 imported"),
            ("adopt_pubsub", 1, "Pub/Sub adoption complete: 1 imported"),
        ):
            with self.subTest(func_call=func_call):
                proc, seen, _, left = self._run(
                    func_call, create_cluster="true", enable_chat="true",
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(len(seen), expected_imports, seen)
                for line in seen:
                    self.assertIn("provider=yes scope=yes", line)
                    # Terraform colours its output even into a pipe; the
                    # error a failed import prints must not carry escapes.
                    self.assertIn(" -no-color ", line)
                    self.assertIn(" -input=false ", line)
                self.assertEqual(left, [])
                self.assertIn(summary, proc.stdout)
                self.assertEqual(proc.stderr, "")

    def test_a_failed_import_prints_terraforms_error_and_still_removes_both_overrides(self):
        """The warning alone cannot say why; before this, the error went to /dev/null
        and the first sign of trouble was the apply's 409. What is printed is
        the transcript from its first Error line on, indented under the
        warning: the import-prepared and refreshing lines above it are what a
        successful import prints too."""
        for func_call in ("adopt_kms", "adopt_pubsub"):
            with self.subTest(func_call=func_call):
                proc, seen, _, left = self._run(
                    func_call, import_rc=1, create_cluster="true", enable_chat="true",
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertGreater(len(seen), 0)
                for line in seen:
                    self.assertIn("provider=yes scope=yes", line)
                self.assertEqual(left, [])
                # The address, not a prefix of it: adopt_kms's cluster KMS
                # resources and adopt_pubsub's subscription share the failure
                # prefix "could not import ".
                self.assertIn("could not import ", proc.stderr)
                self.assertIn("the apply will fail with a 409", proc.stderr)
                self.assertIn("terraform import said:", proc.stderr)
                self.assertIn(f"     | {self._IMPORT_ERROR}\n", proc.stderr)
                self.assertIn(self._IMPORT_ERROR_DETAIL, proc.stderr)
                self.assertLess(proc.stderr.index("could not import"), proc.stderr.index(self._IMPORT_ERROR))
                for line in self._IMPORT_PREAMBLE:
                    self.assertNotIn(line.strip(), proc.stderr)
                self.assertNotIn("imported", proc.stdout.replace("0 imported", ""))

    def test_a_failed_import_with_no_error_line_is_printed_whole(self):
        """Trimming to the first Error line must not hide an output that has none."""
        odd = ["something the stub cannot explain", "and a second line of it"]
        proc, seen, _, left = self._run("adopt_kms", import_rc=1, import_output=odd)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertGreater(len(seen), 0)
        self.assertEqual(left, [])
        self.assertIn("terraform import said:", proc.stderr)
        for line in odd:
            self.assertIn(f"     {line}\n", proc.stderr)

    def test_the_scope_override_pins_blocks_the_module_defines(self):
        """An override of a block the module does not define fails every import
        with "Missing data resource to override", so a rename in the module
        has to reach here; this is where it fails first."""
        _, seen, text, _ = self._run("adopt_kms")
        self.assertGreater(len(seen), 0)
        module = (_FULL_INSTALL / _scope_resolver_source()).resolve()
        # The checkout's module, less any import override an interrupted
        # lifecycle.sh left in it: that file defines the very blocks this test
        # looks for, and would make a rename in the module pass here.
        module_text = "".join(
            path.read_text() for path in sorted(module.glob("*.tf")) if not path.name.endswith("_override.tf")
        )
        data_blocks = _OVERRIDE_DATA_RE.findall(text)
        outputs = _OVERRIDE_OUTPUT_RE.findall(text)
        self.assertEqual(len(data_blocks), 1, text)
        self.assertEqual(len(outputs), 1, text)
        for provider, name in data_blocks:
            self.assertIn(f'data "{provider}" "{name}"', module_text)
            self.assertRegex(text, rf'data "{provider}" "{name}" \{{\s*for_each\s*=\s*toset\(\[\]\)')
        for name in outputs:
            self.assertIn(f'output "{name}"', module_text)
            self.assertRegex(text, rf'output "{name}" \{{\s*value\s*=\s*merge\(')
        # The pin keys an empty member list under each declared selector's
        # name, so the IAM module's per-selector precondition holds during
        # the import: every variable it reads is one the module declares, and
        # every key prefix is one the module's own output builds.
        variables = _OVERRIDE_VAR_RE.findall(text)
        self.assertEqual(sorted(variables), ["metrics_scopes", "shared_vpc_hosts"], text)
        for name in variables:
            self.assertIn(f'variable "{name}"', module_text)
        prefixes = _OVERRIDE_KEY_RE.findall(text)
        self.assertEqual(sorted(prefixes), ["metricsScopes", "sharedVpcHosts"], text)
        for prefix in prefixes:
            self.assertIn(f'"{prefix}/${{', module_text)
        self.assertEqual(text.count("=> []"), len(prefixes), text)

    def test_the_readme_recipe_writes_the_scope_override_the_script_writes(self):
        """The README's BackupPlan import recipe carries its own copy of the
        override, because lifecycle.sh exposes no import subcommand to borrow.
        A rename that reaches the script's heredoc has to reach the recipe too,
        or the next operator who follows it gets "Missing data resource to
        override" from a document that was correct when written."""
        _, seen, text, _ = self._run("adopt_kms")
        self.assertGreater(len(seen), 0)
        readme = (_FULL_INSTALL / "README.md").read_text()
        recipes = _README_SCOPE_OVERRIDE_RE.findall(readme)
        self.assertEqual(len(recipes), 1, "the README writes the scope override once, in the BackupPlan recipe")
        path, body = recipes[0]
        self.assertEqual(
            pathlib.PurePosixPath(path),
            pathlib.PurePosixPath(_scope_resolver_source()) / _SCOPE_OVERRIDE,
        )
        # Line for line, less the script's comment header: the recipe omits it.
        self.assertEqual(_override_body(body), _override_body(text))

    def test_adopt_pubsub_uses_indexed_addresses_chat_project_id_and_manage_gate(self):
        proc, seen, _, _ = self._run(
            "adopt_pubsub",
            enable_chat="true",
            chat_project_id='"workspace-chat-proj"',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(seen), 1, seen)
        self.assertIn(
            "module.chat_pubsub[0].google_pubsub_topic.chat_events[0] projects/workspace-chat-proj/topics/platform-agent-chat-events",
            seen[0],
        )

        for state_lines in (
            (
                "module.chat_pubsub[0].google_pubsub_topic.chat_events[0]",
                "module.chat_pubsub[0].google_pubsub_subscription.chat_events[0]",
            ),
            (
                "module.chat_pubsub[0].google_pubsub_topic.chat_events",
                "module.chat_pubsub[0].google_pubsub_subscription.chat_events",
            ),
        ):
            with self.subTest(state_lines=state_lines):
                proc, seen, _, _ = self._run(
                    "adopt_pubsub",
                    enable_chat="true",
                    state_lines=state_lines,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(seen, [])
                self.assertEqual(proc.stderr, "")

        proc, seen, _, _ = self._run(
            "adopt_pubsub",
            enable_chat="true",
            chat_manage_project="false",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(seen, [])
        self.assertEqual(proc.stderr, "")


if __name__ == "__main__":
    unittest.main()
