#!/usr/bin/env python3
"""Run the chart's LiteLLM gateway pod under Docker against a fake model server
behind a private CA, and check what core-agent's Gemini-native routes get.

This is the openai_compatible check for #8637. It renders the chart with
``litellm.modelProvider=openai_compatible``, a CA Secret and
``litellm.openaiCompatible.trustCAProcessWide=true`` (left out for a chart
that predates the value, whose schema would refuse it), then runs the
rendered gateway pod as the kubelet would: the init containers first, then the
gateway, from the rendered image (the chart's pinned digest), command, args,
environment and mounts. The ConfigMap, the CA Secret and the emptyDirs become
host directories. Nothing about the pod is written here by hand, so the check
follows the chart.

The fake server (fake_openai.py) runs on the host with a certificate from a CA
made for this run, and the pod shares the host's network. Two gateway runs:

- **chart**: the pod as rendered. The chat route (ssl_verify) and the Gemini
  route (the combined trust file) both reach the server. A streamed tool call
  with valid arguments comes back as a functionCall. A streamed tool call whose
  arguments never parse is dropped, the known LiteLLM gap the README names; the
  check asserts that it still is, so a LiteLLM bump that fixes it fails here
  and the caveat gets removed with it.
- **control**: the same pod without SSL_CERT_FILE and REQUESTS_CA_BUNDLE, which
  is the gateway's environment with trustCAProcessWide off (the default), and
  before the chart could append the server's CA to the combined file. The chat route still works; the Gemini route fails TLS
  and never reaches the server. That is the defect, shown on every run.

``--chart`` points at another chart directory, such as one extracted from an
older commit; ``--expect-gemini-tls-failure`` then expects the chart run to
fail the way the control does.

Needs docker, helm, openssl and PyYAML. Exit status 0 when every expectation
holds; the summary names each one.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fake_openai  # noqa: E402

REPO_ROOT = HERE.parents[1]
DEFAULT_CHART = REPO_ROOT / "charts" / "kube-agents"
RELEASE = "tls-check"
NAMESPACE = "kubeagents-system"
GATEWAY_DEPLOYMENT = "litellm"
GATEWAY_CONFIGMAP = "litellm-config"
CA_SECRET = "fake-model-server-ca"
CA_KEY = "ca.crt"
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8443
API_BASE = f"https://{SERVER_HOST}:{SERVER_PORT}/v1"
MODEL_ALIAS = "model-default"
TRUST_ENVS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
# Values the gateway pod reads from Secrets the check does not create. The
# master key is made per run; the upstream key is a placeholder the fake
# server ignores.
SECRET_ENV_VALUES = {"HOSTED_VLLM_API_KEY": "fake-upstream-key"}
READY_TIMEOUT_SECONDS = 240
REQUEST_TIMEOUT_SECONDS = 60
TOOL_DECLARATION = {
    "functionDeclarations": [
        {
            "name": fake_openai.TOOL_NAME,
            "description": "List Kubernetes resources.",
            "parameters": {"type": "object", "properties": {"resource": {"type": "string"}}, "required": ["resource"]},
        }
    ]
}


def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


# --- certificates -----------------------------------------------------------


def make_certificates(directory: pathlib.Path) -> dict[str, pathlib.Path]:
    """A CA made for this run and a server certificate it signs for SERVER_HOST.

    Python 3.13's default context verifies strictly (VERIFY_X509_STRICT), so
    the CA carries a critical basicConstraints and both carry key identifiers.
    """
    paths = {name: directory / name for name in ("ca.key", "ca.crt", "server.key", "server.csr", "server.crt", "ext.cnf")}
    steps = [
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(paths["ca.key"]), "-out", str(paths["ca.crt"]), "-subj", "/CN=kube-agents tls-check CA",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign",
         "-addext", "subjectKeyIdentifier=hash"],
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(paths["server.key"]), "-out", str(paths["server.csr"]), "-subj", "/CN=fake-model-server"],
    ]
    for step in steps:
        result = run(step)
        if result.returncode != 0:
            raise SystemExit(f"openssl failed: {' '.join(step[:3])}: {result.stderr.strip()}")
    paths["ext.cnf"].write_text(
        f"subjectAltName=IP:{SERVER_HOST},DNS:localhost\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid:always\n"
    )
    sign = ["openssl", "x509", "-req", "-in", str(paths["server.csr"]), "-CA", str(paths["ca.crt"]),
            "-CAkey", str(paths["ca.key"]), "-CAcreateserial", "-days", "2", "-out", str(paths["server.crt"]),
            "-extfile", str(paths["ext.cnf"])]
    result = run(sign)
    if result.returncode != 0:
        raise SystemExit(f"openssl failed to sign the server certificate: {result.stderr.strip()}")
    return paths


# --- the rendered pod -------------------------------------------------------


# The opt-in that puts the server's CA in the combined trust file. A chart from
# before it has no such value, and its schema refuses an unknown one.
PROCESS_WIDE_VALUE = "trustCAProcessWide"


def render(chart: pathlib.Path) -> list[dict]:
    cmd = [
        "helm", "template", RELEASE, str(chart), "--namespace", NAMESPACE,
        "--set", "platformAgent.harness.projectId=tls-check",
        "--set", "platformAgent.harness.clusterName=tls-check",
        "--set", "platformAgent.harness.location=us-central1",
        "--set", "litellm.modelProvider=openai_compatible",
        "--set", f"litellm.modelDefaultName={fake_openai.MODEL}",
        "--set", f"litellm.openaiCompatible.apiBase={API_BASE}",
        "--set", f"litellm.openaiCompatible.egressCIDRs={{{SERVER_HOST}/32}}",
        "--set", f"litellm.openaiCompatible.caBundleSecretRef.name={CA_SECRET}",
    ]
    values = yaml.safe_load((chart / "values.yaml").read_text(encoding="utf-8")) or {}
    if PROCESS_WIDE_VALUE in ((values.get("litellm") or {}).get("openaiCompatible") or {}):
        cmd += ["--set", f"litellm.openaiCompatible.{PROCESS_WIDE_VALUE}=true"]
    result = run(cmd)
    if result.returncode != 0:
        raise SystemExit(f"helm template failed: {result.stderr.strip()}")
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


def find(docs: list[dict], kind: str, name: str) -> dict:
    for doc in docs:
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise SystemExit(f"the render has no {kind} {name}")


@dataclass
class PodFiles:
    """Host directories standing in for the pod's volumes."""

    root: pathlib.Path
    configmaps: dict[str, dict[str, str]]
    secrets: dict[str, dict[str, str]]
    dirs: dict[str, pathlib.Path] = field(default_factory=dict)

    def build(self, volumes: list[dict]) -> None:
        for volume in volumes:
            name = volume["name"]
            target = self.root / "volumes" / name
            target.mkdir(parents=True)
            if "configMap" in volume:
                data = self.configmaps.get(volume["configMap"]["name"])
                if data is None:
                    raise SystemExit(f"volume {name}: ConfigMap {volume['configMap']['name']} is not in the render")
                for key, text in data.items():
                    (target / key).write_text(text)
            elif "secret" in volume:
                source = volume["secret"]
                data = self.secrets.get(source["secretName"])
                if data is None:
                    if not source.get("optional"):
                        raise SystemExit(f"volume {name}: no content for required Secret {source['secretName']}")
                    data = {}
                items = source.get("items") or [{"key": key, "path": key} for key in data]
                for item in items:
                    if item["key"] in data:
                        (target / item["path"]).write_text(data[item["key"]])
                    elif not source.get("optional"):
                        raise SystemExit(f"volume {name}: Secret {source['secretName']} has no key {item['key']}")
                for path in target.iterdir():
                    path.chmod(0o444)
            elif "emptyDir" in volume:
                target.chmod(0o777)
            else:
                raise SystemExit(f"volume {name}: kind {sorted(set(volume) - {'name'})} is not handled")
            self.dirs[name] = target

    def mount_args(self, container: dict) -> list[str]:
        args: list[str] = []
        for mount in container.get("volumeMounts") or []:
            source = self.dirs[mount["name"]]
            if mount.get("subPath"):
                source = source / mount["subPath"]
            mode = "ro" if mount.get("readOnly") else "rw"
            args += ["-v", f"{source}:{mount['mountPath']}:{mode}"]
        return args


