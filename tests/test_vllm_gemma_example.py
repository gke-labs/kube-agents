"""Pins the vllm-gemma example's server shape.

The example once ran vLLM's demo server (`vllm.entrypoints.api_server`), which has no
`/v1/chat/completions`, so the `openai_compatible` gateway got 404s. It also set
`LD_LIBRARY_PATH` to a `${...}` value, which Kubernetes does not expand. These tests fail
if either comes back, if the served model name drifts from the README's connect table, or if
the context window drops below a scheduled audit's request.
"""

import re
import unittest
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_EXAMPLE = _ROOT / "examples" / "vllm-gemma"
_DEPLOYMENT = _EXAMPLE / "deployment.yaml"
_README = _EXAMPLE / "README.md"
_OPENAI_SERVER_IMAGE = "docker.io/vllm/vllm-openai@sha256:"
_GOOGLE_MODEL_PREFIX = "google/gemma-4-"
_EXPECTED_QUANTIZATION = "fp8"
_MIN_MODEL_CACHE_GIB = 60
_MIN_EPHEMERAL_STORAGE_GIB = 70
# A `$` that does not start Kubernetes' own `$(VAR)` form stays literal in the container.
_SHELL_EXPANSION = re.compile(r"\$(?!\()")


def _deployment():
    docs = [d for d in yaml.safe_load_all(_DEPLOYMENT.read_text()) if d and d.get("kind") == "Deployment"]
    return docs[0]


def _server_container():
    containers = _deployment()["spec"]["template"]["spec"]["containers"]
    return next(c for c in containers if c["name"] == "inference-server")


def _gib_value(raw):
    text = str(raw)
    self_match = re.fullmatch(r"(\d+)Gi", text)
    if not self_match:
        raise AssertionError(f"Expected Gi quantity, got {raw!r}")
    return int(self_match.group(1))


def _arg(container, flag):
    # Reads both argparse spellings: `--flag=value` and `--flag value`.
    args = container["args"]
    for i, arg in enumerate(args):
        if arg.startswith(f"{flag}="):
            return arg[len(flag) + 1:]
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
    return None


class VllmGemmaExampleTest(unittest.TestCase):
    def test_runs_the_openai_compatible_server(self):
        container = _server_container()
        self.assertTrue(container["image"].startswith(_OPENAI_SERVER_IMAGE), container["image"])
        # The image's entrypoint is `vllm serve`; a command override replaces it.
        self.assertNotIn("command", container)
        self.assertEqual(container["args"][0], "$(MODEL_ID)")
        self.assertIn("--enable-auto-tool-choice", container["args"])
        self.assertEqual(_arg(container, "--tool-call-parser"), "gemma4")

    def test_served_name_matches_the_readme(self):
        served = _arg(_server_container(), "--served-model-name")
        row = re.search(r"^\|\s*`MODEL_DEFAULT_NAME`\s*\|\s*`([^`]+)`", _README.read_text(), re.M)
        self.assertIsNotNone(row, "README has no MODEL_DEFAULT_NAME row")
        self.assertEqual(served, row.group(1))

    def test_window_fits_a_scheduled_audit_request(self):
        # The agent sends its whole context on every request, and a scheduled
        # audit's request reaches about 83,000 tokens; the gateway asks for
        # MODEL_MAX_TOKENS (4,096 in the README) of output on top. A 32k window
        # refused most agent requests.
        window = _arg(_server_container(), "--max-model-len")
        self.assertTrue(str(window).isdigit(), f"--max-model-len is {window!r}; this test reads digits only")
        self.assertGreaterEqual(int(window), 83000 + 4096)

    def test_no_env_value_relies_on_shell_expansion(self):
        for env in _server_container().get("env", []):
            self.assertIsNone(_SHELL_EXPANSION.search(str(env.get("value", ""))), env["name"])

    def test_uses_official_google_checkpoint_with_fp8_quantization_and_disk_headroom(self):
        pod_spec = _deployment()["spec"]["template"]["spec"]
        container = _server_container()
        model_id = next(
            (e.get("value", "") for e in container.get("env", []) if e.get("name") == "MODEL_ID"),
            "",
        )
        self.assertTrue(model_id.startswith(_GOOGLE_MODEL_PREFIX), model_id)
        self.assertEqual(_arg(container, "--quantization"), _EXPECTED_QUANTIZATION)
        model_cache = next(v for v in pod_spec["volumes"] if v["name"] == "model-cache")
        self.assertGreaterEqual(_gib_value(model_cache["emptyDir"]["sizeLimit"]), _MIN_MODEL_CACHE_GIB)
        self.assertGreaterEqual(
            _gib_value(container["resources"]["requests"]["ephemeral-storage"]),
            _MIN_EPHEMERAL_STORAGE_GIB,
        )
        self.assertGreaterEqual(
            _gib_value(container["resources"]["limits"]["ephemeral-storage"]),
            _MIN_EPHEMERAL_STORAGE_GIB,
        )

    def test_two_x_a100_bf16_guidance_avoids_one_gpu_oom(self):
        readme = _README.read_text()
        self.assertNotRegex(
            readme,
            r"Vertex AI Model Garden[^\n]*nodeSelector",
            "Vertex AI Model Garden deployments do not use this manifest's nodeSelector",
        )
        self.assertIn("a2-highgpu-2g", readme)
        self.assertIn("--accelerator=type=nvidia-tesla-a100,count=2", readme)
        self.assertIn("keep `--tensor-parallel-size=2` and `nvidia.com/gpu: \"2\"`", readme)


if __name__ == "__main__":
    unittest.main()
