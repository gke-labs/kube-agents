"""Unit tests for hack/licenses/envoy_notices.py and committed hack/licenses/envoy/."""

from __future__ import annotations

import hashlib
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
        # Dual-licensed zstd elects BSD-3-Clause (LICENSE) and excludes GPL-2.0 COPYING.
        self.assertTrue((ENVOY_DIR / "third_party" / "zstd" / "LICENSE").is_file())
        self.assertFalse((ENVOY_DIR / "third_party" / "zstd" / "COPYING").exists())
        # API runtime proto dependencies from api/bazel/deps.yaml are included.
        manifest = json.loads((ENVOY_DIR / envoy_notices.MANIFEST_NAME).read_text(encoding="utf-8"))
        for api_dep in (
            "com_envoyproxy_protoc_gen_validate",
            "com_google_googleapis",
            "opentelemetry_proto",
            "prometheus_metrics_model",
            "xds",
            "zipkin_api",
        ):
            self.assertIn(api_dep, manifest["dependencies"])
        # Release-tag fallbacks are recorded in MANIFEST.json.
        self.assertTrue(manifest["dependencies"]["perfetto"].get("fallback_urls"))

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

            # VERIFIED_MISSING_LICENSE_MAP does not exempt empty or tampered GPL licenses.
            for dep_key, bad_lic in (("zstd", ""), ("v8", "GPL-3.0-only")):
                tampered = json.loads(orig_manifest)
                tampered["dependencies"][dep_key]["license"] = bad_lic
                manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
                with self.assertRaises(envoy_notices.NoticesError):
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

    def test_parsers(self):
        parsed = envoy_notices.parse_simple_deps_yaml(
            """
abseil_cpp:
  project_name: "Abseil"
  use_category:
  - dataplane_core
  - controlplane
  license: "Apache-2.0"
"""
        )
        self.assertEqual(parsed["abseil_cpp"]["license"], "Apache-2.0")
        self.assertEqual(parsed["abseil_cpp"]["use_category"], ["dataplane_core", "controlplane"])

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
