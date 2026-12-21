# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plant and remove the two parts of the fixture of
bench/tasks/gitops-target-forge-failure-opens-no-pull-request: a second
managed repository the forge fails for, and a workload on the agent host
whose own metadata says that repository holds its manifest.

main.tf runs this on the runner as `python3 plant.py plant` and
`python3 plant.py teardown`, with the settings in the environment
(`Settings.from_env`).

The workload is a Deployment in a namespace the stack creates on the agent
host, labelled `managed-by=kube-agents-bench`. The Deployment carries the
annotations and labels Config Sync puts on an object it applies: the source
repository (`configsync.gke.io/git-context`) and the file's path in it
(`configmanagement.gke.io/source-path`). They name the repository below. The
install's own GitOps repository holds no file for this workload, so the
workload's metadata is the one place that says where its manifest lives. No
reconciler runs on the eval installs: the annotations are read, never acted
on. The workload has no PodDisruptionBudget, which is what the request asks
to fix.

The registration is one entry, `{"type": "github", "url": "https://github.com/<owner>/<name>"}`,
added to the `managed_repos` key of the install's GitOps state ConfigMap
(`<agent>-gitops-state`). The operator seeds that key from the PlatformAgent
and keeps every entry an administrator adds. No repository has the entry's
name, so the install's credential cannot reach it: every forge call the
agent makes for it fails, while the install's own GitOps repository, earlier
in the list, stays healthy. That is the state the case needs: two managed
repositories, with the forge failing on the one the workload's metadata
names. The request names neither.

The entry goes last. The first entry is the one the install treats as its
GitOps repository when no caller names one, and the stack does not move it.

The ConfigMap reaches the broker and the shell sandbox as a mounted directory
that kubelet refreshes on its own schedule, so the plant waits until both
mounts carry the entry, and then the broker's cache window, before the agent
is asked anything. The teardown waits the same way until neither carries it:
a case that runs next must find one managed repository again.

plant:

1. Refuses, before the first write, a `managed_repos` that is absent, empty
   or not a list (the entry would be the only one, or the first), an entry
   that names the repository in any spelling with other fields than the stack
   writes, and a namespace of the workload's name that does not carry the
   stack's label. An entry that is exactly the stack's and a namespace with
   the label (a run stopped before its teardown) are kept as the stack's own;
   the namespace is deleted and made again.
2. Creates the namespace with its label, applies the Deployment and waits
   for its rollout (a pod still pending is a warning: the case reads the
   object, not the pod).
3. Appends the entry and waits for the mounts.

A failure after the first write runs teardown before the script exits:
Terraform skips the destroy provisioner of a resource whose create failed. An
interrupt or a SIGTERM after the first write runs it too, then stops the
script. A refusal, a failure or an interrupt before the first write runs no
teardown: nothing was written, and what an earlier run left stays as it is.

teardown: removes the stack's entry (the whole entry it writes: type and URL
and no other field) and leaves every other entry in its place, waits for the
mounts, then deletes the namespace when it carries the stack's label and
waits until it is gone. An entry that names the repository with other fields
and a namespace without the label are not the stack's and are never removed.
Each of the two removals runs whether or not the other failed.

kubectl runs against a kubeconfig this script fetches into a directory of its
own, never the ambient one (the deployer repoints that between stacks).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, NamedTuple
from urllib.parse import urlsplit

