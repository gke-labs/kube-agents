#!/usr/bin/env python3
"""Check an agent image override before it reaches a shared install.

Pointing a PlatformAgent at a dev agent image moves two more images with it.
The operator derives the credential broker, and usually the hermes-bridge
sidecar, from the agent image's registry path and tag (the `credentialProxy`
and `hermesBridge` comment in charts/kube-agents/values.yaml says how). An
override that builds only `platform-agent` therefore names two images that do
not exist. The broker and gateway pods go to ImagePullBackOff, the old gateway
pod is already gone, and a `helm upgrade --wait` hangs at pending-upgrade.
`helm --dry-run` cannot show it: the operator renders those images, not the
chart.

This script names the images the operator will ask for and checks each one
exists in Artifact Registry. With --sandbox-image it also checks the shell
sandbox image the override pins on the PlatformAgent
(spec.harness.experimental.shellSandbox.image): the operator does not derive
the sandbox from the agent image, and a pin to a missing image leaves the agent
with no shell. With --release it also reads the release's helm
history. A `helm upgrade` keeps only the newest 10 revisions unless given
--history-max 0, so a long history loses the revision a restore would roll back
to.

Exit codes: 0 when every derived image that can be checked exists; 1 when one
is missing; 2 on a usage error. The history check only warns.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

# The operator's names (k8s-operator/internal/controller: platformAgentImageName,
# the credential broker's repository, a2aBridgeImageName).
AGENT_IMAGE_NAME = "platform-agent"
PROXY_IMAGE_NAME = "credential-proxy"
BRIDGE_IMAGE_NAME = "hermes-bridge"
# The operator env vars that replace each derivation (credentialProxyImageEnvVar, a2aBridgeImageEnvVar).
PROXY_ENV = "CREDENTIAL_PROXY_IMAGE"
BRIDGE_ENV = "A2A_BRIDGE_IMAGE"
# The operator Deployment's label and container, the same in the chart and the kustomize base
# (scripts/confirm_agent_image.sh reads the pins the same way).
OPERATOR_DEPLOYMENT_SELECTOR = "app.kubernetes.io/name=kube-agents-operator"
OPERATOR_MANAGER_CONTAINER = "manager"
# The CR field a sandbox pin sets; the sandbox is not derived from the agent image.
SANDBOX_PIN_FIELD = "spec.harness.experimental.shellSandbox.image"
# Helm's default --history-max for `helm upgrade` and `helm rollback`.
HELM_DEFAULT_HISTORY_MAX = 10
# The only registry this script can ask about without credentials of its own.
ARTIFACT_REGISTRY_SUFFIX = "-docker.pkg.dev"

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class Derived:
    role: str  # "credential broker", "hermes-bridge" or "shell sandbox"
    ref: str | None  # None: the operator takes it from its release set
    pin_key: str  # the chart key or CR field that pins it
    note: str = ""


def _split(ref: str) -> tuple[str, str, str]:
    """(prefix ending in "/", repository name, tag or "") with any digest dropped."""
    slash = ref.rfind("/")
    prefix, last = (ref[: slash + 1], ref[slash + 1 :]) if slash >= 0 else ("", ref)
    last = last.split("@", 1)[0]
    name, _, tag = last.partition(":")
    return prefix, name, tag


def image_ref_has_tag(ref: str) -> bool:
    """imageRefHasTag: a tag on the last path segment, before any digest."""
    return ":" in ref.rsplit("/", 1)[-1].split("@", 1)[0]


def derive_from_operator(agent_image: str, repository: str) -> str:
    """deriveImageFromOperator: swap the trailing name, keep the tag (a digest dropped), else :latest."""
    prefix, _, tag = _split(agent_image)
    return f"{prefix}{repository}:{tag or 'latest'}"


def credential_proxy_image(agent_image: str, cr_tag: str | None = None) -> str:
    """resolveCredentialProxyImage, line for line: platform-agent becomes credential-proxy, any
    other name gains -credential-proxy; a digest-pinned image takes the CR's spec.deployment.tag,
    else :latest."""
    slash = agent_image.rfind("/")
    prefix, name = (agent_image[: slash + 1], agent_image[slash + 1 :]) if slash >= 0 else ("", agent_image)
    suffix = ""
    if "@" in name:
        name = name[: name.index("@")]
        if cr_tag:
            suffix = ":" + cr_tag
    elif ":" in name:
        i = name.rindex(":")
        suffix, name = name[i:], name[:i]
    name = PROXY_IMAGE_NAME if name == AGENT_IMAGE_NAME else name + "-" + PROXY_IMAGE_NAME
    return prefix + name + (suffix or ":latest")


def derived_images(
    agent_image: str, proxy_pin: str | None, bridge_pin: str | None, cr_tag: str | None = None
) -> list[Derived]:
    """The two images the operator renders beside an agent on this image."""
    _, name, _ = _split(agent_image)
    out = [
        Derived(
            "credential broker",
            proxy_pin or credential_proxy_image(agent_image, cr_tag),
            "credentialProxy.image",
            "pinned" if proxy_pin else "",
        )
    ]
    if bridge_pin:
        out.append(Derived("hermes-bridge", bridge_pin, "hermesBridge.image", "pinned"))
    elif name == AGENT_IMAGE_NAME and image_ref_has_tag(agent_image):
        out.append(Derived("hermes-bridge", derive_from_operator(agent_image, BRIDGE_IMAGE_NAME), "hermesBridge.image"))
    else:
        out.append(
            Derived(
                "hermes-bridge",
                None,
                "hermesBridge.image",
                "the agent image is not platform-agent by tag, so the operator takes the bridge from its own release set",
            )
        )
    return out


def image_exists(ref: str, run: Runner) -> bool | None:
    """True or False for an Artifact Registry image; None for a registry this script cannot ask."""
    host = ref.split("/", 1)[0]
    if not host.endswith(ARTIFACT_REGISTRY_SUFFIX):
        return None
    proc = run(["gcloud", "artifacts", "docker", "images", "describe", ref, "--format=value(image_summary.digest)"])
    if proc.returncode == 0 and proc.stdout.strip():
        return True
    # Only the registry's own answer means missing; an auth or network failure is unknown.
    text = (proc.stderr or "") + (proc.stdout or "")
    return False if ("NOT_FOUND" in text or "not found" in text.lower()) else None


def pin_flags(d: Derived, ref: str) -> str:
    if d.pin_key == SANDBOX_PIN_FIELD:
        return f"{SANDBOX_PIN_FIELD}: {ref}"
    prefix, name, tag = _split(ref)
    return (
        f"--set-string {d.pin_key}.repository={prefix}{name} --set-string {d.pin_key}.tag={tag or 'latest'}"
    )


def history_warning(revisions: list[int], deployed: int | None = None) -> str | None:
    """A warning when a `helm upgrade` or `rollback` at the default --history-max would delete revisions.

    Helm's storage keeps the newest HELM_DEFAULT_HISTORY_MAX after the new record and never deletes
    the last deployed one (removeLeastRecent), so that revision is skipped when naming what goes.
    """
    if len(revisions) < HELM_DEFAULT_HISTORY_MAX:
        return None
    ordered = sorted(revisions)
    candidates = [r for r in ordered if r != deployed]
    doomed = candidates[: len(ordered) + 1 - HELM_DEFAULT_HISTORY_MAX]
    if not doomed:
        return None
    return (
        f"helm history holds {len(ordered)} revisions; a helm upgrade or rollback without --history-max 0 "
        f"keeps the newest {HELM_DEFAULT_HISTORY_MAX} and deletes revision(s) {', '.join(map(str, doomed))}, "
        "and a restore that rolls back to one of them then has nothing to roll back to. Pass --history-max 0."
    )


def helm_revisions(
    release: str, namespace: str, context: str | None, run: Runner
) -> tuple[list[int], int | None] | None:
    """(every revision, the last deployed one) from `helm history`, or None when it cannot be read."""
    cmd = ["helm", "history", release, "-n", namespace, "--max", "1000", "-o", "json"]
    if context:
        cmd += ["--kube-context", context]
    proc = run(cmd)
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout or "[]")
        revisions = [int(r["revision"]) for r in rows]
        deployed = [int(r["revision"]) for r in rows if str(r.get("status")) == "deployed"]
    except (ValueError, KeyError, TypeError):
        return None
    return revisions, (max(deployed) if deployed else None)


def operator_pins(namespace: str, context: str | None, run: Runner) -> dict[str, str]:
    """CREDENTIAL_PROXY_IMAGE / A2A_BRIDGE_IMAGE already set on the operator: those win over derivation.

    Read from the operator Deployment's manager container only. Of a name set twice, the last entry
    wins, as Kubernetes resolves it, and an empty value (or a valueFrom) is no pin: the chart appends
    operator.extraEnv after its own entries, and the operator derives the image when the value is empty.
    """
    cmd = ["kubectl", "get", "deployment", "-n", namespace, "-l", OPERATOR_DEPLOYMENT_SELECTOR, "-o", "json"]
    if context:
        cmd += ["--context", context]
    proc = run(cmd)
    if proc.returncode != 0:
        return {}
    try:
        items = json.loads(proc.stdout or "{}").get("items") or []
    except ValueError:
        return {}
    last: dict[str, str] = {}
    for item in items:
        for c in item.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []) or []:
            if c.get("name") != OPERATOR_MANAGER_CONTAINER:
                continue
            for e in c.get("env") or []:
                if e.get("name") in (PROXY_ENV, BRIDGE_ENV):
                    last[e["name"]] = e.get("value") or ""
    return {name: value for name, value in last.items() if value}


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(list(cmd), 127, "", str(exc))


def main(argv: Sequence[str] | None = None, run: Runner = _run, out=sys.stdout, err=sys.stderr) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--agent-image", required=True, help="the agent image the override sets, <repository>:<tag>")
    p.add_argument("--proxy-image", help="a credentialProxy.image pin the override also sets, <repository>:<tag>")
    p.add_argument("--bridge-image", help="a hermesBridge.image pin the override also sets, <repository>:<tag>")
    p.add_argument(
        "--sandbox-image", help=f"the shell sandbox image the override pins ({SANDBOX_PIN_FIELD}), <repository>:<tag>"
    )
    p.add_argument("--cr-tag", help="the PlatformAgent's spec.deployment.tag, used for a digest-pinned agent image")
    p.add_argument("--release", help="helm release to read history for (warns when an upgrade would prune it)")
    p.add_argument("--namespace", default="kubeagents-system")
    p.add_argument("--context", help="kube context: reads the operator's image env and, with --release, helm history")
    args = p.parse_args(argv)
    if not image_ref_has_tag(args.agent_image) and "@" not in args.agent_image:
        print(f"--agent-image {args.agent_image!r} has no tag or digest; give <repository>:<tag>", file=err)
        return 2

    proxy_pin, bridge_pin = args.proxy_image, args.bridge_image
    if args.context:
        set_on_operator = operator_pins(args.namespace, args.context, run)
        proxy_pin = proxy_pin or set_on_operator.get(PROXY_ENV)
        bridge_pin = bridge_pin or set_on_operator.get(BRIDGE_ENV)

    images = derived_images(args.agent_image, proxy_pin, bridge_pin, args.cr_tag)
    if args.sandbox_image:
        images.append(Derived("shell sandbox", args.sandbox_image, SANDBOX_PIN_FIELD, "pinned"))
    missing = 0
    for d in images:
        if d.ref is None:
            print(f"{d.role}: not derived from the agent image ({d.note})", file=out)
            continue
        found = image_exists(d.ref, run)
        label = f"{d.role}: {d.ref}" + (f" ({d.note})" if d.note else "")
        if found is None:
            print(f"{label}: not checked (not an Artifact Registry image, or the registry could not be asked)", file=out)
        elif found:
            print(f"{label}: exists", file=out)
        else:
            missing += 1
            print(
                f"MISSING {label}. The operator will render it and the pod will go to ImagePullBackOff. "
                f"Build it under the same tag, or pin one that exists: {pin_flags(d, '<repository>:<tag>')}",
                file=err,
            )

    if args.release:
        history = helm_revisions(args.release, args.namespace, args.context, run)
        if history is None:
            print(f"WARNING could not read helm history for {args.release}; pass --history-max 0 anyway", file=err)
        elif warning := history_warning(*history):
            print(f"WARNING {warning}", file=err)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
