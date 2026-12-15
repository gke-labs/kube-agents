"""Tests for the project repository hack/ci-deploy.sh declares on the eval install.

A pool project listed in hack/eval/project-repos.txt gets its project
repository, gke-agentic/<project>-project, declared beside its GitOps
repository with role project (docs/ci-pool-projects.md 5.14). Declaring a
second repository means leaving the integration.github alias for the forges
and repositories lists, since the chart refuses the two together. What this
suite pins:

* only a listed project gets one, by exact name, and an unlisted project, a
  repository named by EVAL_GITOPS_REPO and the GitLab forge install exactly as
  before, with a log line either way;
* the list spelling ci-deploy uses names the same GitOps repository the alias
  does, and adds the project repository with role project and nothing else;
* rendered, the list spelling of the GitOps repository alone is the alias's
  install: every object but Secrets matches by hash, the PlatformAgent CR the
  operator reads its repositories from and the minter's objects included. The
  operator's half, that the same CR spelled either way seeds the same
  gitops-state ConfigMap the minter's policies are rendered from, is
  TestTheGitHubAliasAndItsListSpellingSeedTheSameGitopsState in
  k8s-operator/internal/controller.

Rendered objects are compared by hash, never printed: a failure names the
object, not its content.
"""

import hashlib
import json
import pathlib
import re
import subprocess
import tempfile
import unittest

from tests._rendered_manifests import HELM, rendered_chart
from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_CI_EVAL_PR = _REPO_ROOT / "hack" / "ci-eval-pr.sh"
_PROJECT_LIST = _REPO_ROOT / "hack" / "eval" / "project-repos.txt"

_PROJECT_START = "# The project repository (docs/ci-pool-projects.md 5.14)"
_PROJECT_END = "# The in-cluster half of the token path."
_FORGE_START = "# The values the chart receives for the forge:"
_FORGE_END_RE = re.compile(r"^esac$", re.MULTILINE)

_PROJECT = "kube-agents-evals-2"
_GITOPS = "gke-agentic/kube-agents-evals-2-infra"
_PROJECT_REPO = "gke-agentic/kube-agents-evals-2-project"
_GHE_HOST = "github.example.test"

_PROJECT_REPO_KEY_RE = re.compile(r"^platformAgent\.integration\.repositories\[1\]\.")
# The web console's informational repository list renders an empty baseBranch
# for a listed repository and none for the alias; the console reads both as
# the same value (a2a/cmd/web-console parseRepositories, baseBranch omitempty).
_CONSOLE_REPOS_ENV = "GITOPS_REPOS"


def _section(text, start, end_re):
    _, sep, rest = text.partition(start)
    if not sep:
        raise AssertionError(f"{start!r} is not in hack/ci-deploy.sh")
    match = end_re.search(rest)
    if not match:
        raise AssertionError(f"no end after {start!r} in hack/ci-deploy.sh")
    return start + rest[: match.end()]


def _project_block():
    return _section(_CI_DEPLOY.read_text(encoding="utf-8"), _PROJECT_START, re.compile(re.escape(_PROJECT_END)))[
        : -len(_PROJECT_END)
    ]


def _forge_block():
    return _section(_CI_DEPLOY.read_text(encoding="utf-8"), _FORGE_START, _FORGE_END_RE)


def _run(script, env):
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env=get_isolated_test_env(env, absent=("EVAL_GITOPS_REPO", "PROJECT_REPO")),
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"the block exited {proc.returncode}: {proc.stderr}")
    return proc.stdout


