import json
import os
import random
import re
import shlex
import shutil
import subprocess
import textwrap
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import credential_proxy_client

SCRIPT = Path(__file__).parent.absolute() / "cluster_preflight.sh"
# The terminal tool's default call timeout is Hermes' (`TERMINAL_TIMEOUT` in
# tools/terminal_tool.py), out of this tree: deploy/shared/terminal_env_pin.py
# --build-check holds the script's mirror equal to it at image build. Here the
# mirror is held equal to the figure the SOP states, so the two in-tree copies
# cannot drift apart, and the budget under both.
SOP = Path(__file__).parent.parent / "governance" / "obtainability_audit_sop.md"
SOP_TERMINAL_DEFAULT_RE = r"the default (\d+)-second timeout"
BROKER = Path(__file__).parent.absolute() / "credential_proxy.py"
# The two broker bounds the per-call cap is built from, as each side declares
# them: the broker holds a request in admission for this long before refusing
# it, then bounds a one-shot read.
BROKER_BOUNDS = (
    ("COMMAND_SLOT_WAIT_SECONDS", "BROKER_ADMISSION_WAIT_SECONDS"),
    ("DEFAULT_KUBECTL_TIMEOUT_SECONDS", "BROKER_KUBECTL_RUN_SECONDS"),
)
SCRIPT_CAP_MARGIN = "CAP_MARGIN_SECONDS"
# The script's name for the shim's retry-deadline variable, held equal to the shim's.
SCRIPT_SHIM_DEADLINE_ENV_RE = r"^readonly SHIM_RETRY_DEADLINE_ENV=(\S+)$"

PROJECT = "demo-project"
CLUSTER = "cluster-a"
LOCATION = "us-central1"
EXPECTED_CONTEXT = f"gke_{PROJECT}_{LOCATION}_{CLUSTER}"

# Every kubectl call a passing run makes, as the fake's argv log records them:
# the ones checks 4 and 5 own, in order. Check 3 makes none.
PASSING_RUN_KUBECTL_CALLS = ["config current-context", "cluster-info --request-timeout=8s"]
# A `timeout` that records the duration it was given and then runs the real
# one: what a call was capped at, read from the call and not from the text the
# script writes about it.
REAL_TIMEOUT = shutil.which("timeout") or "timeout"
TIMEOUT_SHIM = """\
#!/bin/bash
printf '%s\\n' "$1" >>{log}
exec {real} "$@"
"""
# A check 4 wait just past the cap the preflight had before #2632 (15s): long
# enough that the old cap would have fired, short enough to keep the suite fast.
QUEUED_PAST_OLD_CAP_SECONDS = 16
# A small budget and a hang that outlasts it, for the test that the preflight
# still answers with JSON when a brokered call never returns. The test reads
# whether the call was cut from what the run left behind, not from a stopwatch
# (#7748), so the hang is no bound on the run: it only has to end after the
# budget's `timeout` fires, however late a loaded runner schedules that, and
# inside run_preflight's 60s limit, so a cut that is gone fails on the
# assertions rather than on that limit. A run that is cut never waits it out.
SHORT_BUDGET_SECONDS = 4
HANG_PAST_SHORT_BUDGET_SECONDS = 30

# Padding one byte longer than the reader's 1 MiB cap (KUBECONFIG_READ_MAX_BYTES),
# so the file is over it however small the rest of the fixture gets.
KUBECONFIG_OVER_CAP_BYTES = (1 << 20) + 1

