"""Regression tests that the published replay-proxy image and manifests run unprivileged.

    python3 -m unittest tests/test_replay_proxy_nonroot.py

`examples/inference-replay/replay-proxy/Dockerfile` is published as a first-party
release image (`replay-proxy`), while `.trivyignore.yaml` still blankets
`examples/**` and `k8s-operator/config/integrations/**` for the `KSV-*`
manifest rules (`KSV-0014`, `KSV-0050`, `KSV-0118`) needed by unrelated sample
manifests. This suite guards the Dockerfile (alongside Trivy `DS-0002`, which
no longer exempts `examples/**`) and both `standalone-replay` Deployment
manifests (the kustomize base and the standalone example) directly against
drifting back to root execution or an unhardened `securityContext`.

Each Dockerfile check also runs against mutated copies that break it, so a
matcher that reads nothing cannot pass.
"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPLAY_PROXY_DOCKERFILE = (
    REPO_ROOT / "examples" / "inference-replay" / "replay-proxy" / "Dockerfile"
)
KUSTOMIZE_DEPLOYMENT = (
    REPO_ROOT
    / "k8s-operator"
    / "config"
    / "integrations"
    / "inference-replay"
    / "base"
    / "deployment.yaml"
)
EXAMPLE_DEPLOYMENT = REPO_ROOT / "examples" / "inference-replay" / "deployment.yaml"
TRIVYIGNORE_PATH = REPO_ROOT / ".trivyignore.yaml"
DEPLOYMENT_MANIFESTS = (KUSTOMIZE_DEPLOYMENT, EXAMPLE_DEPLOYMENT)

TRIVY_DS_0002_ID = "DS-0002"
REPLAY_PROXY_DOCKERFILE_REL = pathlib.PurePosixPath(
    REPLAY_PROXY_DOCKERFILE.relative_to(REPO_ROOT).as_posix()
)
CURRENT_DIR_PREFIX = "./"
GLOB_ALL_SUFFIX = "**"
PVC_VOLUME_KEY = "persistentVolumeClaim"
EMPTY_DIR_VOLUME_KEY = "emptyDir"

NONROOT_UID = 65532
NONROOT_USER_SPEC = f"{NONROOT_UID}:{NONROOT_UID}"
MIN_UNPRIVILEGED_PORT = 1024
DATA_DIR = "/data"
DATA_PREFIX = f"{DATA_DIR}/"
MODE_MOUNT_PATH = "/etc/replay"
DEPLOYMENT_KIND = "Deployment"
DEPLOYMENT_NAME = "standalone-replay"
CONTAINER_NAME = "replay-proxy-container"
CACHE_FILE_ENV = "CACHE_FILE"

EXPECTED_POD_SECURITY_CONTEXT = {
    "runAsNonRoot": True,
    "runAsUser": NONROOT_UID,
    "runAsGroup": NONROOT_UID,
    "fsGroup": NONROOT_UID,
    "seccompProfile": {"type": "RuntimeDefault"},
}
EXPECTED_CONTAINER_SECURITY_CONTEXT = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}

COMMENT_PREFIX = "#"
CONTINUATION = "\\"
FROM_PREFIX = "FROM "
USER_PREFIX = "USER "
ENV_PREFIX = "ENV "
EXPOSE_PREFIX = "EXPOSE "
CMD_PREFIX = "CMD "
RUN_PREFIX = "RUN "
DATA_DIR_INSTALL = f"install -d -m 0755 -o {NONROOT_UID} -g {NONROOT_UID} {DATA_DIR}"
REPLAY_PROXY_CHMOD = "chmod 0644 /app/replay_proxy.py"
NO_BYTECODE_ENV = "PYTHONDONTWRITEBYTECODE=1"
APT_UPDATE_CMD = "apt-get update"
BUILDKIT_ONLY_FLAGS = ("--chmod=", "--mount=")
PORT_FLAG = "--port"
MAX_APT_UPDATES = 1


def _final_stage_instructions(text: str) -> list[str]:
    """Return Dockerfile instructions of the final stage with comments stripped and continuations joined."""
    all_instructions: list[str] = []
    current = ""
    for raw in text.splitlines():
        if raw.lstrip().startswith(COMMENT_PREFIX):
            continue
        current += raw.rstrip()
        if current.endswith(CONTINUATION):
            current = current[:-1] + " "
            continue
        if current.strip():
            all_instructions.append(re.sub(r"\s+", " ", current.strip()))
        current = ""
    if current.strip():
        all_instructions.append(re.sub(r"\s+", " ", current.strip()))

    last_from = -1
    for index, instruction in enumerate(all_instructions):
        if instruction.upper().startswith(FROM_PREFIX):
            last_from = index
    return all_instructions[last_from + 1 :] if last_from != -1 else all_instructions


def _dockerfile_problems(text: str) -> list[str]:
    """Return violations of the non-root and hardening invariants on the replay-proxy Dockerfile."""
    stage = _final_stage_instructions(text)
    problems: list[str] = []

    users = [
        inst[len(USER_PREFIX) :].strip()
        for inst in stage
        if inst.upper().startswith(USER_PREFIX)
    ]
    if not users:
        problems.append("final stage declares no USER instruction")
    elif users[-1] != NONROOT_USER_SPEC:
        problems.append(
            f"final stage ends with USER {users[-1]!r}, expected {NONROOT_USER_SPEC!r}"
        )

    runs = [inst for inst in stage if inst.upper().startswith(RUN_PREFIX)]
    if not any(DATA_DIR_INSTALL in run for run in runs):
        problems.append(f"final stage does not pre-create {DATA_DIR} owned by {NONROOT_USER_SPEC}")
    if not any(REPLAY_PROXY_CHMOD in run for run in runs):
        problems.append("final stage does not chmod 0644 /app/replay_proxy.py for non-root reads")

    apt_updates = sum(run.count(APT_UPDATE_CMD) for run in runs)
    if apt_updates > MAX_APT_UPDATES:
        problems.append(f"final stage runs {APT_UPDATE_CMD!r} {apt_updates} times, expected at most {MAX_APT_UPDATES}")

    for flag in BUILDKIT_ONLY_FLAGS:
        if any(flag in inst for inst in stage):
            problems.append(f"final stage uses BuildKit-only flag {flag!r} unsupported by classic builders")

    envs = [inst for inst in stage if inst.upper().startswith(ENV_PREFIX)]
    if not any(NO_BYTECODE_ENV in env.split() for env in envs):
        problems.append(f"final stage does not set {NO_BYTECODE_ENV}")

    expose_ports: list[int] = []
    for inst in stage:
        if inst.upper().startswith(EXPOSE_PREFIX):
            for token in inst[len(EXPOSE_PREFIX) :].split():
                port_text = token.split("/", 1)[0]
                if port_text.isdigit():
                    expose_ports.append(int(port_text))
    if not expose_ports:
        problems.append("final stage declares no numeric EXPOSE port")
    elif any(port < MIN_UNPRIVILEGED_PORT for port in expose_ports):
        problems.append(f"EXPOSE port below {MIN_UNPRIVILEGED_PORT}: {expose_ports}")

    cmds = [inst[len(CMD_PREFIX) :].strip() for inst in stage if inst.upper().startswith(CMD_PREFIX)]
    if not cmds:
        problems.append("final stage declares no CMD")
    else:
        try:
            argv = json.loads(cmds[-1])
        except json.JSONDecodeError:
            argv = cmds[-1].split()
        if PORT_FLAG not in argv or argv.index(PORT_FLAG) + 1 >= len(argv):
            problems.append(f"CMD does not pass {PORT_FLAG}: {argv}")
        else:
            port_value = argv[argv.index(PORT_FLAG) + 1]
            if not str(port_value).isdigit() or int(port_value) < MIN_UNPRIVILEGED_PORT:
                problems.append(f"CMD {PORT_FLAG} is privileged or invalid: {port_value!r}")

    return problems


def _deployment_doc(path: pathlib.Path) -> dict:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    matches = [
        d
        for d in docs
        if d.get("kind") == DEPLOYMENT_KIND
        and (d.get("metadata") or {}).get("name") == DEPLOYMENT_NAME
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"{path}: expected one {DEPLOYMENT_KIND}/{DEPLOYMENT_NAME}, found {len(matches)}"
        )
    return matches[0]


def _trivy_pattern_matches_dockerfile(raw_pattern: str) -> bool:
    """Return True if a Trivy ignore path glob or directory prefix matches the replay-proxy Dockerfile."""
    pattern = str(raw_pattern).strip()
    while pattern.startswith(CURRENT_DIR_PREFIX):
        pattern = pattern[len(CURRENT_DIR_PREFIX) :]
    pattern = pattern.lstrip("/")
    if not pattern:
        return True
    if pattern.endswith("/"):
        return REPLAY_PROXY_DOCKERFILE_REL.full_match(f"{pattern}{GLOB_ALL_SUFFIX}")
    return REPLAY_PROXY_DOCKERFILE_REL.full_match(pattern) or REPLAY_PROXY_DOCKERFILE_REL.full_match(
        f"{pattern}/{GLOB_ALL_SUFFIX}"
    )


def _trivy_ds0002_problems(config: dict) -> list[str]:
    """Return violations when a Trivy DS-0002 rule exempts the replay-proxy Dockerfile."""
    problems: list[str] = []
    for index, rule in enumerate(config.get("misconfigurations") or []):
        if not isinstance(rule, dict) or rule.get("id") != TRIVY_DS_0002_ID:
            continue
        paths = rule.get("paths")
        if not paths:
            problems.append(
                f"{TRIVY_DS_0002_ID} rule #{index} has no paths (exempts entire repository)"
            )
            continue
        for raw_pattern in paths:
            if _trivy_pattern_matches_dockerfile(raw_pattern):
                problems.append(
                    f"{TRIVY_DS_0002_ID} rule #{index} path {raw_pattern!r} matches "
                    f"{REPLAY_PROXY_DOCKERFILE_REL}"
                )
    return problems


class ReplayProxyDockerfileNonRootTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = REPLAY_PROXY_DOCKERFILE.read_text(encoding="utf-8")

    def test_dockerfile_runs_as_nonroot_and_hardened(self) -> None:
        self.assertEqual([], _dockerfile_problems(self.text))

    def test_trivyignore_does_not_exempt_examples_from_ds0002(self) -> None:
        config = yaml.safe_load(TRIVYIGNORE_PATH.read_text(encoding="utf-8"))
        self.assertEqual([], _trivy_ds0002_problems(config))

    def test_mutated_trivyignore_rules_are_caught(self) -> None:
        mutations = {
            "pathless DS-0002 rule": {"misconfigurations": [{"id": TRIVY_DS_0002_ID}]},
            "empty DS-0002 paths": {"misconfigurations": [{"id": TRIVY_DS_0002_ID, "paths": []}]},
            "examples/** glob": {
                "misconfigurations": [{"id": TRIVY_DS_0002_ID, "paths": ["examples/**"]}]
            },
            "examples/inference-replay/** glob": {
                "misconfigurations": [
                    {"id": TRIVY_DS_0002_ID, "paths": ["examples/inference-replay/**"]}
                ]
            },
            "examples/inference-replay/replay-proxy/** glob": {
                "misconfigurations": [
                    {"id": TRIVY_DS_0002_ID, "paths": ["examples/inference-replay/replay-proxy/**"]}
                ]
            },
            "**/Dockerfile glob": {
                "misconfigurations": [{"id": TRIVY_DS_0002_ID, "paths": ["**/Dockerfile"]}]
            },
            "exact Dockerfile path": {
                "misconfigurations": [
                    {"id": TRIVY_DS_0002_ID, "paths": [str(REPLAY_PROXY_DOCKERFILE_REL)]}
                ]
            },
            "leading ./ glob": {
                "misconfigurations": [{"id": TRIVY_DS_0002_ID, "paths": ["./examples/**"]}]
            },
        }
        for case, mutated in mutations.items():
            with self.subTest(case=case):
                self.assertNotEqual(
                    [], _trivy_ds0002_problems(mutated), f"mutation {case!r} was not caught"
                )

    def test_mutated_dockerfiles_are_caught(self) -> None:
        mutations = {
            "missing USER": self.text.replace(f"USER {NONROOT_USER_SPEC}\n", ""),
            "USER root": self.text.replace(f"USER {NONROOT_USER_SPEC}", "USER root"),
            "USER 0:0": self.text.replace(f"USER {NONROOT_USER_SPEC}", "USER 0:0"),
            "trailing USER root override": self.text + "USER root\n",
            "missing /data ownership": self.text.replace(DATA_DIR_INSTALL, "true"),
            "missing replay_proxy.py chmod": self.text.replace(REPLAY_PROXY_CHMOD, "true"),
            "missing PYTHONDONTWRITEBYTECODE=1": self.text.replace(f" {NO_BYTECODE_ENV}", ""),
            "privileged EXPOSE port": self.text.replace("EXPOSE 8080", "EXPOSE 80"),
            "privileged CMD port": self.text.replace('"--port", "8080"', '"--port", "80"'),
            "duplicate apt-get update": self.text.replace(
                "RUN chmod", "RUN apt-get update && chmod"
            ),
            "BuildKit-only COPY --chmod": self.text.replace(
                "COPY replay_proxy.py .", "COPY --chmod=0644 replay_proxy.py ."
            ),
        }
        for case, mutated in mutations.items():
            with self.subTest(case=case):
                self.assertNotEqual(mutated, self.text, f"mutation {case!r} did not alter Dockerfile")
                self.assertNotEqual([], _dockerfile_problems(mutated), f"mutation {case!r} was not caught")


class ReplayProxyDeploymentSecurityContextTest(unittest.TestCase):
    def test_deployments_run_as_nonroot_with_hardened_security_context(self) -> None:
        for path in DEPLOYMENT_MANIFESTS:
            with self.subTest(manifest=str(path.relative_to(REPO_ROOT))):
                doc = _deployment_doc(path)
                pod_spec = doc["spec"]["template"]["spec"]
                self.assertEqual(EXPECTED_POD_SECURITY_CONTEXT, pod_spec.get("securityContext"))

                all_containers = list(pod_spec.get("containers") or [])
                init_containers = list(pod_spec.get("initContainers") or [])
                for c in all_containers + init_containers:
                    self.assertEqual(
                        EXPECTED_CONTAINER_SECURITY_CONTEXT,
                        c.get("securityContext"),
                        f"container {c.get('name')!r} must declare hardened securityContext",
                    )

                containers = [c for c in all_containers if c.get("name") == CONTAINER_NAME]
                self.assertEqual(1, len(containers), f"expected one container {CONTAINER_NAME!r}")
                container = containers[0]

                ports = [p.get("containerPort") for p in container.get("ports") or []]
                self.assertTrue(ports, "container declares no ports")
                for port in ports:
                    self.assertGreaterEqual(port, MIN_UNPRIVILEGED_PORT)

                mounts = {m["mountPath"]: m for m in container.get("volumeMounts") or []}
                self.assertIn(DATA_DIR, mounts)
                self.assertFalse(mounts[DATA_DIR].get("readOnly", False))
                volumes = {v["name"]: v for v in pod_spec.get("volumes") or []}
                data_volume_name = mounts[DATA_DIR]["name"]
                self.assertIn(
                    data_volume_name,
                    volumes,
                    f"{DATA_DIR} mount references unknown volume {data_volume_name!r}",
                )
                data_volume = volumes[data_volume_name]
                if PVC_VOLUME_KEY in data_volume:
                    self.assertFalse(
                        (data_volume[PVC_VOLUME_KEY] or {}).get("readOnly", False),
                        f"{DATA_DIR} PVC volume {data_volume_name!r} must be writable",
                    )
                else:
                    self.assertIn(
                        EMPTY_DIR_VOLUME_KEY,
                        data_volume,
                        f"{DATA_DIR} volume {data_volume_name!r} must be a writable PVC or emptyDir",
                    )
                self.assertIn(MODE_MOUNT_PATH, mounts)
                self.assertTrue(mounts[MODE_MOUNT_PATH].get("readOnly", False))

                env = {e["name"]: e.get("value", "") for e in container.get("env") or []}
                self.assertTrue(
                    env.get(CACHE_FILE_ENV, "").startswith(DATA_PREFIX),
                    f"{CACHE_FILE_ENV} must reside under {DATA_PREFIX} for readOnlyRootFilesystem",
                )


if __name__ == "__main__":
    unittest.main()