def _resolve(listed, project=_PROJECT, gitops=_GITOPS, kind="github", extra=None):
    """(PROJECT_REPO, log) for a SCRIPT_DIR whose eval/project-repos.txt holds listed."""
    with tempfile.TemporaryDirectory() as tmp:
        script_dir = pathlib.Path(tmp)
        if listed is not None:
            (script_dir / "eval").mkdir()
            (script_dir / "eval" / "project-repos.txt").write_text(listed, encoding="utf-8")
        env = {"SCRIPT_DIR": str(script_dir), "PROJECT_ID": project, "GITOPS_REPO": gitops, "EVAL_FORGE_KIND": kind}
        env.update(extra or {})
        out = _run(_project_block() + '\nprintf "RESULT=%s\\n" "${PROJECT_REPO}"\n', env)
    log, _, result = out.rpartition("RESULT=")
    return result.strip(), log


def _forge_args(project_repo, self_managed="no"):
    """The --set-string values the forge block hands the chart, in order."""
    env = {
        "EVAL_FORGE_KIND": "github",
        "EVAL_FORGE_SELF_MANAGED": self_managed,
        "EVAL_FORGE": "github",
        "EVAL_FORGE_HOST": _GHE_HOST,
        "GITOPS_REPO": _GITOPS,
        "PROJECT_REPO": project_repo,
        "PROJECT_ID": _PROJECT,
    }
    out = _run(_forge_block() + '\nprintf "%s\\0" "${FORGE_ARGS[@]}"\n', env)
    # The block's own echo lines come first; the args are the NUL-separated tail.
    words = out[out.index("--set") :].split("\0")[:-1]
    values = []
    for flag, value in zip(words[::2], words[1::2]):
        if flag != "--set-string":
            raise AssertionError(f"unexpected forge flag {flag!r}")
        values.append(value)
    return values


def _as_dict(values):
    return dict(v.split("=", 1) for v in values)


class ProjectRepoResolutionTest(unittest.TestCase):
    def test_a_listed_project_declares_its_project_repository(self):
        repo, log = _resolve(f"# header\n\n  {_PROJECT}  # onboarded\n")
        self.assertEqual(repo, _PROJECT_REPO)
        self.assertIn(f"Project repo: {_PROJECT_REPO}", log)

    def test_an_unlisted_project_declares_none_and_says_so(self):
        repo, log = _resolve("kube-agents-evals-3\n")
        self.assertEqual(repo, "")
        self.assertIn("Project repo: none declared", log)

    def test_a_name_that_only_contains_the_project_is_not_a_listing(self):
        for listed in ("kube-agents-evals\n", "kube-agents-evals-20\n", f"# {_PROJECT}\n", f"x{_PROJECT}\n"):
            with self.subTest(listed=listed):
                self.assertEqual(_resolve(listed)[0], "")

    def test_a_last_line_without_a_newline_still_counts(self):
        self.assertEqual(_resolve(f"kube-agents-evals-3\n{_PROJECT}")[0], _PROJECT_REPO)

    def test_no_list_file_declares_none(self):
        self.assertEqual(_resolve(None)[0], "")

    def test_a_named_gitops_repository_or_gitlab_declares_none(self):
        listed = f"{_PROJECT}\n"
        for repo, log in (_resolve(listed, extra={"EVAL_GITOPS_REPO": _GITOPS}), _resolve(listed, kind="gitlab")):
            self.assertEqual(repo, "")
            self.assertIn("Project repo: none declared", log)

    def test_the_project_repository_sits_under_the_gitops_owner(self):
        self.assertEqual(_resolve(f"{_PROJECT}\n", gitops="other-org/x-infra")[0], f"other-org/{_PROJECT}-project")

    def test_every_shipped_listing_is_a_pool_project_ci_deploy_maps(self):
        text = _CI_DEPLOY.read_text(encoding="utf-8")

        def mapped(name):
            return re.search(rf'\n\s*{re.escape(name)}\) echo "gke-agentic/{re.escape(name)}-infra" ;;', text)

        # The pattern itself, on a project the mapping holds, so an empty list
        # does not pass on a pattern that matches nothing.
        self.assertTrue(mapped(_PROJECT))
        self.assertFalse(mapped("not-a-pool-project-fixture"))
        for raw in _PROJECT_LIST.read_text(encoding="utf-8").splitlines():
            name = raw.split("#", 1)[0].strip()
            if name:
                with self.subTest(project=name):
                    self.assertTrue(mapped(name), f"{name} is listed but hack/ci-deploy.sh maps no GitOps repository for it")


