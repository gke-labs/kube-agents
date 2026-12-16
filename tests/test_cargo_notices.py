"""Unit tests for hack/licenses/cargo_notices.py and cargo-notice-exceptions.txt."""

from __future__ import annotations

import hashlib
import io
import pathlib
import re
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LICENSES_DIR = REPO_ROOT / "hack" / "licenses"
sys.path.insert(0, str(LICENSES_DIR))

import cargo_notices


def make_crate(
    root: pathlib.Path,
    name: str,
    version: str,
    files: dict[str, bytes],
    *,
    raw_members: dict[str, bytes] | None = None,
) -> tuple[pathlib.Path, str]:
    """Create a `.crate` gzipped tarball under `root/{name}/{name}-{version}.crate` and return (path, sha256)."""
    crate_dir = root / name
    crate_dir.mkdir(parents=True, exist_ok=True)
    crate_path = crate_dir / f"{name}-{version}.crate"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, content in files.items():
            info = tarfile.TarInfo(name=f"{name}-{version}/{rel}")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        for raw_name, content in (raw_members or {}).items():
            info = tarfile.TarInfo(name=raw_name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    raw = buf.getvalue()
    crate_path.write_bytes(raw)
    return crate_path, hashlib.sha256(raw).hexdigest()


class CargoNoticesSpdxTest(unittest.TestCase):
    def test_license_classification(self):
        self.assertEqual(cargo_notices.classify_license("MIT OR Apache-2.0"), "permissive")
        self.assertEqual(cargo_notices.classify_license("MIT/Apache-2.0"), "permissive")
        self.assertEqual(cargo_notices.classify_license("MIT OR Apache-2.0 OR LGPL-2.1-or-later"), "permissive")
        self.assertEqual(cargo_notices.classify_license("(MIT OR Apache-2.0) AND Unicode-3.0"), "permissive")
        self.assertEqual(cargo_notices.classify_license("Apache-2.0 WITH LLVM-exception"), "permissive")
        self.assertEqual(cargo_notices.classify_license("MPL-2.0"), "reciprocal")
        self.assertEqual(cargo_notices.classify_license("LGPL-3.0-or-later OR MPL-2.0"), "reciprocal")
        self.assertEqual(cargo_notices.classify_license("MIT AND MPL-2.0"), "reciprocal")
        self.assertEqual(cargo_notices.classify_license("GPL-3.0-only"), "disallowed")
        self.assertEqual(cargo_notices.classify_license("MIT AND LGPL-3.0-only"), "disallowed")
        self.assertEqual(cargo_notices.classify_license(""), "disallowed")

    def test_malformed_spdx_raises(self):
        with self.assertRaises(cargo_notices.NoticesError):
            cargo_notices.classify_license("(MIT OR Apache-2.0")
        with self.assertRaises(cargo_notices.NoticesError):
            cargo_notices.classify_license("MIT OR")


class CargoNoticesEndToEndTest(unittest.TestCase):
    def test_save_collects_notices_exceptions_and_reciprocal_sources(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            mirror = base / "crates"
            url_template = f"file://{mirror}/{{name}}/{{name}}-{{version}}.crate"

            _, perm_sha = make_crate(
                mirror,
                "alpha",
                "1.0.0",
                {
                    "Cargo.toml": b'[package]\nname = "alpha"\nversion = "1.0.0"\nlicense = "MIT OR Apache-2.0"\nlicense-file = "docs/CUSTOM-LIC"\n',
                    "docs/CUSTOM-LIC": b"Custom MIT text\n",
                    "NOTICE": b"Alpha notice\n",
                },
            )
            _, recip_sha = make_crate(
                mirror,
                "beta",
                "2.1.0",
                {
                    "Cargo.toml": b'[package]\nname = "beta"\nversion = "2.1.0"\nlicense = "LGPL-3.0-or-later OR MPL-2.0"\n',
                    "AUTHORS": b"Beta Authors\n",
                },
            )
            _, bench_sha = make_crate(
                mirror,
                "bench-only",
                "0.1.0",
                {
                    "Cargo.toml": b'[package]\nname = "bench-only"\nversion = "0.1.0"\nlicense = "GPL-3.0-only"\n',
                    "LICENSE": b"GPL\n",
                },
            )

            lock = base / "Cargo.lock"
            lock.write_text(
                f"""
[[package]]
name = "uv"
version = "0.13.13"
dependencies = ["alpha 1.0.0", "beta 2.1.0"]

[[package]]
name = "uv-bench"
version = "0.13.13"
dependencies = ["bench-only 0.1.0"]

[[package]]
name = "alpha"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{perm_sha}"

[[package]]
name = "beta"
version = "2.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{recip_sha}"

[[package]]
name = "bench-only"
version = "0.1.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{bench_sha}"
""",
                encoding="utf-8",
            )

            exc_text = base / "MPL-2.0.txt"
            exc_text.write_text("Mozilla Public License 2.0\n", encoding="utf-8")
            exc_file = base / "exceptions.txt"
            exc_file.write_text(f"beta==2.1.0 {exc_text}\n", encoding="utf-8")

            out_dir = base / "out_lic"
            src_dir = base / "out_src"
            # Pre-seed a stale file in reciprocal_src_dir to prove clean replacement.
            src_dir.mkdir(parents=True)
            (src_dir / "stale-0.0.1.crate").write_bytes(b"stale")

            rc = cargo_notices.main(
                [
                    "save",
                    str(lock),
                    str(out_dir),
                    "--root-package",
                    "uv",
                    "--exceptions",
                    str(exc_file),
                    "--strict",
                    "--reciprocal-src-dir",
                    str(src_dir),
                    "--crate-url-template",
                    url_template,
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "third_party" / "alpha-1.0.0" / "CUSTOM-LIC").is_file())
            self.assertTrue((out_dir / "third_party" / "alpha-1.0.0" / "NOTICE").is_file())
            self.assertTrue((out_dir / "third_party" / "beta-2.1.0" / "AUTHORS").is_file())
            self.assertTrue((out_dir / "third_party" / "beta-2.1.0" / "MPL-2.0.txt").is_file())
            self.assertFalse((out_dir / "third_party" / "bench-only-0.1.0").exists())
            self.assertFalse((src_dir / "stale-0.0.1.crate").exists())
            self.assertTrue((src_dir / "beta-2.1.0.crate").is_file())
            self.assertEqual(hashlib.sha256((src_dir / "beta-2.1.0.crate").read_bytes()).hexdigest(), recip_sha)
            self.assertIn("beta 2.1.0", (src_dir / "README").read_text(encoding="utf-8"))

            # --strict without --exceptions must fail cleanly via CLI.
            self.assertEqual(
                cargo_notices.main(
                    ["save", str(lock), str(base / "out_strict_err"), "--strict", "--crate-url-template", url_template]
                ),
                1,
            )

            # Omitting --reciprocal-src-dir must fail without writing partial output.
            out_no_src = base / "out_no_src"
            with self.assertRaises(cargo_notices.NoticesError):
                cargo_notices.save_notices(
                    lock,
                    out_no_src,
                    root_package="uv",
                    exceptions_path=exc_file,
                    strict=True,
                    reciprocal_src_dir=None,
                    url_template=url_template,
                )
            self.assertFalse(out_no_src.exists())

            # Including bench-only (no root_package filter) must fail on GPL-3.0-only.
            with self.assertRaises(cargo_notices.NoticesError):
                cargo_notices.save_notices(
                    lock,
                    base / "out_all",
                    root_package=None,
                    exceptions_path=exc_file,
                    strict=False,
                    reciprocal_src_dir=base / "src_all",
                    url_template=url_template,
                )

            # Stale exception version for an installed crate must fail without writing output.
            stale_exc = base / "stale.txt"
            stale_exc.write_text(f"beta==2.1.0 {exc_text}\nalpha==0.9.0 {exc_text}\n", encoding="utf-8")
            out_stale = base / "out_stale"
            with self.assertRaises(cargo_notices.NoticesError):
                cargo_notices.save_notices(
                    lock,
                    out_stale,
                    root_package="uv",
                    exceptions_path=stale_exc,
                    strict=False,
                    reciprocal_src_dir=base / "src_stale",
                    url_template=url_template,
                )
            self.assertFalse(out_stale.exists())

            # Basename collision between crate notice (AUTHORS) and exception file fails.
            authors_exc_file = base / "AUTHORS"
            authors_exc_file.write_text("collision\n", encoding="utf-8")
            coll_exc = base / "collision.txt"
            coll_exc.write_text(f"beta==2.1.0 {authors_exc_file}\n", encoding="utf-8")
            with self.assertRaisesRegex(cargo_notices.NoticesError, "filename collision"):
                cargo_notices.save_notices(
                    lock,
                    base / "out_coll",
                    root_package="uv",
                    exceptions_path=coll_exc,
                    strict=True,
                    reciprocal_src_dir=base / "src_coll",
                    url_template=url_template,
                )

            # Tampering with checksum must fail verification.
            bad_lock = base / "Cargo.bad.lock"
            bad_lock.write_text(lock.read_text(encoding="utf-8").replace(perm_sha, "0" * 64), encoding="utf-8")
            with self.assertRaises(cargo_notices.NoticesError):
                cargo_notices.save_notices(
                    bad_lock,
                    base / "out_bad",
                    root_package="uv",
                    exceptions_path=exc_file,
                    strict=True,
                    reciprocal_src_dir=base / "src_bad",
                    url_template=url_template,
                )

            # Redundant exception for a crate carrying its own license must fail with the exact guard message.
            redundant_exc = base / "redundant.txt"
            redundant_exc.write_text(f"beta==2.1.0 {exc_text}\nalpha==1.0.0 {exc_text}\n", encoding="utf-8")
            with self.assertRaisesRegex(cargo_notices.NoticesError, "already carries license files"):
                cargo_notices.save_notices(
                    lock,
                    base / "out_red",
                    root_package="uv",
                    exceptions_path=redundant_exc,
                    strict=False,
                    reciprocal_src_dir=base / "src_red",
                    url_template=url_template,
                )

            # Unused exception under --strict must fail.
            unused_exc = base / "unused.txt"
            unused_exc.write_text(f"beta==2.1.0 {exc_text}\nghost==9.9.9 {exc_text}\n", encoding="utf-8")
            with self.assertRaises(cargo_notices.NoticesError):
                cargo_notices.save_notices(
                    lock,
                    base / "out_unused",
                    root_package="uv",
                    exceptions_path=unused_exc,
                    strict=True,
                    reciprocal_src_dir=base / "src_unused",
                    url_template=url_template,
                )

    def test_rejects_git_source_missing_checksum_traversal_and_whitespace_license(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            mirror = base / "crates"
            url_template = f"file://{mirror}/{{name}}/{{name}}-{{version}}.crate"

            # Non-registry git source rejected.
            git_lock = base / "git.lock"
            git_lock.write_text(
                '[[package]]\nname = "g"\nversion = "0.1.0"\nsource = "git+https://example.com/g.git"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(cargo_notices.NoticesError, "non-registry"):
                cargo_notices.load_reachable_crates(git_lock, None)

            # Missing checksum rejected.
            nocheck_lock = base / "nocheck.lock"
            nocheck_lock.write_text(
                '[[package]]\nname = "n"\nversion = "0.1.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(cargo_notices.NoticesError, "no checksum"):
                cargo_notices.load_reachable_crates(nocheck_lock, None)

            # Whitespace-only LICENSE and path-traversal member are ignored (so crate fails missing license).
            _, ws_sha = make_crate(
                mirror,
                "blank",
                "0.1.0",
                {
                    "Cargo.toml": b'[package]\nname = "blank"\nversion = "0.1.0"\nlicense = "MIT"\n',
                    "LICENSE": b"   \n\t\n",
                },
                raw_members={"blank-0.1.0/../LICENSE": b"MIT traversal\n"},
            )
            ws_lock = base / "ws.lock"
            ws_lock.write_text(
                f'[[package]]\nname = "blank"\nversion = "0.1.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "{ws_sha}"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(cargo_notices.NoticesError, "no license text file"):
                cargo_notices.save_notices(
                    ws_lock,
                    base / "out_ws",
                    root_package=None,
                    exceptions_path=None,
                    strict=False,
                    reciprocal_src_dir=None,
                    url_template=url_template,
                )

            # A PATENTS-only crate carries no license text and must fail without an exception.
            _, pat_sha = make_crate(
                mirror,
                "patents-only",
                "0.1.0",
                {
                    "Cargo.toml": b'[package]\nname = "patents-only"\nversion = "0.1.0"\nlicense = "MIT"\n',
                    "PATENTS": b"Additional IP Rights Grant (Patents)\n",
                },
            )
            pat_lock = base / "pat.lock"
            pat_lock.write_text(
                f'[[package]]\nname = "patents-only"\nversion = "0.1.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "{pat_sha}"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(cargo_notices.NoticesError, "no license text file"):
                cargo_notices.save_notices(
                    pat_lock,
                    base / "out_pat",
                    root_package=None,
                    exceptions_path=None,
                    strict=False,
                    reciprocal_src_dir=None,
                    url_template=url_template,
                )

    def test_directory_name_fault_and_zero_reciprocal_crates(self):
        for bad, expected in (
            ("", "empty"),
            (".", "empty"),
            ("..", "`..`"),
            ("a..b", "`..`"),
            ("a/b", "path separator"),
            ("a\\b", "path separator"),
        ):
            with self.subTest(bad=bad):
                fault = cargo_notices.directory_name_fault(bad)
                self.assertIsNotNone(fault)
                assert fault is not None
                self.assertIn(expected, fault)
        self.assertIsNone(cargo_notices.directory_name_fault("wasip2-1.0.2+wasi-0.2.9"))

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            mirror = base / "crates"
            url_template = f"file://{mirror}/{{name}}/{{name}}-{{version}}.crate"

            traversal_lock = base / "trav.lock"
            traversal_lock.write_text(
                f'[[package]]\nname = "bad..crate"\nversion = "0.1.0"\n'
                f'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
                f'checksum = "{"a" * 64}"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(cargo_notices.NoticesError, r"`\.\.`"):
                cargo_notices.load_reachable_crates(traversal_lock, None)

            # A lockfile with zero MPL-2.0 crates still creates reciprocal_src_dir and README
            # while clearing any stale .crate archive from a prior run.
            _, perm_sha = make_crate(
                mirror,
                "solo",
                "1.0.0",
                {
                    "Cargo.toml": b'[package]\nname = "solo"\nversion = "1.0.0"\nlicense = "MIT"\n',
                    "LICENSE": b"MIT\n",
                },
            )
            solo_lock = base / "solo.lock"
            solo_lock.write_text(
                f'[[package]]\nname = "solo"\nversion = "1.0.0"\n'
                f'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
                f'checksum = "{perm_sha}"\n',
                encoding="utf-8",
            )
            out_dir = base / "out_solo"
            src_dir = base / "src_solo"
            src_dir.mkdir(parents=True)
            (src_dir / "old-0.1.0.crate").write_bytes(b"stale")
            count, recip = cargo_notices.save_notices(
                solo_lock,
                out_dir,
                root_package=None,
                exceptions_path=None,
                strict=False,
                reciprocal_src_dir=src_dir,
                url_template=url_template,
            )
            self.assertEqual((count, recip), (1, 0))
            self.assertFalse((src_dir / "old-0.1.0.crate").exists())
            self.assertIn("No reciprocal-licensed", (src_dir / "README").read_text(encoding="utf-8"))

    def test_committed_cargo_exceptions_file_loads_cleanly(self):
        exc_path = LICENSES_DIR / "cargo-notice-exceptions.txt"
        loaded = cargo_notices.load_exceptions(exc_path)
        self.assertGreaterEqual(len(loaded), 15)
        self.assertIn(("priority-queue", "2.7.0"), loaded)
        self.assertIn(("tracing-durations-export", "0.3.5"), loaded)
        # Ensure tracing-durations-export points at Cargo.toml (which states its license).
        tde_files = loaded[("tracing-durations-export", "0.3.5")]
        self.assertEqual([p.name for p in tde_files], ["Cargo.toml"])
        self.assertIn("MIT OR Apache-2.0", tde_files[0].read_text(encoding="utf-8"))

        envoy_exc = cargo_notices.load_exceptions(LICENSES_DIR / "envoy-cargo-notice-exceptions.txt")
        self.assertGreaterEqual(len(envoy_exc), 10)
        self.assertIn(("ndk-context", "0.1.1"), envoy_exc)
        self.assertIn(("wasmparser", "0.244.0"), envoy_exc)

    def test_each_vendored_cargo_exception_text_matches_its_sha256_comment(self):
        sha_re = re.compile(r"^#\s*sha256\s+([0-9a-f]{64})\s*$")
        for filename in ("cargo-notice-exceptions.txt", "envoy-cargo-notice-exceptions.txt"):
            exc_path = LICENSES_DIR / filename
            stanzas: list[tuple[list[str], list[str]]] = []
            comments: list[str] = []
            entries: list[str] = []
            for raw in exc_path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line:
                    if entries:
                        stanzas.append((comments, entries))
                        comments, entries = [], []
                    else:
                        comments = []
                    continue
                if line.startswith("#"):
                    comments.append(line)
                else:
                    entries.append(line)
            if entries:
                stanzas.append((comments, entries))

            self.assertTrue(stanzas, filename)
            for stanza_comments, stanza_entries in stanzas:
                unique_rel_paths: list[str] = []
                for entry in stanza_entries:
                    rel = entry.split(None, 1)[1]
                    if rel not in unique_rel_paths:
                        unique_rel_paths.append(rel)
                digests = [m.group(1) for c in stanza_comments if (m := sha_re.match(c))]
                urls = [c for c in stanza_comments if "https://" in c]
                with self.subTest(file=filename, files=unique_rel_paths):
                    self.assertEqual(len(urls), len(unique_rel_paths), "each vendored text needs an upstream source URL")
                    actual_digests = [
                        hashlib.sha256((LICENSES_DIR / rel).read_bytes()).hexdigest() for rel in unique_rel_paths
                    ]
                    self.assertEqual(digests, actual_digests, "vendored text bytes must match pinned # sha256 comments")

    def test_uv_workspace_licenses_manifest_is_valid(self):
        manifest = LICENSES_DIR / "uv-workspace-licenses.txt"
        entries = cargo_notices.load_workspace_licenses(manifest)
        self.assertGreaterEqual(len(entries), 9)
        for _sha, rel, _dest in entries:
            self.assertTrue(rel.startswith("crates/"), rel)

        # End-to-end: fetches/verifies all entries atomically; a digest mismatch on an earlier
        # entry fails the whole save without writing any file to workspace/ or out_dir.
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            mirror = base / "crates"
            url_template = f"file://{mirror}/{{name}}/{{name}}-{{version}}.crate"
            _, perm_sha = make_crate(
                mirror,
                "solo",
                "1.0.0",
                {
                    "Cargo.toml": b'[package]\nname = "solo"\nversion = "1.0.0"\nlicense = "MIT"\n',
                    "LICENSE": b"MIT\n",
                },
            )
            lock = base / "solo.lock"
            lock.write_text(
                f'[[package]]\nname = "solo"\nversion = "1.0.0"\n'
                f'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
                f'checksum = "{perm_sha}"\n',
                encoding="utf-8",
            )
            upstream = base / "upstream"
            (upstream / "crates" / "a").mkdir(parents=True)
            (upstream / "crates" / "b").mkdir(parents=True)
            a_bytes = b"MIT license A\n"
            b_bytes = b"BSD license B\n"
            (upstream / "crates" / "a" / "LICENSE").write_bytes(a_bytes)
            (upstream / "crates" / "b" / "LICENSE").write_bytes(b_bytes)
            a_sha = hashlib.sha256(a_bytes).hexdigest()
            b_sha = hashlib.sha256(b_bytes).hexdigest()

            good_mf = base / "ws.txt"
            good_mf.write_text(f"{a_sha} crates/a/LICENSE a/LICENSE\n{b_sha} crates/b/LICENSE b/LICENSE\n", encoding="utf-8")
            out_ok = base / "out_ok"
            rc = cargo_notices.main(
                [
                    "save",
                    str(lock),
                    str(out_ok),
                    "--crate-url-template",
                    url_template,
                    "--workspace-licenses",
                    str(good_mf),
                    "--workspace-base-url",
                    f"file://{upstream}",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual((out_ok / "workspace" / "a" / "LICENSE").read_bytes(), a_bytes)
            self.assertEqual((out_ok / "workspace" / "b" / "LICENSE").read_bytes(), b_bytes)

            # First entry bad, second valid (and vice versa): must fail without writing out_dir.
            for label, first_sha, second_sha in (
                ("first entry bad", "0" * 64, b_sha),
                ("last entry bad", a_sha, "0" * 64),
            ):
                bad_mf = base / f"ws_{label.replace(' ', '_')}.txt"
                bad_mf.write_text(
                    f"{first_sha} crates/a/LICENSE a/LICENSE\n{second_sha} crates/b/LICENSE b/LICENSE\n",
                    encoding="utf-8",
                )
                out_bad = base / f"out_{label.replace(' ', '_')}"
                with (
                    self.subTest(case=label),
                    self.assertRaisesRegex(cargo_notices.NoticesError, "SHA-256 mismatch"),
                ):
                    cargo_notices.save_notices(
                        lock,
                        out_bad,
                        root_package=None,
                        exceptions_path=None,
                        strict=False,
                        reciprocal_src_dir=None,
                        url_template=url_template,
                        workspace_licenses_path=bad_mf,
                        workspace_base_url=f"file://{upstream}",
                    )
                self.assertFalse(out_bad.exists())

            # Negative cases for every load_workspace_licenses guard, plus empty upstream file
            # and mismatched --workspace-licenses / --workspace-base-url flags.
            empty_bytes = b"   \n\t\n"
            empty_file = upstream / "crates" / "empty" / "LICENSE"
            empty_file.parent.mkdir(parents=True)
            empty_file.write_bytes(empty_bytes)
            empty_sha = hashlib.sha256(empty_bytes).hexdigest()
            for label, content, err_re in (
                ("two-field line", f"{a_sha} crates/a/LICENSE\n", "expected"),
                ("four-field line", f"{a_sha} crates/a/LICENSE a/LICENSE extra\n", "expected"),
                ("short digest", "abc123 crates/a/LICENSE a/LICENSE\n", "invalid sha256"),
                ("repo-path traversal", f"{a_sha} a/../../x a/LICENSE\n", "unsafe repo-path"),
                ("repo-path absolute", f"{a_sha} /abs a/LICENSE\n", "unsafe repo-path"),
                ("dest-path traversal", f"{a_sha} crates/a/LICENSE a/../../x\n", "unsafe dest-path"),
                ("dest-path absolute", f"{a_sha} crates/a/LICENSE /abs\n", "unsafe dest-path"),
                (
                    "duplicate dest-path",
                    f"{a_sha} crates/a/LICENSE dup/LICENSE\n{b_sha} crates/b/LICENSE dup/LICENSE\n",
                    "duplicate dest-path",
                ),
                ("no entries", "# comment only\n\n", "no workspace license entries"),
                ("empty upstream file", f"{empty_sha} crates/empty/LICENSE empty/LICENSE\n", "is empty"),
            ):
                mf = base / f"neg_{label.replace(' ', '_')}.txt"
                mf.write_text(content, encoding="utf-8")
                out_neg = base / f"out_neg_{label.replace(' ', '_')}"
                with self.subTest(case=label), self.assertRaisesRegex(cargo_notices.NoticesError, err_re):
                    cargo_notices.save_notices(
                        lock,
                        out_neg,
                        root_package=None,
                        exceptions_path=None,
                        strict=False,
                        reciprocal_src_dir=None,
                        url_template=url_template,
                        workspace_licenses_path=mf,
                        workspace_base_url=f"file://{upstream}",
                    )
                self.assertFalse(out_neg.exists())

            for label, ws_path, ws_url in (
                ("manifest without base url", good_mf, None),
                ("base url without manifest", None, f"file://{upstream}"),
            ):
                out_pair = base / f"out_pair_{label.replace(' ', '_')}"
                with self.subTest(case=label), self.assertRaisesRegex(cargo_notices.NoticesError, "passed together"):
                    cargo_notices.save_notices(
                        lock,
                        out_pair,
                        root_package=None,
                        exceptions_path=None,
                        strict=False,
                        reciprocal_src_dir=None,
                        url_template=url_template,
                        workspace_licenses_path=ws_path,
                        workspace_base_url=ws_url,
                    )
                self.assertFalse(out_pair.exists())


if __name__ == "__main__":
    unittest.main()