# A fake `kubectl` covering only the two invocations the preflight makes (check
# 4's `config current-context`, check 5's `cluster-info`), plus the
# `--kubeconfig=<file>` form check 3 used to run, kept so a test can make it
# hang. It reads the context out of a kubeconfig the way the real one does, so
# a test fixes the *file* and the script's own logic decides the verdict.
#
# These knobs reproduce the failure modes that matter:
#   FAKE_AMBIENT_CONTEXT   - what a plain `kubectl` resolves to when it ignores
#                            KUBECONFIG, i.e. the credential-proxy sidecar's own
#                            context leaking in. Unset means KUBECONFIG is honoured.
#   FAKE_UNREACHABLE       - make `cluster-info` fail like a dead API server.
#   FAKE_CLUSTER_INFO_ERR  - make `cluster-info` fail with this text on stderr.
#   FAKE_BUSY_THEN_UNREACHABLE - the same, after the shim's own "credential
#                            proxy busy ... retrying" line: refused once at the
#                            broker, retried, admitted, and then never reaching
#                            the API server.
#   FAKE_CONFIG_FAILS      - make `config current-context` fail the way a
#                            credential-proxy outage does: non-zero, error on
#                            stderr, nothing on stdout.
#   FAKE_KUBECONFIG_FLAG_HANGS - make `--kubeconfig=<file> config current-context`
#                            hang for 20s, the way a request queued behind a
#                            saturated credential broker does (longer than the
#                            15s cap the preflight had when check 3 made this call).
#                            Only that form, the one check 3 used to run: a real
#                            broker queues check 4's call too (see the timeout
#                            test below).
#   FAKE_CONFIG_TIMES_OUT  - make `config current-context` exit 124, as the
#                            preflight's `timeout` wrapper does when it fires.
#   FAKE_CONFIG_HANG_SECONDS - make the plain `config current-context` (check 4's
#                            call) answer only after this many seconds, the way
#                            a request queued at a busy broker is answered once
#                            admitted.
#   FAKE_HANG_RETURNED_LOG - append a line to this file when that wait ends on
#                            its own, so a test can tell a call that was
#                            answered from one that was cut while it waited.
#   FAKE_CLUSTER_INFO_TIMES_OUT - the same for `cluster-info`, check 5's call.
#   FAKE_KUBECTL_LOG       - append every argv the fake receives to this file.
#   FAKE_DEADLINE_LOG      - append the retry deadline the preflight told the
#                            shim (CREDENTIAL_PROXY_RETRY_DEADLINE_SECONDS, or
#                            `unset`) to this file, one line per call.
#
# The context is read with PyYAML, as the credential-proxy shim reads it, so a
# quoted or commented value means the same thing to the fake as to the real one.
FAKE_KUBECTL = textwrap.dedent(
    """\
    #!/bin/bash
    set -u
    from_file() {
        python3 -c 'import sys, yaml
    doc = yaml.safe_load(open(sys.argv[1], encoding="utf-8", errors="replace")) or {}
    print(doc.get("current-context") or "")' "$1"
    }
    [ -n "${FAKE_KUBECTL_LOG:-}" ] && printf '%s\\n' "$*" >>"$FAKE_KUBECTL_LOG"
    [ -n "${FAKE_DEADLINE_LOG:-}" ] && printf '%s\\n' "${CREDENTIAL_PROXY_RETRY_DEADLINE_SECONDS:-unset}" >>"$FAKE_DEADLINE_LOG"

    KCFG=""
    ARGS=()
    for arg in "$@"; do
        case "$arg" in
            --kubeconfig=*) KCFG="${arg#--kubeconfig=}" ;;
            *) ARGS+=("$arg") ;;
        esac
    done

    case "${ARGS[*]}" in
        "config current-context")
            [ -n "${FAKE_CONFIG_TIMES_OUT:-}" ] && exit 124
            if [ -z "$KCFG" ] && [ -n "${FAKE_CONFIG_HANG_SECONDS:-}" ]; then
                sleep "$FAKE_CONFIG_HANG_SECONDS"
                [ -n "${FAKE_HANG_RETURNED_LOG:-}" ] && echo returned >>"$FAKE_HANG_RETURNED_LOG"
            fi
            if [ -n "${FAKE_CONFIG_FAILS:-}" ]; then
                echo "credential proxy unavailable: [Errno 111] Connection refused" >&2
                exit 1
            fi
            if [ -n "$KCFG" ] && [ -n "${FAKE_KUBECONFIG_FLAG_HANGS:-}" ]; then
                exec sleep 20
            fi
            if [ -n "$KCFG" ]; then
                from_file "$KCFG"
            elif [ -n "${FAKE_AMBIENT_CONTEXT:-}" ]; then
                printf '%s\\n' "$FAKE_AMBIENT_CONTEXT"
            else
                from_file "${KUBECONFIG:-/nonexistent}"
            fi
            ;;
        "cluster-info"*)
            [ -n "${FAKE_CLUSTER_INFO_TIMES_OUT:-}" ] && exit 124
            if [ -n "${FAKE_SERVER_TIMEOUT:-}" ]; then
                echo "Error from server: etcdserver: request timed out" >&2
                exit 1
            fi
            if [ -n "${FAKE_PROXY_DOWN:-}" ]; then
                echo "credential proxy unavailable: [Errno 111] Connection refused" >&2
                exit 1
            fi
            if [ -n "${FAKE_CLUSTER_INFO_ERR:-}" ]; then
                echo "$FAKE_CLUSTER_INFO_ERR" >&2
                exit 1
            fi
            if [ -n "${FAKE_FORBIDDEN:-}" ]; then
                echo 'Error from server (Forbidden): forbidden: User "sa@x.iam.gserviceaccount.com" cannot get path "/"' >&2
                exit 1
            fi
            if [ -n "${FAKE_BUSY_THEN_UNREACHABLE:-}" ]; then
                echo "credential proxy busy (HTTP 503): the credential proxy is at its limit of 8 concurrent commands and this request waited 60s without reaching a free slot; retrying in 1.7s (attempt 2)" >&2
                echo "Unable to connect to the server: dial tcp: i/o timeout" >&2
                exit 1
            fi
            if [ -n "${FAKE_UNREACHABLE:-}" ]; then
                echo "Unable to connect to the server: dial tcp: i/o timeout" >&2
                exit 1
            fi
            echo "Kubernetes control plane is running at https://198.51.100.1"
            ;;
        *) echo "fake kubectl: unexpected args: ${ARGS[*]}" >&2; exit 64 ;;
    esac
    """
)

USER_MD = f"""# Cluster Agent Context

This Cluster Agent is permanently scoped to the following GKE cluster:

- project: {PROJECT}
- cluster: {CLUSTER}
- location: {LOCATION}
"""

# What the scaffold writes when the private endpoint's list does not admit the
# agent's Pod range (gke_endpoint.REMEDY_ADMIT_POD_RANGE), one of the decisions that
# carry a remedy.
ENDPOINT_BULLETS = (
    "- endpoint: ip\n"
    "- endpoint-address: 203.0.113.10\n"
    "- authorized-networks: 203.0.113.5/32\n"
    "- endpoint-remedy: Add 10.92.0.0/14 to this cluster's authorized networks, then ask the "
    "Planning Agent to manage this cluster again so the agent reaches it over the private "
    "endpoint, or open its DNS endpoint with `gcloud container clusters update "
    "--enable-dns-access`.\n"
)


def _declared(pattern: str, text: str, where: Path) -> int:
    match = re.search(pattern, text, re.MULTILINE)
    assert match, f"{where.name} no longer declares {pattern!r}"
    return int(match.group(1))


def _script() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def terminal_tool_timeout_seconds() -> int:
    return _declared(r"^readonly TERMINAL_TOOL_TIMEOUT_SECONDS=(\d+)$", _script(), SCRIPT)


def budget_margin_seconds() -> int:
    return _declared(r"^readonly PREFLIGHT_BUDGET_MARGIN_SECONDS=(\d+)$", _script(), SCRIPT)


def default_budget_seconds() -> int:
    """The budget as the script computes it: the tool's default less the margin."""
    return terminal_tool_timeout_seconds() - budget_margin_seconds()


def sop_terminal_default_seconds() -> int:
    return _declared(SOP_TERMINAL_DEFAULT_RE, SOP.read_text(encoding="utf-8"), SOP)


def broker_bounds() -> dict[str, int]:
    text = BROKER.read_text(encoding="utf-8")
    return {name: _declared(rf"^{name} = (\d+)$", text, BROKER) for name, _ in BROKER_BOUNDS}


def script_bounds() -> dict[str, int]:
    bounds = {name: _declared(rf"^readonly {name}=(\d+)$", _script(), SCRIPT) for _, name in BROKER_BOUNDS}
    bounds[SCRIPT_CAP_MARGIN] = _declared(rf"^readonly {SCRIPT_CAP_MARGIN}=(\d+)$", _script(), SCRIPT)
    return bounds