class ForgeArgsTest(unittest.TestCase):
    def test_without_a_project_repository_the_alias_is_unchanged(self):
        self.assertEqual(_forge_args(""), [f"platformAgent.integration.github.gitRepo={_GITOPS}"])

    def test_with_one_the_lists_name_the_alias_repository_and_add_the_project(self):
        args = _as_dict(_forge_args(_PROJECT_REPO))
        self.assertEqual(
            args,
            {
                "platformAgent.integration.github.gitRepo": "",
                "platformAgent.integration.forges[0].name": "github",
                "platformAgent.integration.forges[0].provider": "github",
                "platformAgent.integration.repositories[0].forge": "github",
                "platformAgent.integration.repositories[0].repository": _GITOPS,
                "platformAgent.integration.repositories[0].role": "gitops",
                "platformAgent.integration.repositories[1].forge": "github",
                "platformAgent.integration.repositories[1].repository": _PROJECT_REPO,
                "platformAgent.integration.repositories[1].role": "project",
            },
        )

    def test_a_self_managed_forge_adds_the_project_on_its_host(self):
        without = _as_dict(_forge_args("", self_managed="yes"))
        added = _as_dict(_forge_args(_PROJECT_REPO, self_managed="yes"))
        self.assertNotIn("platformAgent.integration.repositories[1].role", without)
        self.assertEqual({k: v for k, v in added.items() if not _PROJECT_REPO_KEY_RE.match(k)}, without)
        self.assertEqual(
            added["platformAgent.integration.repositories[1].repository"], f"https://{_GHE_HOST}/{_PROJECT_REPO}"
        )
        self.assertEqual(added["platformAgent.integration.repositories[1].role"], "project")


def _eval_pr_function(name):
    match = re.search(rf"^{name}\(\) \{{.*?^\}}", _CI_EVAL_PR.read_text(encoding="utf-8"), re.S | re.M)
    assert match, f"no {name} in hack/ci-eval-pr.sh"
    return match.group(0)


_EVAL_PR_PROJECT_START = "# The project repository, under the conditions hack/ci-deploy.sh declares one"


class EvalProjectRepoTest(unittest.TestCase):
    """hack/ci-eval-pr.sh names the repository the deploy declared, or none."""

    def _eval(self, listed, kind="github", gitops_override="", ledger=_GITOPS, project=_PROJECT):
        text = _CI_EVAL_PR.read_text(encoding="utf-8")
        start = text.index(_EVAL_PR_PROJECT_START)
        block = text[start : text.index("\nfi\n", start) + len("\nfi\n")]
        with tempfile.TemporaryDirectory() as tmp:
            script_dir = pathlib.Path(tmp)
            (script_dir / "ci-deploy.sh").write_text(_CI_DEPLOY.read_text(encoding="utf-8"), encoding="utf-8")
            (script_dir / "eval").mkdir()
            (script_dir / "eval" / "project-repos.txt").write_text(listed, encoding="utf-8")
            env = {
                "SCRIPT_DIR": str(script_dir),
                "PROJECT_ID": project,
                "EVAL_FORGE_KIND": kind,
                "EVAL_LEDGER_REPO": ledger,
                "EVAL_GITOPS_REPO": gitops_override,
            }
            out = _run(
                "set -euo pipefail\n" + _eval_pr_function("eval_project_repo") + "\n" + block + 'printf "RESULT=%s\\n" "${EVAL_PROJECT_REPO}"\n',
                env,
            )
        return out.rpartition("RESULT=")[2].strip()

    def test_a_listed_project_names_the_deploy_repository(self):
        self.assertEqual(self._eval(f"{_PROJECT}\n"), _resolve(f"{_PROJECT}\n")[0])
        self.assertEqual(self._eval(f"{_PROJECT}\n"), _PROJECT_REPO)

    def test_where_the_deploy_declares_none_this_names_none(self):
        listed = f"{_PROJECT}\n"
        self.assertEqual(self._eval("kube-agents-evals-3\n"), "")
        self.assertEqual(self._eval(listed, kind="gitlab"), "")
        self.assertEqual(self._eval(listed, gitops_override=_GITOPS), "")
        self.assertEqual(self._eval(listed, ledger=""), "")

    def test_the_lift_reads_the_deploy_list_name(self):
        # The list's name is the deploy's constant, lifted with the function:
        # one name, so the two scripts cannot read different lists.
        self.assertRegex(_CI_DEPLOY.read_text(encoding="utf-8"), r'(?m)^EVAL_PROJECT_REPOS_FILE="eval/project-repos\.txt"$')
        self.assertIn("EVAL_PROJECT_REPOS_FILE=", _eval_pr_function("eval_project_repo"))
        self.assertNotRegex(_CI_EVAL_PR.read_text(encoding="utf-8"), r"(?m)^EVAL_PROJECT_REPOS_FILE=")