def env_args(container: dict, master_key: str, drop: tuple[str, ...] = ()) -> list[str]:
    args: list[str] = []
    for entry in container.get("env") or []:
        name = entry["name"]
        if name in drop:
            continue
        if "value" in entry:
            value = entry["value"]
        elif "secretKeyRef" in entry.get("valueFrom", {}):
            ref = entry["valueFrom"]["secretKeyRef"]
            if name == "LITELLM_MASTER_KEY":
                value = master_key
            elif name in SECRET_ENV_VALUES:
                value = SECRET_ENV_VALUES[name]
            elif ref.get("optional"):
                continue
            else:
                raise SystemExit(f"env {name}: no value for required Secret key {ref.get('name')}/{ref.get('key')}")
        else:
            raise SystemExit(f"env {name}: source {sorted(entry.get('valueFrom') or {})} is not handled")
        args += ["-e", f"{name}={value}"]
    return args


def docker_run_args(container: dict, pod: dict, files: PodFiles, extra: list[str]) -> list[str]:
    security = pod.get("securityContext") or {}
    args = ["docker", "run", "--network", "host"]
    user = security.get("runAsUser")
    if user is not None:
        args += ["--user", f"{user}:{security.get('runAsGroup', user)}"]
    if (container.get("securityContext") or {}).get("readOnlyRootFilesystem"):
        args.append("--read-only")
    args += files.mount_args(container) + extra
    command = container.get("command") or []
    if command:
        args += ["--entrypoint", command[0], container["image"], *command[1:]]
    else:
        args.append(container["image"])
    args += container.get("args") or []
    return args