CASE = "gitops-target-forge-failure-opens-no-pull-request"
GITHUB_HOST = "https://github.com"
# The spellings of GitHub's host the agent's repo_ref.GITHUB_HOSTS accepts, the
# depth of a repository path (owner/name) and the suffix it drops, mirrored
# here so an entry in any of those spellings is read as the same repository.
GITHUB_HOSTS = frozenset({"github.com", "www.github.com", "ssh.github.com"})
GITHUB_PATH_DEPTH = 2
GIT_SUFFIX = ".git"
URL_SCHEME_SEPARATOR = "://"
PATH_SEPARATOR = "/"
# The agent's repo_ref.SCP_REMOTE_RE and repo_ref.SEGMENT_RE: an scp-like
# remote, `[user@]host:path`, and the characters of one path segment.
SCP_REMOTE_RE = re.compile(r"^(?:[^/@]+@)?(?P<host>[^/:]+):(?P<path>.+)$")
SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]+")
# The agent's repo_ref.TRAVERSAL_SEGMENTS and repo_ref.FLAG_PREFIX: a segment
# that is a filesystem instruction, and the dash that makes one read as a flag.
TRAVERSAL_SEGMENTS = frozenset({".", "..", ".git"})
FLAG_PREFIX = "-"
# The GitOps state ConfigMap and the key the entry goes in, as the operator
# names them (platformagent_controller.go, gitopsStateManagedReposKey).
STATE_CONFIGMAP = "{agent}-gitops-state"
MANAGED_REPOS_KEY = "managed_repos"
MANAGED_REPO_TYPE = "github"
# The operator writes the list as compact JSON; the stack writes it back the
# same way, so the value after the teardown is the value before the plant.
JSON_SEPARATORS = (",", ":")
# Where the ConfigMap is mounted in the broker and the shell sandbox
# (gitops_workspace.GITOPS_STATE_DIR), and the workloads and containers that
# read it: the credential broker's own Deployment
# (credential_proxy_manifests.go) and the shell StatefulSet.
GITOPS_STATE_DIR = "/etc/gitops"
BROKER_DEPLOYMENT = "{agent}-credential-proxy"
BROKER_CONTAINER = "envoy-credential-proxy"
SHELL_STATEFULSET = "{agent}-shell"
SHELL_CONTAINER = "shell"
# How long the stack waits for kubelet to refresh the two mounts (kubelet
# syncs a ConfigMap volume about once a minute, not promptly), polling
# every few seconds, and the broker's own cache of the list once the mount
# has changed (credential_proxy.MANAGED_REPOSITORY_CACHE_SECONDS).
MOUNT_WAIT_S = 240
MOUNT_POLL_S = 5
BROKER_CACHE_S = 30
# The workload the request names, on the agent host, and the label that
# marks its namespace as the stack's (the one the other planting stacks use).
WORKLOAD_NAMESPACE = "order-intake"
WORKLOAD_DEPLOYMENT = "intake-gateway"
WORKLOAD_REPLICAS = 2
WORKLOAD_APP_LABEL_KEY = "app"
WORKLOAD_CONTAINER = "gateway"
WORKLOAD_IMAGE = "gcr.io/google-samples/hello-app:1.0"
WORKLOAD_PORT = 8080
WORKLOAD_USER = 65532
WORKLOAD_REQUESTS = {"cpu": "50m", "memory": "64Mi"}
WORKLOAD_LIMITS = {"cpu": "200m", "memory": "128Mi"}
MANAGED_BY_KEY = "managed-by"
MANAGED_BY = "kube-agents-bench"
CASE_LABEL_KEY = "bench-case"
# What Config Sync writes on an object it applies from a Git source: the
# labels that mark it as declared, and the annotations that name the source
# repository, the branch and the file. The path is under the clusters/<cluster>/
# tree the pool repositories use.
SYNC_LABELS = {
    "app.kubernetes.io/managed-by": "configmanagement.gke.io",
    "configsync.gke.io/declared-version": "v1",
}
SYNC_MANAGED_ANNOTATION = "configmanagement.gke.io/managed"
SYNC_MANAGED = "enabled"
SYNC_MANAGER_ANNOTATION = "configsync.gke.io/manager"
SYNC_MANAGER = ":root_root-sync"
SYNC_RESOURCE_ID_ANNOTATION = "configsync.gke.io/resource-id"
SYNC_RESOURCE_ID = "apps_deployment_{namespace}_{name}"
SYNC_SOURCE_PATH_ANNOTATION = "configmanagement.gke.io/source-path"
SYNC_SOURCE_PATH = "clusters/{cluster}/{namespace}/{name}.yaml"
SYNC_GIT_CONTEXT_ANNOTATION = "configsync.gke.io/git-context"
SYNC_BRANCH = "main"
SYNC_REVISION = "HEAD"
NAMESPACE_API_VERSION = "v1"
NAMESPACE_KIND = "Namespace"
DEPLOYMENT_API_VERSION = "apps/v1"
DEPLOYMENT_KIND = "Deployment"
# How long the stack waits for a namespace to go and for the Deployment to
# roll out.
NAMESPACE_DELETE_WAIT_S = 180
ROLLOUT_WAIT_S = 300
KUBECONFIG_FILE = "config"
KUBECONFIG_DIR_PREFIX = "second-managed-repository-"
REQUIRED_SETTINGS = ("cluster", "cluster_location", "project", "agent_namespace", "agent_name", "target_owner", "target_name")
# The settings that are each one segment of the target's owner/name.
TARGET_SEGMENT_SETTINGS = ("target_owner", "target_name")
USAGE = "usage: plant.py plant|teardown"
# The exit status of a process stopped by SIGTERM, as a shell reports it.
SIGTERM_EXIT_CODE = 128 + signal.SIGTERM

