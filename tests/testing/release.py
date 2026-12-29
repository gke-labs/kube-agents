"""Release pipeline specific test constants and fixtures."""

import pathlib
import re
import shutil
import tempfile

from tests.testing.common import (
    INVALID_GA_RELEASE_TAGS,
    MOCK_NONEXISTENT_REF,
    MOCK_NONEXISTENT_TAG,
    MOCK_SAMPLE_COMMIT_SHA,
    MOCK_SAMPLE_SHORT_SHA,
    VALID_GA_RELEASE_TAGS,
)

MOCK_REQUIRED_RELEASE_IMAGES = [
    "k8s-operator",
    "platform-agent",
    "credential-proxy",
    "kube-proxy",
    "k8s-api-proxy",
    "github-token-minter",
    "agent-sandbox",
    "pubsub-platform",
    "gke-stockout-investigator",
    "a2a-gateway",
    "a2a-worker",
    "persona-cluster",
    "persona-tse",
    "persona-fleet-audit",
    "persona-fleet-audit-project",
    "persona-helpers",
    "persona-helpers-cluster",
    "persona-project-planner",
    "persona-triage",
    "a2a-authcallout",
    "a2a-verifier",
    "a2a-dispatcher",
    "a2a-tools",
    "a2a-teams-inbound",
    "hermes-bridge",
    "web-console",
]

# A list from before the growths: what a candidate or a release line cut
# before #1068 and #2206 carries in its own common.sh. Shorter than
# MOCK_REQUIRED_RELEASE_IMAGES on purpose, so a gate reading this checkout's
# list refuses it and one reading the candidate's accepts it.
MOCK_CANDIDATE_RELEASE_IMAGES = [
    "k8s-operator",
    "platform-agent",
]
# A list longer than this checkout's: a release line that grew its list by
# backport. The candidate's list wins in this direction too.
MOCK_GROWN_RELEASE_IMAGES = MOCK_REQUIRED_RELEASE_IMAGES + ["backported-image"]

# The parse tests/test_promotion_pipeline_wiring.py applies to common.sh and
# `required_release_images_in_text` in common.sh mirrors: one copy here, so
# the wiring test and the pin test in test_release_common.py cannot drift.
REQUIRED_RELEASE_IMAGES_BLOCK_RE = re.compile(r"REQUIRED_RELEASE_IMAGES=\((.*?)\)", re.S)
RETIRED_RELEASE_IMAGES_BLOCK_RE = re.compile(r"RETIRED_RELEASE_IMAGES=\((.*?)\)", re.S)
REQUIRED_RELEASE_IMAGES_ENTRY_RE = re.compile(r"^\s*\"([^\"\s]+)\"\s*$", re.M)
REQUIRED_RELEASE_IMAGES_PATH = "scripts/release/common.sh"
# The Linux default pipe capacity. The real common.sh is larger than this and
# lists its images near the top, so a reader that stops at the list's closing
# `)` while the file is still being piped to it kills the writer with SIGPIPE
# (#2542). A fixture standing in for it has to be larger too.
PIPE_BUFFER_BYTES = 64 * 1024
PIPE_BUFFER_PADDING_LINE = "# padding past the pipe buffer, as the real common.sh runs on past its list\n"


def parse_required_release_images(common_sh_text):
    """The names REQUIRED_RELEASE_IMAGES lists in a common.sh text, in order.

    Raises ValueError naming what is wrong when the block is missing, an entry
    is not one double-quoted name on its own line, a name repeats, or the
    block is empty. Each of those is a list the release gate must not act on.
    """
    block = REQUIRED_RELEASE_IMAGES_BLOCK_RE.search(common_sh_text)
    if block is None:
        raise ValueError("REQUIRED_RELEASE_IMAGES not found in common.sh")
    entries = [line for line in block.group(1).splitlines() if line.strip()]
    required = REQUIRED_RELEASE_IMAGES_ENTRY_RE.findall(block.group(1))
    if len(set(required)) != len(entries):
        raise ValueError("an entry of REQUIRED_RELEASE_IMAGES was not read (unquoted, two on one line, or a duplicate)")
    if not required:
        raise ValueError("REQUIRED_RELEASE_IMAGES is empty")
    return required


def parse_retired_release_images(common_sh_text):
    """The names RETIRED_RELEASE_IMAGES lists in a common.sh text, in order (empty if absent)."""
    block = RETIRED_RELEASE_IMAGES_BLOCK_RE.search(common_sh_text)
    if block is None:
        return []
    entries = [line for line in block.group(1).splitlines() if line.strip()]
    retired = REQUIRED_RELEASE_IMAGES_ENTRY_RE.findall(block.group(1))
    if len(set(retired)) != len(entries):
        raise ValueError("an entry of RETIRED_RELEASE_IMAGES was not read (unquoted, two on one line, or a duplicate)")
    return retired


