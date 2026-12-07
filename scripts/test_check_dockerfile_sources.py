#!/usr/bin/env python3
"""Unit tests for the Dockerfile source check.

Run: cd scripts && python3 -m unittest test_check_dockerfile_sources

Nothing reaches the network and nothing builds an image: each rule gets the
text of a small Dockerfile and an inventory in a temporary folder. The list of
tracked files comes from a command runner that answers from a string. The two
tests of the real tree list its Dockerfiles with `git ls-files`, the same seam
that the script uses.
"""

import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import check_dockerfile_sources as check

REPO_ROOT = _HERE.parent
DIGEST = "sha256:" + "a" * 64
HERMES_PIN = f"v2026.9.14@{DIGEST}"
INVENTORY = {
    "images": [
        {"name": "golang", "origin": "build-time", "repository": "docker.io/library/golang", "tag": "1.27-alpine"},
        {"name": "envoy", "origin": "build-time", "repository": "docker.io/envoyproxy/envoy", "tag": "v1.39.6"},
        {"name": "static", "origin": "build-time", "repository": "gcr.io/distroless/static", "tag": "nonroot"},
        {
            "name": "debian",
            "origin": "build-time",
            "repository": "docker.io/library/debian",
            "tag": f"trixie-slim@{DIGEST}",
        },
        {
            "name": "hermes-agent",
            "origin": "build-time",
            "repository": "docker.io/nousresearch/hermes-agent",
            "tagFrom": {"file": "tags.env", "key": "HERMES_AGENT_TAG"},
        },
        {"name": "nats", "origin": "third-party", "repository": "docker.io/library/nats", "tag": "2.11.17-alpine"},
    ]
}
# A build stage on an approved base, for the tests of a later instruction.
BUILD_STAGE = "FROM golang:1.27-alpine AS build\n"
KUBECTL = "/usr/local/bin/kubectl"
KUBECTL_DOWNLOAD = f'curl -sSLf --retry 5 -o {KUBECTL} "https://dl.k8s.io/v${{V}}/kubectl"'
KUBECTL_CHECKSUM = f'echo "${{KUBECTL_SHA256}}  {KUBECTL}" | sha256sum -c -'


