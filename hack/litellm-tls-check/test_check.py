"""Unit tests for the LiteLLM TLS check's pieces that need no Docker.

The check itself runs in .github/workflows/litellm-tls-check.yml. These hold
the fake server's answers and the pod-to-docker translation to what the check
relies on, so a broken harness fails here rather than as a confusing red there.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check  # noqa: E402
import fake_openai  # noqa: E402


def _post(port: int, body: dict) -> tuple[int, str, str]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, "", error.read().decode()


def _streamed_arguments(text: str) -> str:
    pieces = []
    for line in text.splitlines():
        payload = line[len("data: "):] if line.startswith("data: ") else ""
        if payload and payload != "[DONE]":
            for choice in json.loads(payload)["choices"]:
                for call in choice["delta"].get("tool_calls") or []:
                    pieces.append(call["function"].get("arguments", ""))
    return "".join(pieces)


class FakeServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = fake_openai.FakeServer("127.0.0.1", 0).start()
        self.addCleanup(self.server.stop)

    def _ask(self, scenario: str, stream: bool) -> tuple[int, str, str]:
        content = f"{fake_openai.MARKER_PREFIX}{scenario}"
        return _post(self.server.port, {"model": "m", "stream": stream, "messages": [{"role": "user", "content": content}]})

    def test_text_answers_pong_streamed_or_not(self) -> None:
        status, _, body = self._ask("text", stream=False)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], fake_openai.TEXT_ANSWER)
        status, kind, body = self._ask("text", stream=True)
        self.assertEqual((status, kind), (200, "text/event-stream"))
        self.assertIn(fake_openai.TEXT_ANSWER, body)
        self.assertTrue(body.endswith("data: [DONE]\n\n"))

    def test_the_valid_call_streams_in_two_pieces_that_parse_together(self) -> None:
        status, _, body = self._ask("tool-ok", stream=True)
        self.assertEqual(status, 200)
        arguments = _streamed_arguments(body)
        self.assertEqual(json.loads(arguments), {"resource": "pods"})
        self.assertIn('"finish_reason": "tool_calls"', body)

    def test_the_malformed_call_never_parses(self) -> None:
        status, _, body = self._ask("tool-bad-json", stream=True)
        self.assertEqual(status, 200)
        arguments = _streamed_arguments(body)
        for end in range(1, len(arguments) + 1):
            with self.subTest(prefix=arguments[:end]), self.assertRaises(ValueError):
                json.loads(arguments[:end])

    def test_a_request_without_a_marker_is_refused_and_recorded(self) -> None:
        status, _, _ = _post(self.server.port, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 400)
        self.assertEqual(self.server.seen(), [("/v1/chat/completions", None)])

    def test_scenario_names_are_not_read_as_each_other(self) -> None:
        self.assertEqual(fake_openai.scenario_of(b"SCENARIO:tool-bad-json"), "tool-bad-json")
        self.assertEqual(fake_openai.scenario_of(b"SCENARIO:tool-ok"), "tool-ok")
        self.assertIsNone(fake_openai.scenario_of(b"SCENARIO:"))


@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class CertificatesTest(unittest.TestCase):
    """The run's CA verifies the fake server under Python's strict default context."""

    def test_the_ca_verifies_the_server_and_the_public_roots_do_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs = check.make_certificates(pathlib.Path(tmp))
            server = fake_openai.FakeServer("127.0.0.1", 0, str(certs["server.crt"]), str(certs["server.key"])).start()
            self.addCleanup(server.stop)
            url = f"https://127.0.0.1:{server.port}/v1/models"
            context = ssl.create_default_context(cafile=str(certs["ca.crt"]))
            context.verify_flags |= ssl.VERIFY_X509_STRICT
            with urllib.request.urlopen(url, context=context, timeout=10) as response:
                self.assertEqual(json.loads(response.read())["data"][0]["id"], fake_openai.MODEL)
            with self.assertRaises(urllib.error.URLError) as caught:
                urllib.request.urlopen(url, context=ssl.create_default_context(), timeout=10)
            self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)

    def test_a_client_that_never_says_hello_does_not_stall_the_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs = check.make_certificates(pathlib.Path(tmp))
            server = fake_openai.FakeServer("127.0.0.1", 0, str(certs["server.crt"]), str(certs["server.key"])).start()
            self.addCleanup(server.stop)
            silent = socket.create_connection(("127.0.0.1", server.port))
            self.addCleanup(silent.close)
            context = ssl.create_default_context(cafile=str(certs["ca.crt"]))
            url = f"https://127.0.0.1:{server.port}/v1/models"
            with urllib.request.urlopen(url, context=context, timeout=5) as response:
                self.assertEqual(response.status, 200)


class GeminiPartsTest(unittest.TestCase):
    def test_streamed_and_whole_answers(self) -> None:
        chunk = {"candidates": [{"content": {"parts": [{"functionCall": {"name": "f", "args": {}}}]}}]}
        self.assertEqual(check.gemini_parts(f"data: {json.dumps(chunk)}\n\n", streamed=True),
                         [{"functionCall": {"name": "f", "args": {}}}])
        whole = {"candidates": [{"content": {"parts": [{"text": "pong"}]}}]}
        self.assertEqual(check.gemini_parts(json.dumps(whole), streamed=False), [{"text": "pong"}])
        self.assertEqual(check.gemini_parts(json.dumps([whole, whole]), streamed=False), [{"text": "pong"}] * 2)

    def test_errors_and_unparsed_lines_are_problems_not_tracebacks(self) -> None:
        text = 'data: {"error": {"code": 500}}\n\ndata: not json\n\ndata: {"candidates": []}\n\n'
        self.assertEqual(check.gemini_parts(text, streamed=True), [])
        problems = check.gemini_problems(text, streamed=True)
        self.assertEqual(len(problems), 2)
        self.assertEqual(check.gemini_problems("<html>", streamed=False), [{"unparsed": "<html>"}])


class EnvArgsTest(unittest.TestCase):
    CONTAINER = {
        "env": [
            {"name": "HOME", "value": "/tmp"},
            {"name": "LITELLM_MASTER_KEY", "valueFrom": {"secretKeyRef": {"name": "k", "key": "k"}}},
            {"name": "HOSTED_VLLM_API_KEY", "valueFrom": {"secretKeyRef": {"name": "c", "key": "c", "optional": True}}},
            {"name": "SESSION_KV_SALT", "valueFrom": {"secretKeyRef": {"name": "s", "key": "s", "optional": True}}},
            {"name": "SSL_CERT_FILE", "value": "/trust.pem"},
        ]
    }

    def test_values_secrets_and_drops(self) -> None:
        args = check.env_args(self.CONTAINER, "sk-run", drop=("SSL_CERT_FILE",))
        pairs = [args[i + 1] for i in range(0, len(args), 2)]
        self.assertEqual(pairs, ["HOME=/tmp", "LITELLM_MASTER_KEY=sk-run", "HOSTED_VLLM_API_KEY=fake-upstream-key"])

    def test_an_unhandled_source_stops_the_check(self) -> None:
        container = {"env": [{"name": "X", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}]}
        with self.assertRaises(SystemExit):
            check.env_args(container, "sk-run")

    def test_a_required_secret_without_a_value_stops_the_check(self) -> None:
        container = {"env": [{"name": "X", "valueFrom": {"secretKeyRef": {"name": "n", "key": "k"}}}]}
        with self.assertRaises(SystemExit):
            check.env_args(container, "sk-run")


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class RenderedPodTest(unittest.TestCase):
    """The check's translation of the pod the chart renders today."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = check.render(check.DEFAULT_CHART)
        cls.pod = check.find(cls.docs, "Deployment", check.GATEWAY_DEPLOYMENT)["spec"]["template"]["spec"]
        cls.configmap = check.find(cls.docs, "ConfigMap", check.GATEWAY_CONFIGMAP)

    def _files(self, root: pathlib.Path) -> check.PodFiles:
        files = check.PodFiles(
            root=root,
            configmaps={check.GATEWAY_CONFIGMAP: self.configmap["data"]},
            secrets={check.CA_SECRET: {check.CA_KEY: "PEM\n"}},
        )
        files.build(self.pod["volumes"])
        return files

    def test_the_init_container_runs_with_the_ca_and_a_writable_trust_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files = self._files(pathlib.Path(tmp))
            init = self.pod["initContainers"][0]
            args = check.docker_run_args(init, self.pod, files, ["--rm"])
            self.assertEqual(args[args.index("--entrypoint") + 1], "sh")
            self.assertIn("--read-only", args)
            self.assertEqual(args[args.index("--user") + 1], "1000:1000")
            mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
            self.assertIn(f"{files.dirs['openai-compatible-ca']}:/etc/litellm/openai-compatible-ca:ro", mounts)
            self.assertIn(f"{files.dirs['outbound-ca-trust']}:/etc/kube-agents/outbound-ca-trust:rw", mounts)
            self.assertEqual((files.dirs["openai-compatible-ca"] / check.CA_KEY).read_text(), "PEM\n")

    def test_the_gateway_keeps_its_image_args_and_subpath_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files = self._files(pathlib.Path(tmp))
            gateway = self.pod["containers"][0]
            args = check.docker_run_args(gateway, self.pod, files, [])
            self.assertNotIn("--entrypoint", args)
            self.assertEqual(args[-len(gateway["args"]) - 1:], [gateway["image"], *gateway["args"]])
            self.assertIn(f"{files.dirs['config-volume'] / 'config.yaml'}:/app/config.yaml:rw", args)
            self.assertEqual(check.gateway_port(gateway), 8080)
            self.assertEqual(check.readiness_path(gateway), gateway["readinessProbe"]["httpGet"]["path"])

    def test_the_control_run_drops_exactly_the_trust_file_variables(self) -> None:
        gateway = self.pod["containers"][0]
        names = {a.split("=", 1)[0] for a in check.env_args(gateway, "sk-run")[1::2]}
        control = {a.split("=", 1)[0] for a in check.env_args(gateway, "sk-run", check.TRUST_ENVS)[1::2]}
        self.assertEqual(names - control, set(check.TRUST_ENVS))


if __name__ == "__main__":
    unittest.main()
