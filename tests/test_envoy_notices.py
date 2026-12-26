"""Unit tests for hack/licenses/envoy_notices.py and committed hack/licenses/envoy/."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LICENSES_DIR = REPO_ROOT / "hack" / "licenses"
ENVOY_DIR = LICENSES_DIR / "envoy"
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
sys.path.insert(0, str(LICENSES_DIR))

import envoy_notices


def dockerfile_envoy_version() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"(?m)^ARG ENVOY_VERSION=(\S+)$", text)
    if match is None:
        raise AssertionError("ARG ENVOY_VERSION=<value> not found in deploy/docker/Dockerfile")
    return match.group(1)


class EnvoyNoticesTest(unittest.TestCase):
    def test_committed_envoy_notices_match_dockerfile_pin(self):
        envoy_version = dockerfile_envoy_version()
        self.assertEqual(envoy_notices.check_notices(envoy_version, ENVOY_DIR), 0)
        # Dual-licensed zstd and liburing elect permissive LICENSE and exclude copyleft files.
        self.assertTrue((ENVOY_DIR / "third_party" / "zstd" / "LICENSE").is_file())
        self.assertFalse((ENVOY_DIR / "third_party" / "zstd" / "COPYING").exists())
        self.assertTrue((ENVOY_DIR / "third_party" / "liburing" / "LICENSE").is_file())
        self.assertFalse((ENVOY_DIR / "third_party" / "liburing" / "COPYING").exists())
        self.assertFalse((ENVOY_DIR / "third_party" / "liburing" / "COPYING.GPL").exists())
        self.assertTrue((ENVOY_DIR / "third_party" / "tclap" / "COPYING").is_file())
        self.assertTrue((ENVOY_DIR / "third_party" / "rust_stdlib" / "COPYRIGHT").is_file())
        # API runtime proto dependencies from api/bazel/deps.yaml are included.
        manifest = json.loads((ENVOY_DIR / envoy_notices.MANIFEST_NAME).read_text(encoding="utf-8"))
        for api_dep in (
            "com_envoyproxy_protoc_gen_validate",
            "com_google_googleapis",
            "opentelemetry_proto",
            "prometheus_metrics_model",
            "xds",
            "zipkin_api",
            "liburing",
            "tclap",
            "rust_stdlib",
        ):
            self.assertIn(api_dep, manifest["dependencies"])
        # Release-tag fallbacks are recorded in MANIFEST.json.
        self.assertTrue(manifest["dependencies"]["perfetto"].get("fallback_urls"))

    def test_binary_check_and_marker_coverage(self):
        # Every non-Bazel-ruleset excluded dep must have a binary marker regex (and vice versa).
        self.assertEqual(
            set(envoy_notices.EXCLUDED_DEP_BINARY_MARKERS) | set(envoy_notices.BAZEL_RULESET_EXCLUDED_DEPS),
            set(envoy_notices.EXCLUDED_NON_COMPILED_DEPS),
        )
        self.assertEqual(
            set(envoy_notices.EXCLUDED_DEP_BINARY_MARKERS) & set(envoy_notices.BAZEL_RULESET_EXCLUDED_DEPS),
            set(),
        )

        envoy_version = dockerfile_envoy_version()
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            rust_dir = tmp / "rust"
            (rust_dir / "third_party" / "tokio-1.50.0").mkdir(parents=True)
            bin_path = tmp / "envoy"

            # Clean binary passes (including external repo with dash normalized to underscore).
            bin_path.write_bytes(
                b"\x00external/abseil-cpp/absl/base.cc\x00"
                b"external/envoy_rust_crate_index__tokio-1.50.0/src/lib.rs\x00"
                b"/rust/deps/addr2line-0.24.2/src/lib.rs\x00"
            )
            self.assertEqual(
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path, rust_notices_dir=rust_dir),
                0,
            )

            # Omitting --rust-notices-dir when binary links a Rust crate fails closed.
            with self.assertRaisesRegex(envoy_notices.NoticesError, "--rust-notices-dir"):
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path)

            # Missing Rust crate notice directory fails closed.
            bin_path.write_bytes(b"external/envoy_rust_crate_index__missing-0.1.0/src/lib.rs\x00")
            with self.assertRaisesRegex(envoy_notices.NoticesError, "missing-0.1.0"):
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path, rust_notices_dir=rust_dir)

            # Excluded dependency marker triggers failure even when split across a chunk boundary.
            bin_path.write_bytes(b"LZ4_compress_default")
            with (
                mock.patch.object(envoy_notices, "BINARY_SCAN_CHUNK_BYTES", 8),
                mock.patch.object(envoy_notices, "BINARY_SCAN_OVERLAP_BYTES", 64),
                self.assertRaisesRegex(envoy_notices.NoticesError, "lz4"),
            ):
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path, rust_notices_dir=rust_dir)

            # Unknown external C++ repo fails closed.
            bin_path.write_bytes(b"external/unlisted_cpp_lib/foo.cc\x00")
            with self.assertRaisesRegex(envoy_notices.NoticesError, "unlisted_cpp_lib"):
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path, rust_notices_dir=rust_dir)

            # Missing Rust stdlib crate fails closed.
            bin_path.write_bytes(b"/rust/deps/unlisted_std-0.1.0/src/lib.rs\x00")
            with self.assertRaisesRegex(envoy_notices.NoticesError, "unlisted_std-0.1.0"):
                envoy_notices.check_notices(envoy_version, ENVOY_DIR, binary_path=bin_path, rust_notices_dir=rust_dir)

    def test_check_fails_on_drift_tampering_symlinks_copyleft_or_stray_files(self):
        envoy_version = dockerfile_envoy_version()
        with tempfile.TemporaryDirectory() as td:
            copy_dir = pathlib.Path(td) / "envoy"
            shutil.copytree(ENVOY_DIR, copy_dir)
            self.assertEqual(envoy_notices.check_notices(envoy_version, copy_dir), 0)

            # Wrong Envoy version tag fails.
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices("v9.99.0@sha256:" + "0" * 64, copy_dir)

            # Tampered notice file fails SHA-256 check.
            boringssl_lic = copy_dir / "third_party" / "boringssl" / "LICENSE"
            orig = boringssl_lic.read_bytes()
            boringssl_lic.write_bytes(orig + b"\ntampered\n")
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices(envoy_version, copy_dir)
            boringssl_lic.write_bytes(orig)

            # Symlink pointing to an existing notice file fails.
            stray_link = copy_dir / "third_party" / "boringssl" / "STRAY_LINK"
            os.symlink(boringssl_lic, stray_link)
            with self.assertRaisesRegex(envoy_notices.NoticesError, "symlink"):
                envoy_notices.check_notices(envoy_version, copy_dir)
            stray_link.unlink()

            # Symlink pointing outside notices_dir fails with NoticesError (never ValueError).
            outside = pathlib.Path(td) / "outside.txt"
            outside.write_text("outside\n", encoding="utf-8")
            escape_link = copy_dir / "third_party" / "boringssl" / "ESCAPE_LINK"
            os.symlink(outside, escape_link)
            with self.assertRaisesRegex(envoy_notices.NoticesError, "symlink"):
                envoy_notices.check_notices(envoy_version, copy_dir)
            escape_link.unlink()

            # Stray untracked regular file under third_party/ fails.
            stray = copy_dir / "third_party" / "boringssl" / "EXTRA"
            stray.write_text("stray\n", encoding="utf-8")
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices(envoy_version, copy_dir)
            stray.unlink()

            # Disallowed copyleft license text even with matching manifest hash fails.
            manifest_path = copy_dir / envoy_notices.MANIFEST_NAME
            orig_manifest = manifest_path.read_text(encoding="utf-8")
            gpl_bytes = b"GNU GENERAL PUBLIC LICENSE Version 3\n"
            boringssl_lic.write_bytes(gpl_bytes)
            mdata = json.loads(orig_manifest)
            mdata["dependencies"]["boringssl"]["files"]["third_party/boringssl/LICENSE"] = hashlib.sha256(
                gpl_bytes
            ).hexdigest()
            manifest_path.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaisesRegex(envoy_notices.NoticesError, "copyleft"):
                envoy_notices.check_notices(envoy_version, copy_dir)
            boringssl_lic.write_bytes(orig)
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # Missing notice file fails.
            boringssl_lic.unlink()
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices(envoy_version, copy_dir)
            boringssl_lic.write_bytes(orig)

            # Missing manifest fails.
            manifest_path.unlink()
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices(envoy_version, copy_dir)
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # Fail-closed allowlist rejects empty, copyleft, and unapproved non-SPDX/proprietary licenses.
            for dep_key, bad_lic in (
                ("zstd", ""),
                ("v8", "GPL-3.0-only"),
                ("abseil_cpp", "Proprietary"),
                ("abseil_cpp", "CC-BY-NC-4.0"),
                ("abseil_cpp", "Elastic-2.0"),
                ("abseil_cpp", "Commons-Clause"),
                ("abseil_cpp", "Unknown"),
                ("abseil_cpp", "Mixed"),
            ):
                tampered = json.loads(orig_manifest)
                tampered["dependencies"][dep_key]["license"] = bad_lic
                manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
                with self.subTest(dep=dep_key, lic=bad_lic), self.assertRaises(envoy_notices.NoticesError):
                    envoy_notices.check_notices(envoy_version, copy_dir)
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # Manifest entry pointing outside third_party/<dep>/ (e.g. README) fails.
            readme_sha = hashlib.sha256((copy_dir / "README").read_bytes()).hexdigest()
            out_of_tree = json.loads(orig_manifest)
            out_of_tree["dependencies"]["bogus"] = {"license": "MIT", "files": {"README": readme_sha}}
            manifest_path.write_text(json.dumps(out_of_tree), encoding="utf-8")
            with self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.check_notices(envoy_version, copy_dir)
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # Manifest records no excluded LGPL/GPL deps under dependencies.
            manifest = json.loads(orig_manifest)
            for excluded in ("elfutils", "libbpf", "numactl", "aws_lc", "openssl"):
                self.assertNotIn(excluded, manifest["dependencies"])

    def test_archive_extraction_rejects_parent_traversal_and_preserves_dotfiles(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, content in (
                ("../LICENSE", b"traversal should be ignored\n"),
                (".github/LICENSE", b"dotdir should not look like root\n"),
                ("./real/LICENSE", b"Apache License 2.0\n"),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        found = envoy_notices.extract_licenses_from_archive("demo", "demo.tar.gz", buf.getvalue(), "real")
        self.assertEqual(found, {"LICENSE": b"Apache License 2.0\n"})

        # Without a legitimate LICENSE, ../LICENSE alone yields empty dict.
        buf2 = io.BytesIO()
        with tarfile.open(fileobj=buf2, mode="w:gz") as tf:
            info = tarfile.TarInfo(name="../LICENSE")
            info.size = 5
            tf.addfile(info, io.BytesIO(b"evil\n"))
        self.assertEqual(envoy_notices.extract_licenses_from_archive("demo", "demo.tar.gz", buf2.getvalue(), ""), {})

        # Root dotfile with empty strip_prefix must keep its leading dot and NOT match LICENSE.
        buf_dot = io.BytesIO()
        with tarfile.open(fileobj=buf_dot, mode="w:gz") as tf:
            for name, content in (
                (".LICENSE", b"hidden dotfile should not match\n"),
                ("src/lib.cc", b"int main() { return 0; }\n"),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        self.assertEqual(envoy_notices.extract_licenses_from_archive("demo", "demo.tar.gz", buf_dot.getvalue(), ""), {})

        # Flat archive with root LICENSE + single subdirectory must NOT infer that subdirectory as wrapper prefix.
        buf3 = io.BytesIO()
        with tarfile.open(fileobj=buf3, mode="w:gz") as tf:
            for name, content in (
                ("LICENSE", b"Root MIT License\n"),
                ("src/lib.cc", b"int main() { return 0; }\n"),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
        self.assertEqual(
            envoy_notices.extract_licenses_from_archive("demo", "demo.tar.gz", buf3.getvalue(), ""),
            {"LICENSE": b"Root MIT License\n"},
        )

    def test_zip_archive_extraction_prefix_dotfile_and_traversal(self):
        # Wrapper-directory zip extracts root LICENSE and ignores traversal/dotfiles.
        wrapped = io.BytesIO()
        with zipfile.ZipFile(wrapped, "w") as zf:
            zf.writestr("demo-1.0/LICENSE", b"MIT License\n")
            zf.writestr("demo-1.0/.LICENSE", b"dotfile\n")
            zf.writestr("demo-1.0/src/a.cc", b"int f() { return 0; }\n")
        self.assertEqual(
            envoy_notices.extract_licenses_from_archive("demo", "demo.zip", wrapped.getvalue(), ""),
            {"LICENSE": b"MIT License\n"},
        )

        # Flat zip with root LICENSE + single subdir keeps root LICENSE and rejects traversal/dotfiles.
        flat = io.BytesIO()
        with zipfile.ZipFile(flat, "w") as zf:
            zf.writestr("LICENSE", b"Flat Zip Apache 2.0\n")
            zf.writestr(".LICENSE", b"dotfile\n")
            zf.writestr("../COPYING", b"traversal\n")
            zf.writestr("src/lib.cc", b"int main() { return 0; }\n")
        self.assertEqual(
            envoy_notices.extract_licenses_from_archive("demo", "demo.zip", flat.getvalue(), ""),
            {"LICENSE": b"Flat Zip Apache 2.0\n"},
        )

    def test_fetch_bytes_retries_on_http_exception(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"ok-bytes"

        attempts = {"count": 0}

        def flaky_urlopen(_req, timeout=None):
            del timeout
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise http.client.IncompleteRead(b"partial")
            return FakeResponse()

        with (
            mock.patch.object(envoy_notices.urllib.request, "urlopen", side_effect=flaky_urlopen),
            mock.patch.object(envoy_notices.time, "sleep"),
        ):
            self.assertEqual(envoy_notices.fetch_bytes("https://example.com/archive.tar.gz"), b"ok-bytes")
        self.assertEqual(attempts["count"], 2)

    def test_generate_notices_rejects_unapproved_license_and_copyleft_text(self):
        archive_buf = io.BytesIO()
        with tarfile.open(fileobj=archive_buf, mode="w:gz") as tf:
            text = b"GNU GENERAL PUBLIC LICENSE Version 3\n"
            info = tarfile.TarInfo(name="baddep-1.0/LICENSE")
            info.size = len(text)
            tf.addfile(info, io.BytesIO(text))
        archive_bytes = archive_buf.getvalue()
        archive_sha = hashlib.sha256(archive_bytes).hexdigest()

        locs_bzl = (
            'REPOSITORY_LOCATIONS_SPEC = dict(\n'
            '    baddep = dict(\n'
            '        version = "1.0",\n'
            f'        sha256 = "{archive_sha}",\n'
            '        strip_prefix = "baddep-1.0",\n'
            '        urls = ["https://example.com/baddep-1.0.tar.gz"],\n'
            '    ),\n'
            ')\n'
        )
        empty_bzl = "REPOSITORY_LOCATIONS_SPEC = dict()\n"

        for case_name, deps_license, expected_err in (
            ("unapproved license label", "Proprietary", "unapproved license"),
            ("copyleft text inside archive", "Apache-2.0", "disallowed copyleft license text"),
        ):
            deps_yaml = (
                "baddep:\n"
                '  project_name: "BadDep"\n'
                "  use_category:\n"
                "  - dataplane_core\n"
                f'  license: "{deps_license}"\n'
            )

            def fake_fetch(url: str, _deps: str = deps_yaml) -> bytes:
                if url.endswith("/bazel/deps.yaml"):
                    return _deps.encode("utf-8")
                if url.endswith("/api/bazel/deps.yaml"):
                    return b""
                if url.endswith("/bazel/repository_locations.bzl"):
                    return locs_bzl.encode("utf-8")
                if url.endswith("/api/bazel/repository_locations.bzl"):
                    return empty_bzl.encode("utf-8")
                if url == "https://example.com/baddep-1.0.tar.gz":
                    return archive_bytes
                raise AssertionError(f"unexpected URL: {url}")

            with (
                self.subTest(case=case_name),
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(envoy_notices, "fetch_bytes", side_effect=fake_fetch),
                self.assertRaisesRegex(envoy_notices.NoticesError, expected_err),
            ):
                envoy_notices.generate_notices("v9.9.9", pathlib.Path(td) / "out")

    def test_parsers(self):
        parsed = envoy_notices.parse_simple_deps_yaml(
            """
