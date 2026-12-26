"""Unit tests for hack/licenses/go_tool_notices.sh using hermetic go/go-licenses shims
and the real pinned licenseclassifier/v2 identify_license binary."""

from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LICENSES_DIR = REPO_ROOT / "hack" / "licenses"
SCRIPT = LICENSES_DIR / "go_tool_notices.sh"
ROOT_APACHE_LICENSE = REPO_ROOT / "LICENSE"
VENDORED_MPL2_TEXT = LICENSES_DIR / "texts" / "priority-queue" / "MPL-2.0.txt"
MOZILLA_70COL_MPL2_SOURCE = LICENSES_DIR / "envoy" / "third_party" / "com_github_grpc_grpc" / "LICENSE"
BUILD_ATTEMPTS = 3
IDENTIFY_MAX_ATTEMPTS = 5  # go_tool_notices.sh's bound of the same name
RETRY_DELAY_SECONDS = 2

APACHE_2_HEADER = """Copyright 2026 Example Developers

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

MIT_FULL = """MIT License

Copyright (c) 2026 Example

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

BSD_4_CLAUSE = """Copyright (c) 1990 Regents.
Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:
1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.
3. All advertising materials mentioning features or use of this software must
   display the following acknowledgement: This product includes software
   developed by Acme Corp.
4. Neither the name of Acme Corp nor the names of its contributors may be used
   to endorse or promote products derived from this software without specific
   prior written permission.
THIS SOFTWARE IS PROVIDED BY ACME CORP AS IS AND ANY EXPRESS OR IMPLIED
WARRANTIES ARE DISCLAIMED.
"""

JSON_EVIL_LICENSE = MIT_FULL.replace(
    "copies or substantial portions of the Software.",
    "copies or substantial portions of the Software.\n\nThe Software shall be used for Good, not Evil.",
)

MIT_NONCOMMERCIAL_RIDER = (
    MIT_FULL
    + "\nADDITIONAL RESTRICTION:\n"
    + "This software is granted for non-commercial academic use only.\n"
    + "Commercial redistribution requires a paid enterprise agreement from Acme Corp.\n"
    + "Violation of this restriction immediately terminates all rights granted above.\n"
)


