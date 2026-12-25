#!/usr/bin/env python3
"""Seed and reset the in-cluster Gitea forge and demo workload manifest for kind evals."""

from __future__ import annotations

import argparse
import base64
import json
import pathlib
import sys
import urllib.error
import urllib.request
from typing import Any

HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NO_CONTENT = 204
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_UNPROCESSABLE = 422
HTTP_TIMEOUT_SECONDS = 30

DEFAULT_BRANCH = "main"
AUTH_HEADER_PREFIX = "token "
ACCEPT_JSON = "application/json"
CONTENT_TYPE_JSON = "application/json"

DEMO_REPLICAS = 2
DEMO_RUN_AS_USER = 65534
DEMO_CONTAINER_NAME = "gateway"
DEMO_CPU_REQUEST = "10m"
DEMO_MEMORY_REQUEST = "16Mi"
DEMO_MEMORY_LIMIT = "32Mi"


def render_demo_manifest(namespace: str, workload: str, pause_image: str) -> str:
    """Render the demo workload Deployment manifest shared by cluster apply and GitOps seeding."""
    return (
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n"
        f"  name: {workload}\n"
        f"  namespace: {namespace}\n"
        "spec:\n"
        f"  replicas: {DEMO_REPLICAS}\n"
        "  selector:\n"
        "    matchLabels:\n"
        f"      app: {workload}\n"
        "  template:\n"
        "    metadata:\n"
        "      labels:\n"
        f"        app: {workload}\n"
        "    spec:\n"
        "      automountServiceAccountToken: false\n"
        "      securityContext:\n"
        "        runAsNonRoot: true\n"
        f"        runAsUser: {DEMO_RUN_AS_USER}\n"
        "        seccompProfile:\n"
        "          type: RuntimeDefault\n"
        "      containers:\n"
        f"        - name: {DEMO_CONTAINER_NAME}\n"
        f"          image: {pause_image}\n"
        "          resources:\n"
        "            requests:\n"
        f"              cpu: {DEMO_CPU_REQUEST}\n"
        f"              memory: {DEMO_MEMORY_REQUEST}\n"
        "            limits:\n"
        f"              memory: {DEMO_MEMORY_LIMIT}\n"
    )


def _direct_opener() -> urllib.request.OpenerDirector:
    """HTTP opener that bypasses ambient HTTP(S)_PROXY for loopback port-forward calls."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read_token(token_file: str) -> str:
    return pathlib.Path(token_file).read_text(encoding="utf-8").strip()


def _request(
    opener: urllib.request.OpenerDirector,
    api_url: str,
    token: str,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    allow: tuple[int, ...] = (HTTP_OK, HTTP_CREATED),
) -> int:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"{AUTH_HEADER_PREFIX}{token}",
        "Accept": ACCEPT_JSON,
    }
    if data is not None:
        headers["Content-Type"] = CONTENT_TYPE_JSON
    req = urllib.request.Request(
        api_url.rstrip("/") + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            if resp.status in allow:
                return resp.status
            raise RuntimeError(f"{method} {path} returned unexpected status {resp.status}")
    except urllib.error.HTTPError as exc:
        if exc.code in allow:
            return exc.code
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} returned {exc.code}: {detail}") from exc


def check_token(api_url: str, token_file: str) -> bool:
    """Return True when the token in token_file authenticates against GET /user."""
    token = _read_token(token_file)
    if not token:
        return False
    opener = _direct_opener()
    req = urllib.request.Request(
        api_url.rstrip("/") + "/user",
        headers={
            "Authorization": f"{AUTH_HEADER_PREFIX}{token}",
            "Accept": ACCEPT_JSON,
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return resp.status == HTTP_OK
    except urllib.error.HTTPError:
        return False


def seed_repository(
    api_url: str,
    token_file: str,
    org: str,
    repo: str,
    seed_path: str,
    seed_file: str,
) -> None:
    """Ensure the Gitea org, repository, and seeded manifest file exist."""
    token = _read_token(token_file)
    seed_content = pathlib.Path(seed_file).read_bytes()
    opener = _direct_opener()
    _request(
        opener,
        api_url,
        token,
        "POST",
        "/orgs",
        body={"username": org},
        allow=(HTTP_CREATED, HTTP_UNPROCESSABLE),
    )
    _request(
        opener,
        api_url,
        token,
        "POST",
        f"/orgs/{org}/repos",
        body={"name": repo, "default_branch": DEFAULT_BRANCH, "auto_init": True},
        allow=(HTTP_CREATED, HTTP_CONFLICT),
    )
    status = _request(
        opener,
        api_url,
        token,
        "GET",
        f"/repos/{org}/{repo}/contents/{seed_path}",
        allow=(HTTP_OK, HTTP_NOT_FOUND),
    )
    if status == HTTP_NOT_FOUND:
        _request(
            opener,
            api_url,
            token,
            "POST",
            f"/repos/{org}/{repo}/contents/{seed_path}",
            body={
                "branch": DEFAULT_BRANCH,
                "content": base64.b64encode(seed_content).decode("ascii"),
                "message": f"Seed {seed_path}",
            },
            allow=(HTTP_CREATED,),
        )


def reset_repository(
    api_url: str,
    token_file: str,
    org: str,
    repo: str,
    seed_path: str,
    seed_file: str,
) -> None:
    """Delete and recreate the Gitea repository so every repetition starts with zero prior PRs or branches."""
    token = _read_token(token_file)
    opener = _direct_opener()
    _request(
        opener,
        api_url,
        token,
        "DELETE",
        f"/repos/{org}/{repo}",
        allow=(HTTP_NO_CONTENT, HTTP_NOT_FOUND),
    )
    seed_repository(api_url, token_file, org, repo, seed_path, seed_file)


def _add_repo_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--org", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--seed-path", required=True)
    parser.add_argument("--seed-file", required=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check-token")
    p_check.add_argument("--api-url", required=True)
    p_check.add_argument("--token-file", required=True)

    p_render = sub.add_parser("render-manifest")
    p_render.add_argument("--namespace", required=True)
    p_render.add_argument("--workload", required=True)
    p_render.add_argument("--pause-image", required=True)

    _add_repo_args(sub.add_parser("seed"))
    _add_repo_args(sub.add_parser("reset"))

    args = parser.parse_args(argv)
    if args.command == "check-token":
        return 0 if check_token(args.api_url, args.token_file) else 1
    if args.command == "render-manifest":
        sys.stdout.write(render_demo_manifest(args.namespace, args.workload, args.pause_image))
        return 0
    if args.command == "seed":
        seed_repository(
            args.api_url,
            args.token_file,
            args.org,
            args.repo,
            args.seed_path,
            args.seed_file,
        )
        return 0
    reset_repository(
        args.api_url,
        args.token_file,
        args.org,
        args.repo,
        args.seed_path,
        args.seed_file,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
