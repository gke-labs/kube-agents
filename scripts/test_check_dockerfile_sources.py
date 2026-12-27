#!/usr/bin/env python3
"""Unit tests for the Dockerfile source check.

Run: cd scripts && python3 -m unittest test_check_dockerfile_sources

Nothing reaches the network and nothing builds an image: each rule gets the
text of a small Dockerfile and an inventory in a temporary folder. The list of
files comes from a command runner that answers from a string. The tests of the
real tree list its Dockerfiles with `git ls-files`, the same seam that the
script uses.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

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

    def test_an_arg_default_that_names_an_arg_above_it_resolves(self):
        self.assert_passes("ARG GOLANG_VERSION=1.27-alpine\nARG BASE=golang:${GOLANG_VERSION}\nFROM ${BASE}\n")
        self.assert_passes("ARG TAG=1.27-alpine\nARG REFERENCE=golang:$TAG\nARG BASE=${REFERENCE}\nFROM ${BASE}\n")
        self.assert_one_fault("ARG TAG=1.26\nARG BASE=golang:${TAG}\nFROM ${BASE}\n", 3, "`1.26` is not the pin")

    def test_an_arg_default_takes_the_values_at_its_own_line(self):
        # As Docker does: a later ARG line does not change a default above it.
        text = "ARG TAG=1.26\nARG BASE=golang:${TAG}\nARG TAG=1.27-alpine\nFROM ${BASE}\n"
        self.assert_one_fault(text, 4, "`1.26` is not the pin")

    def test_the_library_spelling_of_a_docker_hub_repository_passes(self):
        self.assert_passes("FROM library/golang:1.27-alpine\n")
        self.assert_one_fault("FROM library/alpine:3.24\n", 1, "`library/alpine`")

    def test_a_lone_continuation_mark_is_no_instruction(self):
        self.assert_passes(BUILD_STAGE + "\\\n")
        self.assert_passes("\\")
        self.assert_one_fault("FROM alpine:3.24\n\\", 1, "`alpine`")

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

    def test_a_build_arg_entry_requires_arg_from_except_in_plugin_and_persona_dockerfiles(self):
        inv = {"images": [{**INVENTORY["images"][0], "buildArg": "GOLANG_IMAGE"}]}
        (self.root / "images.json").write_text(json.dumps(inv), encoding="utf-8")
        literal = "FROM golang:1.27-alpine\n"
        self.assert_one_fault(literal, 1, "must parameterize repository (`${GOLANG_IMAGE}`)")
        self.assert_one_fault("ARG GOLANG_IMAGE=golang\nARG GO_VERSION=1.27-alpine\nFROM ${GOLANG_IMAGE}:${GO_VERSION}\n", 3, "`${GOLANG_VERSION}`")
        self.assert_one_fault("ARG GOLANG_IMAGE=golang GOLANG_VERSION=1.27-alpine\nFROM ${GOLANG_IMAGE}:${GOLANG_VERSION}\n", 2, "`${GOLANG_VERSION}`")
        self.assert_passes("ARG GOLANG_IMAGE=golang\nARG GOLANG_VERSION=1.27-alpine\nFROM ${GOLANG_IMAGE}:${GOLANG_VERSION}\n")
        for path in ("agentplugins/foo/Dockerfile", "a2a/Dockerfile.persona-foo"):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(literal, encoding="utf-8")
        self.assertEqual(
            check.check(self.root, ["agentplugins/foo/Dockerfile", "a2a/Dockerfile.persona-foo"], exceptions=(), not_read=()),
            [],
        )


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

    def test_add_of_a_url_with_a_sha256_checksum_option_passes(self):
        self.assert_passes(f"FROM scratch\nADD --checksum={DIGEST} https://example.com/tool /tool\n")
        self.assert_passes(f"FROM scratch\nADD --chmod=0755 --checksum={DIGEST} https://example.com/tool /tool\n")
        text = f"FROM scratch\nARG TOOL_SUM={DIGEST}\nADD --checksum=${{TOOL_SUM}} https://example.com/tool /tool\n"
        self.assert_passes(text)

    def test_add_of_a_url_with_another_checksum_option_fails(self):
        self.assert_one_fault("FROM scratch\nADD --checksum=sha256:abc https://example.com/tool /tool\n", 2, "URL")
        self.assert_one_fault("FROM scratch\nARG TOOL_SUM\nADD --checksum=${TOOL_SUM} https://example.com/t /t\n", 3, "URL")
        # The option is read only before the source: here it is a file name.
        self.assert_one_fault(f"FROM scratch\nADD https://example.com/tool --checksum={DIGEST} /tool\n", 2, "URL")

    def test_add_of_a_local_file_passes(self):
        self.assert_passes("FROM scratch\nADD files.tar.gz /files/\n")


class DownloadTest(RootCase):
    def test_curl_with_a_checksum_line_for_its_file_passes(self):
        text = f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && \\\n    {KUBECTL_CHECKSUM} && \\\n    chmod 0755 {KUBECTL}\n"
        self.assert_passes(text)

    def test_the_fault_of_a_download_says_how_a_checked_file_gets_through(self):
        reason = self.faults(f"{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD}\n")[0][1]
        self.assertIn("If another check covers that file, add a line to EXCEPTIONS in this script", reason)

    def test_an_output_name_that_is_a_positional_parameter_is_not_followed(self):
        # The form of a shell function: the caller gives the name, and each file gets its checksum line.
        text = (
            BUILD_STAGE
            + "RUN set -eu; \\\n"
            + '    fetch() { curl -sSLf --retry 8 --retry-all-errors -o "$1" "$2"; }; \\\n'
            + '    fetch cosign "https://example.com/cosign-linux-${TARGETARCH}"; \\\n'
            + '    echo "${cosign_sha}  cosign" | sha256sum -c -; \\\n'
            + "    chmod 0755 cosign\n"
        )
        self.assert_passes(text)
        for name in ("${1}", "$9", "$@", "${@}", "$*"):
            with self.subTest(name=name):
                self.assert_passes(f'{BUILD_STAGE}RUN fetch() {{ wget -qO "{name}" "$2"; }}; fetch /tmp/t url\n')
        # A name that only holds a parameter, and a parameter after `$9`, are names of a file.
        self.assert_one_fault(f'{BUILD_STAGE}RUN fetch() {{ curl -o "/tmp/$1" "$2"; }}\n', 2, "writes `/tmp/$1`")
        self.assert_one_fault(f'{BUILD_STAGE}RUN curl -o "$TOOL" https://example.com/t\n', 2, "writes `$TOOL`")

    def test_the_binary_mark_of_a_checksum_line_is_not_a_part_of_the_name(self):
        download = "curl -fsSLo go.tgz https://example.com/go.tgz"
        self.assert_passes(f'{BUILD_STAGE}RUN {download} && echo "${{SHA}} *go.tgz" | sha256sum -c -\n')
        self.assert_one_fault(f'{BUILD_STAGE}RUN {download} && echo "${{SHA}} **go.tgz" | sha256sum -c -\n', 2, "go.tgz")

    def test_a_relative_and_an_absolute_name_of_one_file_agree(self):
        check_line = 'echo "${SHA}  /tmp/x.tgz" | sha256sum -c -'
        self.assert_passes(f"{BUILD_STAGE}RUN cd /tmp && curl -fsSLo x.tgz https://example.com/x && {check_line}\n")
        self.assert_passes(f"{BUILD_STAGE}RUN curl -fsSLo /tmp/x.tgz https://example.com/x && cd /tmp && {check_line}\n")
        self.assert_one_fault(f"{BUILD_STAGE}RUN curl -fsSLo /tmp/y.tgz https://example.com/y && {check_line}\n", 2, "y.tgz")
        # A name that ends with `/` has no base name, so it agrees with no word.
        self.assert_one_fault(f"{BUILD_STAGE}RUN curl -o /tmp/ https://example.com/x && ls /opt/ | sha256sum -c\n", 2)

    def test_the_check_option_in_a_group_of_short_options_counts(self):
        for option in ("-cs", "-sc", "-c", "--check"):
            with self.subTest(option=option):
                self.assert_passes(f'{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && echo "x  {KUBECTL}" | sha256sum {option} -\n')
        for option in ("-b", "--tag", "--status"):
            with self.subTest(option=option):
                text = f'{BUILD_STAGE}RUN {KUBECTL_DOWNLOAD} && echo "x  {KUBECTL}" | sha256sum {option} -\n'
                self.assert_one_fault(text, 2, f"`{KUBECTL}`")

    def test_an_output_to_the_null_device_is_not_a_file(self):
        self.assert_passes(f"{BUILD_STAGE}RUN curl -fsS -o /dev/null https://example.com/healthz\n")
        self.assert_passes(f"{BUILD_STAGE}RUN wget -q --output-document=/dev/null https://example.com/healthz\n")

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
            # A quoted value after the `=`: the file is the next word.
            'wget --output-document="/tmp/t" https://example.com/t',
            "curl --output='/tmp/t' https://example.com/t",
        ):
            with self.subTest(download=download):
                self.assert_one_fault(f"{BUILD_STAGE}RUN {download}\n", 2, "writes `/tmp/t`")
                self.assert_passes(f"{BUILD_STAGE}RUN {download} && {check_line}\n")

    def test_an_o_in_the_attached_argument_of_another_option_names_no_file(self):
        # `-uuser:token` is the option `-u` with its argument, not a group that ends with `-o`.
        for download in (
            "curl -fsSL -uuser:token https://example.com/t | tar -xz",
            "curl -fsSL -ufoo:bar https://example.com/t | tar -xz",
            "curl -fsSL -dfoo=bar https://example.com/t | tar -xz",
            "curl -fsSL -HHost:example.com https://example.com/t | tar -xz",
            "curl -fsSL -Afoo https://example.com/t | tar -xz",
            "wget -q -UMozilla https://example.com/t",
            "wget -q -PDOWNLOADS https://example.com/t",
            "wget -q -POUT https://example.com/t",
        ):
            with self.subTest(download=download):
                self.assert_passes(f"{BUILD_STAGE}RUN {download}\n")

    def test_the_output_letter_after_flags_with_no_argument_is_read(self):
        for download in (
            "curl -#fsSLo /tmp/t https://example.com/t",
            "curl -sS4kLo/tmp/t https://example.com/t",
            "curl -Oo /tmp/t https://example.com/t",
            "wget -nvO /tmp/t https://example.com/t",
            "wget -cqO/tmp/t https://example.com/t",
            # `9` is no option of the two tools: a letter that the lists do not name counts as a flag.
            "curl -fsS9o /tmp/t https://example.com/t",
            "wget -q9O /tmp/t https://example.com/t",
        ):
            with self.subTest(download=download):
                self.assert_one_fault(f"{BUILD_STAGE}RUN {download}\n", 2, "writes `/tmp/t`")

    def test_an_output_option_after_an_option_with_an_attached_argument_is_read(self):
        for download in (
            "curl -fsSL -uuser:token -o /tmp/t https://example.com/t",
            "curl -uuser:token -fsSLo /tmp/t https://example.com/t",
            "wget -UMozilla -qO /tmp/t https://example.com/t",
        ):
            with self.subTest(download=download):
                self.assert_one_fault(f"{BUILD_STAGE}RUN {download}\n", 2, "writes `/tmp/t`")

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

    def test_the_first_heredoc_with_no_end_line_is_the_one_that_the_fault_names(self):
        text = BUILD_STAGE + "RUN <<EOF1 <<EOF2\necho one\nEOF2\necho two\n"
        self.assert_one_fault(text, 2, "the heredoc `EOF1` has no end line")
        # With the two end lines, the instruction is whole and the next line is read.
        whole = BUILD_STAGE + "RUN <<EOF1 <<EOF2\necho one\nEOF1\necho two\nEOF2\nFROM alpine:3.24\n"
        self.assert_one_fault(whole, 7, "alpine:3.24")

    def test_a_backslash_in_a_heredoc_word_with_no_quotes_is_not_part_of_the_end_line(self):
        for start in ("<<\\EOF", "<<E\\OF", "<<-\\EOF"):
            with self.subTest(start=start):
                text = f"{BUILD_STAGE}RUN {start}\necho one\nEOF\nFROM alpine:3.24\n"
                # The heredoc ends at `EOF`, so the `FROM` line after it is read.
                self.assert_one_fault(text, 5, "alpine:3.24")
        # In a word with quotes, the backslash stays a character of the word.
        quoted = f'{BUILD_STAGE}RUN <<"E\\OF"\necho one\nEOF\n'
        self.assert_one_fault(quoted, 2, "the heredoc `E\\OF` has no end line")

    def test_a_double_backslash_in_a_heredoc_word_is_one_backslash_of_the_end_line(self):
        # `<<\\EOF` ends at the line `\EOF`, and a line `EOF` does not end it.
        ended = f"{BUILD_STAGE}RUN <<\\\\EOF\necho one\n\\EOF\nFROM alpine:3.24\n"
        self.assert_one_fault(ended, 5, "alpine:3.24")
        not_ended = f"{BUILD_STAGE}RUN <<\\\\EOF\necho one\nEOF\nFROM alpine:3.24\n"
        self.assert_one_fault(not_ended, 2, "the heredoc `\\EOF` has no end line")
        # A backslash inside the word, and one before a backslash: `<<E\\\OF` ends at `E\OF`.
        inside = f"{BUILD_STAGE}RUN <<E\\\\\\OF\necho one\nE\\OF\nFROM alpine:3.24\n"
        self.assert_one_fault(inside, 5, "alpine:3.24")


class TreeCase(RootCase):
    """A test with files in the temporary root, and no exception and no file out of the read but its own."""

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text, encoding="utf-8")

    def check(self, dockerfiles, exceptions=(), not_read=()):
        return check.check(self.root, dockerfiles, exceptions=exceptions, not_read=not_read)


class ListDockerfilesTest(TreeCase):
    def list_with(self, names):
        calls = []

        def run(command, **options):
            calls.append((command, options))
            return types.SimpleNamespace(stdout="".join(f"{name}\0" for name in names))

        return check.list_dockerfiles(self.root, run), calls

    def test_the_dockerfiles_of_the_git_list_are_kept(self):
        dockerfiles = (
            "Containerfile",
            "Dockerfile",
            "a2a/Dockerfile.gateway",
            "a2a/Dockerfile.persona-tse",
            "build/tools.Dockerfile",
            "deploy/docker/Dockerfile",
        )
        others = (
            "a2a/Dockerfile.persona-tse.dockerignore",
            "build/tools.Dockerfile.dockerignore",
            "deploy/docker/Dockerfile-old",
            "deploy/docker/Containerfile.old",
            "docs/my-Dockerfile",
            "scripts/check_dockerfile_sources.py",
        )
        for name in dockerfiles + others:
            self.write(name, "FROM scratch\n")
        listed, calls = self.list_with(reversed(dockerfiles + others))
        self.assertEqual(listed, list(dockerfiles))
        # The tracked files and the new files that git does not ignore. `check` makes a git
        # fault raise, so a list that git could not give is never an empty list.
        command = ["git", "-C", str(self.root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        self.assertEqual(calls, [(command, {"capture_output": True, "text": True, "check": True})])

    def test_a_name_with_no_file_is_dropped_and_a_name_is_listed_one_time(self):
        self.write("a/Dockerfile", "FROM scratch\n")
        listed, _ = self.list_with(["a/Dockerfile", "a/Dockerfile", "deleted/Dockerfile"])
        self.assertEqual(listed, ["a/Dockerfile"])

    def test_a_new_dockerfile_is_listed_before_git_add(self):
        # No GIT_* variable: a GIT_DIR of the host (a hook) would send git to the host's repository.
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        init = ["git", "-C", str(self.root), "init", "-q", "-b", "main"]
        subprocess.run(init, check=True, capture_output=True, env=environment)
        self.write(".gitignore", "ignored/\n")
        self.write("new/Dockerfile", "FROM scratch\n")
        self.write("ignored/Dockerfile", "FROM scratch\n")
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertEqual(check.list_dockerfiles(self.root), ["new/Dockerfile"])


class ExceptionTest(TreeCase):
    def test_an_exception_excuses_the_line_that_holds_its_text(self):
        self.write("fixture/Dockerfile", "# a fixture\nFROM alpine:3.25\n")
        exception = check.LineException("fixture/Dockerfile", "FROM alpine:", "a fixture")
        self.assertEqual(self.check(["fixture/Dockerfile"], exceptions=(exception,)), [])
        faults = self.check(["fixture/Dockerfile"])
        self.assertEqual(len(faults), 1)
        self.assertTrue(faults[0].startswith("fixture/Dockerfile:2: the image `alpine:3.25` is not approved"), faults)

    def test_an_exception_does_not_excuse_another_file_or_another_line(self):
        self.write("fixture/Dockerfile", "FROM alpine:3.25\nFROM busybox:1.36\n")
        self.write("other/Dockerfile", "FROM alpine:3.25\n")
        exception = check.LineException("fixture/Dockerfile", "FROM alpine:", "a fixture")
        faults = self.check(["fixture/Dockerfile", "other/Dockerfile"], exceptions=(exception,))
        self.assertEqual([fault.split(" ")[0] for fault in faults], ["fixture/Dockerfile:2:", "other/Dockerfile:1:"])

    def test_a_dead_exception_fails(self):
        self.write("fixture/Dockerfile", "FROM golang:1.27-alpine\n")
        exception = check.LineException("fixture/Dockerfile", "FROM golang:", "no fault is here")
        faults = self.check(["fixture/Dockerfile"], exceptions=(exception,))
        self.assertEqual(len(faults), 1)
        self.assertIn("fixture/Dockerfile: the exception for a line with `FROM golang:` excuses no line", faults[0])


class NotReadTest(TreeCase):
    def test_a_file_of_the_list_is_not_read(self):
        self.write("sample/Dockerfile", "FROM alpine:3.25\nADD https://example.com/x /x\n")
        self.write("built/Dockerfile", "FROM alpine:3.25\n")
        not_read = (check.NotReadFile("sample/Dockerfile", "a sample"),)
        self.assertEqual(len(self.check(["sample/Dockerfile"])), 2)
        self.assertEqual(self.check(["sample/Dockerfile"], not_read=not_read), [])
        faults = self.check(["built/Dockerfile", "sample/Dockerfile"], not_read=not_read)
        self.assertEqual([fault.split(" ")[0] for fault in faults], ["built/Dockerfile:1:"])

    def test_a_path_of_the_list_that_is_not_a_dockerfile_of_the_tree_fails(self):
        self.write("built/Dockerfile", "FROM golang:1.27-alpine\n")
        not_read = (check.NotReadFile("gone/Dockerfile", "a sample"),)
        faults = self.check(["built/Dockerfile"], not_read=not_read)
        self.assertEqual(len(faults), 1)
        self.assertIn("gone/Dockerfile: NOT_READ names this file, and it is not a Dockerfile of the tree", faults[0])

    def test_an_exception_for_a_line_of_a_file_that_is_not_read_is_dead(self):
        self.write("sample/Dockerfile", "FROM alpine:3.25\n")
        not_read = (check.NotReadFile("sample/Dockerfile", "a sample"),)
        exception = check.LineException("sample/Dockerfile", "FROM alpine:", "a sample")
        faults = self.check(["sample/Dockerfile"], exceptions=(exception,), not_read=not_read)
        self.assertEqual(len(faults), 1)
        self.assertIn("excuses no line", faults[0])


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
        # The two faults of the file. The exceptions and the files out of the read of the real
        # tree are not in this root, so each one is a fault too.
        self.assertEqual(len(lines), 2 + len(check.EXCEPTIONS) + len(check.NOT_READ))
        self.assertTrue(lines[0].startswith("Dockerfile:1: the image `alpine:3.24` is not approved"), lines)
        self.assertTrue(lines[1].startswith("Dockerfile:2: ADD takes a file from a URL"), lines)


class RealTreeTest(unittest.TestCase):
    """The check on the Dockerfiles of this repository."""

    def setUp(self):
        self.dockerfiles = check.list_dockerfiles(REPO_ROOT)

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

    def test_each_file_that_is_not_read_is_a_dockerfile_of_the_tree_with_a_reason(self):
        for entry in check.NOT_READ:
            with self.subTest(path=entry.path):
                self.assertIn(entry.path, self.dockerfiles)
                self.assertTrue(entry.reason)
        # No line exception is in a file that the check does not read.
        self.assertFalse({entry.path for entry in check.NOT_READ} & {entry.path for entry in check.EXCEPTIONS})

    def test_the_main_run_passes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(check.main([]), 0)
        counts = f"{len(self.dockerfiles)} Dockerfiles, {len(check.NOT_READ)} not read, {len(check.EXCEPTIONS)} lines"
        self.assertIn(counts, out.getvalue())


if __name__ == "__main__":
    unittest.main()