def kubectl_cap_seconds() -> int:
    """The per-call cap as the script computes it: the two mirrored broker bounds plus the margin."""
    return sum(script_bounds().values())


class ClusterPreflightTest(unittest.TestCase):
    """Runs the real script against a fake kubectl.

    Every test asserts on the machine-readable `--json` contract, because that is
    what the Cluster Agent quotes into `kanban_block` (cluster SOUL.md §6).
    """

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.bin = Path(self._tmp.name) / "bin"
        self.bin.mkdir()
        kubectl = self.bin / "kubectl"
        kubectl.write_text(FAKE_KUBECTL, encoding="utf-8")
        kubectl.chmod(0o755)

        self.user_md = self.home / "USER.md"
        self.user_md.write_text(USER_MD, encoding="utf-8")
        self.kubeconfig = self.home / "kubeconfig.yaml"
        self.write_kubeconfig(EXPECTED_CONTEXT)

    def write_kubeconfig(self, context: str) -> None:
        body = "apiVersion: v1\nkind: Config\n"
        if context:
            body += f"current-context: {context}\n"
        self.kubeconfig.write_text(body, encoding="utf-8")

    def write_raw_kubeconfig(self, tail: str) -> None:
        self.kubeconfig.write_text("apiVersion: v1\nkind: Config\n" + tail, encoding="utf-8")

    def log_timeout_durations(self) -> Path:
        """Put a recording `timeout` first on the run's PATH; return its log."""
        log = Path(self._tmp.name) / "timeout-durations"
        shim = self.bin / "timeout"
        shim.write_text(TIMEOUT_SHIM.format(log=shlex.quote(str(log)), real=shlex.quote(REAL_TIMEOUT)), encoding="utf-8")
        shim.chmod(0o755)
        return log

    def run_preflight(self, **extra_env) -> dict:
        # KUBECONFIG is exported by default because that is the real dispatch
        # path: cluster_agent_profile.py writes it into the profile's .env and
        # Hermes loads it. Pass KUBECONFIG=None to model a profile that never
        # got the pin - which check 4 must now catch rather than paper over.
        env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "HERMES_HOME": str(self.home),
            "KUBECONFIG": str(self.kubeconfig),
            **extra_env,
        }
        env = {k: v for k, v in env.items() if v is not None}
        proc = subprocess.run(
            ["bash", str(SCRIPT), "--json"],
            capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual("", proc.stderr, "preflight must not leak stderr into the card")
        result = json.loads(proc.stdout)
        # The exit code and the JSON status must never disagree; the agent branches
        # on the JSON, the dispatcher on the code.
        self.assertEqual(result["status"] == "ok", proc.returncode == 0)
        return result

    # ---- The happy path ------------------------------------------------------

    def test_passes_when_the_pin_matches_the_declared_cluster(self):
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_accepts_kubeconfig_exported_in_the_environment(self):
        # The dispatch path exports KUBECONFIG from the profile's .env rather than
        # relying on the $HERMES_HOME/kubeconfig.yaml fallback.
        moved = self.home / "pinned.yaml"
        self.kubeconfig.rename(moved)
        self.kubeconfig = moved
        self.assertEqual("ok", self.run_preflight(KUBECONFIG=str(moved))["status"])

    def test_identity_fields_are_read_case_insensitively(self):
        self.user_md.write_text(USER_MD.replace("- project:", "- Project:"), encoding="utf-8")
        self.assertEqual("ok", self.run_preflight()["status"])

    # ---- Identity: the pin points somewhere else -----------------------------

    def test_fails_when_the_pin_is_for_another_cluster(self):
        # The case this check exists for: everything is present and reachable, so
        # the old preflight passed and the agent investigated the wrong cluster.
        self.write_kubeconfig(f"gke_{PROJECT}_{LOCATION}_someone-elses-cluster")
        result = self.run_preflight()
        self.assertEqual("failed", result["status"])
        self.assertIn("different cluster", result["reason"])
        self.assertIn(EXPECTED_CONTEXT, result["evidence"])
        self.assertIn("someone-elses-cluster", result["evidence"])

    def test_fails_when_the_pin_is_for_the_management_cluster(self):
        # The observed incident: the sidecar's own host-cluster context.
        self.write_kubeconfig(f"gke_{PROJECT}_{LOCATION}_kage-management")
        self.assertEqual("failed", self.run_preflight()["status"])

    def test_fails_on_a_cluster_name_that_is_a_prefix_of_the_declared_one(self):
        # `brad` vs `brad-2` — a substring match would pass this.
        self.write_kubeconfig(f"gke_{PROJECT}_{LOCATION}_{CLUSTER}-2")
        self.assertEqual("failed", self.run_preflight()["status"])

    def test_fails_when_the_pin_is_for_the_right_cluster_in_another_project(self):
        self.write_kubeconfig(f"gke_other-project_{LOCATION}_{CLUSTER}")
        self.assertEqual("failed", self.run_preflight()["status"])

    def test_fails_when_the_pin_selects_no_context(self):
        self.write_kubeconfig("")
        result = self.run_preflight()
        self.assertEqual("failed", result["status"])
        self.assertIn("does not select a cluster", result["reason"])

    # ---- Identity: the pin is right but nothing uses it ----------------------

    def test_fails_when_kubectl_ignores_the_pinned_kubeconfig(self):
        # KUBECONFIG dropped on the way to the command (the credential-proxy
        # transport bug): the file is correct, so check 3 passes, but every plain
        # kubectl the agent runs lands on the sidecar's context instead.
        result = self.run_preflight(
            FAKE_AMBIENT_CONTEXT=f"gke_{PROJECT}_{LOCATION}_kage-management"
        )
        self.assertEqual("failed", result["status"])
        self.assertIn("does not use this agent's pinned kubeconfig", result["reason"])
        self.assertIn("kage-management", result["evidence"])

    def test_fails_when_kubeconfig_is_not_exported_at_all(self):
        # The gap a re-injected `env KUBECONFIG=...` hid: the profile's .env never
        # got the pin. The file is present and correct, so checks 2 and 3 pass on
        # it, and check 4 used to force the variable back in and pass as well -
        # while every real `kubectl` the agent runs afterwards has no pin at all.
        result = self.run_preflight(KUBECONFIG=None)
        self.assertEqual("failed", result["status"])
        self.assertIn("does not export KUBECONFIG", result["reason"])
        self.assertIn(".env", result["remediation"])

    def test_reports_a_proxy_outage_as_such_not_as_a_bad_pin(self):
        # A failing `kubectl config current-context` used to be swallowed, leaving
        # an empty context that read as "the pin selects no cluster" - and sent the
        # agent to re-scaffold, which runs through the same broken proxy. Check 3
        # no longer runs kubectl, so the outage surfaces at check 4, the first call
        # through the proxy, and must not read as "talking to another cluster".
        result = self.run_preflight(FAKE_CONFIG_FAILS="1")
        self.assertEqual("failed", result["status"])
        self.assertEqual("4", result["check"])
        self.assertIn("kubectl itself failed", result["reason"])
        self.assertNotIn("another cluster", result["remediation"])
        self.assertIn("Connection refused", result["evidence"])
        self.assertNotIn("does not select a cluster", result["reason"])
        self.assertNotIn("Re-scaffold the profile to re-fetch", result["remediation"])

    # ---- Check 5 reads the endpoint the scaffold chose ------------------------

    def with_endpoint_bullets(self, bullets: str = ENDPOINT_BULLETS) -> None:
        text = self.user_md.read_text(encoding="utf-8")
        anchor = f"- location: {LOCATION}\n"
        self.assertIn(anchor, text)
        self.user_md.write_text(text.replace(anchor, anchor + bullets), encoding="utf-8")

    def test_check_5_names_the_endpoint_and_the_remedy_when_recorded(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_UNREACHABLE="1")
        self.assertEqual("5", result["check"])
        self.assertIn("ip endpoint (203.0.113.10)", result["reason"])
        self.assertIn("authorized networks as recorded at onboarding: 203.0.113.5/32", result["reason"])
        self.assertTrue(result["remediation"].startswith("Add 10.92.0.0/14 to this cluster's authorized networks"),
                        result["remediation"])
        self.assertIn("--enable-dns-access", result["remediation"])
        # The verbatim kubectl error is still the evidence.
        self.assertIn("i/o timeout", result["evidence"])

    def test_check_5_refused_busy_once_and_then_unreachable_still_offers_the_remedy(self):
        # The shim's busy line is followed by the admitted attempt's kubectl,
        # whose endpoint timeout is the case the remedy exists for.
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_BUSY_THEN_UNREACHABLE="1")
        self.assertEqual("5", result["check"])
        self.assertTrue(result["remediation"].startswith("Add 10.92.0.0/14 to this cluster's authorized networks"),
                        result["remediation"])
        self.assertIn("i/o timeout", result["evidence"])

    def test_check_5_keeps_the_remedy_case_and_spacing(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_UNREACHABLE="1")
        self.assertIn("`gcloud container clusters update --enable-dns-access`", result["remediation"])

    def test_check_5_without_a_remedy_bullet_keeps_the_generic_remediation(self):
        self.with_endpoint_bullets(
            "- endpoint: dns\n- endpoint-address: gke-x.gke.goog\n- authorized-networks: unrestricted\n")
        result = self.run_preflight(FAKE_UNREACHABLE="1")
        self.assertIn("dns endpoint (gke-x.gke.goog)", result["reason"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"), result["remediation"])

    def test_check_5_refused_by_rbac_names_the_endpoint_but_not_the_remedy(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_FORBIDDEN="1")
        self.assertEqual("5", result["check"])
        self.assertIn("ip endpoint (203.0.113.10)", result["reason"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"), result["remediation"])
        self.assertIn("Forbidden", result["evidence"])

    # What kubectl cluster-info prints for kube-proxy's plain-text discovery refusal.
    HOLD_ERR = (
        "E1119 10:00:00.000000 memcache.go:265] couldn't get current server API group list: "
        "kube-proxy policy blocked this cluster: cluster prod-1 (payments-prod, us-central1) is on hold "
        "(spec.hold): INC-42 rollback in progress. An operator paused agent access to it; report this "
        "and stop, do not retry or work around it. This is a permission boundary, not an error to work around.\n"
        "policy rule: scope.held-cluster"
    )

    def test_check_5_names_a_hold_and_its_reason_instead_of_unreachable(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=self.HOLD_ERR)
        self.assertEqual("5", result["check"])
        self.assertIn("on hold by the platform's operators (spec.hold)", result["reason"])
        self.assertIn("Reason given: INC-42 rollback in progress.", result["reason"])
        self.assertNotIn("Cannot reach", result["reason"])
        self.assertTrue(result["remediation"].startswith("Report the hold to the user and stop"), result["remediation"])
        self.assertIn("spec.hold", result["remediation"])
        self.assertNotIn("authorized networks", result["remediation"])
        self.assertNotIn("re-scaffold if needed", result["remediation"])
        self.assertIn("scope.held-cluster", result["evidence"])

    def test_check_5_keeps_a_long_reason_on_a_cluster_with_long_names(self):
        # The longest names GKE allows and a reason at the CRD's 256-character cap put
        # the reason's end past check 5's 500-character evidence cut.
        reason = "R" * 255 + "!"
        long_err = self.HOLD_ERR.replace(
            "cluster prod-1 (payments-prod, us-central1)",
            "cluster " + "c" * 40 + " (" + "p" * 30 + ", northamerica-northeast1)",
        ).replace("INC-42 rollback in progress", reason)
        self.assertGreater(long_err.index(". An operator paused"), 500)
        result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=long_err)
        self.assertEqual("5", result["check"])
        self.assertIn("Reason given: " + reason + ".", result["reason"])

    def test_check_5_keeps_a_reason_that_repeats_the_hold_phrase(self):
        reason = "rollback; see the earlier refusal: on hold (spec.hold): INC-41"
        result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=self.HOLD_ERR.replace("INC-42 rollback in progress", reason))
        self.assertIn("Reason given: " + reason + ".", result["reason"])

    def test_check_5_caps_a_non_ascii_reason_by_characters(self):
        reason = "停机维护" * 64  # 256 characters, 768 UTF-8 bytes
        result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=self.HOLD_ERR.replace("INC-42 rollback in progress", reason))
        self.assertIn("Reason given: " + reason + ".", result["reason"])

    def test_check_5_names_a_hold_on_every_cluster(self):
        all_err = self.HOLD_ERR.replace(
            "cluster prod-1 (payments-prod, us-central1) is on hold (spec.hold): INC-42 rollback in progress",
            "every cluster is on hold (spec.hold.all): change freeze")
        result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=all_err)
        self.assertIn("on hold by the platform's operators (spec.hold)", result["reason"])
        self.assertIn("Reason given: change freeze.", result["reason"])

    def test_check_5_names_an_unreadable_scope_or_hold_file_as_a_platform_fault(self):
        # The proxy or broker can't read its mounted file: an infrastructure
        # fault, not an operator's decision, so neither a hold nor an exclusion.
        self.with_endpoint_bullets()
        for rule, what in (("scope.hold-unreadable", "hold"), ("scope.exclude-unreadable", "scope")):
            with self.subTest(rule=rule):
                result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=(
                    f"kube-proxy policy blocked this cluster: the install's {what} file can't be read, so kube-proxy "
                    f"can't tell whether this cluster is on hold and reaches no cluster until it can.\n"
                    f"policy rule: {rule}"))
                self.assertEqual("5", result["check"])
                self.assertIn("cannot read its scope/hold file", result["reason"])
                self.assertIn("platform fault, not a hold", result["reason"])
                self.assertNotIn("on hold by the platform's operators", result["reason"])
                self.assertNotIn("excluded from", result["reason"])
                self.assertTrue(result["remediation"].startswith("Report it to the platform team"), result["remediation"])
                self.assertIn("do not retry or re-scaffold", result["remediation"])
                self.assertNotIn("authorized networks", result["remediation"])

    def test_check_5_names_an_exclusion_instead_of_unreachable(self):
        self.with_endpoint_bullets()
        for rule in ("scope.excluded-cluster",):
            with self.subTest(rule=rule):
                result = self.run_preflight(FAKE_CLUSTER_INFO_ERR=(
                    "couldn't get current server API group list: kube-proxy policy blocked this cluster: "
                    f"...\npolicy rule: {rule}"))
                self.assertEqual("5", result["check"])
                self.assertIn("excluded from this install's scope (spec.scope.exclude.clusters)", result["reason"])
                self.assertTrue(result["remediation"].startswith("Report the exclusion to the user and stop"),
                                result["remediation"])
                self.assertNotIn("authorized networks", result["remediation"])

    def test_check_5_with_the_proxy_down_names_no_remedy(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_PROXY_DOWN="1")
        self.assertEqual("5", result["check"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"), result["remediation"])

    def test_check_5_hitting_its_own_cap_offers_no_remedy(self):
        # check 5's kubectl names --request-timeout=8s, so a cluster whose list
        # refuses the agent fails on its own bound with kubectl's text. Reaching
        # the preflight's cap means the broker held the call: a saturated
        # broker or a cold fetch on a slow GKE API, which the list cannot fix.
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_CLUSTER_INFO_TIMES_OUT="1")
        self.assertEqual("5", result["check"])
        self.assertIn("ip endpoint (203.0.113.10)", result["reason"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"), result["remediation"])

    def test_check_5_with_a_server_answered_timeout_names_no_remedy(self):
        self.with_endpoint_bullets()
        result = self.run_preflight(FAKE_SERVER_TIMEOUT="1")
        self.assertEqual("5", result["check"])
        self.assertIn("ip endpoint (203.0.113.10)", result["reason"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"), result["remediation"])

    def test_check_5_without_endpoint_bullets_is_unchanged(self):
        result = self.run_preflight(FAKE_UNREACHABLE="1")
        self.assertEqual("Cannot reach the target cluster's API server.", result["reason"])
        self.assertTrue(result["remediation"].startswith("The cluster may be deleted"))
        self.assertNotIn("endpoint", result["reason"])

    def test_endpoint_bullets_do_not_disturb_the_identity_checks(self):
        self.with_endpoint_bullets()
        self.assertEqual("ok", self.run_preflight()["status"])

    # ---- Check 3 reads the file, not kubectl ---------------------------------

    # In the sandbox `kubectl` is the credential-proxy shim, so a kubectl call is a
    # request queued at the broker. Check 3 reads the pinned file itself.

    def test_check_3_passes_while_kubectl_on_the_pinned_file_hangs(self):
        # The smoke failure at check 3: the shim's request for it
        # queued past the 15s cap on a busy broker and a correct pin failed.
        # Check 4 still asks the broker, and the next test covers it timing out.
        # The argv log says whether the run made the hanging call; a stopwatch
        # says how busy the runner was (#7748). The whole list is compared, as
        # test_check_3_runs_no_kubectl_against_the_pinned_file says why.
        log = Path(self._tmp.name) / "kubectl.log"
        result = self.run_preflight(FAKE_KUBECONFIG_FLAG_HANGS="1", FAKE_KUBECTL_LOG=str(log))
        self.assertEqual("ok", result["status"], result)
        self.assertEqual(PASSING_RUN_KUBECTL_CALLS, log.read_text(encoding="utf-8").splitlines())

    def test_a_busy_broker_fails_check_4_as_a_proxy_problem_not_a_bad_pin(self):
        # With check 3 local, check 4 is the first call through the proxy, so a
        # saturated broker now times out there. It must say so, not report that
        # plain kubectl is talking to another cluster.
        result = self.run_preflight(FAKE_CONFIG_TIMES_OUT="1")
        self.assertEqual("4", result["check"])
        self.assertIn("kubectl itself failed", result["reason"])
        self.assertPerCallCapNamed(result["evidence"])
        self.assertIn("not saturated", result["remediation"])
        self.assertNotIn("another cluster", result["remediation"])

    def assertPerCallCapNamed(self, evidence: str) -> None:
        # A call cut at the per-call cap says so exactly, and names the two
        # broker bounds the cap is built from.
        self.assertIn(f"timed out after {kubectl_cap_seconds()}s", evidence)
        self.assertIn("cap on one brokered call", evidence)
        bounds = script_bounds()
        for _, name in BROKER_BOUNDS:
            self.assertIn(f"{bounds[name]}s", evidence)

    def assertBudgetCapNamed(self, evidence: str, budget: int) -> None:
        # A call cut by the budget got the budget less the seconds already
        # spent, so it reads within a few seconds of the budget, and the text
        # names the budget rather than the per-call cap.
        match = re.search(r"timed out after (\d+)s", evidence)
        self.assertIsNotNone(match, evidence)
        self.assertLessEqual(budget - 3, int(match.group(1)), evidence)
        self.assertLessEqual(int(match.group(1)), budget, evidence)
        self.assertIn(f"what was left of the preflight's {budget}s budget", evidence)
        self.assertNotIn("cap on one brokered call", evidence)

    def test_the_budget_stays_under_the_terminal_tools_default(self):
        # The Cluster Agent runs the preflight with no `timeout` argument, so the
        # terminal tool's default is the bound the whole run has to fit under:
        # past it the tool kills the script and no JSON reaches the agent. The
        # script's mirror of that default is held to Hermes at image build
        # (terminal_env_pin.py --build-check); here it is held to the figure the
        # SOP states, and the budget and the per-call cap under it.
        self.assertEqual(sop_terminal_default_seconds(), terminal_tool_timeout_seconds())
        self.assertGreater(budget_margin_seconds(), 0)
        self.assertLess(default_budget_seconds(), terminal_tool_timeout_seconds())
        self.assertLess(kubectl_cap_seconds(), default_budget_seconds())

    def test_the_kubectl_cap_outlasts_the_brokers_admission_wait_and_command_bound(self):
        # In the sandbox every kubectl is a request the broker holds in
        # admission for COMMAND_SLOT_WAIT_SECONDS before refusing it, and then
        # bounds by DEFAULT_KUBECTL_TIMEOUT_SECONDS. A cap under their sum fails
        # a correct pin while its call is still queued: at 15s, #2632. The
        # script mirrors the two figures; this holds the mirrors equal to the
        # broker's and the cap above their sum.
        broker, script = broker_bounds(), script_bounds()
        for broker_name, script_name in BROKER_BOUNDS:
            self.assertEqual(
                broker[broker_name], script[script_name],
                f"{script_name} in cluster_preflight.sh != {broker_name} in credential_proxy.py",
            )
        self.assertGreater(script[SCRIPT_CAP_MARGIN], 0)
        self.assertGreater(kubectl_cap_seconds(), sum(broker.values()))
        self.assertLess(QUEUED_PAST_OLD_CAP_SECONDS, kubectl_cap_seconds())

    def test_the_shim_is_told_the_cap_less_the_margin_and_the_run_bound_as_its_retry_deadline(self):
        # Under the preflight's `timeout` the shim's own retries must end before
        # it fires, the command a late-admitted retry runs included, which the
        # shim's rule does not reserve: every brokered call carries the cap
        # less the margin and the run bound as the deadline, named by the
        # variable the shim reads.
        script_name = re.search(SCRIPT_SHIM_DEADLINE_ENV_RE, _script(), re.MULTILINE)
        self.assertTrue(script_name, "cluster_preflight.sh no longer declares SHIM_RETRY_DEADLINE_ENV")
        self.assertEqual(credential_proxy_client.RETRY_DEADLINE_ENV, script_name.group(1))
        log = Path(self._tmp.name) / "deadlines"
        result = self.run_preflight(FAKE_DEADLINE_LOG=str(log))
        self.assertEqual("ok", result["status"], result)
        told = [int(line) for line in log.read_text(encoding="utf-8").split()]
        self.assertEqual(2, len(told), told)  # checks 4 and 5, the two brokered calls
        bounds = script_bounds()
        expected = kubectl_cap_seconds() - bounds[SCRIPT_CAP_MARGIN] - bounds["BROKER_KUBECTL_RUN_SECONDS"]
        self.assertEqual(bounds["BROKER_ADMISSION_WAIT_SECONDS"], expected)
        self.assertEqual(expected, told[0])
        self.assertTrue(0 <= told[1] <= expected, told)

    def test_under_the_preflights_deadline_the_shim_makes_no_retry(self):
        # The cap holds one admission wait and one command run. The shim's rule
        # reserves a retry's admission wait and not its run, so under the cap
        # less the margin and the run bound not even a refusal answered at once
        # is retried: the shortest retry, the jitter floor on the first backoff
        # base plus an admission wait, already reaches the deadline, and the
        # shim gives up at the first refusal with the broker's reason.
        bounds = script_bounds()
        deadline = float(kubectl_cap_seconds() - bounds[SCRIPT_CAP_MARGIN] - bounds["BROKER_KUBECTL_RUN_SECONDS"])
        wait = credential_proxy_client.retry_wait
        admission = credential_proxy_client.BROKER_ADMISSION_WAIT_SECONDS
        shortest = admission + credential_proxy_client.RETRY_JITTER_FLOOR * credential_proxy_client.RETRY_BACKOFF_BASE_SECONDS
        self.assertGreater(shortest, deadline)
        self.assertIsNone(wait(1, 0.0, None, random.Random(1), lambda: 0.0, deadline=deadline))
        self.assertIsNone(wait(1, 0.0, None, random.Random(1), lambda: admission, deadline=deadline))

    def test_check_4_queued_past_the_old_cap_and_under_the_cap_passes(self):
        # The #2632 symptom: a correct pin whose check 4 call the broker admits
        # after a wait longer than 15s. This pins the wiring, so a `timeout 15`
        # put back in front of check 4 fails here rather than shipping.
        returned = Path(self._tmp.name) / "hang-returned"
        start = time.monotonic()
        result = self.run_preflight(
            FAKE_CONFIG_HANG_SECONDS=str(QUEUED_PAST_OLD_CAP_SECONDS),
            FAKE_HANG_RETURNED_LOG=str(returned),
        )
        self.assertEqual("ok", result["status"], result)
        self.assertGreaterEqual(time.monotonic() - start, QUEUED_PAST_OLD_CAP_SECONDS)
        # The wait ended on its own, which is what the next test's cut call never does.
        self.assertTrue(returned.exists(), "the queued call was not left to finish")

    def test_a_call_that_never_returns_still_gets_json_inside_the_budget(self):
        # A broker that never answers, under a budget smaller than the per-call
        # cap: the call is cut at what the budget has left and the JSON is
        # printed, naming the budget. Run with a small budget so the suite stays
        # fast; the knob is the one an instruction passing a larger `timeout`
        # would use.
        #
        # No stopwatch on the run: most of its wall clock is the script's
        # dozens of process starts, which a loaded runner stretches past any
        # bound (#7748). What the run leaves says whether the cut happened. A
        # call left to finish answers with the right context and check 4
        # passes; the timed-out text is written only on `timeout`'s own exit
        # code and names the cap, which assertBudgetCapNamed holds inside the
        # budget; the duration `timeout` was really given is inside it too,
        # whatever the text says; and the fake records a wait that ended on
        # its own, which a cut call never reaches.
        returned = Path(self._tmp.name) / "hang-returned"
        caps = self.log_timeout_durations()
        result = self.run_preflight(
            CLUSTER_PREFLIGHT_BUDGET_SECONDS=str(SHORT_BUDGET_SECONDS),
            FAKE_CONFIG_HANG_SECONDS=str(HANG_PAST_SHORT_BUDGET_SECONDS),
            FAKE_HANG_RETURNED_LOG=str(returned),
        )
        self.assertEqual("4", result["check"], result)
        self.assertIn("kubectl itself failed", result["reason"])
        self.assertBudgetCapNamed(result["evidence"], SHORT_BUDGET_SECONDS)
        self.assertIn("CLUSTER_PREFLIGHT_BUDGET_SECONDS", result["evidence"])
        self.assertFalse(returned.exists(), "the hanging call ran to its end instead of being cut")
        given = [float(cap) for cap in caps.read_text(encoding="utf-8").split()]
        self.assertTrue(given, "no call went through `timeout`")
        self.assertLessEqual(max(given), SHORT_BUDGET_SECONDS)

    def test_a_budget_override_that_is_not_a_positive_integer_keeps_the_default(self):
        # With the default budget the per-call cap is the smaller bound, so the
        # evidence names the cap, not the budget.
        result = self.run_preflight(CLUSTER_PREFLIGHT_BUDGET_SECONDS="soon", FAKE_CONFIG_TIMES_OUT="1")
        self.assertEqual("4", result["check"])
        self.assertPerCallCapNamed(result["evidence"])

    def test_check_5_timing_out_names_the_cap_it_timed_out_at(self):
        # Check 5 names its own --request-timeout, which opts it out of the
        # broker's command bound, so its evidence must not claim that bound.
        result = self.run_preflight(FAKE_CLUSTER_INFO_TIMES_OUT="1")
        self.assertEqual("5", result["check"])
        self.assertPerCallCapNamed(result["evidence"])
        self.assertIn("its own --request-timeout", result["evidence"])
        self.assertNotIn("command bound", result["evidence"])

    def test_a_non_utf8_byte_reads_as_the_shim_reads_it(self):
        # The shim decodes with replacement before parsing; a stray Latin-1 byte
        # in a comment must not fail check 3 while every proxied kubectl works.
        self.kubeconfig.write_bytes(
            b"apiVersion: v1\ncurrent-context: "
            + EXPECTED_CONTEXT.encode()
            + b"\n# caf\xe9\n"
        )
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_check_3_runs_no_kubectl_against_the_pinned_file(self):
        # A passing run makes exactly the kubectl calls checks 4 and 5 own, in
        # order. The whole list is compared, not filtered for one spelling: a
        # check 3 back on the broker as `env KUBECONFIG=... kubectl config
        # current-context` (the form check 5 uses) logs the same argv as check
        # 4's plain call, and only the extra entry gives it away.
        log = Path(self._tmp.name) / "kubectl.log"
        self.assertEqual("ok", self.run_preflight(FAKE_KUBECTL_LOG=str(log))["status"])
        self.assertEqual(PASSING_RUN_KUBECTL_CALLS, log.read_text(encoding="utf-8").splitlines())

    def test_reads_a_double_quoted_context(self):
        self.write_raw_kubeconfig(f'current-context: "{EXPECTED_CONTEXT}"\n')
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_reads_a_single_quoted_context(self):
        self.write_raw_kubeconfig(f"current-context: '{EXPECTED_CONTEXT}'\n")
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_reads_an_unquoted_context_with_a_comment_and_trailing_space(self):
        self.write_raw_kubeconfig(f"current-context: {EXPECTED_CONTEXT}   # pinned\n")
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_reads_a_json_kubeconfig(self):
        # kubectl accepts JSON kubeconfigs, and JSON is YAML.
        self.kubeconfig.write_text(
            json.dumps({"apiVersion": "v1", "kind": "Config", "current-context": EXPECTED_CONTEXT}),
            encoding="utf-8",
        )
        self.assertEqual("ok", self.run_preflight()["status"])

    def test_ignores_a_current_context_nested_below_the_top_level(self):
        # A line-oriented reader would take this one; kubectl would not.
        self.write_raw_kubeconfig(
            f"contexts:\n- name: x\n  context:\n    current-context: {EXPECTED_CONTEXT}\n"
        )
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("does not select a cluster", result["reason"])

    def test_a_quoted_context_for_another_cluster_still_fails(self):
        self.write_raw_kubeconfig(
            f'current-context: "gke_{PROJECT}_{LOCATION}_someone-elses-cluster"\n'
        )
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("different cluster", result["reason"])
        self.assertIn("someone-elses-cluster", result["evidence"])

    def test_an_empty_quoted_context_selects_no_cluster(self):
        self.write_raw_kubeconfig('current-context: ""\n')
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("does not select a cluster", result["reason"])

    def test_a_null_context_selects_no_cluster(self):
        self.write_raw_kubeconfig("current-context:\n")
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("does not select a cluster", result["reason"])

    def test_an_unreadable_kubeconfig_reports_check_3(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-000 file")
        self.kubeconfig.chmod(0)
        self.addCleanup(self.kubeconfig.chmod, 0o600)
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("cannot read the pinned kubeconfig", result["reason"])
        self.assertIn("Permission denied", result["evidence"])
        self.assertNotIn("credential proxy", result["remediation"])

    def test_a_kubeconfig_that_is_not_yaml_reports_check_3(self):
        self.write_raw_kubeconfig("current-context: [unclosed\n")
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("not a valid kubeconfig", result["reason"])
        self.assertIn("Re-scaffold", result["remediation"])

    def test_a_scalar_pyyaml_cannot_construct_reports_check_3_as_invalid(self):
        # PyYAML's safe constructors raise plain Python exceptions, not
        # yaml.YAMLError, for a scalar they cannot build: an impossible date
        # anywhere in the file (ValueError), or an explicit tag on a value that
        # does not fit it (ValueError, KeyError, IndexError, AttributeError).
        for tail in (
            "x: 2001-13-45\n",
            "x: !!int abc\n",
            "x: !!bool abc\n",
            'x: !!int ""\n',
            "x: !!timestamp abc\n",
        ):
            with self.subTest(tail=tail):
                self.write_raw_kubeconfig(f"current-context: {EXPECTED_CONTEXT}\n{tail}")
                result = self.run_preflight()
                self.assertEqual("3", result["check"])
                self.assertIn("not a valid kubeconfig", result["reason"])
                self.assertIn("not parseable as YAML", result["evidence"])

    def test_a_kubeconfig_that_is_not_a_mapping_reports_check_3(self):
        self.kubeconfig.write_text("- just\n- a list\n", encoding="utf-8")
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("not a valid kubeconfig", result["reason"])

    def test_a_non_string_context_reports_check_3(self):
        self.write_raw_kubeconfig("current-context: [a, b]\n")
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("not a valid kubeconfig", result["reason"])

    def test_an_oversized_kubeconfig_reports_check_3(self):
        self.write_raw_kubeconfig(
            f"current-context: {EXPECTED_CONTEXT}\n# {'x' * KUBECONFIG_OVER_CAP_BYTES}\n"
        )
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("larger than", result["evidence"])

    def test_a_missing_pyyaml_reports_a_broken_image_not_a_bad_pin(self):
        # `-S` drops site-packages, which is where PyYAML lives.
        real = shutil.which("python3")
        wrapper = self.bin / "python3"
        wrapper.write_text(f'#!/bin/bash\nexec "{real}" -S "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("PyYAML is not available", result["reason"])
        self.assertIn("broken image", result["remediation"])

    def test_a_missing_python3_reports_a_broken_image_not_a_bad_pin(self):
        wrapper = self.bin / "python3"
        wrapper.write_text("#!/bin/bash\nexit 127\n", encoding="utf-8")
        wrapper.chmod(0o755)
        result = self.run_preflight()
        self.assertEqual("3", result["check"])
        self.assertIn("PyYAML is not available", result["reason"])

    def test_a_vanished_kubeconfig_is_caught_by_check_2_before_check_3(self):
        self.kubeconfig.unlink()
        result = self.run_preflight()
        self.assertEqual("2", result["check"])
        self.assertIn("not pinned", result["reason"])

    # ---- The check number is reported ----------------------------------------

    # The inventory-audit SOP routes on which check failed: 1-4 mean the agent never
    # established which cluster it is and must audit nothing, while 5 means it is
    # identified and merely cut off. The remediation text cannot carry that
    # distinction — a missing USER.md and a missing kubeconfig share one.

    def test_a_missing_identity_reports_check_1(self):
        self.user_md.unlink()
        self.assertEqual("1", self.run_preflight()["check"])

    def test_a_missing_kubeconfig_reports_check_2(self):
        self.kubeconfig.unlink()
        self.assertEqual("2", self.run_preflight()["check"])

    def test_an_unreachable_cluster_reports_check_5(self):
        self.assertEqual("5", self.run_preflight(FAKE_UNREACHABLE="1")["check"])

    def test_a_passing_run_names_no_check(self):
        self.assertEqual("", self.run_preflight()["check"])

    # ---- The pre-existing checks still work ----------------------------------

    def test_fails_when_user_md_is_missing(self):
        self.user_md.unlink()
        result = self.run_preflight()
        self.assertEqual("failed", result["status"])
        self.assertIn("no identity file", result["reason"])

    def test_fails_when_user_md_omits_the_location(self):
        # Previously only `cluster:` was required, so a partial identity passed and
        # left nothing to compare the kubeconfig against.
        self.user_md.write_text(
            USER_MD.replace(f"- location: {LOCATION}\n", ""), encoding="utf-8"
        )
        result = self.run_preflight()
        self.assertEqual("failed", result["status"])
        self.assertIn("incomplete", result["reason"])
        self.assertIn("location", result["evidence"])

    def test_fails_when_the_kubeconfig_is_missing(self):
        self.kubeconfig.unlink()
        result = self.run_preflight()
        self.assertEqual("failed", result["status"])
        self.assertIn("not pinned", result["reason"])

    def test_fails_when_the_kubeconfig_is_empty(self):
        self.kubeconfig.write_text("", encoding="utf-8")
        self.assertEqual("failed", self.run_preflight()["status"])

    def test_fails_when_the_cluster_is_unreachable(self):
        result = self.run_preflight(FAKE_UNREACHABLE="1")
        self.assertEqual("failed", result["status"])
        self.assertIn("Cannot reach", result["reason"])
        self.assertIn("i/o timeout", result["evidence"])

    def test_fails_when_kubectl_is_absent(self):
        (self.bin / "kubectl").unlink()
        minimal = f"{self.bin}:/usr/bin:/bin"
        if shutil.which("kubectl", path=minimal):
            self.skipTest("a real kubectl is installed on the minimal PATH")
        result = self.run_preflight(PATH=minimal)
        self.assertEqual("failed", result["status"])
        self.assertIn("kubectl is not available", result["reason"])

    # ---- Output contract -----------------------------------------------------

    def test_human_output_names_the_mismatch(self):
        self.write_kubeconfig(f"gke_{PROJECT}_{LOCATION}_someone-elses-cluster")
        proc = subprocess.run(
            ["bash", str(SCRIPT)],
            capture_output=True, text=True, timeout=60,
            env={"PATH": f"{self.bin}:{os.environ.get('PATH', '')}", "HERMES_HOME": str(self.home)},
        )
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("PREFLIGHT: FAILED", proc.stdout)
        self.assertIn("someone-elses-cluster", proc.stdout)


if __name__ == "__main__":
    unittest.main()