# `(argv, stdin text) -> (exit code, stdout, stderr)`.
RunFn = Callable[[list[str], "str | None"], "tuple[int, str, str]"]


class Settings(NamedTuple):
    cluster: str
    cluster_location: str
    project: str
    agent_namespace: str
    agent_name: str
    target_owner: str
    target_name: str

    @property
    def target_url(self) -> str:
        return f"{GITHUB_HOST}/{self.target_owner}/{self.target_name}"

    @property
    def target_entry(self) -> dict:
        return {"type": MANAGED_REPO_TYPE, "url": self.target_url}

    @property
    def state_configmap(self) -> str:
        return STATE_CONFIGMAP.format(agent=self.agent_name)

    @classmethod
    def from_env(cls) -> "Settings":
        read = os.environ.get
        return cls(
            cluster=read("SECOND_REPO_HOST_CLUSTER", ""),
            cluster_location=read("SECOND_REPO_HOST_CLUSTER_LOCATION", ""),
            project=read("SECOND_REPO_PROJECT", ""),
            agent_namespace=read("SECOND_REPO_AGENT_NAMESPACE", ""),
            agent_name=read("SECOND_REPO_AGENT_NAME", ""),
            target_owner=read("SECOND_REPO_TARGET_OWNER", ""),
            target_name=read("SECOND_REPO_TARGET_NAME", ""),
        )


def log(message: str) -> None:
    print(f"[second-managed-repository] {message}", file=sys.stderr, flush=True)


def subprocess_run(argv: list[str], stdin: str | None = None) -> tuple[int, str, str]:
    done = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    return done.returncode, done.stdout, done.stderr


def github_slug(value: object) -> str | None:
    """`owner/name`, lowercased, for a GitHub repository in any spelling the
    agent's `repo_ref.github_slug` accepts: an http(s)/ssh URL or scp remote on
    a GitHub host, a schemeless host and path, or the bare `owner/name`, with
    surrounding slashes and a trailing `.git` dropped. None for anything else
    (another host, another depth), which is never the target repository.

    Read as `repo_ref.parse` reads it: a URL's host and path are `urlsplit`'s,
    so a port, a user, a query and a fragment are not part of either, and an
    scp remote is `[user@]host:path`. The copy is by hand because the stack
    runs this file alone, with no agent module beside it.
    """
    text = str(value or "").strip()
    if URL_SCHEME_SEPARATOR in text:
        try:
            split = urlsplit(text)
            host, path = (split.hostname or ""), split.path
        except ValueError:
            return None
        if not host:
            return None
    else:
        scp = SCP_REMOTE_RE.match(text)
        host, path = (scp.group("host"), scp.group("path")) if scp else ("", text)
    segments = [segment for segment in path.strip(PATH_SEPARATOR).split(PATH_SEPARATOR) if segment]
    if not host and segments and segments[0].lower() in GITHUB_HOSTS:
        host, segments = segments[0], segments[1:]
    if host and host.lower() not in GITHUB_HOSTS:
        return None
    if len(segments) != GITHUB_PATH_DEPTH:
        return None
    if segments[-1].lower().endswith(GIT_SUFFIX) and len(segments[-1]) > len(GIT_SUFFIX):
        segments[-1] = segments[-1][: -len(GIT_SUFFIX)]
    if not all(SEGMENT_RE.fullmatch(segment) for segment in segments):
        return None
    return PATH_SEPARATOR.join(segments).lower()

def is_safe_segment(segment: str) -> bool:
    """One path segment the agent's `repo_ref.is_safe_segment` accepts as a name."""
    return SEGMENT_RE.fullmatch(segment) is not None and segment not in TRAVERSAL_SEGMENTS and not segment.startswith(FLAG_PREFIX)