class RootCase(unittest.TestCase):
    """A test with a repository root in a temporary folder: an inventory and its `tagFrom` file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "images.json").write_text(json.dumps(INVENTORY), encoding="utf-8")
        (self.root / "tags.env").write_text(f"OTHER=1\nHERMES_AGENT_TAG={HERMES_PIN}\n", encoding="utf-8")

    def faults(self, text):
        return check.check_file(text, check.load_approved(self.root))

    def assert_passes(self, text):
        self.assertEqual(self.faults(text), [])

    def assert_one_fault(self, text, line, *reason_parts):
        faults = self.faults(text)
        self.assertEqual([fault_line for fault_line, _ in faults], [line], faults)
        for part in reason_parts:
            self.assertIn(part, faults[0][1])


class FromTest(RootCase):
    def test_an_arg_pair_with_the_pin_of_the_inventory_passes(self):
        self.assert_passes(
            "ARG GOLANG_IMAGE=golang\nARG GOLANG_VERSION=1.27-alpine\nFROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS build\n"
        )

    def test_a_variable_with_no_braces_resolves(self):
        self.assert_passes("ARG GOLANG_IMAGE=golang\nARG GOLANG_VERSION=1.27-alpine\nFROM $GOLANG_IMAGE:$GOLANG_VERSION\n")

    def test_an_entry_with_an_empty_pin_approves_no_image(self):
        (self.root / "tags.env").write_text("OTHER=1\n", encoding="utf-8")
        self.assert_one_fault("FROM nousresearch/hermes-agent\n", 1, "is not the pin of `nousresearch/hermes-agent`")

    def test_an_arg_pair_with_another_pin_fails(self):
        self.assert_one_fault(
            "ARG GOLANG_IMAGE=golang\nARG GOLANG_VERSION=1.26-alpine\nFROM ${GOLANG_IMAGE}:${GOLANG_VERSION}\n",
            3,
            "`1.26-alpine` is not the pin of `golang`",
            "`1.27-alpine`",
        )

    def test_each_spelling_of_a_docker_hub_repository_passes(self):
        self.assert_passes("FROM docker.io/library/golang:1.27-alpine\n")
        self.assert_passes("FROM envoyproxy/envoy:v1.39.6\n")
        self.assert_passes("FROM docker.io/envoyproxy/envoy:v1.39.6\n")
        self.assert_passes("FROM gcr.io/distroless/static:nonroot\n")

    def test_a_literal_with_the_digest_of_the_inventory_passes(self):
        self.assert_passes(f"FROM debian:trixie-slim@{DIGEST}\n")

    def test_a_literal_with_another_digest_or_no_digest_fails(self):
        self.assert_one_fault(f"FROM debian:trixie-slim@sha256:{'b' * 64}\n", 1, "is not the pin of `debian`")
        self.assert_one_fault("FROM debian:trixie-slim\n", 1, "is not the pin of `debian`")

    def test_a_wrong_tag_and_no_tag_fail(self):
        self.assert_one_fault("# base\n\nFROM golang:1.26\n", 3, "its pin `1.26` is not the pin of `golang`")
        self.assert_one_fault("FROM golang\n", 1, "is not the pin of `golang`")

    def test_an_unknown_repository_fails(self):
        self.assert_one_fault("FROM alpine:3.24\n", 1, "`alpine` is not a `build-time` entry of images.json")
        self.assert_one_fault("FROM registry.example:5000/golang:1.27-alpine\n", 1, "`registry.example:5000/golang`")

    def test_an_entry_of_another_origin_is_not_approved(self):
        self.assert_one_fault("FROM nats:2.11.17-alpine\n", 1, "`nats` is not a `build-time` entry")

    def test_a_stage_of_an_earlier_from_passes(self):
        self.assert_passes(BUILD_STAGE + "FROM build AS test\nFROM TEST\n")

    def test_a_stage_of_a_later_from_fails(self):
        self.assert_one_fault("FROM later\n" + "FROM golang:1.27-alpine AS later\n", 1, "`later`")

    def test_scratch_passes(self):
        self.assert_passes("FROM scratch AS base\n")

    def test_a_platform_option_is_ignored(self):
        self.assert_passes("FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS build\n")
        self.assert_one_fault("FROM --platform=$BUILDPLATFORM alpine:3.24 AS build\n", 1, "`alpine`")

    def test_the_tag_from_arg_with_no_default_passes_on_the_repository(self):
        text = (
            "ARG HERMES_AGENT_TAG\nARG HERMES_AGENT_IMAGE=nousresearch/hermes-agent\n"
            "FROM ${HERMES_AGENT_IMAGE}:${HERMES_AGENT_TAG} AS upstream\n"
        )
        self.assert_passes(text)

    def test_the_tag_from_arg_with_a_default_is_compared_with_the_tag_from_file(self):
        text = "ARG HERMES_AGENT_TAG={pin}\nFROM nousresearch/hermes-agent:${{HERMES_AGENT_TAG}}\n"
        self.assert_passes(text.format(pin=HERMES_PIN))
        self.assert_one_fault(text.format(pin="v2026.1.1"), 2, "`v2026.1.1` is not the pin")

    def test_another_arg_with_no_default_fails(self):
        self.assert_one_fault("ARG OTHER_TAG\nFROM nousresearch/hermes-agent:${OTHER_TAG}\n", 2, "`${OTHER_TAG}`")
        # The key of one entry does not pass for the repository of another entry.
        self.assert_one_fault("ARG HERMES_AGENT_TAG\nFROM golang:${HERMES_AGENT_TAG}\n", 2, "not the pin of `golang`")
        self.assert_one_fault("ARG BASE\nFROM ${BASE}\n", 2, "`${BASE}`")

    def test_an_arg_of_a_stage_does_not_resolve_a_later_from(self):
        text = "ARG BASE=alpine:3.24\n" + BUILD_STAGE + "ARG BASE=golang:1.27-alpine\nFROM ${BASE}\n"
        self.assert_one_fault(text, 4, "`alpine`")

    def test_a_from_in_lower_case_and_over_two_lines_is_read(self):
        self.assert_one_fault("from \\\n  alpine:3.24 \\\n  as base\n", 1, "`alpine`")


class CopyAndMountTest(RootCase):
    def test_copy_from_a_stage_or_a_stage_index_passes(self):
        self.assert_passes(BUILD_STAGE + "FROM scratch\nCOPY --from=build /out/tool /tool\nCOPY --from=0 /a /a\n")

    def test_copy_from_a_later_stage_passes(self):
        self.assert_passes("FROM scratch AS first\nCOPY --from=second /a /a\n" + "FROM golang:1.27-alpine AS second\n")

    def test_copy_from_an_approved_image_passes(self):
        self.assert_passes("FROM scratch\nCOPY --chmod=0755 --from=envoyproxy/envoy:v1.39.6 /envoy /envoy\n")

    def test_copy_from_an_image_that_is_not_approved_fails(self):
        self.assert_one_fault("FROM scratch\nCOPY --from=busybox:1.36 /bin/sh /sh\n", 2, "`busybox`")
        self.assert_one_fault("FROM scratch\nCOPY --from=golang:1.26 /a /a\n", 2, "is not the pin of `golang`")

    def test_copy_from_resolves_an_arg_of_its_stage(self):
        text = "ARG TOOLS=busybox:1.36\nFROM scratch\nARG TOOLS\nCOPY --from=${TOOLS} /bin/sh /sh\n"
        self.assert_one_fault(text, 4, "`busybox`")

    def test_a_copy_with_no_from_option_passes(self):
        self.assert_passes("FROM scratch\nCOPY files/ /files/\n")

    def test_a_mount_from_a_stage_passes(self):
        mount = "RUN --mount=type=bind,from=build,source=/,target=/mnt \\\n    cp /mnt/a /a\n"
        self.assert_passes(BUILD_STAGE + "FROM scratch\n" + mount)

    def test_a_mount_from_an_image_that_is_not_approved_fails(self):
        mounts = "--mount=type=cache,target=/c --mount=type=bind,from=busybox:1.36,target=/mnt"
        self.assert_one_fault(f"FROM scratch\nRUN {mounts} cp /mnt/a /a\n", 2, "`busybox`")


class AddTest(RootCase):
    def test_add_of_a_url_fails(self):
        self.assert_one_fault("FROM scratch\nADD https://example.com/tool.tgz /opt/\n", 2, "ADD takes a file from a URL")
        self.assert_one_fault("FROM scratch\nADD --chmod=0755 http://example.com/tool /tool\n", 2, "URL")

    def test_add_of_a_url_from_an_arg_fails(self):
        self.assert_one_fault("FROM scratch\nARG TOOL_URL=https://example.com/tool\nADD ${TOOL_URL} /tool\n", 3, "URL")

    def test_add_of_a_local_file_passes(self):
        self.assert_passes("FROM scratch\nADD files.tar.gz /files/\n")


class DownloadTest(RootCase):
    def test_curl_with_a_checksum_line_for_its_file_passes(self):
        text = f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && \\\n    {KUBECTL_CHECKSUM} && \\\n    chmod 0755 {KUBECTL}\n"
        self.assert_passes(text)

    def test_curl_with_no_checksum_line_fails(self):
        text = f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && chmod 0755 {KUBECTL}\n"
        self.assert_one_fault(text, 2, f"`curl` writes `{KUBECTL}`")

    def test_a_fault_in_a_run_of_many_lines_names_the_line_of_the_call(self):
        text = (
            BUILD_STAGE
            + "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            + "      curl \\\n"
            + "      git && \\\n"
            + "    # the key of the package repository\n"
            + "    curl -fsSL -o /tmp/tool.tar.gz \\\n"
            + '      "https://example.com/tool.tar.gz" && \\\n'
            + "    tar -xzf /tmp/tool.tar.gz -C /usr/local/bin\n"
        )
        self.assert_one_fault(text, 6, "`curl` writes `/tmp/tool.tar.gz`")

    def test_the_checksum_line_of_another_file_does_not_count(self):
        text = (
            BUILD_STAGE
            + "RUN curl -o /tmp/a https://example.com/a && \\\n"
            + "    curl -o /tmp/b https://example.com/b && \\\n"
            + '    echo "${A_SHA256}  /tmp/a" | sha256sum -c -\n'
        )
        self.assert_one_fault(text, 3, "`curl` writes `/tmp/b`")

    def test_the_checksum_line_of_another_run_does_not_count(self):
        self.assert_one_fault(f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD}\nRUN {KUBECTL_CHECKSUM}\n", 2, f"`{KUBECTL}`")

    def test_a_checksum_line_before_the_download_does_not_count(self):
        self.assert_one_fault(f"{BUILD_STAGE}RUN {KUBECTL_CHECKSUM}; {KUBECTL_DOWNLOAD}\n", 2, f"`{KUBECTL}`")

    def test_a_sha256sum_call_with_no_check_option_does_not_count(self):
        self.assert_one_fault(f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && sha256sum {KUBECTL}\n", 2, f"`{KUBECTL}`")

    def test_the_other_forms_of_the_options_are_read(self):
        check_line = "printf '%s  %s\\n' \"${SHA}\" /tmp/t | sha256sum --check"
        for download in (
            "curl --output /tmp/t https://example.com/t",
            "curl --output=/tmp/t https://example.com/t",
            "curl -fsSLo /tmp/t https://example.com/t",
            "curl -o/tmp/t https://example.com/t",
            "/usr/bin/curl https://example.com/t -o '/tmp/t'",
            "wget -O /tmp/t https://example.com/t",
            "wget -qO /tmp/t https://example.com/t",
            "wget --output-document=/tmp/t https://example.com/t",
            "sh -c 'wget --output-document /tmp/t https://example.com/t'",
        ):
            with self.subTest(download=download):
                self.assert_one_fault(f"{BUILD_STAGE}RUN {download}\n", 2, "writes `/tmp/t`")
                self.assert_passes(f"{BUILD_STAGE}RUN {download} && {check_line}\n")

    def test_an_apt_list_that_names_curl_and_wget_is_not_a_download(self):
        text = (
            BUILD_STAGE
            + "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
            + "      ca-certificates \\\n"
            + "      curl \\\n"
            + "      wget && \\\n"
            + "    go build -o /out/tool ./cmd/tool && \\\n"
            + '    echo "no curl-based program" && rm -rf /var/lib/apt/lists/*\n'
        )
        self.assert_passes(text)

    def test_a_download_to_the_standard_output_is_not_a_file(self):
        url = "https://example.com/t"
        self.assert_passes(f"{BUILD_STAGE}RUN curl -fsSL -o - {url} | tar -xz && wget -qO- {url} | tar -xz\n")

    def test_an_option_after_a_pipe_is_not_an_option_of_the_download(self):
        # A limit that the script states: a download that goes to a pipe is not seen.
        # The `-o` here is an option of `gpg`, so `curl` writes no file.
        self.assert_passes(f"{BUILD_STAGE}RUN curl -fsSL https://example.com/key | gpg --dearmor -o /tmp/key.gpg\n")

    def test_a_download_in_a_heredoc_is_read(self):
        text = (
            BUILD_STAGE
            + "RUN <<EOF\n"
            + "set -e\n"
            + "curl -fsSL \\\n"
            + "  -o /tmp/t https://example.com/t\n"
            + "tar -xzf /tmp/t\n"
            + "EOF\n"
            + "RUN true\n"
        )
        self.assert_one_fault(text, 4, "`curl` writes `/tmp/t`")
        self.assert_passes(text.replace("tar -xzf", 'echo "${SHA}  /tmp/t" | sha256sum -c -\ntar -xzf'))

    def test_the_body_of_a_heredoc_is_not_read_as_instructions(self):
        body = "from os import path\nADD https://example.com/x /x\n"
        self.assert_passes(f"{BUILD_STAGE}COPY <<-'EOF' /app/main.py\n{body}\tEOF\n")
        # With no heredoc start, the same lines are instructions.
        self.assertEqual([line for line, _ in self.faults(BUILD_STAGE + body)], [2, 3])

    def test_a_heredoc_with_no_end_line_fails(self):
        text = BUILD_STAGE + "RUN <<EOF\necho one\nFROM alpine:3.24\n"
        self.assert_one_fault(text, 2, "the heredoc `EOF` has no end line")


class TrackedDockerfilesTest(unittest.TestCase):
    def test_the_dockerfiles_of_the_git_list_are_kept(self):
        names = (
            "Dockerfile",
            "a2a/Dockerfile.gateway",
            "a2a/Dockerfile.persona-tse",
            "a2a/Dockerfile.persona-tse.dockerignore",
            "deploy/docker/Dockerfile",
            "deploy/docker/Dockerfile-old",
            "docs/my-Dockerfile",
            "scripts/check_dockerfile_sources.py",
        )
        calls = []

        def run(command, **options):
            calls.append((command, options))
            return types.SimpleNamespace(stdout="".join(f"{name}\0" for name in reversed(names)))

        self.assertEqual(
            check.tracked_dockerfiles(Path("/repo"), run),
            ["Dockerfile", "a2a/Dockerfile.gateway", "a2a/Dockerfile.persona-tse", "deploy/docker/Dockerfile"],
        )
        # `check` makes a git fault raise, so a list that git could not give is never an empty list.
        options = {"capture_output": True, "text": True, "check": True}
        self.assertEqual(calls, [(["git", "-C", "/repo", "ls-files", "-z"], options)])


class ExceptionTest(RootCase):
    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text, encoding="utf-8")

    def test_an_exception_excuses_the_line_that_holds_its_text(self):
        self.write("fixture/Dockerfile", "# a fixture\nFROM alpine:3.25\n")
        exception = check.LineException("fixture/Dockerfile", "FROM alpine:", "a fixture")
        self.assertEqual(check.check(self.root, ["fixture/Dockerfile"], exceptions=(exception,)), [])
        faults = check.check(self.root, ["fixture/Dockerfile"], exceptions=())
        self.assertEqual(len(faults), 1)
        self.assertTrue(faults[0].startswith("fixture/Dockerfile:2: the image `alpine:3.25` is not approved"), faults)

    def test_an_exception_does_not_excuse_another_file_or_another_line(self):
        self.write("fixture/Dockerfile", "FROM alpine:3.25\nFROM busybox:1.36\n")
        self.write("other/Dockerfile", "FROM alpine:3.25\n")
        exception = check.LineException("fixture/Dockerfile", "FROM alpine:", "a fixture")
        faults = check.check(self.root, ["fixture/Dockerfile", "other/Dockerfile"], exceptions=(exception,))
        self.assertEqual([fault.split(" ")[0] for fault in faults], ["fixture/Dockerfile:2:", "other/Dockerfile:1:"])

    def test_a_dead_exception_fails(self):
        self.write("fixture/Dockerfile", "FROM golang:1.27-alpine\n")
        exception = check.LineException("fixture/Dockerfile", "FROM golang:", "no fault is here")
        faults = check.check(self.root, ["fixture/Dockerfile"], exceptions=(exception,))
        self.assertEqual(len(faults), 1)
        self.assertIn("fixture/Dockerfile: the exception for a line with `FROM golang:` excuses no line", faults[0])


class MainTest(RootCase):
    def run_main(self, text):
        (self.root / "Dockerfile").write_text(text, encoding="utf-8")

        def run(command, **options):
            return types.SimpleNamespace(stdout="Dockerfile\0")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check.main(["--root", str(self.root)], run=run)
        return code, out.getvalue(), err.getvalue()

    def test_a_fault_gives_exit_code_1_and_one_line_for_each_fault(self):
        code, out, err = self.run_main("FROM alpine:3.24\nADD https://example.com/x /x\n")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        lines = err.splitlines()
        # The two faults of the file, and the exceptions of the real tree, which excuse no line here.
        self.assertEqual(len(lines), 2 + len(check.EXCEPTIONS))
        self.assertTrue(lines[0].startswith("Dockerfile:1: the image `alpine:3.24` is not approved"), lines)
        self.assertTrue(lines[1].startswith("Dockerfile:2: ADD takes a file from a URL"), lines)


class RealTreeTest(unittest.TestCase):
    """The check on the Dockerfiles of this repository."""

    def setUp(self):
        self.dockerfiles = check.tracked_dockerfiles(REPO_ROOT)

    def test_the_tree_has_no_fault(self):
        self.assertTrue(self.dockerfiles)
        self.assertEqual(check.check(REPO_ROOT, self.dockerfiles), [])

    def test_each_exception_excuses_one_line_of_the_tree_and_no_other_fault_exists(self):
        faults = check.check(REPO_ROOT, self.dockerfiles, exceptions=())
        self.assertEqual(len(faults), len(check.EXCEPTIONS), faults)
        for exception in check.EXCEPTIONS:
            with self.subTest(exception=exception.path):
                self.assertEqual(len([fault for fault in faults if fault.startswith(f"{exception.path}:")]), 1, faults)
                self.assertTrue(exception.reason)

    def test_the_main_run_passes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(check.main([]), 0)
        self.assertIn(f"{len(self.dockerfiles)} Dockerfiles", out.getvalue())


if __name__ == "__main__":
    unittest.main()