abseil_cpp: # trailing comment on top-level key
  project_name: "Abseil # keep hash inside quotes"
  project_desc: |
    Line one # keep literal hash
    Line two
  use_category: # trailing comment on list header
   - dataplane_core # 3-space indented list item with comment
    - controlplane
  license: "Apache-2.0" # trailing comment on scalar
"""
        )
        self.assertEqual(parsed["abseil_cpp"]["project_name"], "Abseil # keep hash inside quotes")
        self.assertEqual(parsed["abseil_cpp"]["project_desc"], "Line one # keep literal hash\nLine two")
        self.assertEqual(parsed["abseil_cpp"]["license"], "Apache-2.0")
        self.assertEqual(parsed["abseil_cpp"]["use_category"], ["dataplane_core", "controlplane"])

        for bad_name, bad_yaml in (
            ("flow list", "demo:\n  use_category: [test_only]\n"),
            ("flow map", "demo:\n  meta: {a: b}\n"),
            ("unrecognized line", "demo:\n  not a valid key or list item\n"),
            ("stray list item", "demo:\n  license: MIT\n  - stray\n"),
        ):
            with self.subTest(case=bad_name), self.assertRaises(envoy_notices.NoticesError):
                envoy_notices.parse_simple_deps_yaml(bad_yaml)

        locs = envoy_notices.parse_repository_locations(
            """
VER = "1.2.3"
REPOSITORY_LOCATIONS_SPEC = dict(
    demo = dict(
        version = VER,
        sha256 = "abc",
        urls = ["https://example.com/{version}/{underscore_version}.tar.gz"],
    ),
)
"""
        )
        self.assertEqual(
            envoy_notices.expand_url_templates(locs["demo"]),
            ["https://example.com/1.2.3/1_2_3.tar.gz"],
        )


if __name__ == "__main__":
    unittest.main()