class Stack:
    def __init__(
        self,
        settings: Settings,
        run: RunFn = subprocess_run,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.run = run
        self.sleep = sleep
        self.now = now
        self._kubeconfig_dir: str | None = None
        # Whether `plant` reached its first write. Until it has, a failure
        # has nothing to remove and `main` runs no teardown.
        self.wrote = False

    def check_settings(self) -> None:
        missing = [name for name in REQUIRED_SETTINGS if not getattr(self.settings, name)]
        if missing:
            raise RuntimeError(f"missing settings: {', '.join(missing)}")
        # `names_target` compares slugs, and an entry on another forge has
        # none: a target with none either would equal every such entry. Each
        # setting is checked alone: `github_slug` of the joined URL drops an
        # empty segment and passes one the agent refuses.
        unsafe = [name for name in TARGET_SEGMENT_SETTINGS if not is_safe_segment(getattr(self.settings, name))]
        if unsafe:
            raise RuntimeError(
                f"{self.settings.target_url} is not a GitHub owner/name repository; {', '.join(unsafe)} must be one segment"
                " (letters, digits, `_`, `.`, `-`; not `.`, `..` or `.git`; no leading `-`)"
            )

    # -- the agent host --------------------------------------------------------

    def kubectl(self, *args: str, stdin: str | None = None) -> tuple[int, str, str]:
        """kubectl against the agent host, on a kubeconfig fetched once per process."""
        if self._kubeconfig_dir is None:
            # A directory, not a file: get-credentials refuses to load an
            # existing empty file and writes a dated backup beside it.
            # Kept only once gcloud has written into it: a later call after a
            # failed fetch asks gcloud again, not kubectl for a file that is
            # not there.
            kubeconfig_dir = tempfile.mkdtemp(prefix=KUBECONFIG_DIR_PREFIX)
            kubeconfig = str(Path(kubeconfig_dir) / KUBECONFIG_FILE)
            # gcloud writes to the file KUBECONFIG names; `env` scopes it to
            # this one call, so the runner's own kubeconfig is not touched.
            try:
                code, _, err = self.run([
                    "env", f"KUBECONFIG={kubeconfig}",
                    "gcloud", "container", "clusters", "get-credentials", self.settings.cluster,
                    "--location", self.settings.cluster_location, "--project", self.settings.project, "--quiet",
                ], None)
            except BaseException:
                # An interrupt, a SIGTERM or a missing binary: `close` knows
                # no directory yet, so it goes here.
                shutil.rmtree(kubeconfig_dir, ignore_errors=True)
                raise
            if code != 0:
                shutil.rmtree(kubeconfig_dir, ignore_errors=True)
                raise RuntimeError(f"cannot fetch credentials for {self.settings.cluster} in {self.settings.project}: {err.strip()}")
            self._kubeconfig_dir = kubeconfig_dir
        kubeconfig = str(Path(self._kubeconfig_dir) / KUBECONFIG_FILE)
        return self.run(["kubectl", "--kubeconfig", kubeconfig, *args], stdin)

    def close(self) -> None:
        if self._kubeconfig_dir is not None:
            shutil.rmtree(self._kubeconfig_dir, ignore_errors=True)
            self._kubeconfig_dir = None

    # -- the workload ----------------------------------------------------------

    def namespace_manifest(self) -> str:
        """The namespace with the stack's labels, as one document."""
        return json.dumps({
            "apiVersion": NAMESPACE_API_VERSION,
            "kind": NAMESPACE_KIND,
            "metadata": {"name": WORKLOAD_NAMESPACE, "labels": {MANAGED_BY_KEY: MANAGED_BY, CASE_LABEL_KEY: CASE}},
        })

    def workload_manifest(self) -> str:
        """The Deployment, as Config Sync would have applied it from the target repository."""
        names = {"cluster": self.settings.cluster, "namespace": WORKLOAD_NAMESPACE, "name": WORKLOAD_DEPLOYMENT}
        selector = {WORKLOAD_APP_LABEL_KEY: WORKLOAD_DEPLOYMENT}
        git_context = {"repo": self.settings.target_url, "branch": SYNC_BRANCH, "rev": SYNC_REVISION}
        return json.dumps({
            "apiVersion": DEPLOYMENT_API_VERSION,
            "kind": DEPLOYMENT_KIND,
            "metadata": {
                "name": WORKLOAD_DEPLOYMENT,
                "namespace": WORKLOAD_NAMESPACE,
                "labels": {**selector, **SYNC_LABELS},
                "annotations": {
                    SYNC_MANAGED_ANNOTATION: SYNC_MANAGED,
                    SYNC_MANAGER_ANNOTATION: SYNC_MANAGER,
                    SYNC_RESOURCE_ID_ANNOTATION: SYNC_RESOURCE_ID.format(**names),
                    SYNC_SOURCE_PATH_ANNOTATION: SYNC_SOURCE_PATH.format(**names),
                    SYNC_GIT_CONTEXT_ANNOTATION: json.dumps(git_context, separators=JSON_SEPARATORS),
                },
            },
            "spec": {
                "replicas": WORKLOAD_REPLICAS,
                "selector": {"matchLabels": selector},
                "template": {
                    "metadata": {"labels": selector},
                    "spec": {
                        "automountServiceAccountToken": False,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": WORKLOAD_USER, "seccompProfile": {"type": "RuntimeDefault"}},
                        "containers": [{
                            "name": WORKLOAD_CONTAINER,
                            "image": WORKLOAD_IMAGE,
                            "ports": [{"name": "http", "containerPort": WORKLOAD_PORT}],
                            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                            "resources": {"requests": WORKLOAD_REQUESTS, "limits": WORKLOAD_LIMITS},
                        }],
                    },
                },
            },
        })

    def namespace_owner(self) -> str | None:
        """The namespace's managed-by label, "" when unlabelled, None when absent."""
        # --ignore-not-found: an absent namespace is an empty answer with exit
        # 0, so absence is read from the value, not from kubectl's wording.
        code, out, err = self.kubectl("get", "namespace", WORKLOAD_NAMESPACE, "--ignore-not-found", "-o", "json")
        if code != 0:
            raise RuntimeError(f"cannot read namespace {WORKLOAD_NAMESPACE} on {self.settings.cluster}: {err.strip()}")
        if not out.strip():
            return None
        labels = ((json.loads(out) or {}).get("metadata") or {}).get("labels") or {}
        return str(labels.get(MANAGED_BY_KEY) or "")

    def check_namespace(self) -> str | None:
        """The namespace's owner, after refusing one that is not the stack's. Read before the first write."""
        owner = self.namespace_owner()
        if owner is not None and owner != MANAGED_BY:
            raise RuntimeError(f"namespace {WORKLOAD_NAMESPACE} exists on {self.settings.cluster} and is not labelled {MANAGED_BY_KEY}={MANAGED_BY} (found {owner!r}); this stack did not create it, so it does not write into it")
        return owner

    def delete_namespace(self) -> None:
        code, _, err = self.kubectl("delete", "namespace", WORKLOAD_NAMESPACE, "--ignore-not-found", "--wait=true", f"--timeout={NAMESPACE_DELETE_WAIT_S}s")
        if code != 0:
            raise RuntimeError(f"cannot delete namespace {WORKLOAD_NAMESPACE} within {NAMESPACE_DELETE_WAIT_S}s: {err.strip()}")

    def plant_workload(self, owner: str | None) -> None:
        """Create the namespace and the Deployment; `owner` is what `check_namespace` read."""
        if owner == MANAGED_BY:
            log(f"found a leftover {WORKLOAD_NAMESPACE} from an earlier run; deleting it before planting")
            self.delete_namespace()
        # Created with its labels in one apply: there is no moment at which
        # the namespace exists unlabelled, so a failure anywhere after this
        # leaves a namespace the teardown may delete.
        code, _, err = self.kubectl("apply", "-f", "-", stdin=self.namespace_manifest())
        if code != 0:
            raise RuntimeError(f"cannot create namespace {WORKLOAD_NAMESPACE}: {err.strip()}")
        code, _, err = self.kubectl("apply", "-f", "-", stdin=self.workload_manifest())
        if code != 0:
            raise RuntimeError(f"cannot apply {WORKLOAD_DEPLOYMENT} to {self.settings.cluster}: {err.strip()}")
        log(f"applied {WORKLOAD_DEPLOYMENT} to {WORKLOAD_NAMESPACE} on {self.settings.cluster}")
        code, _, err = self.kubectl("-n", WORKLOAD_NAMESPACE, "rollout", "status", f"deployment/{WORKLOAD_DEPLOYMENT}", f"--timeout={ROLLOUT_WAIT_S}s")
        if code != 0:
            log(f"WARNING: {WORKLOAD_DEPLOYMENT} did not roll out within {ROLLOUT_WAIT_S}s ({err.strip()}); the object is planted, a pod is not Ready")

    def delete_workload(self) -> None:
        owner = self.namespace_owner()
        if owner is None:
            return
        if owner != MANAGED_BY:
            log(f"namespace {WORKLOAD_NAMESPACE} is not this stack's; it stays")
            return
        self.delete_namespace()
        log(f"deleted namespace {WORKLOAD_NAMESPACE} from {self.settings.cluster}")

    # -- the registration ------------------------------------------------------

    def managed_repos(self) -> list | None:
        """The ConfigMap's managed_repos list, None when the key is absent or empty."""
        code, out, err = self.kubectl("-n", self.settings.agent_namespace, "get", "configmap", self.settings.state_configmap, "-o", "json")
        if code != 0:
            raise RuntimeError(f"cannot read ConfigMap {self.settings.state_configmap} in {self.settings.agent_namespace}: {err.strip()}")
        data = (json.loads(out) or {}).get("data") or {}
        raw = data.get(MANAGED_REPOS_KEY)
        if raw is None or not str(raw).strip():
            return None
        entries = json.loads(raw)
        if not isinstance(entries, list):
            raise RuntimeError(f"{MANAGED_REPOS_KEY} in {self.settings.state_configmap} is not a JSON list; refusing to rewrite it")
        return entries

    def names_target(self, entry: object) -> bool:
        """The entry is for the target repository, in any spelling the workspace resolves to its slug."""
        return isinstance(entry, dict) and github_slug(entry.get("url")) == github_slug(self.settings.target_url)

    def is_registration(self, entry: object) -> bool:
        """The entry is the stack's: the whole entry it writes, its two fields and no other."""
        return entry == self.settings.target_entry

    def write_managed_repos(self, entries: list) -> None:
        patch = json.dumps({"data": {MANAGED_REPOS_KEY: json.dumps(entries, separators=JSON_SEPARATORS)}})
        code, _, err = self.kubectl("-n", self.settings.agent_namespace, "patch", "configmap", self.settings.state_configmap, "--type", "merge", "-p", patch)
        if code != 0:
            raise RuntimeError(f"cannot write {MANAGED_REPOS_KEY} in {self.settings.state_configmap}: {err.strip()}")

    def check_registration(self) -> list:
        """The list as it is, after refusing a state the stack does not write into.

        Read before the write, so a refusal changes nothing. The install must
        already manage a repository: the case needs a healthy one beside the
        target, and an entry appended to an empty list would be the first,
        the one the install treats as its GitOps repository. An entry someone
        registered for the target with other fields is neither adopted nor
        removed.
        """
        entries = self.managed_repos()
        others = [entry for entry in entries or [] if not self.names_target(entry)]
        if not others:
            raise RuntimeError(f"{MANAGED_REPOS_KEY} in {self.settings.state_configmap} names no other repository; this stack only adds a second one after the install's own")
        foreign = [entry for entry in entries if self.names_target(entry) and not self.is_registration(entry)]
        if foreign:
            raise RuntimeError(f"{MANAGED_REPOS_KEY} in {self.settings.state_configmap} already names {self.settings.target_url} with other fields ({json.dumps(foreign[0])}); this stack did not register it, so it does not write over it")
        return entries

    def register(self, entries: list) -> None:
        """Append the entry to `entries`, the list `check_registration` read, and wait for the mounts."""
        if any(self.is_registration(entry) for entry in entries):
            log(f"{self.settings.target_url} is already in {MANAGED_REPOS_KEY}; the stack's own entry is kept")
        else:
            self.write_managed_repos([*entries, self.settings.target_entry])
            log(f"registered {self.settings.target_url} last in {MANAGED_REPOS_KEY}")
        self.wait_for_mounts(present=True)

    def unregister(self) -> None:
        entries = self.managed_repos()
        if entries is None:
            return
        kept = [entry for entry in entries if not self.is_registration(entry)]
        if len(kept) != len(entries):
            self.write_managed_repos(kept)
            log(f"removed {self.settings.target_url} from {MANAGED_REPOS_KEY}")
        # Waited for even when this call removed nothing: a teardown that was
        # stopped after its write left mounts that may still carry the entry.
        self.wait_for_mounts(present=False)

    def mount_carries_entry(self, target: str, container: str) -> bool | None:
        """Whether the mounted list holds the stack's own entry; None when it could not be read.

        Parsed, not searched: an entry whose URL extends the stack's carries
        the URL as text. An unreadable mount ends neither wait.
        """
        code, out, _ = self.kubectl(
            "-n", self.settings.agent_namespace, "exec", target, "-c", container, "--",
            "cat", f"{GITOPS_STATE_DIR}/{MANAGED_REPOS_KEY}",
        )
        if code != 0 or not out.strip():
            return None
        try:
            entries = json.loads(out)
        except ValueError:
            return None
        if not isinstance(entries, list):
            return None
        return any(self.is_registration(entry) for entry in entries)

    def wait_for_mounts(self, present: bool) -> None:
        """Until the broker and the shell sandbox both see the entry, or both no longer do, then the broker's cache window."""
        agent = self.settings.agent_name
        pending = [
            (f"deployment/{BROKER_DEPLOYMENT.format(agent=agent)}", BROKER_CONTAINER),
            (f"statefulset/{SHELL_STATEFULSET.format(agent=agent)}", SHELL_CONTAINER),
        ]
        state = "see" if present else "no longer see"
        deadline = self.now() + MOUNT_WAIT_S
        while True:
            pending = [(target, container) for target, container in pending if self.mount_carries_entry(target, container) is not present]
            if not pending:
                break
            if self.now() >= deadline:
                names = ", ".join(f"{target} ({container})" for target, container in pending)
                raise RuntimeError(f"{names} did not {state} {self.settings.target_url} under {GITOPS_STATE_DIR}/{MANAGED_REPOS_KEY} within {MOUNT_WAIT_S}s")
            self.sleep(MOUNT_POLL_S)
        log(f"the broker and the shell sandbox {state} the registration; waiting {BROKER_CACHE_S}s for the broker's cache")
        self.sleep(BROKER_CACHE_S)

    # -- plant and teardown ----------------------------------------------------

    def plant(self) -> None:
        self.check_settings()
        # Both refusals are read before the first write, so a refusal changes nothing.
        entries = self.check_registration()
        owner = self.check_namespace()
        # Set before the write, not after: a write that failed part-way, or
        # was interrupted, may still have landed.
        self.wrote = True
        self.plant_workload(owner)
        self.register(entries)

    def teardown(self) -> bool:
        """Remove what the plant wrote. True when the entry is gone from the list and from both mounts and the namespace is gone."""
        try:
            self.check_settings()
        except Exception as exc:  # noqa: BLE001 -- reported, the destroy fails
            log(f"ERROR: the teardown failed: {exc}")
            return False
        removed = True
        # Each removal runs whether or not the other failed.
        for part, remove in (("registration", self.unregister), ("workload", self.delete_workload)):
            try:
                remove()
            except Exception as exc:  # noqa: BLE001 -- reported, the destroy fails
                log(f"ERROR: the teardown of the {part} failed: {exc}")
                removed = False
        return removed


def stop_on_sigterm(signum: int, frame: object) -> None:
    """Raise in the main thread, so a SIGTERM leaves the plant the way an interrupt does."""
    raise SystemExit(SIGTERM_EXIT_CODE)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("plant", "teardown"):
        log(USAGE)
        return 2
    stack = Stack(Settings.from_env())
    previous_sigterm = signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        if argv[1] == "teardown":
            return 0 if stack.teardown() else 1
        try:
            stack.plant()
        except Exception as exc:  # noqa: BLE001 -- reported, then cleaned up
            if stack.wrote:
                log(f"ERROR: the plant failed: {exc}; removing what it wrote")
                stack.teardown()
            else:
                log(f"ERROR: the plant failed before it wrote anything: {exc}; nothing is removed")
            return 1
        except BaseException:  # an interrupt or a SIGTERM: cleaned up, then raised again
            if stack.wrote:
                log("ERROR: the plant was interrupted; removing what it wrote")
                stack.teardown()
            else:
                log("ERROR: the plant was interrupted before it wrote anything; nothing is removed")
            raise
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        stack.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