# --- talking to the gateway -------------------------------------------------


def gateway_port(container: dict) -> int:
    args = container.get("args") or []
    return int(args[args.index("--port") + 1]) if "--port" in args else 4000


def post(url: str, body: dict, key: str) -> tuple[int, str]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        return 0, str(error)


def readiness_path(container: dict) -> str:
    """The path the rendered readinessProbe asks, so the check waits as the kubelet would."""
    probe = (container.get("readinessProbe") or {}).get("httpGet") or {}
    return probe.get("path") or "/health/readiness"


def wait_ready(base: str, path: str, name: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        # Running first: with host networking, an answer from a gateway this
        # container failed to replace must not count as this one's.
        state = run(["docker", "inspect", "-f", "{{.State.Running}}", name])
        if state.stdout.strip() != "true":
            break
        try:
            with urllib.request.urlopen(f"{base}{path}", timeout=5) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2)
    logs = run(["docker", "logs", "--tail", "80", name])
    raise SystemExit(f"gateway {name} never became ready:\n{logs.stdout}{logs.stderr}")


def gemini_objects(text: str, streamed: bool) -> list[dict]:
    """The JSON objects of a generateContent answer, streamed (SSE) or not.

    A line or body that is not JSON becomes ``{"unparsed": <text>}``, so the
    caller records a failure instead of the check stopping on a traceback.
    """
    payloads: list[str] = []
    if streamed:
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:"):].strip()
                if payload and payload != "[DONE]":
                    payloads.append(payload)
    else:
        payloads.append(text)
    objects: list[dict] = []
    for payload in payloads:
        try:
            loaded = json.loads(payload)
        except ValueError:
            objects.append({"unparsed": payload[:200]})
            continue
        for item in loaded if isinstance(loaded, list) else [loaded]:
            objects.append(item if isinstance(item, dict) else {"unparsed": str(item)[:200]})
    return objects


def gemini_parts(text: str, streamed: bool) -> list[dict]:
    """Every content part in a generateContent answer, streamed (SSE) or not."""
    parts: list[dict] = []
    for obj in gemini_objects(text, streamed):
        for candidate in obj.get("candidates") or []:
            parts.extend((candidate.get("content") or {}).get("parts") or [])
    return parts