def write_required_release_images(repo_dir, images, larger_than=0):
    """Writes a scripts/release/common.sh under repo_dir carrying the list, in
    the shape the wiring test reads, then comment lines until the file is more
    than `larger_than` bytes. Returns its path."""
    path = pathlib.Path(repo_dir) / REQUIRED_RELEASE_IMAGES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f'  "{img}"\n' for img in images)
    text = f"#!/usr/bin/env bash\nexport REQUIRED_RELEASE_IMAGES=(\n{body})\n"
    if larger_than:
        text += PIPE_BUFFER_PADDING_LINE * (larger_than // len(PIPE_BUFFER_PADDING_LINE) + 1)
    path.write_text(text)
    return path


def commit_required_release_images(repo_dir, git, images, message="build: set the release image list", larger_than=0):
    """Commits a scripts/release/common.sh listing `images` at HEAD of the
    mock repository and returns the new commit: a candidate whose own list is
    `images`, whatever the checkout running the scripts lists."""
    write_required_release_images(repo_dir, images, larger_than)
    git("add", REQUIRED_RELEASE_IMAGES_PATH)
    git("commit", "-m", message)
    return git("rev-parse", "HEAD").stdout.strip()


MOCK_INITIAL_VERSION = "0.1.0"
MOCK_BASE_TAG_PRE_1_0 = "0.1.4"
MOCK_BASE_TAG_1_X = "1.2.3"
MOCK_RC_VALIDATED_TAG = "rc_0.2.0_validated"

# Real-shaped rc_<ts>_<sha>_validated tags, for the scheduled-release gate. The
# newer timestamp has to sort above the older one under `git tag --sort=-v:refname`,
# which is how common.sh picks the candidate.
MOCK_LATEST_VALIDATED_RC_TAG = "rc_2609010217_a1b2c3d_validated"
MOCK_OLDER_VALIDATED_RC_TAG = "rc_2608310217_9f8e7d6_validated"

# The staging promotion tags those two map to under staging_tag_for_rc, and the
# gate the GA release actually reads. Kept in step with the rc_ pair above so a
# test can tag both families on one commit and mean the same candidate.
MOCK_LATEST_STAGING_TAG = "staging_2609010217_a1b2c3d"
MOCK_OLDER_STAGING_TAG = "staging_2608310217_9f8e7d6"

# Carries the deploy-triggering prefix and not the shape. Anyone can push this;
# the release gate must not read it as evidence that the nightly matrix passed.
MOCK_HANDMADE_STAGING_TAG = "staging_hotfix"
MOCK_TARGET_RELEASE_VERSION = "0.2.0"
MOCK_TARGET_RELEASE_TAG = "0.2.0"
MOCK_TARGET_RELEASE_LINE = "0.2"
MOCK_LINE_PATCH_RELEASE_TAG = "0.2.1"
MOCK_EXPLICIT_RELEASE_VERSION_NEXT = "0.3.0"
MOCK_RELEASE_BUNDLE_VERSION = "0.3.0"
MOCK_RELEASE_BUNDLE_TAG = "0.3.0"
MOCK_DOWNGRADE_RELEASE_VERSION = "0.1.0"
MOCK_COLLIDING_RELEASE_TAG = "0.1.9"

MOCK_EMERGENCY_OVERRIDE_REASON = "INCIDENT_NUMBER critical security hotfix"

MOCK_COMMIT_MSG_FEAT = "feat(agent): add multi-cluster discovery"
MOCK_COMMIT_MSG_FIX = "fix(installer): resolve port conflict"
MOCK_COMMIT_MSG_DOCS = "docs: update installation instructions"
MOCK_COMMIT_MSG_BREAKING_PRE_1_0 = "feat(operator)!: break CRD schema format"
MOCK_COMMIT_MSG_BREAKING_1_X = "feat!: remove deprecated v1alpha1 APIs"
MOCK_COMMIT_MSG_BREAKING_BODY = "refactor: overhaul config format\n\nBREAKING CHANGE: old yaml spec is deprecated"

# Shared mock fixtures for RC environment testing (provision_environment.sh)
MOCK_GCP_PROJECT_ID = "mock-rc-project"
MOCK_GCP_REGION = "us-central1"
MOCK_GKE_CLUSTER_NAME = "mock-rc-cluster"
MOCK_IMAGE_TAG_SEMVER = "0.1.0"
MOCK_IMAGE_TAG_SHA = "01084e7dc912249e4d1176030e54f62427677ce1"
MOCK_MODEL_PROVIDER = "gemini"
MOCK_MODEL_DEFAULT_NAME = "gemini-2.0-flash"
MOCK_GEMINI_API_KEY = "test-gemini-api-key"
MOCK_PERMISSION_SET = "custom"
MOCK_REGISTRY_PREFIX = "ghcr.io/mock-org"
MOCK_CHAT_TOPIC_NAME = "custom-rc-chat-topic"
MOCK_USER_PROFILE_ENABLED = "true"
MOCK_GH_TOKEN = "mock-gh-token"
MOCK_GH_USER = "mock-github-actor"

# Mock invocation signals and file names
MOCK_CALLS_LOG = "calls.log"
MOCK_UNINSTALL_SCRIPT = "uninstall.sh"
MOCK_INSTALL_SCRIPT = "install.sh"
MOCK_UNINSTALL_FAIL_SIGNAL = "uninstall: failed as expected"
MOCK_INSTALL_SUCCESS_SIGNAL = "install: succeeded"


def create_mock_docker_binary(bin_dir, log_file=None, existing_images=(), image_digests=None):
    """Creates a mock docker CLI supporting buildx imagetools and manifest inspect."""
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    docker_path = bin_path / "docker"
    log_path = log_file if log_file else (bin_path / "docker.log")

    digests_map = {}
    if isinstance(existing_images, dict):
        digests_map.update(existing_images)
    elif isinstance(existing_images, (list, tuple, set)):
        for img in existing_images:
            digests_map[img] = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
    if image_digests:
        digests_map.update(image_digests)

    manifest_checks = ""
    imagetools_checks = ""
    for img, dig in digests_map.items():
        manifest_checks += f'  if [ "$3" = "{img}" ]; then exit 0; fi\n'
        if isinstance(dig, dict):
            fmt_val = dig.get("format", "")
            raw_val = dig.get("raw", "")
        else:
            fmt_val = dig
            raw_val = f'{{"mediaType":"application/vnd.oci.image.index.v1+json","digest":"{dig}","manifests":[{{"digest":"{dig}"}}]}}'
        imagetools_checks += f"""    if [ "$target_arg" = "{img}" ]; then
      if [ "$is_format" = "true" ]; then
        echo "{fmt_val}"
        exit 0
      fi
      if [ "$is_raw" = "true" ]; then
        printf '%s\\n' '{raw_val}'
        exit 0
      fi
      echo "Name: {img}"
      echo "Digest: {fmt_val}"
      exit 0
    fi
"""

    content = f"""#!/bin/sh
echo "mock docker: $@" >> "{log_path}"
if [ "$1" = "manifest" ] && [ "$2" = "inspect" ]; then
{manifest_checks}  exit 1
fi
if [ "$1" = "buildx" ] && [ "$2" = "imagetools" ]; then
  if [ "$3" = "inspect" ]; then
    is_format="false"
    is_raw="false"
    target_arg=""
    prev=""
    for arg in "$@"; do
      if [ "$arg" = "--raw" ]; then
        is_raw="true"
      elif [ "$prev" = "--format" ]; then
        is_format="true"
      elif [ "$arg" != "buildx" ] && [ "$arg" != "imagetools" ] && [ "$arg" != "inspect" ] && [ "$arg" != "--format" ] && [ "$arg" != "--raw" ]; then
        target_arg="$arg"
      fi
      prev="$arg"
    done
{imagetools_checks}    echo "ERROR: image not found: $target_arg" >&2
    exit 1
  fi
  if [ "$3" = "create" ]; then
    exit 0
  fi
  exit 0
fi
exit 0
"""
    docker_path.write_text(content)
    docker_path.chmod(0o755)
    return docker_path, log_path


MOCK_GHCR_TOKEN_RESPONSE = '{"token":"t"}'
MOCK_GHCR_CURL_LOG = "curl.log"
# The exit code the mock uses for a call it does not recognise, distinct from
# the 1 a real curl returns for a 404 so a test can tell "the probe ran and the
# image is absent" from "the probe was not built the way the API needs".
MOCK_GHCR_CURL_UNEXPECTED_EXIT = 99


def create_mock_ghcr_curl_binary(
    bin_dir,
    log_file=None,
    manifest_status=0,
    token_response=MOCK_GHCR_TOKEN_RESPONSE,
    manifest_http_status=None,
    token_exit=0,
):
    """Creates a mock curl answering common.sh's anonymous GHCR probe.

    It asserts the shape of the request rather than answering anything: a
    manifest call has to carry `/v2/<repo>/manifests/<ref>`, a bearer token,
    and the OCI `Accept` header, because GHCR returns 404 for a manifest
    request that omits those media types. A mock that answered any argument
    list would leave that header untested — deleting it from common.sh is a
    change that breaks every real probe and no fake one.

    Both `ghcr_image_status` and `registry_image_exists` (which delegates to
    it) probe manifests with `-w '%{http_code}'`, so a manifest call must
    carry that format flag and prints `manifest_http_status` (defaulting to
    200 when `manifest_status` is 0 and 404 otherwise) while exiting 0.
    `token_exit` makes the token call fail, which is how a registry that
    cannot be asked is staged.
    """
    if manifest_http_status is None:
        manifest_http_status = 200 if manifest_status == 0 else 404
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    curl_path = bin_path / "curl"
    log_path = log_file if log_file else (bin_path / MOCK_GHCR_CURL_LOG)

    curl_path.write_text(
        f"""#!/bin/sh
echo "mock curl: $*" >> "{log_path}"
case "$*" in
  *'/token?scope=repository:'*':pull'*)
    if [ {token_exit} -ne 0 ]; then exit {token_exit}; fi
    printf '%s' '{token_response}'; exit 0 ;;
esac
for required in '/v2/' '/manifests/' 'Authorization: Bearer ' \\
  'Accept: application/vnd.oci.image.index.v1+json' '%{{http_code}}'; do
  case "$*" in
    *"$required"*) ;;
    *)
      echo "mock curl: manifest probe missing '$required': $*" >&2
      exit {MOCK_GHCR_CURL_UNEXPECTED_EXIT}
      ;;
  esac
done
printf '%s' '{manifest_http_status}'
exit 0
"""
    )
    curl_path.chmod(0o755)
    return curl_path, log_path


MOCK_AR_REGISTRY_PREFIX = "us-docker.pkg.dev/mock-project/mock-candidates"
# A second registry a release is published to, beside the default one.
MOCK_ADDITIONAL_RELEASE_REGISTRY_PREFIX = "us-docker.pkg.dev/mock-release-project/mock-release"
MOCK_AR_ACCESS_TOKEN = "mock-google-access-token"
MOCK_AR_CURL_LOG = "ar_curl.log"
MOCK_AR_CURL_STDIN_LOG = "ar_curl_stdin.log"


def create_mock_gcloud_token_binary(bin_dir, token=MOCK_AR_ACCESS_TOKEN, exit_code=0):
    """Creates a mock gcloud answering `gcloud auth print-access-token` and nothing else.

    `token=""` is an identity with no credential and `exit_code` a gcloud that
    fails outright: the two ways common.sh's Artifact Registry probe ends up
    with no token to ask with.
    """
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    gcloud_path = bin_path / "gcloud"
    gcloud_path.write_text(
        f"""#!/bin/sh
if [ "$*" != "auth print-access-token" ]; then
  echo "mock gcloud: unexpected arguments: $*" >&2
  exit {MOCK_GHCR_CURL_UNEXPECTED_EXIT}
fi
printf '%s' '{token}'
exit {exit_code}
"""
    )
    gcloud_path.chmod(0o755)
    return gcloud_path


def create_mock_ar_curl_binary(bin_dir, manifest_http_status=200, curl_exit=0):
    """Creates a mock curl answering common.sh's Artifact Registry probe.

    Like the GHCR mock it asserts the request rather than answering anything:
    the call has to carry `/v2/<repo>/manifests/<ref>`, the OCI `Accept`
    header, and `-H @-`, and its argv must hold no bearer token, because the
    token is a live Google credential there and argv is readable by any
    process on the machine. What arrived on stdin is written to its own log
    for the test to read. `manifest_http_status` is what `-w '%{http_code}'`
    prints; `curl_exit` is a registry that could not be reached.

    Returns (curl path, argv log path, stdin log path).
    """
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    curl_path = bin_path / "curl"
    log_path = bin_path / MOCK_AR_CURL_LOG
    stdin_log_path = bin_path / MOCK_AR_CURL_STDIN_LOG

    curl_path.write_text(
        f"""#!/bin/sh
echo "mock curl: $*" >> "{log_path}"
cat >> "{stdin_log_path}"
case "$*" in
  *'Bearer '*)
    echo "mock curl: the access token is in argv: $*" >&2
    exit {MOCK_GHCR_CURL_UNEXPECTED_EXIT}
    ;;
esac
for required in '/v2/' '/manifests/' '-H @-' \\
  'Accept: application/vnd.oci.image.index.v1+json'; do
  case "$*" in
    *"$required"*) ;;
    *)
      echo "mock curl: manifest probe missing '$required': $*" >&2
      exit {MOCK_GHCR_CURL_UNEXPECTED_EXIT}
      ;;
  esac
done
if [ {curl_exit} -ne 0 ]; then exit {curl_exit}; fi
printf '%s' '{manifest_http_status}'
exit 0
"""
    )
    curl_path.chmod(0o755)
    return curl_path, log_path, stdin_log_path


def create_mock_cosign_binary(bin_dir, log_file=None, fail_sign=False, fail_sign_matching=""):
    """Creates a mock cosign CLI supporting sign commands.

    `fail_sign_matching` fails only a call whose last argument (the file or
    image signed) contains it; every other call signs.
    """
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    cosign_path = bin_path / "cosign"
    log_path = log_file if log_file else (bin_path / "cosign.log")
    exit_code = 1 if fail_sign else 0
    content = f"""#!/bin/sh
echo "mock cosign: $@" >> "{log_path}"
for last in "$@"; do :; done
if [ -n "{fail_sign_matching}" ]; then
  case "$last" in *"{fail_sign_matching}"*) exit 1 ;; esac
fi
if [ {exit_code} -eq 0 ]; then
  bundle_flag=0
  for arg in "$@"; do
    if [ "$bundle_flag" -eq 1 ]; then
      touch "$arg"
      bundle_flag=0
    elif [ "$arg" = "--bundle" ]; then
      bundle_flag=1
    fi
  done
fi
exit {exit_code}
"""
    cosign_path.write_text(content)
    cosign_path.chmod(0o755)
    return cosign_path, log_path


def empty_vex_statements_file(test):
    """A statements source with no entry, removed when `test` ends.

    The release scripts read scripts/release/openvex_statements.json unless
    VEX_STATEMENTS_FILE names another file. A test of anything else names this
    one, so an assessment a maintainer adds to the real file does not send
    that test to a registry for a digest.
    """
    temp_dir = tempfile.TemporaryDirectory()
    test.addCleanup(temp_dir.cleanup)
    path = pathlib.Path(temp_dir.name) / "openvex_statements.json"
    path.write_text('{"statements": []}\n')
    return str(path)


def link_python3(bin_dir):
    """Adds python3 to a minimal tools directory: the OpenVEX steps of the release scripts run it."""
    link = pathlib.Path(bin_dir) / "python3"
    if not link.exists():
        link.symlink_to(shutil.which("python3"))
    return bin_dir


def create_mock_gh_binary(bin_dir, log_file=None, existing_releases=(), notes_copy=None):
    """Creates a mock gh CLI supporting release view and create commands.

    `notes_copy` is a path `release create` copies its --notes-file to: the
    file is the caller's temporary one and is gone when the script returns.
    """
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    gh_path = bin_path / "gh"
    log_path = log_file if log_file else (bin_path / "gh.log")
    existing_check = ""
    for rel in existing_releases:
        existing_check += f'if [ "$3" = "{rel}" ]; then exit 0; fi\n'

    content = f"""#!/bin/sh
echo "mock gh: $@" >> "{log_path}"
if [ "$1" = "release" ] && [ "$2" = "view" ]; then
  {existing_check}
  exit 1
fi
if [ "$1" = "release" ] && [ "$2" = "create" ]; then
  prev=""
  for arg in "$@"; do
    if [ "$prev" = "--notes-file" ] && [ -n "{notes_copy or ''}" ]; then
      cp "$arg" "{notes_copy or ''}"
    fi
    prev="$arg"
  done
  exit 0
fi
if [ "$1" = "release" ] && [ "$2" = "upload" ]; then
  exit 0
fi
exit 1
"""
    gh_path.write_text(content)
    gh_path.chmod(0o755)
    return gh_path, log_path


def create_mock_helm_binary(bin_dir, log_file=None, fail_lint=False, fail_package=False, fail_push=False):
    """Creates a mock helm CLI supporting lint, package, push, and registry login commands."""
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    helm_path = bin_path / "helm"
    log_path = log_file if log_file else (bin_path / "helm.log")

    lint_exit = "exit 1" if fail_lint else "exit 0"
    package_exit = "exit 1" if fail_package else "exit 0"
    push_exit = "exit 1" if fail_push else "exit 0"

    content = f"""#!/bin/sh
echo "mock helm: $@" >> "{log_path}"
if [ "$1" = "registry" ] && [ "$2" = "login" ]; then
  # The real helm reads the password from stdin when --password-stdin is
  # given. A mock that exits without reading it races the writer: under
  # `set -o pipefail`, a `printf token | helm registry login` whose helm exits
  # first kills printf with SIGPIPE and the pipeline reports failure.
  for arg in "$@"; do
    if [ "$arg" = "--password-stdin" ]; then
      cat >/dev/null
    fi
  done
  exit 0
fi
if [ "$1" = "lint" ]; then
  {lint_exit}
fi
if [ "$1" = "package" ]; then
  if [ "{fail_package}" = "True" ]; then
    exit 1
  fi
  dest=""
  ver=""
  prev=""
  for arg in "$@"; do
    if [ "$prev" = "--destination" ]; then
      dest="$arg"
    elif [ "$prev" = "--version" ]; then
      ver="$arg"
    fi
    prev="$arg"
  done
  if [ -n "$dest" ] && [ -n "$ver" ]; then
    touch "$dest/kube-agents-${{ver}}.tgz"
  fi
  {package_exit}
fi
if [ "$1" = "push" ]; then
  if [ "{fail_push}" = "True" ]; then
    echo "mock push error" >&2
    exit 1
  fi
  echo "Pushed: $2 to $3"
  echo "Digest: sha256:1111111111111111111111111111111111111111111111111111111111111111"
  {push_exit}
fi
exit 0
"""
    helm_path.write_text(content)
    helm_path.chmod(0o755)
    return helm_path, log_path


def create_mock_git_binary(
    bin_dir,
    log_file=None,
    resolved_commit=None,
    fail_rev_parse=False,
    fail_archive=False,
):
    """Creates a mock git CLI supporting rev-parse and archive commands."""
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    git_path = bin_path / "git"
    if git_path.is_symlink() or git_path.exists():
        git_path.unlink()
    log_path = log_file if log_file else (bin_path / "git.log")

    commit_sha = resolved_commit if resolved_commit else MOCK_SAMPLE_COMMIT_SHA
    rev_parse_action = "exit 1" if fail_rev_parse else f'echo "{commit_sha}"\n  exit 0'
    repo_root = str(pathlib.Path(__file__).resolve().parents[2])
    if fail_archive:
        archive_body = "exit 1"
    else:
        archive_body = f"""if [ -d "{repo_root}/charts" ]; then
    tar -cf - -C "{repo_root}" charts/kube-agents 2>/dev/null || tar -cf - -T /dev/null
  else
    tar -cf - -T /dev/null
  fi
  exit 0"""

    content = f"""#!/bin/sh
echo "mock git: $@" >> "{log_path}"
while [ $# -gt 0 ]; do
  if [ "$1" = "-C" ]; then
    shift 2
  else
    break
  fi
done
if [ "$1" = "rev-parse" ]; then
  {rev_parse_action}
fi
if [ "$1" = "cat-file" ]; then
  exit 0
fi
if [ "$1" = "archive" ]; then
  {archive_body}
fi
exit 0
"""
    git_path.write_text(content)
    git_path.chmod(0o755)
    return git_path, log_path


# What the mock go and the mock go-licenses it builds write, for the tests of
# the license notices (create_mock_go_binary).
GO_LICENSES_PACKAGE = "github.com/google/go-licenses/v2"
MOCK_GO_LICENSES_LOG = "go-licenses.log"
MOCK_GO_LICENSE_TEXT = "mock Go LICENSE\n"
MOCK_GO_PATENTS_TEXT = "mock Go PATENTS\n"
MOCK_DEPENDENCY_MODULE = "example.com/dependency"
# The source of that module, in the directory of the mock go: `go list` names
# it. Beside the LICENSE that the mock go-licenses saves, it holds a second
# license file, notice files, and files that are not license files.
MOCK_DEPENDENCY_SOURCE = "mock-module"
MOCK_DEPENDENCY_LICENSE_FILES = {
    "LICENSE.libyaml": "mock license of the code from another project\n",
    "NOTICE": "mock NOTICE\n",
    "PATENTS": "mock PATENTS\n",
    "AUTHORS": "mock AUTHORS\n",
    "COPYING.LESSER": "mock COPYING.LESSER\n",
    "UNLICENSE": "mock UNLICENSE\n",
    "LICENCE": "mock LICENCE\n",
    "COPYRIGHT": "mock COPYRIGHT\n",
    # A name with an extension that only starts like one of code or data.
    "LICENSE.special": "mock LICENSE.special\n",
}
# The extensions of code or data, as hack/licenses/notices.sh lists them.
MOCK_NOT_TEXT_EXTENSIONS = ("go", "s", "c", "h", "js", "cjs", "mjs", "ts", "json", "html", "htm", "css", "xml", "yml", "yaml")
MOCK_DEPENDENCY_OTHER_FILES = (
    "README.md",
    "CONTRIBUTORS",
    "MIT-LICENSE",
    "copyright_test.go",
    "license.YML",
    "NOTICE.html",
    *(f"license.{extension}" for extension in MOCK_NOT_TEXT_EXTENSIONS),
)
# A module nested in MOCK_DEPENDENCY_MODULE, with its own source directory,
# LICENSE text and PATENTS. The mock module still has a package below the
# nested module's path, as a module does that had the directory before it
# became a module.
MOCK_NESTED_MODULE = f"{MOCK_DEPENDENCY_MODULE}/nested"
MOCK_NESTED_SOURCE = "mock-nested-module"
MOCK_NESTED_LICENSE_TEXT = "license of the nested module\n"
MOCK_NESTED_PATENTS_TEXT = "PATENTS of the nested module\n"
# The packages `go list` names: of the mock module (the last has the name of
# one of its license files in its path), then of the nested module.
MOCK_DEPENDENCY_PACKAGES = ("internal/pkg", "nested/old", "AUTHORS/pkg")
MOCK_NESTED_PACKAGES = ("pkg",)
# Read by the mock go-licenses: the directories under --save_path, separated
# by spaces, that `save` writes the LICENSE to (default: MOCK_DEPENDENCY_MODULE),
# as go-licenses names a library for the packages it has, not for its module.
MOCK_LIBRARY_ENV = "MOCK_GO_LICENSES_LIBRARY"
# Read by the mock go: the text of the LICENSE in the module's source
# (default: the text the mock go-licenses saves).
MOCK_SOURCE_LICENSE_ENV = "MOCK_GO_MODULE_LICENSE"
# Read by the mock go: the lines `go list` prints in place of its own.
MOCK_GO_LIST_ENV = "MOCK_GO_LIST"


def create_mock_go_binary(bin_dir, log_file=None, fail_build=False, fail_build_matching=None, fail_license_matching=None):
    """Creates a mock go CLI whose `build -o <path>` writes a placeholder binary.

    Each call logs its GOOS/GOARCH/CGO_ENABLED and arguments, so a test can read
    which platforms were built and with which flags. fail_build fails every
    build; fail_build_matching, a shell case pattern matched against
    "<GOOS>/<GOARCH> <arguments>", fails only the builds it matches.

    A build of go-licenses writes a mock of it instead, which
    hack/licenses/notices.sh can run: it logs each call to go-licenses.log
    beside the go log, `save` writes one dependency's LICENSE naming the
    platform under --save_path (and, like the real one, refuses a path that
    exists), and fail_license_matching, a pattern matched like
    fail_build_matching, makes the calls it matches report a license that is
    not allowed. `go env GOROOT` prints a directory holding a LICENSE and a
    PATENTS file. `go list` prints, as notices.sh asks for them, the import
    path, the directory and the module directory of MOCK_DEPENDENCY_PACKAGES
    and MOCK_NESTED_PACKAGES, and a blank line as a package of the standard
    library gives; the mock module's source holds the LICENSE that `save`
    writes for the platform, MOCK_DEPENDENCY_LICENSE_FILES and
    MOCK_DEPENDENCY_OTHER_FILES, and `save` writes the nested module's LICENSE
    for the library MOCK_NESTED_MODULE.
    """
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    go_path = bin_path / "go"
    log_path = log_file if log_file else (bin_path / "go.log")
    licenses_log_path = pathlib.Path(log_path).with_name(MOCK_GO_LICENSES_LOG)
    goroot = bin_path / "mock-goroot"
    goroot.mkdir(exist_ok=True)
    (goroot / "LICENSE").write_text(MOCK_GO_LICENSE_TEXT)
    (goroot / "PATENTS").write_text(MOCK_GO_PATENTS_TEXT)
    module_source = bin_path / MOCK_DEPENDENCY_SOURCE
    module_source.mkdir(exist_ok=True)
    for name, text in MOCK_DEPENDENCY_LICENSE_FILES.items():
        (module_source / name).write_text(text)
    for name in MOCK_DEPENDENCY_OTHER_FILES:
        (module_source / name).write_text("not a license file\n")
    nested_source = bin_path / MOCK_NESTED_SOURCE
    nested_source.mkdir(exist_ok=True)
    (nested_source / "LICENSE").write_text(MOCK_NESTED_LICENSE_TEXT)
    (nested_source / "PATENTS").write_text(MOCK_NESTED_PATENTS_TEXT)
    listed = [(f"{MOCK_DEPENDENCY_MODULE}/{package}", module_source / package, module_source) for package in MOCK_DEPENDENCY_PACKAGES]
    listed += [(f"{MOCK_NESTED_MODULE}/{package}", nested_source / package, nested_source) for package in MOCK_NESTED_PACKAGES]
    list_lines = "\n".join(f"  printf '%s\\t%s\\t%s\\n' \"{path}\" \"{directory}\" \"{module}\"" for path, directory, module in listed)
    build_exit = "exit 1" if fail_build else ""
    matching_exit = f'case "$GOOS/$GOARCH $*" in {fail_build_matching}) exit 1 ;; esac' if fail_build_matching else ""
    license_exit = (
        f'case "$GOOS/$GOARCH $*" in {fail_license_matching}) echo "Not allowed license MOCK found for library {MOCK_DEPENDENCY_MODULE}." >&2; exit 1 ;; esac'
        if fail_license_matching
        else ""
    )
    go_licenses_path = bin_path / "mock-go-licenses"
    go_licenses_path.write_text(
        f"""#!/bin/sh
echo "GOOS=$GOOS GOARCH=$GOARCH CGO_ENABLED=$CGO_ENABLED GOFLAGS=$GOFLAGS GOTOOLCHAIN=$GOTOOLCHAIN go-licenses $@ cwd=$PWD" >> "{licenses_log_path}"
{license_exit}
[ "$1" = "save" ] || exit 0
save_path=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--save_path" ]; then save_path="$2"; fi
  shift
done
[ -n "$save_path" ] || exit 1
if [ -e "$save_path" ]; then echo "mock go-licenses: $save_path already exists" >&2; exit 1; fi
for library in ${{{MOCK_LIBRARY_ENV}:-{MOCK_DEPENDENCY_MODULE}}}; do
  mkdir -p "$save_path/$library"
  if [ "$library" = "{MOCK_NESTED_MODULE}" ]; then
    cp "{nested_source}/LICENSE" "$save_path/$library/LICENSE"
  else
    printf 'license of a %s/%s dependency\\n' "$GOOS" "$GOARCH" > "$save_path/$library/LICENSE"
  fi
done
"""
    )
    go_licenses_path.chmod(0o755)
    content = f"""#!/bin/sh
echo "GOOS=$GOOS GOARCH=$GOARCH CGO_ENABLED=$CGO_ENABLED GOFLAGS=$GOFLAGS GOTOOLCHAIN=$GOTOOLCHAIN go $@" >> "{log_path}"
if [ "$1" = "env" ] && [ "$2" = "GOROOT" ]; then
  echo "{goroot}"
  exit 0
fi
if [ "$1" = "list" ]; then
  if [ -n "${{{MOCK_SOURCE_LICENSE_ENV}:-}}" ]; then
    printf '%s\\n' "${MOCK_SOURCE_LICENSE_ENV}" > "{module_source}/LICENSE"
  else
    printf 'license of a %s/%s dependency\\n' "$GOOS" "$GOARCH" > "{module_source}/LICENSE"
  fi
  echo
  if [ -n "${{{MOCK_GO_LIST_ENV}:-}}" ]; then
    printf '%s\\n' "${MOCK_GO_LIST_ENV}"
    exit 0
  fi
{list_lines}
  exit 0
fi
# `go -C <dir> build`, as go-licenses is built from its own module.
if [ "$1" = "-C" ]; then shift 2; fi
if [ "$1" = "build" ]; then
  {build_exit}
  {matching_exit}
  out=""
  package=""
  while [ $# -gt 0 ]; do
    if [ "$1" = "-o" ]; then out="$2"; fi
    package="$1"
    shift
  done
  if [ -n "$out" ] && [ "$package" = "{GO_LICENSES_PACKAGE}" ]; then
    cp "{go_licenses_path}" "$out"
  elif [ -n "$out" ]; then
    printf 'binary %s/%s\\n' "$GOOS" "$GOARCH" > "$out"
  fi
fi
exit 0
"""
    go_path.write_text(content)
    go_path.chmod(0o755)
    return go_path


def create_mock_tar_binary(bin_dir, fail_matching):
    """Replaces tar in bin_dir with a wrapper that fails when its arguments match.

    fail_matching is a shell case pattern matched against the arguments; any
    other call runs the real tar.
    """
    real_tar = shutil.which("tar")
    if real_tar is None:
        raise RuntimeError("tar is not on PATH")
    tar_path = pathlib.Path(bin_dir) / "tar"
    tar_path.unlink(missing_ok=True)
    tar_path.write_text(
        f"""#!/bin/sh
case "$*" in {fail_matching}) echo "mock tar: failing $*" >&2; exit 1 ;; esac
exec "{real_tar}" "$@"
"""
    )
    tar_path.chmod(0o755)
    return tar_path


def create_mock_syft_binary(bin_dir, log_file=None, fail_on_images=None):
    """Creates a mock syft CLI that writes mock SPDX or CycloneDX JSON."""
    bin_path = pathlib.Path(bin_dir)
    bin_path.mkdir(parents=True, exist_ok=True)
    syft_path = bin_path / "syft"
    log_path = log_file if log_file else (bin_path / "syft.log")

    fail_checks = ""
    if fail_on_images:
        for img in fail_on_images:
            fail_checks += f'  if [[ "$target" == *"{img}"* ]]; then echo "Mock syft error for {img}" >&2; exit 1; fi\n'

    content = f"""#!/usr/bin/env bash
echo "syft $*" >> "{log_path}"
target="$1"
format=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then
    format="$2"
    shift 2
  else
    shift
  fi
done

{fail_checks}

if [ "$format" = "spdx-json" ]; then
  echo '{{"spdxVersion":"SPDX-2.3","name":"mock-sbom","packages":[]}}'
elif [ "$format" = "cyclonedx-json" ]; then
  echo '{{"bomFormat":"CycloneDX","specVersion":"1.5","components":[]}}'
else
  echo '{{"sbom":true}}'
fi
exit 0
"""
    syft_path.write_text(content)
    syft_path.chmod(0o755)
    return syft_path, log_path


def create_mock_release_bundle_marker(
    bundle_dir, version=MOCK_RELEASE_BUNDLE_VERSION, tag=None, commit="d3be984"
):
    """Writes a .release-bundle metadata marker file into the given bundle directory."""
    bundle_path = pathlib.Path(bundle_dir)
    bundle_path.mkdir(parents=True, exist_ok=True)
    marker_file = bundle_path / ".release-bundle"
    resolved_tag = tag if tag is not None else version
    marker_file.write_text(
        f"name=kube-agents\nversion={version}\ntag={resolved_tag}\ncommit={commit}\n"
    )
    return marker_file


def populate_mock_release_files(repo_dir):
    """Populates all required release stamping files in a mock repository."""
    repo_path = pathlib.Path(repo_dir)
    for script in ["install.sh", "uninstall.sh", "upgrade.sh"]:
        (repo_path / script).write_text('#!/bin/bash\nBAKED_RELEASE_VERSION=""\n')

    chart_dir = repo_path / "charts" / "kube-agents"
    chart_dir.mkdir(parents=True, exist_ok=True)
    (chart_dir / "Chart.yaml").write_text(
        'apiVersion: v2\n'
        'name: kube-agents\n'
        'version: 0.1.0\n'
        'appVersion: "0.1.0"\n'
    )

    tf_dir = repo_path / "terraform" / "examples" / "full-install"
    tf_dir.mkdir(parents=True, exist_ok=True)
    (tf_dir / "variables.tf").write_text(
        'variable "project_id" {\n'
        '  description = "GCP Project ID"\n'
        '  type        = string\n'
        '}\n\n'
        'variable "image_tag" {\n'
        '  description = "Release image tag"\n'
        '  type        = string\n'
        '  default     = "0.1.0"\n'
        '}\n'
    )
    (tf_dir / "terraform.tfvars.example").write_text(
        'project_id = "my-project"\n'
        '# image_tag = "0.1.0"\n'
    )





# ─── The A2A readiness gate on the release path (scripts/release/a2a_readiness.sh) ──
MOCK_GKE_CONTEXT = f"gke_{MOCK_GCP_PROJECT_ID}_{MOCK_GCP_REGION}_{MOCK_GKE_CLUSTER_NAME}"
MOCK_CR_READY_AT_GENERATION_2 = "2 True 2"
MOCK_CR_STALE_READY = "2 True 1"
MOCK_CR_NOT_READY = "2 False 2"


def write_a2a_readiness_kubectl_stub(bin_dir, calls_log, ready_reads=(MOCK_CR_READY_AT_GENERATION_2,),
                                     containers="", rollout_exit=0, condition_status="True"):
    """A `kubectl` on PATH that records every call and answers the A2A readiness gate's reads.

    `ready_reads` is what successive reads of the CR's generation and Ready
    condition return, the last one repeating; `condition_status` what a read
    of any other condition's status returns; `containers` the pod template's
    container names. Every other call succeeds silently, `rollout status` with
    `rollout_exit`. Each call is one line of `calls_log`, prefixed `kubectl `.
    """
    bin_dir = pathlib.Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    reads = bin_dir / "kubectl-ready-reads"
    reads.write_text("\n".join(ready_reads) + "\n")
    counter = bin_dir / "kubectl-ready-count"
    counter.write_text("0")
    stub = bin_dir / "kubectl"
    stub.write_text(f"""#!/usr/bin/env bash
echo "kubectl $*" >> "{calls_log}"
case "$*" in
  *"config current-context"*) echo "{MOCK_GKE_CONTEXT}"; exit 0 ;;
  *".metadata.generation"*)
    n="$(cat "{counter}")"
    echo $((n + 1)) > "{counter}"
    total="$(wc -l < "{reads}")"
    [ "$n" -lt "$total" ] || n=$((total - 1))
    sed -n "$((n + 1))p" "{reads}" | tr -d '\\n'
    exit 0 ;;
  *"status.conditions"*) printf '%s' "{condition_status}"; exit 0 ;;
  *"containers[*].name"*) printf '%s' "{containers}"; exit 0 ;;
  *"rollout status"*) exit {rollout_exit} ;;
esac
exit 0
""")
    stub.chmod(0o755)
    return stub


def write_recording_stub(bin_dir, name, calls_log):
    """A command on PATH that records its arguments and succeeds."""
    bin_dir = pathlib.Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / name
    stub.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "{calls_log}"\nexit 0\n')
    stub.chmod(0o755)
    return stub
