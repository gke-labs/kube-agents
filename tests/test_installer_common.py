"""Unit tests for scripts/installer/installer_common.sh helpers.

Covers the Terraform-state cluster probe (a managed-mode cluster entry reads
as "ours", a data-mode entry from an existing-cluster install does not, and
unparseable or unreadable state fails safe), the comma-or-space splitting
behind --custom-roles, and the API_SERVER_KEY guard in the tfvars generator.
"""

import atexit
import base64
import datetime
import functools
import json
import os
import pathlib
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unittest

import yaml

from tests.testing.common import (
    NOTES_PROBE_TEMPLATE,
    chart_with_notes_probe,
    create_minimal_tools_bin,
    get_isolated_test_env,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"
_GKE_DNS_ENDPOINT = _REPO_ROOT / "scripts" / "installer" / "gke_dns_endpoint.sh"

_BASH_BIN = shutil.which("bash") or "/bin/bash"
_ENV_BASH_SHEBANG = "#!/usr/bin/env bash\n"
# Linux's BINPRM_BUF_SIZE caps shebang lines at 128 bytes; stay well under it.
_SHEBANG_PATH_MAX_LEN = 100
_BASH_SHEBANG = (
    f"#!{_BASH_BIN}\n"
    if len(_BASH_BIN) <= _SHEBANG_PATH_MAX_LEN and not any(c.isspace() for c in _BASH_BIN)
    else _ENV_BASH_SHEBANG
)
_WORKER_DIR_PREFIX = "kube-agents-bash-worker-"
_WORKER_READY_LINE = "READY"
_WORKER_DONE_PREFIX = "DONE "
_WORKER_REQ_FILENAME = "req.sh"
_WORKER_OUT_FILENAME = "out"
_WORKER_ERR_FILENAME = "err"
_WORKER_STARTUP_ERR_FILENAME = "startup.err"
_WORKER_VARS_BEFORE_FILENAME = "vars_before"
_WORKER_VARS_AFTER_FILENAME = "vars_after"
_WORKER_VARS_RO_FILENAME = "vars_ro"
_WORKER_START_TIMEOUT_SECONDS = 30.0
_WORKER_CALL_TIMEOUT_SECONDS = 60.0
_WORKER_CLOSE_GRACE_SECONDS = 2.0
_WORKER_TERM_GRACE_SECONDS = 2.0
_WORKER_READ_CHUNK_BYTES = 4096
_WORKER_DONE_FIELDS = 2
_WORKER_INLINE_STATE_MAX_BYTES = 32768
_ENV_STUB_USAGE_EXIT = 125
_WORKER_DEFAULT_PREFIX = "DEFAULT_"
_WORKER_PATH_VAR = "PATH"
_WORKER_FN_STUB_BINS = frozenset({"gcloud", "kubectl", "helm"})
_BASH_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_READONLY_VAR_RE = re.compile(
    r"^(?:declare\s+-[a-zA-Z]*r[a-zA-Z]*|readonly(?:\s+-[a-zA-Z]+)*)\s+([A-Za-z_][A-Za-z0-9_]*)(?:=|$)"
)
_BASH_SPECIAL_VARS = frozenset(
    {
        "PWD",
        "OLDPWD",
        "SHLVL",
        "_",
        "UID",
        "EUID",
        "PPID",
        "BASHOPTS",
        "SHELLOPTS",
        "BASHPID",
        "RANDOM",
        "SECONDS",
        "LINENO",
        "IFS",
        "BASH_ENV",
        "ENV",
        "CDPATH",
        "__ka_common",
        "__ka_dir",
        "__ka_seq",
        "__ka_req",
        "KUBE_AGENTS_INSTALL_DEFAULTS",
    }
)
# Bash 3.2-compatible persistent worker loop: sources installer_common.sh once
# under `set -u`, then runs each test request inside a plain `( ... )` subshell
# (never on the left of `||`, which would suppress `set -e` and ERR traps inside
# the subshell) with stdin from /dev/null and stdout/stderr redirected to per-call
# regular files so large outputs never block a pipe buffer.
_WORKER_SCRIPT = (
    '__ka_common="$1"\n'
    '__ka_dir="$2"\n'
    "shift 2\n"
    f'compgen -v >"${{__ka_dir}}/{_WORKER_VARS_BEFORE_FILENAME}"\n'
    "set -u\n"
    f'if ! . "$__ka_common" >/dev/null 2>"${{__ka_dir}}/{_WORKER_STARTUP_ERR_FILENAME}"; then\n'
    "  exit 1\n"
    "fi\n"
    "set +u\n"
    "unset __ka_common\n"
    f'compgen -v >"${{__ka_dir}}/{_WORKER_VARS_AFTER_FILENAME}"\n'
    f'readonly -p >"${{__ka_dir}}/{_WORKER_VARS_RO_FILENAME}"\n'
    # Every python3 invocation in installer_common.sh uses stdlib modules only;
    # skipping user/site-packages startup via -sS trims per-call interpreter cost
    # while `command python3` still honours PATH stubs (e.g. python_noise tests).
    # Uses ${1+"$@"} for bash 3.2 `set -u` safety when called with zero args.
    # A test asserting that `python3` is absent from PATH must `unset -f python3`
    # or run via fresh subprocess.run.
    'python3() { command python3 -sS ${1+"$@"}; }\n'
    f"printf '{_WORKER_READY_LINE}\\n'\n"
    "while IFS= read -r __ka_seq; do\n"
    "  (\n"
    f'    __ka_req="${{__ka_dir}}/{_WORKER_REQ_FILENAME}"\n'
    "    unset __ka_dir __ka_seq\n"
    '    . "$__ka_req"\n'
    f'  ) </dev/null >"${{__ka_dir}}/{_WORKER_OUT_FILENAME}" 2>"${{__ka_dir}}/{_WORKER_ERR_FILENAME}"\n'
    f"  printf '{_WORKER_DONE_PREFIX}%s %s\\n' \"$__ka_seq\" \"$?\"\n"
    "done\n"
)


def _stub_executable_text(content):
    """Replace `#!/usr/bin/env bash` with the resolved bash path when safe.

    Avoids an extra `/usr/bin/env` exec per stub call while still invoking the
    exact `bash` first on PATH (including macOS bash-floor CI's bash 3.2).
    """
    if content.startswith(_ENV_BASH_SHEBANG):
        return _BASH_SHEBANG + content[len(_ENV_BASH_SHEBANG):]
    return content


def _bash_stub_function(name, script_body):
    """Wrap a bash stub body in a subshell-bodied shell function.

    Resets shell options and ERR trap inside the subshell so the stub matches a
    standalone `#!/usr/bin/env bash` script even when the caller enabled
    `set -u`, `set -e`, `set -E`, `set -f`, or `pipefail`. Leaves `body`
    unindented so heredoc terminators remain at column 0.
    """
    body = script_body
    if body.startswith(_ENV_BASH_SHEBANG):
        body = body[len(_ENV_BASH_SHEBANG):]
    if body and not body.endswith("\n"):
        body += "\n"
    return (
        f"{name}() (\n"
        "  set +euEf\n"
        "  set +o pipefail\n"
        "  trap - ERR\n"
        "  IFS=$' \\t\\n'\n"
        f"{body}"
        ")\n"
    )


def _env_stub_function(log_argv=False):
    """Build a POSIX/BSD-faithful `env` shell-function stub.

    Parses options (`-u VAR`, `--`) strictly before any `NAME=VALUE` operand,
    then valid identifier `NAME=VALUE` assignments, then dispatches to `"$@"`,
    exiting `_ENV_STUB_USAGE_EXIT` (125) on malformed usage, unknown flags,
    options after assignments, invalid assignment names, or missing command.
    """
    rc = _ENV_STUB_USAGE_EXIT
    log_line = 'echo "ENV-ARGV:$*" >>"$SCOPE_PROBE_LOG"\n' if log_argv else ""
    body = (
        f"{log_line}"
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in\n'
        "    -u)\n"
        f"      [ $# -ge 2 ] || exit {rc}\n"
        f'      case "$2" in "" | [0-9]* | *[!A-Za-z0-9_]*) exit {rc} ;; esac\n'
        f'      unset "$2" || exit {rc}\n'
        "      shift 2\n"
        "      ;;\n"
        "    --)\n"
        "      shift\n"
        "      break\n"
        "      ;;\n"
        f"    -*) exit {rc} ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in\n'
        "    *=*)\n"
        '      __k="${1%%=*}"\n'
        f'      case "$__k" in "" | [0-9]* | *[!A-Za-z0-9_]*) exit {rc} ;; esac\n'
        f'      export "${{__k}}=${{1#*=}}" || exit {rc}\n'
        "      shift\n"
        "      ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        f"[ $# -gt 0 ] || exit {rc}\n"
        f'case "$1" in -*) exit {rc} ;; esac\n'
        '"$@"\n'
    )
    return _bash_stub_function("env", body)


def _drain_stdout_eof(proc, timeout_seconds):
    """Wait up to `timeout_seconds` for `proc.stdout` to hit EOF without reaping `proc`."""
    if proc.stdout is None or proc.stdout.closed:
        return
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            chunk = os.read(fd, _WORKER_READ_CHUNK_BYTES)
        except OSError:
            return
        if not chunk:
            return


def _killpg_quiet(pgid, sig):
    """Send `sig` to process group `pgid`, ignoring exited/zombie-only groups.

    Linux raises ProcessLookupError (ESRCH) once a group is gone, while Darwin
    raises PermissionError (EPERM) when only the unreaped zombie leader remains.
    """
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _terminate_proc_group(proc, grace_seconds):
    """Terminate and reap a session-leader child process and all its descendants.

    Always sends SIGKILL to the process group before reaping `proc` so `proc.pid`
    pins the PGID until every SIGTERM-ignoring or detached descendant is gone.
    """
    if proc.returncode is not None:
        return
    try:
        _killpg_quiet(proc.pid, signal.SIGTERM)
        _drain_stdout_eof(proc, grace_seconds)
        _killpg_quiet(proc.pid, signal.SIGKILL)
    finally:
        try:
            proc.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            pass


class _InstallerCommonBashWorker:
    """Persistent bash worker that sources installer_common.sh once and runs
    each test snippet inside an isolated `( ... )` subshell."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._dir = None
        self._base_env = None
        self._reserved_vars = frozenset()
        self._seq = 0
        self._buf = bytearray()

    def _ensure_started(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        if self._proc is not None:
            self._kill_and_reset()
        worker_dir = pathlib.Path(tempfile.mkdtemp(prefix=_WORKER_DIR_PREFIX))
        base_env = get_isolated_test_env()
        try:
            proc = subprocess.Popen(
                ["bash", "-c", _WORKER_SCRIPT, "bash", str(_INSTALLER_COMMON), str(worker_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=base_env,
                cwd=str(_REPO_ROOT),
                start_new_session=True,
            )
        except Exception:
            shutil.rmtree(worker_dir, ignore_errors=True)
            raise
        self._proc = proc
        self._dir = worker_dir
        self._base_env = base_env
        self._buf.clear()
        ready = self._read_line(_WORKER_START_TIMEOUT_SECONDS)
        if ready != _WORKER_READY_LINE:
            try:
                _terminate_proc_group(self._proc, _WORKER_TERM_GRACE_SECONDS)
                startup_err_path = worker_dir / _WORKER_STARTUP_ERR_FILENAME
                startup_err = (
                    startup_err_path.read_text(encoding="utf-8", errors="replace")
                    if startup_err_path.exists()
                    else ""
                )
            finally:
                self._cleanup_after_exit()
            raise RuntimeError(
                f"installer_common.sh bash worker failed to start (ready={ready!r}): {startup_err}"
            )
        try:
            before = set((worker_dir / _WORKER_VARS_BEFORE_FILENAME).read_text().splitlines())
            after = set((worker_dir / _WORKER_VARS_AFTER_FILENAME).read_text().splitlines())
            ro_vars = {
                m.group(1)
                for line in (worker_dir / _WORKER_VARS_RO_FILENAME).read_text().splitlines()
                if (m := _READONLY_VAR_RE.match(line))
            }
        except Exception:
            self._kill_and_reset()
            raise
        self._reserved_vars = frozenset((after - before) | ro_vars | _BASH_SPECIAL_VARS)

    def _read_line(self, timeout):
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[:nl]).decode("utf-8", errors="replace")
                del self._buf[: nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(fd, _WORKER_READ_CHUNK_BYTES)
            if not chunk:
                return ""
            self._buf.extend(chunk)

    def _env_diff(self, target_env):
        removed = [k for k in self._base_env if k not in target_env]
        changed = {k: v for k, v in target_env.items() if self._base_env.get(k) != v}
        for key in removed:
            if not _BASH_IDENT_RE.match(key) or key in self._reserved_vars or key.startswith(_WORKER_DEFAULT_PREFIX):
                return None
        for key, val in changed.items():
            if (
                not _BASH_IDENT_RE.match(key)
                or key in self._reserved_vars
                or key.startswith(_WORKER_DEFAULT_PREFIX)
                or "\x00" in val
            ):
                return None
        return removed, changed

    def _run_fresh(self, body, target_env, target_cwd, args, timeout):
        cmd = ["bash", "-c", f'source "{_INSTALLER_COMMON}"\n{body}']
        if args:
            cmd.extend(["_", *args])
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=target_env,
            cwd=target_cwd,
            timeout=timeout,
        )

    def run(self, body, env=None, cwd=None, args=(), timeout=_WORKER_CALL_TIMEOUT_SECONDS):
        target_env = get_isolated_test_env() if env is None else env
        target_cwd = str(_REPO_ROOT) if cwd is None else str(cwd)
        with self._lock:
            self._ensure_started()
            diff = self._env_diff(target_env)
            if diff is None:
                return self._run_fresh(body, target_env, target_cwd, args, timeout)
            removed, changed = diff
            preamble = ["unset __ka_req"]
            if removed:
                preamble.append("unset " + " ".join(removed))
            for key, val in changed.items():
                preamble.append(f"export {key}={shlex.quote(val)}")
            if _WORKER_PATH_VAR in changed:
                preamble.append("hash -r")
            if target_cwd != str(_REPO_ROOT):
                preamble.append(f"CDPATH= cd -- {shlex.quote(target_cwd)} || exit 1")
            if args:
                preamble.append("set -- " + " ".join(shlex.quote(a) for a in args))
            preamble.append(body)
            req_text = "\n".join(preamble)
            if not req_text.endswith("\n"):
                req_text += "\n"
            req_path = self._dir / _WORKER_REQ_FILENAME
            out_path = self._dir / _WORKER_OUT_FILENAME
            err_path = self._dir / _WORKER_ERR_FILENAME
            req_path.write_text(req_text)
            self._seq += 1
            expected_seq = str(self._seq)
            try:
                self._proc.stdin.write(f"{expected_seq}\n".encode("ascii"))
                self._proc.stdin.flush()
            except OSError:
                self._kill_and_reset()
                raise
            line = self._read_line(timeout)
            if line is None:
                try:
                    _terminate_proc_group(self._proc, _WORKER_TERM_GRACE_SECONDS)
                    out_text = (
                        out_path.read_text(encoding="utf-8", errors="replace")
                        if out_path.exists()
                        else ""
                    )
                    err_text = (
                        err_path.read_text(encoding="utf-8", errors="replace")
                        if err_path.exists()
                        else ""
                    )
                finally:
                    self._cleanup_after_exit()
                raise subprocess.TimeoutExpired(
                    cmd=["bash", "-c", body], timeout=timeout, output=out_text, stderr=err_text
                )
            if not line.startswith(_WORKER_DONE_PREFIX):
                self._kill_and_reset()
                raise RuntimeError(f"installer_common.sh bash worker protocol error: {line!r}")
            parts = line[len(_WORKER_DONE_PREFIX):].split()
            if len(parts) != _WORKER_DONE_FIELDS or parts[0] != expected_seq:
                self._kill_and_reset()
                raise RuntimeError(
                    f"installer_common.sh bash worker sequence mismatch: got {line!r}, expected seq {expected_seq}"
                )
            rc = int(parts[1])
            out_text = out_path.read_text() if out_path.exists() else ""
            err_text = err_path.read_text() if err_path.exists() else ""
            return subprocess.CompletedProcess(
                args=["bash", "-c", body],
                returncode=rc,
                stdout=out_text,
                stderr=err_text,
            )

    def _cleanup_after_exit(self):
        if self._proc is not None:
            for stream in (self._proc.stdin, self._proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self._proc = None
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
        self._buf.clear()

    def _kill_and_reset(self):
        try:
            if self._proc is not None:
                _terminate_proc_group(self._proc, _WORKER_TERM_GRACE_SECONDS)
        finally:
            self._cleanup_after_exit()

    def close(self):
        with self._lock:
            try:
                if self._proc is not None:
                    if self._proc.stdin is not None:
                        try:
                            self._proc.stdin.close()
                        except OSError:
                            pass
                    # Wait for the worker to exit on stdin EOF without reaping yet,
                    # then SIGKILL its PGID before proc.wait() frees the PID so any
                    # detached or SIGTERM-ignoring descendants cannot outlive close().
                    try:
                        _drain_stdout_eof(self._proc, _WORKER_CLOSE_GRACE_SECONDS)
                        if self._proc.returncode is None:
                            _killpg_quiet(self._proc.pid, signal.SIGKILL)
                    finally:
                        if self._proc.returncode is None:
                            try:
                                self._proc.wait(timeout=_WORKER_TERM_GRACE_SECONDS)
                            except subprocess.TimeoutExpired:
                                pass
            finally:
                self._cleanup_after_exit()


_INSTALLER_WORKER = _InstallerCommonBashWorker()


def _close_bash_worker():
    _INSTALLER_WORKER.close()


atexit.register(_close_bash_worker)


def tearDownModule():
    _close_bash_worker()

# The two ERR-trap tests below are real only on a bash that runs an inherited
# ERR trap inside a `$(...)` whose failure the caller handles: bash 3.2 does,
# bash 4.4 and 5.x do not (measured), so on the latter they pass with or
# without the guard. They skip there rather than read as coverage; the
# source-shape test in ToleratedProbesClearErrTrapTest is the regression
# guard on every bash.
# The trap writes to stderr: the substitution's stdout is the value being
# captured, so a trap that echoed there would be swallowed with it.
_INHERITED_TRAP_PROBE = (
    "set -E; trap 'echo FIRED >&2' ERR; "
    "probe() { if ! x=$(false); then :; fi; }; probe"
)


@functools.lru_cache(maxsize=1)
def _bash_runs_inherited_err_trap_in_substitution():
    proc = subprocess.run(["bash", "-c", _INHERITED_TRAP_PROBE], capture_output=True, text=True)
    return "FIRED" in proc.stderr


_SKIP_UNLESS_TRAP_FIRES = (
    "this bash does not run an inherited ERR trap inside a $(...) the caller "
    "handles, so the guard cannot be seen missing here; "
    "ToleratedProbesClearErrTrapTest pins it by shape"
)

# The front doors (install.sh's source_provisioning_helpers and Day-2 menu,
# upgrade.sh's and uninstall.sh's main) source installer_common.sh from inside
# a function. SourcedFromAFunctionTest runs that shape under every bash a
# developer here may run the front doors with: the one on PATH, and macOS's
# /bin/bash 3.2 when it is a different binary.
_MACOS_SYSTEM_BASH = pathlib.Path("/bin/bash")


def _bashes_here():
    bashes = ["bash"]
    on_path = shutil.which("bash")
    if _MACOS_SYSTEM_BASH.exists() and (on_path is None or not _MACOS_SYSTEM_BASH.samefile(on_path)):
        bashes.append(str(_MACOS_SYSTEM_BASH))
    return bashes


# installer_common.sh's contract: the caller defines the print helpers.
_PRINT_STUBS = """
print_info() { :; }
print_success() { :; }
print_warning() { :; }
print_error() { echo "ERROR: $*" >&2; }
"""


def _state_doc(resources):
    return json.dumps({"version": 4, "resources": resources})


def _cluster_instance(name="test-cluster", location="us-central1", project="test-project"):
    return {"attributes": {
        "id": f"projects/{project}/locations/{location}/clusters/{name}",
        "name": name, "location": location, "project": project,
    }}


# The coordinates _run exports: PROJECT_ID=test-project, REGION=us-central1,
# CLUSTER_NAME=test-cluster.
MANAGED_CLUSTER_STATE = _state_doc(
    [{"mode": "managed", "type": "google_container_cluster", "name": "standard",
      "instances": [_cluster_instance()]}]
)
DATA_MODE_STATE = _state_doc(
    [{"mode": "data", "type": "google_container_cluster", "name": "existing",
      "instances": [_cluster_instance()]}]
)
# What an apply that died before the create finished leaves behind (#1296).
EMPTY_INSTANCES_STATE = _state_doc(
    [{"mode": "managed", "type": "google_container_cluster", "name": "standard",
      "instances": []}]
)
OTHER_CLUSTER_STATE = _state_doc(
    [{"mode": "managed", "type": "google_container_cluster", "name": "standard",
      "instances": [_cluster_instance(name="some-other-cluster")]}]
)


# The composition's own cert-manager release, as an apply that got past it
# records it: a root-module managed entry with an instance.
CERT_MANAGER_RELEASE_STATE = _state_doc(
    [{"mode": "managed", "type": "helm_release", "name": "cert_manager",
      "instances": [{"index_key": 0, "attributes": {"id": "cert-manager", "name": "cert-manager"}}]}]
)

# A kubectl that finds a cert-manager Deployment on this install's cluster.
_CERT_MANAGER_PRESENT_KUBECTL = (
    "#!/usr/bin/env bash\n"
    'case "$*" in\n'
    '  *"get deployment cert-manager"*) exit 0 ;;\n'
    '  *"current-context"*) echo "gke_test-project_us-central1_test-cluster"; exit 0 ;;\n'
    "esac\n"
    "exit 1\n"
)

# A kubectl whose current-context points at some other cluster; the cert-manager
# probe and credential recovery must not touch it.
_CERT_MANAGER_OTHER_CONTEXT_KUBECTL = (
    "#!/usr/bin/env bash\n"
    'case "$*" in\n'
    '  *"get deployment cert-manager"*) exit 0 ;;\n'
    '  *"current-context"*) echo "some-other-context"; exit 0 ;;\n'
    "esac\n"
    "exit 1\n"
)


def _service_account_state(*account_ids):
    return _state_doc([
        {"mode": "managed", "type": "google_service_account", "name": "agent",
         "instances": [{"attributes": {"account_id": account_id}}]}
        for account_id in account_ids
    ])


def _autopilot_describe_stub(version="1.31.5-gke.1023000"):
    """A `clusters describe` stub for an Autopilot cluster.

    The generator asks twice on this path — autopilot.enabled first, then
    currentMasterVersion for the gVisor floor (plus the NetworkPolicy probe
    when WEB_CONSOLE_ENABLED and ACCEPT_NO_NETWORK_POLICY are both set) — so
    the stub answers on the --format it is given. An empty `version` stands
    for a version that could not be read.
    """
    return (
        'case "$*" in\n'
        f"  *currentMasterVersion*) printf '{version}\\n' ;;\n"
        '  *datapathProvider*) printf "RUNNING,ADVANCED_DATAPATH,False\\n" ;;\n'
        "  *) printf 'True\\n' ;;\n"
        "esac\n"
        "exit 0"
    )


class InstallerCommonTest(unittest.TestCase):
    def _run(
        self,
        script,
        gcloud_stdout=None,
        gcloud_exit=0,
        env=None,
        kubectl_script=None,
        describe_stub='echo "ERROR: (gcloud.container.clusters.describe) NOT_FOUND" >&2; exit 1',
        kms_versions="",
        sa_describe_stub="exit 1",
        sa_list_stub="exit 1",
        gcloud_stderr=None,
        gcloud_extra_cases="",
        get_credentials_stub=None,
    ):
        """Source installer_common.sh with print stubs and run `script`.

        Stubs `gcloud` and `kubectl` as subshell-bodied bash functions in the
        fast path, falling back to executables on PATH when `env` overrides
        `PATH`, `kubectl_script` uses a non-`#!/usr/bin/env bash` shebang, or
        `gcloud_stdout` exceeds `_WORKER_INLINE_STATE_MAX_BYTES`. The `gcloud`
        stub prints `gcloud_stdout` (when given) and exits `gcloud_exit` for
        `storage cat` calls on the state object; `clusters describe` runs
        `describe_stub` (default: exit 1, meaning the cluster does not exist).

        `gcloud_extra_cases` is spliced in ahead of those arms, for a caller
        that needs to answer a subcommand none of them match — `get-credentials`
        and its `--help` probe, which fall through to the state read otherwise.
        """
        # A failing `storage cat` with no stderr of its own reads as "absent":
        # that is what every pre-existing caller meant by gcloud_exit=1, and
        # the one test about an unreadable state passes a 5xx message instead.
        if gcloud_stderr is None:
            gcloud_stderr = (
                "ERROR: (gcloud.storage.cat) The following URLs matched no objects or files"
                if gcloud_exit else ""
            )
        get_cred_case = (
            f'  *"clusters get-credentials"*) {get_credentials_stub} ;;\n'
            if get_credentials_stub
            else ""
        )
        overrides = {
            "PROJECT_ID": "test-project",
            "CLUSTER_NAME": "test-cluster",
            "REGION": "us-central1",
            # The generator reads both as ${VAR:-}, so empty is unset;
            # a developer's exported memory mode must not steer a test.
            "MEMORY": "",
            "MEMORY_PROVIDER": "",
            # Same reasoning, and the same ${VAR:-} read in
            # write_tfvars_from_state. get_isolated_test_env already strips CI
            # variables and SEEDED_INSTALLER_ENV_KEYS, and these blanks also
            # insulate non-seeded keys (MEMORY, SCOPED_SA_POOL_MAX_ACCOUNTS,
            # PLATFORM_AGENT_STORAGE_SIZE, PLATFORM_AGENT_SIZING_PROFILE) and
            # guard the seeded ones defensively so a shell export never steers
            # a case. Blanking is "unset" here: `:-` takes the default for an
            # empty value as well as an absent one.
            "ENABLE_DRIFT_DETECTOR": "",
            # Same again for the scoped pool's two keys, read as
            # ${VAR:-} and refused (rc=1, no tfvars) on a malformed
            # value: a shell exporting SCOPED_SA_POOL_MAX_ACCOUNTS=0
            # would otherwise fail every generator case that does not
            # set them, and SCOPED_SA_POOL_ENABLED=true would arm the
            # pool in every file the cases read.
            "SCOPED_SA_POOL_ENABLED": "",
            "SCOPED_SA_POOL_MAX_ACCOUNTS": "",
            "WEB_CONSOLE_ENABLED": "",
            "ACCEPT_NO_NETWORK_POLICY": "",
            # And the data volume size and sizing profile, refused when malformed.
            "PLATFORM_AGENT_STORAGE_SIZE": "",
            "PLATFORM_AGENT_SIZING_PROFILE": "",
            "CHAT_PROJECT_ID": "",
            "CHAT_MANAGE_PROJECT": "",
            **(env or {}),
        }
        use_fn_stubs = (
            (kubectl_script is None or kubectl_script.startswith(_ENV_BASH_SHEBANG))
            and _WORKER_PATH_VAR not in (env or {})
        )
        if use_fn_stubs and (gcloud_stdout is None or len(gcloud_stdout) <= _WORKER_INLINE_STATE_MAX_BYTES):
            state_emit = "" if gcloud_stdout is None else f"printf '%s' {shlex.quote(gcloud_stdout)}\n"
            gcloud_body = (
                'case "$*" in\n'
                f"{gcloud_extra_cases}"
                f'  *"clusters describe"*) {describe_stub} ;;\n'
                f"{get_cred_case}"
                f'  *"keys versions list"*) printf \'%s\' {shlex.quote(kms_versions)}; exit 0 ;;\n'
                f'  *"service-accounts describe"*) {sa_describe_stub} ;;\n'
                f'  *"service-accounts list"*) {sa_list_stub} ;;\n'
                "esac\n"
                f"printf '%s' {shlex.quote(gcloud_stderr)} >&2\n"
                f"{state_emit}"
                f"exit {gcloud_exit}\n"
            )
            stubs = (
                _bash_stub_function("gcloud", gcloud_body)
                + _bash_stub_function("kubectl", kubectl_script or "exit 1\n")
            )
            full_env = get_isolated_test_env(overrides=overrides)
            return _INSTALLER_WORKER.run(f"set -u\n{_PRINT_STUBS}\n{stubs}{script}", env=full_env)
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            state_file = pathlib.Path(tmp) / "default.tfstate"
            if gcloud_stdout is not None:
                state_file.write_text(gcloud_stdout)
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(
                f"{_BASH_SHEBANG}"
                'case "$*" in\n'
                f"{gcloud_extra_cases}"
                f'  *"clusters describe"*) {describe_stub} ;;\n'
                f"{get_cred_case}"
                f'  *"keys versions list"*) printf \'%s\' {shlex.quote(kms_versions)}; exit 0 ;;\n'
                f'  *"service-accounts describe"*) {sa_describe_stub} ;;\n'
                f'  *"service-accounts list"*) {sa_list_stub} ;;\n'
                "esac\n"
                f"printf '%s' {shlex.quote(gcloud_stderr)} >&2\n"
                f"[ -f {shlex.quote(str(state_file))} ] && cat {shlex.quote(str(state_file))}\n"
                f"exit {gcloud_exit}\n"
            )

            gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
            # Hermetic kubectl: the generator recovers credentials from the
            # live Secret when it can, and a developer's real kube context
            # must never answer a unit test.
            kubectl = bin_dir / "kubectl"
            kubectl.write_text(_stub_executable_text(kubectl_script or f"{_BASH_SHEBANG}exit 1\n"))
            kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
            full_env = get_isolated_test_env(overrides=overrides, bin_dir=str(bin_dir))
            return _INSTALLER_WORKER.run(f"set -u\n{_PRINT_STUBS}\n{script}", env=full_env)

    # ── tf_state_has_cluster: the create_cluster re-run probe ────────────────

    def test_managed_cluster_entry_reads_as_ours(self):
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout=MANAGED_CLUSTER_STATE,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_data_mode_entry_is_not_ours(self):
        # An existing-cluster install records a data-mode entry in the same
        # state; reading it as "ours" would flip create_cluster back to true
        # on re-run and plan a second cluster over the real one.
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout=DATA_MODE_STATE,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_managed_entry_with_no_instances_is_not_ours(self):
        # An apply that died before the create finished leaves a managed entry
        # that manages nothing; reading it as ours planned a create over the
        # live cluster on the retry (#1296).
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout=EMPTY_INSTANCES_STATE,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_managed_entry_for_another_cluster_is_not_ours(self):
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout=OTHER_CLUSTER_STATE,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_unparseable_state_fails_safe(self):
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout="this is not JSON {",
        )
        self.assertNotIn("rc=0", proc.stdout, proc.stderr)

    def test_unreadable_state_fails_safe(self):
        proc = self._run(
            'tf_state_has_cluster; echo "rc=$?"',
            gcloud_stdout=None,
            gcloud_exit=1,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_missing_state_does_not_fire_err_trap(self):
        # Under `set -E` (errtrace) with an ERR trap installed (as in install.sh / upgrade.sh),
        # an absent state object must not trigger the ERR trap inside the $(...) subshell.
        # On Bash 3.2 (macOS default), the subshell inherits the ERR trap and fires unless
        # explicitly cleared with `trap - ERR`.
        script = (
            "set -E\n"
            "trap 'echo \"ERR_TRAP_FIRED\" >&2' ERR\n"
            "tf_state_has_cluster || true\n"
            'tag="$(tf_state_image_tag)"\n'
            'echo "done"\n'
        )
        proc = self._run(
            script,
            gcloud_stdout=None,
            gcloud_exit=1,
        )
        self.assertIn("done", proc.stdout, proc.stderr)
        self.assertNotIn("ERR_TRAP_FIRED", proc.stderr)

    def test_missing_deployment_does_not_fire_err_trap(self):
        # running_image_tag's kubectl probe: no Deployment to read (a first
        # install, or a context that cannot reach the cluster) is an empty
        # answer the caller handles, not an abort. Same mechanism as above:
        # inside the $(...) the probe is a bare failing command, so without
        # `trap - ERR` in the substitution bash 3.2 fires the inherited trap
        # there (#1798). The default kubectl stub exits 1.
        if not _bash_runs_inherited_err_trap_in_substitution():
            self.skipTest(_SKIP_UNLESS_TRAP_FIRES)
        script = (
            "set -E\n"
            "trap 'echo \"ERR_TRAP_FIRED\" >&2' ERR\n"
            'tag="$(running_image_tag kubeagents-system)"\n'
            'echo "tag=[$tag] done"\n'
        )
        proc = self._run(script)
        self.assertIn("tag=[] done", proc.stdout, proc.stderr)
        self.assertNotIn("ERR_TRAP_FIRED", proc.stderr)

    # ── tf_state_manages_resource: whose release is this? ────────────────────

    def test_managed_root_resource_with_an_instance_is_ours(self):
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_stdout=CERT_MANAGER_RELEASE_STATE,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_managed_resource_without_instances_is_not_ours(self):
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_stdout=_state_doc([{"mode": "managed", "type": "helm_release",
                                       "name": "cert_manager", "instances": []}]),
        )
        self.assertIn("rc=1\n", proc.stdout, proc.stderr)

    def test_a_module_resource_of_the_same_name_is_not_the_root_one(self):
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_stdout=_state_doc([{"module": "module.other", "mode": "managed",
                                       "type": "helm_release", "name": "cert_manager",
                                       "instances": [{"attributes": {"id": "cert-manager"}}]}]),
        )
        self.assertIn("rc=1\n", proc.stdout, proc.stderr)

    def test_a_different_resource_name_is_not_ours(self):
        proc = self._run(
            'tf_state_manages_resource helm_release kube_agents; echo "rc=$?"',
            gcloud_stdout=CERT_MANAGER_RELEASE_STATE,
        )
        self.assertIn("rc=1\n", proc.stdout, proc.stderr)

    def test_absent_state_manages_nothing(self):
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_exit=1,
        )
        self.assertIn("rc=1\n", proc.stdout, proc.stderr)

    def test_unreadable_state_is_reported_as_unreadable_not_as_not_ours(self):
        # "Not ours" is the destructive direction for both callers, so a
        # state that could not be read must not read as it.
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_exit=1,
            gcloud_stderr="ERROR: (gcloud.storage.cat) HTTPError 503: Service Unavailable",
        )
        self.assertIn("rc=2\n", proc.stdout, proc.stderr)

    def test_unparseable_state_is_reported_as_unreadable(self):
        proc = self._run(
            'tf_state_manages_resource helm_release cert_manager; echo "rc=$?"',
            gcloud_stdout="this is not JSON {",
        )
        self.assertIn("rc=2\n", proc.stdout, proc.stderr)

    # ── the drift keys: written only when on, and both together ─────────────

    def _drift_tfvars(self, **env):
        """_tfvars under these keys, with a credential and an existing cluster.

        API_SERVER_KEY because the generator refuses to write without one, and
        the Autopilot describe stub because the default says the cluster does
        not exist, which writes a different file.
        """
        return self._tfvars(
            {"API_SERVER_KEY": "k", **env},
            describe_stub=_autopilot_describe_stub(),
        )

    def test_tfvars_writes_both_drift_keys_when_the_detector_is_on(self):
        """The ingress and the consumer travel together, on every truthy
        spelling install.env accepts.

        The composition's values-output precondition refuses
        enable_drift_detector without enable_drift_pubsub, so one key here has
        to produce both. The spellings are the point of the loop: every other
        boolean in this generator reaches is_truthy through hcl_bool, and a
        compare against the lowercase literal would read
        ENABLE_DRIFT_DETECTOR=True as off and provision nothing at all, which
        is the outcome with no error and nothing to observe afterwards.
        """
        for value in ("true", "True", "TRUE", "yes", "y", "1", "on", " true "):
            with self.subTest(value=value):
                content = self._drift_tfvars(ENABLE_DRIFT_DETECTOR=value)
                self.assertIn("enable_drift_pubsub   = true", content)
                self.assertIn("enable_drift_detector = true", content)

    def test_tfvars_omits_the_drift_keys_when_the_detector_is_off(self):
        """Omitted rather than written false, which is this generator's one
        boolean exception, and the reason for it.

        enable_drift_pubsub is also reachable on its own as a TF_VAR_ line in
        install.env, and terraform.tfvars beats TF_VAR_. `enable_drift_pubsub
        = false` here would therefore override an install already running the
        audit-log ingress that way, and the next upgrade would destroy its
        sink, topic and subscription under -auto-approve.

        Every arm here is an explicit opt-out, because that is the only way to
        reach the off branch now that DEFAULT_ENABLE_DRIFT_DETECTOR is true.
        The companion below owns the arms that say nothing.
        """
        for value in ("false", "False", "no", "0", "off"):
            with self.subTest(value=value):
                content = self._drift_tfvars(ENABLE_DRIFT_DETECTOR=value)
                self.assertNotIn("enable_drift_pubsub", content)
                self.assertNotIn("enable_drift_detector", content)

    # ── the calendar-mode advice role: always written, off unless asked ──────

    def test_tfvars_writes_the_calendar_mode_advice_key_on_and_off(self):
        """ENABLE_CALENDAR_MODE_ADVICE reaches enable_calendar_mode_advice the
        way enable_gke_backup_plan does: always written, so the key absent from
        install.env reads false and a later apply deletes the role, and every
        truthy spelling install.env accepts turns it on.
        """
        for value in ("true", "True", "yes", "1", "on"):
            with self.subTest(value=value):
                content = self._drift_tfvars(ENABLE_CALENDAR_MODE_ADVICE=value)
                self.assertIn("enable_calendar_mode_advice = true", content)
        for value in ("false", "no", "0", "off", ""):
            with self.subTest(value=repr(value)):
                content = self._drift_tfvars(ENABLE_CALENDAR_MODE_ADVICE=value)
                self.assertIn("enable_calendar_mode_advice = false", content)
                self.assertNotIn("enable_calendar_mode_advice = true", content)

    def test_tfvars_writes_both_drift_keys_when_nobody_says_anything(self):
        """Saying nothing provisions the trio, which is what flipping
        DEFAULT_ENABLE_DRIFT_DETECTOR to true means and the one arm that
        proves the generator reads the default rather than a literal.

        Both arms are "unset" to the `${ENABLE_DRIFT_DETECTOR:-...}` the gate
        expands: `:-` takes the default for an empty value as well as an
        absent one, so an install.env carrying `ENABLE_DRIFT_DETECTOR=` gets
        the detector, not the off branch. The None arm only means "absent"
        because _run blanks ENABLE_DRIFT_DETECTOR in the isolated environment
        it builds; get_isolated_test_env copies the rest of os.environ
        through, so without that blank this arm would assert against whatever
        the developer's shell happened to export.

        This is also what an install predating the key gets: its install.env
        records no choice, so the next run of either front door reads the
        default here and provisions the sink, topic and subscription. That is
        the intended behaviour -- running an installer is the consent -- and
        this case is where it is pinned.
        """
        for value in ("", None):
            with self.subTest(value=value):
                env = {} if value is None else {"ENABLE_DRIFT_DETECTOR": value}
                content = self._drift_tfvars(**env)
                self.assertIn("enable_drift_pubsub   = true", content)
                self.assertIn("enable_drift_detector = true", content)

    def test_an_exported_value_survives_the_file_load_into_the_tfvars(self):
        """install.env is not this generator's only input, and no front door makes it one.

        install.sh's unrecorded-value guard tells the operator what upgrade.sh
        will do with a key their install.env does not record, so that sentence
        has to match this. `write_tfvars_from_state` reads
        ${ENABLE_DRIFT_DETECTOR:-...} out of the environment;
        `load_install_env` clears NAMESPACE and the seven scope keys before
        sourcing, and upgrade.sh clears PROJECT_ID, CLUSTER_NAME and REGION;
        ENABLE_DRIFT_DETECTOR is on neither list. So `ENABLE_DRIFT_DETECTOR=true
        ./upgrade.sh` over a file predating the key provisions the sink, topic
        and subscription -- on a front door with no guard on that route at all
        -- and the next upgrade from a shell without the export writes neither
        key and destroys them under -auto-approve.

        The scope key is the contrast, and the reason this is asserted as a
        pair: the clearing list is what decides, and a sentence claiming either
        key comes from the file alone is true of exactly one of them.

        Only load_install_env's half of that list is read here -- the body
        sources installer_common.sh and never runs upgrade.sh. The other half
        is pinned by test_upgrade_script.py's
        test_the_upgrade_clearing_list_is_the_three_coordinates, which is the
        one that fails if ENABLE_DRIFT_DETECTOR is ever added to it and the
        guard's sentence goes stale.
        """
        with tempfile.TemporaryDirectory() as tmp:
            install_env = pathlib.Path(tmp) / "install.env"
            install_env.write_text("PROJECT_ID=p\n")
            dest = pathlib.Path(tmp) / "terraform.tfvars"
            proc = self._run(
                f'load_install_env "{install_env}"; write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "ENABLE_DRIFT_DETECTOR": "true",
                    "SCOPE_PROJECTS": "exported-project",
                },
                describe_stub=_autopilot_describe_stub(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_drift_pubsub   = true", content)
            self.assertIn("enable_drift_detector = true", content)
            self.assertNotIn("exported-project", content)

    def test_tfvars_names_the_minter_key_to_adopt_and_to_share(self):
        """MINTER_ADOPT_KEY (an explicitly named unlabelled key) and MINTER_SHARED_KEY reach lifecycle.sh (#3504)."""
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "GITOPS_ORG": "o", "GITOPS_REPO": "r", "GITHUB_APP_ID": "7",
                     "KMS_KEYRING": "ring", "KMS_KEY": "key", "MINTER_ADOPT_KEY": "ring/key",
                     "MINTER_SHARED_KEY": "other-ring/other-key"},
                describe_stub=_autopilot_describe_stub(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('github_minter_adopt_unlabelled_kms_key = "ring/key"', content)
            self.assertIn('github_minter_shared_kms_key = "other-ring/other-key"', content)

    # ── the web console switch ───────────────────────────────────────────────

    def test_tfvars_carries_the_web_console_switch(self):
        # Off unless asked for, and on when install.env or the flag says so;
        # main.tf maps web_console_enabled to the chart's webConsole.enabled.
        for exported, want in ((None, "false"), ("true", "true"), ("false", "false")):
            with self.subTest(WEB_CONSOLE_ENABLED=exported), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                env = {"API_SERVER_KEY": "k"}
                if exported is not None:
                    env["WEB_CONSOLE_ENABLED"] = exported
                proc = self._run(
                    f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                    env=env,
                    describe_stub=_autopilot_describe_stub(),
                )
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertIn(f"web_console_enabled      = {want}", dest.read_text())

    def test_tfvars_refuses_web_console_when_accept_no_network_policy_is_set(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={
                    "API_SERVER_KEY": "k",
                    "WEB_CONSOLE_ENABLED": "true",
                    "ACCEPT_NO_NETWORK_POLICY": "true",
                },
                describe_stub=(
                    'case "$*" in\n'
                    '  *datapathProvider*) printf "RUNNING,,False\\n" ;;\n'
                    '  *) printf "False\\n" ;;\n'
                    'esac\n'
                    'exit 0'
                ),
            )
            self.assertIn("rc=1", proc.stdout, proc.stderr)
            self.assertIn(
                "WEB_CONSOLE_ENABLED=true cannot be combined with ACCEPT_NO_NETWORK_POLICY=true",
                proc.stdout + proc.stderr,
            )
            self.assertFalse(dest.exists())

    def test_tfvars_reports_unreadable_cluster_when_probing_web_console_network_policy(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={
                    "API_SERVER_KEY": "k",
                    "WEB_CONSOLE_ENABLED": "true",
                    "ACCEPT_NO_NETWORK_POLICY": "true",
                },
                describe_stub=(
                    'case "$*" in\n'
                    '  *datapathProvider*) exit 1 ;;\n'
                    '  *) printf "False\\n" ;;\n'
                    'esac\n'
                    'exit 0'
                ),
            )
            self.assertIn("rc=1", proc.stdout, proc.stderr)
            self.assertIn(
                "Could not query NetworkPolicy configuration for existing cluster",
                proc.stdout + proc.stderr,
            )
            self.assertFalse(dest.exists())

    def test_tfvars_allows_web_console_when_adopted_standard_cluster_now_enforces_network_policy(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={
                    "API_SERVER_KEY": "k",
                    "WEB_CONSOLE_ENABLED": "true",
                    "ACCEPT_NO_NETWORK_POLICY": "true",
                },
                describe_stub=(
                    'case "$*" in\n'
                    '  *datapathProvider*) printf "RUNNING,ADVANCED_DATAPATH,False\\n" ;;\n'
                    '  *) printf "False\\n" ;;\n'
                    'esac\n'
                    'exit 0'
                ),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("web_console_enabled      = true", dest.read_text())

    def test_tfvars_allows_web_console_with_stale_accept_on_autopilot_or_created_cluster(self):
        for label, describe_stub in (
            ("adopted_autopilot", _autopilot_describe_stub()),
            ("created_cluster", 'echo "NOT_FOUND" >&2; exit 1'),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env={
                        "API_SERVER_KEY": "k",
                        "WEB_CONSOLE_ENABLED": "true",
                        "ACCEPT_NO_NETWORK_POLICY": "true",
                    },
                    describe_stub=describe_stub,
                )
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertIn("web_console_enabled      = true", dest.read_text())

    # ── the cert-manager probe: a Deployment alone cannot say whose it is ────

    def test_tfvars_keeps_cert_manager_when_the_state_manages_the_release(self):
        # A retry after an apply that died past the cert-manager release, or
        # an upgrade.sh regeneration of an existing-cluster install: the
        # Deployment the probe finds is the composition's own. Turning the
        # flag off had Terraform destroy it, webhooks and all.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub=_autopilot_describe_stub(),
                kubectl_script=_CERT_MANAGER_PRESENT_KUBECTL,
                gcloud_stdout=CERT_MANAGER_RELEASE_STATE,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("create_cluster             = false", content)
            self.assertIn("enable_cert_manager        = true", content)

    def test_tfvars_skips_cert_manager_when_the_state_does_not_manage_it(self):
        # The existing behaviour, kept: somebody else's cert-manager makes the
        # composition's own release fail on the existing CRDs.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub=_autopilot_describe_stub(),
                kubectl_script=_CERT_MANAGER_PRESENT_KUBECTL,
                gcloud_exit=1,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("enable_cert_manager        = false", dest.read_text())

    def test_tfvars_keeps_cert_manager_when_the_state_cannot_be_read(self):
        # The two wrong answers are not symmetric: a wrong true fails the
        # apply on the existing CRDs, a wrong false destroys the install's
        # own cert-manager under -auto-approve.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub=_autopilot_describe_stub(),
                kubectl_script=_CERT_MANAGER_PRESENT_KUBECTL,
                gcloud_exit=1,
                gcloud_stderr="ERROR: (gcloud.storage.cat) HTTPError 503: Service Unavailable",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("enable_cert_manager        = true", dest.read_text())

    def test_tfvars_keeps_cert_manager_when_kubectl_context_is_not_this_cluster(self):
        # A stale or different kubectl context must not probe the wrong cluster
        # and wrongly disable cert-manager on the target cluster.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub=_autopilot_describe_stub(),
                kubectl_script=_CERT_MANAGER_OTHER_CONTEXT_KUBECTL,
                gcloud_exit=1,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("enable_cert_manager        = true", dest.read_text())

    def test_tfvars_adoption_path_resolves_dns_endpoint_flag(self):
        # When adopting an existing cluster (create_cluster=false), get-credentials
        # must resolve --dns-endpoint via gke_dns_endpoint_flag so clusters publishing
        # only a DNS endpoint can be reached.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            cred_log = pathlib.Path(out_dir) / "get_credentials.log"
            describe_stub = (
                'case "$*" in\n'
                '  *controlPlaneEndpointsConfig*) printf "cluster-dns.gke.goog\\tTrue\\n"; exit 0 ;;\n'
                '  *currentMasterVersion*) printf "1.31.5-gke.1023000\\n"; exit 0 ;;\n'
                '  *) printf "True\\n"; exit 0 ;;\n'
                'esac'
            )
            get_cred_stub = (
                'case "$*" in\n'
                '  *--help*) echo "--dns-endpoint"; exit 0 ;;\n'
                f'  *) echo "$*" >> "{cred_log}"; exit 0 ;;\n'
                'esac'
            )
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub=describe_stub,
                get_credentials_stub=get_cred_stub,
                kubectl_script=_CERT_MANAGER_PRESENT_KUBECTL,
                gcloud_exit=1,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertTrue(cred_log.exists(), "get-credentials was not called")
            logged_args = cred_log.read_text()
            self.assertIn("--dns-endpoint", logged_args)
            self.assertIn("test-cluster", logged_args)

    # ── check_service_account_ownership: the 409 a second install hits (#1294) ─

    def test_service_account_ownership_passes_when_nothing_exists(self):
        proc = self._run('check_service_account_ownership; echo "rc=$?"', gcloud_exit=1)
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_service_account_ownership_passes_when_this_state_owns_it(self):
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_stdout=_service_account_state("kubeagents-platform-gsa"),
            sa_describe_stub="exit 0",
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    _SHOW_REMEDY = 'print_info() { echo "INFO: $*" >&2; }; check_service_account_ownership; echo "rc=$?"'

    def test_service_account_ownership_refuses_an_account_this_state_does_not_own(self):
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1,
            sa_describe_stub="exit 0",
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("kubeagents-platform-gsa", proc.stderr)
        self.assertIn("PLATFORM_AGENT_GSA_NAME", proc.stderr)

    def test_a_foreign_minter_gsa_is_named_by_its_owner(self):
        """The minter GSA's description names the install that owns it (#3504)."""
        stub = ('if [[ "$*" == *"value(description)"* ]]; then '
                'echo "kube-agents GitHub token minter for install cluster-a/kubeagents-system"; fi; exit 0')
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1,
            sa_describe_stub=stub,
            env={"TFVARS_ENABLE_GITHUB_MINTER": "true"},
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Its description names its owner: kube-agents GitHub token minter for install cluster-a/kubeagents-system", proc.stderr)

    def test_service_account_ownership_stands_down_when_state_is_unreadable(self):
        # A transient GCS failure is not "no state": refusing on it would tell a
        # healthy install to delete its own account.
        proc = self._run(
            'print_warning() { echo "WARN: $*" >&2; }; check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1, gcloud_stderr="ERROR: HTTPError 503: backend unavailable",
            sa_describe_stub="exit 0",
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("Skipping the service-account ownership check", proc.stderr)
        self.assertNotIn("ERROR: Service account", proc.stderr)

    def test_service_account_ownership_stands_down_on_an_unparseable_state(self):
        # A state that downloaded but does not parse says nothing about which
        # accounts it owns, so the delete-it remedy must not be reachable.
        proc = self._run(
            'print_warning() { echo "WARN: $*" >&2; }; check_service_account_ownership; echo "rc=$?"',
            gcloud_stdout="this is not JSON {",
            sa_describe_stub="exit 0",
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("Skipping the service-account ownership check", proc.stderr)

    def test_the_one_release_alias_for_the_agent_gsa_key_still_works(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'print_warning() {{ echo "WARN: $*" >&2; }}; write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "TF_VAR_agent_service_account_id": "agent-two-gsa"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('agent_service_account_id         = "agent-two-gsa"', dest.read_text())
            self.assertIn("TF_VAR_agent_service_account_id is deprecated", proc.stderr)

    def test_load_install_env_drops_a_shell_exported_namespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\n")
            proc = self._run(
                f'load_install_env "{env_file}"; echo "NS=${{NAMESPACE:-unset}}"',
                env={"NAMESPACE": "stray-from-kubectl-tooling"},
            )
            self.assertIn("NS=unset", proc.stdout, proc.stderr)
            env_file.write_text("PROJECT_ID=p\nNAMESPACE=from-the-file\n")
            proc = self._run(
                f'load_install_env "{env_file}"; echo "NS=${{NAMESPACE:-unset}}"',
                env={"NAMESPACE": "stray-from-kubectl-tooling"},
            )
            self.assertIn("NS=from-the-file", proc.stdout, proc.stderr)

    def test_load_install_env_drops_a_shell_exported_scope(self):
        # The keys render into the PlatformAgent and only install.sh's first
        # install records them, so on upgrade.sh, uninstall.sh and the menu the
        # file is the only way in; an inherited value would declare a project
        # the next clean-shell run drops again.
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\n")
            stray = {"SCOPE_PROJECTS": "stray-project", "SCOPE_EXCLUDE_PROJECTS": "*-stray",
                     "SCOPE_EXCLUDE_CLUSTERS": "s/l/c", "SCOPE_MAX_PROJECTS": "250"}
            probe = 'echo "P=${SCOPE_PROJECTS:-unset} X=${SCOPE_EXCLUDE_PROJECTS:-unset} C=${SCOPE_EXCLUDE_CLUSTERS:-unset} M=${SCOPE_MAX_PROJECTS:-unset}"'
            proc = self._run(f'load_install_env "{env_file}"; {probe}', env=stray)
            self.assertIn("P=unset X=unset C=unset M=unset", proc.stdout, proc.stderr)
            env_file.write_text("PROJECT_ID=p\nSCOPE_PROJECTS=from-the-file\nSCOPE_MAX_PROJECTS=300\n")
            proc = self._run(f'load_install_env "{env_file}"; {probe}', env=stray)
            self.assertIn("P=from-the-file X=unset C=unset M=300", proc.stdout, proc.stderr)

    def test_load_install_env_drops_a_shell_exported_pool_switch(self):
        # Same rule as the scope keys: the pool's switch renders into the
        # PlatformAgent and arms the broker, and a pre-change install.env
        # records neither key, so an inherited SCOPED_SA_POOL_ENABLED=true
        # would arm the pool for one upgrade.sh run on accounts the next run
        # from a clean shell deletes again.
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp) / "install.env"
            env_file.write_text("PROJECT_ID=p\n")
            stray = {"SCOPED_SA_POOL_ENABLED": "true", "SCOPED_SA_POOL_MAX_ACCOUNTS": "250"}
            probe = 'echo "E=${SCOPED_SA_POOL_ENABLED:-unset} N=${SCOPED_SA_POOL_MAX_ACCOUNTS:-unset}"'
            proc = self._run(f'load_install_env "{env_file}"; {probe}', env=stray)
            self.assertIn("E=unset N=unset", proc.stdout, proc.stderr)
            env_file.write_text("PROJECT_ID=p\nSCOPED_SA_POOL_ENABLED=false\nSCOPED_SA_POOL_MAX_ACCOUNTS=120\n")
            proc = self._run(f'load_install_env "{env_file}"; {probe}', env=stray)
            self.assertIn("E=false N=120", proc.stdout, proc.stderr)

    def test_service_account_ownership_still_refuses_on_a_clean_absence(self):
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1, gcloud_stderr="ERROR: (gcloud.storage.cat) The following URLs matched no objects or files",
            sa_describe_stub="exit 0",
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_service_account_ownership_checks_the_configured_name(self):
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1,
            sa_describe_stub='[[ "$*" == *"my-own-agent-gsa@"* ]] && exit 0; exit 1',
            env={"PLATFORM_AGENT_GSA_NAME": "my-own-agent-gsa"},
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("my-own-agent-gsa", proc.stderr)

    def test_service_account_ownership_covers_the_minter_only_when_enabled(self):
        stub = '[[ "$*" == *"kubeagents-github-minter-gsa@"* ]] && exit 0; exit 1'
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1, sa_describe_stub=stub,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1, sa_describe_stub=stub,
            env={"TFVARS_ENABLE_GITHUB_MINTER": "true"},
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("GITHUB_MINTER_GSA_NAME", proc.stderr)

    def test_service_account_ownership_covers_the_gateway_only_on_vertex(self):
        stub = '[[ "$*" == *"kubeagents-litellm-gsa@"* ]] && exit 0; exit 1'
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1, sa_describe_stub=stub,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1, sa_describe_stub=stub,
            env={"MODEL_PROVIDER": "vertex_ai"},
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("LITELLM_GSA_NAME", proc.stderr)

    def test_service_account_ownership_covers_the_chat_gsa_in_the_chat_project(self):
        stub = '[[ "$*" == *"kubeagents-chat-gsa@workspace-chat-proj.iam.gserviceaccount.com"* && "$*" == *"--project workspace-chat-proj"* ]] && exit 0; exit 1'
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1, sa_describe_stub=stub,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1, sa_describe_stub=stub,
            env={
                "GOOGLE_CHAT_ENABLED": "true",
                "CHAT_PROJECT_ID": "workspace-chat-proj",
                "CHAT_MANAGE_PROJECT": "false",
            },
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1, sa_describe_stub=stub,
            env={
                "GOOGLE_CHAT_ENABLED": "true",
                "CHAT_PROJECT_ID": "workspace-chat-proj",
            },
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("CHAT_GSA_NAME", proc.stderr)
        self.assertIn("already exists in project 'workspace-chat-proj'", proc.stderr)
        self.assertIn("--project workspace-chat-proj", proc.stderr)
        custom_stub = '[[ "$*" == *"custom-chat-gsa@workspace-chat-proj.iam.gserviceaccount.com"* && "$*" == *"--project workspace-chat-proj"* ]] && exit 0; exit 1'
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1, sa_describe_stub=custom_stub,
            env={
                "GOOGLE_CHAT_ENABLED": "true",
                "CHAT_PROJECT_ID": "workspace-chat-proj",
                "CHAT_GSA_NAME": "custom-chat-gsa",
            },
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("custom-chat-gsa", proc.stderr)
        self.assertIn("CHAT_GSA_NAME", proc.stderr)

    # A `service-accounts list` stub that answers only a filter carrying this
    # install's marker, the way the real API applies the --filter: a member
    # whose description names another install's agent is never listed.
    _POOL_MEMBER_EMAIL = "ka-team-alpha-0ed42166@test-project.iam.gserviceaccount.com"
    _POOL_LIST_STUB = (
        '[[ "$*" == *"email:ka-*"* && "$*" == *"Pool member of kubeagents-platform-gsa for "* ]]'
        f' && {{ echo "{_POOL_MEMBER_EMAIL}"; exit 0; }}; exit 0'
    )

    def test_service_account_ownership_refuses_a_pool_member_this_state_does_not_own(self):
        # The lost-state re-install: the agent's account is gone (describe
        # misses) but the pool members it derived are still there, so the
        # refusal lists them by the marker their description carries.
        proc = self._run(
            self._SHOW_REMEDY,
            gcloud_exit=1,
            sa_list_stub=self._POOL_LIST_STUB,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("a scoped pool member", proc.stderr)
        self.assertIn(f"gcloud iam service-accounts delete {self._POOL_MEMBER_EMAIL}", proc.stderr)
        self.assertIn("PLATFORM_AGENT_GSA_NAME", proc.stderr)

    def test_service_account_ownership_passes_a_pool_member_this_state_owns(self):
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_stdout=_service_account_state("kubeagents-platform-gsa", "ka-team-alpha-0ed42166"),
            sa_describe_stub="exit 0",
            sa_list_stub=self._POOL_LIST_STUB,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)

    def test_service_account_ownership_ignores_another_installs_pool_members(self):
        # The filter names this install's agent, so a member marked for
        # kubeagents-platform-gsa is not this install's business.
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1,
            sa_list_stub=self._POOL_LIST_STUB,
            env={"PLATFORM_AGENT_GSA_NAME": "other-agent-gsa"},
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("ka-team-alpha", proc.stderr)

    def test_service_account_ownership_treats_a_failing_list_as_no_members(self):
        proc = self._run(
            'check_service_account_ownership; echo "rc=$?"',
            gcloud_exit=1,
            sa_list_stub='echo "ERROR: (gcloud.iam.service-accounts.list) PERMISSION_DENIED" >&2; exit 1',
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("ERROR: Service account", proc.stderr)

    # ── hcl_csv_list: --custom-roles documents "space- or comma-separated" ──

    def test_csv_list_splits_on_commas(self):
        proc = self._run('hcl_csv_list "roles/viewer,roles/monitoring.viewer"')
        self.assertEqual(
            proc.stdout, '["roles/viewer", "roles/monitoring.viewer"]', proc.stderr
        )

    def test_csv_list_splits_on_spaces(self):
        proc = self._run('hcl_csv_list "roles/viewer roles/monitoring.viewer"')
        self.assertEqual(
            proc.stdout, '["roles/viewer", "roles/monitoring.viewer"]', proc.stderr
        )

    def test_csv_list_splits_mixed_and_trims(self):
        proc = self._run('hcl_csv_list " roles/a , roles/b  roles/c "')
        self.assertEqual(proc.stdout, '["roles/a", "roles/b", "roles/c"]', proc.stderr)

    def test_csv_list_empty_input_is_empty_list(self):
        proc = self._run('hcl_csv_list ""')
        self.assertEqual(proc.stdout, "[]", proc.stderr)

    # ── expand_tilde_path: a ~ the operator's shell never resolved ───────────

    def _run_expand_tilde_path(self, path, home):
        """Run expand_tilde_path with HOME set to `home`, or unset when None.

        `_run` cannot express this: its overrides only add variables, and an
        unset HOME is the whole point. An empty HOME would not have caught the
        bug -- `${path/#\\~/$HOME}` aborted under `set -u` only when HOME was
        missing outright, which is what a systemd system unit or a container
        with no passwd entry gives you.
        """
        env = get_isolated_test_env(overrides={} if home is None else {"HOME": home})
        if home is None:
            env.pop("HOME", None)
        body = f'set -u\n{_PRINT_STUBS}\nexpand_tilde_path "{path}"'
        return _INSTALLER_WORKER.run(body, env=env)

    def test_expand_tilde_path_resolves_a_leading_tilde(self):
        for path, expected in (("~/app.pem", "/home/me/app.pem"), ("~", "/home/me")):
            with self.subTest(path=path):
                proc = self._run_expand_tilde_path(path, "/home/me")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, expected, proc.stderr)

    def test_expand_tilde_path_leaves_a_path_without_a_tilde_alone(self):
        # The regression: HOME was read whether or not the pattern matched, so
        # an ordinary absolute --github-pem-path aborted the caller with
        # `HOME: unbound variable` wherever HOME was not set.
        for path in ("/tmp/app.pem", "/tmp/a~b.pem"):
            with self.subTest(path=path):
                proc = self._run_expand_tilde_path(path, None)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, path, proc.stderr)
                self.assertNotIn("unbound variable", proc.stderr)

    def test_expand_tilde_path_names_the_path_it_cannot_expand(self):
        # HOME is genuinely needed here and genuinely missing, so this must
        # fail -- but by the path the operator passed, not by the variable
        # they never set.
        proc = self._run_expand_tilde_path("~/app.pem", None)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(proc.stdout, "", "no half-expanded path may reach the caller")
        self.assertIn("HOME is unset", proc.stderr)
        self.assertIn("~/app.pem", proc.stderr)

    # ── write_tfvars_from_state: the API_SERVER_KEY guard ────────────────────

    def test_tfvars_generation_without_api_server_key_fails_with_guidance(self):
        # install.env omits API_SERVER_KEY when PERSIST_SECRETS_ON_DISK=false
        # stripped it; under the front doors' `set -u` an unguarded read would
        # abort on an opaque unbound-variable error mid-run.
        proc = self._run(
            "set -Eeo pipefail\n"
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"'
        )
        self.assertNotIn("rc=0", proc.stdout)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)
        self.assertIn("API_SERVER_KEY", proc.stderr)

    # ── cluster_mode follows the live cluster ────────────────────────────────

    def test_tfvars_autopilot_cluster_keeps_autopilot_mode(self):
        # Hardcoding "standard" against a live Autopilot install planned the
        # cluster's destruction on the next uninstall/upgrade regeneration.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf 'True\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('cluster_mode               = "autopilot"', content)
            # Exists but not in state (the stub serves no state object).
            self.assertIn("create_cluster             = false", content)

    def test_tfvars_live_standard_survives_the_autopilot_default(self):
        # The two halves are the whole point of the default flip: a cluster that
        # exists keeps its own shape, and only a fresh create takes the default.
        # If the first half ever reported "autopilot", regenerating tfvars
        # against a live Standard install would plan its replacement.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            # An existing Standard cluster: describe succeeds, empty output.
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('cluster_mode               = "standard"', dest.read_text())
            # No cluster at all and no CLUSTER_MODE: DEFAULT_CLUSTER_MODE.
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('cluster_mode               = "autopilot"', content)
            self.assertIn("create_cluster             = true", content)

    def test_tfvars_fresh_create_honours_cluster_mode(self):
        # --gke-cluster-mode reaches the generator through the exported environment. The probe found
        # nothing, so the interview's choice is the only shape on offer.
        #
        # Asks for "standard" specifically: autopilot is now DEFAULT_CLUSTER_MODE,
        # so requesting it would pass whether or not CLUSTER_MODE were read at all.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "CLUSTER_MODE": "standard"},
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('cluster_mode               = "standard"', content)
            self.assertIn("create_cluster             = true", content)

    def test_tfvars_fresh_create_rejects_an_unknown_cluster_mode(self):
        # install.env is hand-editable, and an unknown shape reaching Terraform
        # fails at validate with the whole interview already paid for.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "CLUSTER_MODE": "autopiloot"},
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("autopiloot", proc.stderr)

    def test_tfvars_live_cluster_outranks_a_conflicting_cluster_mode(self):
        # The teardown path: uninstall.sh and upgrade.sh regenerate through
        # this generator from install.env alone and have no flag to correct a wrong
        # CLUSTER_MODE with. A persisted value that disagrees with the live
        # cluster must lose in BOTH directions — either way round, the losing
        # answer takes the cluster's count to 0 and turns the next apply into a
        # replacement.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            # Live Autopilot, install.env says standard.
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "CLUSTER_MODE": "standard"},
                describe_stub="printf 'True\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('cluster_mode               = "autopilot"', dest.read_text())
            # Live Standard, install.env says autopilot.
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "CLUSTER_MODE": "autopilot"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('cluster_mode               = "standard"', dest.read_text())

    # ── ENABLE_GVISOR splits into a pool and a RuntimeClass by cluster shape ──

    def test_tfvars_gvisor_on_standard_asks_for_pool_and_runtime_class(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_gvisor_node_pool    = true", content)
            self.assertIn('agent_runtime_class        = "gvisor"', content)

    def test_tfvars_carry_accept_no_network_policy(self):
        # The module's postcondition reads the variable, not install.sh's flag,
        # so the generator has to emit it -- false by default, true when the
        # install accepted a cluster without enforcement (#1682).
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("accept_no_network_policy   = false", dest.read_text())

            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ACCEPT_NO_NETWORK_POLICY": "true"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("accept_no_network_policy   = true", dest.read_text())

    def test_tfvars_carry_model_max_tokens(self):
        # Empty and unset both take DEFAULT_MODEL_MAX_TOKENS (0), which renders
        # nothing; a value is emitted as a bare HCL number, not a string.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, expected in (
                ({}, "model_max_tokens   = 0"),
                ({"MODEL_MAX_TOKENS": ""}, "model_max_tokens   = 0"),
                ({"MODEL_MAX_TOKENS": "4096"}, "model_max_tokens   = 4096"),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(expected, dest.read_text())

    def test_tfvars_refuse_a_model_max_tokens_that_is_not_a_whole_number(self):
        # upgrade.sh regenerates from install.env without install.sh's
        # interview, so the generator is the check that reaches it; a bare
        # word would otherwise fail at terraform's parser.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value in ("4k", "-1", "4096.5"):
                with self.subTest(value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", "MODEL_MAX_TOKENS": value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn("MODEL_MAX_TOKENS", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    # Empty reads as unset, so a developer's own exported value cannot stand in.
    _ALERT_DAILY_LIMITS_UNSET = {
        "ALERT_DAILY_LIMIT_CRITICAL": "",
        "ALERT_DAILY_LIMIT_WARNING": "",
        "ALERT_DAILY_LIMIT_INFO": "",
        "ALERT_DAILY_LIMIT_DRIFT": "",
    }

    def _alert_daily_limits_block(self, content):
        match = re.search(r"^alert_daily_limits = (\{\}|\{\n(?:  .*\n)*\})$", content, re.MULTILINE)
        self.assertIsNotNone(match, content)
        return match.group(1)

    def test_tfvars_carry_no_alert_daily_limits_when_none_is_set(self):
        # An empty key keeps the image default, so nothing reaches the chart.
        content = self._tfvars({"API_SERVER_KEY": "k", **self._ALERT_DAILY_LIMITS_UNSET},
                               describe_stub="printf '\\n'; exit 0")
        self.assertEqual(self._alert_daily_limits_block(content), "{}")

    def test_tfvars_carry_only_the_alert_daily_limits_that_are_set(self):
        content = self._tfvars(
            {"API_SERVER_KEY": "k", **self._ALERT_DAILY_LIMITS_UNSET,
             "ALERT_DAILY_LIMIT_CRITICAL": "50", "ALERT_DAILY_LIMIT_DRIFT": "20"},
            describe_stub="printf '\\n'; exit 0",
        )
        self.assertEqual(
            self._alert_daily_limits_block(content),
            "{\n  critical = 50\n  drift = 20\n}",
        )

    def test_tfvars_carry_an_alert_daily_limit_of_zero(self):
        # 0 removes the cap for that bucket, so it is a value, not an empty key.
        content = self._tfvars(
            {"API_SERVER_KEY": "k", **self._ALERT_DAILY_LIMITS_UNSET, "ALERT_DAILY_LIMIT_WARNING": "0"},
            describe_stub="printf '\\n'; exit 0",
        )
        self.assertEqual(self._alert_daily_limits_block(content), "{\n  warning = 0\n}")

    def test_tfvars_refuse_an_alert_daily_limit_that_is_not_a_whole_number(self):
        # upgrade.sh regenerates from install.env without install.sh's
        # interview, so the generator is the check that reaches it.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for key in self._ALERT_DAILY_LIMITS_UNSET:
                for value in ("ten", "-1"):
                    with self.subTest(key=key, value=value):
                        proc = self._run(
                            f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                            env={"API_SERVER_KEY": "k", **self._ALERT_DAILY_LIMITS_UNSET, key: value},
                            describe_stub="printf '\\n'; exit 0",
                        )
                        self.assertIn("rc=1", proc.stdout, proc.stderr)
                        self.assertIn(key, proc.stderr + proc.stdout)
                        self.assertIn("install.env", proc.stderr + proc.stdout)
                        self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    # LITELLM_BUDGET_USD and LITELLM_BUDGET_PERIOD are in SEEDED_INSTALLER_ENV_KEYS,
    # so a developer's own exported value never reaches these runs.
    def test_tfvars_carry_litellm_budget_only_while_it_is_on(self):
        # Off (unset, empty, 0 or 0.0) writes no litellm_budget line at all, so
        # an install without a ceiling keeps the file it had, whatever a
        # leftover period says; on, the amount is a bare HCL number and the
        # period a string, the default 1d when empty.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, expected in (
                ({}, None),
                ({"LITELLM_BUDGET_USD": "0"}, None),
                ({"LITELLM_BUDGET_USD": "0.0", "LITELLM_BUDGET_PERIOD": "not-a-duration"}, None),
                ({"LITELLM_BUDGET_USD": "25"}, 'litellm_budget = { usd = 25, period = "1d" }\n'),
                ({"LITELLM_BUDGET_USD": "0.01"}, 'litellm_budget = { usd = 0.01, period = "1d" }\n'),
                ({"LITELLM_BUDGET_USD": "2.50", "LITELLM_BUDGET_PERIOD": "7d"}, 'litellm_budget = { usd = 2.50, period = "7d" }\n'),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    text = dest.read_text()
                    if expected is None:
                        self.assertNotIn("litellm_budget", text)
                    else:
                        self.assertIn(expected, text)

    def test_tfvars_refuse_litellm_budget_values_terraform_or_the_chart_would(self):
        # upgrade.sh regenerates from install.env without install.sh's
        # interview, so the generator is the check that reaches it. The period
        # is checked only beside an amount above zero, as the chart reads it.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, key in (
                ({"LITELLM_BUDGET_USD": "-1"}, "LITELLM_BUDGET_USD"),
                ({"LITELLM_BUDGET_USD": "$25"}, "LITELLM_BUDGET_USD"),
                ({"LITELLM_BUDGET_USD": "25."}, "LITELLM_BUDGET_USD"),
                # Under the floor the chart's per-replica share rounds to nothing
                # and its render would refuse at the apply; refused here first.
                ({"LITELLM_BUDGET_USD": "0.005"}, "under 0.01 USD"),
                ({"LITELLM_BUDGET_USD": "0.0099"}, "under 0.01 USD"),
                ({"LITELLM_BUDGET_USD": "0.00009"}, "under 0.01 USD"),
                ({"LITELLM_BUDGET_USD": "5", "LITELLM_BUDGET_PERIOD": "1x"}, "LITELLM_BUDGET_PERIOD"),
                ({"LITELLM_BUDGET_USD": "5", "LITELLM_BUDGET_PERIOD": "0d"}, "LITELLM_BUDGET_PERIOD"),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(key, proc.stderr + proc.stdout)
                    self.assertIn("install.env", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    # Empty reads as unset, so a developer's own exported value cannot stand in.
    _REDACTION_UNSET = {
        "LITELLM_REDACTION_ENABLED": "",
        "LITELLM_REDACTION_IP_ACTION": "",
        "LITELLM_REDACTION_IP_ALLOW_CIDRS": "",
        "LITELLM_REDACTION_RULES": "",
    }

    def test_tfvars_carry_litellm_redaction(self):
        # On by default (#8467), with an unset toggle and an unset IP action
        # left out so the chart's own defaults apply: the chart reads an
        # explicit true as an opt-in that keeps IP pseudonymisation, so only a
        # recorded true renders enabled = true. Off writes the toggle alone:
        # the other keys are inert, so a leftover value is neither read nor
        # checked.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, expected in (
                ({}, "litellm_redaction = {\n  allow_cidrs = []\n  rules       = []\n}\n"),
                (
                    {"LITELLM_REDACTION_ENABLED": "true"},
                    "litellm_redaction = {\n  enabled     = true\n  allow_cidrs = []\n  rules       = []\n}\n",
                ),
                (
                    # An install.env from before #8467 that opted in: explicit
                    # either way, so it keeps pseudonym.
                    {"LITELLM_REDACTION_ENABLED": "true", "LITELLM_REDACTION_IP_ACTION": "pseudonym"},
                    "litellm_redaction = {\n"
                    "  enabled     = true\n"
                    '  ip_action   = "pseudonym"\n'
                    "  allow_cidrs = []\n"
                    "  rules       = []\n"
                    "}\n",
                ),
                (
                    {
                        "LITELLM_REDACTION_ENABLED": "off",
                        "LITELLM_REDACTION_IP_ACTION": "hash",
                        "LITELLM_REDACTION_RULES": "not json",
                    },
                    "litellm_redaction = { enabled = false }\n",
                ),
                (
                    {
                        "LITELLM_REDACTION_ENABLED": "yes",
                        "LITELLM_REDACTION_IP_ACTION": "off",
                        "LITELLM_REDACTION_IP_ALLOW_CIDRS": "127.0.0.0/8, fd00::/8 10.0.0.0/8",
                        "LITELLM_REDACTION_RULES": '[{"name":"cluster-name","literal":"prod-eu-1","action":"pseudonym"}]',
                    },
                    "litellm_redaction = {\n"
                    "  enabled     = true\n"
                    '  ip_action   = "off"\n'
                    '  allow_cidrs = ["127.0.0.0/8", "fd00::/8", "10.0.0.0/8"]\n'
                    '  rules       = [{ name = "cluster-name", literal = "prod-eu-1", action = "pseudonym" }]\n'
                    "}\n",
                ),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **self._REDACTION_UNSET, **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(expected, dest.read_text())

    def test_tfvars_carry_the_scoped_sa_pool(self):
        # The switch is always written, false by default, so the file states
        # whether the pool is armed; the cap only when set, like the scope's.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, expected, absent in (
                ({}, "scoped_pool_enabled      = false\n", "scoped_pool_max_accounts"),
                ({"SCOPED_SA_POOL_ENABLED": "off", "SCOPED_SA_POOL_MAX_ACCOUNTS": "50"},
                 "scoped_pool_enabled      = false\nscoped_pool_max_accounts = 50\n", None),
                ({"SCOPED_SA_POOL_ENABLED": "yes", "SCOPED_SA_POOL_MAX_ACCOUNTS": "250"},
                 "scoped_pool_enabled      = true\nscoped_pool_max_accounts = 250\n", None),
                ({"SCOPED_SA_POOL_ENABLED": "true"},
                 "scoped_pool_enabled      = true\n", "scoped_pool_max_accounts"),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    content = dest.read_text()
                    self.assertIn(expected, content)
                    if absent:
                        self.assertNotIn(absent, content)

    def test_tfvars_refuse_a_misspelt_vertex_manage_serving_project(self):
        # Read as off, a typo would revoke the gateway's grant on the serving
        # project, so the generator names the key and writes nothing.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value in ("ture", "flase", "managed"):
                with self.subTest(value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", "VERTEX_MANAGE_SERVING_PROJECT": value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"VERTEX_MANAGE_SERVING_PROJECT='{value}'", proc.stderr + proc.stdout)
                    self.assertIn("is neither true nor false", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a misspelt switch")
            for value, expected in (("False", "false"), ("yes", "true")):
                with self.subTest(value=value):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", "VERTEX_MANAGE_SERVING_PROJECT": value},
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(f"vertex_manage_serving_project = {expected}", dest.read_text())

    def test_tfvars_refuse_scoped_sa_pool_values_terraform_cannot_take(self):
        # upgrade.sh regenerates from install.env without install.sh's checks,
        # so the generator names the key and writes nothing; a misspelt switch
        # is refused rather than read as off.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for key, value, message in (
                ("SCOPED_SA_POOL_ENABLED", "ture", "is neither true nor false"),
                ("SCOPED_SA_POOL_ENABLED", "armed", "is neither true nor false"),
                ("SCOPED_SA_POOL_MAX_ACCOUNTS", "0", "is not a whole number of at least 1"),
                ("SCOPED_SA_POOL_MAX_ACCOUNTS", "lots", "is not a whole number of at least 1"),
                ("SCOPED_SA_POOL_MAX_ACCOUNTS", "2.5", "is not a whole number of at least 1"),
            ):
                with self.subTest(key=key, value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", key: value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"{key}='{value}'", proc.stderr + proc.stdout)
                    self.assertIn(message, proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    def test_the_scoped_sa_pool_cap_is_a_whole_number_of_at_least_one(self):
        printers = 'print_error() { echo "ERROR: $*"; }; print_info() { :; }; print_warning() { :; }; print_success() { :; }\n'
        for bad in ("0", "00", "abc", "2.5", "-3", " 12", "1e3"):
            with self.subTest(bad=bad):
                proc = _INSTALLER_WORKER.run(
                    f'{printers}require_scoped_sa_pool_max_accounts {shlex.quote(bad)}; echo "rc=$?"'
                )
                self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
                self.assertIn(f"SCOPED_SA_POOL_MAX_ACCOUNTS='{bad}' is not a whole number of at least 1", proc.stdout)
                self.assertIn("default (100)", proc.stdout)
        for good in ("", "1", "100", "0250", "5000"):
            with self.subTest(good=good):
                proc = _INSTALLER_WORKER.run(
                    f'{printers}require_scoped_sa_pool_max_accounts {shlex.quote(good)}; echo "rc=$?"'
                )
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)

    def test_tfvars_escape_litellm_redaction_rules_for_hcl(self):
        # A regular expression may hold ${ or %{, which HCL reads as a
        # template, as well as backslashes and quotes.
        rules = json.dumps([{"name": "tmpl", "pattern": 'a${b}%{c}\\d"\n'}])
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    **self._REDACTION_UNSET,
                    "LITELLM_REDACTION_ENABLED": "true",
                    "LITELLM_REDACTION_RULES": rules,
                },
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn(
                '  rules       = [{ name = "tmpl", pattern = "a$${b}%%{c}\\\\d\\"\\n" }]\n',
                dest.read_text(),
            )

    def test_tfvars_refuse_litellm_redaction_values_terraform_cannot_take(self):
        # upgrade.sh and uninstall.sh regenerate from install.env without
        # install.sh's checks, so the generator names the key and writes nothing.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for key, value, message in (
                ("LITELLM_REDACTION_ENABLED", "ture", "is neither true nor false"),
                ("LITELLM_REDACTION_ENABLED", "enabled", "is neither true nor false"),
                ("LITELLM_REDACTION_IP_ACTION", "hash", "is not one of mask, pseudonym, off"),
                ("LITELLM_REDACTION_IP_ACTION", "OFF", "is not one of mask, pseudonym, off"),
                ("LITELLM_REDACTION_RULES", "not json", "is not valid JSON"),
                ("LITELLM_REDACTION_RULES", '{"name":"x","literal":"y"}', "must be a JSON array"),
                ("LITELLM_REDACTION_RULES", '["x"]', "entry 0 is not an object"),
                ("LITELLM_REDACTION_RULES", '[{"name":"x","literl":"y"}]', "unknown key(s) ['literl']"),
                ("LITELLM_REDACTION_RULES", '[{"literal":"prod-eu-1"}]', "entry 0 has no name"),
                ("LITELLM_REDACTION_RULES", "[{}]", "entry 0 has no name"),
                ("LITELLM_REDACTION_RULES", '[{"name":"x","literal":7}]', "entry 0: literal must be a string"),
                ("LITELLM_REDACTION_RULES", '[{"name":"x","literal":"\\ud800"}]', "entry 0: literal is not valid UTF-8 text"),
            ):
                with self.subTest(key=key, value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={
                            "API_SERVER_KEY": "k",
                            **self._REDACTION_UNSET,
                            "LITELLM_REDACTION_ENABLED": "true",
                            key: value,
                        },
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"{key}", proc.stderr)
                    self.assertIn(message, proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    def test_a_rules_refusal_reaches_the_operator_through_the_command_substitution(self):
        # The generator captures hcl_redaction_rules' output, so its message
        # must go to stderr even with the real print_error, which writes to
        # stdout.
        proc = self._run(
            "print_error() { echo \"ERROR: $*\"; }\n"
            'rc=0; out="$(hcl_redaction_rules "not json")" || rc=$?; echo "rc=$rc out=[$out]"'
        )
        self.assertIn("rc=1 out=[]", proc.stdout)
        self.assertIn("LITELLM_REDACTION_RULES is not valid JSON", proc.stderr)

    # ── PLATFORM_AGENT_MODE: read and ignored ────────────────────────────────

    def test_tfvars_carry_no_platform_agent_mode_whatever_the_key_says(self):
        # The key once chose the component stack; every install runs the A2A
        # stack, so the generator writes nothing for it and refuses no value.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env in ({}, {"PLATFORM_AGENT_MODE": "today"}, {"PLATFORM_AGENT_MODE": "next"},
                        {"PLATFORM_AGENT_MODE": "later"}):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertNotIn("platform_agent_mode", dest.read_text())
                    self.assertNotIn("PLATFORM_AGENT_MODE", proc.stderr)

    def test_load_install_env_says_once_that_a_recorded_mode_is_ignored(self):
        # A file from before every install ran the A2A stack still assigns the
        # key. It loads, the variable is unset, and the run says so once; a
        # file without the key, or a shell export alone, says nothing.
        loud = 'print_info() { echo "INFO: $*"; }; '
        with tempfile.TemporaryDirectory() as tmp:
            silent = pathlib.Path(tmp) / "silent.env"
            silent.write_text("PROJECT_ID=p\n")
            recorded = pathlib.Path(tmp) / "recorded.env"
            for spelling in ("PLATFORM_AGENT_MODE=next", "PLATFORM_AGENT_MODE=today", "PLATFORM_AGENT_MODE=",
                             "export PLATFORM_AGENT_MODE=next"):
                recorded.write_text(f"PROJECT_ID=p\n{spelling}\n")
                with self.subTest(spelling=spelling):
                    proc = self._run(
                        f'{loud}rc=0; load_install_env "{recorded}" || rc=$?; echo "rc=$rc MODE=[${{PLATFORM_AGENT_MODE:-}}]"',
                        env={"PLATFORM_AGENT_MODE": "today"},
                    )
                    self.assertIn("rc=0 MODE=[]", proc.stdout, proc.stderr)
                    self.assertIn(
                        f"{recorded} still sets PLATFORM_AGENT_MODE, which is no longer read: every install runs the A2A stack",
                        proc.stdout + proc.stderr,
                    )
                    self.assertIn("You may remove the key.", proc.stdout + proc.stderr)
            proc = self._run(f'{loud}load_install_env "{recorded}"; load_install_env "{recorded}"; echo "rc=$?"')
            self.assertEqual((proc.stdout + proc.stderr).count("still sets PLATFORM_AGENT_MODE"), 1, proc.stdout + proc.stderr)
            proc = self._run(
                f'{loud}load_install_env "{silent}"; echo "rc=$? MODE=[${{PLATFORM_AGENT_MODE:-}}]"',
                env={"PLATFORM_AGENT_MODE": "next"},
            )
            self.assertIn("rc=0 MODE=[]", proc.stdout, proc.stderr)
            self.assertNotIn("PLATFORM_AGENT_MODE", proc.stdout + proc.stderr)

    # ── PLATFORM_AGENT_STORAGE_SIZE: the PlatformAgent's spec.storage.size ──

    def test_tfvars_carry_the_platform_agent_storage_size(self):
        # Written on every run, the default included; the composition renders
        # nothing into the chart for the default.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for env, expected in (
                ({}, 'platform_agent_storage_size = "50Gi"\n'),
                ({"PLATFORM_AGENT_STORAGE_SIZE": ""}, 'platform_agent_storage_size = "50Gi"\n'),
                ({"PLATFORM_AGENT_STORAGE_SIZE": "80Gi"}, 'platform_agent_storage_size = "80Gi"\n'),
                ({"PLATFORM_AGENT_STORAGE_SIZE": "1Ti"}, 'platform_agent_storage_size = "1Ti"\n'),
                ({"PLATFORM_AGENT_STORAGE_SIZE": "64Ti"}, 'platform_agent_storage_size = "64Ti"\n'),
                ({"PLATFORM_AGENT_STORAGE_SIZE": "67108864Mi"}, 'platform_agent_storage_size = "67108864Mi"\n'),
            ):
                with self.subTest(env=env):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(expected, dest.read_text())

    def test_tfvars_refuse_a_malformed_platform_agent_storage_size(self):
        # The generator is the installer's only check on the value: it names
        # the key and writes nothing, rather than leave the variable's
        # validation to refuse it at plan.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value in ("0Gi", "80", "80G", "1.5Ti", "-10Gi", "080Gi", "80Gi ", "65Ti", "65537Gi", "99999999999Ti"):
                with self.subTest(value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", "PLATFORM_AGENT_STORAGE_SIZE": value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(
                        f"PLATFORM_AGENT_STORAGE_SIZE='{value}' is not a whole number of Mi, Gi or Ti above zero",
                        proc.stderr,
                    )
                    self.assertIn("Fix it in install.env, or on a first install, in the value this shell exports.", proc.stderr)
                    self.assertFalse(dest.exists(), "no tfvars is written for a value Terraform would refuse")

    def test_load_install_env_reads_the_storage_size_from_the_file_alone(self):
        # An inherited size would grow the claims for one run, and the next run
        # from a clean shell would drop the field again; the file's own key
        # still loads.
        with tempfile.TemporaryDirectory() as tmp:
            silent = pathlib.Path(tmp) / "silent.env"
            silent.write_text("PROJECT_ID=p\n")
            recorded = pathlib.Path(tmp) / "recorded.env"
            recorded.write_text("PLATFORM_AGENT_STORAGE_SIZE=80Gi\n")
            for file, expected in ((silent, "SIZE=[]"), (recorded, "SIZE=[80Gi]")):
                with self.subTest(file=file.name):
                    proc = self._run(
                        f'load_install_env "{file}"; echo "SIZE=[${{PLATFORM_AGENT_STORAGE_SIZE:-}}]"',
                        env={"PLATFORM_AGENT_STORAGE_SIZE": "120Gi"},
                    )
                    self.assertIn(expected, proc.stdout, proc.stderr)

    def test_a_recorded_storage_size_is_carried_into_the_regenerated_tfvars(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp) / "terraform.tfvars"
            recorded = pathlib.Path(tmp) / "recorded.env"
            recorded.write_text("PLATFORM_AGENT_STORAGE_SIZE=80Gi\n")
            silent = pathlib.Path(tmp) / "silent.env"
            silent.write_text("PROJECT_ID=test-project\n")
            for file, exported, expected in (
                (recorded, "", 'platform_agent_storage_size = "80Gi"\n'),
                (recorded, "120Gi", 'platform_agent_storage_size = "80Gi"\n'),
                (silent, "120Gi", 'platform_agent_storage_size = "50Gi"\n'),
            ):
                with self.subTest(file=file.name, exported=exported):
                    proc = self._run(
                        f'load_install_env "{file}"; write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", "PLATFORM_AGENT_STORAGE_SIZE": exported},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(expected, dest.read_text())


    # ── PLATFORM_AGENT_SIZING_PROFILE: spec.deployment.sizingProfile ─────────

    def test_tfvars_carry_the_platform_agent_sizing_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            for env_vars, expected in (
                ({}, 'platform_agent_sizing_profile = "auto"\n'),
                ({"PLATFORM_AGENT_SIZING_PROFILE": ""}, 'platform_agent_sizing_profile = "auto"\n'),
                ({"PLATFORM_AGENT_SIZING_PROFILE": "small"}, 'platform_agent_sizing_profile = "small"\n'),
                ({"PLATFORM_AGENT_SIZING_PROFILE": "medium"}, 'platform_agent_sizing_profile = "medium"\n'),
                ({"PLATFORM_AGENT_SIZING_PROFILE": "fleet"}, 'platform_agent_sizing_profile = "fleet"\n'),
                ({"PLATFORM_AGENT_SIZING_PROFILE": "auto"}, 'platform_agent_sizing_profile = "auto"\n'),
            ):
                with self.subTest(env_vars=env_vars):
                    dest = pathlib.Path(tmp) / f"{env_vars.get('PLATFORM_AGENT_SIZING_PROFILE', 'unset') or 'empty'}.tfvars"
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", **env_vars},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(expected, dest.read_text())

    def test_tfvars_refuse_a_malformed_platform_agent_sizing_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("large", "autoscaling", "AUTO"):
                with self.subTest(bad=bad):
                    dest = pathlib.Path(tmp) / f"bad-{bad}.tfvars"
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", "PLATFORM_AGENT_SIZING_PROFILE": bad},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"PLATFORM_AGENT_SIZING_PROFILE='{bad}'", proc.stderr)
                    self.assertFalse(dest.exists())

    def test_load_install_env_reads_the_sizing_profile_from_the_file_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            silent = pathlib.Path(tmp) / "silent.env"
            silent.write_text("PROJECT_ID=p\n")
            recorded = pathlib.Path(tmp) / "recorded.env"
            recorded.write_text("PLATFORM_AGENT_SIZING_PROFILE=medium\n")
            for file, expected in ((silent, "PROFILE=[]"), (recorded, "PROFILE=[medium]")):
                with self.subTest(file=file.name):
                    proc = self._run(
                        f'load_install_env "{file}"; echo "PROFILE=[${{PLATFORM_AGENT_SIZING_PROFILE:-}}]"',
                        env={"PLATFORM_AGENT_SIZING_PROFILE": "fleet"},
                    )
                    self.assertIn(expected, proc.stdout, proc.stderr)


    _LOUD_PRINTS = 'print_warning() { echo "WARN: $*"; }\nprint_info() { echo "INFO: $*"; }\n'

    def test_a_today_recorded_install_is_refused_for_an_email_in_slack_allowed_users(self):
        # A leftover PLATFORM_AGENT_MODE=today is not read: the install meets the
        # gateway's rule like any other.
        proc = self._run(f"{self._LOUD_PRINTS}PLATFORM_AGENT_MODE=today SLACK_ENABLED=true GOOGLE_CHAT_ENABLED=false "
                         'SLACK_ALLOWED_USERS=alice@example.com SLACK_BOT_TOKEN=xoxb-1; refuse_slack_gateway_settings_from_env; echo "rc=$?"')
        self.assertIn("SLACK_ALLOWED_USERS holds entries that look like emails", proc.stdout + proc.stderr)
        self.assertIn("rc=1", proc.stdout)

    def test_a_today_chat_install_with_no_home_channel_key_is_warned(self):
        proc = self._run(f"{self._LOUD_PRINTS}PLATFORM_AGENT_MODE=today GOOGLE_CHAT_ENABLED=true SLACK_ENABLED=false GOOGLE_CHAT_HOME_CHANNEL=; "
                         'warn_gateway_home_channel_unset_from_env; echo "KEY=$GATEWAY_HOME_CHANNEL_UNSET_KEY"')
        self.assertIn("WARN:", proc.stdout)
        self.assertIn("KEY=GOOGLE_CHAT_HOME_CHANNEL", proc.stdout)

    def test_tfvars_gvisor_on_autopilot_asks_for_runtime_class_only(self):
        # enable_gvisor_node_pool fails the plan on Autopilot, which ships the
        # gvisor RuntimeClass natively. Passing ENABLE_GVISOR straight through
        # made --enable-gvisor=true unusable there rather than sandboxing the agent.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
                describe_stub=_autopilot_describe_stub(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_gvisor_node_pool    = false", content)
            self.assertIn('agent_runtime_class        = "gvisor"', content)

    def test_tfvars_gvisor_on_a_fresh_autopilot_create_skips_the_version_probe(self):
        # There is no cluster to describe yet, so the floor check would only
        # ever produce its "could not read the version" warning. A cluster
        # created now comes up on its release channel's current version.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                'print_warning() { echo "WARN: $*" >&2; }; '
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "ENABLE_GVISOR": "true",
                    "CLUSTER_MODE": "autopilot",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertNotIn("Could not read the GKE version", proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_gvisor_node_pool    = false", content)
            self.assertIn('agent_runtime_class        = "gvisor"', content)

    def test_tfvars_gvisor_on_autopilot_below_the_version_floor_aborts(self):
        # Autopilot's gvisor RuntimeClass has a version floor, and a cluster
        # under it takes the whole apply before failing on a missing agent
        # Deployment. Abort while nothing has been applied.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
            describe_stub=_autopilot_describe_stub("1.26.9-gke.9999"),
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("1.26.9-gke.9999", proc.stderr)
        self.assertIn("1.27.4-gke.800", proc.stderr)

    def test_tfvars_gvisor_on_autopilot_warns_when_the_version_is_unreadable(self):
        # An unparseable version is "unknown", not "too old": say so and carry
        # on rather than blocking an install on a gcloud output change.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                'print_warning() { echo "WARN: $*" >&2; }; '
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
                describe_stub=_autopilot_describe_stub(""),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("Could not read the GKE version", proc.stderr)
            self.assertIn('agent_runtime_class        = "gvisor"', dest.read_text())

    def test_tfvars_gvisor_on_standard_does_not_check_the_autopilot_floor(self):
        # The floor is Autopilot's. On Standard the node pool carries the
        # RuntimeClass, so an old cluster there must not be rejected by it.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
                describe_stub=(
                    'case "$*" in\n'
                    "  *currentMasterVersion*) printf '1.24.0-gke.100\\n' ;;\n"
                    "  *) printf '\\n' ;;\n"
                    "esac\n"
                    "exit 0"
                ),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("enable_gvisor_node_pool    = true", dest.read_text())

    def _tfvars_unset_gvisor(self, pools_behaviour, autopilot=False, env_extra=None, state=None):
        # An existing cluster (the describe answers), with `node-pools list`
        # answering pools_behaviour, and no ENABLE_GVISOR unless env_extra
        # sets one.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                # The harness stubs the printers silent; these two say what
                # the resolver tells the operator.
                'print_info() { echo "INFO: $*" >&2; }; print_warning() { echo "WARN: $*" >&2; }; '
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", **(env_extra or {})},
                describe_stub=_autopilot_describe_stub() if autopilot else "printf '\\n'; exit 0",
                gcloud_extra_cases=f'  *"node-pools list"*) {pools_behaviour} ;;\n',
                **({"gcloud_stdout": state} if state is not None else {}),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            return proc, dest.read_text()

    def test_tfvars_unset_gvisor_keeps_a_live_standard_gvisor_pool(self):
        # #5824: a supplied install.env with no ENABLE_GVISOR, on a Standard
        # install that install.sh had built with the pool (the fresh-install
        # default), planned the pool's destruction on the next upgrade.
        proc, content = self._tfvars_unset_gvisor("printf 'default-pool\\ngvisor-pool\\n'")
        self.assertIn("enable_gvisor_node_pool    = true", content)
        self.assertIn('agent_runtime_class        = "gvisor"', content)
        self.assertIn("runs the gVisor pool 'gvisor-pool', so this run keeps it", proc.stderr)

    def test_tfvars_unset_gvisor_reads_a_standard_cluster_without_the_pool_as_off(self):
        proc, content = self._tfvars_unset_gvisor("printf 'default-pool\\n'")
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertIn('agent_runtime_class        = ""', content)

    def test_tfvars_unset_gvisor_warns_when_the_pools_cannot_be_listed(self):
        proc, content = self._tfvars_unset_gvisor("echo 'ERROR: permission denied' >&2; exit 1")
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertIn("could not be listed", proc.stderr)
        self.assertIn("refuses to destroy a gVisor pool it finds in state", proc.stderr)

    def test_tfvars_unset_gvisor_on_autopilot_without_state_keeps_the_sandbox(self):
        # No state to read: Autopilot has no pool to list, so the sandbox a
        # fresh install defaults on stays on; only an explicit false turns it off.
        proc, content = self._tfvars_unset_gvisor("printf 'should-not-be-asked\\n'", autopilot=True)
        self.assertIn('agent_runtime_class        = "gvisor"', content)
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertIn("keeps the agent sandboxed on Autopilot", proc.stderr)

    @staticmethod
    def _release_state(runtime_class, extra_values=None, quote='"', cluster="autopilot",
                       shell_sandbox_runtime_class=None):
        q = quote
        if shell_sandbox_runtime_class is None:
            values = (f'{q}platformAgent{q}:\n  {q}deployment{q}:\n    {q}availability{q}:\n'
                      f'      {q}runtimeClassName{q}: {q}{runtime_class}{q}\n'
                      f'{q}harness{q}:\n  {q}enabled{q}: true\n')
        else:
            values = (f'{q}platformAgent{q}:\n  {q}deployment{q}:\n    {q}availability{q}:\n'
                      f'      {q}runtimeClassName{q}: {q}{runtime_class}{q}\n'
                      f'  {q}harness{q}:\n    {q}experimental{q}:\n      {q}shellSandbox{q}:\n'
                      f'        {q}runtimeClassName{q}: {q}{shell_sandbox_runtime_class}{q}\n')
        return _state_doc([
            {"mode": "managed", "type": "google_container_cluster", "name": cluster,
             "instances": [_cluster_instance()]},
            {"mode": "managed", "type": "helm_release", "name": "kube_agents",
             "instances": [{"attributes": {"values": [values] + (extra_values or [])}}]},
        ])

    def test_tfvars_unset_gvisor_reads_only_the_agents_own_runtime_class(self):
        # extra_helm_values is the second document; a runtimeClassName placed
        # there rather than in the composition's own values[0] is ignored.
        extra = '"harness":\n  "experimental":\n    "shellSandbox":\n      "runtimeClassName": "gvisor"\n'
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True,
                                                  state=self._release_state("", extra_values=[extra]))
        self.assertIn('agent_runtime_class        = ""', content)

    def test_tfvars_unset_gvisor_on_autopilot_reads_shell_sandbox_runtime_class_in_state(self):
        # Current installs record gvisor under harness.experimental.shellSandbox
        # in values[0] while leaving deployment.availability.runtimeClassName
        # empty; upgrades with ENABLE_GVISOR unset must keep gVisor on.
        state = self._release_state("", shell_sandbox_runtime_class="gvisor")
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True, state=state)
        self.assertIn('agent_runtime_class        = "gvisor"', content)
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertIn("Terraform state runs the agent sandboxed", proc.stderr)

    def test_tfvars_unset_gvisor_ignores_custom_gvisor_prefixed_runtime_class(self):
        state = self._release_state("", shell_sandbox_runtime_class="gvisor-custom")
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True, state=state)
        self.assertIn('agent_runtime_class        = ""', content)

    def test_tfvars_unset_gvisor_reads_a_single_quoted_release(self):
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True,
                                                  state=self._release_state("gvisor", quote="\x27"))
        self.assertIn('agent_runtime_class        = "gvisor"', content)

    def test_tfvars_unset_gvisor_trusts_a_standard_state_without_the_pool(self):
        # The state holds the release and no pool: a live pool it does not
        # record is not this install's, and planning it would 409.
        proc, content = self._tfvars_unset_gvisor("printf 'default-pool\\ngvisor-pool\\n'",
                                                  state=self._release_state("", cluster="standard"))
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertNotIn("so this run keeps it", proc.stderr)

    def test_tfvars_unset_gvisor_on_autopilot_keeps_a_sandbox_the_state_records(self):
        # A fresh Autopilot install defaults the sandbox on too
        # (install.defaults.env DEFAULT_ENABLE_GVISOR); its release renders
        # runtimeClassName gvisor, and reading a missing key as off would turn
        # the sandbox off on upgrade.
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True,
                                                  state=self._release_state("gvisor"))
        self.assertIn('agent_runtime_class        = "gvisor"', content)
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertIn("Terraform state runs the agent sandboxed", proc.stderr)

    def test_tfvars_unset_gvisor_on_autopilot_reads_an_unsandboxed_release_as_off(self):
        proc, content = self._tfvars_unset_gvisor("exit 1", autopilot=True,
                                                  state=self._release_state(""))
        self.assertIn('agent_runtime_class        = ""', content)

    def test_tfvars_unset_gvisor_reads_a_pool_in_state_without_listing(self):
        state = _state_doc([
            {"mode": "managed", "type": "google_container_cluster", "name": "standard",
             "instances": [_cluster_instance()]},
            {"module": "module.gke_cluster", "mode": "managed", "type": "google_container_node_pool",
             "name": "gvisor", "instances": [{"attributes": {"name": "gvisor-pool"}}]},
        ])
        proc, content = self._tfvars_unset_gvisor("echo 'should not be asked' >&2; exit 1", state=state)
        self.assertIn("enable_gvisor_node_pool    = true", content)
        self.assertNotIn("could not be listed", proc.stderr)

    def test_tfvars_explicit_gvisor_false_is_not_overruled_by_a_live_pool(self):
        # An explicit value wins: uninstall.sh exports false on purpose, and
        # an operator's ENABLE_GVISOR="false" is theirs to make (the apply's
        # pool guard asks them to confirm the destroy).
        proc, content = self._tfvars_unset_gvisor("printf 'default-pool\\ngvisor-pool\\n'",
                                                  env_extra={"ENABLE_GVISOR": "false"})
        self.assertIn("enable_gvisor_node_pool    = false", content)
        self.assertNotIn("so this run keeps it", proc.stderr)

    def test_tfvars_leaves_the_agent_unsandboxed_when_gvisor_is_unset(self):
        # install.sh owns the default-on policy and always exports the result
        # before calling this, so an unset ENABLE_GVISOR here is a caller
        # reading an install that already exists. With no gVisor pool in the
        # cluster's listing (this stub lists none), that install is not
        # sandboxed, and the generator must agree with the running cluster.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_gvisor_node_pool    = false", content)
            self.assertIn('agent_runtime_class        = ""', content)

    def test_tfvars_unset_gvisor_on_a_sub_floor_autopilot_keeps_the_sandbox_and_its_floor(self):
        # With no ENABLE_GVISOR and no state to read, an existing Autopilot
        # install keeps the sandbox (#5824: only an explicit false turns it
        # off), so the version floor applies. uninstall.sh is not exposed: it
        # exports ENABLE_GVISOR=false itself before calling this (uninstall.sh,
        # "export ENABLE_GVISOR=\"false\""), which
        # test_tfvars_gvisor_off_clears_the_floor_on_a_sub_floor_autopilot covers.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub=_autopilot_describe_stub("1.26.9-gke.9999"),
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("1.27.4-gke.800", proc.stderr)

    def test_uninstall_exports_gvisor_false_before_rendering(self):
        text = (_REPO_ROOT / "uninstall.sh").read_text()
        export = text.index('export ENABLE_GVISOR="false"')
        calls = [i for i in range(len(text)) if text.startswith("write_tfvars_from_state", i)
                 and not text[text.rfind("\n", 0, i) + 1:i].lstrip().startswith("#")]
        self.assertTrue(calls, "uninstall.sh renders no tfvars")
        self.assertLess(export, min(calls), "the export must come before every render")

    def _tfvars(self, env, **run_kwargs):
        """Generate a terraform.tfvars and return its text.

        The generator writes `<dest>.tmp` and renames it into place, so the
        destination has to be a real path in a writable directory.

        `run_kwargs` reach `_run`, for a caller that needs a different stub
        than the defaults — `_drift_tfvars` wants an Autopilot cluster.
        """
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env, **run_kwargs)
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            return dest.read_text()

    def test_memory_provider_is_derived_from_the_recorded_mode(self):
        """install.env records MEMORY; the tfvars carry memory_provider.

        upgrade.sh and the Day-2 menu load the file and never pass through
        install.sh's parameter block, so with only MEMORY set the generator
        used to fall through to multiuser_memory and the apply deleted a
        Hindsight install's API server and Postgres.
        """
        for mode, provider in (
            ("hindsight", "kube_agents_memory"),
            ("off", "none"),
            ("file", "multiuser_memory"),
        ):
            with self.subTest(mode=mode):
                self.assertIn(
                    f'memory_provider          = "{provider}"',
                    self._tfvars(env={"API_SERVER_KEY": "k", "MEMORY": mode}),
                )

    def test_an_explicit_memory_provider_still_wins_over_the_mode(self):
        """install.sh exports MEMORY_PROVIDER on its own run; that is the
        more specific answer and the mode must not override it."""
        self.assertIn(
            'memory_provider          = "kube_agents_memory"',
            self._tfvars(
                env={
                    "API_SERVER_KEY": "k",
                    "MEMORY": "file",
                    "MEMORY_PROVIDER": "kube_agents_memory",
                }
            ),
        )

    def test_memory_provider_falls_back_when_nothing_is_recorded(self):
        """Neither name set — the project default, not an empty string."""
        self.assertIn(
            'memory_provider          = "multiuser_memory"',
            self._tfvars(env={"API_SERVER_KEY": "k"}),
        )

    # `kubectl get … --ignore-not-found -o name` prints the object's own
    # name when it is there and nothing at all when the API server says it
    # is not, which is how the probe tells the two apart. Exiting 0 in
    # silence, as this stub used to, is the *absent* answer.
    _HINDSIGHT_KUBECTL = (
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        '  *"current-context"*) echo "gke_test-project_us-central1_test-cluster"; exit 0 ;;\n'
        '  *"get statefulset hindsight-postgresql"*"--context gke_test-project_us-central1_test-cluster"*)\n'
        '    echo "statefulset.apps/hindsight-postgresql"; exit 0 ;;\n'
        "esac\n"
        "exit 1\n"
    )

    def test_memory_provider_preserves_live_hindsight_on_existing_cluster_when_unspecified(self):
        """When neither MEMORY nor MEMORY_PROVIDER is set (e.g., a non-interactive
        re-install without install.env or --memory), write_tfvars_from_state probes
        the live cluster and preserves kube_agents_memory if Hindsight is deployed,
        while still respecting an explicit MEMORY=file override."""
        hindsight_kubectl = self._HINDSIGHT_KUBECTL
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$? provider=${{MEMORY_PROVIDER:-}}"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf 'True\\n'; exit 0",
                kubectl_script=hindsight_kubectl,
            )
            self.assertIn("rc=0 provider=kube_agents_memory", proc.stdout, proc.stderr)
            self.assertIn('memory_provider          = "kube_agents_memory"', dest.read_text())

            # An explicit MEMORY=file (--memory=file or install.env) still wins.
            proc_explicit = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$? provider=${{MEMORY_PROVIDER:-}}"',
                env={"API_SERVER_KEY": "k", "MEMORY": "file"},
                describe_stub="printf 'True\\n'; exit 0",
                kubectl_script=hindsight_kubectl,
            )
            self.assertIn("rc=0", proc_explicit.stdout, proc_explicit.stderr)
            self.assertIn('memory_provider          = "multiuser_memory"', dest.read_text())

    def test_found_hindsight_is_called_preserved_only_to_a_caller_that_applies(self):
        """The found arm is said per caller, as the could-not-ask arm is.

        install.sh and upgrade.sh opt in and apply next, so "preserved … to
        replace it" is true for them. uninstall.sh does not opt in and runs
        lifecycle.sh destroy straight after generating, so telling it the
        database is kept would be false; it gets the same provider with a
        statement that holds for a teardown too.
        """
        for label, extra_env, expected, forbidden in (
            ("applier", {"KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"}, "so it is preserved", None),
            ("teardown", {}, "to match the live install", "preserved"),
        ):
            with self.subTest(caller=label), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    'print_info() { echo "INFO: $*" >&2; }; '
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env={"API_SERVER_KEY": "k", **extra_env},
                    describe_stub="printf 'True\\n'; exit 0",
                    kubectl_script=self._HINDSIGHT_KUBECTL,
                )
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertIn('memory_provider          = "kube_agents_memory"', dest.read_text())
                self.assertIn("This cluster runs the Hindsight memory store", proc.stderr)
                self.assertIn(expected, proc.stderr)
                if forbidden:
                    self.assertNotIn(forbidden, proc.stderr)

    # ── the live Hindsight probe: found / confirmed absent / could not ask ───
    #
    # The third outcome is the point of these. Reading "could not ask" as
    # "not deployed" writes memory_provider = "multiuser_memory" and the apply
    # deletes hindsight-postgresql and the volume holding the database.

    # What gke_context_name() builds from _run's exported coordinates.
    _THIS_CLUSTERS_CONTEXT = "gke_test-project_us-central1_test-cluster"

    def _kubectl_that_cannot_answer(self):
        """kubectl is pointed at this cluster but its reads fail for a reason
        that is not NotFound — the shape of an expired credential, a 403, a
        missing auth plugin, or an API server that times out."""
        return (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            f'  *"current-context"*) echo "{self._THIS_CLUSTERS_CONTEXT}"; exit 0 ;;\n'
            "esac\n"
            'echo "Unable to connect to the server: dial tcp 10.0.0.2:443: i/o timeout" >&2\n'
            "exit 1\n"
        )

    def _kubectl_that_says_not_found(self):
        """kubectl is pointed at this cluster and the API server answers
        NotFound for both objects — a real, trustworthy absence."""
        return (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            f'  *"current-context"*) echo "{self._THIS_CLUSTERS_CONTEXT}"; exit 0 ;;\n'
            "esac\n"
            'echo "Error from server (NotFound): the server could not find the requested resource" >&2\n'
            "exit 1\n"
        )

    def test_memory_probe_refuses_an_applying_caller_when_the_cluster_cannot_be_asked(self):
        """A kubectl failure that is not NotFound must stop install.sh and
        upgrade.sh rather than default to multiuser_memory."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                'print_info() { echo "INFO: $*" >&2; }; '
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"API_SERVER_KEY": "k", "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"},
                describe_stub="printf 'True\\n'; exit 0",
                kubectl_script=self._kubectl_that_cannot_answer(),
            )
            self.assertIn("rc=1", proc.stdout, proc.stderr)
            self.assertIn("Cannot tell whether this cluster runs the Hindsight", proc.stderr)
            # The reason reaches the operator, not just the verdict.
            self.assertIn("i/o timeout", proc.stderr)
            # The remedy has to work for whoever hit it: upgrade.sh has no
            # --memory flag, so recording MEMORY is what gets named first.
            self.assertIn("MEMORY=hindsight|file|off", proc.stderr)
            # And nothing was written: a refusal that leaves tfvars behind is a
            # refusal the next run reads as configuration.
            self.assertFalse(dest.exists(), proc.stderr)

    def test_memory_probe_warns_rather_than_refuses_for_a_caller_that_did_not_opt_in(self):
        """uninstall.sh does not opt in: a destroy removes the store either
        way, and an install has to keep a working way to remove itself."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                'print_warning() { echo "WARN: $*" >&2; }; '
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"API_SERVER_KEY": "k"},
                describe_stub="printf 'True\\n'; exit 0",
                kubectl_script=self._kubectl_that_cannot_answer(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("Could not tell whether this cluster runs the Hindsight", proc.stderr)
            self.assertIn('memory_provider          = "multiuser_memory"', dest.read_text())

    def test_memory_probe_takes_a_definite_no_on_both_objects_as_a_real_absence(self):
        """The one answer that does mean "no Hindsight here" still defaults,
        and does it quietly — otherwise every ordinary install warns.

        Two shapes, because --ignore-not-found changed which one is common: a
        current kubectl exits 0 and prints nothing, while the API server's own
        "Error from server (NotFound)" still arrives from older builds and for
        a namespace that does not exist, where --ignore-not-found does not
        apply. Both are the server having answered; neither may warn."""
        shapes = {
            "silent under --ignore-not-found": (
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f'  *"current-context"*) echo "{self._THIS_CLUSTERS_CONTEXT}"; exit 0 ;;\n'
                "esac\n"
                "exit 0\n"
            ),
            "Error from server (NotFound)": self._kubectl_that_says_not_found(),
        }
        for shape, kubectl_script in shapes.items():
            with self.subTest(shape=shape), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    'print_warning() { echo "WARN: $*" >&2; }; '
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env={"API_SERVER_KEY": "k", "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"},
                    describe_stub="printf 'True\\n'; exit 0",
                    kubectl_script=kubectl_script,
                )
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertNotIn("Hindsight", proc.stderr)
                self.assertIn('memory_provider          = "multiuser_memory"', dest.read_text())

    def test_memory_probe_is_not_fooled_by_a_failure_that_merely_says_not_found(self):
        """The regression this probe exists for. A workstation without the GKE
        auth plugin fails with "executable gke-gcloud-auth-plugin not found" —
        no API server was reached at all, but a substring match for "not found"
        scores the whole cluster as having no Hindsight and the apply deletes
        the database. Only the API server's own "Error from server (NotFound)"
        is an absence."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            no_auth_plugin = (
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f'  *"current-context"*) echo "{self._THIS_CLUSTERS_CONTEXT}"; exit 0 ;;\n'
                "esac\n"
                'echo "Unable to connect to the server: getting credentials: exec: '
                'executable gke-gcloud-auth-plugin not found" >&2\n'
                "exit 1\n"
            )
            proc = self._run(
                'print_info() { echo "INFO: $*" >&2; }; '
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"API_SERVER_KEY": "k", "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"},
                describe_stub="printf 'True\\n'; exit 0",
                kubectl_script=no_auth_plugin,
            )
            self.assertIn("rc=1", proc.stdout, proc.stderr)
            self.assertIn("Cannot tell whether this cluster runs the Hindsight", proc.stderr)
            self.assertIn("gke-gcloud-auth-plugin", proc.stderr)
            self.assertFalse(dest.exists(), proc.stderr)

    def test_memory_probe_does_not_run_at_all_for_a_cluster_that_does_not_exist(self):
        """A first install has nothing to preserve, and must not be stopped by
        a question about a cluster that is not there yet."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"API_SERVER_KEY": "k", "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"},
                kubectl_script=self._kubectl_that_cannot_answer(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('memory_provider          = "multiuser_memory"', dest.read_text())

    def test_memory_probe_fetches_credentials_for_a_terraform_managed_cluster(self):
        """The `get-credentials` gate in write_tfvars_from_state is `cluster_exists = "true"`,
        not `create_cluster = "false"`.

        On a Terraform-managed cluster (`gcloud_stdout=MANAGED_CLUSTER_STATE`,
        so `create_cluster = "true"` and `cluster_exists = "true"`), an
        adoption-only gate (`create_cluster = "false"`) skips `get-credentials`
        and leaves `live_hindsight_state` without a kubeconfig context for the
        cluster it needs to probe. Here `kubectl config current-context` only
        reports the cluster's context after `gcloud container clusters
        get-credentials` has actually run.
        """
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            cred_marker = pathlib.Path(out_dir) / "credentials.fetched"
            extra_cases = (
                f'  *"get-credentials --help"*) exit 0 ;;\n'
                f'  *"get-credentials"*) : > "{cred_marker}"; exit 0 ;;\n'
            )
            kubectl_requiring_get_credentials = (
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                f'  *"current-context"*) [ -f "{cred_marker}" ] && echo "{self._THIS_CLUSTERS_CONTEXT}"; exit 0 ;;\n'
                '  *"statefulset hindsight-postgresql"*) echo "statefulset.apps/hindsight-postgresql"; exit 0 ;;\n'
                "esac\n"
                "exit 1\n"
            )
            proc = self._run(
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"API_SERVER_KEY": "k", "KUBE_AGENTS_REQUIRE_MEMORY_ANSWER": "true"},
                gcloud_stdout=MANAGED_CLUSTER_STATE,
                describe_stub="printf 'True\\n'; exit 0",
                gcloud_extra_cases=extra_cases,
                kubectl_script=kubectl_requiring_get_credentials,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertTrue(cred_marker.exists(), "get-credentials was not called for a Terraform-managed cluster")
            tfvars = dest.read_text()
            self.assertIn("create_cluster             = true", tfvars)
            self.assertIn('memory_provider          = "kube_agents_memory"', tfvars)

    def test_the_generators_credentials_fetch_asks_for_the_dns_endpoint(self):
        """Without --dns-endpoint the fetch fails on a DNS-endpoint-only
        cluster, the context gate misses, and every check that gate protects is
        skipped against a cluster `terraform apply` reaches fine."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            recorded = pathlib.Path(out_dir) / "get-credentials.args"
            # A gcloud that supports the flag, and a cluster publishing a DNS
            # endpoint that accepts external traffic. `describe` answers on the
            # --format it is given, as the real one does.
            extra_cases = (
                f'  *"get-credentials --help"*) echo "  --dns-endpoint"; exit 0 ;;\n'
                f'  *"get-credentials"*) printf \'%s\\n\' "$*" >> "{recorded}"; exit 0 ;;\n'
            )
            describe_stub = (
                'case "$*" in\n'
                "  *dnsEndpointConfig*) printf 'gke-abc.us-central1.gke.goog\\tTrue\\n'; exit 0 ;;\n"
                "esac\n"
                "printf 'True\\n'; exit 0"
            )
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "MEMORY": "file"},
                describe_stub=describe_stub,
                gcloud_extra_cases=extra_cases,
                kubectl_script=self._kubectl_that_says_not_found(),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertTrue(recorded.exists(), f"get-credentials never ran: {proc.stderr}")
            self.assertIn("--dns-endpoint", recorded.read_text())

    def test_tfvars_autopilot_floor_names_a_way_out_for_every_caller(self):
        # The abort's remedy has to work for whoever hit it. --enable-gvisor=false is
        # install.sh's; upgrade.sh rejects that flag and reads install.env
        # instead, so naming only the flag sends its callers to a dead end.
        proc = self._run(
            # _PRINT_STUBS swallows print_info, and the way out is printed
            # there rather than beside the error.
            'print_info() { echo "INFO: $*" >&2; }; '
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "true"},
            describe_stub=_autopilot_describe_stub("1.26.9-gke.9999"),
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("--enable-gvisor=false", proc.stderr)
        self.assertIn("install.env", proc.stderr)

    def test_tfvars_gvisor_off_clears_the_floor_on_a_sub_floor_autopilot(self):
        # The composition uninstall.sh relies on: an explicit false must skip
        # the floor check, not merely the tfvars values. The unset case above
        # only covers a teardown from a fresh clone with no install.env; the
        # ordinary teardown loads one saying "true" and uninstall.sh exports
        # false over it, which is this row.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "false"},
            describe_stub=_autopilot_describe_stub("1.26.9-gke.9999"),
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("1.27.4-gke.800", proc.stderr)

    def test_tfvars_with_gvisor_off_sets_neither(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "ENABLE_GVISOR": "false"},
                describe_stub="printf '\\n'; exit 0",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_gvisor_node_pool    = false", content)
            self.assertIn('agent_runtime_class        = ""', content)

    def test_gke_version_at_least_orders_the_gke_suffix_numerically(self):
        # gke.800 is older than gke.1500, which a lexical compare gets backwards.
        cases = {
            "1.27.4-gke.800 1.27.4-gke.800": "0",
            "1.27.4-gke.1500 1.27.4-gke.800": "0",
            "1.30.11-gke.1131000 1.27.4-gke.800": "0",
            "1.28.1-gke.100 1.27.4-gke.800": "0",
            "1.27.4-gke.700 1.27.4-gke.800": "1",
            "1.27.3-gke.1700 1.27.4-gke.800": "1",
            "1.26.9-gke.9999 1.27.4-gke.800": "1",
        }
        for pair, want in cases.items():
            with self.subTest(pair=pair):
                proc = self._run(f"gke_version_at_least {pair}; echo \"rc=$?\"")
                self.assertIn(f"rc={want}", proc.stdout, proc.stderr)

    def test_tfvars_refuses_to_guess_on_a_transient_describe_failure(self):
        # Anything other than NOT_FOUND must abort: reading an auth expiry or
        # network blip as "cluster absent" regenerates standard/create=true
        # against a live Autopilot install and plans its replacement.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub='echo "ERROR: (gcloud) PERMISSION_DENIED: token expired" >&2; exit 1',
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Could not probe cluster", proc.stderr)

    _API_DISABLED_IN = (
        'echo "ERROR: (gcloud.container.clusters.describe) ResponseError: code=403, '
        "message=Kubernetes Engine API has not been used in project {project} before or it is disabled. "
        'Enable it by visiting https://console.developers.google.com/apis/api/container.googleapis.com/overview?project={project} then retry." >&2; exit 1'
    )

    def test_tfvars_reads_a_disabled_gke_api_in_the_target_project_as_absence(self):
        # A fresh project's first install: the Kubernetes Engine API is off, so
        # no cluster can exist there, and the apply enables the API before it
        # creates one. The generator must not refuse this as an unreadable
        # cluster (the pool's new projects and a fresh standalone project both
        # stopped here on 2026-11-13 and 2026-11-16).
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub=self._API_DISABLED_IN.format(project="test-project"),
        )
        # The harness stubs print_info, so the absence line is not readable
        # here; the exit code and the missing refusal are the assertion.
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("Could not probe cluster", proc.stderr)

    def test_tfvars_reads_a_disabled_gke_api_named_by_project_number_as_absence(self):
        # gcloud names the project by number in the ErrorInfo consumer line.
        stub = (
            'echo "ERROR: (gcloud.container.clusters.describe) PERMISSION_DENIED: SERVICE_DISABLED" >&2; '
            'echo "  consumer: projects/123456789" >&2; exit 1'
        )
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "PROJECT_NUMBER": "123456789"},
            describe_stub=stub,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("Could not probe cluster", proc.stderr)

    def test_tfvars_refuses_a_disabled_gke_api_that_names_no_project(self):
        # A bare SERVICE_DISABLED with no project named (a quota-project
        # refusal without its consumer line) says nothing about the target.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub='echo "ERROR: (gcloud.container.clusters.describe) PERMISSION_DENIED: SERVICE_DISABLED" >&2; exit 1',
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Could not probe cluster", proc.stderr)

    def test_tfvars_reads_a_disabled_gke_api_named_by_number_in_the_message_as_absence(self):
        # The message line itself can carry the number rather than the id.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k", "PROJECT_NUMBER": "123456789"},
            describe_stub=self._API_DISABLED_IN.format(project="123456789"),
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("Could not probe cluster", proc.stderr)

    def test_tfvars_resolves_the_project_number_when_the_front_door_did_not_export_it(self):
        # upgrade.sh, uninstall.sh and the menu reach the generator before
        # PROJECT_NUMBER is exported; a refusal by number is then resolved
        # with one `projects describe`, and only for a refusal of that shape.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub=self._API_DISABLED_IN.format(project="123456789"),
            gcloud_extra_cases='  *"projects describe test-project"*) printf "123456789\\n"; exit 0 ;;\n',
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("Could not probe cluster", proc.stderr)

    def test_tfvars_refuses_when_the_disabled_gke_api_is_another_projects(self):
        # The refusal names the caller's quota project, not the target: it says
        # nothing about whether the target holds a cluster, so the generator
        # keeps refusing to guess.
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            env={"API_SERVER_KEY": "k"},
            describe_stub=self._API_DISABLED_IN.format(project="someone-elses-quota-project"),
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Could not probe cluster", proc.stderr)

    def test_tfvars_generation_recovers_credentials_from_live_secret(self):
        # PERSIST_SECRETS_ON_DISK=false leaves install.env without the keys; the
        # live Secret is their home, so the generator reads them back from it.
        recovered_b64 = "cmVjb3ZlcmVkLWtleQ=="  # base64("recovered-key")
        kubectl_stub = (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            # Recovery runs when the cluster exists, and the stub asserts that
            # the Secret read names this install's context explicitly.
            '  *"config current-context"*) printf "gke_test-project_us-central1_test-cluster" ;;\n'
            # One read of the whole Secret (-o json), on this install's context.
            f'  *"get secret platform-agent-secrets"*--context\\ gke_test-project_us-central1_test-cluster*"-o json"*) '
            f"printf '%s' '{{\"data\": {{\"API_SERVER_KEY\": \"{recovered_b64}\", \"SESSION_KV_SALT\": \"{recovered_b64}\", \"SESSION_KV_API_KEY\": \"{recovered_b64}\"}}}}' ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                kubectl_script=kubectl_stub,
                describe_stub=self._CLUSTER_EXISTS,
                gcloud_extra_cases="  *get-credentials*) exit 0 ;;\n",
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('api_server_key    = "recovered-key"', content)
            # SESSION_KV_* recover too: an adoption re-install must keep the
            # live salt or every chat identity re-pseudonymises.
            self.assertIn('session_kv_salt    = "recovered-key"', content)

    # ── #6126: a Secret read that fails is not an absent key ────────────────

    _CTX = "gke_test-project_us-central1_test-cluster"
    _ALL_SECRET_KEYS = ("API_SERVER_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                        "OPENAI_COMPATIBLE_API_KEY", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
                        "SESSION_KV_API_KEY", "SESSION_KV_SALT")

    def _secret_read_stub(self, read_arm, log=None, current_ctx=None):
        """kubectl on this install's context; the whole-Secret read runs read_arm."""
        rec = f'echo "$*" >> "{log}"; ' if log else ""
        return (
            "#!/usr/bin/env bash\n"
            f"{rec}"
            'case "$*" in\n'
            f'  *"config current-context"*) printf "{current_ctx or self._CTX}" ;;\n'
            f'  *"get secret platform-agent-secrets"*"-o json"*) {read_arm} ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
        )

    # The cluster probe finds the cluster: recovery runs only then.
    _CLUSTER_EXISTS = "printf 'False\\n'; exit 0"

    def _recover(self, read_arm, env=None, log=None, current_ctx=None, **run_kwargs):
        run_kwargs.setdefault("describe_stub", self._CLUSTER_EXISTS)
        run_kwargs.setdefault("gcloud_extra_cases", "  *get-credentials*) exit 0 ;;\n")
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                'print_warning() { echo "WARN: $*" >&2; }; print_error() { echo "ERROR: $*" >&2; }; '
                f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                env={"KUBE_AGENTS_REQUIRE_SECRET_ANSWER": "true", "SLACK_BOT_TOKEN": "", **(env or {})},
                kubectl_script=self._secret_read_stub(read_arm, log, current_ctx),
                **run_kwargs,
            )
            return proc, (dest.read_text() if dest.exists() else None)

    def test_a_timed_out_secret_read_stops_an_applying_run_rather_than_blank_keys(self):
        # The ka-today-1 failure: the read failed and SLACK_BOT_TOKEN went out
        # empty. An applying caller now stops, names what it couldn't recover,
        # and writes no tfvars for the apply to take.
        proc, tfvars = self._recover(
            'echo "Unable to connect to the server: net/http: request canceled (Client.Timeout exceeded)" >&2; exit 1')
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Could not read the live 'platform-agent-secrets' Secret", proc.stderr)
        self.assertIn("SLACK_BOT_TOKEN", proc.stderr)
        self.assertIn("Client.Timeout exceeded", proc.stderr)
        self.assertIsNone(tfvars, "tfvars were written after a failed Secret read")

    def test_an_rbac_denied_secret_read_stops_an_applying_run(self):
        proc, tfvars = self._recover(
            "echo 'Error from server (Forbidden): secrets \"platform-agent-secrets\" is forbidden: User \"u\" cannot get resource \"secrets\"' >&2; exit 1")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("(Forbidden)", proc.stderr)
        self.assertIsNone(tfvars)

    def test_a_key_absent_from_a_secret_that_was_read_is_absent(self):
        # A read that succeeded and lacks the key is a real absence: the run
        # goes on with it empty, and the keys the Secret holds are recovered.
        api = base64.b64encode(b"live-api-key").decode()
        proc, tfvars = self._recover(f"printf '%s' '{{\"data\": {{\"API_SERVER_KEY\": \"{api}\"}}}}'")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn('api_server_key    = "live-api-key"', tfvars)
        self.assertNotIn("xoxb", tfvars)

    def test_a_secret_that_does_not_exist_has_nothing_to_recover(self):
        # A first install onto an existing cluster: NotFound is a real answer.
        proc, tfvars = self._recover(
            "echo 'Error from server (NotFound): secrets \"platform-agent-secrets\" not found' >&2; exit 1",
            env={"API_SERVER_KEY": "k"})
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIsNotNone(tfvars)

    def test_a_caller_that_does_not_apply_warns_and_goes_on(self):
        # uninstall.sh doesn't opt in: a destroy has no use for the keys.
        proc, tfvars = self._recover(
            'echo "Unable to connect to the server: i/o timeout" >&2; exit 1',
            env={"KUBE_AGENTS_REQUIRE_SECRET_ANSWER": "", "API_SERVER_KEY": "k"})
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("WARN: Could not read the live 'platform-agent-secrets' Secret", proc.stderr)

    def test_no_secret_read_when_the_environment_holds_every_key(self):
        # An operator whose RBAC can't read Secrets runs by exporting them.
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "kubectl.log"
            log.touch()
            env = {k: "v" for k in self._ALL_SECRET_KEYS}
            proc, _ = self._recover('echo "Unable to connect" >&2; exit 1', env=env, log=log)
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertNotIn("get secret", log.read_text())

    def test_allow_empty_secret_keys_lets_named_keys_go_out_empty(self):
        # The one way to accept writing keys empty on purpose: every key the
        # failed read left unknown is named.
        missing = [k for k in self._ALL_SECRET_KEYS if k != "API_SERVER_KEY"]
        proc, tfvars = self._recover(
            'echo "Unable to connect to the server: i/o timeout" >&2; exit 1',
            env={"API_SERVER_KEY": "k", "ALLOW_EMPTY_SECRET_KEYS": ",".join(missing)})
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIsNotNone(tfvars)
        # Naming all but one still stops, and names the one left.
        proc, _ = self._recover(
            'echo "Unable to connect to the server: i/o timeout" >&2; exit 1',
            env={"API_SERVER_KEY": "k", "ALLOW_EMPTY_SECRET_KEYS": ",".join(m for m in missing if m != "SESSION_KV_SALT")})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("SESSION_KV_SALT", proc.stderr)

    def test_an_existing_cluster_is_read_by_name_when_current_context_is_elsewhere(self):
        # The adoption get-credentials is best-effort, and a shared kubeconfig
        # can be switched underneath. Skipping recovery on a context mismatch
        # would write the keys empty, so an existing cluster is read through
        # its own context by name whatever current-context says.
        exists = dict(
            gcloud_extra_cases="  *get-credentials*) exit 1 ;;\n",
            current_ctx="gke_other-project_us-east1_other-cluster",
        )
        proc, tfvars = self._recover(
            'echo "Unable to connect to the server: i/o timeout" >&2; exit 1', **exists)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("SLACK_BOT_TOKEN", proc.stderr)
        self.assertIsNone(tfvars)
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "kubectl.log"
            log.touch()
            api = base64.b64encode(b"live-api-key").decode()
            proc, tfvars = self._recover(
                f"printf '%s' '{{\"data\": {{\"API_SERVER_KEY\": \"{api}\"}}}}'", log=log, **exists)
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('api_server_key    = "live-api-key"', tfvars)
            self.assertIn(f"--context {self._CTX}", log.read_text())

    def test_a_cluster_the_probe_found_absent_is_not_read_whatever_the_context(self):
        # After an uninstall the context stays current, pointing at an endpoint
        # that is gone. A fresh install with the same names must not read it,
        # fail, and stop: a confirmed-absent cluster has no Secret.
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "kubectl.log"
            log.touch()
            proc, tfvars = self._recover(
                'echo "Unable to connect to the server: dial tcp: lookup gone: no such host" >&2; exit 1',
                env={"API_SERVER_KEY": "k"}, log=log,
                describe_stub='echo "ERROR: (gcloud.container.clusters.describe) NOT_FOUND" >&2; exit 1')
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIsNotNone(tfvars)
            self.assertNotIn("get secret", log.read_text())

    def test_a_404_that_is_not_this_secrets_own_is_not_an_absence(self):
        # kubectl prints (NotFound) for any 404, a proxy's included; only the
        # Secret's own "not found" means there is nothing to recover.
        proc, tfvars = self._recover(
            "echo 'Error from server (NotFound): the server could not find the requested resource' >&2; exit 1",
            env={"API_SERVER_KEY": "k"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIsNone(tfvars)

    def test_the_guard_refuses_to_render_a_live_key_empty(self):
        # Checked against the values as rendered, so a change between the
        # recovery and the render can't blank a key the live Secret held.
        for value, allow, want in (("", "", "rc=1"), ("", "SLACK_BOT_TOKEN", "rc=0"), ("xoxb-1", "", "rc=0")):
            with self.subTest(value=value, allow=allow):
                proc = self._run(
                    'print_error() { echo "ERROR: $*" >&2; }; '
                    'LIVE_SECRET_NONEMPTY_KEYS=" API_SERVER_KEY SLACK_BOT_TOKEN"; '
                    'rc=0; refuse_blanking_live_secret_keys || rc=$?; echo "rc=$rc"',
                    env={"API_SERVER_KEY": "k", "SLACK_BOT_TOKEN": value, "ALLOW_EMPTY_SECRET_KEYS": allow})
                self.assertIn(want, proc.stdout, proc.stderr)
                if want == "rc=1":
                    self.assertIn("SLACK_BOT_TOKEN is set in the live", proc.stderr)

    def test_allow_empty_secret_keys_unset_under_set_u(self):
        # bash 4+ rejects ${unset//,/ } under set -u; the read must not abort.
        proc, _ = self._recover('echo "Unable to connect" >&2; exit 1',
                                env={"API_SERVER_KEY": "k"})
        self.assertNotIn("unbound variable", proc.stderr)

    def test_a_value_that_is_not_base64_stops_an_applying_run(self):
        proc, tfvars = self._recover("printf '%s' '{\"data\": {\"SLACK_BOT_TOKEN\": \"not*base64\"}}'",
                                     env={"API_SERVER_KEY": "k"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("Could not decode", proc.stderr)
        self.assertIsNone(tfvars)

    # ── the adoption fetch: which control-plane endpoint it writes ───────────

    def _run_adoption_fetch(self, dns_endpoint, allow_external, supports_flag=True):
        """Drive write_tfvars_from_state down the adoption path.

        Returns the recorded `gcloud container clusters get-credentials`
        invocation. create_cluster is false only when the cluster is already
        there, so the existence probe has to succeed; the helper's own describe
        asks for the dnsEndpointConfig fields and is answered from the same arm.
        """
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "fetch.args"
            describe_stub = (
                'if [[ "$*" == *dnsEndpointConfig* ]]; then '
                f"printf '{dns_endpoint}\\t{allow_external}\\n'; exit 0; fi\n"
                'case "$*" in\n'
                "  *currentMasterVersion*) printf '1.30.1-gke.100\\n' ;;\n"
                "  *) printf 'True\\n' ;;\n"
                "esac\n"
                "exit 0"
            )
            # An older gcloud has no --dns-endpoint at all, and the helper is
            # meant to notice that from the help text before offering the flag.
            help_text = "--dns-endpoint" if supports_flag else "--internal-ip"
            extra = (
                f"  *\"get-credentials --help\"*) printf -- '{help_text}\\n'; exit 0 ;;\n"
                f"  *get-credentials*) printf '%s\\n' \"$*\" >> '{record}'; exit 0 ;;\n"
            )
            with tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                    env={"API_SERVER_KEY": "k"},
                    describe_stub=describe_stub,
                    gcloud_extra_cases=extra,
                )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            return record.read_text() if record.exists() else ""

    def test_the_helper_is_in_scope_for_a_caller_that_sources_only_this_file(self):
        # uninstall.sh sources installer_common.sh and nothing else, so the
        # predicate has to come with the file. Left to the caller, the fetch
        # below would be an undefined function and `set -e` would end the run.
        proc = self._run('echo "kind=$(type -t gke_dns_endpoint_flag)"')
        self.assertIn("kind=function", proc.stdout, proc.stderr)

    def test_the_adoption_fetch_uses_the_dns_endpoint_when_one_accepts_traffic(self):
        # The whole point of the call: on a cluster whose IP endpoint this host
        # cannot route to, the IP kubeconfig makes every secret read below time
        # out, and the generator cannot tell that from "nothing to recover" --
        # so it mints a new SESSION_KV_SALT over the live one.
        args = self._run_adoption_fetch("gke-abc.us-central1.gke.goog", "True")
        self.assertIn("--dns-endpoint", args)

    def test_the_adoption_fetch_leaves_an_ordinary_cluster_on_its_ip_endpoint(self):
        # gcloud rejects the flag on a cluster with no externally reachable DNS
        # endpoint, so passing it blind would break the clusters that work.
        for dns_endpoint, allow_external, supports_flag, why in (
            ("gke-abc.us-central1.gke.goog", "False", True, "external traffic is off"),
            ("", "True", True, "no DNS endpoint is published"),
            ("gke-abc.us-central1.gke.goog", "True", False, "this gcloud has no such flag"),
        ):
            with self.subTest(why=why):
                args = self._run_adoption_fetch(dns_endpoint, allow_external, supports_flag)
                self.assertNotIn("--dns-endpoint", args)
                # Still fetched, just over the IP endpoint as before.
                self.assertIn("get-credentials test-cluster", args)

    def test_tfvars_omits_credentials_when_persist_secrets_off(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$? tfvar=$TF_VAR_api_server_key"',
                env={
                    "PERSIST_SECRETS_ON_DISK": "false",
                    "API_SERVER_KEY": "k1",
                    "GEMINI_API_KEY": "g1",
                    "SLACK_ENABLED": "true",
                    "SLACK_BOT_TOKEN": "xoxb-1",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            for leaked in ("k1", "g1", "xoxb-1", "api_server_key", "slack_bot_token"):
                self.assertNotIn(leaked, content)
            self.assertIn("Credentials omitted", content)
            # The TF_VAR_* channel carries them instead.
            self.assertIn("tfvar=k1", proc.stdout)

    # ── openai_compatible ────────────────────────────────────────────────────

    _OPENAI_COMPATIBLE_ENV = {
        "API_SERVER_KEY": "k",
        "MODEL_PROVIDER": "openai_compatible",
        "MODEL_DEFAULT_NAME": "some-org/some-model",
        "OPENAI_COMPATIBLE_API_BASE": "http://10.8.0.12:8000/v1",
        "OPENAI_COMPATIBLE_TARGET_PORT": "",
        "OPENAI_COMPATIBLE_EGRESS_CIDRS": "10.8.0.0/24, 10.9.0.0/24",
        "OPENAI_COMPATIBLE_CA_SECRET_NAME": "llm-ca",
        "OPENAI_COMPATIBLE_API_KEY": "oc-key",
    }

    def test_tfvars_carries_the_openai_compatible_lines_for_that_provider(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$? tfvar=$TF_VAR_openai_compatible_api_key"',
                env=self._OPENAI_COMPATIBLE_ENV,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('model_provider     = "openai_compatible"', content)
            self.assertIn('openai_compatible_api_base       = "http://10.8.0.12:8000/v1"', content)
            # Empty is the variable's "unset", 0, not a bare word HCL refuses.
            self.assertIn("openai_compatible_target_port    = 0\n", content)
            self.assertIn('openai_compatible_egress_cidrs   = ["10.8.0.0/24", "10.9.0.0/24"]', content)
            self.assertIn('openai_compatible_ca_secret_name = "llm-ca"', content)
            self.assertIn('openai_compatible_api_key = "oc-key"', content)
            self.assertIn("tfvar=oc-key", proc.stdout)

    # ── the gateway's env Secret, and provider slugs ─────────────────────────

    def test_tfvars_names_the_litellm_env_secret_only_when_set(self):
        for env, expected in (
            ({"API_SERVER_KEY": "k", "MODEL_PROVIDER": "sap", "LITELLM_ENV_SECRET_NAME": "sap-aicore"}, True),
            ({"API_SERVER_KEY": "k", "MODEL_PROVIDER": "sap"}, False),
            ({"API_SERVER_KEY": "k", "MODEL_PROVIDER": "gemini", "LITELLM_ENV_SECRET_NAME": ""}, False),
        ):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                content = dest.read_text()
                self.assertEqual('litellm_env_secret_name = "sap-aicore"' in content, expected, content)
                self.assertIn(f'model_provider     = "{env["MODEL_PROVIDER"]}"', content)

    def test_a_provider_slug_is_accepted_and_needs_a_model(self):
        proc = self._run(
            'for p in sap azure bedrock databricks2 a_b; do is_valid_model_provider "$p" && echo "ok $p"; done; '
            'for p in Azure v-llm 1azure "sap/" "" "azure bedrock" chatgpt; do is_valid_model_provider "$p" || echo "no $p"; done; '
            'is_table_model_provider sap && echo table-sap; is_table_model_provider azure || echo slug-azure; '
            'validate_model_provider_inputs azure "" ; echo "slug-no-model=$?"; '
            'validate_model_provider_inputs azure gpt-5.4; echo "slug-model=$?"; '
            'validate_model_provider_inputs sap ""; echo "sap-no-model=$?"; '
            'echo "sap-default=$(default_model_for_provider sap) azure-default=[$(default_model_for_provider azure)]"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for line in ("ok sap", "ok azure", "ok bedrock", "ok databricks2", "ok a_b",
                     "no Azure", "no v-llm", "no 1azure", "no sap/", "no ", "no azure bedrock", "no chatgpt",
                     "table-sap", "slug-azure", "slug-no-model=1", "slug-model=0", "sap-no-model=0",
                     "sap-default=anthropic--claude-4.5-sonnet azure-default=[]"):
            self.assertIn(line, proc.stdout)
        self.assertIn("MODEL_PROVIDER='azure' is a LiteLLM provider slug", proc.stderr + proc.stdout)

    def test_the_generator_refuses_a_slug_without_a_model_and_a_bad_secret_name(self):
        for env, message in (
            ({"API_SERVER_KEY": "k", "MODEL_PROVIDER": "azure", "LITELLM_ENV_SECRET_NAME": "azure-openai"},
             "set --model-default-name"),
            ({"API_SERVER_KEY": "k", "MODEL_PROVIDER": "gemini", "LITELLM_ENV_SECRET_NAME": "Not_A_Secret"},
             "is not a valid Kubernetes Secret name"),
        ):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env)
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn(message, proc.stderr + proc.stdout)
                self.assertFalse(dest.exists(), "the file must be left untouched")

    def test_tfvars_writes_a_service_target_port_as_a_number(self):
        env = dict(self._OPENAI_COMPATIBLE_ENV,
                   OPENAI_COMPATIBLE_API_BASE="http://llm.models.svc.cluster.local/v1",
                   OPENAI_COMPATIBLE_TARGET_PORT="8000", OPENAI_COMPATIBLE_EGRESS_CIDRS="")
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env)
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn("openai_compatible_target_port    = 8000\n", content)
            self.assertIn("openai_compatible_egress_cidrs   = []", content)

    def test_tfvars_leaves_the_openai_compatible_lines_out_for_any_other_provider(self):
        # Every other install's file stays byte for byte what it was (the
        # gitlab_forge goldens hold that), even with the keys in the environment.
        env = dict(self._OPENAI_COMPATIBLE_ENV, MODEL_PROVIDER="gemini", MODEL_DEFAULT_NAME="")
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env)
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertNotIn("openai_compatible", dest.read_text())

    def test_tfvars_keeps_the_openai_compatible_key_off_disk_when_persist_secrets_off(self):
        env = dict(self._OPENAI_COMPATIBLE_ENV, PERSIST_SECRETS_ON_DISK="false")
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$? tfvar=$TF_VAR_openai_compatible_api_key"',
                env=env,
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertNotIn("oc-key", content)
            self.assertNotIn("openai_compatible_api_key", content)
            self.assertIn('openai_compatible_api_base       = "http://10.8.0.12:8000/v1"', content)
            self.assertIn("tfvar=oc-key", proc.stdout)

    def test_tfvars_generation_refuses_an_openai_compatible_install_the_chart_cannot_render(self):
        # upgrade.sh regenerates from install.env without install.sh's
        # interview, so the generator holds the same line.
        for overrides, message in (
            ({"MODEL_DEFAULT_NAME": ""}, "has no default model"),
            ({"OPENAI_COMPATIBLE_API_BASE": ""}, "needs the server's base URL"),
            ({"OPENAI_COMPATIBLE_EGRESS_CIDRS": ""}, "set --openai-compatible-egress-cidrs"),
            ({"OPENAI_COMPATIBLE_TARGET_PORT": "http"}, "is not a port"),
        ):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env=dict(self._OPENAI_COMPATIBLE_ENV, **overrides),
                )
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn(message, proc.stderr + proc.stdout)
                self.assertFalse(dest.exists())

    def test_tfvars_generation_recovers_the_openai_compatible_key_from_live_secret(self):
        # PERSIST_SECRETS_ON_DISK=false on an earlier run left install.env
        # without the key; an adoption re-install must not drop it.
        recovered_b64 = "cmVjb3ZlcmVkLWtleQ=="  # base64("recovered-key")
        kubectl_stub = (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            '  *"config current-context"*) printf "gke_test-project_us-central1_test-cluster" ;;\n'
            f'  *"get secret platform-agent-secrets"*"-o json"*) '
            f"printf '%s' '{{\"data\": {{\"OPENAI_COMPATIBLE_API_KEY\": \"{recovered_b64}\"}}}}' ;;\n"
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        env = dict(self._OPENAI_COMPATIBLE_ENV, OPENAI_COMPATIBLE_API_KEY="")
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=env, kubectl_script=kubectl_stub,
                             describe_stub=self._CLUSTER_EXISTS,
                             gcloud_extra_cases="  *get-credentials*) exit 0 ;;\n")
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn('openai_compatible_api_key = "recovered-key"', dest.read_text())

    def test_google_chat_home_channel_written_to_tfvars(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "GOOGLE_CHAT_HOME_CHANNEL": "spaces/TEST12345",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('google_chat_home_channel  = "spaces/TEST12345"', content)

    def test_google_chat_derived_subscription_written_to_tfvars(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            # 1. Custom topic with unset subscription and no state derives <topic>-sub
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_topic_name           = "custom-chat-events"', content)
            self.assertIn('chat_subscription_name    = "custom-chat-events-sub"', content)

            # 2. Custom topic with state managing legacy default subscription recovers state value
            legacy_state = _state_doc([{
                "module": "module.chat_pubsub[0]",
                "mode": "managed",
                "type": "google_pubsub_subscription",
                "name": "chat_events",
                "instances": [{"attributes": {"name": "platform-agent-chat-events-sub"}}],
            }])
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                gcloud_stdout=legacy_state,
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_topic_name           = "custom-chat-events"', content)
            self.assertIn('chat_subscription_name    = "platform-agent-chat-events-sub"', content)

            # 3. Custom topic with explicit custom subscription retains explicit value
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                    "CHAT_SUB_NAME": "my-explicit-sub",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_subscription_name    = "my-explicit-sub"', content)

            # 4. Custom topic with derived subscription (e.g. exported by install.sh) writes derived value
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                    "CHAT_SUB_NAME": "custom-chat-events-sub",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_subscription_name    = "custom-chat-events-sub"', content)

            # 5. Default topic retains default subscription
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_topic_name           = "platform-agent-chat-events"', content)
            self.assertIn('chat_subscription_name    = "platform-agent-chat-events-sub"', content)

            # 6. Custom topic with recorded default subscription re-derives when state has no subscription (#1397)
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                    "CHAT_SUB_NAME": "platform-agent-chat-events-sub",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_topic_name           = "custom-chat-events"', content)
            self.assertIn('chat_subscription_name    = "custom-chat-events-sub"', content)

            # 7. Unreadable state emits a warning to stderr (not into tfvars stdout) and proceeds
            proc = self._run(
                f'print_warning() {{ echo "WARN: $*"; }}; write_tfvars_from_state "{dest}"; echo "rc=$?"',
                gcloud_stderr="ERROR: 403 Forbidden",
                gcloud_exit=1,
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "true",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("Could not determine if Google Chat Pub/Sub subscription is in Terraform state", proc.stderr)
            content = dest.read_text()
            self.assertNotIn("Could not determine", content)
            self.assertNotIn("WARN:", content)
            self.assertIn('chat_topic_name           = "custom-chat-events"', content)
            self.assertIn('chat_subscription_name    = "custom-chat-events-sub"', content)

            # 8. Chat disabled never probes state even if state is unreadable
            proc = self._run(
                f'print_warning() {{ echo "WARN: $*"; }}; write_tfvars_from_state "{dest}"; echo "rc=$?"',
                gcloud_stderr="ERROR: 403 Forbidden",
                gcloud_exit=1,
                env={
                    "API_SERVER_KEY": "k",
                    "GOOGLE_CHAT_ENABLED": "false",
                    "CHAT_TOPIC_NAME": "custom-chat-events",
                },
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertNotIn("Could not determine", proc.stderr)
            self.assertNotIn("WARN:", proc.stderr)

    def test_tf_state_chat_subscription_name_returns_name(self):
        state = _state_doc([{
            "module": "module.chat_pubsub[0]",
            "mode": "managed",
            "type": "google_pubsub_subscription",
            "name": "chat_events",
            "instances": [{"attributes": {"name": "test-chat-sub"}}],
        }])
        proc = self._run(
            'tf_state_chat_subscription_name; echo "rc=$?"',
            gcloud_stdout=state,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("test-chat-sub", proc.stdout)

    def test_tf_state_chat_subscription_name_empty_when_absent(self):
        state = _state_doc([])
        proc = self._run(
            'sub="$(tf_state_chat_subscription_name)"; echo "sub=$sub rc=$?"',
            gcloud_stdout=state,
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("sub= rc=0", proc.stdout)

    # The minter's per-install names (#3504).
    _MINTER_STATE = [
        {"module": "module.github_minter[0]", "mode": "managed", "type": "google_kms_key_ring",
         "name": "minter", "instances": [{"attributes": {"name": "github-token-minter-keyring"}}]},
        {"module": "module.github_minter[0]", "mode": "managed", "type": "google_kms_crypto_key",
         "name": "minter", "instances": [{"attributes": {"name": "github-token-minter-key"}}]},
        {"module": "module.github_minter[0]", "mode": "managed", "type": "google_service_account",
         "name": "minter", "instances": [{"attributes": {"account_id": "kubeagents-github-minter-gsa"}}]},
        {"module": "module.github_minter[0]", "mode": "managed", "type": "google_service_account_iam_member",
         "name": "workload_identity", "instances": [{"attributes": {
             "member": "serviceAccount:test-project.svc.id.goog[kubeagents-system/kubeagents-github-minter]"}}]},
    ]
    _EXISTING = ["github-token-minter-keyring", "github-token-minter-key", "kubeagents-github-minter-gsa",
                 "kubeagents-github-minter"]

    def test_minter_derived_names_follow_the_cluster(self):
        proc = self._run('minter_derived_names ka-today-1')
        self.assertEqual(proc.stdout.strip().split("|"),
                         ["ka-today-1-minter-keyring", "ka-today-1-minter-key", "ka-today-1-minter",
                          "ka-today-1-github-minter"])

    def test_the_longest_cluster_name_still_gives_a_valid_ksa_name(self):
        """A GKE cluster name is at most 40 characters; the KSA must stay a DNS-1123 label."""
        ksa = self._run(f"minter_derived_names {'a' * 40}").stdout.strip().split("|")[3]
        self.assertRegex(ksa, r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")

    def test_a_long_cluster_name_still_gives_a_valid_distinct_gsa_id(self):
        """A GSA id is 6-30 characters; two long names sharing a prefix stay apart."""
        ids = []
        for cluster in ("production-europe-west4-primary", "production-europe-west4-standby"):
            gsa = self._run(f"minter_derived_names {cluster}").stdout.strip().split("|")[2]
            self.assertRegex(gsa, r"^[a-z][-a-z0-9]{4,28}[a-z0-9]$")
            ids.append(gsa)
        self.assertNotEqual(ids[0], ids[1])

    def test_tf_state_minter_names_reads_the_four_names(self):
        """The KSA is the one the Workload Identity member names."""
        proc = self._run('tf_state_minter_names; echo "rc=$?"', gcloud_stdout=_state_doc(self._MINTER_STATE))
        self.assertIn("|".join(self._EXISTING), proc.stdout)
        self.assertIn("rc=0", proc.stdout)

    def test_an_install_with_a_minter_in_state_keeps_its_names(self):
        """The existing install: the names its state holds, whatever the cluster is called."""
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_stdout=_state_doc(self._MINTER_STATE))
        self.assertEqual(proc.stdout.strip().split("|"), self._EXISTING)

    def test_an_install_keeps_the_ksa_its_binding_names(self):
        """A KSA set on an earlier run is read back from the binding, not re-derived."""
        state = self._MINTER_STATE[:3] + [dict(self._MINTER_STATE[3], instances=[{"attributes": {
            "member": "serviceAccount:test-project.svc.id.goog[kubeagents-system/c1-github-minter]"}}])]
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_stdout=_state_doc(state))
        self.assertEqual(proc.stdout.strip().split("|")[3], "c1-github-minter")

    def test_a_state_holding_only_some_minter_names_keeps_each_in_its_place(self):
        """An interrupted destroy leaves only the GSA: the empty ring and key fields stay empty."""
        proc = self._run("minter_name_defaults test-project ka-today-1",
                         gcloud_stdout=_state_doc(self._MINTER_STATE[2:3]))
        self.assertEqual(proc.stdout.strip().split("|"), self._EXISTING)
        custom_gsa = [dict(self._MINTER_STATE[2], instances=[{"attributes": {"account_id": "my-minter"}}])]
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_stdout=_state_doc(custom_gsa))
        self.assertEqual(proc.stdout.strip().split("|"),
                         ["github-token-minter-keyring", "github-token-minter-key", "my-minter",
                          "kubeagents-github-minter"])

    def test_a_new_minter_stopped_before_its_binding_keeps_the_derived_ksa(self):
        """The GSA is this cluster's derived one and no binding exists yet: the KSA is derived too."""
        state = [dict(self._MINTER_STATE[2], instances=[{"attributes": {"account_id": "ka-today-1-minter"}}])]
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_stdout=_state_doc(state))
        self.assertEqual(proc.stdout.strip().split("|")[2:], ["ka-today-1-minter", "ka-today-1-github-minter"])

    def test_an_install_without_a_minter_in_state_derives_its_names(self):
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_stdout=_state_doc([]))
        self.assertEqual(proc.stdout.strip().split("|")[0], "ka-today-1-minter-keyring")

    def test_a_first_install_with_no_state_derives_its_names(self):
        proc = self._run("minter_name_defaults test-project ka-today-1", gcloud_exit=1)
        self.assertEqual(proc.stdout.strip().split("|")[1], "ka-today-1-minter-key")

    def test_unreadable_state_keeps_the_project_wide_names_and_says_so(self):
        """Not knowing whether this install has a minter, it must not rename one."""
        proc = self._run('print_warning() { echo "WARN: $*"; }; minter_name_defaults test-project ka-today-1',
                         gcloud_exit=1, gcloud_stderr="ERROR: 503 Service Unavailable")
        self.assertEqual(proc.stdout.strip().splitlines()[-1].split("|"), self._EXISTING)
        self.assertIn("keeps the project-wide default names", proc.stderr + proc.stdout)

    def _key_owner(self, describe_rc=0, labels="", labels_rc=0):
        stub = (
            'if [[ "$*" == *"kms keys describe"* && "$*" == *"value(labels)"* ]]; then '
            f'echo "{labels}"; exit {labels_rc}; fi; '
            f'if [[ "$*" == *"kms keys describe"* ]]; then exit {describe_rc}; fi'
        )
        return self._run('owner="$(minter_key_owner ring key us-central1 p)"; echo "owner=$owner rc=$?"',
                         gcloud_extra_cases=f'  *"kms keys describe"*) {stub} ;;\n')

    def test_minter_key_owner_reads_the_owner_labels(self):
        proc = self._key_owner(labels="kube-agents-cluster=cluster-a;kube-agents-namespace=team-one")
        self.assertIn("owner=cluster-a/team-one rc=0", proc.stdout, proc.stderr)

    def test_minter_key_owner_is_empty_for_an_unlabelled_key(self):
        proc = self._key_owner(labels="")
        self.assertIn("owner= rc=0", proc.stdout, proc.stderr)

    def test_minter_key_owner_returns_1_for_a_key_it_cannot_describe(self):
        proc = self._key_owner(describe_rc=1)
        self.assertIn("rc=1", proc.stdout, proc.stderr)

    def test_minter_deferred_without_an_enabled_key_version(self):
        # A minter whose KMS key holds no ENABLED version never passes
        # readiness, and the apply waits on it — the generator defers.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            # GITOPS_*, the installer's names as of #1026. The generator reads
            # them directly; normalize_gitops_repo_vars folds the deprecated
            # GITHUB_* pair in before it runs, and is covered separately.
            env = {
                "API_SERVER_KEY": "k",
                "GITOPS_ORG": "org",
                "GITOPS_REPO": "repo",
                "GITHUB_APP_ID": "42",
            }
            proc = self._run(f'write_tfvars_from_state "{dest}"', env=env, kms_versions="")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("enable_github_minter = false", dest.read_text())
            proc = self._run(f'write_tfvars_from_state "{dest}"', env=env, kms_versions="1")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("enable_github_minter = true", dest.read_text())

    def test_minter_deferred_names_the_restore_for_scheduled_versions(self):
        # A key whose versions a destroy scheduled: the generator still defers,
        # but names the restore instead of asking for the PEM again.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            env = {
                "API_SERVER_KEY": "k",
                "GITOPS_ORG": "org",
                "GITOPS_REPO": "repo",
                "GITHUB_APP_ID": "42",
            }
            proc = self._run(
                'print_info() { echo "INFO: $*"; }; print_warning() { echo "WARN: $*"; }; '
                f'write_tfvars_from_state "{dest}"', env=env, kms_versions="",
                gcloud_extra_cases="  *\"state=DESTROY_SCHEDULED\"*) printf '2'; exit 0 ;;\n",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("enable_github_minter = false", dest.read_text())
            out = proc.stdout + proc.stderr
            self.assertIn("Its versions are scheduled for destruction", out)
            self.assertNotIn("Provide the PEM via --github-pem-path", out)

    def test_minter_deferred_names_the_enable_for_disabled_versions(self):
        # A key a restore left DISABLED: the generator still defers, but names
        # the enable instead of asking for the PEM again.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            env = {
                "API_SERVER_KEY": "k",
                "GITOPS_ORG": "org",
                "GITOPS_REPO": "repo",
                "GITHUB_APP_ID": "42",
            }
            proc = self._run(
                'print_info() { echo "INFO: $*"; }; print_warning() { echo "WARN: $*"; }; '
                f'write_tfvars_from_state "{dest}"', env=env, kms_versions="",
                gcloud_extra_cases="  *\"state=DISABLED\"*) printf '1'; exit 0 ;;\n",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("enable_github_minter = false", dest.read_text())
            out = proc.stdout + proc.stderr
            self.assertIn("Its versions are disabled", out)
            self.assertIn("gcloud kms keys versions enable <version>", out)
            self.assertNotIn("Provide the PEM via --github-pem-path", out)

    def test_tfvars_recovery_refuses_a_foreign_kube_context(self):
        # A stale context pointing at some other install must not donate that
        # environment's credentials: recovery skips, and the generator fails
        # on the missing key instead.
        recovered_b64 = "cmVjb3ZlcmVkLWtleQ=="
        kubectl_stub = (
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            '  *"config current-context"*) printf "gke_other-project_us-east1_other-cluster" ;;\n'
            f'  *"get secret platform-agent-secrets"*) printf "%s" "{recovered_b64}" ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        proc = self._run(
            'rc=0; write_tfvars_from_state /dev/null || rc=$?; echo "rc=$rc"',
            kubectl_script=kubectl_stub,
        )
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("API_SERVER_KEY", proc.stderr)

    def test_default_vertex_location_is_global(self):
        proc = self._run('printf "%s" "$DEFAULT_VERTEX_LOCATION"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "global")

    def test_default_vertex_location_is_a_separate_knob_from_the_region(self):
        # The whole point of the constant: a Vertex model is only callable from
        # a location that serves it, and DEFAULT_REGION is not one of those for
        # the vertex_ai default model. Tying the two together is the bug, so
        # neither the constant nor its expansion may be derived from the other.
        proc = self._run(
            'printf "%s %s" "$DEFAULT_REGION" "$DEFAULT_VERTEX_LOCATION"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        region, vertex_location = proc.stdout.split()
        self.assertEqual(vertex_location, "global")
        self.assertNotEqual(region, vertex_location)

    def test_tfvars_generation_includes_plugin_enablement(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            # Unset defaults to false
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_pubsub_platform       = false", content)
            self.assertIn("enable_stockout_investigator = false", content)

            # Explicit true
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "ENABLE_PUBSUB_PLATFORM": "true",
                    "ENABLE_STOCKOUT_INVESTIGATOR": "true",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn("enable_pubsub_platform       = true", content)
            self.assertIn("enable_stockout_investigator = true", content)

    def test_tfvars_generation_includes_helm_upgrade_install(self):
        """HELM_UPGRADE_INSTALL reaches the composition's helm_upgrade_install.

        Off unless install.env (or the environment) says otherwise, because
        upgrade_install also adopts a release this install's state does not
        own (#4108). The key has no flag and no interview question, so the
        generator's own fallback is the only default it has.
        """
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("helm_upgrade_install = false\n", dest.read_text())

            for spelling in ("true", "True", "yes", "1"):
                with self.subTest(spelling=spelling):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"',
                        env={"API_SERVER_KEY": "k", "HELM_UPGRADE_INSTALL": spelling},
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("helm_upgrade_install = true\n", dest.read_text())

            proc = self._run(
                f'write_tfvars_from_state "{dest}"',
                env={"API_SERVER_KEY": "k", "HELM_UPGRADE_INSTALL": "false"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("helm_upgrade_install = false\n", dest.read_text())

    def test_tfvars_refuse_a_helm_upgrade_install_spelling_that_is_neither_true_nor_false(self):
        # Read as off, a typo leaves upgrade_install off on the environment it
        # was set to rescue, and the apply fails as before naming nothing.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value in ("ture", "enabled", "t", " "):
                with self.subTest(value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", "HELM_UPGRADE_INSTALL": value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"HELM_UPGRADE_INSTALL='{value}'", proc.stderr + proc.stdout)
                    self.assertIn("is neither true nor false", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a misspelt switch")

    def test_helm_upgrade_install_reaches_the_kube_agents_release(self):
        """The tfvars key is inert unless main.tf hands it to the release."""
        composition = _REPO_ROOT / "terraform" / "examples" / "full-install"
        main_tf = (composition / "main.tf").read_text()
        release = main_tf.split('resource "helm_release" "kube_agents" {', 1)[1]
        release = release.split("\n}\n", 1)[0]
        self.assertIsNotNone(
            re.search(r"(?m)^  upgrade_install\s*=\s*var\.helm_upgrade_install\s*$", release),
            "helm_release.kube_agents does not set upgrade_install = var.helm_upgrade_install",
        )
        # With upgrade_install on and version unset, the provider's plan reads the
        # installed release's version from the cluster: a from-nothing install
        # cannot plan, and a chart version change fails the apply (#4108).
        self.assertIsNotNone(
            re.search(r"(?m)^  version\s*=\s*local\.kube_agents_chart_version\s*$", release),
            "helm_release.kube_agents does not pin version to local.kube_agents_chart_version",
        )
        self.assertIsNotNone(
            re.search(
                r'(?m)^  kube_agents_chart_version\s*=\s*yamldecode\(file\("\$\{local\.kube_agents_chart_dir\}/Chart\.yaml"\)\)\.version\s*$',
                main_tf,
            ),
            "local.kube_agents_chart_version is not the chart's Chart.yaml version",
        )
        variables_tf = (composition / "variables.tf").read_text()
        block = variables_tf.split('variable "helm_upgrade_install" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIsNotNone(
            re.search(r"(?m)^\s*default\s*=\s*false\s*$", block),
            "helm_upgrade_install must default to false",
        )

    def test_tfvars_generation_includes_card_stop_enabled(self):
        """CARD_STOP_ENABLED reaches card_stop_enabled; unset or not truthy is false."""
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value, want in ((None, "false"), ("true", "true"), ("on", "true"),
                                ("false", "false"), ("ture", "false")):
                with self.subTest(value=value):
                    env = {"API_SERVER_KEY": "k"}
                    if value is not None:
                        env["CARD_STOP_ENABLED"] = value
                    proc = self._run(f'write_tfvars_from_state "{dest}"', env=env)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(f"card_stop_enabled = {want}\n", dest.read_text())

    def test_card_stop_enabled_reaches_the_chart_value(self):
        """main.tf hands the tfvars key to operator.cardStop.enabled, and only while it is on."""
        composition = _REPO_ROOT / "terraform" / "examples" / "full-install"
        main_tf = (composition / "main.tf").read_text()
        self.assertIsNotNone(
            re.search(r"(?m)^      var\.card_stop_enabled \? \{\n        cardStop = \{\n          enabled = true\n"
                      r"        \}\n      \} : \{\},$", main_tf),
            "kube_agents_helm_values does not set operator.cardStop.enabled only when card_stop_enabled is on",
        )
        variables_tf = (composition / "variables.tf").read_text()
        block = variables_tf.split('variable "card_stop_enabled" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIsNotNone(re.search(r"(?m)^\s*default\s*=\s*false\s*$", block),
                             "card_stop_enabled must default to false")

    def test_tfvars_carries_namespace_identity_and_cmek_names(self):
        # Every one of these used to be a fixed name the generator never wrote,
        # so install.env's NAMESPACE reached nothing and a second install in a
        # project had no way to name its own service accounts (#1294).
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn('namespace    = "kubeagents-system"', content)
            self.assertIn('agent_service_account_id         = "kubeagents-platform-gsa"', content)
            self.assertIn('github_minter_service_account_id = "kubeagents-github-minter-gsa"', content)
            self.assertIn('litellm_service_account_id       = "kubeagents-litellm-gsa"', content)
            self.assertIn('kms_keyring_name = "platform-agent-keyring"', content)
            self.assertIn('kms_key_name     = "k8s-secret-encryption-key"', content)

            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "NAMESPACE": "agents-two",
                    "PLATFORM_AGENT_GSA_NAME": "agent-two-gsa",
                    "GITHUB_MINTER_GSA_NAME": "minter-two-gsa",
                    "LITELLM_GSA_NAME": "litellm-two-gsa",
                    "GKE_DB_KMS_KEYRING": "ring-two",
                    "GKE_DB_KMS_KEY": "key-two",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn('namespace    = "agents-two"', content)
            self.assertIn('agent_service_account_id         = "agent-two-gsa"', content)
            self.assertIn('github_minter_service_account_id = "minter-two-gsa"', content)
            self.assertIn('litellm_service_account_id       = "litellm-two-gsa"', content)
            self.assertIn('kms_keyring_name = "ring-two"', content)
            self.assertIn('kms_key_name     = "key-two"', content)

    def test_tfvars_generation_carries_vertex_manage_serving_project(self):
        # Default true: the composition keeps enabling the API and granting the
        # gateway's role in the serving project. False is the opt-out for a
        # serving project the installing identity cannot administer, and it
        # has to reach Terraform as the bare boolean, not a quoted string.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("vertex_manage_serving_project = true", dest.read_text())

            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", "VERTEX_MANAGE_SERVING_PROJECT": "false"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("vertex_manage_serving_project = false", dest.read_text())

    def test_tfvars_generation_carries_chat_project_id_and_chat_manage_project(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_project_id           = ""', content)
            self.assertIn("chat_manage_project       = true", content)
            self.assertNotIn("chat_service_account_id", content)

            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={
                    "API_SERVER_KEY": "k",
                    "CHAT_PROJECT_ID": "workspace-chat-proj",
                    "CHAT_MANAGE_PROJECT": "false",
                    "CHAT_GSA_NAME": "custom-chat-two-gsa",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            content = dest.read_text()
            self.assertIn('chat_project_id           = "workspace-chat-proj"', content)
            self.assertIn("chat_manage_project       = false", content)
            self.assertIn('chat_service_account_id          = "custom-chat-two-gsa"', content)

    def test_tfvars_refuse_a_misspelt_chat_manage_project(self):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            for value in ("ture", "flase", "managed"):
                with self.subTest(value=value):
                    proc = self._run(
                        f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                        env={"API_SERVER_KEY": "k", "CHAT_MANAGE_PROJECT": value},
                        describe_stub="printf '\\n'; exit 0",
                    )
                    self.assertIn("rc=1", proc.stdout, proc.stderr)
                    self.assertIn(f"CHAT_MANAGE_PROJECT='{value}'", proc.stderr + proc.stdout)
                    self.assertIn("is neither true nor false", proc.stderr + proc.stdout)
                    self.assertFalse(dest.exists(), "no tfvars is written for a misspelt switch")
            for value, expected in (("False", "false"), ("yes", "true")):
                with self.subTest(value=value):
                    proc = self._run(
                        f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                        env={"API_SERVER_KEY": "k", "CHAT_MANAGE_PROJECT": value},
                    )
                    self.assertIn("rc=0", proc.stdout, proc.stderr)
                    self.assertIn(f"chat_manage_project       = {expected}", dest.read_text())


class InstallDefaultsFileTest(unittest.TestCase):
    """install.defaults.env holds every default, and only defaults.

    One file, one job. The alternative -- a `${VAR:-value}` at each point of use
    -- is a second copy of the default living next to the code that reads it,
    and copies drift: that is how the installer's permission-set default once
    disagreed with the provisioner's, and how the chart sat on LiteLLM v1.92.0
    for a release after the kustomize base had moved on.
    """

    _DEFAULTS = _REPO_ROOT / "install.defaults.env"
    _INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"

    def test_the_file_ships_with_the_repository(self):
        """Not git-ignored, unlike install.env. Every front door needs it to
        decide anything at all, including on a fresh clone."""
        self.assertTrue(self._DEFAULTS.is_file())
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "install.defaults.env"],
            cwd=str(_REPO_ROOT), capture_output=True, text=True,
        )
        self.assertEqual(tracked.returncode, 0, "install.defaults.env must be committed")

    def test_it_holds_nothing_but_defaults(self):
        """A configuration key here would apply to every install rather than
        one, which is the opposite of what install.env is for."""
        assignments = [
            line.split("=", 1)[0].strip()
            for line in self._DEFAULTS.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#") and "=" in line
        ]
        self.assertTrue(assignments, "the defaults file declares nothing")
        for name in assignments:
            with self.subTest(name=name):
                self.assertTrue(
                    name.startswith("DEFAULT_"),
                    f"{name} is not a default; install configuration belongs in install.env",
                )

    def test_the_defaults_are_not_inlined_anywhere_else(self):
        """installer_common.sh must source them, not restate them."""
        source = self._INSTALLER_COMMON.read_text()
        self.assertIn("install.defaults.env", source)
        # re.MULTILINE, or `^` anchors at offset 0 only and a DEFAULT_* added
        # anywhere below the first line passes this guard unnoticed.
        self.assertNotRegex(
            source,
            re.compile(r"^DEFAULT_\w+=", re.MULTILINE),
            "installer_common.sh must not declare a default; they live in "
            "install.defaults.env so there is exactly one copy",
        )

    def test_sourcing_the_helpers_puts_them_in_scope(self):
        """The half that can break silently: whether the source actually
        resolves. Under `set -u` a missing constant aborts rather than
        expanding empty, so this is what a broken path would look like."""
        proc = subprocess.run(
            ["bash", "-c",
             f'set -u; source "{self._INSTALLER_COMMON}"; '
             'echo "$DEFAULT_CLUSTER_NAME|$DEFAULT_CLUSTER_MODE|$DEFAULT_MEMORY|'
             '$DEFAULT_PERMISSION_SET|$DEFAULT_REGISTRY_PREFIX"'],
            capture_output=True, text=True, cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip(),
            "platform-agent-host|autopilot|file|read-only|ghcr.io/gke-labs/kube-agents",
        )

    def test_they_are_not_exported(self):
        """Shell variables, not environment. install.env is sourced with
        `set -a` because its values must reach Terraform; these must not --
        DEFAULT_* in the environment the agent and Terraform see would be noise
        at best and an accidental override at worst.
        """
        proc = subprocess.run(
            ["bash", "-c",
             f'source "{self._INSTALLER_COMMON}" >/dev/null 2>&1; '
             'env | grep -c "^DEFAULT_" || true'],
            capture_output=True, text=True, cwd=str(_REPO_ROOT),
        )
        self.assertEqual(proc.stdout.strip(), "0", "DEFAULT_* leaked into the environment")

    def test_it_is_found_from_any_working_directory(self):
        """upgrade.sh and uninstall.sh source the helpers from a fresh clone,
        so the path is resolved relative to installer_common.sh rather than to
        the caller's cwd."""
        proc = subprocess.run(
            ["bash", "-c",
             f'set -u; source "{self._INSTALLER_COMMON}"; echo "$DEFAULT_CLUSTER_MODE"'],
            capture_output=True, text=True, cwd=tempfile.gettempdir(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "autopilot")

    def test_the_chart_carries_the_same_per_provider_models(self):
        """charts/kube-agents/templates/_helpers.tpl (kube-agents.litellmModel)
        keeps its own copy of the per-provider default models for a
        hand-driven Helm install, because a chart cannot source this file. The copy is allowed only while it is
        equal, and this is what makes that true."""
        proc = _INSTALLER_WORKER.run(
            'set -u\n'
            'for p in gemini openai anthropic vertex_ai sap; do '
            'echo "$p=$(default_model_for_provider "$p")"; done'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        defaults = dict(line.split("=", 1) for line in proc.stdout.split())
        chart = (_REPO_ROOT / "charts" / "kube-agents" / "templates" / "_helpers.tpl").read_text()
        table = re.search(r'\$defaultModels := dict (.*?) \}\}', chart)
        self.assertIsNotNone(table, "_helpers.tpl no longer declares $defaultModels")
        chart_models = dict(re.findall(r'"(\w+)" "([^"]+)"', table.group(1)))
        self.assertEqual(chart_models, defaults)
        # Two more copies of the Gemini default: the operator's providers file,
        # which the admin console shows, and the web console's fallback.
        providers = json.loads(
            (_REPO_ROOT / "k8s-operator" / "config" / "integrations" / "litellm" / "providers.json").read_text()
        )["providers"]
        for provider in providers:
            if provider["id"] in ("gemini", "vertex_ai"):
                self.assertEqual(provider["defaultModel"], defaults[provider["id"]], provider["id"])
        console = (_REPO_ROOT / "a2a" / "cmd" / "web-console" / "models.go").read_text()
        fallback = re.search(r'defaultGeminiModel = "([^"]+)"', console)
        self.assertIsNotNone(fallback, "models.go no longer declares defaultGeminiModel")
        self.assertEqual(fallback.group(1), defaults["gemini"])

    def test_the_state_location_derives_from_the_defaults(self):
        """installer_common.sh and lifecycle.sh both derive the bucket and the
        prefix; both read these values, so the two cannot name different
        objects. The literal here is the contract every existing install's
        state already sits under."""
        proc = _INSTALLER_WORKER.run(
            'set -u\n'
            'PROJECT_ID=p CLUSTER_NAME=c; echo "$(tf_state_bucket) $(tf_state_prefix)"; '
            'KUBE_AGENTS_STATE_BUCKET=named; echo "$(tf_state_bucket)"'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split("\n")[:2],
                         ["p-kube-agents-tfstate kube-agents/c", "named"])


class NormalizeMemoryVarsTest(unittest.TestCase):
    """install.env's MEMORY must beat an inherited MEMORY_PROVIDER.

    The input and the generator spell the setting differently, so the load
    order that gives install.env the last word on every other key cannot do it
    for this one. MEMORY_PROVIDER still reaches a run from the environment --
    a CI job, a dev shell that sourced scripts/installer/vars.sh, or an
    install.env that carries both -- and write_tfvars_from_state prefers it, so
    without the normalizer the inherited provider wins and an upgrade
    regenerates the tfvars against the wrong store, the apply then deleting the
    Hindsight API and its Postgres. #1060 item 5, on the front doors install.sh
    does not cover.
    """

    _INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"

    def _normalize(self, assignments):
        proc = _INSTALLER_WORKER.run(
            f'set -u\n{_PRINT_STUBS}\n{assignments}\nnormalize_memory_vars\necho "P=${{MEMORY_PROVIDER:-}}"',
            env=get_isolated_test_env(absent=("MEMORY", "MEMORY_PROVIDER")),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def test_the_install_env_mode_overrides_an_inherited_provider(self):
        """The environment says the file store, the operator's install.env says
        Hindsight, and the generated provider must be Hindsight's."""
        self.assertEqual(
            "P=kube_agents_memory",
            self._normalize('MEMORY_PROVIDER=multiuser_memory\nMEMORY=hindsight'),
        )

    def test_every_mode_translates(self):
        for mode, provider in (
            ("hindsight", "kube_agents_memory"),
            ("file", "multiuser_memory"),
            ("off", "none"),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(
                    f"P={provider}",
                    self._normalize(f'MEMORY_PROVIDER=multiuser_memory\nMEMORY={mode}'),
                )

    def test_nothing_recorded_leaves_the_provider_alone(self):
        """An install whose configuration never carried MEMORY must keep the
        provider it was given."""
        self.assertEqual(
            "P=kube_agents_memory",
            self._normalize('MEMORY_PROVIDER=kube_agents_memory'),
        )

    def test_an_unrecognised_mode_leaves_the_provider_alone(self):
        """A typo in install.env must not silently retarget the store: blanking
        the provider here would fall through to the project default and plan
        the same deletion the normalizer exists to prevent."""
        self.assertEqual(
            "P=kube_agents_memory",
            self._normalize('MEMORY_PROVIDER=kube_agents_memory\nMEMORY=hindsigt'),
        )

    def test_the_front_doors_that_generate_tfvars_call_it(self):
        """upgrade.sh, uninstall.sh and install.sh's Day-2 menu each load
        install.env into an environment they did not clear, and each generates
        tfvars without passing through install.sh's parameter block. A caller
        that skips the normalizer has the defect back."""
        for name in ("upgrade.sh", "uninstall.sh", "install.sh"):
            with self.subTest(name=name):
                self.assertIn(
                    "normalize_memory_vars",
                    (_REPO_ROOT / name).read_text(),
                    f"{name} generates tfvars outside install.sh's parameter "
                    "block; it must normalize MEMORY against MEMORY_PROVIDER",
                )


class HelmReleaseSelfHealingTest(unittest.TestCase):
    # Appended to an ensure_clean_helm_release call: reports the flag
    # upgrade.sh's restore_moved_checkout reads to say "after repairing the
    # pending Helm release" instead of "Nothing was applied", and keeps the
    # function's own exit code. test_upgrade_script.py sets the flag by hand to
    # pin that reader; these pin the writer, at each arm that repairs.
    _REPORT_REPAIRED = '; rc=$?; echo "REPAIRED=[${HELM_RELEASE_REPAIRED:-}]"; exit "$rc"'

    def _run_helm_test(self, script, helm_script, env_overrides=None, extra_bins=None):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            fn_stubs = []
            if helm_script.startswith(_ENV_BASH_SHEBANG):
                fn_stubs.append(_bash_stub_function("helm", helm_script))
            else:
                helm = bin_dir / "helm"
                helm.write_text(_stub_executable_text(helm_script))
                helm.chmod(helm.stat().st_mode | stat.S_IEXEC)
            if extra_bins:
                for name, content in extra_bins.items():
                    if name in _WORKER_FN_STUB_BINS and content.startswith(_ENV_BASH_SHEBANG):
                        fn_stubs.append(_bash_stub_function(name, content))
                    else:
                        target = bin_dir / name
                        target.write_text(_stub_executable_text(content))
                        target.chmod(target.stat().st_mode | stat.S_IEXEC)
            # An empty kubeconfig of the test's own: ensure_clean_helm_release
            # asks kubectl for a pending release's Secret, and a developer's
            # default context must never answer a unit test.
            kubeconfig = pathlib.Path(tmp) / "kubeconfig"
            kubeconfig.touch()
            full_env = get_isolated_test_env(
                overrides={"KUBECONFIG": str(kubeconfig), **(env_overrides or {})}, bin_dir=str(bin_dir)
            )
            body = (
                "set -u\n"
                f"{_PRINT_STUBS}\n"
                'print_warning() { echo "WARNING: $*" >&2; }\n'
                'print_success() { echo "SUCCESS: $*" >&2; }\n'
                f"{''.join(fn_stubs)}"
                f"{script}"
            )
            return _INSTALLER_WORKER.run(body, env=full_env)

    def test_clean_deployed_release_is_noop(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"status kube-agents"* ]]; then\n'
            '  echo \'{"name": "kube-agents", "info": {"status": "deployed"}}\'\n'
            '  exit 0\n'
            'fi\n'
            'echo "unexpected helm call: $*" >&2\n'
            'exit 1\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Rolling back", proc.stderr)
        self.assertIn("REPAIRED=[]", proc.stdout, proc.stderr)

    def test_missing_release_does_not_fire_err_trap(self):
        # A first install onto an existing cluster: `helm status` exits 1
        # because no release exists, helm_release_status answers empty and the
        # caller carries on. Under the front doors' `set -E` the $(...) around
        # the probe inherits their ERR trap, and on bash 3.2 (macOS's default)
        # the trap fires inside the subshell unless `trap - ERR` clears it
        # there: an abort banner and a FAILED report from a successful run
        # (#1798).
        if not _bash_runs_inherited_err_trap_in_substitution():
            self.skipTest(_SKIP_UNLESS_TRAP_FIRES)
        helm_script = (
            '#!/usr/bin/env bash\n'
            'echo "Error: release: not found" >&2\n'
            'exit 1\n'
        )
        script = (
            "set -E\n"
            "trap 'echo \"ERR_TRAP_FIRED\" >&2' ERR\n"
            'status="$(helm_release_status kube-agents kubeagents-system)"\n'
            'echo "status=[$status] done"\n'
        )
        proc = self._run_helm_test(script, helm_script)
        self.assertIn("status=[] done", proc.stdout, proc.stderr)
        self.assertNotIn("ERR_TRAP_FIRED", proc.stderr)

    # ── clear_failed_initial_helm_release: the retry after a first apply died ─

    # The state coordinates the function reads through tf_state_read; the
    # gcloud stub decides what the state says, and the kubectl stub which
    # cluster the current context names.
    _STATE_ENV = {"PROJECT_ID": "test-project", "CLUSTER_NAME": "test-cluster", "REGION": "us-central1"}
    _NO_STATE_GCLOUD = (
        "#!/usr/bin/env bash\n"
        "echo 'ERROR: (gcloud.storage.cat) The following URLs matched no objects or files' >&2\n"
        "exit 1\n"
    )
    _UNREADABLE_STATE_GCLOUD = (
        "#!/usr/bin/env bash\n"
        "echo 'ERROR: (gcloud.storage.cat) HTTPError 503: Service Unavailable' >&2\n"
        "exit 1\n"
    )
    _THIS_CLUSTER_KUBECTL = (
        "#!/usr/bin/env bash\n"
        "echo gke_test-project_us-central1_test-cluster\n"
    )
    _OTHER_CLUSTER_KUBECTL = (
        "#!/usr/bin/env bash\n"
        "echo gke_someone-else_europe-west1_their-cluster\n"
    )

    @staticmethod
    def _failed_release_helm(history, uninstall='echo "UNINSTALL EXECUTED" >&2; exit 0'):
        return (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "failed"}}\'; exit 0 ;;\n'
            f'  *"history kube-agents"*) echo \'{history}\'; exit 0 ;;\n'
            f'  *"uninstall kube-agents"*) {uninstall} ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )

    def _run_clear(self, helm_script, gcloud=None, kubectl=None):
        return self._run_helm_test(
            'clear_failed_initial_helm_release kube-agents kubeagents-system; echo "rc=$?"',
            helm_script,
            env_overrides=self._STATE_ENV,
            extra_bins={"gcloud": gcloud or self._NO_STATE_GCLOUD,
                        "kubectl": kubectl or self._THIS_CLUSTER_KUBECTL},
        )

    def test_failed_release_that_never_deployed_is_uninstalled(self):
        proc = self._run_clear(self._failed_release_helm('[{"revision": 1, "status": "failed"}]'))
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertIn("UNINSTALL EXECUTED", proc.stderr)
        self.assertIn("no revision of it ever deployed", proc.stderr)

    def test_failed_release_that_served_before_is_left_alone(self):
        proc = self._run_clear(self._failed_release_helm(
            '[{"revision": 1, "status": "superseded"}, {"revision": 2, "status": "failed"}]'))
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        self.assertIn("served before", proc.stderr)

    def test_failed_release_the_state_manages_is_left_to_terraform(self):
        kube_agents_state = _state_doc([
            {"mode": "managed", "type": "helm_release", "name": "kube_agents",
             "instances": [{"attributes": {"id": "kube-agents"}}]},
        ])
        state_gcloud = (
            "#!/usr/bin/env bash\n"
            f"printf '%s' '{kube_agents_state}'\n"
            "exit 0\n"
        )
        proc = self._run_clear(self._failed_release_helm('[{"revision": 1, "status": "failed"}]'),
                               gcloud=state_gcloud)
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)

    def test_failed_release_is_left_alone_when_the_state_cannot_be_read(self):
        proc = self._run_clear(self._failed_release_helm('[{"revision": 1, "status": "failed"}]'),
                               gcloud=self._UNREADABLE_STATE_GCLOUD)
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        self.assertIn("could not be read", proc.stderr)

    def test_another_clusters_context_is_never_inspected(self):
        # The one destructive step here must not run against whatever
        # cluster the operator's kubeconfig last pointed at.
        proc = self._run_clear(self._failed_release_helm('[{"revision": 1, "status": "failed"}]'),
                               kubectl=self._OTHER_CLUSTER_KUBECTL)
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        self.assertNotIn("status kube-agents", proc.stderr)

    def test_deployed_release_is_not_touched(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "deployed"}}\'; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_clear(helm_script)
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("unexpected helm call", proc.stderr)

    def test_pending_install_first_release_is_reported_not_uninstalled(self):
        # An interrupted first apply leaves pending-install, which Helm refuses
        # the name for too -- but so does an install running right now, and
        # the two cannot be told apart here.
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-install"}}\'; exit 0 ;;\n'
            '  *"uninstall kube-agents"*) echo "UNINSTALL EXECUTED" >&2; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_clear(helm_script)
        self.assertIn("rc=0\n", proc.stdout, proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        self.assertIn("helm uninstall kube-agents -n kubeagents-system", proc.stderr)

    def test_a_failed_uninstall_stops_the_run(self):
        proc = self._run_clear(self._failed_release_helm('[{"revision": 1, "status": "failed"}]',
                                                         uninstall='echo "boom" >&2; exit 1'))
        self.assertIn("rc=1\n", proc.stdout, proc.stderr)
        self.assertIn("Could not uninstall", proc.stderr)

    def test_pending_install_refuses_uninstall_by_default(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-install"}}\'; exit 0 ;;\n'
            '  *"uninstall kube-agents"*) echo "UNINSTALL EXECUTED" >&2; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Automatic uninstall is blocked", proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        # A refusal repaired nothing, and must not claim to have.
        self.assertIn("REPAIRED=[]", proc.stdout, proc.stderr)

    def test_pending_install_uninstalls_when_opted_in(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-install"}}\'; exit 0 ;;\n'
            '  *"uninstall kube-agents"*) echo "Uninstall successful"; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
            env_overrides={"ALLOW_UNINSTALL_PENDING_RELEASE": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Successfully cleaned up stuck pending-install release", proc.stderr)
        self.assertIn("REPAIRED=[true]", proc.stdout, proc.stderr)

    def test_pending_upgrade_recovers_to_last_good_revision(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\'; exit 0 ;;\n'
            '  *"history kube-agents"*) echo \'[{"revision": 1, "status": "superseded"}, {"revision": 2, "status": "superseded"}, {"revision": 3, "status": "pending-upgrade"}]\'; exit 0 ;;\n'
            '  *"rollback kube-agents 2"*) echo "Rollback successful"; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Rolling back 'kube-agents' to revision 2", proc.stderr)
        self.assertIn("REPAIRED=[true]", proc.stdout, proc.stderr)

    def test_pending_upgrade_without_prior_good_revision_refuses_uninstall_by_default(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\'; exit 0 ;;\n'
            '  *"history kube-agents"*) echo \'[{"revision": 1, "status": "failed"}]\'; exit 0 ;;\n'
            '  *"uninstall kube-agents"*) echo "UNINSTALL EXECUTED" >&2; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Automatic uninstall is blocked", proc.stderr)
        self.assertNotIn("UNINSTALL EXECUTED", proc.stderr)
        # A refusal repaired nothing, and must not claim to have.
        self.assertIn("REPAIRED=[]", proc.stdout, proc.stderr)

    def test_pending_upgrade_without_prior_good_revision_uninstalls_when_opted_in(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\'; exit 0 ;;\n'
            '  *"history kube-agents"*) echo \'[{"revision": 1, "status": "failed"}]\'; exit 0 ;;\n'
            '  *"uninstall kube-agents"*) echo "Uninstall successful"; exit 0 ;;\n'
            '  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system' + self._REPORT_REPAIRED,
            helm_script,
            env_overrides={"ALLOW_UNINSTALL_PENDING_RELEASE": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REPAIRED=[true]", proc.stdout, proc.stderr)

    def test_pending_upgrade_in_flight_waits_and_succeeds_when_deployed(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "pending_stage"
            helm_script = (
                f'#!/usr/bin/env bash\n'
                f'case "$*" in\n'
                f'  *"status kube-agents"*)\n'
                f'    if [ ! -f "{marker}" ]; then\n'
                f'      touch "{marker}"\n'
                f'      echo \'{{"name": "kube-agents", "info": {{"status": "pending-upgrade"}}}}\'\n'
                f'    else\n'
                f'      echo \'{{"name": "kube-agents", "info": {{"status": "deployed"}}}}\'\n'
                f'    fi\n'
                f'    exit 0 ;;\n'
                f'  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
                f'esac\n'
            )
            proc = self._run_helm_test(
                'ensure_clean_helm_release kube-agents kubeagents-system',
                helm_script,
                env_overrides={
                    "HELM_LOCK_WAIT_TIMEOUT": "5",
                    "HELM_LOCK_POLL_INTERVAL": "1",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("In-flight Helm operation completed successfully", proc.stderr)



    def test_helm_release_status_reports_correctly(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"status kube-agents"* ]]; then\n'
            '  echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n'
        )
        proc = self._run_helm_test('helm_release_status kube-agents kubeagents-system', helm_script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "pending-upgrade")

    def test_missing_release_is_noop(self):
        helm_script = '#!/usr/bin/env bash\nexit 1\n'
        proc = self._run_helm_test('ensure_clean_helm_release kube-agents kubeagents-system', helm_script)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_parse_rfc3339_epoch_formats(self):
        proc = self._run_helm_test(
            'parse_rfc3339_epoch "2026-09-04T12:00:00Z"',
            '#!/usr/bin/env bash\nexit 0\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1788523200")

        proc_inv = self._run_helm_test(
            'parse_rfc3339_epoch "not-a-valid-timestamp"',
            '#!/usr/bin/env bash\nexit 0\n',
        )
        self.assertNotEqual(proc_inv.returncode, 0)

    def test_parse_rfc3339_epoch_bsd_fallback(self):
        bsd_date_mock = (
            '#!/usr/bin/env bash\n'
            'if [ "${1:-}" = "-d" ]; then\n'
            '  echo "date: illegal option -- d" >&2\n'
            '  exit 1\n'
            'elif [ "${1:-}" = "-u" ] && [ "${2:-}" = "-j" ] && [ "${3:-}" = "-f" ]; then\n'
            '  echo "1788523200"\n'
            '  exit 0\n'
            'fi\n'
            'exec /bin/date "$@"\n'
        )
        proc = self._run_helm_test(
            'parse_rfc3339_epoch "2026-09-04T12:00:00Z"',
            '#!/usr/bin/env bash\nexit 0\n',
            extra_bins={"date": bsd_date_mock},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1788523200")

    def test_pending_upgrade_computes_age_and_waits_with_kubectl_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = pathlib.Path(tmp) / "pending_stage"
            helm_script = (
                f'#!/usr/bin/env bash\n'
                f'case "$*" in\n'
                f'  *"status kube-agents"*)\n'
                f'    if [ ! -f "{marker}" ]; then\n'
                f'      touch "{marker}"\n'
                f'      echo \'{{"name": "kube-agents", "info": {{"status": "pending-upgrade"}}}}\'\n'
                f'    else\n'
                f'      echo \'{{"name": "kube-agents", "info": {{"status": "deployed"}}}}\'\n'
                f'    fi\n'
                f'    exit 0 ;;\n'
                f'  *) echo "unexpected helm call: $*" >&2; exit 1 ;;\n'
                f'esac\n'
            )
            recent_ts = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=30)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            kubectl_script = (
                '#!/usr/bin/env bash\n'
                'case "$*" in\n'
                f'  *"get secret"*) echo "{recent_ts}" ; exit 0 ;;\n'
                '  *) echo "unexpected kubectl call: $*" >&2; exit 1 ;;\n'
                'esac\n'
            )
            proc = self._run_helm_test(
                'ensure_clean_helm_release kube-agents kubeagents-system',
                helm_script,
                env_overrides={
                    "HELM_LOCK_POLL_INTERVAL": "1",
                },
                extra_bins={"kubectl": kubectl_script},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Waiting up to", proc.stderr)
            self.assertIn("In-flight Helm operation completed successfully", proc.stderr)

    def test_pending_upgrade_fails_when_creation_timestamp_unparseable(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"status kube-agents"* ]]; then\n'
            '  echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n'
        )
        kubectl_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"get secret"*) echo "corrupted-unparseable-timestamp" ; exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system',
            helm_script,
            extra_bins={"kubectl": kubectl_script},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Failed to parse creation timestamp 'corrupted-unparseable-timestamp'", proc.stderr)

    def test_pending_upgrade_refuses_recovery_if_wait_times_out_within_operation_window(self):
        helm_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"status kube-agents"*) echo \'{"name": "kube-agents", "info": {"status": "pending-upgrade"}}\' ; exit 0 ;;\n'
            '  *"rollback kube-agents"*) echo "ROLLBACK CALLED" >&2; exit 0 ;;\n'
            '  *) exit 0 ;;\n'
            'esac\n'
        )
        recent_ts = (
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=30)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        kubectl_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            f'  *"get secret"*) echo "{recent_ts}" ; exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'ensure_clean_helm_release kube-agents kubeagents-system',
            helm_script,
            env_overrides={
                "HELM_PENDING_WAIT_MAX": "1",
                "HELM_LOCK_POLL_INTERVAL": "1",
            },
            extra_bins={"kubectl": kubectl_script},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Refusing to recover active operation", proc.stderr)
        self.assertNotIn("ROLLBACK CALLED", proc.stderr)

    def test_running_image_tag_extracts_container_tag(self):
        kubectl_script = (
            '#!/usr/bin/env bash\n'
            'case "$*" in\n'
            '  *"get deployment platform-agent-gateway"*) echo "ghcr.io/gke-labs/kube-agents/platform-agent:0.2.0" ; exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac\n'
        )
        proc = self._run_helm_test(
            'running_image_tag kubeagents-system',
            '#!/usr/bin/env bash\nexit 0\n',
            extra_bins={"kubectl": kubectl_script},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "0.2.0")

    def test_running_image_tag_handles_missing_deployment(self):
        kubectl_script = (
            '#!/usr/bin/env bash\n'
            'exit 1\n'
        )
        proc = self._run_helm_test(
            'running_image_tag kubeagents-system',
            '#!/usr/bin/env bash\nexit 0\n',
            extra_bins={"kubectl": kubectl_script},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")


class MissingEndpointHelperTest(unittest.TestCase):
    """The fallback for a tree with no gke_dns_endpoint.sh beside this file.

    Nothing else reaches it. Every other test here sources the checkout's own
    installer_common.sh, where the helper is always its neighbour, so they all
    take the branch that sources it for real. The arm below is the one an
    incomplete checkout takes, and the two ways it can break are both silent
    until then: a slip in its syntax stops the source at load time, and a stub
    that does not define the function leaves every caller with an undefined
    command.
    """

    def _source_without_helper(self, probe):
        """Source a copy of installer_common.sh with no helper beside it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            installer_dir = root / "scripts" / "installer"
            installer_dir.mkdir(parents=True)
            copied = installer_dir / "installer_common.sh"
            shutil.copy(_INSTALLER_COMMON, copied)
            # Two levels up, where the file looks for them. The defaults are
            # copied because their absence is a hard failure by design -- this
            # test is about the helper's absence alone.
            shutil.copy(_REPO_ROOT / "install.defaults.env", root / "install.defaults.env")
            # gke_dns_endpoint.sh is deliberately NOT created beside the copy.
            bin_dir = root / "bin"
            bin_dir.mkdir()
            body = f'set -u\n{_PRINT_STUBS}\nsource "{copied}"\n{probe}'
            return subprocess.run(
                ["bash", "-c", body],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(bin_dir=str(bin_dir)),
                cwd=str(root),
            )

    def test_a_tree_without_the_helper_still_defines_the_predicate(self):
        # uninstall.sh calls this unconditionally. Were the stub missing or the
        # arm broken, the call would be an undefined command and `set -e` would
        # end a teardown over which endpoint to dial.
        proc = self._source_without_helper('echo "kind=$(type -t gke_dns_endpoint_flag)"')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("kind=function", proc.stdout, proc.stderr)

    def test_the_stub_leaves_the_flag_empty_so_the_fetch_is_unchanged(self):
        # The empty flag is the command that ran before the helper existed, and
        # it still reaches every cluster with a routable IP endpoint. A stub
        # that left a stale value in place would splice it into get-credentials.
        proc = self._source_without_helper(
            'GKE_DNS_ENDPOINT_FLAG=--stale\n'
            'gke_dns_endpoint_flag some-cluster us-central1 some-project\n'
            'echo "flag=[${GKE_DNS_ENDPOINT_FLAG}]"'
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("flag=[]", proc.stdout, proc.stderr)

    def test_it_says_so_rather_than_falling_back_in_silence(self):
        # uninstall.sh and upgrade.sh are the front doors that reach this; the
        # next thing their operator sees is an unrelated-looking missing key.
        proc = self._source_without_helper("true")
        self.assertIn("gke_dns_endpoint.sh", proc.stderr)
        self.assertIn("IP endpoint", proc.stderr)


class ToleratedProbesClearErrTrapTest(unittest.TestCase):
    """The library's tolerated probes clear the inherited ERR trap inside their $(...).

    The front doors' own handlers exit a subshell silently, so a probe there
    needs no guard; this library cannot know its caller's trap, so its probes
    guard themselves. The behavioural tests above cannot see the guard missing
    on the bash CI runs, so this pins the shape: each probe whose non-zero exit
    the caller handles begins its substitution with `trap - ERR;`. Dropping the
    prefix at any of them brings back the bash 3.2 abort banner and FAILED
    report under a caller whose trap is not subshell-aware (#1798), and this is
    the test that goes red for it.
    """

    # (file, guarded substring, how many times it appears). The unguarded form
    # is the same text without the prefix, and must not appear at all.
    GUARDED_PROBES = (
        (_INSTALLER_COMMON, 'response=$(trap - ERR; curl ', 1),
        (_INSTALLER_COMMON, 'image="$(trap - ERR; kubectl get deployment ', 1),
        (_INSTALLER_COMMON, 'status_json="$(trap - ERR; helm status ', 1),
        (_INSTALLER_COMMON, 'history_json="$(trap - ERR; helm history ', 3),
        (_INSTALLER_COMMON, 'last_good_rev="$(trap - ERR; printf ', 1),
        (_INSTALLER_COMMON, 'out="$({ trap - ERR; kubectl get ', 1),
        (_GKE_DNS_ENDPOINT, 'described=$(trap - ERR; gcloud container clusters describe ', 1),
        (_INSTALLER_COMMON, 'PLATFORM_AGENT_CR_JSON="$(trap - ERR; kubectl --context ', 1),
        (_INSTALLER_COMMON, 'agent_modes="$(trap - ERR; kubectl --context ', 1),
        (_INSTALLER_COMMON, 'PLATFORM_AGENT_RECORD_JSON="$(trap - ERR; helm get values ', 1),
        (_INSTALLER_COMMON, 'served_rev="$(trap - ERR; printf ', 1),
        (_INSTALLER_COMMON, 'PLATFORM_AGENT_SERVED_JSON="$(trap - ERR; helm get values ', 1),
        (_INSTALLER_COMMON, 'verdict="$(trap - ERR; printf ', 1),
        (_INSTALLER_COMMON, 'constraint="$(trap - ERR; _scope_policy_denying_asset_api ', 1),
        (_INSTALLER_COMMON, 'reason="$(trap - ERR; _scope_container_can_set_iam ', 6),
        (_INSTALLER_COMMON, 'token="$(trap - ERR; _scope_terraform_access_token)"', 2),
        (_INSTALLER_COMMON, 'rendered="$(trap - ERR; helm template ', 1),
        (_INSTALLER_COMMON, 'summary="$(trap - ERR; render_footprint_summary ', 1),
        (_INSTALLER_COMMON, 'groups="$(trap - ERR; ipv6_groups ', 1),
        (_INSTALLER_COMMON, 'missing="$(trap - ERR; scope_selector_apis_missing ', 1),
        (_INSTALLER_COMMON, 'host_port="$(trap - ERR; openai_compatible_url_host_port ', 1),
        (_INSTALLER_COMMON, 'redaction_rules="$(trap - ERR; hcl_redaction_rules ', 1),
        (_INSTALLER_COMMON, 'probe_dir="$(trap - ERR; mktemp -d ', 1),
        (_INSTALLER_COMMON, 'err_file="$(trap - ERR; mktemp ', 1),
    )

    def test_each_tolerated_probe_clears_the_trap_inside_its_substitution(self):
        sources = {}
        for path, guarded, count in self.GUARDED_PROBES:
            source = sources.setdefault(path, path.read_text())
            unguarded = guarded.replace("trap - ERR; ", "")
            with self.subTest(file=path.name, probe=unguarded.strip()):
                self.assertEqual(source.count(guarded), count, f"{path.name}: {guarded!r}")
                self.assertNotIn(unguarded, source, f"{path.name}: a probe lost its `trap - ERR`")


class ScopeKeysReachTheTfvarsTest(unittest.TestCase):
    """The five SCOPE_* keys become the composition's `scope` object.

    Always a full block, empty lists included: the reconcile reads an emptied
    projects list as the declaration that drops projects and a missing block as
    no declaration (docs/designs/multi-project-scope.md §7), so the generator
    never omits it. Only the shape of an excluded cluster is checked here; the
    CRD's patterns, caps and repeats are the module variable's validations.
    """

    # The generator harness, borrowed rather than inherited: subclassing the
    # concrete test class would run its whole suite a second time.
    _run = InstallerCommonTest._run
    _tfvars = InstallerCommonTest._tfvars

    EMPTY_BLOCK = (
        "scope = {\n"
        "  projects         = []\n"
        "  folders          = []\n"
        "  organizations    = []\n"
        "  shared_vpc_hosts = []\n"
        "  metrics_scopes   = []\n"
        "  exclude = {\n"
        "    projects = []\n"
        "    clusters = []\n"
        "  }\n"
        "}\n"
    )

    def _scope_env(self, **keys):
        env = {"API_SERVER_KEY": "k", "SCOPE_PROJECTS": "", "SCOPE_FOLDERS": "", "SCOPE_ORGANIZATIONS": "",
               "SCOPE_SHARED_VPC_HOSTS": "", "SCOPE_METRICS_SCOPES": "",
               "SCOPE_EXCLUDE_PROJECTS": "", "SCOPE_EXCLUDE_CLUSTERS": ""}
        env.update(keys)
        return env

    def test_an_install_with_no_scope_key_renders_an_empty_present_block(self):
        content = self._tfvars(self._scope_env())
        self.assertIn(self.EMPTY_BLOCK, content)

    def test_the_cap_is_written_only_when_set(self):
        # Unset, the CRD's and the module's default apply and the block names
        # no cap; set, it is written where the module's object carries it.
        self.assertNotIn("max_projects", self._tfvars(self._scope_env()))
        content = self._tfvars(self._scope_env(SCOPE_MAX_PROJECTS="250"))
        self.assertIn("  metrics_scopes   = []\n  max_projects     = 250\n  exclude = {\n", content)

    def test_a_malformed_cap_in_install_env_stops_the_writer_before_a_file_exists(self):
        # upgrade.sh and the Day-2 menu reach the generator without install.sh's
        # parameter block, so the writer checks the value itself.
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(f'write_tfvars_from_state "{dest}"; echo "rc=$?"', env=self._scope_env(SCOPE_MAX_PROJECTS="lots"))
            self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
            self.assertIn("SCOPE_MAX_PROJECTS='lots' is not a whole number from 1 to 5000", proc.stdout + proc.stderr)
            self.assertFalse(dest.exists())

    def test_a_cap_outside_the_crds_bounds_stops_the_run_naming_the_key(self):
        printers = 'print_error() { echo "ERROR: $*"; }; print_info() { :; }; print_warning() { :; }; print_success() { :; }\n'
        for bad in ("0", "abc", "5001", "2.5", "-3", " 12", "18446744073709551716"):
            with self.subTest(bad=bad):
                proc = _INSTALLER_WORKER.run(
                    f'{printers}require_scope_max_projects {shlex.quote(bad)}; echo "rc=$?"'
                )
                self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
                self.assertIn(f"SCOPE_MAX_PROJECTS='{bad}' is not a whole number from 1 to 5000", proc.stdout)
        for good in ("", "1", "250", "5000", "0250"):
            with self.subTest(good=good):
                proc = _INSTALLER_WORKER.run(
                    f'{printers}require_scope_max_projects {shlex.quote(good)}; echo "rc=$?"'
                )
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)

    def test_the_keys_are_carried_verbatim_into_the_block(self):
        content = self._tfvars(self._scope_env(
            SCOPE_PROJECTS="payments-prod, payments-staging",
            SCOPE_FOLDERS="123456789012 210987654321",
            SCOPE_ORGANIZATIONS="987654321098",
            SCOPE_SHARED_VPC_HOSTS="shared-net-host, shared-net-host-2",
            SCOPE_METRICS_SCOPES="observability-hub",
            SCOPE_EXCLUDE_PROJECTS="*-sandbox kube-agents-demo-0[2-9]",
            SCOPE_EXCLUDE_CLUSTERS="payments-staging/us-central1/scratch-cluster,p2/us-east1-b/c2",
        ))
        self.assertIn(
            "scope = {\n"
            '  projects         = ["payments-prod", "payments-staging"]\n'
            '  folders          = ["123456789012", "210987654321"]\n'
            '  organizations    = ["987654321098"]\n'
            '  shared_vpc_hosts = ["shared-net-host", "shared-net-host-2"]\n'
            '  metrics_scopes   = ["observability-hub"]\n'
            "  exclude = {\n"
            '    projects = ["*-sandbox", "kube-agents-demo-0[2-9]"]\n'
            '    clusters = [{ project_id = "payments-staging", location = "us-central1", cluster_name = "scratch-cluster" }, '
            '{ project_id = "p2", location = "us-east1-b", cluster_name = "c2" }]\n'
            "  }\n"
            "}\n",
            content,
        )

    def test_a_glob_is_never_expanded_against_the_working_directory(self):
        # hcl_csv_list splits an unquoted string; with globbing on, *-sandbox
        # beside a file named team-a-sandbox renders the file name.
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as out_dir:
            for name in ("team-a-sandbox", "team-b-sandbox"):
                (pathlib.Path(cwd) / name).write_text("")
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'cd "{cwd}" && write_tfvars_from_state "{dest}"; echo "rc=$?"; '
                'case "$-" in *f*) echo "noglob-left-on" ;; *) echo "noglob-restored" ;; esac',
                env=self._scope_env(SCOPE_EXCLUDE_PROJECTS="*-sandbox", SCOPE_PROJECTS="*-sandbox"),
            )
            self.assertIn("rc=0", proc.stdout, proc.stderr)
            self.assertIn("noglob-restored", proc.stdout)
            content = dest.read_text()
            self.assertIn('projects = ["*-sandbox"]', content)
            self.assertNotIn("team-a-sandbox", content)

    def test_a_malformed_cluster_entry_is_refused_before_the_file_is_written(self):
        for bad in ("payments-staging/us-central1", "a/b/c/", "a//c", "/b/c", "a/b/c/d"):
            with self.subTest(entry=bad), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env=self._scope_env(SCOPE_EXCLUDE_CLUSTERS=f"a-good/us-central1/one, {bad}"),
                )
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn(f"SCOPE_EXCLUDE_CLUSTERS entry '{bad}' is not project/location/cluster",
                              proc.stderr + proc.stdout)
                self.assertFalse(dest.exists(), "no tfvars is written for an entry the block cannot render")
                self.assertFalse((pathlib.Path(out_dir) / "terraform.tfvars.tmp").exists())

    def test_a_container_id_that_is_not_a_bare_number_is_refused_before_the_file_is_written(self):
        # A folders/<id> spelling would otherwise reach terraform's variable
        # validation with a message naming neither the key nor the entry.
        for key, bad in (("SCOPE_FOLDERS", "folders/123456789012"), ("SCOPE_ORGANIZATIONS", "organizations/1"),
                         ("SCOPE_FOLDERS", "my-folder"), ("SCOPE_ORGANIZATIONS", "123456789012345678901")):
            with self.subTest(key=key, entry=bad), tempfile.TemporaryDirectory() as out_dir:
                dest = pathlib.Path(out_dir) / "terraform.tfvars"
                proc = self._run(
                    f'rc=0; write_tfvars_from_state "{dest}" || rc=$?; echo "rc=$rc"',
                    env=self._scope_env(**{key: f"123456789012, {bad}"}),
                )
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn(f"{key} entry '{bad}' is not a numeric Resource Manager ID", proc.stderr + proc.stdout)
                self.assertFalse(dest.exists())


# What kubectl prints to stderr for a PlatformAgent list that fails.
# client-go's discovery line for another API group that answers 404, which
# comes before kubectl's own line whenever discovery meets such a group:
_KUBECTL_DISCOVERY_404 = ('E1209 10:15:07.529902   78671 memcache.go:287] "Unhandled Error" err="couldn\'t get '
                          'resource list for external.metrics.k8s.io/v1beta1: the server could not find the '
                          'requested resource"\n')
# A discovery cache that still lists the type after its CRD went:
_KUBECTL_STALE_DISCOVERY = ('Error from server (NotFound): Unable to list "kubeagents.x-k8s.io/v1alpha1, '
                            'Resource=platformagents": the server could not find the requested resource '
                            "(get platformagents.kubeagents.x-k8s.io)\n")
# RBAC refuses the list:
_KUBECTL_LIST_DENIED = ('Error from server (Forbidden): platformagents.kubeagents.x-k8s.io is forbidden: User "x" '
                        'cannot list resource "platformagents" in API group "kubeagents.x-k8s.io" at the cluster scope\n')

_LIVE_SCOPE_CR = (
    '{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"projects":["p3-project","p2-project"],'
    '"exclude":{"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}]}'
)
_LIVE_SCOPE_LINES = (
    'SCOPE_PROJECTS="p2-project p3-project"',
    'SCOPE_FOLDERS=""',
    'SCOPE_ORGANIZATIONS=""',
    'SCOPE_SHARED_VPC_HOSTS=""',
    'SCOPE_METRICS_SCOPES=""',
    'SCOPE_EXCLUDE_PROJECTS=""',
    'SCOPE_EXCLUDE_CLUSTERS="p2-project/us-central1/c1"',
)


class PreApplyScopeCheckTest(unittest.TestCase):
    """refuse_apply_over_undeclared_scope: L (live CR), R (release record),
    K (the keys). Refused only when L is present and non-empty and matches
    neither R nor K; every read that cannot decide fails closed, except under
    "warn", where a plan applies nothing.
    """

    def _run(self, cr, record, keys=None, mode="", context_present=True, served=None, latest_failed=True,
             python_noise=False):
        """cr / record: a JSON string the stub prints, or one of the failure
        spellings: 'notype', 'norelease', 'err', and for the CR 'stale' and
        'denied', each after client-go's discovery 404 line. served: the values of the
        previous revision; with latest_failed the history reads deployed then
        failed, otherwise superseded then deployed."""
        ctx_rc = 0 if context_present else 1
        cr_case = {
            "notype": 'echo "error: the server doesn\x27t have a resource type \\"platformagents\\"" >&2; exit 1',
            "err": 'echo "Unable to connect to the server: dial tcp: i/o timeout" >&2; exit 1',
            "stale": f"printf '%s' {shlex.quote(_KUBECTL_DISCOVERY_404 + _KUBECTL_STALE_DISCOVERY)} >&2; exit 1",
            "denied": f"printf '%s' {shlex.quote(_KUBECTL_DISCOVERY_404 + _KUBECTL_LIST_DENIED)} >&2; exit 1",
        }.get(cr, f"printf '%s\\n' '{cr}'; exit 0")
        record_case = {
            "norelease": 'echo "Error: release: not found" >&2; exit 1',
            "err": 'echo "Error: Kubernetes cluster unreachable" >&2; exit 1',
        }.get(record, f"printf '%s\\n' '{record}'; exit 0")
        kubectl_body = (
            'case "$*" in\n'
            f'  *"config get-contexts"*) exit {ctx_rc} ;;\n'
            f'  *"get platformagents"*) {cr_case} ;;\n'
            "esac\nexit 1\n"
        )
        if served is None:
            history = '[{"revision": 3, "status": "deployed"}]'
            served_case = "exit 1"
        else:
            history = ('[{"revision": 3, "status": "deployed"}, {"revision": 4, "status": "failed"}]'
                       if latest_failed else
                       '[{"revision": 3, "status": "superseded"}, {"revision": 4, "status": "deployed"}]')
            served_case = f"printf '%s\\n' '{served}'; exit 0"
        helm_body = (
            'case "$*" in\n'
            f'  *"get values"*"--revision 3"*) {served_case} ;;\n'
            f'  *"get values"*) {record_case} ;;\n'
            f'  *"history"*) printf \'%s\\n\' \'{history}\'; exit 0 ;;\n'
            "esac\nexit 1\n"
        )
        env = {"PROJECT_ID": "test-project", "CLUSTER_NAME": "test-cluster", "REGION": "us-central1",
               "SCOPE_PROJECTS": "", "SCOPE_FOLDERS": "", "SCOPE_ORGANIZATIONS": "",
               "SCOPE_SHARED_VPC_HOSTS": "", "SCOPE_METRICS_SCOPES": "",
               "SCOPE_EXCLUDE_PROJECTS": "", "SCOPE_EXCLUDE_CLUSTERS": "",
               # Read as ${VAR:-} like the scope keys: a developer's exported
               # switch must not arm the declaration a case compares against.
               "SCOPED_SA_POOL_ENABLED": ""}
        env.update(keys or {})
        body = (
            "set -u\n"
            'print_error() { echo "ERROR: $*"; }; print_info() { echo "INFO: $*"; }\n'
            'print_warning() { echo "WARN: $*"; }; print_success() { :; }\n'
            + _bash_stub_function("kubectl", kubectl_body)
            + _bash_stub_function("helm", helm_body)
            + f'refuse_apply_over_undeclared_scope kubeagents-system {mode}; echo "rc=$?"\n'
        )
        if python_noise:
            with tempfile.TemporaryDirectory() as tmp:
                bin_dir = pathlib.Path(tmp) / "bin"
                bin_dir.mkdir()
                # An interpreter that writes to stderr and exits 0: PYTHONWARNINGS,
                # -X dev, a half-installed prefix. The verdict must not read it.
                real = shutil.which("python3")
                py_stub = bin_dir / "python3"
                py_stub.write_text(
                    f"{_BASH_SHEBANG}"
                    'echo "warning: stderr noise from the interpreter" >&2\n'
                    f'exec "{real}" "$@"\n'
                )
                py_stub.chmod(py_stub.stat().st_mode | stat.S_IEXEC)
                return _INSTALLER_WORKER.run(body, env=get_isolated_test_env(overrides=env, bin_dir=str(bin_dir)))
        return _INSTALLER_WORKER.run(body, env=get_isolated_test_env(overrides=env))

    def _assert_rc(self, proc, rc):
        self.assertIn(f"rc={rc}", proc.stdout, proc.stdout + proc.stderr)

    def test_nothing_live_to_protect_passes_silently(self):
        for label, cr in (
            ("no PlatformAgent type served", "notype"),
            ("a type the discovery cache still lists", "stale"),
            ("no PlatformAgent", '{"items":[]}'),
            ("a CR without a scope block", '{"items":[{"metadata":{"name":"platform-agent"},"spec":{}}]}'),
            ("a present but empty block", '{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{}}}]}'),
            # spec.hold is an operator's pause outside spec.scope that the chart
            # never renders and Helm's patch leaves alone: not part of the declaration.
            ("a hold alone", '{"items":[{"metadata":{"name":"platform-agent"},"spec":'
                             '{"hold":{"all":true,"reason":"INC-1"}}}]}'),
        ):
            with self.subTest(case=label):
                proc = self._run(cr, "norelease")
                self._assert_rc(proc, 0)
                self.assertNotIn("WARN", proc.stdout)
                self.assertNotIn("ERROR", proc.stdout)

    def test_a_hand_declared_scope_with_no_record_and_no_keys_is_refused_with_the_lines(self):
        proc = self._run(_LIVE_SCOPE_CR, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn("declares a scope this install did not write and install.env does not carry", proc.stdout)
        self.assertIn("retires the projects it drops", proc.stdout)
        for line in _LIVE_SCOPE_LINES:
            with self.subTest(line=line):
                self.assertIn(f"INFO:   {line}", proc.stdout)
        self.assertIn("edit the PlatformAgent", proc.stdout)

    def test_keys_that_carry_the_live_scope_pass_whatever_their_spelling(self):
        # Order, separators and repeats are spelling: every list is compared
        # as a set, the cluster triples included (the CR's list is a map keyed
        # on the triple, so it never repeats; a repeated triple in install.env
        # is Terraform's distinct validation to refuse, with its own message).
        proc = self._run(_LIVE_SCOPE_CR, "norelease", keys={
            "SCOPE_PROJECTS": "p3-project,p2-project p2-project",
            "SCOPE_EXCLUDE_CLUSTERS": "p2-project/us-central1/c1, p2-project/us-central1/c1",
        })
        self._assert_rc(proc, 0)

    def test_a_cap_alone_on_a_scope_less_cr_is_a_hand_edit(self):
        # A CR whose only hand edit is the cap is not "nothing live to protect": the apply
        # would render the default over it. It is refused with the key among the lines
        # until the key records it; the default alone is still an empty declaration.
        capped_only = '{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"maxProjects":250}}}]}'
        proc = self._run(capped_only, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_PROJECTS=""', proc.stdout)
        self.assertIn('INFO:   SCOPE_MAX_PROJECTS="250"', proc.stdout)
        self._assert_rc(self._run(capped_only, "norelease", keys={"SCOPE_MAX_PROJECTS": "250"}), 0)
        self._assert_rc(self._run(capped_only.replace("250", "100"), "norelease"), 0)

    def test_a_cap_set_on_the_cr_by_hand_is_a_hand_edit_until_the_key_records_it(self):
        # The cap is part of the declaration: a CR whose maxProjects differs from
        # what the record and the keys say is refused, with the key among the
        # lines; one at the CRD's default reads as unset, since the API server
        # defaults the field on every CR that carries a scope block.
        capped = _LIVE_SCOPE_CR.replace('"projects":["p3-project","p2-project"],', '"projects":["p3-project","p2-project"],"maxProjects":250,')
        record = ('{"platformAgent":{"scope":{"projects":["p2-project","p3-project"],"exclude":{"projects":[],'
                  '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        proc = self._run(capped, record)
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_MAX_PROJECTS="250"', proc.stdout)
        self._assert_rc(self._run(capped, record, keys={"SCOPE_PROJECTS": "p2-project p3-project",
                                                       "SCOPE_EXCLUDE_CLUSTERS": "p2-project/us-central1/c1",
                                                       "SCOPE_MAX_PROJECTS": "250"}), 0)
        self._assert_rc(self._run(capped, record.replace('"projects":["p2-project","p3-project"],', '"projects":["p2-project","p3-project"],"maxProjects":250,')), 0)
        defaulted = _LIVE_SCOPE_CR.replace('"projects":["p3-project","p2-project"],', '"projects":["p3-project","p2-project"],"maxProjects":100,')
        self._assert_rc(self._run(defaulted, record), 0)
        proc = self._run(defaulted, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_MAX_PROJECTS=""', proc.stdout)
        # The key is among the lines even when the live cap is the default, because it
        # may be the one key the operator has to blank: a record and keys at 250 beside
        # a CR the API server re-defaulted refuse on the cap alone, and the lines the
        # refusal prints must not reproduce the install.env that was refused.
        recorded_at_250 = record.replace('"projects":["p2-project","p3-project"],', '"projects":["p2-project","p3-project"],"maxProjects":250,')
        proc = self._run(defaulted, recorded_at_250, keys={"SCOPE_PROJECTS": "p2-project p3-project",
                                                           "SCOPE_EXCLUDE_CLUSTERS": "p2-project/us-central1/c1",
                                                           "SCOPE_MAX_PROJECTS": "250"})
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_MAX_PROJECTS=""', proc.stdout)

    def test_an_armed_pool_alone_on_a_scope_less_cr_is_a_hand_edit(self):
        # spec.security.scopedServiceAccountPool.enabled is part of the declaration the
        # apply replaces: the generator writes scoped_pool_enabled from
        # SCOPED_SA_POOL_ENABLED alone, false when the key is absent, so a live true
        # the key does not record is disarmed by the next full apply -- its members
        # destroyed and the broker put on the ambient credential. It is refused with
        # the key among the lines, and an armed pool alone is not "nothing live to
        # protect" even with no scope block beside it. The members list is derived
        # from the scope, so only the switch is compared.
        armed_only = ('{"items":[{"metadata":{"name":"platform-agent"},"spec":{"security":{"scopedServiceAccountPool":'
                      '{"enabled":true,"serviceAccounts":[{"projectId":"p2-project","serviceAccountEmail":"ka-x@p.iam.gserviceaccount.com"}]}}}}]}')
        proc = self._run(armed_only, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_PROJECTS=""', proc.stdout)
        self.assertIn('INFO:   SCOPED_SA_POOL_ENABLED="true"', proc.stdout)
        self._assert_rc(self._run(armed_only, "norelease", keys={"SCOPED_SA_POOL_ENABLED": "true"}), 0)
        self._assert_rc(self._run(armed_only, "norelease", keys={"SCOPED_SA_POOL_ENABLED": "yes"}), 0)
        for label, disarmed in (
            ("enabled false", armed_only.replace('"enabled":true', '"enabled":false')),
            ("an empty pool block", '{"items":[{"metadata":{"name":"platform-agent"},"spec":{"security":{"scopedServiceAccountPool":{}}}}]}'),
            ("no security block", '{"items":[{"metadata":{"name":"platform-agent"},"spec":{}}]}'),
        ):
            with self.subTest(case=label):
                proc = self._run(disarmed, "norelease")
                self._assert_rc(proc, 0)
                self.assertNotIn("ERROR", proc.stdout)
                self.assertNotIn("WARN", proc.stdout)

    def test_an_armed_pool_beside_a_scope_is_a_hand_edit_until_the_key_records_it(self):
        # The switch is weighed with the lists and the cap: a CR armed by hand beside a
        # scope the record accounts for is refused on the switch alone, passes once the
        # key records it, and passes when the record carries it (the installer armed it).
        armed = _LIVE_SCOPE_CR.replace('"spec":{"scope"', '"spec":{"security":{"scopedServiceAccountPool":{"enabled":true}},"scope"')
        record = ('{"platformAgent":{"scope":{"projects":["p2-project","p3-project"],"exclude":{"projects":[],'
                  '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        scope_keys = {"SCOPE_PROJECTS": "p2-project p3-project", "SCOPE_EXCLUDE_CLUSTERS": "p2-project/us-central1/c1"}
        proc = self._run(armed, record)
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPED_SA_POOL_ENABLED="true"', proc.stdout)
        self._assert_rc(self._run(armed, record, keys={**scope_keys, "SCOPED_SA_POOL_ENABLED": "true"}), 0)
        armed_record = record.replace('{"platformAgent":{', '{"platformAgent":{"security":{"scopedServiceAccountPool":{"enabled":true}},')
        self._assert_rc(self._run(armed, armed_record), 0)
        # A record and keys that arm it beside a CR disarmed by hand refuse on the switch
        # alone, and the line is blank: the lines never reproduce the false the apply
        # would render, nor the true that was refused.
        proc = self._run(_LIVE_SCOPE_CR, armed_record, keys={**scope_keys, "SCOPED_SA_POOL_ENABLED": "true"})
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPED_SA_POOL_ENABLED=""', proc.stdout)
        # And the switch is among the lines of every refusal, blank when the live
        # pool is off, beside the cap.
        proc = self._run(_LIVE_SCOPE_CR, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPED_SA_POOL_ENABLED=""', proc.stdout)

    def test_a_scope_the_installer_wrote_may_be_changed_or_emptied(self):
        # L == R: the record shows the installer rendered it; the keys are the
        # new declaration, and dropping the last project needs no override.
        record = ('{"platformAgent":{"scope":{"projects":["p2-project","p3-project"],"exclude":{"projects":[],'
                  '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        for keys in ({}, {"SCOPE_PROJECTS": "p2-project"}, {"SCOPE_PROJECTS": "p2-project p3-project p4-project"}):
            with self.subTest(keys=keys):
                self._assert_rc(self._run(_LIVE_SCOPE_CR, record, keys=keys), 0)
        held = _LIVE_SCOPE_CR.replace('"spec":{"scope":{', '"spec":{"hold":{"clusters":[{"projectId":"p2-project",'
                                      '"location":"us-central1","clusterName":"c2"}]},"scope":{')
        self.assertNotEqual(held, _LIVE_SCOPE_CR)
        self._assert_rc(self._run(held, record), 0)

    def test_a_failed_upgrades_values_do_not_make_the_served_scope_a_hand_edit(self):
        # Revision 4 failed with projects [p2]; the CR still holds revision 3's
        # [p2, p3]. The retry with the same keys must pass, not tell the operator
        # to record a scope the installer itself wrote.
        latest = '{"platformAgent":{"scope":{"projects":["p2-project"],"exclude":{"projects":[],"clusters":[]}}}}'
        served = ('{"platformAgent":{"scope":{"projects":["p3-project","p2-project"],"exclude":{"projects":[],'
                  '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        proc = self._run(_LIVE_SCOPE_CR, latest, keys={"SCOPE_PROJECTS": "p2-project"}, served=served)
        self._assert_rc(proc, 0)
        # And without a served revision that matches, the same shape is refused.
        proc = self._run(_LIVE_SCOPE_CR, latest, keys={"SCOPE_PROJECTS": "p2-project"}, served=latest)
        self._assert_rc(proc, 1)

    def test_a_previous_revisions_scope_is_not_a_record_once_the_latest_served(self):
        # Revision 3 (superseded) rendered [p2, p3]; revision 4 (deployed)
        # rendered [p2] and the CR held it, until a hand edit put p3 back. The
        # latest revision served, so it is the one record: the hand edit is
        # refused, not read as the installer's own earlier declaration.
        latest = '{"platformAgent":{"scope":{"projects":["p2-project"],"exclude":{"projects":[],"clusters":[]}}}}'
        previous = ('{"platformAgent":{"scope":{"projects":["p3-project","p2-project"],"exclude":{"projects":[],'
                    '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        proc = self._run(_LIVE_SCOPE_CR, latest, keys={"SCOPE_PROJECTS": "p2-project"},
                         served=previous, latest_failed=False)
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_PROJECTS="p2-project p3-project"', proc.stdout)

    def test_a_hand_declared_container_is_protected_like_a_project(self):
        # The chart renders folders and organizations now, so an apply over a
        # CR that carries one the record and the keys do not is the same
        # silent replace as for a project: refused, with the two lines that
        # reproduce it, and passed once the keys carry it.
        only_containers = ('{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"folders":["123456789012"],'
                           '"organizations":["987654321098"]}}}]}')
        proc = self._run(only_containers, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_FOLDERS="123456789012"', proc.stdout)
        self.assertIn('INFO:   SCOPE_ORGANIZATIONS="987654321098"', proc.stdout)
        proc = self._run(only_containers, "norelease",
                         keys={"SCOPE_FOLDERS": "123456789012", "SCOPE_ORGANIZATIONS": "987654321098"})
        self._assert_rc(proc, 0)
        # A record that carries the folder makes the keys the new declaration,
        # dropping it included.
        record = ('{"platformAgent":{"scope":{"projects":[],"folders":["123456789012"],"organizations":["987654321098"],'
                  '"exclude":{"projects":[],"clusters":[]}}}}')
        self._assert_rc(self._run(only_containers, record), 0)
        # And a record from before the chart rendered the lists (no folders
        # key) does not account for a folder the CR carries.
        older = '{"platformAgent":{"scope":{"projects":[],"exclude":{"projects":[],"clusters":[]}}}}'
        self._assert_rc(self._run(only_containers, older), 1)

    def test_a_hand_declared_selector_is_protected_like_a_project(self):
        # The chart renders sharedVpcHosts and metricsScopes now, so an apply
        # over a CR that carries one the record and the keys do not is the
        # same silent replace as for a project: refused, with the two lines
        # that reproduce it, passed once the keys carry it, and never a note
        # about a key the installer lacks.
        only_selectors = ('{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"sharedVpcHosts":["shared-net-host"],'
                          '"metricsScopes":["observability-hub"]}}}]}')
        proc = self._run(only_selectors, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_SHARED_VPC_HOSTS="shared-net-host"', proc.stdout)
        self.assertIn('INFO:   SCOPE_METRICS_SCOPES="observability-hub"', proc.stdout)
        self.assertNotIn("has no key for", proc.stdout)
        proc = self._run(only_selectors, "norelease",
                         keys={"SCOPE_SHARED_VPC_HOSTS": "shared-net-host", "SCOPE_METRICS_SCOPES": "observability-hub"})
        self._assert_rc(proc, 0)
        self.assertNotIn("has no key for", proc.stdout)
        # A record that carries the selectors makes the keys the new
        # declaration, dropping them included; a record from before the chart
        # rendered them (the container keys only) does not account for them.
        record = ('{"platformAgent":{"scope":{"projects":[],"folders":[],"organizations":[],"sharedVpcHosts":["shared-net-host"],'
                  '"metricsScopes":["observability-hub"],"exclude":{"projects":[],"clusters":[]}}}}')
        self._assert_rc(self._run(only_selectors, record), 0)
        between = ('{"platformAgent":{"scope":{"projects":[],"folders":[],"organizations":[],'
                   '"exclude":{"projects":[],"clusters":[]}}}}')
        self._assert_rc(self._run(only_selectors, between), 1)
        mixed = ('{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"projects":["p2-project"],'
                 '"sharedVpcHosts":["shared-net-host"]}}}]}')
        proc = self._run(mixed, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_PROJECTS="p2-project"', proc.stdout)
        self.assertIn('INFO:   SCOPE_SHARED_VPC_HOSTS="shared-net-host"', proc.stdout)

    def test_a_hand_edit_after_the_installer_wrote_it_is_refused(self):
        # L != R (p3-project and the exclusion were added by hand) and L != K.
        record = '{"platformAgent":{"scope":{"projects":["p2-project"],"exclude":{"projects":[],"clusters":[]}}}}'
        proc = self._run(_LIVE_SCOPE_CR, record, keys={"SCOPE_PROJECTS": "p2-project"})
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_PROJECTS="p2-project p3-project"', proc.stdout)

    def test_a_hand_set_exclusion_alone_is_protected(self):
        cr = ('{"items":[{"metadata":{"name":"platform-agent"},"spec":{"scope":{"exclude":{"projects":["*-sandbox"]}}}}]}')
        proc = self._run(cr, "norelease")
        self._assert_rc(proc, 1)
        self.assertIn('INFO:   SCOPE_EXCLUDE_PROJECTS="*-sandbox"', proc.stdout)

    def test_warn_mode_speaks_and_passes(self):
        proc = self._run(_LIVE_SCOPE_CR, "norelease", mode="warn")
        self._assert_rc(proc, 0)
        self.assertIn("WARN: The PlatformAgent 'platform-agent'", proc.stdout)
        self.assertIn("the plan below shows the change", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_a_missing_context_refuses_and_names_the_fetch(self):
        # The apply needs no kubeconfig (the helm provider authenticates with a
        # token against the endpoint), so a check that could not read must
        # stop the run rather than let the apply proceed over a scope nobody read.
        proc = self._run(_LIVE_SCOPE_CR, "norelease", context_present=False)
        self._assert_rc(proc, 1)
        self.assertIn("ERROR: Refusing to apply: the kubeconfig has no context 'gke_test-project_us-central1_test-cluster'", proc.stdout)
        self.assertIn("gcloud container clusters get-credentials test-cluster --location us-central1 --project test-project", proc.stdout)

    def test_a_missing_context_only_warns_under_a_plan(self):
        proc = self._run(_LIVE_SCOPE_CR, "norelease", mode="warn", context_present=False)
        self._assert_rc(proc, 0)
        self.assertIn("WARN: The scope check did not run: the kubeconfig has no context", proc.stdout)

    def test_interpreter_noise_on_stderr_does_not_become_a_refusal(self):
        record = ('{"platformAgent":{"scope":{"projects":["p2-project","p3-project"],"exclude":{"projects":[],'
                  '"clusters":[{"projectId":"p2-project","location":"us-central1","clusterName":"c1"}]}}}}')
        proc = self._run(_LIVE_SCOPE_CR, record, python_noise=True)
        self._assert_rc(proc, 0)
        self.assertNotIn("declares a scope", proc.stdout)
        # And a genuine failure still carries the interpreter's message.
        two = '{"items":[{"metadata":{"name":"a"},"spec":{"scope":{"projects":["p2-project"]}}},{"metadata":{"name":"b"},"spec":{}}]}'
        proc = self._run(two, "norelease", python_noise=True)
        self._assert_rc(proc, 1)
        self.assertIn("more than one PlatformAgent is served", proc.stdout)

    def test_a_read_that_cannot_decide_fails_closed_unless_warning(self):
        for label, cr, record in (
            ("the CR", "err", "norelease"),
            # The discovery line carries the 404 text of a type not served.
            ("the CR, refused beside a discovery 404", "denied", "norelease"),
            ("the record", _LIVE_SCOPE_CR, "err"),
            ("two PlatformAgents",
             '{"items":[{"metadata":{"name":"a"},"spec":{"scope":{"projects":["p2-project"]}}},{"metadata":{"name":"b"},"spec":{}}]}',
             "norelease"),
        ):
            with self.subTest(case=label):
                proc = self._run(cr, record)
                self._assert_rc(proc, 1)
                self.assertIn("ERROR: Refusing to apply:", proc.stdout)
                proc = self._run(cr, record, mode="warn")
                self._assert_rc(proc, 0)
                self.assertIn("WARN: The scope check did not run:", proc.stdout)


def _kubectl_verb(call):
    for verb in ("get", "patch", "apply"):
        if f" {verb} " in f" {call} ":
            return verb
    return call


class CrdApplyPinsAnUnsetModeTest(unittest.TestCase):
    """apply_crd_upgrades stores spec.mode "today" on each PlatformAgent that has
    none, then applies the chart's CRDs. The CRD from 0.32.0 on defaults an absent
    spec.mode to "next", and an operator before 0.32.0, which reads an absent field
    as "today", would deploy the A2A stack at its own tag for it before the run
    replaces it, and keep it when a later step fails (#8638). A stored mode is left
    alone, a cluster that serves no PlatformAgent type is a first install, and a
    read or a patch that fails applies no CRD. Only kubectl's own failure line
    says the type is not served, and the pin reads once per run.
    """

    _CONTEXT = "gke_test-project_us-central1_test-cluster"
    _NOT_SERVED = "not-served"
    _STALE_DISCOVERY = "stale-discovery"
    _UNREACHABLE = "unreachable"
    _DENIED = "denied"
    _LIST_ERRORS = {
        _NOT_SERVED: 'error: the server doesn\'t have a resource type "platformagents"\n',
        _STALE_DISCOVERY: _KUBECTL_STALE_DISCOVERY,
        _UNREACHABLE: "Unable to connect to the server: dial tcp: i/o timeout\n",
        _DENIED: _KUBECTL_LIST_DENIED,
    }

    def _run(self, listing, patch_rc=0, errexit=False, discovery_404=False, pinned_first=False):
        """listing: what kubectl prints for the list's jsonpath, one
        "<namespace> <name> <mode>" line per PlatformAgent, or a key of
        _LIST_ERRORS, printed after client-go's discovery 404 line with
        discovery_404. pinned_first runs the pin before apply_crd_upgrades, as
        upgrade.sh does. Returns the process and kubectl's calls in order."""
        with tempfile.TemporaryDirectory() as tmp:
            calls = pathlib.Path(tmp) / "kubectl-calls"
            list_case = f"printf '%s' {shlex.quote(listing)}; exit 0"
            if listing in self._LIST_ERRORS:
                list_stderr = pathlib.Path(tmp) / "list-stderr"
                list_stderr.write_text((_KUBECTL_DISCOVERY_404 if discovery_404 else "") + self._LIST_ERRORS[listing])
                list_case = f"cat {shlex.quote(str(list_stderr))} >&2; exit 1"
            kubectl_body = (
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
                'case "$*" in\n'
                f'  *" get platformagents.kubeagents.x-k8s.io "*) {list_case} ;;\n'
                f'  *" patch platformagents.kubeagents.x-k8s.io "*) exit {patch_rc} ;;\n'
                '  *" apply --server-side "*) exit 0 ;;\n'
                "esac\nexit 1\n"
            )
            body = (
                ("set -e\n" if errexit else "")
                + 'print_error() { echo "ERROR: $*"; }; print_info() { echo "INFO: $*"; }\n'
                'print_warning() { echo "WARN: $*"; }; print_success() { :; }\n'
                + _bash_stub_function("kubectl", kubectl_body)
                + ("pin_unset_platform_agent_mode\n" if pinned_first else "")
                + f'apply_crd_upgrades "{_REPO_ROOT}"\n'
                'echo "rc=$?"\n'
            )
            env = {"PROJECT_ID": "test-project", "REGION": "us-central1", "CLUSTER_NAME": "test-cluster"}
            proc = _INSTALLER_WORKER.run(body, env=get_isolated_test_env(overrides=env))
            return proc, (calls.read_text().splitlines() if calls.exists() else [])

    def _patch_call(self, namespace, name):
        return (f"--context {self._CONTEXT} patch platformagents.kubeagents.x-k8s.io {name} -n {namespace} "
                '--type=merge -p {"spec":{"mode":"today"}}')

    def test_an_unset_mode_is_stored_before_the_crds_are_applied(self):
        proc, calls = self._run("kubeagents-system platform-agent \n")
        self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "patch", "apply"], calls)
        self.assertIn(f"--context {self._CONTEXT} ", calls[0])
        self.assertIn(" --all-namespaces ", calls[0])
        # The listing the loop reads: namespace, name, then spec.mode, which
        # kubectl prints as nothing when the field is absent.
        self.assertIn(' -o jsonpath={range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{" "}'
                      '{.spec.mode}{"\\n"}{end}', calls[0])
        self.assertEqual(calls[1], self._patch_call("kubeagents-system", "platform-agent"))
        self.assertTrue(calls[2].startswith(f"--context {self._CONTEXT} apply --server-side --force-conflicts "), calls[2])
        self.assertIn("INFO: Set spec.mode to today on PlatformAgent kubeagents-system/platform-agent", proc.stdout)

    def test_a_stored_mode_is_left_alone(self):
        for mode in ("today", "next"):
            with self.subTest(mode=mode):
                proc, calls = self._run(f"kubeagents-system platform-agent {mode}\n")
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
                self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "apply"], calls)

    def test_no_type_served_or_no_agent_applies_the_crds_alone(self):
        for label, listing, discovery_404 in (
            ("no PlatformAgent type served", self._NOT_SERVED, False),
            ("no PlatformAgent type served, beside a discovery 404", self._NOT_SERVED, True),
            ("a type the discovery cache still lists", self._STALE_DISCOVERY, False),
            ("no PlatformAgent", "", False),
        ):
            with self.subTest(case=label):
                proc, calls = self._run(listing, discovery_404=discovery_404)
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
                self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "apply"], calls)
                self.assertNotIn("ERROR", proc.stdout)

    def test_a_failed_read_beside_a_discovery_404_applies_no_crd(self):
        # The discovery line carries the 404 text of a type that is not served,
        # so only kubectl's own failure line may decide.
        for label, listing in (("denied", self._DENIED), ("unreachable", self._UNREACHABLE)):
            with self.subTest(failed=label):
                proc, calls = self._run(listing, discovery_404=True)
                self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
                self.assertEqual([_kubectl_verb(c) for c in calls], ["get"], calls)
                self.assertIn("ERROR: Could not read spec.mode from the cluster's PlatformAgents", proc.stdout)

    def test_a_pin_that_has_run_does_not_read_again(self):
        # upgrade.sh runs the pin before its apply gate, so the call in
        # apply_crd_upgrades makes no second read that could refuse after it.
        proc, calls = self._run("kubeagents-system platform-agent \n", pinned_first=True)
        self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "patch", "apply"], calls)

    def test_the_pin_goes_with_the_crd_default_it_answers(self):
        # The pin exists for the chart CRD's default on spec.mode. Without the
        # default there is nothing to pin, and once the field goes the API server
        # prunes it on read: every PlatformAgent would read empty, and every
        # upgrade would patch each one with a notice that is not true.
        crd = yaml.safe_load((_REPO_ROOT / "charts" / "kube-agents" / "crds" /
                              "kubeagents.x-k8s.io_platformagents.yaml").read_text())
        storage = next(version for version in crd["spec"]["versions"] if version.get("storage"))
        mode = storage["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"].get("mode", {})
        self.assertEqual(mode.get("default"), "next",
                         "the chart's PlatformAgent CRD no longer defaults spec.mode to next: remove "
                         "pin_unset_platform_agent_mode and its calls (installer_common.sh, upgrade.sh), the "
                         "by-hand step that the upgrade page, INSTALL.md, the chart and composition READMEs "
                         "and install.sh's --generate-only handoff give, and this test")

    def test_each_unset_agent_is_patched_in_its_own_namespace(self):
        proc, calls = self._run("team-a agent-a \nteam-b agent-b next\nteam-c agent-c \n")
        self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "patch", "patch", "apply"], calls)
        self.assertEqual(calls[1:3], [self._patch_call("team-a", "agent-a"), self._patch_call("team-c", "agent-c")])

    def test_a_failed_patch_applies_no_crd(self):
        proc, calls = self._run("kubeagents-system platform-agent \n", patch_rc=1)
        self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual([_kubectl_verb(c) for c in calls], ["get", "patch"], calls)
        self.assertIn("ERROR: Could not set spec.mode to today on PlatformAgent kubeagents-system/platform-agent, "
                      "so no CRD was applied", proc.stdout)
        self.assertIn(f"INFO: Set it, then re-run the same command: kubectl --context {self._CONTEXT} patch "
                      "platformagents.kubeagents.x-k8s.io platform-agent -n kubeagents-system --type=merge "
                      """-p '{"spec":{"mode":"today"}}'""", proc.stdout)

    def test_a_failed_read_applies_no_crd(self):
        proc, calls = self._run(self._UNREACHABLE)
        self.assertIn("rc=1", proc.stdout, proc.stdout + proc.stderr)
        self.assertEqual([_kubectl_verb(c) for c in calls], ["get"], calls)
        self.assertIn("ERROR: Could not read spec.mode from the cluster's PlatformAgents, so no CRD was applied: "
                      "Unable to connect to the server: dial tcp: i/o timeout", proc.stdout)

    def test_a_refusal_stops_a_caller_under_errexit(self):
        # The front doors call apply_crd_upgrades bare under `set -e`, so its
        # return stops them before the step after it.
        for label, listing, patch_rc in (("patch", "kubeagents-system platform-agent \n", 1),
                                         ("read", self._UNREACHABLE, 0)):
            with self.subTest(failed=label):
                proc, calls = self._run(listing, patch_rc=patch_rc, errexit=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("rc=", proc.stdout)
                self.assertNotIn("apply", [_kubectl_verb(c) for c in calls])


# Every variable the preflight's token minting, or the gcloud that does it,
# reads from the environment; blanked in the test environment and set per case.
_GOOGLE_CREDENTIAL_VARIABLES = (
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_OAUTH_ACCESS_TOKEN", "GOOGLE_CREDENTIALS",
    "GOOGLE_CLOUD_KEYFILE_JSON", "GCLOUD_KEYFILE_JSON", "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT",
    "CLOUDSDK_AUTH_ACCESS_TOKEN", "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE", "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "STUB_PROPERTY_IMPERSONATE", "STUB_PROPERTY_TOKEN_FILE",
)


class ScopeSelectorApisTest(unittest.TestCase):
    """enable_scope_selector_apis: silent with no selector declared; with one,
    lists the management project's enabled APIs and enables whichever of the
    APIs the plan-time resolution of that selector reads is off (Resource
    Manager and Monitoring for a Metrics Scope, Compute for a Shared VPC host,
    the composition's own split), since the reads run in the plan and the
    composition enables the APIs only in the apply that follows. The scoped
    service account pool armed beside a folder or organisation counts as a
    third kind: the plan lists the container's members through the Asset API,
    so that API is enabled first too, with the pool's listing as the reason.
    Nothing is called when they are on; a listing that fails enables every
    API the declared selectors and the pool read; an enable that fails is a
    warning, not an abort."""

    ALL = "cloudresourcemanager.googleapis.com monitoring.googleapis.com compute.googleapis.com"

    def _run(self, keys, enabled=ALL, list_fails=False, enable_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            log = pathlib.Path(tmp) / "gcloud.log"
            log.write_text("")
            listing = "exit 1" if list_fails else "printf '%s\\n' " + " ".join(enabled.split()) + "; exit 0"
            gcloud_body = (
                'case "$*" in\n'
                f'  *"services list --enabled"*) {listing} ;;\n'
                f'  *"services enable"*) echo "$*" >>"$GCLOUD_LOG"; exit {1 if enable_fails else 0} ;;\n'
                "esac\nexit 1\n"
            )
            # Every key the helper reads is blanked here, the pool's switch and
            # the container keys beside the selectors', so a developer's shell
            # (`set -a; source install.env`) cannot arm the pool in a case that
            # did not; each case sets its own.
            env = {"PROJECT_ID": "test-project", "SCOPE_SHARED_VPC_HOSTS": "", "SCOPE_METRICS_SCOPES": "",
                   "SCOPE_FOLDERS": "", "SCOPE_ORGANIZATIONS": "", "SCOPED_SA_POOL_ENABLED": "",
                   "GCLOUD_LOG": str(log)}
            env.update(keys)
            body = (
                "set -u\n"
                'print_info() { echo "INFO: $*"; }; print_error() { echo "ERROR: $*"; }\n'
                'print_warning() { echo "WARN: $*"; }; print_success() { :; }\n'
                + _bash_stub_function("gcloud", gcloud_body)
                + 'trap \'echo TRAP-FIRED\' ERR; set -eEo pipefail; enable_scope_selector_apis; echo "rc=$?"\n'
            )
            proc = _INSTALLER_WORKER.run(body, env=get_isolated_test_env(overrides=env))
            return proc, log.read_text()

    def test_no_selector_calls_nothing(self):
        proc, calls = self._run({"SCOPE_PROJECTS": "p2-project", "SCOPE_FOLDERS": "123456789012"}, list_fails=True)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(calls, "")
        self.assertNotIn("INFO", proc.stdout)

    def test_every_api_already_on_calls_nothing(self):
        # A re-run or a Day-2 apply of an existing install: the previous apply
        # enabled all three, so no enable and no line.
        proc, calls = self._run({"SCOPE_METRICS_SCOPES": "observability-hub"})
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(calls, "")
        self.assertNotIn("INFO", proc.stdout)

    def test_only_the_apis_that_are_off_and_that_the_declared_selector_reads_are_enabled(self):
        # Monitoring on, Resource Manager and Compute off: a Metrics Scope wants Resource
        # Manager alone (Compute is not among its reads, as the composition's API list
        # says), a Shared VPC host Compute alone, and both declared want both.
        cases = (({"SCOPE_METRICS_SCOPES": "observability-hub"}, "cloudresourcemanager.googleapis.com"),
                 ({"SCOPE_SHARED_VPC_HOSTS": "shared-net-host, other-host"}, "compute.googleapis.com"),
                 ({"SCOPE_METRICS_SCOPES": "observability-hub", "SCOPE_SHARED_VPC_HOSTS": "shared-net-host"},
                  "cloudresourcemanager.googleapis.com compute.googleapis.com"))
        for keys, expected in cases:
            with self.subTest(keys=keys):
                proc, calls = self._run(keys, enabled="monitoring.googleapis.com container.googleapis.com")
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(calls, f"services enable {expected} --project=test-project\n")
                self.assertIn(f"INFO: Enabling {expected.replace(' ', ', ')} in project 'test-project'", proc.stdout)

    def test_a_listing_that_fails_enables_every_api_the_declared_selectors_read(self):
        cases = (({"SCOPE_METRICS_SCOPES": "observability-hub"}, "cloudresourcemanager.googleapis.com monitoring.googleapis.com"),
                 ({"SCOPE_SHARED_VPC_HOSTS": "shared-net-host"}, "compute.googleapis.com"),
                 ({"SCOPE_METRICS_SCOPES": "observability-hub", "SCOPE_SHARED_VPC_HOSTS": "shared-net-host"}, self.ALL))
        for keys, expected in cases:
            with self.subTest(keys=keys):
                proc, calls = self._run(keys, list_fails=True)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(calls, f"services enable {expected} --project=test-project\n")
                self.assertIn("could not be listed", proc.stdout)

    def test_an_enable_that_fails_warns_and_goes_on(self):
        # Under the front doors' set -eE and ERR trap: the plan reports a
        # disabled API with the same command as its remedy, and gcloud's active
        # account need not be the one Terraform applies with.
        proc, calls = self._run({"SCOPE_METRICS_SCOPES": "observability-hub"}, enabled="monitoring.googleapis.com", enable_fails=True)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("TRAP-FIRED", proc.stdout)
        self.assertIn("WARN: Could not enable cloudresourcemanager.googleapis.com in project 'test-project'", proc.stdout)
        self.assertIn("gcloud services enable cloudresourcemanager.googleapis.com --project=test-project", proc.stdout)

    # The scoped service account pool lists a declared folder's or
    # organisation's members at plan time through the Asset API, which the
    # composition enables only in the apply that follows, so the pool armed
    # beside a container is the third reason the plan needs an API on first.
    POOL_REASON = "lists the declared folder's or organisation's members for the scoped service account pool"

    def test_the_pool_armed_beside_a_container_enables_the_asset_api_and_names_the_pool(self):
        for keys in ({"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_FOLDERS": "123456789012"},
                     {"SCOPED_SA_POOL_ENABLED": "yes", "SCOPE_ORGANIZATIONS": "987654321098"},
                     {"SCOPED_SA_POOL_ENABLED": "True", "SCOPE_FOLDERS": " 123456789012, 123456789013 "}):
            with self.subTest(keys=keys):
                proc, calls = self._run(keys)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(calls, "services enable cloudasset.googleapis.com --project=test-project\n")
                self.assertIn("INFO: Enabling cloudasset.googleapis.com in project 'test-project'", proc.stdout)
                self.assertIn(self.POOL_REASON, proc.stdout)
                self.assertNotIn("Shared VPC host", proc.stdout)

    def test_the_pool_armed_beside_a_container_and_a_selector_enables_both_and_names_both(self):
        proc, calls = self._run({"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_FOLDERS": "123456789012",
                                 "SCOPE_SHARED_VPC_HOSTS": "shared-net-host"}, enabled="monitoring.googleapis.com")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(calls, "services enable compute.googleapis.com cloudasset.googleapis.com --project=test-project\n")
        self.assertIn("INFO: Enabling compute.googleapis.com, cloudasset.googleapis.com in project 'test-project'", proc.stdout)
        self.assertIn("Shared VPC host or Metrics Scope", proc.stdout)
        self.assertIn(self.POOL_REASON, proc.stdout)

    def test_the_pool_armed_beside_a_container_with_the_asset_api_on_calls_nothing(self):
        proc, calls = self._run({"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_FOLDERS": "123456789012"},
                                enabled="cloudasset.googleapis.com")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(calls, "")
        self.assertNotIn("INFO", proc.stdout)

    def test_a_listing_that_fails_with_the_pool_armed_beside_a_container_enables_the_asset_api(self):
        proc, calls = self._run({"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_FOLDERS": "123456789012"}, list_fails=True)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(calls, "services enable cloudasset.googleapis.com --project=test-project\n")
        self.assertIn("could not be listed", proc.stdout)
        self.assertIn(self.POOL_REASON, proc.stdout)

    def test_the_pool_armed_without_a_container_calls_nothing(self):
        # Explicit projects and selector members need no Asset read: the
        # resolver lists a selector through its own API, and a project is
        # named already.
        for keys in ({"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_PROJECTS": "p2-project"},
                     {"SCOPED_SA_POOL_ENABLED": "true"},
                     {"SCOPED_SA_POOL_ENABLED": "true", "SCOPE_FOLDERS": " , "}):
            with self.subTest(keys=keys):
                proc, calls = self._run(keys, list_fails=True)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(calls, "")
                self.assertNotIn("INFO", proc.stdout)

    def test_a_container_with_the_pool_off_calls_nothing(self):
        # The composition enables the Asset API for the reconcile's container
        # search in the apply; the plan reads nothing under a container unless
        # the pool is armed, so there is nothing to enable first.
        for keys in ({"SCOPED_SA_POOL_ENABLED": "false", "SCOPE_FOLDERS": "123456789012"},
                     {"SCOPED_SA_POOL_ENABLED": "", "SCOPE_ORGANIZATIONS": "987654321098"},
                     {"SCOPE_FOLDERS": "123456789012", "SCOPE_ORGANIZATIONS": "987654321098"}):
            with self.subTest(keys=keys):
                proc, calls = self._run(keys, list_fails=True)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(calls, "")
                self.assertNotIn("INFO", proc.stdout)


class ScopeContainerPreflightTest(unittest.TestCase):
    """check_scope_container_access: silent with no container; with one, the
    Asset API must be enabled in the host project or no effective policy may
    deny it, and the applying identity must hold setIamPolicy on every
    container, asked through testIamPermissions, and, while the scoped
    service account pool is armed, cloudasset.assets.searchAllResources there
    too, since the plan lists the container's members for the pool. Every
    failure is named before the refusal; a probe that cannot decide warns and
    lets the apply speak; "warn" turns the refusal into a warning."""

    def _run(self, keys=None, mode="", api_enabled=True, policy=None, policy_error=False,
             probe=None, token=True, curl_present=True, strict=False, env_extra=None, policy_garbage=False,
             search_probe=None):
        """probe: a dict from resource ("folders/1") to what curl answers:
        "granted", "denied", "forbidden", "service-disabled", "missing",
        "garbage", "down". search_probe: the same, answered only to a request
        for the pool's cloudasset.assets.searchAllResources on that resource
        ("granted" or "denied"); a resource absent from it answers from
        probe, whose granted body holds setIamPolicy alone. The stubs record
        what they saw in a log the test folds into proc.stderr: the bearer
        curl read from its stdin (-H @-), every permission it was asked
        (PROBED:<permission>), the impersonation flag gcloud saw, the first
        bytes of a key file it was pointed at, and any CLOUDSDK_AUTH_*
        override that reached it."""
        probe = probe or {}
        search_probe = search_probe or {}
        with tempfile.TemporaryDirectory() as tmp:
            policy_json = "<not json>" if policy_garbage else json.dumps(policy or {"spec": {"rules": []}})
            services = "cloudasset.googleapis.com" if api_enabled else ""
            gcloud_body = (
                'case "$*" in\n'
                f'  *"services list"*) printf "%s\\n" "{services}"; exit 0 ;;\n'
                + ('  *"org-policies describe"*) echo "ERROR: PERMISSION_DENIED" >&2; exit 1 ;;\n' if policy_error else
                   f"  *\"org-policies describe\"*) printf '%s\\n' '{policy_json}'; exit 0 ;;\n")
                # Terraform's credentials, not gcloud's active account: the stub
                # answers the ADC form and refuses the plain one.
                + ('  *"application-default print-access-token"*) [ -z "${CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT:-}${CLOUDSDK_AUTH_ACCESS_TOKEN:-}${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-}${CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE:-}" ] || echo "CLOUDSDK-LEAKED" >>"$SCOPE_PROBE_LOG"; [ -z "${GOOGLE_APPLICATION_CREDENTIALS:-}" ] || echo "KEYFILE-BYTES:$(head -c 12 "$GOOGLE_APPLICATION_CREDENTIALS" | tr -d "\\n")" >>"$SCOPE_PROBE_LOG"; echo "tok${GOOGLE_APPLICATION_CREDENTIALS:+-from-keyfile}"; case "$*" in *--impersonate-service-account=*) echo "IMPERSONATED:${*##*--impersonate-service-account=}" >>"$SCOPE_PROBE_LOG" ;; esac; exit 0 ;;\n' if token else
                   '  *"application-default print-access-token"*) exit 1 ;;\n')
                # The raw-token form: only right with a source token in
                # CLOUDSDK_AUTH_ACCESS_TOKEN and the impersonation flag.
                + '  *"auth print-access-token"*"--impersonate-service-account="*) echo "imp-from-${CLOUDSDK_AUTH_ACCESS_TOKEN:-none}"; echo "IMPERSONATED:${*##*--impersonate-service-account=}" >>"$SCOPE_PROBE_LOG"; exit 0 ;;\n'
                + '  *"auth print-access-token"*) echo "wrong-identity"; exit 0 ;;\n'
                + '  *"config get-value account"*) echo "tester@example.com"; exit 0 ;;\n'
                # gcloud configuration properties: `config get-value` reports the
                # effective value, so a CLOUDSDK_AUTH_* variable wins over the
                # configuration file, as in the real binary; the file's value is
                # set per case through STUB_PROPERTY_*.
                + '  *"config get-value auth/impersonate_service_account"*) echo "${CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT:-${STUB_PROPERTY_IMPERSONATE:-}}"; exit 0 ;;\n'
                + '  *"config get-value auth/access_token_file"*) echo "${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-${STUB_PROPERTY_TOKEN_FILE:-}}"; exit 0 ;;\n'
                "esac\nexit 1\n"
            )
            curl_fn = ""
            if curl_present:
                cases = []
                # The request body (-d) precedes the URL on curl's argv, so a
                # search case matches the permission then the resource, and
                # sits before the resource-only cases.
                for resource, answer in search_probe.items():
                    body = {"granted": '{"permissions":["cloudasset.assets.searchAllResources"]}', "denied": "{}"}[answer]
                    cases.append(f"  *\"cloudasset.assets.searchAllResources\"*\"/{resource}:testIamPermissions\"*) printf '%s\\n%s' '{body}' 200; exit 0 ;;")
                for resource, answer in probe.items():
                    body, status = {
                        "granted": ('{"permissions":["%s"]}' % ("resourcemanager.folders.setIamPolicy" if resource.startswith("folders") else "resourcemanager.organizations.setIamPolicy"), 200),
                        "denied": ("{}", 200),
                        "forbidden": ('{"error":{"code":403,"status":"PERMISSION_DENIED"}}', 403),
                        "service-disabled": ('{"error":{"code":403,"status":"PERMISSION_DENIED","details":[{"reason":"SERVICE_DISABLED"}]}}', 403),
                        "scope-insufficient": ('{"error":{"code":403,"message":"Request had insufficient authentication scopes.","status":"PERMISSION_DENIED","details":[{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}', 403),
                        "missing": ('{"error":{"code":404}}', 404),
                        "garbage": ("<html>", 200),
                        "down": ("", None),
                    }[answer]
                    if status is None:
                        cases.append(f'  *"/{resource}:testIamPermissions"*) exit 7 ;;')
                    else:
                        cases.append(f"  *\"/{resource}:testIamPermissions\"*) printf '%s\\n%s' '{body}' '{status}'; exit 0 ;;")
                # Records the bearer read from the header file, and refuses a
                # token on argv, before answering.
                curl_body = (
                    'case "$*" in *"Bearer "*) echo "TOKEN-ON-ARGV" >>"$SCOPE_PROBE_LOG"; exit 99 ;; esac\n'
                    '__open=\'["\'; __close=\'"]\'\n'
                    'for a in "$@"; do case "$a" in\n'
                    '  @-) __b=""; while IFS= read -r __l || [ -n "$__l" ]; do case "$__l" in "Authorization: Bearer "*) __b="${__b:+${__b}$\'\n\'}${__l#Authorization: Bearer }" ;; esac; done; echo "BEARER:$__b" >>"$SCOPE_PROBE_LOG" ;;\n'
                    '  @*) echo "BEARER-FROM-FILE" >>"$SCOPE_PROBE_LOG" ;;\n'
                    '  \'{"permissions"\'*) __p="${a#*"$__open"}"; __q="${__p%"$__close"*}"; [ "$__p" != "$a" ] && [ "$__q" != "$__p" ] && __p="$__q" || __p="$a"; echo "PROBED:${__p}" >>"$SCOPE_PROBE_LOG" ;;\n'
                    'esac; done\n'
                    "case \"$*\" in\n" + "\n".join(cases) + "\nesac\nexit 22\n"
                )
                curl_fn = _bash_stub_function("curl", curl_body)
            # env is an external binary whose argv any local user can read: the
            # stub records what it was handed, applies -u/VAR=VAL inside its
            # subshell, and dispatches directly to the gcloud stub function.
            env_fn = _env_stub_function(log_argv=True)
            # The library discards the stubs' stderr, so what they saw is
            # recorded in a file the test reads back into proc.stderr.
            probe_log = pathlib.Path(tmp) / "probe.log"
            probe_log.write_text("")
            # Hermetic: the library and the gcloud stub read the provider's and
            # gcloud's credential variables straight from the environment, so a
            # developer's shell must not reach them; each case sets its own.
            env = {"PROJECT_ID": "test-project", "SCOPE_FOLDERS": "", "SCOPE_ORGANIZATIONS": "",
                   "SCOPED_SA_POOL_ENABLED": "", "SCOPE_PROBE_LOG": str(probe_log)}
            env.update({name: "" for name in _GOOGLE_CREDENTIAL_VARIABLES})
            env.update(keys or {})
            env.update(env_extra or {})
            # strict: the front doors' shell options and ERR trap, under which
            # upgrade.sh --plan calls the check bare (no `|| exit 1`), so a probe
            # answering "denied" must not read as an error.
            call = (f'trap \'echo TRAP-FIRED\' ERR; set -eEo pipefail; check_scope_container_access {mode}; echo "rc=$?"\n'
                    if strict else f'check_scope_container_access {mode}; echo "rc=$?"\n')
            body = (
                "set -u\n"
                'print_error() { echo "ERROR: $*"; }; print_info() { echo "INFO: $*"; }\n'
                'print_warning() { echo "WARN: $*"; }; print_success() { :; }\n'
                + _bash_stub_function("gcloud", gcloud_body)
                + env_fn
                + curl_fn
                + call
            )
            # For a curl-absent run PATH is a minimal toolbox (bash, coreutils,
            # python3) with no curl, so `command -v curl` fails.
            isolated = get_isolated_test_env(overrides=env)
            if not curl_present:
                tools = create_minimal_tools_bin(pathlib.Path(tmp) / "tools")
                (tools / "python3").symlink_to(shutil.which("python3"))
                isolated["PATH"] = str(tools)
            proc = _INSTALLER_WORKER.run(body, env=isolated)
            proc.stderr += probe_log.read_text()
            return proc

    def _assert_rc(self, proc, rc):
        self.assertIn(f"rc={rc}", proc.stdout, proc.stdout + proc.stderr)

    def test_no_container_is_silent_and_touches_nothing(self):
        proc = self._run(keys={"SCOPE_PROJECTS": "p2-project"}, api_enabled=False, policy_error=True, token=False)
        self._assert_rc(proc, 0)
        self.assertEqual("rc=0\n", proc.stdout)

    def test_a_bindable_folder_with_the_api_enabled_passes_silently(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, probe={"folders/123456789012": "granted"})
        self._assert_rc(proc, 0)
        self.assertNotIn("WARN", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_every_unbindable_container_is_named_before_the_refusal(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "111111111111, 222222222222", "SCOPE_ORGANIZATIONS": "333333333333"},
                         probe={"folders/111111111111": "denied", "folders/222222222222": "granted",
                                "organizations/333333333333": "missing"})
        self._assert_rc(proc, 1)
        self.assertIn("ERROR: Refusing to apply: the Application Default Credentials (the identity Terraform applies with) cannot set IAM policy on folders/111111111111 (resourcemanager.folders.setIamPolicy)", proc.stdout)
        self.assertIn("for that identity, or drop it from SCOPE_FOLDERS", proc.stdout)
        self.assertIn("cannot set IAM policy on organizations/333333333333 (resourcemanager.organizations.setIamPolicy)", proc.stdout)
        self.assertNotIn("folders/222222222222 (", proc.stdout)
        self.assertIn("INFO: Nothing was changed.", proc.stdout)
        # An organisation is always warned about, bindable or not.
        self.assertIn("WARN: SCOPE_ORGANIZATIONS binds the agent's read roles on the whole organisation", proc.stdout)

    def test_the_pool_armed_beside_a_folder_the_identity_cannot_search_names_the_viewer_role(self):
        # The plan lists the folder's members for the pool, so setIamPolicy
        # alone is not enough: the search permission is probed too, and a
        # folder lacking it is reported with the role that grants it.
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012", "SCOPED_SA_POOL_ENABLED": "true"},
                         probe={"folders/123456789012": "granted"},
                         search_probe={"folders/123456789012": "denied"})
        self._assert_rc(proc, 1)
        self.assertIn("ERROR: Refusing to apply: the Application Default Credentials (the identity Terraform applies with) cannot list the members of folders/123456789012 (cloudasset.assets.searchAllResources)", proc.stdout)
        self.assertIn("roles/cloudasset.viewer on the folder for that identity", proc.stdout)
        self.assertIn("scoped service account pool", proc.stdout)
        self.assertNotIn("cannot set IAM policy on folders/123456789012", proc.stdout)
        self.assertIn("PROBED:resourcemanager.folders.setIamPolicy\n", proc.stderr)
        self.assertIn("PROBED:cloudasset.assets.searchAllResources\n", proc.stderr)
        # An organisation reads the same way, and the warn mode warns instead.
        proc = self._run(keys={"SCOPE_ORGANIZATIONS": "987654321098", "SCOPED_SA_POOL_ENABLED": "yes"}, mode="warn",
                         probe={"organizations/987654321098": "granted"},
                         search_probe={"organizations/987654321098": "denied"})
        self._assert_rc(proc, 0)
        self.assertIn("WARN: An applying run would be refused: the Application Default Credentials (the identity Terraform applies with) cannot list the members of organizations/987654321098 (cloudasset.assets.searchAllResources)", proc.stdout)
        self.assertIn("roles/cloudasset.viewer on the organisation for that identity", proc.stdout)

    def test_the_pool_armed_beside_a_folder_the_identity_can_bind_and_search_passes_silently(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012", "SCOPED_SA_POOL_ENABLED": "true"},
                         probe={"folders/123456789012": "granted"},
                         search_probe={"folders/123456789012": "granted"})
        self._assert_rc(proc, 0)
        self.assertNotIn("WARN", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)
        self.assertIn("PROBED:cloudasset.assets.searchAllResources\n", proc.stderr)

    def test_the_pool_off_never_probes_the_search_permission(self):
        # With the pool off the plan reads no container, so the only
        # permission asked is setIamPolicy, whatever the search probe would say.
        for armed in ("false", ""):
            with self.subTest(armed=armed):
                proc = self._run(keys={"SCOPE_FOLDERS": "123456789012", "SCOPED_SA_POOL_ENABLED": armed},
                                 probe={"folders/123456789012": "granted"},
                                 search_probe={"folders/123456789012": "denied"})
                self._assert_rc(proc, 0)
                self.assertNotIn("ERROR", proc.stdout)
                probed = [line for line in proc.stderr.splitlines() if line.startswith("PROBED:")]
                self.assertEqual(["PROBED:resourcemanager.folders.setIamPolicy"], probed, proc.stderr)

    def test_the_probe_uses_the_credentials_the_provider_would(self):
        # GOOGLE_OAUTH_ACCESS_TOKEN as is; GOOGLE_IMPERSONATE_SERVICE_ACCOUNT
        # through gcloud's flag; a key file or inline key JSON in
        # GOOGLE_CREDENTIALS through GOOGLE_APPLICATION_CREDENTIALS; and the
        # token reaches curl on its stdin, never argv and never a file.
        base = {"SCOPE_FOLDERS": "123456789012"}
        probe = {"folders/123456789012": "granted"}
        proc = self._run(keys=base, probe=probe)
        self.assertIn("BEARER:tok\n", proc.stderr)
        self.assertNotIn("TOKEN-ON-ARGV", proc.stderr)
        proc = self._run(keys=base, probe=probe, env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "from-env"})
        self.assertIn("BEARER:from-env\n", proc.stderr)
        proc = self._run(keys=base, probe=probe, env_extra={"GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "tf@p.iam.gserviceaccount.com"})
        self.assertRegex(proc.stderr, r"IMPERSONATED:.*tf@p\.iam\.gserviceaccount\.com")
        self.assertIn("BEARER:tok\n", proc.stderr)
        # gcloud's own overrides in the operator's shell reach neither the mint
        # nor the property read that guards it: the provider does not read
        # them, and `config get-value` would otherwise report them as a
        # property the operator never set.
        for var in ("CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", "CLOUDSDK_AUTH_ACCESS_TOKEN", "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
                    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"):
            with self.subTest(var=var):
                proc = self._run(keys=base, probe=probe, env_extra={var: "other@p.iam.gserviceaccount.com"})
                self._assert_rc(proc, 0)
                self.assertIn("BEARER:tok\n", proc.stderr)
                self.assertNotIn("CLOUDSDK-LEAKED", proc.stderr)
                self.assertNotIn("active configuration sets", proc.stdout)
        # A raw token plus impersonation: the token is the source credential
        # and the probe is made as the impersonated account, as the provider
        # does, never as the raw token's identity.
        proc = self._run(keys=base, probe=probe, env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "from-env",
                                                            "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "tf@p.iam.gserviceaccount.com"})
        self.assertIn("BEARER:imp-from-from-env\n", proc.stderr)
        self.assertNotIn("BEARER:from-env\n", proc.stderr)
        # The source token reaches gcloud through the environment, never on
        # env's argv, which any local user can read.
        self.assertIn("ENV-ARGV:", proc.stderr)
        for line in proc.stderr.splitlines():
            if line.startswith("ENV-ARGV:"):
                self.assertNotIn("from-env", line)
                self.assertNotIn("CLOUDSDK_AUTH_ACCESS_TOKEN=", line)
        # A tilde path is a key file to the provider (its pathOrContents
        # expands the home directory), so it is one here too.
        with tempfile.TemporaryDirectory() as home:
            (pathlib.Path(home) / "sa.json").write_text("{}")
            proc = self._run(keys=base, probe=probe, env_extra={"HOME": home, "GOOGLE_CREDENTIALS": "~/sa.json"})
            self._assert_rc(proc, 0)
            self.assertIn("BEARER:tok-from-keyfile\n", proc.stderr)
            self.assertIn("KEYFILE-BYTES:{}", proc.stderr)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as key:
            key.write("{}")
        self.addCleanup(pathlib.Path(key.name).unlink)
        for var in ("GOOGLE_CREDENTIALS", "GOOGLE_CLOUD_KEYFILE_JSON", "GCLOUD_KEYFILE_JSON"):
            for creds in (key.name, '{"type":"service_account"}', '\n  {"type":"service_account"}', "eyJ0eXBlIjoic2VydmljZV9hY2NvdW50In0="):
                with self.subTest(var=var, creds=creds[:12]):
                    proc = self._run(keys=base, probe=probe, env_extra={var: creds})
                    self.assertIn("BEARER:tok-from-keyfile\n", proc.stderr)
                    self._assert_rc(proc, 0)
                    # An inline value reaches gcloud byte for byte, whatever it
                    # starts with: the provider's rule is "an existing path,
                    # else JSON", never the first byte.
                    if creds != key.name:
                        self.assertIn("KEYFILE-BYTES:" + creds[:12].replace("\n", ""), proc.stderr)
        # The bearer reaches curl on stdin, never through a file or argv.
        self.assertNotIn("BEARER-FROM-FILE", proc.stderr)
        self.assertNotIn("TOKEN-ON-ARGV", proc.stderr)

    def test_a_refusal_names_the_identity_it_probed(self):
        # A denied probe under a key file sends the operator to that key's
        # account, not to their ADC principal; the remedy for a token that
        # could not be minted names the source that failed.
        base = {"SCOPE_FOLDERS": "123456789012"}
        denied = {"folders/123456789012": "denied"}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as key:
            key.write("{}")
        self.addCleanup(pathlib.Path(key.name).unlink)
        proc = self._run(keys=base, probe=denied, env_extra={"GOOGLE_CREDENTIALS": '{"type":"service_account"}'})
        self._assert_rc(proc, 1)
        self.assertIn("the credentials in GOOGLE_CREDENTIALS (the identity Terraform applies with) cannot set IAM policy on folders/123456789012", proc.stdout)
        proc = self._run(keys=base, probe=denied, env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "t",
                                                              "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "tf@p.iam.gserviceaccount.com"})
        self.assertIn("the identity behind GOOGLE_OAUTH_ACCESS_TOKEN impersonating tf@p.iam.gserviceaccount.com (the identity Terraform applies with) cannot set IAM policy", proc.stdout)
        # A path that does not exist: gcloud is handed it as key JSON (the
        # provider's rule), mints nothing, and the remedy names the variable
        # and says the file is missing, without printing the value.
        proc = self._run(keys=base, probe=denied, token=False, env_extra={"GOOGLE_CREDENTIALS": "/nonexistent/key.json"})
        self._assert_rc(proc, 0)
        self.assertIn("WARN: The scope container preflight could not decide whether the credentials in GOOGLE_CREDENTIALS (the identity Terraform applies with) can set IAM policy on the declared containers (GOOGLE_CREDENTIALS is neither a file that exists nor key JSON gcloud accepts; check the path, or that the value is the key's JSON itself (not base64))", proc.stdout)
        self.assertNotIn("/nonexistent/key.json", proc.stdout)
        self.assertNotIn("application-default login", proc.stdout)
        # A key that gcloud refuses: the remedy names the key, not ADC, and
        # never prints it, whatever byte the key starts with.
        for creds in ('{"type":"service_account"}', '\n{"type":"service_account","private_key":"SECRET-BYTES"}', "eyJ0eXBlIjoic2VydmljZV9hY2NvdW50In0="):
            with self.subTest(creds=creds[:10]):
                proc = self._run(keys=base, probe=denied, token=False, env_extra={"GOOGLE_CLOUD_KEYFILE_JSON": creds})
                self.assertIn("(GOOGLE_CLOUD_KEYFILE_JSON is neither a file that exists nor key JSON gcloud accepts; check the path, or that the value is the key's JSON itself (not base64))", proc.stdout)
                self.assertNotIn("SECRET-BYTES", proc.stdout + proc.stderr)
                self.assertNotIn("eyJ0eXBl", proc.stdout)
        # ADC, no token: the ADC remedy; with GOOGLE_APPLICATION_CREDENTIALS
        # set, the remedy and the label name that variable instead, because
        # the login the plain remedy suggests writes a file the variable
        # overrides.
        proc = self._run(keys=base, probe=denied, token=False)
        self.assertIn("run: gcloud auth application-default login", proc.stdout)
        proc = self._run(keys=base, probe=denied, token=False, env_extra={"GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/adc.json"})
        self.assertIn("whether the Application Default Credentials in GOOGLE_APPLICATION_CREDENTIALS (the identity Terraform applies with) can set IAM policy on the declared containers (GOOGLE_APPLICATION_CREDENTIALS names a file that does not exist; the apply would fail the same way)", proc.stdout)
        self.assertNotIn("application-default login", proc.stdout)
        proc = self._run(keys=base, probe=denied, token=False, env_extra={"GOOGLE_APPLICATION_CREDENTIALS": key.name})
        self.assertIn("(the key file GOOGLE_APPLICATION_CREDENTIALS names could not mint a token; check it is a valid service-account key, or unset the variable to use the login credentials)", proc.stdout)
        proc = self._run(keys=base, probe=denied, env_extra={"GOOGLE_APPLICATION_CREDENTIALS": key.name})
        self._assert_rc(proc, 1)
        self.assertIn("the Application Default Credentials in GOOGLE_APPLICATION_CREDENTIALS (the identity Terraform applies with) cannot set IAM policy", proc.stdout)

    def test_a_gcloud_impersonation_property_makes_the_probe_undecided(self):
        # gcloud config set auth/impersonate_service_account lives in the
        # active configuration, out of env -u's reach, and a mint under it
        # answers for an identity Terraform never uses: undecided, naming the
        # property, unless GOOGLE_IMPERSONATE_SERVICE_ACCOUNT overrides it
        # explicitly or no gcloud mint is made at all.
        base = {"SCOPE_FOLDERS": "123456789012"}
        probe = {"folders/123456789012": "granted"}
        proc = self._run(keys=base, probe=probe, env_extra={"STUB_PROPERTY_IMPERSONATE": "other@p.iam.gserviceaccount.com"})
        self._assert_rc(proc, 0)
        self.assertIn("gcloud's active configuration sets auth/impersonate_service_account, which its token mint honours and Terraform does not", proc.stdout)
        self.assertNotIn("BEARER:", proc.stderr)
        proc = self._run(keys=base, probe=probe, env_extra={"STUB_PROPERTY_TOKEN_FILE": "/tmp/t"})
        self.assertIn("sets auth/access_token_file,", proc.stdout)
        # Both set: both named.
        proc = self._run(keys=base, probe=probe, env_extra={"STUB_PROPERTY_IMPERSONATE": "x@p.iam.gserviceaccount.com", "STUB_PROPERTY_TOKEN_FILE": "/tmp/t"})
        self.assertIn("sets auth/impersonate_service_account auth/access_token_file,", proc.stdout)
        # An explicit GOOGLE_IMPERSONATE_SERVICE_ACCOUNT overrides the impersonation property: the probe runs.
        proc = self._run(keys=base, probe=probe, env_extra={"STUB_PROPERTY_IMPERSONATE": "other@p.iam.gserviceaccount.com",
                                                            "GOOGLE_IMPERSONATE_SERVICE_ACCOUNT": "tf@p.iam.gserviceaccount.com"})
        self._assert_rc(proc, 0)
        self.assertIn("BEARER:tok\n", proc.stderr)
        self.assertNotIn("active configuration sets", proc.stdout)
        # A raw token with no impersonation makes no gcloud mint: the property is irrelevant.
        proc = self._run(keys=base, probe=probe, env_extra={"STUB_PROPERTY_IMPERSONATE": "other@p.iam.gserviceaccount.com",
                                                            "GOOGLE_OAUTH_ACCESS_TOKEN": "from-env"})
        self.assertIn("BEARER:from-env\n", proc.stderr)
        self.assertNotIn("active configuration sets", proc.stdout)

    def test_a_403_for_a_disabled_api_is_undecided_not_denied(self):
        # Resource Manager answers 403 with reason SERVICE_DISABLED when its
        # API is off in the credential's quota project; the apply enables it
        # before binding, so this is not a permission answer, and the warning
        # says why.
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, probe={"folders/123456789012": "service-disabled"})
        self._assert_rc(proc, 0)
        self.assertIn("could not decide whether the Application Default Credentials (the identity Terraform applies with) can set IAM policy on folders/123456789012 (Resource Manager answered 403 for its API being off in the credentials' quota project, which the apply enables before it binds)", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_a_403_for_an_insufficiently_scoped_token_names_the_scope_not_a_grant(self):
        # A raw token minted without cloud-platform gets 403
        # ACCESS_TOKEN_SCOPE_INSUFFICIENT; the role may be held, so the
        # remedy is the token's scope, never "ask for folderIamAdmin".
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, probe={"folders/123456789012": "scope-insufficient"},
                         env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "narrow"})
        self._assert_rc(proc, 0)
        self.assertIn("could not decide whether the identity behind GOOGLE_OAUTH_ACCESS_TOKEN (the identity Terraform applies with) can set IAM policy on folders/123456789012 (the token lacks the cloud-platform scope; mint it with that scope, as gcloud does)", proc.stdout)
        self.assertNotIn("folderIamAdmin", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)
        # The other undecided answers carry their reason too.
        proc = self._run(keys={"SCOPE_FOLDERS": "111111111111 222222222222"},
                         probe={"folders/111111111111": "down", "folders/222222222222": "garbage"})
        self.assertIn("folders/111111111111 (the request to Resource Manager did not complete)", proc.stdout)
        self.assertIn("folders/222222222222 (Resource Manager answered 200 with a body that is not the JSON it documents)", proc.stdout)

    def test_a_403_is_a_refusal_and_a_transport_failure_is_a_warning(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "111111111111 222222222222 333333333333"},
                         probe={"folders/111111111111": "forbidden", "folders/222222222222": "down",
                                "folders/333333333333": "garbage"})
        self._assert_rc(proc, 1)
        self.assertIn("cannot set IAM policy on folders/111111111111", proc.stdout)
        self.assertIn("WARN: The scope container preflight could not decide whether the Application Default Credentials (the identity Terraform applies with) can set IAM policy on folders/222222222222", proc.stdout)
        self.assertIn("can set IAM policy on folders/333333333333", proc.stdout)

    def test_a_policy_that_denies_the_api_is_named_when_the_api_is_off(self):
        for label, policy in (
            ("deniedValues", {"spec": {"rules": [{"values": {"deniedValues": ["cloudasset.googleapis.com"]}}]}}),
            ("allowedValues without it", {"spec": {"rules": [{"values": {"allowedValues": ["container.googleapis.com"]}}]}}),
            ("denyAll", {"spec": {"rules": [{"denyAll": True}]}}),
        ):
            with self.subTest(policy=label):
                proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, api_enabled=False, policy=policy,
                                 probe={"folders/123456789012": "granted"})
                self._assert_rc(proc, 1)
                self.assertIn("ERROR: Refusing to apply: cloudasset.googleapis.com cannot be enabled in project 'test-project': the effective organisation policy constraints/gcp.restrictServiceUsage denies it", proc.stdout)
        # The API already on: the policy is never consulted.
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, api_enabled=True,
                         policy={"spec": {"rules": [{"denyAll": True}]}}, probe={"folders/123456789012": "granted"})
        self._assert_rc(proc, 0)
        # The API off and no policy denying it: fine, the apply enables it.
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, api_enabled=False,
                         policy={"spec": {"rules": [{"values": {"allowedValues": ["cloudasset.googleapis.com"]}}]}},
                         probe={"folders/123456789012": "granted"})
        self._assert_rc(proc, 0)
        # A dry-run policy enforces nothing: an organisation trialling the
        # constraint must not be refused for it.
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, api_enabled=False,
                         policy={"dryRunSpec": {"rules": [{"denyAll": True}]}},
                         probe={"folders/123456789012": "granted"})
        self._assert_rc(proc, 0)
        self.assertNotIn("denies it", proc.stdout)

    def test_an_unreadable_policy_warns_and_lets_the_apply_speak(self):
        # Unreadable two ways: gcloud fails, or gcloud exits 0 with a body the
        # reader cannot parse. Neither is "not denied"; both warn, like the
        # IAM probe's undocumented body does.
        for kwargs in ({"policy_error": True}, {"policy_garbage": True}):
            with self.subTest(**kwargs):
                proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, api_enabled=False,
                                 probe={"folders/123456789012": "granted"}, **kwargs)
                self._assert_rc(proc, 0)
                self.assertIn("WARN: The scope container preflight could not decide whether cloudasset.googleapis.com can be enabled in project 'test-project'", proc.stdout)
                self.assertNotIn("ERROR", proc.stdout)

    def test_no_token_or_no_curl_warns_about_the_containers_and_passes(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, token=False)
        self._assert_rc(proc, 0)
        self.assertIn("gcloud could not mint an access token for them; run: gcloud auth application-default login", proc.stdout)
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, curl_present=False)
        self._assert_rc(proc, 0)
        self.assertIn("curl is not installed", proc.stdout)

    def test_a_denied_probe_is_an_answer_under_the_front_doors_strict_shell(self):
        # upgrade.sh --plan calls the check bare under set -eE with an ERR
        # trap; a probe that answers denied, or a policy read that says the
        # API is forbidden, must reach the warning rather than abort the run.
        proc = self._run(keys={"SCOPE_FOLDERS": "111111111111 222222222222"}, mode="warn", strict=True,
                         api_enabled=False, policy={"spec": {"rules": [{"denyAll": True}]}},
                         probe={"folders/111111111111": "denied", "folders/222222222222": "down"})
        self._assert_rc(proc, 0)
        self.assertNotIn("TRAP-FIRED", proc.stdout + proc.stderr)
        self.assertIn("WARN: An applying run would be refused: cloudasset.googleapis.com cannot be enabled", proc.stdout)
        self.assertIn("WARN: An applying run would be refused: the Application Default Credentials (the identity Terraform applies with) cannot set IAM policy on folders/111111111111", proc.stdout)
        self.assertIn("can set IAM policy on folders/222222222222", proc.stdout)
        # And a clean run under the same options is silent.
        proc = self._run(keys={"SCOPE_FOLDERS": "111111111111"}, strict=True, probe={"folders/111111111111": "granted"})
        self._assert_rc(proc, 0)
        self.assertEqual("rc=0\n", proc.stdout)

    def test_warn_mode_names_the_failures_and_passes(self):
        proc = self._run(keys={"SCOPE_FOLDERS": "123456789012"}, mode="warn", probe={"folders/123456789012": "denied"})
        self._assert_rc(proc, 0)
        self.assertIn("WARN: An applying run would be refused: the Application Default Credentials (the identity Terraform applies with) cannot set IAM policy on folders/123456789012", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)


class ScopeExportSinkPreflightTest(unittest.TestCase):
    """check_scope_export_sink_access: silent while the apply creates no drift
    audit-log sink beyond the host (the detector off, no SCOPE_PROJECTS entry
    past the host and the exclusions); otherwise the applying identity must
    hold logging.sinks.create in every project the composition will list,
    asked through testIamPermissions on the project. Every project that lacks
    it is named before the refusal; a probe that cannot decide warns and lets
    the apply speak; "warn" turns the refusal into a warning."""

    def _run(self, keys=None, mode="", probe=None, token=True, curl_present=True, strict=False, env_extra=None, cwd=None,
             state=None, state_unreadable=False, get_probe=None):
        """probe: a dict from project ID to what curl answers for
        projects/<id>:testIamPermissions: "granted", "denied", "forbidden",
        "service-disabled", "scope-insufficient", "unauthenticated",
        "missing", "garbage", "down". get_probe: the same, answered only to a
        request for logging.sinks.get on that project ("granted" or
        "denied"); a project absent from it answers from probe, whose granted
        body holds sinks.create alone. cwd: where the check runs (the
        repository root unless a case plants files to be globbed). state: the
        Terraform state document `gcloud storage cat` answers with; None is
        no state object, and state_unreadable a 5xx. The stubs record
        what they saw in a log the test folds into proc.stderr: the bearer
        curl read from its stdin, every permission it was asked
        (PROBED:<permission>) and every resource (RESOURCE:<path>)."""
        probe = probe or {}
        get_probe = get_probe or {}
        with tempfile.TemporaryDirectory() as tmp:
            if state_unreadable:
                state_case = '  *"storage cat"*) echo "ERROR: HTTPError 503: Service Unavailable" >&2; exit 1 ;;\n'
            elif state is None:
                state_case = '  *"storage cat"*) echo "ERROR: matched no objects" >&2; exit 1 ;;\n'
            else:
                state_case = f"  *\"storage cat\"*) printf '%s' '{state}'; exit 0 ;;\n"
            gcloud_body = (
                'case "$*" in\n'
                + state_case
                + ('  *"application-default print-access-token"*) echo "tok"; exit 0 ;;\n' if token else
                   '  *"application-default print-access-token"*) exit 1 ;;\n')
                + '  *"config get-value account"*) echo "tester@example.com"; exit 0 ;;\n'
                + '  *"config get-value auth/impersonate_service_account"*) echo ""; exit 0 ;;\n'
                + '  *"config get-value auth/access_token_file"*) echo ""; exit 0 ;;\n'
                "esac\nexit 1\n"
            )
            curl_fn = ""
            if curl_present:
                cases = []
                # The request body (-d) precedes the URL on curl's argv, so a
                # get case matches the permission then the project, and sits
                # before the project-only cases.
                for project, answer in get_probe.items():
                    body = {"granted": '{"permissions":["logging.sinks.get"]}', "denied": "{}"}[answer]
                    cases.append(f"  *\"logging.sinks.get\"*\"/projects/{project}:testIamPermissions\"*) printf '%s\\n%s' '{body}' 200; exit 0 ;;")
                for project, answer in probe.items():
                    body, status = {
                        "granted": ('{"permissions":["logging.sinks.create"]}', 200),
                        "denied": ("{}", 200),
                        "forbidden": ('{"error":{"code":403,"status":"PERMISSION_DENIED"}}', 403),
                        "service-disabled": ('{"error":{"code":403,"status":"PERMISSION_DENIED","details":[{"reason":"SERVICE_DISABLED"}]}}', 403),
                        "scope-insufficient": ('{"error":{"code":403,"message":"Request had insufficient authentication scopes.","status":"PERMISSION_DENIED","details":[{"reason":"ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}', 403),
                        "unauthenticated": ('{"error":{"code":401,"status":"UNAUTHENTICATED"}}', 401),
                        "missing": ('{"error":{"code":404}}', 404),
                        "garbage": ("<html>", 200),
                        "down": ("", None),
                    }[answer]
                    if status is None:
                        cases.append(f'  *"/projects/{project}:testIamPermissions"*) exit 7 ;;')
                    else:
                        cases.append(f"  *\"/projects/{project}:testIamPermissions\"*) printf '%s\\n%s' '{body}' '{status}'; exit 0 ;;")
                curl_body = (
                    'case "$*" in *"Bearer "*) echo "TOKEN-ON-ARGV" >>"$SCOPE_PROBE_LOG"; exit 99 ;; esac\n'
                    '__open=\'["\'; __close=\'"]\'\n'
                    'for a in "$@"; do case "$a" in\n'
                    '  @-) __b=""; while IFS= read -r __l || [ -n "$__l" ]; do case "$__l" in "Authorization: Bearer "*) __b="${__b:+${__b}$\'\n\'}${__l#Authorization: Bearer }" ;; esac; done; echo "BEARER:$__b" >>"$SCOPE_PROBE_LOG" ;;\n'
                    '  \'{"permissions"\'*) __p="${a#*"$__open"}"; __q="${__p%"$__close"*}"; [ "$__p" != "$a" ] && [ "$__q" != "$__p" ] && __p="$__q" || __p="$a"; echo "PROBED:${__p}" >>"$SCOPE_PROBE_LOG" ;;\n'
                    '  https://*:testIamPermissions) echo "RESOURCE:${a#*/v3/}" >>"$SCOPE_PROBE_LOG" ;;\n'
                    'esac; done\n'
                    "case \"$*\" in\n" + "\n".join(cases) + "\nesac\nexit 22\n"
                )
                curl_fn = _bash_stub_function("curl", curl_body)
            env_fn = _env_stub_function(log_argv=False)
            probe_log = pathlib.Path(tmp) / "probe.log"
            probe_log.write_text("")
            env = {"PROJECT_ID": "test-project", "CLUSTER_NAME": "test-cluster", "REGION": "us-central1",
                   "SCOPE_PROJECTS": "", "SCOPE_EXCLUDE_PROJECTS": "",
                   "ENABLE_DRIFT_DETECTOR": "", "TF_VAR_enable_drift_pubsub": "",
                   "TF_VAR_drift_pubsub_source_exclude_projects": "", "SCOPE_PROBE_LOG": str(probe_log)}
            env.update({name: "" for name in _GOOGLE_CREDENTIAL_VARIABLES})
            env.update(keys or {})
            env.update(env_extra or {})
            # The strict call also reports a `set -f` the check left on, which
            # would reach install.sh's main after the (Y/n/g) prompt.
            call = (f'trap \'echo TRAP-FIRED\' ERR; set -eEo pipefail; check_scope_export_sink_access {mode}; echo "rc=$?"; case "$-" in *f*) echo noglob-left-on ;; esac\n'
                    if strict else f'check_scope_export_sink_access {mode}; echo "rc=$?"\n')
            body = (
                "set -u\n"
                'print_error() { echo "ERROR: $*"; }; print_info() { echo "INFO: $*"; }\n'
                'print_warning() { echo "WARN: $*"; }; print_success() { :; }\n'
                + _bash_stub_function("gcloud", gcloud_body)
                + env_fn
                + curl_fn
                + call
            )
            isolated = get_isolated_test_env(overrides=env)
            if not curl_present:
                tools = create_minimal_tools_bin(pathlib.Path(tmp) / "tools")
                (tools / "python3").symlink_to(shutil.which("python3"))
                isolated["PATH"] = str(tools)
            proc = _INSTALLER_WORKER.run(body, env=isolated, cwd=str(cwd or _REPO_ROOT))
            proc.stderr += probe_log.read_text()
            return proc

    def _assert_rc(self, proc, rc):
        self.assertIn(f"rc={rc}", proc.stdout, proc.stdout + proc.stderr)

    def _probed(self, proc):
        return [line for line in proc.stderr.splitlines() if line.startswith("RESOURCE:")]

    def test_no_sink_beyond_the_host_is_silent_and_touches_nothing(self):
        for label, keys in (
            ("no scope", {}),
            ("the host alone", {"SCOPE_PROJECTS": "test-project"}),
            ("the detector off", {"SCOPE_PROJECTS": "a-prod", "ENABLE_DRIFT_DETECTOR": "false"}),
            ("every project excluded exactly", {"SCOPE_PROJECTS": "a-prod, b-prod", "SCOPE_EXCLUDE_PROJECTS": "a-prod b-prod"}),
            ("every project excluded by the composition's lever",
             {"SCOPE_PROJECTS": "a-prod", "TF_VAR_drift_pubsub_source_exclude_projects": "a-prod"}),
        ):
            with self.subTest(label=label):
                proc = self._run(keys=keys, token=False, probe={"a-prod": "denied", "b-prod": "denied"})
                self._assert_rc(proc, 0)
                self.assertEqual("rc=0\n", proc.stdout)
                self.assertEqual([], self._probed(proc))

    def test_the_set_probed_is_the_one_the_composition_lists(self):
        # SCOPE_PROJECTS less the host, less an exact or glob
        # SCOPE_EXCLUDE_PROJECTS match (the reconcile's fnmatch: * ? [seq]
        # [!seq]), less TF_VAR_drift_pubsub_source_exclude_projects, once each.
        proc = self._run(keys={"SCOPE_PROJECTS": "test-project a-prod b-sandbox c-stage d-stage a-prod e-dev1 e-dev2",
                               "SCOPE_EXCLUDE_PROJECTS": "*-sandbox c-stage e-dev[!1]",
                               "TF_VAR_drift_pubsub_source_exclude_projects": "d-stage"},
                         probe={"a-prod": "granted", "e-dev1": "granted"})
        self._assert_rc(proc, 0)
        self.assertEqual(["RESOURCE:projects/a-prod:testIamPermissions", "RESOURCE:projects/e-dev1:testIamPermissions"],
                         self._probed(proc))
        self.assertEqual(["PROBED:logging.sinks.create"] * 2,
                         [line for line in proc.stderr.splitlines() if line.startswith("PROBED:")])
        self.assertIn("BEARER:tok\n", proc.stderr)
        self.assertNotIn("TOKEN-ON-ARGV", proc.stderr)
        self.assertEqual("rc=0\n", proc.stdout)
        # The detector off in install.env but the ingress on through its own
        # TF_VAR_ line, which write_tfvars_from_state leaves in force: probed.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod", "ENABLE_DRIFT_DETECTOR": "false", "TF_VAR_enable_drift_pubsub": "true"},
                         probe={"a-prod": "granted"})
        self.assertEqual(["RESOURCE:projects/a-prod:testIamPermissions"], self._probed(proc))

    def test_every_project_without_the_grant_is_named_before_the_refusal(self):
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod, b-prod c-prod"},
                         probe={"a-prod": "denied", "b-prod": "granted", "c-prod": "missing"})
        self._assert_rc(proc, 1)
        self.assertIn("ERROR: Refusing to apply: the Application Default Credentials (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod' (logging.sinks.create), or the project is not visible to it; an apply that creates the project's drift audit-log sink would fail there", proc.stdout)
        self.assertIn("Ask for roles/logging.configWriter in project 'a-prod' for that identity. A project that is to have no sink is added to TF_VAR_drift_pubsub_source_exclude_projects in install.env (it stays in the scope) or dropped from SCOPE_PROJECTS; removing a sink it already has needs the same role.", proc.stdout)
        self.assertIn("cannot create a Log Router sink in project 'c-prod' (logging.sinks.create)", proc.stdout)
        self.assertNotIn("'b-prod'", proc.stdout)
        self.assertIn("INFO: Nothing was changed. Fix what is named above, or edit SCOPE_PROJECTS, SCOPE_EXCLUDE_PROJECTS or TF_VAR_drift_pubsub_source_exclude_projects in install.env, and re-run.", proc.stdout)
        # A 403 that is a permission answer refuses too.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, probe={"a-prod": "forbidden"})
        self._assert_rc(proc, 1)
        self.assertIn("cannot create a Log Router sink in project 'a-prod'", proc.stdout)

    def test_warn_mode_names_the_failures_and_passes(self):
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, mode="warn", probe={"a-prod": "denied"})
        self._assert_rc(proc, 0)
        self.assertIn("WARN: An applying run would be refused: the Application Default Credentials (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod' (logging.sinks.create)", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_an_undecided_probe_warns_and_lets_the_apply_speak(self):
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": "garbage", "b-prod": "down"})
        self._assert_rc(proc, 0)
        self.assertNotIn("ERROR", proc.stdout)
        self.assertIn("WARN: The scope export preflight could not decide whether the Application Default Credentials (the identity Terraform applies with) can create a Log Router sink in project 'a-prod' (Resource Manager answered 200 with a body that is not the JSON it documents); the apply will report it if it fails.", proc.stdout)
        self.assertIn("in project 'b-prod' (the request to Resource Manager did not complete)", proc.stdout)
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, probe={"a-prod": "service-disabled"})
        self._assert_rc(proc, 0)
        self.assertIn("in project 'a-prod' (Resource Manager answered 403 for its API being off in the credentials' quota project", proc.stdout)
        # No token, no curl: one warning for the set, naming the remedy.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, token=False)
        self._assert_rc(proc, 0)
        self.assertIn("WARN: The scope export preflight could not decide whether the Application Default Credentials (the identity Terraform applies with) can create a Log Router sink in the scope's projects (gcloud could not mint an access token for them; run: gcloud auth application-default login)", proc.stdout)
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, curl_present=False)
        self._assert_rc(proc, 0)
        self.assertIn("can create a Log Router sink in the scope's projects (curl is not installed)", proc.stdout)
        # The identity named is the one the provider would apply with.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, probe={"a-prod": "denied"},
                         env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "from-env"})
        self._assert_rc(proc, 1)
        self.assertIn("the identity behind GOOGLE_OAUTH_ACCESS_TOKEN (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod'", proc.stdout)
        self.assertIn("BEARER:from-env\n", proc.stderr)

    def test_a_request_that_did_not_complete_stops_the_probing_and_names_the_rest(self):
        # One endpoint answers for every project and each request that does
        # not complete waits the full timeout, so a scope of many projects
        # must not wait once per project: the rest are undecided unasked, in
        # one warning, and a project among them that would have been denied
        # is not a refusal (the apply speaks).
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod c-prod d-prod"},
                         probe={"a-prod": "granted", "b-prod": "down", "c-prod": "denied", "d-prod": "granted"})
        self._assert_rc(proc, 0)
        self.assertNotIn("ERROR", proc.stdout)
        self.assertEqual(["RESOURCE:projects/a-prod:testIamPermissions", "RESOURCE:projects/b-prod:testIamPermissions"],
                         self._probed(proc))
        self.assertIn("in project 'b-prod' (the request to Resource Manager did not complete)", proc.stdout)
        self.assertIn("WARN: The scope export preflight could not decide whether the Application Default Credentials (the identity Terraform applies with) can create a Log Router sink in c-prod d-prod (not asked: the answer above holds for every project); the apply will report it if it fails.", proc.stdout)
        # The two 403s that are about the credentials, not the project, stop
        # the probing the same way; a body that is not JSON is about that
        # answer alone and does not.
        for answer in ("scope-insufficient", "service-disabled", "unauthenticated"):
            with self.subTest(answer=answer):
                proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": answer, "b-prod": "denied"},
                                 env_extra={"GOOGLE_OAUTH_ACCESS_TOKEN": "narrow"})
                self._assert_rc(proc, 0)
                self.assertEqual(1, len(self._probed(proc)))
                self.assertIn("in b-prod (not asked: the answer above holds for every project)", proc.stdout)
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": "garbage", "b-prod": "denied"})
        self._assert_rc(proc, 1)
        self.assertEqual(2, len(self._probed(proc)))

    def test_a_denied_project_whose_sink_is_in_state_warns_instead_of_refusing(self):
        # An install made by an owner and upgraded by a narrower identity: the
        # sink exists, an apply that leaves it alone needs only
        # logging.sinks.get, so the run goes ahead with a warning that names
        # the role for a change that would recreate or remove the sink. The
        # host's own sink, an instance for another project, and a resource
        # with no instance are not that project's sink.
        source_sink = {"module": "module.drift_pubsub[0]", "mode": "managed", "type": "google_logging_project_sink",
                       "name": "source_drift_audit", "instances": [{"index_key": "a-prod", "attributes": {"id": "projects/a-prod/sinks/s"}}]}
        host_sink = {"module": "module.drift_pubsub[0]", "mode": "managed", "type": "google_logging_project_sink",
                     "name": "drift_audit", "instances": [{"attributes": {"id": "projects/test-project/sinks/s"}}]}
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": "denied", "b-prod": "granted"},
                         get_probe={"a-prod": "granted"}, state=_state_doc([host_sink, source_sink]))
        self._assert_rc(proc, 0)
        self.assertNotIn("ERROR", proc.stdout)
        self.assertIn("WARN: An apply that changes an existing sink would fail: the Application Default Credentials (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod' (logging.sinks.create), and this install's drift audit-log sink there is already in its Terraform state: an apply that leaves the sink as it is goes ahead, and one that changes it, which a release that moves the sink filter does, recreates it or removes it would fail there, after the host's resources and the other projects' sinks have changed. This run applies without a further prompt; to see which this apply is first, stop it and run upgrade.sh --plan, and ask for roles/logging.configWriter in project 'a-prod' for that identity before one that changes it.", proc.stdout)
        # The sink's read was asked second, once, for the denied project alone.
        self.assertEqual(["PROBED:logging.sinks.create", "PROBED:logging.sinks.get", "PROBED:logging.sinks.create"],
                         [line for line in proc.stderr.splitlines() if line.startswith("PROBED:")])
        # An identity that cannot read the sink either, or cannot see the
        # project, is refused: the plan's read of the sink fails.
        for answer in ("denied", "forbidden", "missing"):
            with self.subTest(answer=answer):
                proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, probe={"a-prod": answer},
                                 get_probe={} if answer != "denied" else {"a-prod": "denied"}, state=_state_doc([source_sink]))
                self._assert_rc(proc, 1)
                self.assertIn("ERROR: Refusing to apply: the Application Default Credentials (the identity Terraform applies with) cannot read this install's drift audit-log sink in project 'a-prod' (logging.sinks.get), or the project is not visible to it, and cannot create one (logging.sinks.create); the plan reads the sink and would fail there", proc.stdout)
                self.assertIn("or roles/logging.viewer there for an apply that leaves the sink as it is.", proc.stdout)
        # Without that project's live instance the refusal stands: the host's
        # sink alone, another project's instance, no instance, a tainted
        # instance (the next apply replaces it), a deposed one (the next
        # apply deletes it), no state, and a state that cannot be read (the
        # apply would be refused by the lifecycle script in that case, so
        # this is the safe side).
        other = dict(source_sink, instances=[{"index_key": "c-prod", "attributes": {}}])
        empty = dict(source_sink, instances=[])
        tainted = dict(source_sink, instances=[dict(source_sink["instances"][0], status="tainted")])
        deposed = dict(source_sink, instances=[dict(source_sink["instances"][0], deposed="00000001")])
        for label, kwargs in (("host sink only", {"state": _state_doc([host_sink])}),
                              ("another project", {"state": _state_doc([other])}),
                              ("no instance", {"state": _state_doc([empty])}),
                              ("tainted instance", {"state": _state_doc([tainted])}),
                              ("deposed instance", {"state": _state_doc([deposed])}),
                              ("no state", {}),
                              ("unreadable state", {"state_unreadable": True})):
            with self.subTest(label=label):
                proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, probe={"a-prod": "denied"}, get_probe={"a-prod": "granted"}, **kwargs)
                self._assert_rc(proc, 1)
                self.assertIn("ERROR: Refusing to apply: the Application Default Credentials (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod'", proc.stdout)
                self.assertNotIn("PROBED:logging.sinks.get", proc.stderr)
        # The state is read once, and only on a denial.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": "granted", "b-prod": "granted"},
                         state_unreadable=True)
        self._assert_rc(proc, 0)
        self.assertEqual("rc=0\n", proc.stdout)
        self.assertNotIn("Could not read the Terraform state", proc.stderr)
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, probe={"a-prod": "denied", "b-prod": "denied"},
                         state_unreadable=True)
        self.assertEqual(1, proc.stderr.count("Could not read the Terraform state"), proc.stderr)
        # Warn mode (upgrade.sh --plan): the plan that follows is the answer,
        # so the warning points at it rather than at running --plan.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, mode="warn", probe={"a-prod": "denied"},
                         get_probe={"a-prod": "granted"}, state=_state_doc([source_sink]))
        self._assert_rc(proc, 0)
        self.assertIn("WARN: An apply that changes an existing sink would fail:", proc.stdout)
        self.assertIn("The plan below shows which this apply is; ask for roles/logging.configWriter in project 'a-prod'", proc.stdout)
        self.assertNotIn("run upgrade.sh --plan", proc.stdout)
        self.assertNotIn("would be refused", proc.stdout)

    def test_an_entry_with_a_glob_character_is_probed_verbatim_not_as_the_files_it_matches(self):
        # The plan refuses such an entry; the preflight must not turn it into
        # a filename from the working directory first.
        with tempfile.TemporaryDirectory() as cwd:
            (pathlib.Path(cwd) / "a-prodzz").write_text("")
            proc = self._run(keys={"SCOPE_PROJECTS": "a-prod* b-prod"}, probe={"a-prod*": "granted", "b-prod": "granted"}, cwd=cwd)
        self._assert_rc(proc, 0)
        self.assertEqual(["RESOURCE:projects/a-prod*:testIamPermissions", "RESOURCE:projects/b-prod:testIamPermissions"],
                         self._probed(proc))

    def test_a_denied_probe_is_an_answer_under_the_front_doors_strict_shell(self):
        # upgrade.sh --plan calls the check bare under set -eE with an ERR
        # trap; a denied or undecided answer must reach the warning rather
        # than abort the run, and a clean run is silent.
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod"}, mode="warn", strict=True,
                         probe={"a-prod": "denied", "b-prod": "down"})
        self._assert_rc(proc, 0)
        self.assertNotIn("TRAP-FIRED", proc.stdout + proc.stderr)
        self.assertIn("WARN: An applying run would be refused: the Application Default Credentials (the identity Terraform applies with) cannot create a Log Router sink in project 'a-prod'", proc.stdout)
        self.assertIn("can create a Log Router sink in project 'b-prod'", proc.stdout)
        proc = self._run(keys={"SCOPE_PROJECTS": "a-prod"}, strict=True, probe={"a-prod": "granted"})
        self._assert_rc(proc, 0)
        self.assertEqual("rc=0\n", proc.stdout)
        # And no `set -f` leaks out of the probe loop or the set's derivation,
        # on a clean run or one that stopped early.
        for probe in ({"a-prod": "granted", "b-prod": "granted"}, {"a-prod": "down", "b-prod": "granted"}):
            with self.subTest(probe=probe):
                proc = self._run(keys={"SCOPE_PROJECTS": "a-prod b-prod", "SCOPE_EXCLUDE_PROJECTS": "*-sandbox"}, strict=True, probe=probe)
                self._assert_rc(proc, 0)
                self.assertNotIn("noglob-left-on", proc.stdout)


class NextSlackGatewaySettingsRefusalTest(unittest.TestCase):
    """refuse_slack_gateway_settings (#2812). Under spec.mode next with
    Slack on, the A2A gateway takes Slack whether Google Chat is on or off
    (a2aSlackArmed in k8s-operator), and three settings that the today path
    accepts break it:

    - an email in SLACK_ALLOWED_USERS matches nobody, because the list is
      matched against member IDs exactly;
    - a SLACK_HOME_CHANNEL that is not a channel id leaves the notify route
      unarmed;
    - a comma-separated SLACK_BOT_TOKEN list makes the Slack backend fail
      at connect."""

    _DOC = "https://kubeagents.dev/install/slack-app/#allowed-users"
    _TOKEN = "xoxb-1-secretpart"

    def _run(self, slack="true", chat="false", allowlist="", home="", token="", flags=False, cwd=None):
        args = " ".join(shlex.quote(a) for a in (slack, chat, allowlist, home, token) + (("flags",) if flags else ()))
        script = (
            'print_info() { echo "INFO: $*"; }\n'
            'print_success() { :; }\n'
            'print_warning() { echo "WARN: $*"; }\n'
            'print_error() { echo "ERROR: $*"; }\n'
            f'rc=0; refuse_slack_gateway_settings {args} || rc=$?; echo "rc=$rc"\n'
            'case "$-" in *f*) echo "noglob-left-on" ;; esac\n'
        )
        return _INSTALLER_WORKER.run(script, cwd=str(cwd or _REPO_ROOT))

    def _passes(self, **kw):
        proc = self._run(**kw)
        self.assertEqual(proc.stdout, "rc=0\n", proc.stderr)

    # ── the allowlist ──

    def test_an_email_is_refused_and_named(self):
        proc = self._run(allowlist="U0123ABCD,alice@example.com")
        out = proc.stdout + proc.stderr
        self.assertIn("rc=1", proc.stdout, out)
        self.assertIn(
            "ERROR: SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com. "
            "The A2A gateway matches this allowlist against Slack member IDs "
            "exactly (such as U0123ABCD), so an email matches nobody and the person it names "
            "would be locked out after this apply.",
            out,
        )
        self.assertIn(
            "INFO: Find each person's member ID in Slack: open their profile, choose \u22ee (More), "
            "then Copy member ID. Replace the emails with those IDs in install.env and run again. "
            f"Slack app setup for the A2A gateway: {self._DOC}",
            out,
        )

    def test_every_email_entry_is_named_after_the_allowlists_own_splitting(self):
        # Commas and whitespace both separate, and empty items drop, the way
        # hcl_csv_list renders the list into the tfvars.
        proc = self._run(slack="True", allowlist=" U1 ,alice@example.com  bob@example.com,,\tW2 ")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("look like emails: alice@example.com, bob@example.com. ", proc.stdout)

    def test_install_sh_names_the_flags_too(self):
        proc = self._run(allowlist="alice@example.com", home="D0DM", token="a,b", flags=True)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("in install.env or --slack-allowed-users and run again", proc.stdout)
        self.assertIn("in install.env or --slack-home-channel and run again", proc.stdout)
        self.assertIn("in install.env or --slack-bot-token and run again", proc.stdout)

    def test_member_ids_pass(self):
        for allowlist in ("U0123ABCD", "U0123ABCD, W0456EFGH", "U1 W2", ""):
            with self.subTest(allowlist=allowlist):
                self._passes(allowlist=allowlist)

    def test_an_entry_is_never_expanded_against_the_working_directory(self):
        with tempfile.TemporaryDirectory() as cwd:
            (pathlib.Path(cwd) / "x@example.com").write_text("")
            proc = self._run(allowlist="*@example.com", cwd=cwd)
        self.assertIn("look like emails: *@example.com. ", proc.stdout, proc.stderr)
        self.assertNotIn("noglob-left-on", proc.stdout)

    # ── the home channel ──

    def test_the_home_channel_match_runs_in_the_c_locale(self):
        # Under a legacy collation (glibc before 2.28) [A-Z] also matches
        # lowercase, so the match must not use the caller's locale. This host
        # may not collate that way, so the locale is pinned in the source as
        # well as checked by behaviour.
        text = _INSTALLER_COMMON.read_text()
        body = re.search(r"^slack_home_channel_not_an_id\(\) \{\n(.*?)\n\}", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(body)
        self.assertIsNotNone(re.search(r"^\s*local LC_ALL=C$", body.group(1), re.MULTILINE),
                             "the match must run in the C locale")
        for locale in ("en_US.UTF-8", "C"):
            with self.subTest(locale=locale):
                proc = _INSTALLER_WORKER.run(
                    f'export LC_ALL={locale}; '
                    'echo "[$(slack_home_channel_not_an_id C0lower)] [$(slack_home_channel_not_an_id C0HOME)] LC_ALL=$LC_ALL"'
                )
                self.assertIn(f"[C0lower] [] LC_ALL={locale}", proc.stdout, proc.stderr)

    def test_a_channel_id_padded_with_unicode_space_is_not_refused(self):
        # The operator trims with strings.TrimSpace before it checks the id.
        for home in ("\u00a0C0HOME", "C0HOME\u202f"):
            with self.subTest(home=home):
                proc = self._run(home=home)
                self.assertIn("rc=0", proc.stdout, proc.stdout + proc.stderr)
                self.assertNotIn("SLACK_HOME_CHANNEL is", proc.stdout + proc.stderr)

    def test_a_home_channel_that_is_not_a_channel_id_is_refused_and_named(self):
        for home in ("D0123ABCD", "U0123ABCD", "#ops", "general", "c0lower", "C0lower", "Gcore", "C", "C0HOME/1.2"):
            with self.subTest(home=home):
                proc = self._run(home=home)
                out = proc.stdout + proc.stderr
                self.assertIn("rc=1", proc.stdout, out)
                self.assertIn(
                    f"ERROR: SLACK_HOME_CHANNEL is '{home}', which is not a Slack channel id (C... or G...). "
                    "The A2A gateway does not arm its notify route with it, so the "
                    "agent's proactive posts and every board card's report back stop.",
                    out,
                )
                self.assertIn(
                    "INFO: Use the channel's id: in Slack, open the channel's details; the id is at the "
                    "bottom of the About tab. Set it in install.env and run again.",
                    out,
                )

    def test_a_channel_id_or_no_home_channel_passes(self):
        for home in ("C0123ABCD", "G0123ABCD", " C0123ABCD ", "C01", ""):
            with self.subTest(home=home):
                self._passes(home=home)

    # ── the bot token ──

    def test_a_list_of_bot_tokens_is_refused_by_count_never_by_value(self):
        for token, count in (("xoxb-1-secretpart,xoxb-2-secretpart", 2), ("xoxb-1-secretpart, xoxb-2-secretpart,xoxb-3-secretpart", 3)):
            with self.subTest(count=count):
                proc = self._run(token=token)
                out = proc.stdout + proc.stderr
                self.assertIn("rc=1", proc.stdout, out)
                self.assertIn(
                    f"ERROR: SLACK_BOT_TOKEN holds {count} tokens, a list for several workspaces. The "
                    "A2A gateway's Slack backend takes one workspace's bot token, "
                    "and Slack refuses a list, so that backend retries without end and nothing answers on Slack.",
                    out,
                )
                self.assertIn(
                    "INFO: The gateway serves one Slack workspace: set SLACK_BOT_TOKEN to one workspace's "
                    "bot token (xoxb-...) in install.env and run again, or turn Slack off (SLACK_ENABLED=false).",
                    out,
                )
                self.assertNotIn("secretpart", out)

    def test_a_list_of_bot_tokens_through_flags_names_the_token_flag(self):
        # There is no mode to switch to: the remedy is one token or Slack off.
        proc = self._run(token="xoxb-1-secretpart,xoxb-2-secretpart", flags=True)
        out = proc.stdout + proc.stderr
        self.assertIn("rc=1", proc.stdout, out)
        self.assertIn(
            "INFO: The gateway serves one Slack workspace: set SLACK_BOT_TOKEN to one workspace's "
            "bot token (xoxb-...) in install.env or --slack-bot-token and run again, or turn Slack off (SLACK_ENABLED=false).",
            out,
        )
        self.assertNotIn("PLATFORM_AGENT_MODE=today", out)

    def test_one_bot_token_or_none_passes(self):
        for token in (self._TOKEN, f" {self._TOKEN} ", ""):
            with self.subTest(token=token.replace("secretpart", "*")):
                self._passes(token=token)

    def test_one_token_with_a_stray_separator_is_refused(self):
        # The legacy broker drops the empty piece; the gateway takes the
        # value whole, and Slack refuses it.
        for token in (f"{self._TOKEN},", f",{self._TOKEN}", f"{self._TOKEN},,", f"{self._TOKEN} ,"):
            with self.subTest(token=token.replace("secretpart", "*")):
                proc = self._run(token=token)
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                self.assertIn("SLACK_BOT_TOKEN holds one token with a comma or space left in it.", proc.stdout)
                self.assertNotIn("secretpart", proc.stdout + proc.stderr)

    # ── the three together, and when none applies ──

    def test_every_failing_setting_is_reported_in_one_run(self):
        proc = self._run(allowlist="alice@example.com", home="D0DM", token="a,b")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        for said in ("look like emails: alice@example.com.", "SLACK_HOME_CHANNEL is 'D0DM'", "SLACK_BOT_TOKEN holds 2 tokens"):
            self.assertIn(said, proc.stdout)

    def test_warn_mode_names_every_setting_and_refuses_nothing(self):
        # upgrade.sh --plan and install.sh --dry-run apply nothing, so they
        # warn the way the scope check does.
        args = " ".join(shlex.quote(a) for a in ("true", "false", "alice@example.com", "D0DM", "a,b", "", "warn"))
        script = (
            'print_info() { echo "INFO: $*"; }\nprint_success() { :; }\n'
            'print_warning() { echo "WARN: $*"; }\nprint_error() { echo "ERROR: $*"; }\n'
            f'rc=0; refuse_slack_gateway_settings {args} || rc=$?; echo "rc=$rc"\n'
        )
        proc = _INSTALLER_WORKER.run(script)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("ERROR:", proc.stdout)
        for said in (
            "WARN: An applying run would be refused: SLACK_ALLOWED_USERS holds entries that look like emails: alice@example.com.",
            "WARN: An applying run would be refused: SLACK_HOME_CHANNEL is 'D0DM'",
            "WARN: An applying run would be refused: SLACK_BOT_TOKEN holds 2 tokens",
        ):
            self.assertIn(said, proc.stdout)

    def test_nothing_is_refused_unless_slack_moves_to_the_gateway(self):
        bad = dict(allowlist="alice@example.com", home="D0DM", token="xoxb-a,xoxb-b")
        for gate in (
            dict(slack="false"),
            dict(slack=""),
            dict(slack="no"),
        ):
            with self.subTest(**gate):
                self._passes(**{**bad, **gate})

    def test_google_chat_beside_slack_does_not_lift_the_refusal(self):
        # Both platforms share the gateway, so Slack's settings still reach it.
        bad = dict(allowlist="alice@example.com", home="D0DM", token="xoxb-a,xoxb-b")
        for chat in ("true", "True"):
            with self.subTest(chat=chat):
                proc = self._run(**bad, chat=chat)
                self.assertIn("rc=1", proc.stdout, proc.stderr)
                for said in ("SLACK_ALLOWED_USERS holds entries that look like emails",
                             "SLACK_HOME_CHANNEL is 'D0DM'", "SLACK_BOT_TOKEN holds 2 tokens"):
                    self.assertIn(said, proc.stdout)


class SlackHomeChannelRuleMatchesTheGatewayTest(unittest.TestCase):
    """The installer refuses a next switch whose SLACK_HOME_CHANNEL the A2A
    gateway would not arm on (#2812). Its regex copies the gateway's
    slackIsHomeChannelID, which is lib.SlackIsHomeChannelID, and the
    operator's a2aSlackHomeChannel; this keeps the copy from drifting in
    either direction (docs/README.md lists the rule's three homes)."""

    def _rule(self, path, func, var, min_const):
        """The (prefix letters, minimum length) a Go copy of the rule holds,
        read out of its source, with the alphabet of the rest pinned as
        both copies spell it."""
        go = (_REPO_ROOT / path).read_text()
        min_len = re.search(rf"^\s*{min_const}\s*=\s*(\d+)\s*$", go, re.MULTILINE)
        self.assertIsNotNone(min_len, f"{min_const} not found in {path}")
        body = re.search(rf"func {func}\(.*?\n\}}\n", go, re.DOTALL)
        self.assertIsNotNone(body, f"{func} not found in {path}")
        letters = sorted(set(re.findall(rf"{re.escape(var)}\[0\] != '([A-Z])'", body.group(0))))
        self.assertTrue(letters, f"no prefix letters read from {func}")
        # The whole condition line, so a clause added on either side fails.
        self.assertIn("\n\t\tif (r < 'A' || r > 'Z') && (r < '0' || r > '9') {\n", body.group(0))
        return "".join(letters), int(min_len.group(1))

    def test_the_regex_is_the_gateways_rule_and_the_operators(self):
        shell = (_REPO_ROOT / "scripts/installer/installer_common.sh").read_text()
        regex = re.search(r"^readonly SLACK_HOME_CHANNEL_ID_RE='([^']+)'$", shell, re.MULTILINE)
        self.assertIsNotNone(regex, "SLACK_HOME_CHANNEL_ID_RE not found")
        # The gateway's check is the shared one, which holds the rule.
        self.assertIn("func slackIsHomeChannelID(id string) bool { return lib.SlackIsHomeChannelID(id) }\n",
                      (_REPO_ROOT / "a2a/gateway/slack.go").read_text())
        gateway = self._rule("a2a/lib/schedule_destinations.go", "SlackIsHomeChannelID", "id", "slackMinChannelIDLen")
        operator = self._rule("k8s-operator/internal/controller/platformagent_a2a_manifests.go",
                              "slackChannelID", "home", "a2aSlackMinChannelIDLen")
        self.assertEqual(gateway, operator, "the gateway's and the operator's rules differ")
        letters, min_len = gateway
        self.assertEqual(regex.group(1), f"^[{letters}][A-Z0-9]{{{min_len - 1},}}$")


class GchatHomeChannelRuleMatchesTheGatewayTest(unittest.TestCase):
    """The Google Chat checklist names a GOOGLE_CHAT_HOME_CHANNEL the A2A
    gateway would not arm its notify route on. The installer's check copies
    the gateway's gchatIsSpaceName, which is lib.GchatIsSpaceName, and the
    operator's a2aGchatHomeSpace; this keeps the copy from drifting
    (docs/README.md lists the rule's three homes)."""

    def test_the_rule_is_the_gateways_and_the_operators(self):
        # The gateway's check is the shared one, which holds the rule.
        self.assertIn("func gchatIsSpaceName(s string) bool { return lib.GchatIsSpaceName(s) }\n",
                      (_REPO_ROOT / "a2a/gateway/gchat.go").read_text())
        gateway = (_REPO_ROOT / "a2a/lib/schedule_destinations.go").read_text()
        self.assertRegex(gateway, r'\n\tgchatSpacesPrefix\s*=\s*"spaces/"\n')
        self.assertRegex(gateway, r'\n\tgchatNameSep\s*=\s*"/"\n')
        self.assertIn("func GchatIsSpaceName(s string) bool {\n"
                      "\tid, found := strings.CutPrefix(s, gchatSpacesPrefix)\n"
                      "\treturn found && id != \"\" && !strings.Contains(id, gchatNameSep)\n}\n", gateway)
        operator = (_REPO_ROOT / "k8s-operator/internal/controller/platformagent_a2a_manifests.go").read_text()
        self.assertRegex(operator, r'\n\ta2aGchatSpacePrefix\s*=\s*"spaces/"\n')
        self.assertIn("\treturn gchatSpaceName(agent.Spec.Integration.GoogleChat.HomeChannel)\n", operator)
        self.assertIn("\thome := strings.TrimSpace(s)\n"
                      "\tid, ok := strings.CutPrefix(home, a2aGchatSpacePrefix)\n"
                      "\tif !ok || id == \"\" || strings.Contains(id, \"/\") {\n", operator)
        shell = (_REPO_ROOT / "scripts/installer/installer_common.sh").read_text()
        self.assertRegex(shell, r'(?m)^readonly GCHAT_SPACE_PREFIX="spaces/"$')
        cases = {"spaces/AAA": "", "  spaces/AAA ": "", "": "", "AAA": "AAA", "spaces/": "spaces/",
                 "spaces/AAA/threads/B": "spaces/AAA/threads/B", " Spaces/AAA": "Spaces/AAA",
                 # strings.TrimSpace strips Unicode spaces too, so the operator
                 # and the gateway take these as spaces/AAA.
                 "\u00a0spaces/AAA\u3000": "", "\u0085spaces/AAA\u2009\t": "",
                 "spaces/A\u00a0A": ""}
        script = "".join(f'printf "[%s]\\n" "$(gchat_home_channel_not_a_space_name {shlex.quote(v)})"\n'
                         for v in cases)
        proc = _INSTALLER_WORKER.run(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [f"[{v}]" for v in cases.values()])


class GatewayHomeChannelUnsetWarningTest(unittest.TestCase):
    """warn_gateway_home_channel_unset (#3320). The A2A gateway makes the
    proactive posts and arms them only on a home channel,
    so a chat backend the gateway holds with none refuses and keeps every
    alert for a digest while conversations keep working. The front doors warn, never refuse, and the
    closing summary says it again. The backends follow the operator's
    a2aChatArmed / a2aSlackArmed: with both on, each needs its own home."""

    def _run(self, slack="true", chat="false", slack_home="", chat_home="", flags=False, summary=False):
        args = " ".join(shlex.quote(a) for a in (slack, chat, slack_home, chat_home) + (("flags",) if flags else ()))
        script = (
            'print_info() { echo "INFO: $*"; }\n'
            'print_warning() { echo "WARN: $*"; }\n'
            'print_error() { echo "ERROR: $*"; }\n'
            f'rc=0; warn_gateway_home_channel_unset {args} || rc=$?; echo "rc=$rc key=$GATEWAY_HOME_CHANNEL_UNSET_KEY"\n'
            + (f'print_gateway_home_channel_unset_summary {"flags" if flags else ""}\n' if summary else "")
        )
        return _INSTALLER_WORKER.run(script)

    def test_slack_without_a_home_channel_warns_and_names_the_key(self):
        proc = self._run()
        self.assertIn("rc=0 key=SLACK_HOME_CHANNEL", proc.stdout, proc.stderr)
        self.assertIn("WARN: SLACK_HOME_CHANNEL is empty", proc.stdout)
        self.assertIn("keeps them for one digest", proc.stdout)
        self.assertIn("HomeChannelUnset", proc.stdout)
        self.assertIn("INFO: Set SLACK_HOME_CHANNEL to a channel id", proc.stdout)
        self.assertIn("slack-app/#home-channel", proc.stdout)

    def test_chat_without_a_home_channel_names_the_chat_key(self):
        proc = self._run(slack="false", chat="true")
        self.assertIn("rc=0 key=GOOGLE_CHAT_HOME_CHANNEL", proc.stdout, proc.stderr)
        self.assertIn("INFO: Set GOOGLE_CHAT_HOME_CHANNEL to a space name", proc.stdout)
        # As for Slack: the learn is offered beside the key.
        self.assertIn("under homeChannelPolicy auto (the default), mention the agent once, top-level, in the named space you want", proc.stdout)

    def test_both_platforms_share_the_gateway(self):
        # Each backend needs its own home; with both unset both keys are named, Chat first.
        self.assertIn("rc=0 key=GOOGLE_CHAT_HOME_CHANNEL\n", self._run(chat="true", slack_home="C0123ABCD").stdout)
        self.assertIn("rc=0 key=SLACK_HOME_CHANNEL\n", self._run(chat="true", chat_home="spaces/AAA").stdout)
        self.assertEqual(self._run(chat="true", chat_home="spaces/AAA", slack_home="C0123ABCD").stdout, "rc=0 key=\n")
        proc = self._run(chat="true", flags=True, summary=True)
        out = proc.stdout
        self.assertIn("rc=0 key=GOOGLE_CHAT_HOME_CHANNEL\nSLACK_HOME_CHANNEL\n", out, proc.stderr)
        self.assertLess(out.index("WARN: GOOGLE_CHAT_HOME_CHANNEL is empty"), out.index("WARN: SLACK_HOME_CHANNEL is empty"))
        self.assertIn("INFO: Set GOOGLE_CHAT_HOME_CHANNEL to a space name", out)
        self.assertIn("INFO: Set SLACK_HOME_CHANNEL to a channel id", out)
        # The summary repeats both, in the same order, and ends on Slack's remedy.
        lines = [l for l in out.splitlines() if l]
        self.assertEqual(sum(l.startswith("WARN: No home channel:") for l in lines), 2, out)
        self.assertTrue(lines[-1].startswith("INFO: Set SLACK_HOME_CHANNEL"), out)

    def test_with_one_home_the_other_platforms_posts_go_there(self):
        # Home posts go to every platform with a home channel, so with one set
        # the other's posts are not kept; the summary says the same.
        for kw, there in (({"chat": "true", "slack_home": "C0123ABCD"}, "Slack's home channel"),
                          ({"chat": "true", "chat_home": "spaces/AAA"}, "Google Chat's home channel")):
            with self.subTest(**kw):
                out = self._run(summary=True, **kw).stdout
                self.assertEqual(out.count(f"go to {there} meanwhile"), 2, out)
                self.assertNotIn("keeps them for one digest", out)
        both_unset = self._run(chat="true").stdout
        self.assertEqual(both_unset.count("keeps them for one digest"), 2, both_unset)
        self.assertNotIn("meanwhile", both_unset)

    def test_a_chat_home_that_is_not_a_space_name_is_no_home(self):
        # The gateway arms no Chat route for it, so Slack's posts are kept,
        # as the operator's HomeChannelUnset condition says.
        for chat_home in ("AAAA", "spaces/AAA/threads/T"):
            with self.subTest(chat_home=chat_home):
                out = self._run(chat="true", chat_home=chat_home).stdout
                self.assertIn("WARN: SLACK_HOME_CHANNEL is empty", out)
                self.assertIn("keeps them for one digest", out)
                self.assertNotIn("meanwhile", out)

    def test_a_slack_home_that_is_not_a_channel_id_is_no_home(self):
        # The operator's slackChannelID arms no Slack route for it, so Google
        # Chat's posts are kept for the digest, not sent to Slack.
        for slack_home in ("#general", "D0123ABCD", "c0123abcd"):
            with self.subTest(slack_home=slack_home):
                out = self._run(chat="true", slack_home=slack_home, summary=True).stdout
                self.assertIn("rc=0 key=GOOGLE_CHAT_HOME_CHANNEL\n", out)
                self.assertEqual(out.count("keeps them for one digest"), 2, out)
                self.assertNotIn("meanwhile", out)

    def test_the_message_names_no_hermes_fallback(self):
        for kw in ({}, {"slack": "false", "chat": "true"}, {"chat": "true"}):
            with self.subTest(**kw):
                out = self._run(**kw).stdout
                self.assertIn("keeps them for one digest", out)
                self.assertNotIn("Hermes", out)

    def test_flags_name_the_flag(self):
        self.assertIn("install.env or --slack-home-channel", self._run(flags=True).stdout)
        self.assertIn("install.env or --google-chat-home-channel", self._run(slack="false", chat="true", flags=True).stdout)

    def test_silent_when_nothing_is_dropped(self):
        for kw in ({"slack_home": "C0123ABCD"},
                   {"slack": "false"}, {"slack": "false", "chat": "true", "chat_home": "spaces/AAA"}):
            with self.subTest(**kw):
                self.assertEqual(self._run(**kw).stdout, "rc=0 key=\n")

    def test_a_blank_home_channel_counts_as_unset(self):
        self.assertIn("key=SLACK_HOME_CHANNEL", self._run(slack_home="   ").stdout)

    def test_a_home_channel_of_unicode_space_counts_as_unset(self):
        # The operator trims with strings.TrimSpace, which strips these too,
        # and sets HomeChannelUnset; the checklist trims the same way. In the
        # C locale [[:space:]] matches none of them, and glibc's UTF-8 locales
        # leave U+00A0 out, so the result must not depend on the locale.
        for locale in ("C", "en_US.UTF-8"):
            for args, key in (('false true "" "\u00a0"', "GOOGLE_CHAT_HOME_CHANNEL"),
                              ('true false "\u3000\u202f" ""', "SLACK_HOME_CHANNEL")):
                with self.subTest(locale=locale, key=key):
                    proc = _INSTALLER_WORKER.run(
                        f'export LC_ALL={locale}; echo "key=$(gateway_home_channel_unset_key {args})"'
                    )
                    self.assertIn(f"key={key}", proc.stdout, proc.stderr)

    def test_the_summary_repeats_it_last(self):
        proc = self._run(summary=True)
        lines = [l for l in proc.stdout.splitlines() if l]
        self.assertTrue(lines[-2].startswith("WARN: No home channel: proactive posts are not delivered there yet."), proc.stdout)
        self.assertTrue(lines[-1].startswith("INFO: Set SLACK_HOME_CHANNEL"), proc.stdout)
        self.assertEqual(self._run(slack_home="C0123ABCD", summary=True).stdout, "rc=0 key=\n")


class SourcedFromAFunctionTest(unittest.TestCase):
    """The library is sourced from inside a function by every front door, so
    its top level runs in that function's scope. On bash 3.2 (macOS's
    /bin/bash) a `readonly -a` there is local to the function, as a `declare`
    is on every bash, and the array is gone by the time trim_go_space reads
    it: install.sh stopped on `GO_TRIMSPACE_CHARS[@]: unbound variable`
    (#3837). bash 4.4 and 5.x keep a `readonly -a` global there, so the
    behavioural test sees the defect only on a bash 3.2 host; the shape test
    is the guard on every bash."""

    _SOURCED_FILES = sorted((_REPO_ROOT / "scripts" / "installer").glob("*.sh"))
    # A top-level `declare`/`typeset`, or a `readonly` with an array flag, in a
    # file sourced from a function. `local` is never legal at top level, and
    # the function bodies are indented, so the anchor at column 0 is the
    # top level.
    _FUNCTION_SCOPED_DECLARATION = re.compile(
        r"^(?:(?:declare|typeset)\b.*|readonly\s+(?:-\w+\s+)*-\w*[aA]\w*\b.*)$", re.MULTILINE)

    def test_no_sourced_file_declares_at_top_level(self):
        self.assertIn(_INSTALLER_COMMON, self._SOURCED_FILES)
        for path in self._SOURCED_FILES:
            with self.subTest(file=path.name):
                hits = self._FUNCTION_SCOPED_DECLARATION.findall(path.read_text())
                self.assertEqual(hits, [], f"{path.name}: assign the value, then `readonly NAME` on its own line")

    def test_trim_go_space_runs_after_a_function_sourced_the_library(self):
        body = (
            _PRINT_STUBS
            + f'load() {{ source "{_INSTALLER_COMMON}"; }}\nload\nset -u\n'
            + 'printf "n=%s [%s] [%s]\\n" "${#GO_TRIMSPACE_CHARS[@]}" "$(trim_go_space $\'\\xc2\\xa0C0HOME \')" '
            '"$(slack_home_channel_not_an_id $\' D0DM\\xe3\\x80\\x80\')"\n'
        )
        for bash in _bashes_here():
            with self.subTest(bash=bash):
                proc = subprocess.run([bash, "-c", body], capture_output=True, text=True,
                                      env=get_isolated_test_env(), cwd=str(_REPO_ROOT))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("n=25 [C0HOME] [D0DM]", proc.stdout, proc.stderr)


class SlackHomeChannelPolicyTest(unittest.TestCase):
    """SLACK_HOME_CHANNEL_POLICY renders spec.integration.slack.homeChannelPolicy,
    whose CRD enum is exact (auto, manual; absent reads as auto). The generator
    refuses any other spelling before a file is written, so every route to
    Terraform (install.sh's run, --dry-run, the Day-2 menu, upgrade.sh --plan and
    apply) stops with the key named rather than inside `terraform plan`."""

    _run = InstallerCommonTest._run

    def _check(self, value, flags=""):
        return self._run(f'require_slack_home_channel_policy {shlex.quote(value)} {flags}; echo "rc=$?"')

    def test_the_three_accepted_values_pass_silently(self):
        for value in ("", "auto", "manual"):
            with self.subTest(value=value):
                proc = self._check(value)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertNotIn("SLACK_HOME_CHANNEL_POLICY", proc.stdout + proc.stderr)

    def test_any_other_spelling_is_refused_as_the_crd_would(self):
        # Exact, as the API server is: no trim, no case folding.
        for value in ("Auto", " auto", "manual ", "MANUAL", "sometimes"):
            with self.subTest(value=value):
                proc = self._check(value)
                out = proc.stdout + proc.stderr
                self.assertIn("rc=1", proc.stdout, out)
                self.assertIn(f"SLACK_HOME_CHANNEL_POLICY is '{value}', which is not auto or manual (empty means auto)", out)
                self.assertIn("spec.integration.slack.homeChannelPolicy", out)
                self.assertIn("Set it in install.env and run again", out)
                self.assertNotIn("--slack-home-channel-policy", out)

    def test_the_remedy_names_the_flag_when_install_sh_can_set_it(self):
        proc = self._check("sometimes", "flags")
        self.assertIn("Set it in install.env or --slack-home-channel-policy and run again", proc.stdout + proc.stderr)

    def _tfvars(self, env):
        with tempfile.TemporaryDirectory() as out_dir:
            dest = pathlib.Path(out_dir) / "terraform.tfvars"
            proc = self._run(
                f'write_tfvars_from_state "{dest}"; echo "rc=$?"',
                env={"API_SERVER_KEY": "k", **env},
                describe_stub=_autopilot_describe_stub(),
            )
            return proc, (dest.read_text() if dest.exists() else None)

    def test_the_generator_renders_the_policy_beside_the_other_slack_keys(self):
        for value in ("", "auto", "manual"):
            with self.subTest(value=value):
                proc, content = self._tfvars({"SLACK_HOME_CHANNEL_POLICY": value})
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertIn(f'slack_home_channel_name = ""\nslack_home_channel_policy = "{value}"\n', content)

    def test_the_generator_refuses_a_policy_outside_the_enum_with_no_file_written(self):
        proc, content = self._tfvars({"SLACK_HOME_CHANNEL_POLICY": "sometimes"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("SLACK_HOME_CHANNEL_POLICY is 'sometimes'", proc.stdout + proc.stderr)
        self.assertIsNone(content, "the file must be left untouched")

class GoogleChatHomeChannelPolicyTest(unittest.TestCase):
    """GOOGLE_CHAT_HOME_CHANNEL_POLICY renders
    spec.integration.googleChat.homeChannelPolicy on SLACK_HOME_CHANNEL_POLICY's
    terms: the same exact enum, refused by the generator before a file is
    written."""

    _run = InstallerCommonTest._run
    _tfvars = SlackHomeChannelPolicyTest._tfvars

    def _check(self, value, flags=""):
        return self._run(f'require_google_chat_home_channel_policy {shlex.quote(value)} {flags}; echo "rc=$?"')

    def test_the_three_accepted_values_pass_silently(self):
        for value in ("", "auto", "manual"):
            with self.subTest(value=value):
                proc = self._check(value)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertNotIn("GOOGLE_CHAT_HOME_CHANNEL_POLICY", proc.stdout + proc.stderr)

    def test_any_other_spelling_is_refused_as_the_crd_would(self):
        for value in ("Auto", " auto", "manual ", "MANUAL", "sometimes"):
            with self.subTest(value=value):
                proc = self._check(value)
                out = proc.stdout + proc.stderr
                self.assertIn("rc=1", proc.stdout, out)
                self.assertIn(f"GOOGLE_CHAT_HOME_CHANNEL_POLICY is '{value}', which is not auto or manual (empty means auto)", out)
                self.assertIn("spec.integration.googleChat.homeChannelPolicy", out)
                self.assertIn("Set it in install.env and run again", out)
                self.assertNotIn("--google-chat-home-channel-policy", out)

    def test_the_remedy_names_the_flag_when_install_sh_can_set_it(self):
        proc = self._check("sometimes", "flags")
        self.assertIn("Set it in install.env or --google-chat-home-channel-policy and run again", proc.stdout + proc.stderr)

    def test_the_generator_renders_the_policy_beside_the_chat_home_channel(self):
        for value in ("", "auto", "manual"):
            with self.subTest(value=value):
                proc, content = self._tfvars({"GOOGLE_CHAT_HOME_CHANNEL_POLICY": value})
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertIn(f'google_chat_home_channel  = ""\ngoogle_chat_home_channel_policy = "{value}"\n', content)

    def test_the_generator_refuses_a_policy_outside_the_enum_with_no_file_written(self):
        proc, content = self._tfvars({"GOOGLE_CHAT_HOME_CHANNEL_POLICY": "sometimes"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("GOOGLE_CHAT_HOME_CHANNEL_POLICY is 'sometimes'", proc.stdout + proc.stderr)
        self.assertIsNone(content, "the file must be left untouched")


# ── print_footprint_summary: the step 11 footprint and modeled-cost block ───

_FOOTPRINT_TFVARS = """# generated
platform_agent_storage_size = "200Gi"
enable_github_minter = true
hermes_dashboard_enabled = false
web_console_enabled      = true   # trailing comment
memory_provider          = "kube_agents_memory"
cluster_mode = "autopilot"
namespace    = "agents-ns"
"""
_MAIN_TF = _REPO_ROOT / "terraform" / "examples" / "full-install" / "main.tf"
_FOOTPRINT_PROFILES = _REPO_ROOT / "tests" / "data" / "footprint_profiles.json"

# The `--set` each tfvars key becomes, as terraform/examples/full-install/main.tf
# maps them onto the chart.
_FOOTPRINT_EXPECTED_SETS = [
    "--set platformAgent.storage.size=200Gi",
    "--set platformAgent.harness.memory.provider=kube_agents_memory",
    "--set platformAgent.harness.hermes.dashboardEnabled=false",
    "--set webConsole.enabled=true",
    "--set githubMinter.enabled=true",
]

# The chart keys kube-agents.quotaRequirements take
# their figures from and the composition can set from a tfvar: a `var.` the composition
# puts under one of these, or under a `resources` subtree of a summed workload, has to
# be a line in FOOTPRINT_TFVARS_VALUE_MAP, or the installer's figure drifts from the
# notes' while every test stays green.
_FOOTPRINT_READ_KEYS = {
    "operator.enabled", "operator.replicaCount",
    "litellm.enabled", "litellm.replicaCount",
    "hindsight.enabled", "hindsight.postgresql.storage",
    "githubMinter.enabled", "githubMinter.replicaCount",
    "webConsole.enabled",
    "platformAgent.enabled", "platformAgent.cleanupHook.enabled",
    "platformAgent.storage.size",
    "platformAgent.deployment.sizingProfile",
    "platformAgent.harness.memory.provider",
    "platformAgent.harness.hermes.dashboardEnabled",
    "platformAgent.deployment.availability.replicas",
}
_FOOTPRINT_READ_SUBTREES = (
    "operator.resources", "litellm.resources", "githubMinter.resources", "webConsole.resources",
    "hindsight.api.resources", "hindsight.postgresql.resources",
    "platformAgent.deployment.credentialProxy.resources",
    "platformAgent.deployment.kubeProxy.resources",
    "platformAgent.deployment.agentAPIAuth.resources",
    "platformAgent.harness.experimental.shellSandbox.resources",
)
_HCL_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_HCL_TOKEN = re.compile(
    r'"[^"\\]*(?:\\.[^"\\]*)*"|#[^\n]*|\b(' + _HCL_IDENT + r')\s*=(?![=>])'
    r"|\bmerge\(|\bvar\.(" + _HCL_IDENT + r")"
    r"|\b((?:local|module|data|each)\." + _HCL_IDENT + r"(?:\." + _HCL_IDENT + r")*)|[{}()\[\]]"
)
# A `{` that opens a `for` comprehension is an expression, not an object literal.
_HCL_FOR_AHEAD = re.compile(r"\s*for\b")
# A `${` that is not the `$${` escape: the string is a template, not a literal.
_HCL_INTERPOLATION = re.compile(r"(?<!\$)\$\{")


def _hcl_chart_vars(src, pos=0):
    """Every (chart key, reference) pair the HCL object opening at src[pos] assigns.

    The reference is the bare tfvar name for `var.x`; for anything else the walker cannot
    follow to a tfvar it is the text itself, so a caller can tell the two apart with
    `_HCL_IDENT`: a `local.x`, `module.x.y`, `data.x.y` or `each.x` chain, or a string
    carrying an interpolation (`"${var.x}"`, `"${local.p}-suffix"`; the `$${` escape is a
    literal). The map test fails on one under a footprint key rather than resolving it,
    because a local or a template can be anything.

    Walks the object with a stack of enclosing keys: `key = {` and `key = merge(` push the
    key, `(`, `[` and a `{ for` comprehension push an anonymous frame, and a reference
    anywhere in the right-hand side of `leaf =` records the path: right after the `=`, or
    inside anonymous frames under it (`leaf = try(var.x, false)`, `leaf = [for r in var.x : ...]`,
    `leaf = { for k in var.x : k => ... }`), never past a named one.
    A closer ends the leaves inside and at the frame it closes, and the next `key =` at a
    depth ends the leaf there, so a `var.x` that follows a block (the condition in
    `}, var.x ? {} : {`) has no leaf and is skipped: it decides whether a block renders,
    and the block's own assignments record what it sets.
    """
    stack, closers, pairs, leaf_at = [], [], set(), {}
    while True:
        m = _HCL_TOKEN.search(src, pos)
        assert m is not None, "unterminated values block"
        tok, pos = m.group(0), m.end()
        if tok.startswith("#") or (tok.startswith('"') and not _HCL_INTERPOLATION.search(tok)):
            continue
        depth = len(stack)
        if m.group(1):
            leaf_at[depth] = m.group(1)
            continue
        if tok in ("merge(", "{", "(", "["):
            named = tok == "merge(" or (tok == "{" and not _HCL_FOR_AHEAD.match(src, pos))
            stack.append(leaf_at.get(depth) if named else None)
            closers.append("}" if tok == "{" else ")" if tok.endswith("(") else "]")
            continue
        if tok in "})]":
            closers.pop()
            stack.pop()
            if not closers:
                return pairs
            leaf_at = {d: k for d, k in leaf_at.items() if d < len(stack)}
            continue
        ref = m.group(2) or m.group(3) or tok
        while depth not in leaf_at and depth > 0 and stack[depth - 1] is None:
            depth -= 1
        if depth in leaf_at:
            pairs.add((".".join([*(k for k in stack[:depth] if k), leaf_at[depth]]), ref))


def _composition_chart_vars():
    """Every (chart key, tfvar) the kube_agents release's first values document assigns.

    The documents are local.kube_agents_helm_values, which the release and the
    kube_agents_helm_values output both read."""
    src = _MAIN_TF.read_text()
    opener = "kube_agents_helm_values = [yamlencode("
    return _hcl_chart_vars(src, src.index(opener) + len(opener))


def _footprint_value_map():
    """FOOTPRINT_TFVARS_VALUE_MAP as installer_common.sh declares it: {tfvar: chart key}."""
    text = _INSTALLER_COMMON.read_text()
    match = re.search(r'readonly FOOTPRINT_TFVARS_VALUE_MAP="([^"]*)"', text)
    assert match, "FOOTPRINT_TFVARS_VALUE_MAP not declared"
    return dict(line.split("=", 1) for line in match.group(1).splitlines() if line)

# A helm that answers `template` with the probe ConfigMap's shape, the arguments it
# was given as the summary's one line, so the test reads the --set mapping and the
# block-scalar extraction off the helper's stdout.
_ECHO_HELM = (
    "#!/usr/bin/env bash\n"
    "printf 'apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: footprint-summary\\n'\n"
    "printf 'data:\\n  summary: |\\n    args: %s\\n    second line\\n' \"$*\"\n"
)

_FOOTPRINT_LABEL = "(modeled from us-central1 list prices, excluding LLM tokens)"
# The resource kube-agents.gkeAutopilot probes; the installer tells its render the cluster
# serves it unless the tfvars say standard, and the notes' parity render here does the same.
_AUTOPILOT_API = "auto.gke.io/v1/AllowlistedWorkload"
_NOTES_SETS = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--set", "platformAgent.storage.size=200Gi",
    "--set", "platformAgent.harness.memory.provider=kube_agents_memory",
    "--set", "platformAgent.harness.hermes.dashboardEnabled=false",
    "--set", "githubMinter.enabled=true",
    "--set", "githubMinter.org=foo",
    "--set", "githubMinter.repo=bar",
    "--set", "platformAgent.integration.github.gitRepo=foo/bar",
    "--set", "platformAgent.integration.github.org=foo",
    "--set", "webConsole.enabled=true",
]


class CompositionChartVarsWalkerTest(unittest.TestCase):
    """The HCL walker the map-completeness test rests on, over the shapes main.tf uses."""

    def test_a_var_inside_a_function_or_a_for_expression_is_credited_to_its_leaf(self):
        src = """{
          a = try(var.x, false)
          b = coalesce(var.y, "50Gi")
          c = [for r in var.z.rules : { for k, v in r : k => v if v != null }]
          d = [{ e = local.n }, var.w]
          e = { for k in var.v : k => k }
          f = {
            for k, v in var.u : k => v
          }
        }"""
        self.assertEqual(
            _hcl_chart_vars(src),
            {("a", "x"), ("b", "y"), ("c", "z"), ("d", "w"), ("e", "local.n"), ("e", "v"), ("f", "u")},
        )

    def test_a_local_a_module_output_or_a_template_string_is_recorded_as_itself(self):
        # The shapes the walker cannot follow to a tfvar: recorded verbatim, so the map
        # test fails on one under a footprint key instead of staying green.
        src = """{
          a = local.n
          b = { size = "${var.x}" }
          c = "${local.p}-suffix"
          d = module.m.out
          e = "$${literal}"
          f = each.value.g
          g = var.y
        }"""
        self.assertEqual(
            _hcl_chart_vars(src),
            {
                ("a", "local.n"), ("b.size", '"${var.x}"'), ("c", '"${local.p}-suffix"'),
                ("d", "module.m.out"), ("f", "each.value.g"), ("g", "y"),
            },
        )
        self.assertEqual([ref for _, ref in _hcl_chart_vars(src) if re.fullmatch(_HCL_IDENT, ref)], ["y"])

    def test_a_var_in_a_condition_after_a_block_is_not_credited_to_the_previous_leaf(self):
        # main.tf's shape: a leaf set from a local, then a merge() argument gated on a var.
        src = """{
          root = merge({
            integration = local.integration
          }, var.size == local.default_size ? {} : {
            storage = { size = var.size }
          }, var.mode == "today" ? {} : {
            mode = var.mode
          })
        }"""
        self.assertEqual(
            _hcl_chart_vars(src),
            {("root.integration", "local.integration"), ("root.storage.size", "size"), ("root.mode", "mode")},
        )

    def test_nested_blocks_and_bare_vars_record_the_full_path(self):
        src = """{
          a = {
            b = { c = var.x }
            d = var.y ? { e = 1 } : {}
            f = local.g
          }
          h = var.z
        }"""
        self.assertEqual(_hcl_chart_vars(src), {("a.b.c", "x"), ("a.d", "y"), ("a.f", "local.g"), ("h", "z")})


class FootprintSummaryTest(unittest.TestCase):
    def _run(self, script, helm_script=None, tfvars=_FOOTPRINT_TFVARS, without_helm=False):
        """Source installer_common.sh and run `script` with a tfvars file at $TFVARS.

        `helm_script` stubs `helm` (as a bash function for `#!/usr/bin/env bash`
        stubs, or first on PATH otherwise); `without_helm` runs on a PATH of the
        essential tools only, where no helm exists. Otherwise the real helm
        answers.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tfvars_path = pathlib.Path(tmp) / "terraform.tfvars"
            tfvars_path.write_text(tfvars)
            helm_fn = ""
            if without_helm:
                bin_dir = create_minimal_tools_bin(tmp)
                env = get_isolated_test_env(overrides={"TFVARS": str(tfvars_path)})
                env["PATH"] = str(bin_dir)
            elif helm_script and helm_script.startswith(_ENV_BASH_SHEBANG):
                helm_fn = _bash_stub_function("helm", helm_script)
                env = get_isolated_test_env(overrides={"TFVARS": str(tfvars_path)})
            else:
                bin_dir = pathlib.Path(tmp) / "bin"
                bin_dir.mkdir()
                if helm_script:
                    helm = bin_dir / "helm"
                    helm.write_text(_stub_executable_text(helm_script))
                    helm.chmod(helm.stat().st_mode | stat.S_IEXEC)
                env = get_isolated_test_env(overrides={"TFVARS": str(tfvars_path)}, bin_dir=str(bin_dir))
            body = (
                f'set -u\n{_PRINT_STUBS}\nprint_warning() {{ echo "WARN: $*"; }}\n'
                f'print_info() {{ echo "INFO: $*"; }}\n{helm_fn}{script}'
            )
            return _INSTALLER_WORKER.run(body, env=env)

    def test_tfvars_scalar_reads_the_generator_shapes(self):
        proc = self._run(
            'for k in platform_agent_storage_size enable_github_minter hermes_dashboard_enabled '
            'web_console_enabled memory_provider absent_key; do '
            'printf "%s=[%s]\\n" "$k" "$(tfvars_scalar "$TFVARS" "$k")"; done'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("platform_agent_storage_size=[200Gi]", proc.stdout)
        self.assertIn("enable_github_minter=[true]", proc.stdout)
        self.assertIn("hermes_dashboard_enabled=[false]", proc.stdout)
        self.assertIn("web_console_enabled=[true]", proc.stdout)
        self.assertIn("memory_provider=[kube_agents_memory]", proc.stdout)
        self.assertIn("absent_key=[]", proc.stdout)

    def test_render_passes_each_tfvars_setting_under_its_chart_key(self):
        proc = self._run(
            f'render_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"', helm_script=_ECHO_HELM
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        args_line = next((line for line in proc.stdout.splitlines() if line.startswith("args: ")), None)
        self.assertIsNotNone(args_line, proc.stdout)
        self.assertTrue(args_line.startswith("args: template footprint-summary "), args_line)
        for item in _FOOTPRINT_EXPECTED_SETS:
            self.assertIn(item, args_line)
        # The tfvars say autopilot: the render is told the cluster serves the resource the
        # chart probes, so the credential proxy is counted at its Autopilot requests.
        self.assertIn(f"--api-versions {_AUTOPILOT_API}", args_line)
        # The block scalar's indent is stripped and nothing but its lines come out.
        self.assertIn("\nsecond line\n", proc.stdout)
        self.assertNotIn("kind: ConfigMap", proc.stdout)

    def test_render_passes_nothing_for_a_key_the_tfvars_lacks(self):
        proc = self._run(
            f'render_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"',
            helm_script=_ECHO_HELM,
            tfvars='platform_agent_storage_size = "80Gi"\n',
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("--set platformAgent.storage.size=80Gi", proc.stdout)
        for item in _FOOTPRINT_EXPECTED_SETS[1:]:
            self.assertNotIn(item.split("=")[0], proc.stdout)

    def test_the_map_carries_every_footprint_key_the_composition_sets_from_a_tfvar(self):
        # Checked against main.tf, the mapping's owner, rather than against a copy of
        # the map: a composition variable that reaches a key the summary reads and is
        # not forwarded makes the installer's figure differ from the notes'.
        pairs = _composition_chart_vars()
        self.assertGreater(len(pairs), 20, pairs)
        value_map = _footprint_value_map()
        footprint_pairs = {
            (key, ref) for key, ref in pairs
            if key in _FOOTPRINT_READ_KEYS or key.startswith(tuple(f"{s}." for s in _FOOTPRINT_READ_SUBTREES))
        }
        self.assertTrue(footprint_pairs)
        # A footprint key set from a local, a module output or a template string is one
        # the walker cannot follow to a tfvar; it fails here rather than passing unseen.
        unfollowed = sorted((key, ref) for key, ref in footprint_pairs if not re.fullmatch(_HCL_IDENT, ref))
        self.assertFalse(
            unfollowed,
            f"main.tf sets footprint keys from something this test cannot follow to a tfvar: {unfollowed}. "
            "Set them from var.<name> and carry the pair in FOOTPRINT_TFVARS_VALUE_MAP, or the installer's "
            "figure drifts from the notes'.",
        )
        for key, var in sorted(footprint_pairs):
            self.assertEqual(value_map.get(var), key, f"main.tf sets {key} from var.{var}; FOOTPRINT_TFVARS_VALUE_MAP must carry {var}={key}")
        for var, key in value_map.items():
            self.assertIn((key, var), pairs, f"the map forwards {var} to {key}, which main.tf does not set from var.{var}")

    def test_a_standard_cluster_is_told_the_rates_price_pods_not_nodes(self):
        standard = _FOOTPRINT_TFVARS.replace('cluster_mode = "autopilot"', 'cluster_mode = "standard"')
        proc = self._run(f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"', helm_script=_ECHO_HELM, tfvars=standard)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("This is a GKE Standard cluster", proc.stdout)
        # The install creates a gVisor pool only when asked; the sentence claims no pool.
        self.assertNotIn("gVisor", proc.stdout)
        # And its render is not told the cluster is Autopilot.
        self.assertNotIn("--api-versions", proc.stdout)
        proc = self._run(f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"', helm_script=_ECHO_HELM)
        self.assertNotIn("GKE Standard cluster", proc.stdout)
        self.assertIn(f"--api-versions {_AUTOPILOT_API}", proc.stdout)

    def test_extra_helm_values_are_named_as_outside_the_figure(self):
        script = f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"'
        caveat = "Chart values set through the composition's extra_helm_values are not in this figure"
        proc = self._run(script, helm_script=_ECHO_HELM)
        self.assertNotIn(caveat, proc.stdout)
        proc = self._run("export TF_VAR_extra_helm_values='{litellm={replicaCount=4}}'\n" + script, helm_script=_ECHO_HELM)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn(caveat, proc.stdout)
        # The apply goes through Terraform, which shows no notes: the hint names the
        # command that prints them, for the namespace the tfvars carry.
        self.assertIn("'helm get notes kube-agents -n agents-ns' prints it", proc.stdout)
        self.assertNotIn("install notes", proc.stdout)
        # Every variables file Terraform auto-loads beside the generated terraform.tfvars.
        for name in ("extra.auto.tfvars", "extra.auto.tfvars.json", "terraform.tfvars.json"):
            proc = self._run(f'touch "$(dirname "$TFVARS")/{name}"\n' + script, helm_script=_ECHO_HELM)
            self.assertIn(caveat, proc.stdout, name)
        proc = self._run('touch "$(dirname "$TFVARS")/notes.json"\n' + script, helm_script=_ECHO_HELM)
        self.assertNotIn(caveat, proc.stdout)
        # Terraform's extra command-line arguments: a -var-file from anywhere on disk in
        # any of the three, or the variable itself; -auto-approve alone, the route
        # lifecycle.sh reads, carries no values and prints no caveat.
        for name in ("TF_CLI_ARGS", "TF_CLI_ARGS_plan", "TF_CLI_ARGS_apply"):
            proc = self._run(f'export {name}="-var-file=$HOME/kube-agents.tfvars"\n' + script, helm_script=_ECHO_HELM)
            self.assertIn(caveat, proc.stdout, name)
        proc = self._run("export TF_CLI_ARGS_apply=\"-input=false -var 'extra_helm_values={litellm={replicaCount=4}}'\"\n" + script, helm_script=_ECHO_HELM)
        self.assertIn(caveat, proc.stdout)
        proc = self._run('export TF_CLI_ARGS_apply="-var=extra_helm_values={}"\n' + script, helm_script=_ECHO_HELM)
        self.assertIn(caveat, proc.stdout)
        proc = self._run('export TF_CLI_ARGS_apply="-auto-approve -input=false"\n' + script, helm_script=_ECHO_HELM)
        self.assertNotIn(caveat, proc.stdout)

    def test_render_fails_naming_the_cause_when_helm_refuses(self):
        proc = self._run(
            f'render_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"',
            helm_script="#!/usr/bin/env bash\necho 'Error: values don'\"'\"'t meet the specifications' >&2\nexit 1\n",
        )
        self.assertIn("rc=1", proc.stdout)
        self.assertIn("values don't meet the specifications", proc.stderr)
        self.assertNotIn("Release footprint", proc.stdout)

    def _failed_step(self, break_step, function="render_footprint_summary"):
        """Run the render on a copy of the chart with one step of the probe build made to fail.

        `break_step` is shell that runs after the copy exists at $CHECKOUT and before the
        call. $TMPDIR is a directory of the run's own, listed after the call, so a probe
        directory that stays behind shows on the `left:` line.
        """
        chart = _REPO_ROOT / "charts" / "kube-agents"
        script = (
            # C messages: the tests read cp's own error text.
            'export LC_ALL=C\n'
            'work="$(mktemp -d)"; CHECKOUT="$work/checkout"; export TMPDIR="$work/tmp"\n'
            'mkdir -p "$CHECKOUT/charts/kube-agents/templates" "$TMPDIR"\n'
            f'cp "{chart}/Chart.yaml" "{chart}/values.yaml" "{chart}/values.schema.json" "$CHECKOUT/charts/kube-agents/"\n'
            f'cp -R "{chart}/files" "$CHECKOUT/charts/kube-agents/files"\n'
            f'cp "{chart}/templates/_helpers.tpl" "$CHECKOUT/charts/kube-agents/templates/"\n'
            f"{break_step}\n"
            f'{function} "$CHECKOUT" "$TFVARS"; echo "rc=$?"\n'
            'echo "left: $(ls -A "$TMPDIR" | tr "\\n" " ")"\n'
            'chmod -R u+rwx "$work"; rm -rf "$work"\n'
        )
        return self._run(script, helm_script=_ECHO_HELM)

    # The four steps of the probe build that had no handler: each must end the render
    # with a non-zero status, with the step's own error and no helm call after it, and
    # leave no probe directory behind.
    _UNREADABLE_SCHEMA = 'chmod 000 "$CHECKOUT/charts/kube-agents/values.schema.json"'
    _UNREADABLE_HELPERS = 'chmod 000 "$CHECKOUT/charts/kube-agents/templates/_helpers.tpl"'
    _FAILING_MKDIR = 'mkdir() { case "$*" in */templates) echo "mkdir: cannot create the templates directory" >&2; return 1 ;; *) command mkdir "$@" ;; esac; }'
    _FAILING_PROBE_WRITE = (
        'printf() { case "$1" in "apiVersion: v1"*) echo "printf: write error" >&2; return 1 ;; *) builtin printf "$@" ;; esac; }'
    )

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_render_stops_at_an_unreadable_schema(self):
        proc = self._failed_step(self._UNREADABLE_SCHEMA)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("values.schema.json", proc.stderr)
        self.assertIn("Permission denied", proc.stderr)
        # The render did not go on without the schema: helm was not called.
        self.assertNotIn("args: ", proc.stdout)
        self.assertIn("left: \n", proc.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_render_stops_at_an_unreadable_helpers_template(self):
        proc = self._failed_step(self._UNREADABLE_HELPERS)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("_helpers.tpl", proc.stderr)
        self.assertIn("Permission denied", proc.stderr)
        self.assertNotIn("args: ", proc.stdout)
        self.assertIn("left: \n", proc.stdout)

    def test_render_stops_when_the_templates_directory_cannot_be_made(self):
        proc = self._failed_step(self._FAILING_MKDIR)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        # The step's own error and nothing after it: without the handler the next copy
        # fails into the directory that is not there, and its handler ends the render.
        self.assertEqual(proc.stderr, "mkdir: cannot create the templates directory\n")
        self.assertNotIn("args: ", proc.stdout)
        self.assertIn("left: \n", proc.stdout)

    def test_render_stops_when_the_probe_template_cannot_be_written(self):
        proc = self._failed_step(self._FAILING_PROBE_WRITE)
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertEqual(proc.stderr, "printf: write error\n")
        self.assertNotIn("args: ", proc.stdout)
        self.assertIn("left: \n", proc.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_print_names_the_failed_step_and_nothing_after_it(self):
        # The warning carries the step's error alone: no summary rendered without the
        # schema, and no helm error for a template the copy never delivered.
        for break_step, name in ((self._UNREADABLE_SCHEMA, "values.schema.json"), (self._UNREADABLE_HELPERS, "_helpers.tpl")):
            with self.subTest(name=name):
                proc = self._failed_step(break_step, function="print_footprint_summary")
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                warning = next((line for line in proc.stdout.splitlines() if line.startswith("WARN: ")), "")
                self.assertIn("Could not render the release footprint summary: ", warning)
                self.assertIn(name, warning)
                self.assertTrue(warning.rstrip().endswith("Permission denied"), warning)
                self.assertNotIn("args: ", proc.stdout)
                self.assertIn("left: \n", proc.stdout)

    def test_print_warns_and_goes_on_without_helm(self):
        proc = self._run(
            f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"', without_helm=True
        )
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("WARN: Could not render the release footprint summary: helm is not on PATH", proc.stdout)
        self.assertNotIn("Release footprint", proc.stdout)
        # The fallback is the one command that shows the notes after a Terraform apply,
        # not the notes the apply never prints nor a dry run the operator cannot value.
        self.assertIn("'helm get notes kube-agents -n agents-ns' prints them", proc.stdout)
        self.assertNotIn("install notes", proc.stdout)
        self.assertNotIn("helm install", proc.stdout)
        # Without a namespace in the tfvars the hint carries the placeholder.
        proc = self._run(
            f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"',
            tfvars=_FOOTPRINT_TFVARS.replace('namespace    = "agents-ns"\n', ""), without_helm=True,
        )
        self.assertIn("'helm get notes kube-agents -n <namespace>' prints them", proc.stdout)

    def test_print_warns_and_goes_on_when_the_chart_is_not_in_the_checkout(self):
        proc = self._run('print_footprint_summary /nonexistent "$TFVARS"; echo "rc=$?"', helm_script=_ECHO_HELM)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("WARN: Could not render the release footprint summary: the chart at /nonexistent/", proc.stdout)

    @unittest.skipIf(shutil.which("helm") is None, "helm is required to render the chart")
    def test_real_render_prints_the_notes_block_for_the_tfvars(self):
        proc = self._run(f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"')
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("      Release footprint (standing pod requests, as the quota preflight sums them; the session pods are counted below):", proc.stdout)
        self.assertIn(_FOOTPRINT_LABEL, proc.stdout)
        # The expected totals are the installer profile's in tests/data/footprint_profiles.json,
        # which `make docs-generate` renders from the same chart template with these
        # tfvars' --set values (held equal to _FOOTPRINT_EXPECTED_SETS below), and docs-check
        # keeps current. So this checks that the tfvars reach the render under the right
        # keys and that the installer prints what the notes print, not the arithmetic,
        # which tests/test_quota_preflight.py pins from hand-kept constants. The tfvars say
        # autopilot, so the credential proxy is counted at the operator's Autopilot
        # requests; on standard the same tfvars sum footprint.yaml's.
        profiles = json.loads(_FOOTPRINT_PROFILES.read_text())["profiles"]
        for key, output in (("installer-autopilot", proc), ("installer-standard", None)):
            profile = profiles[key]
            self.assertEqual(
                [f"--set {item}" for item in profile["sets"]], _FOOTPRINT_EXPECTED_SETS,
                f"{key} in {_FOOTPRINT_PROFILES.name} renders other values than the installer passes",
            )
            if output is None:
                output = self._run(
                    f'print_footprint_summary "{_REPO_ROOT}" "$TFVARS"; echo "rc=$?"',
                    tfvars=_FOOTPRINT_TFVARS.replace('cluster_mode = "autopilot"', 'cluster_mode = "standard"'),
                )
                self.assertIn("rc=0", output.stdout, output.stderr)
            r = profile["requirements"]
            gib = 1024**3
            # The summary prints the standing release; the session pods' share, which the
            # totals carry, is on its own line.
            self.assertIn(f"CPU requests:        {(r['requestsCpu'] - r['sessionRequestsCpu']) / 1000:.3f} cores", output.stdout, key)
            self.assertIn(f"Memory requests:     {(r['requestsMemory'] - r['sessionRequestsMemory']) / gib:.2f} GiB", output.stdout, key)
            self.assertIn(f"Pods:                {r['pods'] - r['sessionPods']}\n", output.stdout, key)
            self.assertIn(
                f"Persistent storage:  {r['requestsStorage'] / gib:.0f} GiB over {r['persistentVolumeClaims']} claims",
                output.stdout, key,
            )
        # Autopilot counts the credential proxy higher, so the two profiles differ.
        self.assertGreater(
            profiles["installer-autopilot"]["requirements"]["requestsCpu"],
            profiles["installer-standard"]["requirements"]["requestsCpu"],
        )
        # The tfvars say next, so the installer prints the caveat the notes print.
        self.assertIn("Not in these figures or the cost: the session pods", proc.stdout)
        # Byte for byte what NOTES.txt prints for the same values: one arithmetic, one
        # wording. NOTES.txt is captured through a ConfigMap, as the chart tests do.
        with tempfile.TemporaryDirectory() as tmp:
            chart = chart_with_notes_probe(_REPO_ROOT / "charts" / "kube-agents", pathlib.Path(tmp) / "kube-agents")
            rendered = subprocess.run(
                ["helm", "template", "test-release", str(chart), "--show-only",
                 NOTES_PROBE_TEMPLATE, "--api-versions", _AUTOPILOT_API, *_NOTES_SETS],
                capture_output=True, text=True, check=True,
            )
            notes_text = json.loads(rendered.stdout.split("notes: ", 1)[1].strip())
        summary_lines = [line[6:] for line in proc.stdout.splitlines() if line.startswith("      ")]
        self.assertTrue(summary_lines, proc.stdout)
        self.assertIn("\n".join(summary_lines), notes_text)


class ClusterSizingScanTest(unittest.TestCase):
    """scan_visible_clusters_in_scope, crd_supports_platform_agent_sizing_profile,
    and report_cluster_sizing_guidance."""

    def _run(self, script, env=None, gcloud_script=None, kubectl_script=None):
        stubs = []
        if gcloud_script is not None:
            stubs.append(_bash_stub_function("gcloud", gcloud_script))
        if kubectl_script is not None:
            stubs.append(_bash_stub_function("kubectl", kubectl_script))
        full_env = get_isolated_test_env(
            overrides={
                "PLATFORM_AGENT_STORAGE_SIZE": "",
                "PLATFORM_AGENT_SIZING_PROFILE": "",
                **(env or {}),
            },
        )
        body = (
            f'set -u\n{_PRINT_STUBS}\nprint_warning() {{ echo "WARN: $*"; }}\n'
            f'print_info() {{ echo "INFO: $*"; }}\n'
            f"{''.join(stubs)}{script}"
        )
        return _INSTALLER_WORKER.run(body, env=full_env)

    def test_sizing_tier_for_cluster_count(self):
        proc = self._run(
            'for n in 0 9 10 24 25 200; do '
            'printf "%s=%s\\n" "$n" "$(sizing_tier_for_cluster_count "$n")"; done'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            ["0=small", "9=small", "10=medium", "24=medium", "25=fleet", "200=fleet"],
        )

    def test_crd_supports_platform_agent_sizing_profile_tri_state(self):
        with_field = '{"spec":{"versions":[{"storage":true,"schema":{"openAPIV3Schema":{"properties":{"spec":{"properties":{"deployment":{"properties":{"sizingProfile":{"type":"string"}}}}}}}}}]}}'
        without_field = '{"spec":{"versions":[{"storage":true,"schema":{"openAPIV3Schema":{"properties":{"spec":{"properties":{"deployment":{"properties":{}}}}}}}}]}}'
        for rc_cmd, stdout_json, expected_rc in (
            (0, with_field, 0),
            (0, without_field, 1),
            (1, "", 2),
        ):
            with self.subTest(expected_rc=expected_rc):
                kubectl = f'printf "%s" {shlex.quote(stdout_json)}\nexit {rc_cmd}\n'
                proc = self._run(
                    'rc=0; crd_supports_platform_agent_sizing_profile || rc=$?; echo "rc=$rc"',
                    kubectl_script=kubectl,
                )
                self.assertIn(f"rc={expected_rc}", proc.stdout, proc.stderr)

    def test_scan_deduplicates_scopes_exclusions_and_live_usage(self):
        gcloud = '''
if [ "${1:-}" = "container" ] && [ "${2:-}" = "clusters" ] && [ "${3:-}" = "list" ]; then
  proj="${4#--project=}"
  case "$proj" in
    host-proj)
      printf "c1\\tus-central1\\nc2\\tus-east1\\n"
      ;;
    scoped-a)
      printf "c3\\tus-west1\\nexcl-c\\tus-west1\\n"
      ;;
  esac
  exit 0
fi
if [ "${1:-}" = "asset" ] && [ "${2:-}" = "search-all-resources" ]; then
  printf "//container.googleapis.com/projects/111/locations/us-central1/clusters/c1\\n"
  printf "//container.googleapis.com/projects/child-1/zones/europe-west1-b/clusters/c4\\n"
  printf "//container.googleapis.com/projects/dev-sandbox/locations/us-east4/clusters/c5\\n"
  exit 0
fi
exit 1
'''
        cr_json = '{"items":[{"spec":{"deployment":{"sizingProfile":"auto"},"storage":{"size":"50Gi"}},"status":{"effectiveSizingTier":"small","usage":{"clustersRegistered":8,"clustersMonitored":12}}}]}'
        kubectl = f'''
if [ "${{1:-}}" = "config" ] && [ "${{2:-}}" = "get-contexts" ]; then
  [ "${{3:-}}" = "gke_host-proj_us-central1_c" ] && exit 0
  exit 1
fi
if [ "${{1:-}}" = "--context" ] && [ "${{2:-}}" = "gke_host-proj_us-central1_c" ]; then
  shift 2
  if [ "${{1:-}}" = "get" ] && [ "${{2:-}}" = "crd" ] && [ "${{3:-}}" = "platformagents.kubeagents.x-k8s.io" ]; then
    exit 0
  fi
  if [ "${{1:-}}" = "get" ] && [ "${{2:-}}" = "platformagents" ]; then
    printf '%s' {shlex.quote(cr_json)}
    exit 0
  fi
fi
exit 1
'''
        proc = self._run(
            'scan_visible_clusters_in_scope host-proj true\n'
            'echo "count=$SIZING_SCAN_CLUSTER_COUNT gcloud=$SIZING_SCAN_GCLOUD_COUNT live=$SIZING_SCAN_LIVE_CR_COUNT tier=$SIZING_SCAN_TIER inc=$SIZING_SCAN_INCOMPLETE"\n',
            env={
                "PROJECT_ID": "host-proj",
                "REGION": "us-central1",
                "CLUSTER_NAME": "c",
                "PROJECT_NUMBER": "111",
                "SCOPE_PROJECTS": "scoped-a",
                "SCOPE_FOLDERS": "999",
                "SCOPE_EXCLUDE_PROJECTS": "*-sandbox",
                "SCOPE_EXCLUDE_CLUSTERS": "scoped-a/us-west1/excl-c",
            },
            gcloud_script=gcloud,
            kubectl_script=kubectl,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("count=12 gcloud=4 live=12 tier=medium inc=false", proc.stdout, proc.stdout + proc.stderr)

    def test_scan_marks_incomplete_without_any_gcloud_ok_and_avoids_wrong_context(self):
        cr_json = '{"items":[{"spec":{"deployment":{"sizingProfile":"small"}},"status":{"usage":{"clustersRegistered":14,"clustersMonitored":14}}}]}'
        # 1. Missing GKE context skips kubectl instead of reading ambient current-context.
        kubectl_no_ctx = '''
if [ "${1:-}" = "config" ] && [ "${2:-}" = "get-contexts" ]; then
  exit 1
fi
echo "UNEXPECTED_AMBIENT_KUBECTL" >&2
exit 0
'''
        proc_no_ctx = self._run(
            'rc=0; crd_supports_platform_agent_sizing_profile || rc=$?; '
            'scan_visible_clusters_in_scope host-proj true; '
            'echo "crd_rc=$rc count=[$SIZING_SCAN_CLUSTER_COUNT]"',
            env={"PROJECT_ID": "host-proj", "REGION": "us-central1", "CLUSTER_NAME": "c"},
            kubectl_script=kubectl_no_ctx,
            gcloud_script="exit 1\n",
        )
        self.assertNotIn("UNEXPECTED_AMBIENT_KUBECTL", proc_no_ctx.stderr)
        self.assertIn("crd_rc=2 count=[]", proc_no_ctx.stdout)

        # 2. Failed gcloud probe + live CR count marks incomplete and says pinned for small.
        kubectl_ctx = f'''
if [ "${{1:-}}" = "config" ] && [ "${{2:-}}" = "get-contexts" ]; then
  exit 0
fi
if [ "${{1:-}}" = "--context" ]; then
  shift 2
  [ "${{1:-}}" = "get" ] && [ "${{2:-}}" = "crd" ] && [ "${{3:-}}" = "platformagents.kubeagents.x-k8s.io" ] && exit 0
  [ "${{1:-}}" = "get" ] && [ "${{2:-}}" = "platformagents" ] && [ "${{3:-}}" = "-n" ] && [ "${{4:-}}" = "custom-ns" ] && {{
    printf '%s' {shlex.quote(cr_json)}
    exit 0
  }}
fi
exit 1
'''
        proc_inc = self._run(
            'PLATFORM_AGENT_SIZING_PROFILE=small\n'
            'NAMESPACE=custom-ns\n'
            'report_cluster_sizing_guidance upgrade host-proj autopilot false\n'
            'echo "inc=$SIZING_SCAN_INCOMPLETE live=$SIZING_SCAN_LIVE_CR_COUNT present=$LIVE_CR_PRESENT prof=[$LIVE_CR_SIZING_PROFILE]"\n',
            env={"PROJECT_ID": "host-proj", "REGION": "us-central1", "CLUSTER_NAME": "c"},
            kubectl_script=kubectl_ctx,
            gcloud_script="exit 1\n",
        )
        out = proc_inc.stdout + proc_inc.stderr
        self.assertEqual(proc_inc.returncode, 0, out)
        self.assertIn("inc=true live=14 present=true prof=[small]", out)
        self.assertIn("listed SCOPE_PROJECTS targets", out)
        self.assertIn("pinned at 'small'", out)
        self.assertNotIn("adjusts upward automatically", out)
        self.assertNotIn("folder, organization, Shared VPC", out)

        # 3. Pre-sizingProfile live CR (lacks spec.deployment.sizingProfile) still sets LIVE_CR_PRESENT=true.
        pre_sizing_cr = '{"items": [{"spec": {"deployment": {}}, "status": {}}]}'
        kubectl_pre = kubectl_ctx.replace(shlex.quote(cr_json), shlex.quote(pre_sizing_cr))
        proc_pre = self._run(
            'NAMESPACE=custom-ns\n'
            'scan_visible_clusters_in_scope host-proj true\n'
            'echo "present=$LIVE_CR_PRESENT prof=[$LIVE_CR_SIZING_PROFILE]"\n',
            env={"PROJECT_ID": "host-proj", "REGION": "us-central1", "CLUSTER_NAME": "c"},
            kubectl_script=kubectl_pre,
            gcloud_script="exit 1\n",
        )
        self.assertEqual(proc_pre.returncode, 0, proc_pre.stdout + proc_pre.stderr)
        self.assertIn("present=true prof=[]", proc_pre.stdout)

    def test_scan_ignores_dummy_single_column_gcloud_and_fails_open(self):
        proc = self._run(
            'scan_visible_clusters_in_scope host-proj false\n'
            'echo "count=[$SIZING_SCAN_CLUSTER_COUNT] tier=[$SIZING_SCAN_TIER] present=$LIVE_CR_PRESENT"\n',
            gcloud_script='echo "123456"; exit 1\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("count=[] tier=[] present=false", proc.stdout)

    def test_report_cluster_sizing_guidance_flags_standard_fleet_storage_and_pinned_tier(self):
        lines = "\\n".join(f"cluster-{i}\\tus-central1" for i in range(1, 30))
        gcloud = f'''
if [ "${{1:-}}" = "container" ] && [ "${{2:-}}" = "clusters" ] && [ "${{3:-}}" = "list" ]; then
  printf "{lines}\\n"
  exit 0
fi
exit 1
'''
        proc = self._run(
            'PLATFORM_AGENT_SIZING_PROFILE=small\n'
            'report_cluster_sizing_guidance upgrade host-proj standard false\n',
            gcloud_script=gcloud,
        )
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("29 cluster(s) in scope", out)
        self.assertIn("recommended runtime tier 'fleet'", out)
        self.assertIn("Configured PLATFORM_AGENT_SIZING_PROFILE='small' pins runtime pods below the 'fleet' tier", out)
        self.assertNotIn("trigger the 'fleet' runtime tier (credential-proxy requests 4 vCPU)", out)
        self.assertIn("runtime is pinned to 'small'; raising to 'auto' or 'fleet' later will require >= 8 vCPU Standard nodes", out)
        self.assertIn("PLATFORM_AGENT_STORAGE_SIZE=100Gi", out)

        proc_auto = self._run(
            'PLATFORM_AGENT_SIZING_PROFILE=auto\n'
            'TF_VAR_gvisor_machine_type=n2-standard-8\n'
            'report_cluster_sizing_guidance upgrade host-proj standard false\n',
            gcloud_script=gcloud,
        )
        out_auto = proc_auto.stdout + proc_auto.stderr
        self.assertEqual(proc_auto.returncode, 0, out_auto)
        self.assertIn("GKE Standard fleet host note: 29 cluster(s) trigger the 'fleet' runtime tier", out_auto)

    def test_explicit_fleet_below_25_and_large_volume_formula_accuracy(self):
        two_lines = "c1\\tus-central1\\nc2\\tus-central1\\n"
        gcloud_two = f'''
if [ "${{1:-}}" = "container" ] && [ "${{2:-}}" = "clusters" ] && [ "${{3:-}}" = "list" ]; then
  printf "{two_lines}"
  exit 0
fi
exit 1
'''
        proc_two = self._run(
            'PLATFORM_AGENT_SIZING_PROFILE=fleet\n'
            'report_cluster_sizing_guidance install host-proj standard true\n',
            gcloud_script=gcloud_two,
        )
        self.assertIn("configured/live 'fleet' runtime profile", proc_two.stdout)
        self.assertNotIn("2 cluster(s) trigger", proc_two.stdout)

        many_lines = "\\n".join(f"c-{i}\\tus-central1" for i in range(1, 251))
        gcloud_250 = f'''
if [ "${{1:-}}" = "container" ] && [ "${{2:-}}" = "clusters" ] && [ "${{3:-}}" = "list" ]; then
  printf "{many_lines}\\n"
  exit 0
fi
exit 1
'''
        proc_500gi = self._run(
            'PLATFORM_AGENT_STORAGE_SIZE=500Gi\n'
            'report_cluster_sizing_guidance install host-proj autopilot true\n',
            gcloud_script=gcloud_250,
        )
        self.assertNotIn("Large-fleet storage recommendation", proc_500gi.stdout)

        proc_100gi = self._run(
            'PLATFORM_AGENT_STORAGE_SIZE=100Gi\n'
            'report_cluster_sizing_guidance install host-proj autopilot true\n',
            gcloud_script=gcloud_250,
        )
        self.assertIn(
            "Large-fleet storage recommendation: at 250 cluster(s), the 8Gi + N x 400Mi provisioning formula passes 100Gi (~235 profiles); set spec.storage.expectedClusterProfiles=250 on the PlatformAgent CR (or platformAgent.storage.expectedClusterProfiles=250 via TF_VAR_extra_helm_values)",
            proc_100gi.stdout,
        )


class TargetImageCheckTest(unittest.TestCase):
    """check_target_images_exist: before an upgrade's first write, the registry
    is asked for each first-party image of the target tree's images.json at the
    run's prefix and tag. Only a definite "absent" for an image the install
    names stops the run. The tree here is a fixture: its images.json, and a
    probe library that answers from a table, so no test reaches a registry."""

    _PREFIX = "registry.example.com/mirror"
    _TAG = "1.2.3"
    _NAMES = ("platform-agent", "k8s-operator", "a2a", "a2a-worker", "github-token-minter")
    # What the install names: the agent and the operator by tag, a2a-worker by
    # digest, and a longer name that only starts with "a2a".
    _REFERENCES = {
        "items": [
            {"spec": {"image": f"{_PREFIX}/platform-agent:1.2.2"}},
            {"spec": {"image": f"{_PREFIX}/k8s-operator:1.2.2"}},
            {"spec": {"image": f"{_PREFIX}/a2a-worker@sha256:abc"}},
            # Not references, though each carries an image's name after a parent
            # segment and before a colon: a URL, a path list and a status message.
            {"spec": {"env": [{"value": "https://example.com/github-token-minter:8080"},
                              {"value": "/opt/github-token-minter:/usr/bin"}]},
             "status": {"message": "dial unix /run/github-token-minter: connect: no such file"}},
        ]
    }

    def _tree(self, tmp, statuses, library=True):
        tree = pathlib.Path(tmp) / "tree"
        (tree / "scripts" / "release").mkdir(parents=True)
        images = [{"name": n, "origin": "first-party", "override": f"{n.upper().replace('-', '_')}_IMAGE"} for n in self._NAMES]
        images.append({"name": "litellm", "origin": "third-party", "tag": "v1"})
        (tree / "images.json").write_text(json.dumps({"images": images}))
        if library:
            table = "\n".join(f'    "{self._PREFIX}/{n}:{self._TAG}") echo {s} ;;' for n, s in statuses.items())
            (tree / "scripts" / "release" / "common.sh").write_text(
                "set -euo pipefail\nreadonly IMAGE_CHECK_PRESENT=library-owned\n"
                f'registry_image_status() {{\n  case "$1" in\n{table}\n    *) echo error ;;\n  esac\n}}\n'
            )
        return tree

    def _run(self, statuses, mode="", kubectl="references", library=True, env=None, summary=False):
        with tempfile.TemporaryDirectory() as tmp:
            tree = self._tree(tmp, statuses, library)
            calls = pathlib.Path(tmp) / "kubectl.calls"
            body = {
                "references": f"case \"$*\" in *deployments,*) cat <<'JSON'\n{json.dumps(self._REFERENCES)}\nJSON\n;; *) exit 1 ;; esac",
                "fails": "exit 1",
            }[kubectl]
            kubectl_fn = _bash_stub_function("kubectl", f'echo "$*" >> "{calls}"\n{body}\n')
            script = (
                'print_info() { echo "INFO: $*"; }\nprint_warning() { echo "WARN: $*"; }\n'
                'print_error() { echo "ERROR: $*"; }\nprint_success() { echo "OK: $*"; }\n'
                f"{kubectl_fn}"
                f'rc=0; check_target_images_exist "{tree}" "{self._PREFIX}/" "{self._TAG}" kube-agents {mode} || rc=$?\n'
                'echo "rc=$rc"\n' + ("print_target_image_check_summary\n" if summary else "")
            )
            proc = _INSTALLER_WORKER.run(script, env=get_isolated_test_env(env))
            proc.kubectl_calls = calls.read_text() if calls.exists() else ""
            return proc

    def _all(self, status, **other):
        return {**{n: status for n in self._NAMES}, **other}

    def test_a_full_set_passes_and_does_not_read_the_cluster(self):
        proc = self._run(self._all("present"))
        self.assertEqual(
            proc.stdout,
            f"INFO: Asking {self._PREFIX} for the images at {self._TAG}...\nOK: {self._PREFIX} holds every image at {self._TAG}.\nrc=0\n",
            proc.stderr,
        )
        self.assertEqual(proc.kubectl_calls, "")

    def test_a_missing_image_the_install_names_refuses_and_lists_each_reference(self):
        proc = self._run(self._all("present", **{"k8s-operator": "absent", "a2a-worker": "absent"}))
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("ERROR: Refusing to upgrade:", proc.stdout)
        self.assertIn(f"\n    {self._PREFIX}/k8s-operator:{self._TAG}\n    {self._PREFIX}/a2a-worker:{self._TAG}\n", proc.stdout)
        self.assertIn("Nothing was changed.", proc.stdout)
        self.assertIn("--skip-image-check", proc.stdout)
        self.assertNotIn("platform-agent:", proc.stdout)

    def test_the_refusal_names_the_registry_setting_the_mode_reads(self):
        statuses = self._all("present", **{"k8s-operator": "absent"})
        proc = self._run(statuses)
        self.assertIn("or set REGISTRY_PREFIX to the registry that holds them.", proc.stdout, proc.stderr)
        # A retag keeps the registry the install serves from: REGISTRY_PREFIX alone changes nothing there.
        proc = self._run(statuses, mode="refuse served")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertNotIn("or set REGISTRY_PREFIX", proc.stdout)
        self.assertIn("upgrade with --upgrade-mode=full and REGISTRY_PREFIX set to it.", proc.stdout)

    def test_a_partial_set_the_install_does_not_name_warns_and_goes_on(self):
        proc = self._run(self._all("present", **{"github-token-minter": "absent"}))
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("WARN: ", proc.stdout)
        self.assertIn("which this install does not use today:", proc.stdout)
        self.assertIn(f"\n    {self._PREFIX}/github-token-minter:{self._TAG}\n", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_a_name_that_starts_another_name_is_not_read_into_it(self):
        # The install names a2a-worker; "a2a" is another image, which it does not name.
        proc = self._run(self._all("present", a2a="absent"))
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn(f"\n    {self._PREFIX}/a2a:{self._TAG}\n", proc.stdout)
        self.assertNotIn("ERROR", proc.stdout)

    def test_a_url_or_a_path_that_carries_the_name_is_not_a_reference(self):
        cases = {
            '"image": "x/web-console:1"': True, '"x/web-console@sha256:ab"': True, '"host:5000/web-console:1"': True,
            '"ghcr.io/gke-labs/kube-agents/web-console:1.2.3@sha256:ab"': True,
            '"http://web-console:8080"': False, '"/web-console"': False, '"/var/lib/web-console"': False,
            '"x/web-console-next:1"': False, '"x/my-web-console:1"': False,
            # A parent segment before the name and a colon after it, in a value that is not a reference.
            '"https://example.com/web-console:8080"': False, '"value": "/opt/web-console:/usr/bin"': False,
            '"/var/lib/web-console:ro"': False, '"message": "dial unix /run/web-console: connect: no such file"': False,
            '"pulling x/web-console:1 failed"': False, '"--from=x/web-console:1/bin"': False,
            # What is left: a value that is not an image but has a reference's whole shape counts as one.
            # The error goes one way: the check refuses or warns for it, and never passes a missing image.
            '"value": "example.com/web-console:8080"': True,
        }
        for text, referenced in cases.items():
            with self.subTest(text=text):
                proc = _INSTALLER_WORKER.run('target_image_is_referenced web-console "$1"', args=(text,))
                self.assertEqual(proc.returncode == 0, referenced, proc.stderr)

    def test_a_missing_image_with_unreadable_workloads_refuses(self):
        proc = self._run(self._all("present", **{"github-token-minter": "absent"}), kubectl="fails")
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn("the workloads in namespace kube-agents could not be read", proc.stdout)

    def test_a_registry_that_cannot_be_asked_warns_once_and_goes_on(self):
        for library in (True, False):
            with self.subTest(library=library):
                proc = self._run({}, library=library)
                self.assertIn("rc=0", proc.stdout, proc.stderr)
                self.assertEqual(proc.stdout.count("WARN: "), 1, proc.stdout)
                self.assertIn("the upgrade goes on without that check", proc.stdout)
                self.assertIn(f"WARN: Could not ask {self._PREFIX} whether it holds the images", proc.stdout)
                self.assertNotIn("ERROR", proc.stdout)

    def test_an_image_that_cannot_be_asked_is_named_only_when_the_install_names_it(self):
        proc = self._run(self._all("present", **{"github-token-minter": "error"}))
        self.assertTrue(proc.stdout.endswith(f"...\nOK: {self._PREFIX} holds every image this install uses at {self._TAG}.\nrc=0\n"), proc.stdout + proc.stderr)
        proc = self._run(self._all("present", **{"k8s-operator": "error"}))
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn(f"WARN: {self._PREFIX} did not answer for these images", proc.stdout)
        self.assertIn("The upgrade goes on", proc.stdout)
        self.assertNotIn("does not hold", proc.stdout)
        self.assertIn(f"\n    {self._PREFIX}/k8s-operator:{self._TAG}\n", proc.stdout)

    def test_no_answer_with_unreadable_workloads_says_the_workloads_were_not_read(self):
        proc = self._run(self._all("present", **{"github-token-minter": "error"}), kubectl="fails")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertIn("did not answer for these images", proc.stdout)
        self.assertIn("the workloads in namespace kube-agents could not be read", proc.stdout)
        self.assertNotIn("which this install uses.", proc.stdout)
        self.assertIn(f"\n    {self._PREFIX}/github-token-minter:{self._TAG}\n", proc.stdout)

    def test_the_served_registry_is_read_off_the_deployment_the_mode_moves(self):
        kubectl = (
            'case "$*" in\n'
            '  *"deployment kube-agents-controller-manager "*\'@.name=="manager"\'*) echo "operator.example.com/x/k8s-operator:1" ;;\n'
            '  *"deployment platform-agent-gateway "*\'@.name=="platform-agent"\'*) echo "agent.example.com:5000/y/platform-agent:1" ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
        )
        script = (
            _bash_stub_function("kubectl", kubectl)
            + 'for mode in operator harness full ""; do echo "$mode=$(running_image_registry kube-agents "$mode")"; done\n'
            'echo "tag=$(running_image_tag kube-agents)"\n'
        )
        proc = _INSTALLER_WORKER.run(script)
        self.assertEqual(
            proc.stdout.splitlines(),
            ["operator=operator.example.com/x", "harness=agent.example.com:5000/y", "full=agent.example.com:5000/y",
             "=agent.example.com:5000/y", "tag=1"],
            proc.stderr,
        )

    def test_warn_mode_reports_and_the_summary_says_it_again(self):
        proc = self._run(self._all("present", **{"k8s-operator": "absent"}), mode="warn", summary=True)
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertNotIn("ERROR", proc.stdout)
        before, after = proc.stdout.split("rc=0\n")
        self.assertIn(f"\n    {self._PREFIX}/k8s-operator:{self._TAG}\n", before)
        self.assertIn("will stop before it changes anything", before)
        self.assertIn("WARN: ", after)
        self.assertIn("k8s-operator", after)
        self.assertEqual(self._run(self._all("present"), mode="warn", summary=True).stdout.split("rc=0\n")[1], "")

    def test_a_per_image_variable_in_the_environment_hides_no_image(self):
        # The installer takes no *_IMAGE override: the apply renders <prefix>/<name>:<tag> whatever the shell holds.
        proc = self._run(self._all("present", **{"k8s-operator": "absent"}), env={"K8S_OPERATOR_IMAGE": "elsewhere/op:1"})
        self.assertIn("rc=1", proc.stdout, proc.stderr)
        self.assertIn(f"\n    {self._PREFIX}/k8s-operator:{self._TAG}\n", proc.stdout)

    def test_the_names_are_the_first_party_entries_of_the_inventory(self):
        proc = _INSTALLER_WORKER.run(f'target_image_names "{_REPO_ROOT}"')
        inventory = json.loads((_REPO_ROOT / "images.json").read_text())["images"]
        self.assertEqual(proc.stdout.split(), [i["name"] for i in inventory if i["origin"] == "first-party"], proc.stderr)
        self.assertIn("k8s-operator", proc.stdout.split())

    def test_the_release_library_answers_in_the_three_words_the_check_reads(self):
        """The probe is scripts/release/common.sh's registry_image_status, run
        in a shell of its own. Against a stub curl that answers 200, 404 and
        500, this tree's library must give present, absent and error, through
        the function the check calls; a library that loses the function, or
        changes a word, fails here."""
        curl = (
            f"{_BASH_SHEBANG}"
            'case "$*" in "--connect-timeout 10 --max-time 30 "*) ;; *) exit 28 ;; esac\n'
            'case "$*" in\n'
            '  *"/token?"*) echo \'{"token":"t"}\' ;;\n'
            "  *platform-agent/manifests/*) printf 200 ;;\n"
            "  *k8s-operator/manifests/*) printf 404 ;;\n"
            "  *) printf 500 ;;\n"
            "esac\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = create_minimal_tools_bin(tmp)
            (bin_dir / "curl").write_text(curl)
            (bin_dir / "curl").chmod(0o755)
            script = (
                f'target_image_statuses "{_REPO_ROOT}" ghcr.io/example/kube-agents 1.2.3 platform-agent k8s-operator a2a-worker | sort\n'
                'echo "options=$-"\n'
            )
            env = get_isolated_test_env()
            env["PATH"] = str(bin_dir)
            proc = _INSTALLER_WORKER.run(script, env=env, cwd=tmp)
        self.assertEqual(
            proc.stdout.splitlines()[:3],
            ["a2a-worker error", "k8s-operator absent", "platform-agent present"],
            proc.stderr,
        )
        # The library's `set -euo pipefail` stays in its own shell.
        self.assertNotIn("e", proc.stdout.splitlines()[3].split("=")[1])
        self.assertEqual(proc.stderr, "")

    def test_target_image_statuses_bounds_effective_curl_timeouts_when_overridden(self):
        """curl uses last-wins for repeated timeout flags, so a custom
        IMAGE_CHECK_CONNECT_TIMEOUT / IMAGE_CHECK_REQUEST_TIMEOUT must win as
        the last --connect-timeout / --max-time seen by curl (not be silently
        overridden by common.sh's default 10/30)."""
        curl = (
            "#!/usr/bin/env bash\n"
            'all_args="$*"\n'
            'last_connect=""; last_max=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            '    --connect-timeout) last_connect="$2"; shift 2 ;;\n'
            '    --max-time) last_max="$2"; shift 2 ;;\n'
            '    *) shift ;;\n'
            '  esac\n'
            'done\n'
            'if [ "$last_connect" != "7" ] || [ "$last_max" != "19" ]; then exit 28; fi\n'
            'case "$all_args" in\n'
            '  *"/token?"*) echo \'{"token":"t"}\' ;;\n'
            "  *platform-agent/manifests/*) printf 200 ;;\n"
            "  *) printf 500 ;;\n"
            "esac\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = create_minimal_tools_bin(tmp)
            (bin_dir / "curl").write_text(curl)
            (bin_dir / "curl").chmod(0o755)
            script = (
                f'source "{_INSTALLER_COMMON}"\n'
                f'target_image_statuses "{_REPO_ROOT}" ghcr.io/example/kube-agents 1.2.3 platform-agent\n'
            )
            env = get_isolated_test_env(
                overrides={
                    "PATH": str(bin_dir),
                    "IMAGE_CHECK_CONNECT_TIMEOUT": "7",
                    "IMAGE_CHECK_REQUEST_TIMEOUT": "19",
                }
            )
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=tmp)
        self.assertEqual(proc.stdout.strip(), "platform-agent present", proc.stderr)
        self.assertEqual(proc.stderr, "")


class InstallerCommonBashWorkerTest(unittest.TestCase):
    """Regression checks on `_InstallerCommonBashWorker`'s env-diff safety."""

    def test_env_diff_rejects_trailing_newline_variable_names(self):
        worker = _InstallerCommonBashWorker()
        worker._base_env = {"EXISTING": "1"}
        worker._reserved_vars = frozenset()
        self.assertIsNone(_BASH_IDENT_RE.match("FOO\n"))
        self.assertIsNotNone(_BASH_IDENT_RE.match("FOO"))
        self.assertIsNone(worker._env_diff({"EXISTING": "1", "FOO\n": "bar"}))
        worker._base_env = {"FOO\n": "bar"}
        self.assertIsNone(worker._env_diff({}))


if __name__ == "__main__":
    unittest.main()