def write_executable(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def run_go_tool_notices(
    tmp: pathlib.Path,
    *,
    identify_bin: pathlib.Path,
    deps_lines: list[str],
    report_lines: list[str],
    zip_files: dict[str, bytes] | None = None,
    cdpath: bool = False,
) -> tuple[subprocess.CompletedProcess[str], pathlib.Path, pathlib.Path]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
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
    env["IDENTIFY_LICENSE_BIN"] = str(identify_bin)
    # With cdpath, the out-dirs are relative to tmp and CDPATH finds them, so cd prints where it went.
    outs = (out_lic.name, out_src.name) if cdpath else (str(out_lic), str(out_src))
    if cdpath:
        env["CDPATH"] = "."
    res = subprocess.run(
        [str(SCRIPT), "save", str(mod_dir), *outs, "demo", "example.com/self", "./cmd/demo"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp if cdpath else None,
    )
    return res, out_lic, out_src


class GoToolNoticesHermeticTest(unittest.TestCase):
    """Hermetic unit tests for go_tool_notices.sh using a mock identify_license shim."""

    def _make_mock_identify(self, tmp: pathlib.Path, script_body: str) -> pathlib.Path:
        mock_bin = tmp / "mock_identify_license"
        write_executable(mock_bin, "#!/bin/sh\n" + script_body)
        return mock_bin

    def test_a_cdpath_and_relative_out_dirs_save_the_same_notices(self):
        """With CDPATH set, cd prints the directory it reached, which must not become part of an out-dir."""
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mod_dir = tmp / "mods" / "unk"
            mod_dir.mkdir(parents=True)
            (mod_dir / "LICENSE").write_text("Copyright 2026 Example\n\nApache body line 1\nApache body line 2\n", encoding="utf-8")
            ident = self._make_mock_identify(
                tmp,
                """f=$2
printf '%s Copyright:Copyright (variant: , confidence: 1, start: 1, end: 1)\\n' "$f"
printf '%s Apache-2.0 (variant: header.txt, confidence: 0.93, start: 3, end: 4)\\n' "$f"
""",
            )
            res, out_lic, out_src = run_go_tool_notices(
                tmp,
                identify_bin=ident,
                deps_lines=[f"example.com/unk\texample.com/unk\tv0.1.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/unk,Unknown,Unknown"],
                cdpath=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((out_lic / "third_party" / "example.com/unk/LICENSE").is_file())
            self.assertTrue((out_src / "README").is_file())

    def test_classifier_branches_and_fail_closed_guards(self):
        # 1. Clean LICENSE (Copyright + Apache-2.0 covering all lines) + NOTICE with 0 matches passes.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mod_dir = tmp / "mods" / "unk"
            mod_dir.mkdir(parents=True)
            (mod_dir / "LICENSE").write_text("Copyright 2026 Example\n\nApache body line 1\nApache body line 2\n", encoding="utf-8")
            (mod_dir / "NOTICE").write_text("No proprietary rights granted.\n", encoding="utf-8")
            ident = self._make_mock_identify(
                tmp,
                """f=$2
case "$f" in
  */LICENSE)
    printf '%s Copyright:Copyright (variant: , confidence: 1, start: 1, end: 1)\\n' "$f"
    printf '%s Apache-2.0 (variant: header.txt, confidence: 0.93, start: 3, end: 4)\\n' "$f"
    exit 0
    ;;
  *)
    echo "2026/12/15 00:00:00 Couldn't classify license(s)" >&2
    exit 1
    ;;
esac
""",
            )
            res, out_lic, out_src = run_go_tool_notices(
                tmp,
                identify_bin=ident,
                deps_lines=[f"example.com/unk\texample.com/unk\tv0.1.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/unk,Unknown,Unknown"],
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((out_lic / "third_party" / "example.com/unk/LICENSE").is_file())
            self.assertIn("No reciprocal-licensed", (out_src / "README").read_text(encoding="utf-8"))
            self.assertEqual(list(out_src.glob("*.zip")), [])

        # 2. Single uncovered substantive line after an allowed match fails closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mod_dir = tmp / "mods" / "rider"
            mod_dir.mkdir(parents=True)
            (mod_dir / "LICENSE").write_text("MIT License\n\nPermitted line\nNo commercial use.\n", encoding="utf-8")
            ident = self._make_mock_identify(
                tmp,
                """f=$2
printf '%s MIT (variant: pristine.txt, confidence: 1, start: 3, end: 3)\\n' "$f"
""",
            )
            res, _, _ = run_go_tool_notices(
                tmp,
                identify_bin=ident,
                deps_lines=[f"example.com/rider\texample.com/rider\tv0.1.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/rider,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unverified license file", res.stderr)

        # 3. Disallowed SPDX in NOTICE, classifier crash, and unexpected stdout format all fail closed.
        for label, body in (
            ("disallowed SPDX in NOTICE", """f=$2
case "$f" in
  */LICENSE) printf '%s MIT (variant: pristine.txt, confidence: 1, start: 1, end: 1)\\n' "$f" ;;
  */NOTICE) printf '%s GPL-3.0 (variant: license.txt, confidence: 0.99, start: 1, end: 1)\\n' "$f" ;;
esac
"""),
            ("classifier crash", """echo "internal error" >&2
exit 2
"""),
            ("unexpected stdout format", """echo "unexpected-output-without-path"
exit 0
"""),
            ("copyright-only match on LICENSE", """f=$2
printf '%s Copyright:Copyright (variant: , confidence: 1, start: 1, end: 1)\\n' "$f"
"""),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                mod_dir = tmp / "mods" / "bad"
                mod_dir.mkdir(parents=True)
                (mod_dir / "LICENSE").write_text("License line\n", encoding="utf-8")
                (mod_dir / "NOTICE").write_text("Notice line\n", encoding="utf-8")
                ident = self._make_mock_identify(tmp, body)
                res, _, _ = run_go_tool_notices(
                    tmp,
                    identify_bin=ident,
                    deps_lines=[f"example.com/bad\texample.com/bad\tv0.1.0\t{mod_dir}\t{mod_dir}"],
                    report_lines=["example.com/bad,Unknown,Unknown"],
                )
                self.assertNotEqual(res.returncode, 0, f"{label} should have failed closed")

        # 4. MPL-2.0 detected in NOTICE triggers reciprocal zip bundling (and fails if zip is missing).
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mod_dir = tmp / "mods" / "nmpl"
            mod_dir.mkdir(parents=True)
            (mod_dir / "LICENSE").write_text("MIT line\n", encoding="utf-8")
            (mod_dir / "NOTICE").write_text("MPL line\n", encoding="utf-8")
            ident = self._make_mock_identify(
                tmp,
                """f=$2
case "$f" in
  */LICENSE) printf '%s MIT (variant: pristine.txt, confidence: 1, start: 1, end: 1)\\n' "$f" ;;
  */NOTICE) printf '%s MPL-2.0 (variant: license.txt, confidence: 0.99, start: 1, end: 1)\\n' "$f" ;;
esac
""",
            )
            res_ok, _, out_src = run_go_tool_notices(
                tmp,
                identify_bin=ident,
                deps_lines=[f"example.com/nmpl\texample.com/nmpl\tv1.0.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/nmpl,Unknown,Unknown"],
                zip_files={"example.com/nmpl/@v/v1.0.0.zip": b"PK\x03\x04fakezip"},
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertTrue((out_src / "example.com-nmpl-v1.0.0.zip").is_file())

            res_missing, _, _ = run_go_tool_notices(
                tmp / "nozip",
                identify_bin=ident,
                deps_lines=[f"example.com/nmpl\texample.com/nmpl\tv1.0.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/nmpl,Unknown,Unknown"],
            )
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertIn("verified module zip missing", res_missing.stderr)

    def _run_with_racing_identify(self, tmp: pathlib.Path, panics: int) -> tuple[subprocess.CompletedProcess[str], int]:
        """Run the script with an identify_license that panics `panics` times, then classifies."""
        mod_dir = tmp / "mods" / "unk"
        mod_dir.mkdir(parents=True)
        (mod_dir / "LICENSE").write_text("Apache body line 1\nApache body line 2\n", encoding="utf-8")
        calls = tmp / "identify_calls"
        ident = self._make_mock_identify(
            tmp,
            f"""f=$2
echo call >> "{calls}"
if [ "$(wc -l < "{calls}")" -le {panics} ]; then
  # The crash can land after part of the output is written.
  printf '%s GPL-3.0 (variant: license.txt, confidence: 0.99, start: 1, end: 2)\\n' "$f"
  echo "panic: send on closed channel" >&2
  echo "goroutine 21 [running]:" >&2
  exit 2
fi
printf '%s Apache-2.0 (variant: header.txt, confidence: 0.93, start: 1, end: 2)\\n' "$f"
""",
        )
        res, _, _ = run_go_tool_notices(
            tmp,
            identify_bin=ident,
            deps_lines=[f"example.com/unk\texample.com/unk\tv0.1.0\t{mod_dir}\t{mod_dir}"],
            report_lines=["example.com/unk,Unknown,Unknown"],
        )
        return res, len(calls.read_text(encoding="utf-8").splitlines())

    def test_identify_license_shutdown_panic_is_run_again_within_a_bound(self):
        # The panic on all but the last attempt: the last attempt's output decides, and it passes.
        with tempfile.TemporaryDirectory() as td:
            res, calls = self._run_with_racing_identify(pathlib.Path(td), IDENTIFY_MAX_ATTEMPTS - 1)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(calls, IDENTIFY_MAX_ATTEMPTS)
            self.assertIn("running it again", res.stderr)

        # The panic on every attempt: the script stops at the bound, fails closed and shows the crash.
        with tempfile.TemporaryDirectory() as td:
            res, calls = self._run_with_racing_identify(pathlib.Path(td), IDENTIFY_MAX_ATTEMPTS)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(calls, IDENTIFY_MAX_ATTEMPTS)
            self.assertIn("contains disallowed license text", res.stderr)
            self.assertIn("goroutine 21 [running]:", res.stderr)

    def test_identify_license_other_crash_is_not_run_again(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mod_dir = tmp / "mods" / "bad"
            mod_dir.mkdir(parents=True)
            (mod_dir / "LICENSE").write_text("License line\n", encoding="utf-8")
            calls = tmp / "identify_calls"
            ident = self._make_mock_identify(
                tmp,
                f"""echo call >> "{calls}"
echo "panic: runtime error: index out of range" >&2
exit 2
""",
            )
            res, _, _ = run_go_tool_notices(
                tmp,
                identify_bin=ident,
                deps_lines=[f"example.com/bad\texample.com/bad\tv0.1.0\t{mod_dir}\t{mod_dir}"],
                report_lines=["example.com/bad,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(len(calls.read_text(encoding="utf-8").splitlines()), 1)
            self.assertIn("index out of range", res.stderr)


class GoToolNoticesTest(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory[str] | None = None
    _identify_bin: pathlib.Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        prebuilt = os.environ.get("IDENTIFY_LICENSE_BIN", "").strip()
        if prebuilt and os.path.isfile(prebuilt):
            cls._identify_bin = pathlib.Path(prebuilt)
            return
        go_bin = shutil.which("go")
        if not go_bin:
            raise unittest.SkipTest("go toolchain not available")
        cls._build_dir = tempfile.TemporaryDirectory()
        out_bin = pathlib.Path(cls._build_dir.name) / "identify_license"
        last_err: Exception | None = None
        for attempt in range(1, BUILD_ATTEMPTS + 1):
            try:
                subprocess.check_call(
                    [
                        go_bin,
                        "-C",
                        str(LICENSES_DIR),
                        "build",
                        "-o",
                        str(out_bin),
                        "github.com/google/licenseclassifier/v2/tools/identify_license",
                    ]
                )
                cls._identify_bin = out_bin
                return
            except subprocess.CalledProcessError as exc:
                last_err = exc
                if attempt < BUILD_ATTEMPTS:
                    time.sleep(RETRY_DELAY_SECONDS * attempt)
        cls._build_dir.cleanup()
        cls._build_dir = None
        assert last_err is not None
        raise last_err

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def run_script(
        self,
        tmp: pathlib.Path,
        *,
        deps_lines: list[str],
        report_lines: list[str],
        zip_files: dict[str, bytes] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], pathlib.Path, pathlib.Path]:
        assert self._identify_bin is not None
        return run_go_tool_notices(
            tmp,
            identify_bin=self._identify_bin,
            deps_lines=deps_lines,
            report_lines=report_lines,
            zip_files=zip_files,
        )

    def test_permissive_reciprocal_uppercase_version_and_verified_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            perm_dir = tmp / "mods" / "perm"
            perm_dir.mkdir(parents=True)
            (perm_dir / "LICENSE").write_text(MIT_FULL, encoding="utf-8")
            (perm_dir / "NOTICE").write_text("Perm notice\n", encoding="utf-8")

            recip_dir = tmp / "mods" / "RecipMod"
            recip_dir.mkdir(parents=True)
            (recip_dir / "LICENSE").write_text(VENDORED_MPL2_TEXT.read_text(encoding="utf-8"), encoding="utf-8")

            unk_dir = tmp / "mods" / "unk"
            (unk_dir / "sub").mkdir(parents=True)
            (unk_dir / "LICENSE").write_text(APACHE_2_HEADER, encoding="utf-8")
            # Plain English words like "proprietary" or "confidential" in NOTICE must NOT trigger false rejection.
            (unk_dir / "NOTICE").write_text(
                "This product includes components with no other proprietary or confidential rights transferred.\n",
                encoding="utf-8",
            )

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
                (foo_dir / "LICENSE").write_text(MIT_FULL, encoding="utf-8")
                res, _, _ = self.run_script(
                    tmp,
                    deps_lines=[f"example.com/foo\texample.com/foo\tv1.0.0\t{foo_dir}\t{foo_dir}"],
                    report_lines=bad_report,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected, res.stderr)

    def test_unknown_module_fails_closed_on_unapproved_or_modified_licenses_and_isolates_child_modules(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            parent_dir = tmp / "mods" / "parent"
            parent_dir.mkdir(parents=True)
            (parent_dir / "LICENSE").write_text(APACHE_2_HEADER, encoding="utf-8")

            child_dir = tmp / "mods" / "child"
            child_dir.mkdir(parents=True)
            # Child sits under parent's module path prefix; its MPL text must NOT bleed into parent's Unknown scan.
            (child_dir / "LICENSE").write_text(VENDORED_MPL2_TEXT.read_text(encoding="utf-8"), encoding="utf-8")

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
            self.assertIn("No reciprocal-licensed", (out_src / "README").read_text(encoding="utf-8"))
            self.assertEqual(list(out_src.glob("*.zip")), [])

        # Unknown module with one MIT LICENSE + one custom/unverified LICENSE.extra must fail closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mixed_dir = tmp / "mods" / "mixed"
            mixed_dir.mkdir(parents=True)
            (mixed_dir / "LICENSE").write_text(MIT_FULL, encoding="utf-8")
            (mixed_dir / "LICENSE.extra").write_text("Acme Custom Non-Standard Terms.\n", encoding="utf-8")
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/mixed\texample.com/mixed\tv1.0.0\t{mixed_dir}\t{mixed_dir}"],
                report_lines=["example.com/mixed,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unverified license file", res.stderr)

        # Unknown module with proprietary LICENSE + MIT NOTICE must fail closed.
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            sneaky_dir = tmp / "mods" / "sneaky"
            sneaky_dir.mkdir(parents=True)
            (sneaky_dir / "LICENSE").write_text("Copyright Acme Corp. All rights reserved. Custom terms.\n", encoding="utf-8")
            (sneaky_dir / "NOTICE").write_text(MIT_FULL, encoding="utf-8")
            res, _, _ = self.run_script(
                tmp,
                deps_lines=[f"example.com/sneaky\texample.com/sneaky\tv1.0.0\t{sneaky_dir}\t{sneaky_dir}"],
                report_lines=["example.com/sneaky,Unknown,Unknown"],
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unverified license file", res.stderr)

        # Unapproved BSD/MIT-derived licenses, 1-line riders, title-only mentions, and MPL-1.1 fail closed.
        apache_full = ROOT_APACHE_LICENSE.read_text(encoding="utf-8")
        for label, bad_text in (
            ("proprietary", "All rights reserved. Proprietary internal code.\n"),
            ("BSD-4-Clause", BSD_4_CLAUSE),
            ("JSON Good-not-Evil", JSON_EVIL_LICENSE),
            ("MIT with 1-line non-commercial rider", MIT_FULL + "\nNo commercial use permitted.\n"),
            ("MIT with multi-line non-commercial rider", MIT_NONCOMMERCIAL_RIDER),
            ("Apache-2.0 with 1-line non-commercial rider", apache_full + "\nNo commercial use permitted.\n"),
            ("title-only negated Apache-2.0", "Not licensed under the Apache License, Version 2.0; all rights reserved.\n"),
            ("title-only negated MPL-2.0", "Not licensed under the Mozilla Public License, Version 2.0; all rights reserved.\n"),
            ("Apache-2.0 header plus MPL-1.1", APACHE_2_HEADER + "\nMOZILLA PUBLIC LICENSE\nVersion 1.1\n"),
            ("MPL-1.1 alone", "MOZILLA PUBLIC LICENSE\nVersion 1.1\n"),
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
                self.assertNotEqual(res.returncode, 0, f"{label} should have failed closed")

        # Unknown module with real full MPL-2.0 texts (both SPDX layout and Mozilla's 70-column
        # plain-text layout) succeeds and bundles its verified zip.
        grpc_license = MOZILLA_70COL_MPL2_SOURCE.read_text(encoding="utf-8")
        mozilla_70col_mpl2 = grpc_license[grpc_license.index("Mozilla Public License Version 2.0") :]
        for label, mpl_text in (
            ("SPDX MPL-2.0", VENDORED_MPL2_TEXT.read_text(encoding="utf-8")),
            ("Mozilla 70-col plain-text MPL-2.0", mozilla_70col_mpl2),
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
