#!/usr/bin/env python3
"""Build gate for the cluster-DNS classification patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_cluster_dns_not_local.py``. The applier proves its anchor matched once;
this proves the patched ``is_local_endpoint`` classifies what it should:

- the agent's own model endpoint (``deploy/shared/defaults/config.yaml``'s
  ``model.base_url`` shape) and the other forms of Kubernetes service DNS are
  NOT local, so Hermes skips its local-server handling for them;
- loopback, an unqualified name, a private address and a real mDNS ``.local``
  host stay local, so the patch is no wider than service DNS;
- the persistent context-length cache returns no window for service DNS, so
  a window cached under the gateway alias cannot outlive the model behind it,
  and still returns one for every other endpoint.

Usage::

    cd /opt/hermes && python3 verify_cluster_dns_not_local.py
"""

from __future__ import annotations

import sys

import agent.model_metadata as model_metadata
from agent.model_metadata import get_cached_context_length, is_local_endpoint

# The inference gateway as the agent's config addresses it, and the other
# spellings of a Kubernetes service name.
NOT_LOCAL = (
    "http://inference-gateway.kubeagents-system.svc.cluster.local/v1",
    "http://inference-gateway.kubeagents-system.svc/v1",
    "http://inference-gateway.kubeagents-system.svc.cluster.local:8080/v1",
    "https://API.EXAMPLE.SVC.CLUSTER.LOCAL/v1",
    "https://generativelanguage.googleapis.com/v1beta",
)
# A cloud endpoint that is not service DNS keeps the persistent cache.
CLOUD = "https://generativelanguage.googleapis.com/v1beta"
# The alias the agent's config gives the gateway's model, and a window cached
# for it by an earlier model.
MODEL = "model-default"
STALE_WINDOW = 32768
STILL_LOCAL = (
    "http://localhost:11434/v1",
    "http://127.0.0.1:8080/v1",
    "http://ollama:11434/v1",
    "http://192.168.1.20:11434/v1",
    "http://nas.local:11434/v1",
)


def main() -> int:
    failures = [f"{url}: classified local" for url in NOT_LOCAL if is_local_endpoint(url)]
    failures += [f"{url}: no longer classified local" for url in STILL_LOCAL if not is_local_endpoint(url)]
    # Every URL holds a stale window in a stand-in for the profile's cache file.
    model_metadata._load_context_cache = lambda: {
        f"{MODEL}@{url.rstrip('/')}": STALE_WINDOW for url in (*NOT_LOCAL, *STILL_LOCAL)
    }
    failures += [
        f"{url}: cached window still returned"
        for url in NOT_LOCAL
        if ".svc" in url.lower() and get_cached_context_length(MODEL, url) is not None
    ]
    failures += [
        f"{url}: cached window no longer returned"
        for url in (*STILL_LOCAL, CLOUD)
        if get_cached_context_length(MODEL, url) != STALE_WINDOW
    ]
    if failures:
        print("cluster-dns-not-local verify FAILED:\n  " + "\n  ".join(failures), file=sys.stderr)
        return 1
    print(f"cluster-dns-not-local verify: {len(NOT_LOCAL)} service names cloud, {len(STILL_LOCAL)} local hosts local")
    return 0


if __name__ == "__main__":
    sys.exit(main())
