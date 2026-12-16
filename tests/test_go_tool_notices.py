"""Unit tests for hack/licenses/go_tool_notices.sh using hermetic go/go-licenses shims."""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "licenses" / "go_tool_notices.sh"
VENDORED_MPL2_TEXT = REPO_ROOT / "hack" / "licenses" / "texts" / "priority-queue" / "MPL-2.0.txt"
MOZILLA_70COL_MPL2_SOURCE = REPO_ROOT / "hack" / "licenses" / "envoy" / "third_party" / "com_github_grpc_grpc" / "LICENSE"


def write_executable(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class GoToolNoticesTest(unittest.TestCase):
    def run_script(
        self,
        tmp: pathlib.Path,
        *,
        deps_lines: list[str],
        report_lines: list[str],
        zip_files: dict[str, bytes] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], pathlib.Path, pathlib.Path]:
        bin_dir = tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        goroot = tmp / "goroot"
        goroot.mkdir(exist_ok=True)
        (goroot / "LICENSE").write_text("Go BSD-3-Clause LICENSE\n", encoding="utf-8")
        (goroot / "PATENTS").write_text("Go PATENTS\n", encoding="utf-8")

        gomodcache = tmp / "gomodcache"
        gomodcache.mkdir(exist_ok=True)
        for rel_zip, data in (zip_files or {}).items():
            zp = gomodcache / "cache" / "download" / rel_zip
            zp.parent.mkdir(parents=True, exist_ok=True)
            zp.write_bytes(data)

        deps_file = tmp / "deps.out"
        deps_file.write_text("\n".join(deps_lines) + ("\n" if deps_lines else ""), encoding="utf-8")
        report_file = tmp / "report.out"
        report_file.write_text("\n".join(report_lines) + ("\n" if report_lines else ""), encoding="utf-8")

        write_executable(
            bin_dir / "go",
            f"""#!/bin/sh
if [ "$1" = "list" ]; then
  cat "{deps_file}"
  exit 0
fi
if [ "$1" = "env" ] && [ "$2" = "GOROOT" ]; then
  echo "{goroot}"
  exit 0
fi
if [ "$1" = "env" ] && [ "$2" = "GOMODCACHE" ]; then
  echo "{gomodcache}"
  exit 0
fi
echo "unexpected go args: $*" >&2
exit 99
""",
        )
        go_lic = bin_dir / "go-licenses"
        args_file = tmp / "go_licenses_args.txt"
        write_executable(
            go_lic,
            f"""#!/bin/sh
printf '%s\\n' "$@" > "{args_file}"
cat "{report_file}"
""",
        )

        mod_dir = tmp / "self"
        mod_dir.mkdir(exist_ok=True)
        out_lic = tmp / "out_lic"
        out_src = tmp / "out_src"
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["GO_LICENSES_BIN"] = str(go_lic)
        res = subprocess.run(
            [str(SCRIPT), "save", str(mod_dir), str(out_lic), str(out_src), "demo", "example.com/self", "./cmd/demo"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        return res, out_lic, out_src

    def test_permissive_reciprocal_uppercase_version_and_verified_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            perm_dir = tmp / "mods" / "perm"
            perm_dir.mkdir(parents=True)
            (perm_dir / "LICENSE").write_text("MIT License\nPermission is hereby granted\n", encoding="utf-8")
            (perm_dir / "NOTICE").write_text("Perm notice\n", encoding="utf-8")

            recip_dir = tmp / "mods" / "RecipMod"
            recip_dir.mkdir(parents=True)
            (recip_dir / "LICENSE").write_text("Mozilla Public License Version 2.0\n", encoding="utf-8")

            unk_dir = tmp / "mods" / "unk"
            (unk_dir / "sub").mkdir(parents=True)
            (unk_dir / "LICENSE").write_text("Licensed under the Apache License, Version 2.0\n", encoding="utf-8")

            res, out_lic, out_src = self.run_script(
                tmp,
                deps_lines=[
                    f"example.com/perm/pkg\texample.com/perm\tv1.2.3\t{perm_dir}\t{perm_dir}",
                    f"example.com/RecipMod/v2\texample.com/RecipMod\tv1.0.0-RC1\t{recip_dir}\t{recip_dir}",
                    f"example.com/unk/sub\texample.com/unk\tv0.1.0\t{unk_dir}\t{unk_dir / 'sub'}",
                ],
                report_lines=[
                    "example.com/perm/pkg,https://example.com/perm/LICENSE,MIT",
                    "example.com/RecipMod/v2,https://example.com/RecipMod/LICENSE,MPL-2.0",
                    "example.com/unk/sub,Unknown,Unknown",
                ],
                zip_files={"example.com/!recip!mod/@v/v1.0.0-!r!c1.zip": b"PK\x03\x04fakezip"},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((out_lic / "third_party" / "example.com/perm/LICENSE").is_file())
            self.assertTrue((out_lic / "third_party" / "example.com/perm/NOTICE").is_file())
            self.assertTrue((out_lic / "third_party" / "example.com/unk/LICENSE").is_file())
            self.assertTrue((out_lic / "third_party" / "go/LICENSE").is_file())
            self.assertTrue((out_src / "example.com-RecipMod-v1.0.0-RC1.zip").is_file())
            self.assertIn("example.com/RecipMod@v1.0.0-RC1", (out_src / "README").read_text(encoding="utf-8"))
            # Verify --ignore carries a trailing slash so sibling prefix modules are not skipped.
            gl_args = (tmp / "go_licenses_args.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("example.com/self/", gl_args)
            self.assertNotIn("example.com/self", gl_args)

    def test_fails_closed_on_unapproved_spdx_or_empty_report(self):
        for bad_report, expected in (
            (["example.com/foo,https://example.com/L,BUSL-1.1"], "disallowed or unapproved"),
            (["example.com/foo,https://example.com/L,GPL-3.0"], "disallowed or unapproved"),
            ([], "produced no entries"),
        ):
            with self.subTest(bad_report=bad_report), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                foo_dir = tmp / "mods" / "foo"
                foo_dir.mkdir(parents=True)
                (foo_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")
                res, _, _ = self.run_script(
                    tmp,
                    deps_lines=[f"example.com/foo\texample.com/foo\tv1.0.0\t{foo_dir}\t{foo_dir}"],
                    report_lines=bad_report,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected, res.stderr)

    def test_unknown_module_fails_closed_on_proprietary_and_isolates_child_modules(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            parent_dir = tmp / "mods" / "parent"
            parent_dir.mkdir(parents=True)
            (parent_dir / "LICENSE").write_text("Licensed under the Apache License, Version 2.0\n", encoding="utf-8")

            child_dir = tmp / "mods" / "child"
            child_dir.mkdir(parents=True)
            # Child sits under parent's module path prefix; its MPL text must NOT bleed into parent's Unknown scan.
            (child_dir / "LICENSE").write_text("Mozilla Public License Version 2.0\n", encoding="utf-8")

            res, _, out_src = self.run_script(
                tmp,
                deps_lines=[
                    f"example.com/foo\texample.com/foo\tv1.0.0\t{parent_dir}\t{parent_dir}",
                    f"example.com/foo/v2\texample.com/foo/v2\tv2.0.0\t{child_dir}\t{child_dir}",
                ],
                report_lines=[
                    "example.com/foo,Unknown,Unknown",
                    "example.com/foo/v2,https://example.com/L,MIT",
                ],
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            # Parent did not falsely bundle a reciprocal zip from child's directory.
            self.assertFalse((out_src / "README").exists())

        # Unknown module with unrecognized/proprietary text must fail closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            prop_dir = tmp / "mods" / "prop"
            prop_dir.mkdir(parents=True)
            (prop_dir / "LICENSE").write_text("All rights reserved. Proprietary internal code.\n", encoding="utf-8")
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/prop\texample.com/prop\tv1.0.0\t{prop_dir}\t{prop_dir}"],
                report_lines=["example.com/prop,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("disallowed license text", res.stderr)

        # Unknown module with proprietary LICENSE + MIT-mentioning NOTICE must fail closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            sneaky_dir = tmp / "mods" / "sneaky"
            sneaky_dir.mkdir(parents=True)
            (sneaky_dir / "LICENSE").write_text("Copyright Acme Corp. All rights reserved. Custom terms.\n", encoding="utf-8")
            (sneaky_dir / "NOTICE").write_text(
                "Permission is hereby granted, free of charge, for helper snippet.\n", encoding="utf-8"
            )
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/sneaky\texample.com/sneaky\tv1.0.0\t{sneaky_dir}\t{sneaky_dir}"],
                report_lines=["example.com/sneaky,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unverified license file", res.stderr)

        # Unknown module with one MIT LICENSE + one custom/unverified LICENSE.extra must fail closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mixed_dir = tmp / "mods" / "mixed"
            mixed_dir.mkdir(parents=True)
            (mixed_dir / "LICENSE").write_text("Permission is hereby granted, free of charge, to any person.\n", encoding="utf-8")
            (mixed_dir / "LICENSE.extra").write_text("Acme Custom Non-Standard Terms.\n", encoding="utf-8")
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/mixed\texample.com/mixed\tv1.0.0\t{mixed_dir}\t{mixed_dir}"],
                report_lines=["example.com/mixed,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unverified license file", res.stderr)

        # Negated or partial permissive phrases must fail closed.
        for label, bad_text in (
            ("negated public domain", "Not in the public domain; commercial use prohibited.\n"),
            ("partial MIT proprietary", "Portions adapted under the MIT License; all other code is proprietary.\n"),
            (
                "Apache-2.0 header plus MPL-1.1",
                "Apache License\nVersion 2.0, January 2004\n\nMOZILLA PUBLIC LICENSE\nVersion 1.1\n",
            ),
            ("MPL-1.1 alone", "MOZILLA PUBLIC LICENSE\nVersion 1.1\n"),
            (
                "MPL-2.0 with appended GPL-3.0",
                VENDORED_MPL2_TEXT.read_text(encoding="utf-8") + "\n\nGNU GENERAL PUBLIC LICENSE\nVersion 3\n",
            ),
            (
                "single-spaced MPL-2.0 with no blank lines and appended GPL-3.0",
                "\n".join(line for line in VENDORED_MPL2_TEXT.read_text(encoding="utf-8").splitlines() if line.strip())
                + "\nGNU GENERAL PUBLIC LICENSE\nVersion 3\n",
            ),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                bad_dir = tmp / "mods" / "bad"
                bad_dir.mkdir(parents=True)
                (bad_dir / "LICENSE").write_text(bad_text, encoding="utf-8")
                res, _, _ = self.run_script(
                    tmp,
                    deps_lines=[f"example.com/bad\texample.com/bad\tv1.0.0\t{bad_dir}\t{bad_dir}"],
                    report_lines=["example.com/bad,Unknown,Unknown"],
                    zip_files={"example.com/bad/@v/v1.0.0.zip": b"PK\x03\x04fakezip"},
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("disallowed license text", res.stderr)

        # Unknown module with real full MPL-2.0 texts (SPDX layout, Mozilla 70-column
        # plain-text layout, underlined heading, and parenthesized Version 2.0) succeeds
        # and bundles its verified zip.
        grpc_license = MOZILLA_70COL_MPL2_SOURCE.read_text(encoding="utf-8")
        mozilla_70col_mpl2 = grpc_license[grpc_license.index("Mozilla Public License Version 2.0") :]
        for label, mpl_text in (
            ("SPDX MPL-2.0", VENDORED_MPL2_TEXT.read_text(encoding="utf-8")),
            ("Mozilla 70-col plain-text MPL-2.0", mozilla_70col_mpl2),
            ("underlined MPL-2.0 heading", "Mozilla Public License\n======================\nVersion 2.0\n"),
            ("parenthesized MPL-2.0 heading", "Mozilla Public License\n(Version 2.0)\n"),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                mpl20_dir = tmp / "mods" / "mpl20"
                mpl20_dir.mkdir(parents=True)
                (mpl20_dir / "LICENSE").write_text(mpl_text, encoding="utf-8")
                res, _, out_src = self.run_script(
                    tmp,
                    deps_lines=[f"example.com/mpl20\texample.com/mpl20\tv1.0.0\t{mpl20_dir}\t{mpl20_dir}"],
                    report_lines=["example.com/mpl20,Unknown,Unknown"],
                    zip_files={"example.com/mpl20/@v/v1.0.0.zip": b"PK\x03\x04fakezip"},
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue((out_src / "example.com-mpl20-v1.0.0.zip").is_file())

    def test_fails_when_module_missing_license_text(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            empty_dir = tmp / "mods" / "empty"
            empty_dir.mkdir(parents=True)
            (empty_dir / "NOTICE").write_text("Notice only\n", encoding="utf-8")
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/empty\texample.com/empty\tv1.0.0\t{empty_dir}\t{empty_dir}"],
                report_lines=["example.com/empty,https://example.com/L,MIT"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("missing a license text file", res.stderr)


if __name__ == "__main__":
    unittest.main()