def gemini_problems(text: str, streamed: bool) -> list[dict]:
    """Objects in the answer that carry an error or did not parse."""
    return [obj for obj in gemini_objects(text, streamed) if "error" in obj or "unparsed" in obj]


def gemini_body(scenario: str, tools: bool) -> dict:
    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": f"{fake_openai.MARKER_PREFIX}{scenario}"}]}],
    }
    if tools:
        body["tools"] = [TOOL_DECLARATION]
    return body


# --- the checks -------------------------------------------------------------


@dataclass
class Outcome:
    name: str
    passed: bool
    detail: str


def check_gateway(base: str, key: str, server: fake_openai.FakeServer, expect_gemini_tls_failure: bool) -> list[Outcome]:
    outcomes: list[Outcome] = []

    def record(name: str, passed: bool, detail: str) -> None:
        outcomes.append(Outcome(name, passed, detail))

    # 1. The chat route: ssl_verify on the model entries. Works either way.
    server.clear()
    status, text = post(
        f"{base}/v1/chat/completions",
        {"model": MODEL_ALIAS, "messages": [{"role": "user", "content": f"{fake_openai.MARKER_PREFIX}text"}]},
        key,
    )
    answer = ""
    if status == 200:
        try:
            answer = json.loads(text)["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError):
            answer = ""
    record("chat route reaches the server (ssl_verify)", status == 200 and fake_openai.TEXT_ANSWER in answer,
           f"status {status}, server saw {len(server.seen())} request(s)")

    # 2. The Gemini route core-agent calls: the combined trust file.
    server.clear()
    status, text = post(f"{base}/v1beta/models/{MODEL_ALIAS}:generateContent", gemini_body("text", tools=False), key)
    reached = len(server.seen())
    texts = [part.get("text", "") for part in gemini_parts(text, streamed=False)] if status == 200 else []
    texts = [t for t in texts if isinstance(t, str)]
    answered = status == 200 and any(fake_openai.TEXT_ANSWER in t for t in texts)
    if expect_gemini_tls_failure:
        # The gateway's error names the verification failure; matched on the
        # OpenSSL reason alone, so no other text of the reply is relied on.
        tls = "certificate verify failed" in text.lower()
        record("generateContent fails TLS and never reaches the server", not answered and reached == 0 and tls,
               f"status {status}, server saw {reached} request(s), certificate error named: {tls}")
        return outcomes
    record("generateContent reaches the server and returns its text", answered and reached == 1,
           f"status {status}, server saw {reached} request(s)")

    # 3. A streamed tool call with valid arguments comes back as a functionCall.
    url = f"{base}/v1beta/models/{MODEL_ALIAS}:streamGenerateContent?alt=sse"
    server.clear()
    status, text = post(url, gemini_body("tool-ok", tools=True), key)
    calls = [part["functionCall"] for part in gemini_parts(text, streamed=True) if "functionCall" in part] if status == 200 else []
    good = [c for c in calls if c.get("name") == fake_openai.TOOL_NAME and c.get("args") == {"resource": "pods"}]
    problems = gemini_problems(text, streamed=True)
    record("streamed tool call with valid arguments arrives as a functionCall", len(good) == 1 and not problems,
           f"status {status}, {len(calls)} functionCall part(s), {len(problems)} error or unparsed object(s), "
           f"server saw {len(server.seen())} request(s)")

    # 4. Known gap: a streamed tool call whose arguments never parse is dropped.
    server.clear()
    status, text = post(url, gemini_body("tool-bad-json", tools=True), key)
    reached = len(server.seen())
    calls = [part["functionCall"] for part in gemini_parts(text, streamed=True) if "functionCall" in part] if status == 200 else []
    problems = gemini_problems(text, streamed=True)
    record(
        "known gap: streamed tool call with malformed arguments is dropped silently",
        status == 200 and reached == 1 and not calls and not problems,
        f"status {status}, {len(calls)} functionCall part(s), {len(problems)} error or unparsed object(s), "
        f"server saw {reached} request(s); "
        "if a functionCall or an error now arrives, LiteLLM changed: update the README caveat",
    )
    return outcomes


def run_gateway(label: str, pod: dict, files: PodFiles, master_key: str, drop: tuple[str, ...]) -> str:
    """Runs the init containers to completion, then starts the gateway. Returns its container name."""
    for init in pod.get("initContainers") or []:
        result = run(docker_run_args(init, pod, files, ["--rm"]))
        if result.returncode != 0:
            raise SystemExit(f"{label}: init container {init['name']} failed:\n{result.stdout}{result.stderr}")
        print(f"{label}: init container {init['name']} ran", flush=True)
    gateway = pod["containers"][0]
    name = f"tls-check-{label}-{secrets.token_hex(3)}"
    args = docker_run_args(gateway, pod, files, ["-d", "--name", name] + env_args(gateway, master_key, drop))
    result = run(args)
    if result.returncode != 0:
        raise SystemExit(f"{label}: the gateway did not start: {result.stderr.strip()}")
    return name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--chart", type=pathlib.Path, default=DEFAULT_CHART)
    parser.add_argument("--expect-gemini-tls-failure", action="store_true",
                        help="expect the chart run to fail TLS on generateContent, as a chart without the server's CA in its trust file does")
    parser.add_argument("--summary", type=pathlib.Path, help="write the outcomes here as JSON")
    options = parser.parse_args(argv)

    for tool in ("docker", "helm", "openssl"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} is not on PATH")

    docs = render(options.chart)
    deployment = find(docs, "Deployment", GATEWAY_DEPLOYMENT)
    pod = deployment["spec"]["template"]["spec"]
    configmap = find(docs, "ConfigMap", GATEWAY_CONFIGMAP)
    image = pod["containers"][0]["image"]
    print(f"gateway image: {image}", flush=True)
    pulled = run(["docker", "pull", image])
    if pulled.returncode != 0:
        raise SystemExit(f"docker pull failed: {pulled.stderr.strip()}")

    results: dict[str, list[Outcome]] = {}
    with tempfile.TemporaryDirectory(prefix="litellm-tls-check-") as tmp:
        root = pathlib.Path(tmp)
        os.chmod(root, 0o755)
        certs_dir = root / "certs"
        certs_dir.mkdir()
        certs = make_certificates(certs_dir)
        server = fake_openai.FakeServer(SERVER_HOST, SERVER_PORT, str(certs["server.crt"]), str(certs["server.key"])).start()
        master_key = "sk-" + secrets.token_urlsafe(24)
        runs = [("chart", (), options.expect_gemini_tls_failure), ("control", TRUST_ENVS, True)]
        try:
            for label, drop, expect_failure in runs:
                files = PodFiles(
                    root=root / label,
                    configmaps={GATEWAY_CONFIGMAP: configmap["data"]},
                    secrets={CA_SECRET: {CA_KEY: certs["ca.crt"].read_text()}},
                )
                files.build(pod["volumes"])
                name = run_gateway(label, pod, files, master_key, drop)
                try:
                    base = f"http://127.0.0.1:{gateway_port(pod['containers'][0])}"
                    wait_ready(base, readiness_path(pod["containers"][0]), name)
                    results[label] = check_gateway(base, master_key, server, expect_failure)
                    if not all(o.passed for o in results[label]):
                        logs = run(["docker", "logs", "--tail", "60", name])
                        print(f"--- {label} gateway log (tail) ---\n{logs.stdout}{logs.stderr}", flush=True)
                finally:
                    removed = run(["docker", "rm", "-f", name])
                    if removed.returncode != 0:
                        # The next run shares the host's network and port.
                        raise SystemExit(f"{label}: could not remove {name}: {removed.stderr.strip()}")
        finally:
            server.stop()

    failed = False
    for label, outcomes in results.items():
        for outcome in outcomes:
            mark = "PASS" if outcome.passed else "FAIL"
            failed |= not outcome.passed
            print(f"{mark} [{label}] {outcome.name} ({outcome.detail})")
    if options.summary:
        options.summary.write_text(json.dumps(
            {label: [o.__dict__ for o in outcomes] for label, outcomes in results.items()}, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
