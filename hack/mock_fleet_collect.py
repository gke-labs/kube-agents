#!/usr/bin/env python3
"""Collect Tier-1 stability and Tier-2 latency measurements against mock-fleet.

Runs the local mock-fleet egress proxy and API farm, credential_proxy.py
(over TCP with ServiceAccount TokenReview auth), k8s-event-watcher (including
a watcher restart cycle and a 410/event chaos burst), and kube-proxy (with a
concurrent paged pod walk across all virtual clusters), then grades the
collected measurements with hack/mock_fleet.py.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import mock_fleet  # noqa: E402

REPO_ROOT = mock_fleet.REPO_ROOT
LOOPBACK_HOST = "127.0.0.1"
NO_PROXY_LOOPBACK = "127.0.0.1,localhost"
DEFAULT_PROFILE = "l3-enterprise"
DEFAULT_CLUSTER_DOMAIN = "mock-fleet.internal"
DEFAULT_RESTART_CYCLES = 1
DEFAULT_POD_PAGE_LIMIT = 250
DEFAULT_POD_WALK_WORKERS = 8
DEFAULT_SYNC_TIMEOUT_SECONDS = 120.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0
DEFAULT_WAIT_HTTP_TIMEOUT_SECONDS = 30.0
PROBE_REQUEST_TIMEOUT_SECONDS = 2.0
WAIT_POLL_SECONDS = 0.1
RESTART_STOP_SETTLE_SECONDS = 0.5
CHAOS_SETTLE_SECONDS = 1.0
PROCESS_STOP_TIMEOUT_SECONDS = 10.0
DEFAULT_RETRY_AFTER_SECONDS = 1.0
MAX_RETRY_AFTER_SECONDS = 10.0
MAX_PAGE_RETRIES = 6
KIB_PER_MIB = 1024.0
MIB_DIGITS = 2
SECONDS_DIGITS = 3
STATUS_LINE_MIN_PARTS = 2
ERROR_BODY_PREVIEW_BYTES = 300
LOG_TAIL_LINES = 40
TLS_CERT_DAYS = "2"
TLS_CERT_CURVE = "ec_paramgen_curve:prime256v1"
TLS_CERT_SUBJECT = "/CN=kube-proxy-local"
TLS_CERT_SAN = "subjectAltName=IP:127.0.0.1,DNS:localhost"

HTTP_STATUS_OK = 200
HTTP_STATUS_REDIRECT_FLOOR = 300
HTTP_STATUS_TOO_MANY_REQUESTS = 429
READY_GAUGE_VALUE = 1.0

MIN_RESTART_CYCLES = 0
MIN_PAGE_LIMIT = 1
MIN_WALK_WORKERS = 1

WATCHER_MEMORY_LIMIT_BYTES = "2147483648"
WATCHER_GOMAXPROCS = "1"
WATCHER_DEDUP_WINDOW = "24h"
WATCHER_FLEET_SHAPE_INTERVAL = "0"
WATCHER_PROFILES_RESCAN = "0"
WATCHER_SA_USER = "system:serviceaccount:kubeagents-system:watcher"
WATCHER_SA_UID = "watcher-uid"
WATCHER_NAMESPACE = "kubeagents-system"
WATCHER_POD_NAME = "watcher-0"
WATCHER_POD_UID = "watcher-pod-uid"
WATCHER_AUDIENCE = "watcher-aud"
SHELL_AUDIENCE = "shell-aud"
CHAT_AUDIENCE = "chat-aud"
MOCK_BEARER_PLACEHOLDER = "mock-sa-placeholder\n"
MOCK_ADC_CLIENT_LABEL = "mock-client"
MOCK_ADC_PLACEHOLDER = "mock-placeholder"
MOCK_POLICY_BLOCKED_MESSAGE = "blocked"

BINARY_MOCK_FLEET = "mock-fleet"
BINARY_WATCHER = "k8s-event-watcher"
BINARY_KUBE_PROXY = "kube-proxy"
REQUIRED_BINARIES = (BINARY_MOCK_FLEET, BINARY_WATCHER, BINARY_KUBE_PROXY)

CLUSTER_UP_LINE_RE = re.compile(r"^k8s_event_watcher_cluster_up\{.*\}\s+([0-9eE.+_-]+)\s*$")
WATCH_SET_READY_RE = re.compile(r"^k8s_event_watcher_watch_set_ready\s+([0-9eE.+_-]+)\s*$")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def _read_status_file(pid: int, proc_root: Path = Path("/proc")) -> str | None:
    try:
        return (proc_root / str(pid) / "status").read_text(encoding="utf-8")
    except OSError:
        return None


def read_proc_rss_mib(pid: int, proc_root: Path = Path("/proc")) -> tuple[float | None, float | None]:
    """Return (vm_hwm_mib, vm_rss_mib) from /proc/<pid>/status, or None when unreadable."""
    text = _read_status_file(pid, proc_root=proc_root)
    if text is None:
        return None, None
    hwm_kib: int | None = None
    rss_kib: int | None = None
    for line in text.splitlines():
        if line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) >= STATUS_LINE_MIN_PARTS:
                hwm_kib = int(parts[1])
        elif line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= STATUS_LINE_MIN_PARTS:
                rss_kib = int(parts[1])
    hwm = round(hwm_kib / KIB_PER_MIB, MIB_DIGITS) if hwm_kib is not None else None
    rss = round(rss_kib / KIB_PER_MIB, MIB_DIGITS) if rss_kib is not None else None
    return hwm, rss


def _max_mib(*values: float | None) -> float | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def read_proc_threads_and_fds(pid: int, proc_root: Path = Path("/proc")) -> tuple[int, int]:
    """Return (threads, open_fds) for a live Linux process."""
    threads = 0
    text = _read_status_file(pid, proc_root=proc_root)
    if text is not None:
        for line in text.splitlines():
            if line.startswith("Threads:"):
                parts = line.split()
                if len(parts) >= STATUS_LINE_MIN_PARTS:
                    threads = int(parts[1])
                    break
    try:
        fds = len(list((proc_root / str(pid) / "fd").iterdir()))
    except OSError:
        fds = 0
    return threads, fds


def parse_watcher_sync_metrics(metrics_text: str) -> tuple[bool, int]:
    """Parse k8s_event_watcher_watch_set_ready and up cluster count from /metrics."""
    ready = False
    up_clusters = 0
    for line in metrics_text.splitlines():
        ready_match = WATCH_SET_READY_RE.match(line)
        if ready_match:
            try:
                ready = float(ready_match.group(1)) == READY_GAUGE_VALUE
            except ValueError:
                pass
            continue
        up_match = CLUSTER_UP_LINE_RE.match(line)
        if up_match:
            try:
                if float(up_match.group(1)) == READY_GAUGE_VALUE:
                    up_clusters += 1
            except ValueError:
                pass
    return ready, up_clusters


def write_cluster_profiles(
    profiles_dir: Path,
    *,
    project_id: str,
    location: str,
    clusters: int,
) -> None:
    """Create Cluster Agent profile config.yaml files for clusters 1..N."""
    profiles_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(1, clusters + 1):
        name = f"c-{idx:04d}"
        pdir = profiles_dir / f"cluster-{project_id}-{location}-{name}"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "config.yaml").write_text(
            f"cluster_identity:\n"
            f"  project: {project_id}\n"
            f"  location: {location}\n"
            f"  cluster: {name}\n",
            encoding="utf-8",
        )


def _wait_http(
    url: str,
    *,
    timeout: float = DEFAULT_WAIT_HTTP_TIMEOUT_SECONDS,
    cafile: Path | None = None,
    proc: subprocess.Popen[Any] | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    ctx: ssl.SSLContext | None = None
    if cafile is not None:
        ctx = ssl.create_default_context(cafile=str(cafile))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited early with code {proc.returncode} while waiting for {url}")
        try:
            with opener.open(url, timeout=PROBE_REQUEST_TIMEOUT_SECONDS) as resp:
                if HTTP_STATUS_OK <= resp.status < HTTP_STATUS_REDIRECT_FLOOR:
                    return
        except Exception:
            pass
        time.sleep(WAIT_POLL_SECONDS)
    raise RuntimeError(f"timed out waiting for {url}")


def _build_binaries(bin_dir: Path) -> dict[str, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        (BINARY_MOCK_FLEET, REPO_ROOT / "mocks" / "fleet", "."),
        (BINARY_WATCHER, REPO_ROOT / "k8s-operator", "./cmd/k8s-event-watcher"),
        (BINARY_KUBE_PROXY, REPO_ROOT / "kube-proxy", "./cmd/kube-proxy"),
    ]
    built: dict[str, Path] = {}
    env = {**os.environ, "CGO_ENABLED": "0"}
    for name, module_dir, pkg in targets:
        out = bin_dir / name
        subprocess.run(
            ["go", "-C", str(module_dir), "build", "-o", str(out), pkg],
            env=env,
            check=True,
        )
        built[name] = out
    return built


def _binary_paths(bin_dir: Path, *, skip_build: bool) -> dict[str, Path]:
    if not skip_build:
        return _build_binaries(bin_dir)
    resolved = {name: bin_dir / name for name in REQUIRED_BINARIES}
    missing = [str(path) for path in resolved.values() if not os.access(path, os.X_OK)]
    if missing:
        raise FileNotFoundError(f"--skip-build set but binary missing/not executable: {', '.join(missing)}")
    return resolved


def _generate_tls_cert(cert_path: Path, key_path: Path) -> None:
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", TLS_CERT_CURVE,
            "-nodes", "-days", TLS_CERT_DAYS,
            "-subj", TLS_CERT_SUBJECT,
            "-addext", TLS_CERT_SAN,
            "-keyout", str(key_path),
            "-out", str(cert_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _start_auth_stub(cert_path: Path, key_path: Path) -> tuple[ThreadingHTTPServer, int]:
    """Start a local HTTPS TokenReview + Pod stub for ServiceAccountAuthenticator."""

    class AuthStubHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            body = json.dumps({
                "apiVersion": "authentication.k8s.io/v1",
                "kind": "TokenReview",
                "status": {
                    "authenticated": True,
                    "audiences": [WATCHER_AUDIENCE],
                    "user": {
                        "username": WATCHER_SA_USER,
                        "uid": WATCHER_SA_UID,
                        "extra": {
                            "authentication.kubernetes.io/pod-name": [WATCHER_POD_NAME],
                            "authentication.kubernetes.io/pod-uid": [WATCHER_POD_UID],
                        },
                    },
                },
            }).encode("utf-8")
            self.send_response(HTTP_STATUS_OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({
                "metadata": {
                    "name": WATCHER_POD_NAME,
                    "namespace": WATCHER_NAMESPACE,
                    "uid": WATCHER_POD_UID,
                },
                "status": {
                    "podIP": LOOPBACK_HOST,
                    "podIPs": [{"ip": LOOPBACK_HOST}],
                },
            }).encode("utf-8")
            self.send_response(HTTP_STATUS_OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((LOOPBACK_HOST, 0), AuthStubHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _stop_proc(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=PROCESS_STOP_TIMEOUT_SECONDS)


def _wait_watcher_sync(
    proc: subprocess.Popen[Any],
    *,
    metrics_port: int,
    expected_clusters: int,
    timeout: float,
) -> tuple[float, float | None]:
    """Wait for k8s-event-watcher to sync all clusters, returning (seconds, peak_rss_mib)."""
    started = time.monotonic()
    deadline = started + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    peak_mib: float | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"k8s-event-watcher exited unexpectedly with code {proc.returncode}")
        hwm, rss = read_proc_rss_mib(proc.pid)
        peak_mib = _max_mib(peak_mib, hwm, rss)
        try:
            with opener.open(f"http://{LOOPBACK_HOST}:{metrics_port}/metrics", timeout=PROBE_REQUEST_TIMEOUT_SECONDS) as resp:
                ready, up_clusters = parse_watcher_sync_metrics(resp.read().decode("utf-8"))
            if ready and up_clusters == expected_clusters:
                hwm, rss = read_proc_rss_mib(proc.pid)
                peak_mib = _max_mib(peak_mib, hwm, rss)
                return round(time.monotonic() - started, SECONDS_DIGITS), (
                    round(peak_mib, MIB_DIGITS) if peak_mib is not None else None
                )
        except Exception:
            pass
        time.sleep(WAIT_POLL_SECONDS)
    raise RuntimeError(f"timed out waiting for k8s-event-watcher to sync {expected_clusters} clusters")


def _parse_retry_after(header_value: str | None) -> float:
    """Parse a numeric Retry-After header, clamped to [0, MAX_RETRY_AFTER_SECONDS]."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SECONDS
    try:
        parsed = float(header_value.strip())
    except ValueError:
        return DEFAULT_RETRY_AFTER_SECONDS
    if not math.isfinite(parsed) or parsed < 0:
        return DEFAULT_RETRY_AFTER_SECONDS
    return min(parsed, MAX_RETRY_AFTER_SECONDS)


