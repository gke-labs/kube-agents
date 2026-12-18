"""stage_validated_capabilities: the site page's data, from the newest GA release that carries a list."""

import contextlib
import io
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import stage_validated_capabilities as svc
from eval_dashboard import publish_validated_list as pvl
from eval_dashboard import validated_capabilities_list as vcl

REPO = "gke-labs/kube-agents"
ASSET = "validated-capabilities.json"


def carried(tag, cases=("b-case", "a-case"), graded="0.9.0", **override):
    return {"schema": 1, "release": tag, "commit": "6" * 40, "graded_release": graded, "cases": list(cases), **override}


class FakeGh:
    """gh api of the releases (the script's --jq filter applied by jq when present) and gh release download."""

    def __init__(self, use_jq=False):
        self.releases = []
        self.downloads = {}
        self.fail_listing = False
        self.use_jq = use_jq
        self.calls = []

    def release(self, tag, listed=None, draft=False, prerelease=False, assets=None):
        """listed: a dict served as JSON, a str served as is, False for a failed download, None for no asset."""
        names = list(assets) if assets is not None else ["kube-agents.tar.gz"] + ([] if listed is None else [ASSET])
        self.releases.append({"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": [{"name": n} for n in names]})
        if listed is not None:
            self.downloads[tag] = listed

    def __call__(self, cmd, **_):
        self.calls.append(cmd)
        if cmd[1] == "api":
            if self.fail_listing:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502: Bad Gateway")
            jq_filter = cmd[cmd.index("--jq") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout=self._filtered(jq_filter), stderr="")
        tag = cmd[3]
        body = self.downloads.get(tag, False)
        if body is False:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=f"release not found: {tag}")
        return subprocess.CompletedProcess(cmd, 0, stdout=body if isinstance(body, str) else json.dumps(body), stderr="")

    def _filtered(self, jq_filter):
        if self.use_jq:
            # --paginate applies the filter to each page; one page here.
            return subprocess.run(["jq", "-c", jq_filter], input=json.dumps(self.releases), capture_output=True, text=True, check=True).stdout
        kept = [r for r in self.releases if not r["draft"] and not r["prerelease"]]
        return "".join(json.dumps({"tag": r["tag_name"], "assets": [a["name"] for a in r["assets"]]}) + "\n" for r in kept)


class StageTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.out = root / "site" / "src" / "data" / "validated-capabilities.json"
        self.tasks = root / "tasks"
        self.tasks.mkdir()

    def task(self, case, body):
        (self.tasks / case).mkdir()
        (self.tasks / case / "task.yaml").write_text(body)

    def stage(self):
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr), contextlib.redirect_stdout(io.StringIO()):
            code = svc.main(["--repo", REPO, "--out", str(self.out), "--tasks-dir", str(self.tasks)], runner=self.gh)
        return code, (json.loads(self.out.read_text()) if self.out.exists() else None)

    def test_the_newest_release_with_a_list_is_staged_with_its_cases_sorted_and_named(self):
        self.gh.release("0.8.0", carried("0.8.0", cases=["old-case"], graded="0.7.0"))
        self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
        self.task("a-case", "name: First case\nobjective: x\n")
        self.task("b-case", "name: Second case\n")
        code, data = self.stage()
        self.assertEqual(code, 0)
        self.assertEqual(
            data,
            {
                "found": True,
                "carried_by": "0.9.0",
                "graded_release": "0.8.0",
                "cases": [{"id": "a-case", "name": "First case"}, {"id": "b-case", "name": "Second case"}],
            },
        )
        self.assertFalse(any(c[1:3] == ["release", "download"] and c[3] == "0.8.0" for c in self.gh.calls))

    def test_releases_are_ordered_by_version_not_by_string_or_listing(self):
        self.gh.release("0.10.0", carried("0.10.0", graded="0.10.0"))
        self.gh.release("0.9.0", carried("0.9.0", graded="0.9.0"))
        self.gh.release("0.2.0", carried("0.2.0", graded="0.2.0"))
        self.assertEqual(self.stage()[1]["carried_by"], "0.10.0")

    def test_a_newer_release_without_the_asset_is_passed_over_and_the_carrier_is_named(self):
        self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
        self.gh.release("0.10.0")
        code, data = self.stage()
        self.assertEqual((code, data["carried_by"], data["graded_release"]), (0, "0.9.0", "0.8.0"))
        self.assertFalse(any(c[1:3] == ["release", "download"] and c[3] == "0.10.0" for c in self.gh.calls))

    def test_a_newer_list_that_fails_to_download_exits_1_and_writes_nothing(self):
        self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
        self.gh.release("0.10.0", "")
        del self.gh.downloads["0.10.0"]
        code, data = self.stage()
        self.assertEqual((code, data), (1, None))
        self.assertTrue(self.stderr.getvalue().startswith("error: "), self.stderr.getvalue())

    def test_a_newer_list_that_is_malformed_is_passed_over_with_a_warning(self):
        for bad in (
            '{"schema": 1, "rel',
            [carried("0.10.0")],
            carried("0.10.0", schema=2),
            carried("0.10.0", schema="1"),
            carried("0.10.0", schema=True),
            carried("0.9.0"),
            carried("0.10.0", graded=""),
            carried("0.10.0", graded=7),
            carried("0.10.0", cases="a-case"),
            carried("0.10.0", cases=["a-case", ""]),
            carried("0.10.0", cases=["a-case", "A-Case"]),
            carried("0.10.0", cases=["a-case", "../escape"]),
            carried("0.10.0", cases=["a-case", 7]),
            carried("0.10.0", cases=["a-case", "b-case", "a-case"]),
            {k: v for k, v in carried("0.10.0").items() if k != "cases"},
        ):
            with self.subTest(bad=bad):
                self.gh = FakeGh()
                self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
                self.gh.release("0.10.0", bad)
                code, data = self.stage()
                self.assertEqual((code, data["carried_by"]), (0, "0.9.0"))
                self.assertIn("warning: ", self.stderr.getvalue())

    def test_drafts_prereleases_and_tags_that_are_not_ga_are_passed_over(self):
        self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
        self.gh.release("0.12.0", carried("0.12.0"), draft=True)
        self.gh.release("0.11.0", carried("0.11.0"), prerelease=True)
        for tag in ("v0.13.0", "0.14.0-rc.1", "0.15", "latest", " 0.16.0"):
            self.gh.release(tag, carried(tag))
        code, data = self.stage()
        self.assertEqual((code, data["carried_by"]), (0, "0.9.0"))

    @unittest.skipUnless(shutil.which("jq"), "jq applies the script's own --jq filter")
    def test_the_scripts_own_filter_drops_drafts_and_prereleases(self):
        self.gh = FakeGh(use_jq=True)
        self.gh.release("0.9.0", carried("0.9.0", graded="0.8.0"))
        self.gh.release("0.12.0", carried("0.12.0"), draft=True)
        self.gh.release("0.11.0", carried("0.11.0"), prerelease=True)
        self.gh.release("0.10.0", carried("0.10.0", graded="0.10.0"), draft=True, prerelease=True)
        code, data = self.stage()
        self.assertEqual((code, data["carried_by"]), (0, "0.9.0"))

    def test_no_release_carrying_a_list_stages_not_found(self):
        for releases in ([], [("0.9.0", None)], [("0.9.0", carried("0.9.0", schema=2))]):
            with self.subTest(releases=releases):
                self.gh = FakeGh()
                for tag, listed in releases:
                    self.gh.release(tag, listed)
                self.assertEqual(self.stage(), (0, {"found": False}))

    def test_a_failed_listing_exits_1_and_writes_nothing(self):
        self.gh.release("0.9.0", carried("0.9.0"))
        self.gh.fail_listing = True
        code, data = self.stage()
        self.assertEqual((code, data), (1, None))
        self.assertTrue(self.stderr.getvalue().startswith("error: "), self.stderr.getvalue())

    def test_a_cases_name_falls_back_to_its_id(self):
        self.gh.release("0.9.0", carried("0.9.0", cases=["named", "gone", "nameless", "blank", "broken", "listy", "spaced"]))
        self.task("named", "name: A named case\n")
        self.task("nameless", "objective: x\n")
        self.task("blank", "name: '   '\n")
        self.task("broken", "name: [unclosed\n")
        self.task("listy", "- name: x\n")
        self.task("spaced", "name: '  Padded name  '\n")
        names = {c["id"]: c["name"] for c in self.stage()[1]["cases"]}
        self.assertEqual(
            names,
            {"named": "A named case", "gone": "gone", "nameless": "nameless", "blank": "blank", "broken": "broken", "listy": "listy", "spaced": "Padded name"},
        )


# The site page that states the list's bar in words.
PAGE = pathlib.Path(__file__).resolve().parents[1] / "docs/site/src/content/docs/reference/validated-capabilities.mdx"


class ContractTest(unittest.TestCase):
    """The staging script keeps its own copy of the list's contract; it must match the writer's."""

    def test_the_list_contract_matches_the_writer_and_the_carry(self):
        self.assertEqual(svc.LIST_ASSET, pvl.LIST_FILE)
        self.assertEqual(svc.SCHEMA_VERSION, vcl.SCHEMA_VERSION)
        self.assertEqual(
            (svc.KEY_SCHEMA, svc.KEY_RELEASE, svc.KEY_GRADED_RELEASE, svc.KEY_CASES),
            (vcl.OUT_SCHEMA, vcl.OUT_RELEASE, vcl.OUT_GRADED_RELEASE, vcl.OUT_CASES),
        )
        self.assertEqual(svc.CASE_ID_RE.pattern, pvl.CASE_ID_RE.pattern)

    def test_the_site_page_states_the_bar_the_list_applies(self):
        numerator, denominator = vcl.PASS_FRACTION
        text = PAGE.read_text(encoding="utf-8")
        self.assertIn(f"at least {vcl.RUNS_REQUIRED} of its runs were scored", text)
        self.assertIn(f"at least {100 * numerator // denominator}% of the scored runs passed", text)


if __name__ == "__main__":
    unittest.main()