def _hashes(values):
    """{(kind, name): sha256} of every rendered object but Secrets, under ci-deploy's minter args."""
    sets = (
        "githubMinter.enabled=true",
        f"githubMinter.org={_GITOPS.split('/')[0]}",
        f"githubMinter.repo={_GITOPS.split('/')[1]}",
        "webConsole.enabled=true",
        *values,
    )
    out = {}
    for doc in rendered_chart(tuple(sets)):
        if doc.get("kind") == "Secret":
            continue
        _normalize_console_repos(doc)
        key = (doc.get("kind"), (doc.get("metadata") or {}).get("name"))
        out[key] = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()
    return out


def _normalize_console_repos(doc):
    if doc.get("kind") != "Deployment":
        return
    for container in (((doc.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []:
        for env in container.get("env") or []:
            if env.get("name") == _CONSOLE_REPOS_ENV and "value" in env:
                repos = json.loads(env["value"])
                env["value"] = json.dumps(
                    [{k: v for k, v in r.items() if not (k == "baseBranch" and v == "")} for r in repos],
                    sort_keys=True,
                )


def _integration(values):
    for doc in rendered_chart(("webConsole.enabled=true", *values)):
        if doc.get("kind") == "PlatformAgent":
            return (doc.get("spec") or {}).get("integration") or {}
    raise AssertionError("the chart rendered no PlatformAgent")


@unittest.skipUnless(HELM, "helm is not installed")
class RenderedSpellingTest(unittest.TestCase):
    def test_the_list_spelling_of_the_gitops_repository_alone_renders_the_alias_install(self):
        alias = _forge_args("")
        lists = [v for v in _forge_args(_PROJECT_REPO) if not _PROJECT_REPO_KEY_RE.match(v)]
        self.assertTrue(any(v.endswith(".role=gitops") for v in lists))
        want, got = _hashes(alias), _hashes(lists)
        self.assertEqual(sorted(got), sorted(want), "the two spellings render different objects")
        differ = sorted(str(k) for k in want if got[k] != want[k])
        self.assertEqual(differ, [], "these objects differ between the alias and the list spelling")
        # The objects the planner and the minter read their repositories from,
        # named so a fold that drops them from the render fails here.
        self.assertIn(("PlatformAgent", "platform-agent"), want)
        self.assertIn(("ConfigMap", "github-token-minter-config"), want)

    def test_adding_the_project_repository_reaches_the_platform_agent(self):
        integration = _integration(_forge_args(_PROJECT_REPO))
        roles = sorted((r.get("repository"), r.get("role")) for r in integration.get("repositories") or [])
        self.assertEqual(roles, [(_GITOPS, "gitops"), (_PROJECT_REPO, "project")])
        self.assertNotIn("github", integration)


if __name__ == "__main__":
    unittest.main()