def _walk_cluster_pods(
    *,
    kp_port: int,
    ssl_ctx: ssl.SSLContext,
    project_id: str,
    location: str,
    cluster_idx: int,
    page_limit: int,
    max_retries: int = MAX_PAGE_RETRIES,
) -> int:
    conn = http.client.HTTPSConnection(LOOPBACK_HOST, kp_port, context=ssl_ctx, timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
    pods = 0
    cont = ""
    cluster_id = f"gke_{project_id}_{location}_c-{cluster_idx:04d}"
    try:
        while True:
            path = f"/clusters/{cluster_id}/api/v1/pods?limit={page_limit}"
            if cont:
                path += f"&continue={urllib.parse.quote(cont, safe='')}"
            attempt = 0
            while True:
                conn.request("GET", path)
                resp = conn.getresponse()
                body = resp.read()
                if resp.status == HTTP_STATUS_TOO_MANY_REQUESTS and attempt < max_retries:
                    attempt += 1
                    time.sleep(_parse_retry_after(resp.getheader("Retry-After")))
                    continue
                if resp.status != HTTP_STATUS_OK:
                    raise RuntimeError(
                        f"{cluster_id} GET {path} returned HTTP {resp.status}: {body[:ERROR_BODY_PREVIEW_BYTES]!r}"
                    )
                break
            payload = json.loads(body)
            pods += len(payload.get("items") or [])
            cont = (payload.get("metadata") or {}).get("continue") or ""
            if not cont:
                break
    finally:
        conn.close()
    return pods


def _paged_pod_walk(
    *,
    kp_port: int,
    kp_cert: Path,
    project_id: str,
    location: str,
    clusters: int,
    page_limit: int,
    workers: int,
) -> tuple[float, int]:
    ctx = ssl.create_default_context(cafile=str(kp_cert))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        counts = list(
            pool.map(
                lambda idx: _walk_cluster_pods(
                    kp_port=kp_port,
                    ssl_ctx=ctx,
                    project_id=project_id,
                    location=location,
                    cluster_idx=idx,
                    page_limit=page_limit,
                ),
                range(1, clusters + 1),
            )
        )
    return round(time.monotonic() - started, SECONDS_DIGITS), sum(counts)


def format_summary(verdict: dict[str, Any]) -> str:
    m = verdict.get("measurements") or {}
    t1 = verdict.get("tier1_stability") or {}
    t2 = verdict.get("tier2_latency") or {}
    lines = [
        f"## Mock Fleet Scale Run: `{verdict.get('profile')}` — **{verdict.get('overall')}**",
        "",
        f"- **Tier 1 (gate):** `{t1.get('status')}`"
        + (f" — failures: {', '.join(t1['failures'])}" if t1.get("failures") else "")
        + (f" — unmeasured: {', '.join(t1['unmeasured'])}" if t1.get("unmeasured") else ""),
        f"- **Tier 2 (advisory):** `{t2.get('status')}`"
        + (f" — warnings: {', '.join(t2['warnings'])}" if t2.get("warnings") else "")
        + (f" — unmeasured: {', '.join(t2['unmeasured'])}" if t2.get("unmeasured") else ""),
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Restarts | {m.get('restarts')} |",
        f"| Unmocked egress | {m.get('unmocked_egress')} |",
        f"| Watcher peak RSS (MiB) | {m.get('watcher_rss_mib')} |",
        f"| Kube-proxy peak RSS (MiB) | {m.get('kube_proxy_rss_mib')} |",
        f"| Watcher sync (s) | {m.get('watcher_sync_seconds')} |",
        f"| Watcher resync after restart (s) | {m.get('watcher_resync_seconds')} |",
        f"| Paged pod walk ({m.get('paged_pod_walk_pods')} pods) (s) | {m.get('paged_pod_walk_seconds')} |",
        f"| Broker threads (before / after stop / after restart) | "
        f"{m.get('broker_threads_before_restart')} / {m.get('broker_threads_after_stop')} / {m.get('broker_threads_after_restart')} |",
        f"| Broker FDs (before / after stop / after restart) | "
        f"{m.get('broker_fds_before_restart')} / {m.get('broker_fds_after_stop')} / {m.get('broker_fds_after_restart')} |",
    ]
    return "\n".join(lines) + "\n"


def collect(args: argparse.Namespace) -> dict[str, Any]:
    profile = mock_fleet.load_profile(args.profile)
    with tempfile.TemporaryDirectory(prefix="mock-fleet-collect-") as tmp, contextlib.ExitStack() as stack:
        tmp_path = Path(tmp)
        bin_dir = Path(args.bin_dir) if args.bin_dir else (tmp_path / "bin")
        bins = _binary_paths(bin_dir, skip_build=args.skip_build)

        home_dir = tmp_path / "home"
        home_dir.mkdir()
        cp_state = tmp_path / "cp-state"
        cp_state.mkdir()

        ca_cert = tmp_path / "mock-fleet-ca.crt"
        token_file = tmp_path / "sa.token"
        token_file.write_text(MOCK_BEARER_PLACEHOLDER, encoding="utf-8")
        adc_file = tmp_path / "adc.json"
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(
            json.dumps({"blockedMessage": MOCK_POLICY_BLOCKED_MESSAGE, "rules": []}),
            encoding="utf-8",
        )

        kp_cert = tmp_path / "tls.crt"
        kp_key = tmp_path / "tls.key"
        _generate_tls_cert(kp_cert, kp_key)
        auth_stub, auth_stub_port = _start_auth_stub(kp_cert, kp_key)

        proxy_port = _free_port()
        admin_port = _free_port()
        cp_port = _free_port()
        cp_health_port = _free_port()
        watcher_metrics_port = _free_port()
        kp_port = _free_port()
        kp_metrics_port = _free_port()

        managed_procs: list[subprocess.Popen[Any]] = []
        restarts = 0
        try:
            mf_log = stack.enter_context((tmp_path / "mock-fleet.log").open("w", encoding="utf-8"))
            mf_proc = subprocess.Popen(
                [
                    str(bins[BINARY_MOCK_FLEET]),
                    f"-proxy-addr={LOOPBACK_HOST}:{proxy_port}",
                    f"-admin-addr={LOOPBACK_HOST}:{admin_port}",
                    f"-ca-cert-out={ca_cert}",
                ],
                stdout=mf_log,
                stderr=subprocess.STDOUT,
            )
            managed_procs.append(mf_proc)
            admin_url = f"http://{LOOPBACK_HOST}:{admin_port}"
            _wait_http(f"{admin_url}/healthz", proc=mf_proc)

            applied = mock_fleet.apply_profile_to_admin(admin_url, profile, chaos=args.chaos)
            applied_cfg = applied["applied_config"]
            project_id = str(applied_cfg["project_id"])
            location = str(applied_cfg["location"])
            clusters = int(applied_cfg["clusters"])
            cluster_domain = str(applied_cfg.get("cluster_domain") or DEFAULT_CLUSTER_DOMAIN)

            # Synthetic ADC fixture for local mock-fleet oauth2 stub; no real credential.
            adc_payload = {
                "type": "authorized_user",
                "client_id": MOCK_ADC_CLIENT_LABEL,
                "client_secret": MOCK_ADC_PLACEHOLDER,
                "refresh_token": MOCK_ADC_PLACEHOLDER,
                "quota_project_id": project_id,
            }
            adc_file.write_text(json.dumps(adc_payload), encoding="utf-8")

            profiles_dir = tmp_path / "profiles"
            write_cluster_profiles(profiles_dir, project_id=project_id, location=location, clusters=clusters)

            proxy_url = f"http://{LOOPBACK_HOST}:{proxy_port}"
            base_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home_dir),
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "NO_PROXY": NO_PROXY_LOOPBACK,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "no_proxy": NO_PROXY_LOOPBACK,
                "SSL_CERT_FILE": str(ca_cert),
                "REQUESTS_CA_BUNDLE": str(ca_cert),
                "GOOGLE_APPLICATION_CREDENTIALS": str(adc_file),
                "GCE_METADATA_HOST": f"{LOOPBACK_HOST}:{admin_port}",
            }

            cp_env = {
                **base_env,
                "PYTHONPATH": str(REPO_ROOT / "agents" / "platform" / "scripts"),
                "CREDENTIAL_PROXY_ROLE": "broker",
                "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
                "CREDENTIAL_PROXY_ALLOWED_CALLERS": WATCHER_SA_USER,
                "CREDENTIAL_PROXY_AUDIENCE": SHELL_AUDIENCE,
                "CREDENTIAL_PROXY_CHAT_AUDIENCE": CHAT_AUDIENCE,
                "CREDENTIAL_PROXY_WATCHER_AUDIENCE": WATCHER_AUDIENCE,
                "KUBERNETES_SERVICE_HOST": LOOPBACK_HOST,
                "KUBERNETES_SERVICE_PORT": str(auth_stub_port),
                "CREDENTIAL_PROXY_KUBE_CA_FILE": str(kp_cert),
                "CREDENTIAL_PROXY_KUBE_TOKEN_FILE": str(token_file),
                "CREDENTIAL_PROXY_STATE_DIR": str(cp_state),
                "CREDENTIAL_PROXY_POLICY": str(policy_file),
                "CREDENTIAL_PROXY_HEALTH_PORT": str(cp_health_port),
                "CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE": str(ca_cert),
            }
            cp_log = stack.enter_context((tmp_path / "credential-proxy.log").open("w", encoding="utf-8"))
            cp_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "agents" / "platform" / "scripts" / "credential_proxy.py"),
                    "--host", LOOPBACK_HOST,
                    "--port", str(cp_port),
                    "--policy", str(policy_file),
                    "--state-dir", str(cp_state),
                    "--health-port", str(cp_health_port),
                ],
                env=cp_env,
                stdout=cp_log,
                stderr=subprocess.STDOUT,
            )
            managed_procs.append(cp_proc)
            _wait_http(f"http://{LOOPBACK_HOST}:{cp_health_port}/healthz", proc=cp_proc)

            watcher_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home_dir),
                "GOMAXPROCS": WATCHER_GOMAXPROCS,
                "EVENT_WATCHER_MEMORY_LIMIT_BYTES": WATCHER_MEMORY_LIMIT_BYTES,
                "WATCHER_BROKER_URL": f"http://{LOOPBACK_HOST}:{cp_port}",
                "WATCHER_BROKER_TOKEN_FILE": str(token_file),
            }

            def start_watcher(log_name: str) -> subprocess.Popen[Any]:
                w_log = stack.enter_context((tmp_path / log_name).open("w", encoding="utf-8"))
                proc = subprocess.Popen(
                    [
                        str(bins[BINARY_WATCHER]),
                        "--profiles-dir", str(profiles_dir),
                        "--dry-run",
                        "--metrics-addr", f"{LOOPBACK_HOST}:{watcher_metrics_port}",
                        "--fleet-shape-interval", WATCHER_FLEET_SHAPE_INTERVAL,
                        "--dedup-window", WATCHER_DEDUP_WINDOW,
                        "--profiles-rescan", WATCHER_PROFILES_RESCAN,
                    ],
                    env=watcher_env,
                    stdout=w_log,
                    stderr=subprocess.STDOUT,
                )
                managed_procs.append(proc)
                return proc

            w_proc = start_watcher("watcher-0.log")
            sync_s, watcher_rss_mib = _wait_watcher_sync(
                w_proc,
                metrics_port=watcher_metrics_port,
                expected_clusters=clusters,
                timeout=args.sync_timeout,
            )
            threads_before, fds_before = read_proc_threads_and_fds(cp_proc.pid)
            threads_after_stop = threads_before
            fds_after_stop = fds_before
            threads_after_restart = threads_before
            fds_after_restart = fds_before
            resync_s = sync_s

            for cycle in range(1, args.restart_cycles + 1):
                _stop_proc(w_proc)
                time.sleep(RESTART_STOP_SETTLE_SECONDS)
                threads_after_stop, fds_after_stop = read_proc_threads_and_fds(cp_proc.pid)
                w_proc = start_watcher(f"watcher-{cycle}.log")
                resync_s, cycle_rss = _wait_watcher_sync(
                    w_proc,
                    metrics_port=watcher_metrics_port,
                    expected_clusters=clusters,
                    timeout=args.sync_timeout,
                )
                watcher_rss_mib = _max_mib(watcher_rss_mib, cycle_rss)
                sync_s = max(sync_s, resync_s)
                threads_after_restart, fds_after_restart = read_proc_threads_and_fds(cp_proc.pid)

            mock_fleet.trigger_runtime_chaos(admin_url)
            time.sleep(CHAOS_SETTLE_SECONDS)
            if w_proc.poll() is not None:
                restarts += 1
            else:
                hwm, rss = read_proc_rss_mib(w_proc.pid)
                watcher_rss_mib = _max_mib(watcher_rss_mib, hwm, rss)
                _stop_proc(w_proc)

            kp_env = {**base_env, "OTEL_SDK_DISABLED": "true"}
            kp_log = stack.enter_context((tmp_path / "kube-proxy.log").open("w", encoding="utf-8"))
            kp_proc = subprocess.Popen(
                [
                    str(bins[BINARY_KUBE_PROXY]),
                    f"--listen-addr={LOOPBACK_HOST}:{kp_port}",
                    f"--metrics-port={kp_metrics_port}",
                    f"--tls-cert-file={kp_cert}",
                    f"--tls-key-file={kp_key}",
                    "--auth-mode=none",
                    f"--kube-api-server=https://c-0001.{cluster_domain}",
                    f"--kube-ca-file={ca_cert}",
                    f"--kube-token-file={token_file}",
                ],
                env=kp_env,
                stdout=kp_log,
                stderr=subprocess.STDOUT,
            )
            managed_procs.append(kp_proc)
            _wait_http(f"https://{LOOPBACK_HOST}:{kp_port}/_kube_proxy/healthz", cafile=kp_cert, proc=kp_proc)

            walk_s, total_pods = _paged_pod_walk(
                kp_port=kp_port,
                kp_cert=kp_cert,
                project_id=project_id,
                location=location,
                clusters=clusters,
                page_limit=args.pod_page_limit,
                workers=args.pod_walk_workers,
            )
            kp_hwm, kp_rss = read_proc_rss_mib(kp_proc.pid)
            kube_proxy_rss_mib = _max_mib(kp_hwm, kp_rss)
            if kp_proc.poll() is not None:
                restarts += 1
            _stop_proc(kp_proc)

            if cp_proc.poll() is not None:
                restarts += 1
            if mf_proc.poll() is not None:
                restarts += 1

            stats = mock_fleet._admin_request(admin_url, mock_fleet.ADMIN_STATS_PATH)
            unmocked_egress = mock_fleet.read_unmocked_egress(admin_url)

            measurements: dict[str, Any] = {
                "restarts": restarts,
                "unmocked_egress": unmocked_egress,
                "watcher_rss_mib": round(watcher_rss_mib, MIB_DIGITS) if watcher_rss_mib is not None else None,
                "kube_proxy_rss_mib": round(kube_proxy_rss_mib, MIB_DIGITS) if kube_proxy_rss_mib is not None else None,
                "watcher_sync_seconds": round(sync_s, SECONDS_DIGITS),
                "watcher_resync_seconds": round(resync_s, SECONDS_DIGITS),
                "watcher_restart_cycles": args.restart_cycles,
                "paged_pod_walk_seconds": round(walk_s, SECONDS_DIGITS),
                "paged_pod_walk_pods": total_pods,
                "clusters_active": stats.get("clusters_active"),
                "broker_threads_before_restart": threads_before,
                "broker_threads_after_stop": threads_after_stop,
                "broker_threads_after_restart": threads_after_restart,
                "broker_fds_before_restart": fds_before,
                "broker_fds_after_stop": fds_after_stop,
                "broker_fds_after_restart": fds_after_restart,
            }
            if args.measurements_out:
                out_path = Path(args.measurements_out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(measurements, indent=mock_fleet.JSON_INDENT) + "\n",
                    encoding="utf-8",
                )
            verdict = mock_fleet.evaluate_verdict(profile, measurements)
            output = json.dumps(verdict, indent=mock_fleet.JSON_INDENT, allow_nan=False)
            if args.verdict_out:
                verdict_path = Path(args.verdict_out)
                verdict_path.parent.mkdir(parents=True, exist_ok=True)
                verdict_path.write_text(output + "\n", encoding="utf-8")
            if args.summary_out:
                summary_path = Path(args.summary_out)
                summary_path.parent.mkdir(parents=True, exist_ok=True)
                with summary_path.open("a", encoding="utf-8") as fh:
                    fh.write(format_summary(verdict))
            return verdict
        except Exception:
            for log_path in sorted(tmp_path.glob("*.log")):
                try:
                    tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL_LINES:])
                except OSError:
                    continue
                if tail:
                    print(f"--- {log_path.name} (tail) ---\n{tail}", file=sys.stderr)
            raise
        finally:
            auth_stub.shutdown()
            auth_stub.server_close()
            for proc in managed_procs:
                _stop_proc(proc)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run and grade a mock-fleet scale profile locally or in CI.")
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="Profile name under bench/scale/mock-profiles/ or YAML path.")
    parser.add_argument("--measurements-out", default="", help="Optional path to write the collected measurements JSON.")
    parser.add_argument("--verdict-out", default="", help="Optional path to write the two-tier verdict JSON.")
    parser.add_argument("--summary-out", default="", help="Optional path to append a Markdown summary (e.g. GITHUB_STEP_SUMMARY).")
    parser.add_argument("--bin-dir", default="", help="Optional directory for Go binaries (built unless --skip-build).")
    parser.add_argument("--skip-build", action="store_true", help="Reuse prebuilt binaries in --bin-dir.")
    parser.add_argument("--chaos", action="store_true", help="Apply chaos config overrides (429s + oversize Pub/Sub) when starting.")
    parser.add_argument("--restart-cycles", type=int, default=DEFAULT_RESTART_CYCLES, help="Watcher restart cycles to run.")
    parser.add_argument("--pod-page-limit", type=int, default=DEFAULT_POD_PAGE_LIMIT, help="Page size for the kube-proxy pod walk.")
    parser.add_argument("--pod-walk-workers", type=int, default=DEFAULT_POD_WALK_WORKERS, help="Concurrent workers for the pod walk.")
    parser.add_argument("--sync-timeout", type=float, default=DEFAULT_SYNC_TIMEOUT_SECONDS, help="Seconds to wait for watcher sync.")
    parser.add_argument("--allow-unmeasured", action="store_true", help="Exit 0 when overall verdict is UNMEASURED.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.restart_cycles < MIN_RESTART_CYCLES:
        print("mock_fleet_collect: --restart-cycles must be >= 0", file=sys.stderr)
        return mock_fleet.EXIT_USAGE
    if args.pod_page_limit < MIN_PAGE_LIMIT or args.pod_walk_workers < MIN_WALK_WORKERS:
        print("mock_fleet_collect: --pod-page-limit and --pod-walk-workers must be >= 1", file=sys.stderr)
        return mock_fleet.EXIT_USAGE
    if not math.isfinite(args.sync_timeout) or args.sync_timeout <= 0:
        print("mock_fleet_collect: --sync-timeout must be a finite number > 0", file=sys.stderr)
        return mock_fleet.EXIT_USAGE
    try:
        verdict = collect(args)
    except Exception as err:
        print(f"mock_fleet_collect: {' '.join(str(err).split()) or type(err).__name__}", file=sys.stderr)
        return mock_fleet.EXIT_USAGE
    print(json.dumps(verdict, indent=mock_fleet.JSON_INDENT, allow_nan=False))
    overall = verdict["overall"]
    if overall == mock_fleet.VERDICT_PASS or (overall == mock_fleet.VERDICT_UNMEASURED and args.allow_unmeasured):
        return mock_fleet.EXIT_VERDICT_PASS
    return mock_fleet.EXIT_VERDICT_FAIL


if __name__ == "__main__":
    sys.exit(main())
