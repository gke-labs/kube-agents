"""The chart's forge declaration: one spelling reaches the CR, never two.

`spec.integration.forges` and `spec.integration.repositories` are the
declaration; `spec.integration.github` is a deprecated alias for one forge with
`provider: github` and one gitops repository. The operator refuses a
PlatformAgent that sets both, because there is no precedence rule that would not
surprise somebody -- so the chart has to refuse it too, at `helm install`, where
the administrator can still see which values file set which field. A chart that
rendered both would produce a CR the API server rejects with an error naming
neither values key.

The minter guard is the same failure one layer down. minty issues GitHub App
installation tokens and nothing else, so `githubMinter.enabled` alongside
forges none of which is GitHub is a contradiction. Rendered anyway, it surfaces
as the credential proxy handing the agent a token no forge it talks to accepts
-- a runtime authentication error a long way from the values file that caused
it.

See docs/designs/version-control-support.md §6.
"""

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"

# The three harness fields every render needs, whatever it is testing.
_HARNESS = (
    "platformAgent.harness.projectId=p",
    "platformAgent.harness.clusterName=c",
    "platformAgent.harness.location=us-central1",
)

# githubMinter's own required fields, so a minter render fails on the guard
# under test rather than on a missing value.
_MINTER = (
    "githubMinter.enabled=true",
    "githubMinter.org=gke-labs",
    "githubMinter.repo=gke-labs/kube-agents",
)

_CR_TEMPLATE = "templates/platform-agent-cr.yaml"
_MINTER_TEMPLATE = "templates/github-minter.yaml"

_P = "platformAgent.integration."


def _forge(i: int, **fields: str) -> tuple:
    return tuple(f"{_P}forges[{i}].{k}={v}" for k, v in fields.items())


def _repo(i: int, **fields: str) -> tuple:
    return tuple(f"{_P}repositories[{i}].{k}={v}" for k, v in fields.items())


def _render(template: str, *sets: str) -> subprocess.CompletedProcess:
    args = ["helm", "template", "t", str(_CHART), "--show-only", template]
    for value in _HARNESS + sets:
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True)


def _integration(*sets: str) -> dict:
    result = _render(_CR_TEMPLATE, *sets)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    return (yaml.safe_load(result.stdout)["spec"]).get("integration") or {}


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartGitIntegrationTest(unittest.TestCase):
    def test_a_declaration_the_alias_can_carry_renders_as_the_alias(self):
        """`helm upgrade` never updates crds/, so an install upgraded that way
        serves a CRD with no `forges` field and the API server would prune it --
        taking the repositories with it, silently. One GitHub forge with one
        gitops repository therefore reaches the CR as `github`, which every CRD
        version accepts."""
        integration = _integration(
            *_forge(0, name="github", provider="github", host="github.com",
                    namespace="gke-labs"),
            *_repo(0, forge="github", repository="kube-agents", role="gitops"),
        )
        self.assertEqual(
            integration.get("github"),
            {"org": "gke-labs", "gitRepo": "kube-agents"},
        )
        # Never both: the operator refuses a CR carrying both spellings.
        self.assertNotIn("forges", integration)
        self.assertNotIn("repositories", integration)

    def test_the_deprecated_alias_still_renders_unchanged(self):
        """Existing values files are the reason the alias exists at all."""
        integration = _integration(
            f"{_P}github.org=gke-labs",
            f"{_P}github.gitRepo=gke-labs/kube-agents",
        )
        self.assertEqual(
            integration,
            {"github": {"org": "gke-labs", "gitRepo": "gke-labs/kube-agents"}},
        )

    def test_what_the_alias_cannot_carry_renders_as_lists(self):
        """A managed or context repository, a second forge, a credentialsRef or
        a per-repository namespace has no spelling in the alias. Folding any of
        them into it would drop the part it cannot say."""
        gitops = _repo(0, forge="github", repository="infra", role="gitops")
        cases = {
            "managed repository": (
                *_forge(0, name="github", namespace="gke-labs"),
                *gitops,
                *_repo(1, forge="github", repository="app", role="managed"),
            ),
            "context repository": (
                *_forge(0, name="github", namespace="gke-labs"),
                *_repo(0, forge="github", repository="runbooks", role="context"),
            ),
            "two forges": (
                *_forge(0, name="github", namespace="gke-labs"),
                *_forge(1, name="github-ssh", host="ssh.github.com"),
                *gitops,
            ),
            "credentialsRef": (
                *_forge(0, name="github", namespace="gke-labs"),
                f"{_P}forges[0].credentialsRef.name=token",
                *gitops,
            ),
            "namespace override": (
                *_forge(0, name="github", namespace="gke-labs"),
                *_repo(0, forge="github", repository="infra", role="gitops",
                       namespace="other-org"),
            ),
        }
        for label, sets in cases.items():
            with self.subTest(declaration=label):
                integration = _integration(*sets)
                self.assertNotIn("github", integration)
                self.assertIn("forges", integration)
                self.assertEqual(integration["forges"][0]["name"], "github")
                self.assertEqual(integration["forges"][0]["provider"], "github")

        integration = _integration(*cases["managed repository"])
        self.assertEqual(
            integration["repositories"],
            [
                {"forge": "github", "repository": "infra", "role": "gitops"},
                {"forge": "github", "repository": "app", "role": "managed"},
            ],
        )
        integration = _integration(*cases["credentialsRef"])
        self.assertEqual(
            integration["forges"][0]["credentialsRef"], {"name": "token"}
        )
        # Whole lists, so a host or a namespace the render drops is caught: a
        # lost override would qualify infra under gke-labs, another repository.
        integration = _integration(*cases["two forges"])
        self.assertEqual(
            integration["forges"],
            [
                {"name": "github", "provider": "github", "namespace": "gke-labs"},
                {"name": "github-ssh", "provider": "github", "host": "ssh.github.com"},
            ],
        )
        integration = _integration(*cases["namespace override"])
        self.assertEqual(
            integration["forges"],
            [{"name": "github", "provider": "github", "namespace": "gke-labs"}],
        )
        self.assertEqual(
            integration["repositories"],
            [
                {"forge": "github", "repository": "infra", "role": "gitops",
                 "namespace": "other-org"},
            ],
        )

    def test_a_host_github_does_not_serve_fails_rather_than_dropping(self):
        """The alias has no host field. Dropping a foreign host would seed
        `https://github.com/group/project` for a repository on gitlab.com --
        the rewrite the provider rules exist to refuse."""
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github", provider="github", host="gitlab.com"),
            *_repo(0, forge="github", repository="group/project", role="gitops"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}forges[0].host", result.stderr)

    def test_a_second_gitops_repository_fails_naming_it(self):
        """The CRD refuses a second gitops repository with a message naming no
        values key, and under `helm upgrade` only after the render; the chart
        refuses it first, as it does every other CRD refusal on the lists."""
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github", namespace="acme"),
            *_repo(0, forge="github", repository="infra", role="gitops"),
            *_repo(1, forge="github", repository="apps", role="gitops"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}repositories[1].role is gitops, but repositories[0] already is", result.stderr)

    def test_a_unicode_look_alike_github_host_fails_rather_than_folding(self):
        """Sprig's `lower` is Unicode, so `İ` (U+0130) lowers to `i`. The
        operator folds ASCII only and refuses `gİthub.com`, so the chart must
        not pass it and then fold it away into the alias as github.com."""
        for host in ("gİthub.com", "GİTHUB.COM", "www.gİthub.com"):
            with self.subTest(host=host):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", host=host, namespace="acme"),
                    *_repo(0, forge="github", repository="infra", role="gitops"),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].host", result.stderr)

    def test_a_namespace_github_refuses_fails_naming_the_forge(self):
        """A single-forge declaration renders as the alias, whose `org` carries
        GitHub's grammar in the CRD. Unchecked, the API server would refuse
        `spec.integration.github.org` -- a key no values file set."""
        for namespace in ("my_org", "my.org", "a" * 40):
            with self.subTest(namespace=namespace):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", namespace=namespace),
                    *_repo(0, forge="github", repository="infra", role="gitops"),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].namespace", result.stderr)

    def test_an_empty_repository_fails_the_render(self):
        """Under `gitops` an empty repository folds into the alias as no
        `gitRepo` at all, and the declaration vanishes without an error."""
        for role in ("gitops", "managed"):
            with self.subTest(role=role):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository="", role=role),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}repositories[0].repository is required", result.stderr)

    def test_a_bare_repository_with_no_namespace_fails_the_render(self):
        """One forge and one gitops repository fold into the alias, so the
        operator would refuse `github.gitRepo`, a key the values file never
        set. A namespace on the entry, or a qualified name, is enough."""
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github"),
            *_repo(0, forge="github", repository="infra", role="gitops"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}repositories[0].repository", result.stderr)
        # The operator drops surrounding slashes and one `.git` before it
        # counts segments, so these are bare names too.
        for bare in ("infra/", "/infra", "infra.git/"):
            with self.subTest(bare=bare):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github"),
                    *_repo(0, forge="github", repository=bare, role="gitops"),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}repositories[0].repository", result.stderr)
        for repo in (
            {"repository": "infra", "namespace": "gke-labs"},
            {"repository": "gke-labs/infra"},
        ):
            with self.subTest(**repo):
                _integration(
                    *_forge(0, name="github"),
                    *_repo(0, forge="github", role="gitops", **repo),
                )
        # An scp remote with one path segment names a host, not a bare name: a
        # namespace would not fix it, so it reaches the operator as the lists
        # and is refused there, on depth, against the entry written.
        integration = _integration(
            *_forge(0, name="github"),
            *_repo(0, forge="github", repository="git@github.com:infra", role="gitops"),
        )
        self.assertNotIn("github", integration)
        self.assertEqual(integration["repositories"][0]["repository"], "git@github.com:infra")
        # So does a GitHub host followed only by `/`: it names no repository.
        for repo in ("github.com/", "www.github.com/", "GitHub.com//"):
            with self.subTest(repo=repo):
                integration = _integration(
                    *_forge(0, name="github"),
                    *_repo(0, forge="github", repository=repo, role="gitops"),
                )
                self.assertNotIn("github", integration)
                self.assertEqual(integration["repositories"][0]["repository"], repo)

    def test_a_declaration_the_alias_would_misname_renders_as_the_lists(self):
        """A repository the operator would refuse for GitHub -- another host, a
        URL or remote missing its owner, a deeper path, an owner GitHub would
        not accept, or a name that is a traversal or a flag -- folded into
        `github.gitRepo` would be refused against that key (a port, which the
        operator accepts, is not folded either); a forge with no
        namespace and no repository would fold into nothing. Each renders as
        the lists."""
        for repo in (
            "https://gitlab.com/group/project",
            "https://github.com/infra",
            "https://github.com.evil.example/gke-labs/infra",
            "gke-labs/infra/extra",
            "-org/infra",
            "org-/infra",
            "a" * 40 + "/infra",
            "gke-labs/-x",
            "gke-labs/..",
            "gke-labs/.",
            "gke-labs/.git",
            "gke-labs/..git",
            "gke-labs/.git.git",
            # GitHub caps a name at 100 characters, and a name that still
            # ends in .git once one is dropped is read by the agent and the
            # broker as the name without it; the operator refuses both.
            "gke-labs/" + "a" * 101,
            "a" * 101,
            "gke-labs/foo.git.git",
            "https://github.com/gke-labs/foo.git.git",
            # The operator accepts a port; the fold does not carry one, so the
            # lists render and the operator reads it as written.
            "https://github.com:443/gke-labs/infra",
            "ssh://git@github.com:gke-labs/infra",
            "file://github.com/gke-labs/infra",
            "https://github.com/gke-labs/infra/tree",
            "https://github.com/gke-labs/.git",
            "git@github.com:gke-labs/.git",
            ".git",
            "a" * 2049,
            "gke-labs//infra",
            "https://evil.example#@github.com/gke-labs/infra",
            "https://evil.example?x=@github.com/gke-labs/infra",
            # The operator refuses any bracket in a URL's userinfo.
            "https://[x@github.com/gke-labs/infra",
            "https://x]@github.com/gke-labs/infra",
            "https://[TOKEN]@github.com/gke-labs/infra",
            # `://` after the host is a scheme separator to the operator, and
            # `git@github.com` is no scheme.
            "git@github.com://gke-labs/infra",
            "github.com://gke-labs/infra",
            "git@github.com:///gke-labs/infra",
            # A host and a separator name no repository; the operator refuses
            # them as that. Without the separator, `github.com` is a name.
            "github.com/",
            "/github.com/",
            "www.github.com/",
            "ssh.github.com/",
            "github.com//",
            "GitHub.com/",
            # The operator refuses whitespace and control characters anywhere
            # in the value, userinfo included.
            "https://a b@github.com/gke-labs/infra",
            "a b@github.com:gke-labs/infra",
            "https://a\tb@github.com/gke-labs/infra",
            "https://a\u00a0b@github.com/gke-labs/infra",
            # A schemeless user must be non-empty and carry no colon; git reads
            # these as local paths, and the operator refuses them.
            "@github.com:gke-labs/infra",
            "@github.com/gke-labs/infra",
            ":x@github.com/gke-labs/infra",
        ):
            with self.subTest(repo=repo[:80]):
                integration = _integration(
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository=repo, role="gitops"),
                )
                self.assertNotIn("github", integration)
                self.assertEqual(integration["repositories"][0]["repository"], repo)
        integration = _integration(*_forge(0, name="github", host="ssh.github.com"))
        self.assertNotIn("github", integration)
        self.assertEqual(integration["forges"][0]["name"], "github")

    def test_a_name_github_accepts_still_folds(self):
        """The tightened fold must not unfold what the operator accepts: a
        leading dot, every GitHub host, scheme and remote spelling, a
        trailing slash, upper-case scheme and host, and an empty
        credentialsRef name included."""
        for repo in (
            "gke-labs/.github",
            "gke-labs/my_repo.v2",
            "infra",
            "https://github.com/gke-labs/infra",
            "https://www.github.com/gke-labs/infra.git",
            "git@github.com:gke-labs/infra",
            "ssh://git@github.com/gke-labs/infra",
            "ssh://git@ssh.github.com/gke-labs/infra.git",
            "git://github.com/gke-labs/infra",
            "https://ssh.github.com/gke-labs/infra",
            "github.com/gke-labs/infra",
            "www.github.com/gke-labs/infra",
            "git@github.com/gke-labs/infra",
            "git@ssh.github.com:gke-labs/infra",
            "https://github.com/gke-labs/infra/",
            "infra/",
            "/infra",
            "/gke-labs/infra",
            "/gke-labs/infra/",
            "HTTPS://GitHub.com/gke-labs/infra",
            "https://x-access-token:ghp_abc@github.com/gke-labs/infra",
            "https://a@b@github.com/gke-labs/infra",
            "https://github.com//gke-labs/infra",
            "//gke-labs/infra",
            "gke-labs/infra//",
            "git@github.com:/gke-labs/infra",
            "github.com//gke-labs/infra",
            "git@github.com//gke-labs/infra",
            "github.com",
            "/github.com",
            "github.com.git/",
            "https://user:p%40ss@github.com/gke-labs/infra",
            # GitHub's longest name, and one .git suffix, which is dropped.
            "gke-labs/" + "a" * 100,
            "a" * 100 + ".git",
            "gke-labs/foo.git",
        ):
            with self.subTest(repo=repo[:80]):
                integration = _integration(
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository=repo, role="gitops"),
                )
                self.assertEqual(integration["github"]["gitRepo"], repo)
        integration = _integration(
            *_forge(0, name="github", namespace="gke-labs"),
            f"{_P}forges[0].credentialsRef.name=",
            *_repo(0, forge="github", repository="infra", role="gitops"),
        )
        self.assertEqual(integration["github"], {"org": "gke-labs", "gitRepo": "infra"})

    def test_an_empty_credentials_name_is_not_rendered(self):
        integration = _integration(
            *_forge(0, name="a", namespace="gke-labs"),
            f"{_P}forges[0].credentialsRef.name=",
            *_forge(1, name="b", namespace="kubernetes"),
        )
        self.assertNotIn("credentialsRef", integration["forges"][0])

    def test_two_forges_with_one_name_fail_the_render(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github", namespace="gke-labs"),
            *_forge(1, name="github", host="ssh.github.com"),
            *_repo(0, forge="github", repository="infra", role="gitops"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f'{_P}forges[1].name "github" is already declared', result.stderr)

    def test_declaring_both_spellings_fails_the_render(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github"),
            f"{_P}github.org=gke-labs",
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("not both", result.stderr)

    def test_a_repository_on_an_undeclared_forge_fails_the_render(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github"),
            *_repo(0, forge="gitlab", repository="group/project", role="gitops"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}repositories[0].forge", result.stderr)

    def test_the_no_repository_sentinel_in_a_list_fails_the_render(self):
        """`None` is the alias's "no repository". In a list it would render as
        the alias for a gitops entry -- silently meaning nothing -- and as a
        repository named None for any other role."""
        for role in ("gitops", "managed"):
            with self.subTest(role=role):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository="None", role=role),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}repositories[0].repository", result.stderr)

    def test_no_forge_declaration_renders_no_integration_key(self):
        """With no forge declared the chart writes none of the three git keys.
        `forges: []` is not the same as no `forges`: CEL's has() counts an
        empty list as set, so an empty list beside `github` is refused as two
        spellings."""
        integration = _integration()
        for key in ("github", "forges", "repositories"):
            self.assertNotIn(key, integration)

    def test_a_base_branch_renders_on_its_repository(self):
        """baseBranch is per repository, on a gitops or a managed one, and
        reaches the CR on the entry that set it and no other."""
        integration = _integration(
            *_forge(0, name="github", namespace="gke-labs"),
            *_repo(0, forge="github", repository="infra", role="gitops",
                   baseBranch="release/2026"),
            *_repo(1, forge="github", repository="app", role="managed",
                   baseBranch="main"),
            *_repo(2, forge="github", repository="tools", role="managed"),
        )
        self.assertEqual(
            [r.get("baseBranch") for r in integration["repositories"]],
            ["release/2026", "main", None],
        )
        self.assertNotIn("baseBranch", integration)

    def test_a_base_branch_keeps_a_foldable_declaration_as_the_lists(self):
        """One GitHub forge and its gitops repository would fold into the
        alias, which has nowhere to put a base; with one set they render as
        the lists."""
        integration = _integration(
            *_forge(0, name="github", namespace="gke-labs"),
            *_repo(0, forge="github", repository="infra", role="gitops",
                   baseBranch="release"),
        )
        self.assertNotIn("github", integration)
        self.assertEqual(
            integration["repositories"],
            [{"forge": "github", "repository": "infra", "role": "gitops",
              "baseBranch": "release"}],
        )

    def test_no_base_branch_renders_no_key(self):
        integration = _integration(
            *_forge(0, name="github", namespace="gke-labs"),
            *_repo(0, forge="github", repository="app", role="managed"),
        )
        self.assertNotIn("baseBranch", integration["repositories"][0])

    def test_a_base_branch_the_schema_refuses_fails_the_render(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="github", namespace="gke-labs"),
            *_repo(0, forge="github", repository="infra", role="gitops",
                   baseBranch="-main"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("baseBranch", result.stderr)

    def test_a_base_branch_takes_one_spelling_per_branch(self):
        """The name, or refs/heads/ and the name, as the CRD and the broker
        read it: a second prefix after refs/heads/, or a leading heads/,
        would be read as another branch, so the render refuses it."""
        for base in ("heads/x", "refs/heads/refs/heads/x", "refs/heads/heads/x"):
            with self.subTest(base=base):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository="infra", role="gitops",
                           baseBranch=base),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("baseBranch", result.stderr)
        for base in ("refs/heads/x", "x", "team/heads/x", "refs/heads/release/heads/x"):
            with self.subTest(base=base):
                integration = _integration(
                    *_forge(0, name="github", namespace="gke-labs"),
                    *_repo(0, forge="github", repository="infra", role="gitops",
                           baseBranch=base),
                )
                self.assertEqual(integration["repositories"][0]["baseBranch"], base)

    def test_an_unregistered_provider_fails_the_render(self):
        """The CRD's enum would reject it at apply; the chart names the values
        key while the administrator is still looking at their values file."""
        result = _render(
            _CR_TEMPLATE, *_forge(0, name="gogs", provider="gogs")
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}forges[0].provider", result.stderr)

    def test_a_bitbucket_cloud_forge_renders_as_the_lists_with_its_identity(self):
        """Bitbucket Cloud is never the alias: it has a credentialsRef, and an
        access token's identity has nowhere else to go."""
        integration = _integration(
            *_forge(0, name="bb", provider="bitbucket", namespace="acme"),
            f"{_P}forges[0].credentialsRef.name=bitbucket-forge-token",
            f"{_P}forges[0].identity=0b3c1f2e-5d6a-4b7c-8d9e-0f1a2b3c4d5e",
            *_repo(0, forge="bb", repository="infra", role="gitops"),
        )
        self.assertNotIn("github", integration)
        self.assertEqual(
            integration["forges"],
            [{
                "name": "bb",
                "provider": "bitbucket",
                "namespace": "acme",
                "credentialsRef": {"name": "bitbucket-forge-token"},
                "identity": "0b3c1f2e-5d6a-4b7c-8d9e-0f1a2b3c4d5e",
            }],
        )

    def test_a_bitbucket_datacenter_forge_renders_with_its_host_and_ca(self):
        integration = _integration(
            *_forge(0, name="bbdc", provider="bitbucket-datacenter",
                    host="bitbucket.example.com", namespace="INFRA"),
            f"{_P}forges[0].credentialsRef.name=bitbucket-dc-token",
            f"{_P}forges[0].caBundleRef.name=bitbucket-dc-ca",
            *_repo(0, forge="bbdc", repository="infra", role="gitops"),
        )
        self.assertEqual(
            integration["forges"],
            [{
                "name": "bbdc",
                "provider": "bitbucket-datacenter",
                "host": "bitbucket.example.com",
                "namespace": "INFRA",
                "credentialsRef": {"name": "bitbucket-dc-token"},
                "caBundleRef": {"name": "bitbucket-dc-ca"},
            }],
        )

    def test_bitbucket_forges_refuse_what_the_operator_refuses(self):
        """Each case names the values key the operator's refusal would not."""
        cloud = ("name=bb", "provider=bitbucket", "credentialsRef.name=t")
        dc = ("name=bb", "provider=bitbucket-datacenter", "host=bb.example.com", "credentialsRef.name=t")
        for label, fields, key in (
            ("cloud at another host", cloud + ("host=bitbucket.example.com",), "host"),
            ("cloud with a CA", cloud + ("caBundleRef.name=ca",), "caBundleRef"),
            ("cloud with a port", cloud + ("port=8443",), "port"),
            ("cloud without a Secret", ("name=bb", "provider=bitbucket"), "forges[0]"),
            ("cloud with an uppercase workspace", cloud + ("namespace=Acme",), "namespace"),
            ("cloud with an identity that is not a UUID", cloud + ("identity=svc-bot",), "identity"),
            ("dc without a host", ("name=bb", "provider=bitbucket-datacenter", "credentialsRef.name=t"), "host"),
            ("dc at bitbucket.org", ("name=bb", "provider=bitbucket-datacenter", "host=bitbucket.org", "credentialsRef.name=t"), "host"),
            ("dc at an Atlassian domain", ("name=bb", "provider=bitbucket-datacenter", "host=acme.atlassian.net", "credentialsRef.name=t"), "host"),
            ("dc with a port", dc + ("port=7990",), "port"),
            ("dc with plain http", dc + ("scheme=http",), "scheme"),
            ("dc without a Secret", ("name=bb", "provider=bitbucket-datacenter", "host=bb.example.com"), "credentialsRef"),
            ("dc with a project key that starts with a digit", dc + ("namespace=1NFRA",), "namespace"),
            ("dc identity with a space", dc + ("identity=svc bot",), "identity"),
            ("dc identity with a dollar", dc + ("identity=svc$x",), "identity"),
            ("a dc host without a provider", ("name=bb", "host=bitbucket.example.com", "credentialsRef.name=t"), "bitbucket-datacenter"),
            ("an identity on gitlab", ("name=gl", "provider=gitlab", "credentialsRef.name=t", "identity=bot"), "identity"),
            ("gitea at bitbucket.org", ("name=g", "provider=gitea", "host=bitbucket.org", "credentialsRef.name=t"), "host"),
            ("gitlab at an Atlassian domain", ("name=g", "provider=gitlab", "host=git.atlassian.com", "credentialsRef.name=t"), "host"),
        ):
            with self.subTest(case=label):
                sets = tuple(f"{_P}forges[0].{f}" for f in fields)
                result = _render(_CR_TEMPLATE, *sets)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0]", result.stderr)
                self.assertIn(key, result.stderr)

    def test_two_bitbucket_cloud_forges_are_one_credential_too_many(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="a", provider="bitbucket"), f"{_P}forges[0].credentialsRef.name=t",
            *_forge(1, name="b", provider="bitbucket"), f"{_P}forges[1].credentialsRef.name=u",
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("bitbucket.org is already served by forges[0]", result.stderr)

    def test_a_gitlab_forge_renders_as_the_lists_with_its_secret(self):
        """GitLab is never the alias: the alias has no provider, host or
        credentialsRef to carry it in."""
        integration = _integration(
            *_forge(0, name="gitlab", provider="gitlab", host="gitlab.example.com",
                    namespace="acme/platform"),
            f"{_P}forges[0].credentialsRef.name=gitlab-token",
            *_repo(0, forge="gitlab", repository="infra", role="gitops"),
            *_repo(1, forge="gitlab", repository="acme/platform/tools/app", role="managed"),
        )
        self.assertNotIn("github", integration)
        self.assertEqual(
            integration["forges"],
            [{"name": "gitlab", "provider": "gitlab", "host": "gitlab.example.com",
              "namespace": "acme/platform", "credentialsRef": {"name": "gitlab-token"}}],
        )
        self.assertEqual(len(integration["repositories"]), 2)

    def test_a_gitlab_forge_renders_its_ca_bundle(self):
        """A self-managed instance behind a private CA names the
        Secret that holds the CA. A forge without one renders no field."""
        integration = _integration(
            *_forge(0, name="gitlab", provider="gitlab", host="gitlab.internal",
                    namespace="platform"),
            f"{_P}forges[0].credentialsRef.name=gitlab-token",
            f"{_P}forges[0].caBundleRef.name=gitlab-forge-ca",
            f"{_P}forges[0].caBundleRef.key=root.pem",
            *_forge(1, name="saas", provider="gitlab", namespace="acme"),
            f"{_P}forges[1].credentialsRef.name=saas-token",
            *_repo(0, forge="gitlab", repository="infra", role="gitops"),
        )
        self.assertEqual(
            {"name": "gitlab-forge-ca", "key": "root.pem"},
            integration["forges"][0]["caBundleRef"],
        )
        self.assertNotIn("caBundleRef", integration["forges"][1])
        integration = _integration(
            *_forge(0, name="gitlab", provider="gitlab", host="gitlab.internal",
                    namespace="platform"),
            f"{_P}forges[0].credentialsRef.name=gitlab-token",
            f"{_P}forges[0].caBundleRef.name=gitlab-forge-ca",
        )
        self.assertEqual({"name": "gitlab-forge-ca"}, integration["forges"][0]["caBundleRef"])

    def test_a_ca_bundle_the_operator_refuses_fails_the_render(self):
        """The same refusals the CRD and the operator make, naming the values
        key: github.com takes no private CA, and the names are Kubernetes names."""
        for fields, expected in (
            ({"provider": "github", "namespace": "gke-labs", "caBundleRef.name": "gh-ca"},
             "caBundleRef is for a self-managed host"),
            ({"provider": "github", "host": "WWW.GitHub.com", "namespace": "gke-labs", "caBundleRef.name": "gh-ca"},
             "caBundleRef is for a self-managed host"),
            ({"provider": "gitlab", "host": "gitlab.internal", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "Bad_Name"}, "caBundleRef.name"),
            ({"provider": "gitlab", "host": "gitlab.internal", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ok", "caBundleRef.key": "no/slash"}, "caBundleRef.key"),
            # The operator's IsConfigMapKey also refuses these.
            ({"provider": "gitlab", "host": "gitlab.internal", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ok", "caBundleRef.key": ".."}, "caBundleRef.key"),
            ({"provider": "gitlab", "host": "gitlab.internal", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ok", "caBundleRef.key": "..ca"}, "caBundleRef.key"),
            # A key with no name would render no caBundleRef at all.
            ({"provider": "gitlab", "host": "gitlab.internal", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.key": "root.pem"}, "caBundleRef needs a name"),
            # Never on gitlab.com, in any spelling, or with no host: a private CA
            # must never vouch for a host the public CAs sign.
            ({"provider": "gitlab", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ca"}, "caBundleRef is for a self-managed host"),
            ({"provider": "gitlab", "host": "gitlab.com", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ca"}, "caBundleRef is for a self-managed host"),
            ({"provider": "gitlab", "host": "WWW.GitLab.com", "namespace": "acme", "credentialsRef.name": "t",
              "caBundleRef.name": "ca"}, "caBundleRef is for a self-managed host"),
        ):
            with self.subTest(expected=expected, fields=fields):
                result = _render(_CR_TEMPLATE, *_forge(0, name="f", **fields))
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].{expected.split()[0]}", result.stderr)
                self.assertIn(expected, result.stderr)

    def test_a_github_enterprise_server_forge_renders_as_the_lists(self):
        """The alias has no host field, so a GitHub forge at a GitHub
        Enterprise Server host renders as the lists, with its host and CA
        bundle, even when the alias could carry everything else."""
        integration = _integration(
            *_forge(0, name="ghe", provider="github", host="ghe.example.com", namespace="acme"),
            *_repo(0, forge="ghe", repository="infra", role="gitops"),
        )
        self.assertNotIn("github", integration)
        self.assertEqual("ghe.example.com", integration["forges"][0]["host"])
        integration = _integration(
            *_forge(0, name="ghe", provider="github", host="ghe.example.com", namespace="acme"),
            f"{_P}forges[0].caBundleRef.name=ghe-ca",
        )
        self.assertEqual({"name": "ghe-ca"}, integration["forges"][0]["caBundleRef"])

    def test_github_hosts_the_operator_refuses_fail_the_render(self):
        """Chart parity with the operator: a host under a domain GitHub
        operates is not a GitHub Enterprise Server, an install serves one
        GitHub host, and one host is one forge's."""
        secret = f"{_P}forges[1].credentialsRef.name=gitlab-token"
        for label, sets, expected in (
            ("api host", _forge(0, name="gh", provider="github", host="api.github.com", namespace="acme"), "forges[0].host"),
            ("ghe.com", _forge(0, name="gh", provider="github", host="acme.ghe.com", namespace="acme"), "forges[0].host"),
            ("content host", _forge(0, name="gh", provider="github", host="raw.githubusercontent.com", namespace="acme"), "forges[0].host"),
            ("gitlab host", _forge(0, name="gh", provider="github", host="gitlab.com", namespace="acme"), "forges[0].host"),
            # A forge with no provider at another host is told to name it first,
            # as the CRD's rule does, not to change a host it did not mean for GitHub.
            ("gitlab host, no provider", _forge(0, name="gl", host="gitlab.com", namespace="acme"),
             "forges[0].provider is required"),
            ("GitHub-operated host, no provider", _forge(0, name="gh", host="acme.ghe.com", namespace="acme"),
             "forges[0].provider is required"),
            ("not a hostname", _forge(0, name="gh", provider="github", host="ghe..example.com", namespace="acme"), "forges[0].host"),
            ("two GitHub hosts", (*_forge(0, name="gh", namespace="acme"),
                                  *_forge(1, name="ghe", provider="github", host="ghe.example.com", namespace="acme")),
             "forges[1].host: this install's GitHub host is already github.com"),
            ("two GHES hosts", (*_forge(0, name="gh", provider="github", host="ghe.example.com", namespace="acme"),
                                *_forge(1, name="ghe", provider="github", host="ghe.other.example", namespace="acme")),
             "forges[1].host: this install's GitHub host is already ghe.example.com"),
            ("unnamed provider", _forge(0, name="gh", host="ghe.example.com", namespace="acme"),
             "forges[0].provider is required"),
            ("one host, two providers", (*_forge(0, name="gh", provider="github", host="git.example.com", namespace="acme"),
                                         *_forge(1, name="gl", provider="gitlab", host="GIT.example.com", namespace="acme"),
                                         secret),
             "forges[1].host: git.example.com is already the host of a github forge"),
            ("two CA bundles", (*_forge(0, name="a", provider="github", host="ghe.example.com", namespace="acme"),
                                f"{_P}forges[0].caBundleRef.name=ca-one",
                                *_forge(1, name="b", provider="github", host="ghe.example.com", namespace="beta"),
                                f"{_P}forges[1].caBundleRef.name=ca-two"),
             "forges[1].host: ghe.example.com already has a CA bundle"),
        ):
            with self.subTest(case=label):
                result = _render(_CR_TEMPLATE, *sets)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}{expected}", result.stderr)
        # Two forges on one GitHub host, in two spellings, are one host.
        integration = _integration(
            *_forge(0, name="a", namespace="acme"),
            *_forge(1, name="b", host="www.github.com", namespace="beta"),
        )
        self.assertEqual(2, len(integration["forges"]))

    def test_a_gitlab_forge_without_a_secret_fails_naming_it(self):
        """The broker would have no token to call GitLab with; the operator
        refuses the forge too, and this says so at `helm template`."""
        result = _render(
            _CR_TEMPLATE,
            *_forge(0, name="gitlab", provider="gitlab", namespace="acme"),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}forges[0]", result.stderr)
        self.assertIn("credentialsRef", result.stderr)

    def test_a_gitlab_forge_refuses_a_github_host_and_a_bad_group(self):
        for label, fields, key in (
            ("github host", {"host": "github.com"}, "host"),
            ("not a hostname", {"host": "gitlab_example"}, "host"),
            ("bad group", {"namespace": "-acme"}, "namespace"),
        ):
            with self.subTest(case=label):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="gitlab", provider="gitlab", **fields),
                    f"{_P}forges[0].credentialsRef.name=gitlab-token",
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].{key}", result.stderr)

    def test_a_gitlab_forge_refuses_what_the_operator_refuses(self):
        """Chart parity with the operator (review round 1): a Secret name the
        API server refuses, any GitHub name as the host, an over-long group
        path, and a second gitlab forge at a host already declared."""
        secret = f"{_P}forges[0].credentialsRef.name=gitlab-token"
        for label, sets, key in (
            ("secret name", (*_forge(0, name="gl", provider="gitlab"),
                             f"{_P}forges[0].credentialsRef.name=Bad_Name"), "credentialsRef.name"),
            # Bot review: the CRD refuses the name on every provider, so the
            # chart has to as well -- not only inside the gitlab branch.
            ("secret name on github", (*_forge(0, name="gh"),
                                       f"{_P}forges[0].credentialsRef.name=Bad_Name"), "credentialsRef.name"),
            ("github api host", (*_forge(0, name="gl", provider="gitlab", host="api.github.com"), secret), "host"),
            ("githubusercontent", (*_forge(0, name="gl", provider="gitlab", host="raw.githubusercontent.com"), secret), "host"),
            ("long group", (*_forge(0, name="gl", provider="gitlab", namespace="a" * 256), secret), "namespace"),
            # Bot review round 4: a dash-edged or empty label passed the
            # chart's regex; the operator's DNS-subdomain check refuses it.
            ("empty label", (*_forge(0, name="gl", provider="gitlab", host="gitlab..example.com"), secret), "host"),
            ("dash-edged label", (*_forge(0, name="gl", provider="gitlab", host="gitlab.x-.com"), secret), "host"),
            # A forge host as the first group segment, and a reserved suffix.
            ("host as group", (*_forge(0, name="gl", provider="gitlab", namespace="gitlab.com"), secret), "namespace"),
            ("host as group prefix", (*_forge(0, name="gl", provider="gitlab", namespace="gitlab.com/acme"), secret), "namespace"),
            ("github host as group", (*_forge(0, name="gl", provider="gitlab", namespace="github.com/acme"), secret), "namespace"),
            ("own host as group", (*_forge(0, name="gl", provider="gitlab", host="gitlab.example.com",
                                          namespace="gitlab.example.com/team"), secret), "namespace"),
            (".git segment", (*_forge(0, name="gl", provider="gitlab", namespace="acme/infra.git"), secret), "namespace"),
            (".atom segment", (*_forge(0, name="gl", provider="gitlab", namespace="acme.atom"), secret), "namespace"),
            ("second forge at a host", (
                *_forge(0, name="gl", provider="gitlab"), secret,
                *_forge(1, name="gl2", provider="gitlab", host="www.gitlab.com"),
                f"{_P}forges[1].credentialsRef.name=gitlab-token-2"), "host"),
        ):
            with self.subTest(case=label):
                result = _render(_CR_TEMPLATE, *sets)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(key, result.stderr)

    def test_the_minter_never_renders_without_a_github_forge(self):
        """A GitLab-only install provisions no GitHub App token minter: the
        minter guard refuses, naming the providers declared."""
        result = _render(
            _MINTER_TEMPLATE,
            *_MINTER,
            *_forge(0, name="gitlab", provider="gitlab"),
            f"{_P}forges[0].credentialsRef.name=gitlab-token",
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("declares no github forge", result.stderr)
        self.assertNotIn("kind: Deployment", result.stdout)

    def test_the_minter_renders_beside_a_gitlab_forge_when_github_is_declared(self):
        result = _render(
            _MINTER_TEMPLATE,
            *_MINTER,
            *_forge(0, name="github", provider="github"),
            *_forge(1, name="gitlab", provider="gitlab"),
            f"{_P}forges[1].credentialsRef.name=gitlab-token",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("name: github-token-minter", result.stdout)

    def test_the_no_repository_sentinel_does_not_collide_with_the_lists(self):
        """`None` means no repository, so it is not a second declaration.

        Reading it as one would make the deprecated key collide with the lists
        that replace it -- blocking the migration for exactly the installs that
        opted out of a GitOps repository.
        """
        integration = _integration(
            f"{_P}github.gitRepo=None",
            *_forge(0, name="github", namespace="gke-labs"),
            *_repo(0, forge="github", repository="kube-agents", role="gitops"),
        )
        self.assertEqual(
            integration.get("github"),
            {"org": "gke-labs", "gitRepo": "kube-agents"},
        )

    def test_the_minter_renders_for_github_and_for_no_declaration(self):
        for label, extra in (
            ("no declaration", ()),
            ("github forge", _forge(0, name="github", provider="github")),
            ("deprecated alias", (f"{_P}github.org=gke-labs",)),
        ):
            with self.subTest(declaration=label):
                result = _render(_MINTER_TEMPLATE, *_MINTER, *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("name: github-token-minter", result.stdout)


# A self-managed Gitea inside the cluster, declared the way an install with
# no external forge declares it: plain http on the Service's own port.
_GITEA_FORGE = {
    "name": "in-cluster-gitea",
    "provider": "gitea",
    "host": "gitea-http.gitea.svc.cluster.local",
    "scheme": "http",
    "port": 3000,
    "namespace": "demo",
    "credentialsRef": {"name": "gitea-token"},
}
_GITEA_REPO = {"forge": "in-cluster-gitea", "repository": "gke-fleet-iac", "role": "gitops"}


def _render_values(template: str, values: dict) -> subprocess.CompletedProcess:
    """Renders from a values file, not --set: a number in a values file reaches
    the template as a float, which is the path a real install takes."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
        yaml.safe_dump(values, handle)
        path = handle.name
    try:
        args = ["helm", "template", "t", str(_CHART), "--show-only", template, "-f", path]
        for value in _HARNESS:
            args += ["--set", value]
        return subprocess.run(args, capture_output=True, text=True)
    finally:
        os.unlink(path)


def _gitea_values(**overrides) -> dict:
    forge = {**_GITEA_FORGE, **overrides}
    forge = {k: v for k, v in forge.items() if v is not None}
    return {"platformAgent": {"integration": {"forges": [forge], "repositories": [_GITEA_REPO]}}}


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartGiteaForgeTest(unittest.TestCase):
    """The schema and the forge helper both have to admit what the CRD admits
    for gitea, or `helm install` installs nothing and names a key the
    administrator wrote correctly."""

    def test_a_gitea_forge_over_http_with_a_port_reaches_the_cr(self):
        result = _render_values(_CR_TEMPLATE, _gitea_values())
        self.assertEqual(result.returncode, 0, result.stderr)
        integration = yaml.safe_load(result.stdout)["spec"]["integration"]
        self.assertNotIn("github", integration)
        self.assertEqual(
            integration["forges"],
            [
                {
                    "name": "in-cluster-gitea",
                    "provider": "gitea",
                    "host": "gitea-http.gitea.svc.cluster.local",
                    "scheme": "http",
                    "port": 3000,
                    "namespace": "demo",
                    "credentialsRef": {"name": "gitea-token"},
                }
            ],
        )
        self.assertEqual(integration["repositories"], [_GITEA_REPO])

    def test_the_minter_refuses_a_gitea_only_install(self):
        values = _gitea_values()
        values["githubMinter"] = {
            "enabled": True, "org": "gke-labs", "repo": "gke-labs/kube-agents",
        }
        result = _render_values(_MINTER_TEMPLATE, values)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("declares no github forge", result.stderr)

    def test_a_gitea_forge_without_a_host_fails_naming_it(self):
        result = _render_values(_CR_TEMPLATE, _gitea_values(host=None))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}forges[0].host is required", result.stderr)

    def test_a_gitea_forge_without_credentials_ref_fails_naming_it(self):
        result = _render_values(_CR_TEMPLATE, _gitea_values(credentialsRef=None))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"{_P}forges[0].credentialsRef.name is required", result.stderr)

    def test_a_gitea_forge_with_reserved_saas_host_fails_naming_it(self):
        for host in (
            "github.com",
            "api.github.com",
            "raw.githubusercontent.com",
            "gitlab.com",
            "sub.gitlab.com",
            "acme.ghe.com",
        ):
            with self.subTest(host=host):
                result = _render_values(_CR_TEMPLATE, _gitea_values(host=host))
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f'{_P}forges[0].host is "{host}"', result.stderr)

    def test_a_gitea_forge_refuses_invalid_host_and_namespace(self):
        for label, overrides, key in (
            ("single label host", {"host": "gitea"}, "host"),
            ("empty label host", {"host": "gitea..local"}, "host"),
            ("http external host", {"host": "gitea.example.com", "scheme": "http"}, "scheme"),
            ("http with caBundleRef", {"caBundleRef": {"name": "gitea-ca"}}, "caBundleRef"),
            ("leading dash namespace", {"namespace": "-demo"}, "namespace"),
            ("long namespace", {"namespace": "a" * 41}, "namespace"),
            ("host as namespace", {"namespace": "gitea-http.gitea.svc.cluster.local"}, "namespace"),
        ):
            with self.subTest(case=label):
                result = _render_values(_CR_TEMPLATE, _gitea_values(**overrides))
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].{key}", result.stderr)

    def test_duplicate_gitea_forge_hosts_fail_naming_it(self):
        for port in (3000, 3001):
            with self.subTest(port=port):
                values = _gitea_values()
                second = {**_GITEA_FORGE, "name": "second-gitea", "port": port}
                values["platformAgent"]["integration"]["forges"].append(second)
                result = _render_values(_CR_TEMPLATE, values)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[1].host", result.stderr)
        with self.subTest(case="gitlab and gitea at same host"):
            values = {
                "platformAgent": {
                    "integration": {
                        "forges": [
                            {
                                "name": "gl",
                                "provider": "gitlab",
                                "host": "forge.corp",
                                "namespace": "acme",
                                "credentialsRef": {"name": "gl-token"},
                            },
                            {
                                "name": "gt",
                                "provider": "gitea",
                                "host": "FORGE.corp",
                                "namespace": "acme",
                                "credentialsRef": {"name": "gt-token"},
                            },
                        ],
                        "repositories": [{"forge": "gl", "repository": "infra", "role": "gitops"}],
                    }
                }
            }
            result = _render_values(_CR_TEMPLATE, values)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(f"{_P}forges[1].host", result.stderr)

    def test_a_repository_naming_only_the_gitea_host_is_not_a_bare_name(self):
        """The host-only test reads the forge's own host. Read against
        GitHub's spellings, `<gitea-host>/` would be called a bare name."""
        values = _gitea_values(namespace=None)
        values["platformAgent"]["integration"]["repositories"] = [
            {"forge": "in-cluster-gitea",
             "repository": "gitea-http.gitea.svc.cluster.local/", "role": "gitops"},
        ]
        result = _render_values(_CR_TEMPLATE, values)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("a bare name", result.stderr)

    def test_scheme_and_port_outside_the_crd_fail_the_schema(self):
        for label, overrides in (
            ("scheme", {"scheme": "ftp"}),
            ("port zero", {"port": 0}),
            ("port too high", {"port": 65536}),
        ):
            with self.subTest(case=label):
                result = _render_values(_CR_TEMPLATE, _gitea_values(**overrides))
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertRegex(result.stderr, r"forges[./]0")

    def test_github_refuses_a_port_and_plain_http(self):
        for field, value in (("port", "3000"), ("scheme", "http")):
            with self.subTest(field=field):
                result = _render(
                    _CR_TEMPLATE,
                    *_forge(0, name="github", namespace="gke-labs", **{field: value}),
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"{_P}forges[0].{field}", result.stderr)

    def test_an_unknown_provider_names_every_registered_one(self):
        result = _render(_CR_TEMPLATE, *_forge(0, name="gogs", provider="gogs"))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(
            f'{_P}forges[0].provider is "gogs"; must be one of github, gitlab, gitea, bitbucket, bitbucket-datacenter, azure-devops',
            result.stderr)

    def test_azure_devops_forges_render_and_validate(self):
        result = _render(
            _CR_TEMPLATE,
            *_forge(
                0,
                name="ado",
                provider="azure-devops",
                namespace="myorg/myproj",
                identity="agent@example.com",
                **{"credentialsRef.name": "ado-token"},
            ),
            *_forge(
                1,
                name="ado-server",
                provider="azure-devops",
                host="ado.example.com",
                namespace="DefaultCollection/myproj",
                **{"credentialsRef.name": "ado-srv-token", "caBundleRef.name": "ado-ca"},
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        bad_cases = (
            ("ado without secret", ("name=ado", "provider=azure-devops", "namespace=myorg"), "credentialsRef"),
            ("ado ca on default host", ("name=ado", "provider=azure-devops", "credentialsRef.name=t", "caBundleRef.name=ca"), "caBundleRef"),
            ("ado ca on dev.azure.com", ("name=ado", "provider=azure-devops", "host=dev.azure.com", "credentialsRef.name=t", "caBundleRef.name=ca"), "caBundleRef"),
            ("ado bad namespace depth", ("name=ado", "provider=azure-devops", "namespace=a/b/c", "credentialsRef.name=t"), "namespace"),
            ("ado .git org namespace", ("name=ado", "provider=azure-devops", "namespace=myorg.git", "credentialsRef.name=t"), ".git"),
            ("ado .git project namespace", ("name=ado", "provider=azure-devops", "namespace=myorg/myproj.git", "credentialsRef.name=t"), ".git"),
            ("ado _git org namespace", ("name=ado", "provider=azure-devops", "namespace=_git", "credentialsRef.name=t"), "_git"),
            ("ado _git project namespace", ("name=ado", "provider=azure-devops", "namespace=myorg/_git", "credentialsRef.name=t"), "_git"),
            ("ado host-prefixed namespace", ("name=ado", "provider=azure-devops", "namespace=dev.azure.com/myproj", "credentialsRef.name=t"), "starts with the forge host"),
            ("ado custom host-prefixed namespace", ("name=ado", "provider=azure-devops", "host=ado.example.com", "namespace=ado.example.com/myproj", "credentialsRef.name=t"), "starts with the forge host"),
            ("ado other forge host namespace", ("name=ado", "provider=azure-devops", "namespace=github.com/myproj", "credentialsRef.name=t"), "starts with the forge host"),
            ("gitlab dev.azure.com namespace", ("name=gl", "provider=gitlab", "namespace=dev.azure.com/grp", "credentialsRef.name=t"), "starts with the forge host"),
            ("gitea at visualstudio.com", ("name=g", "provider=gitea", "host=acme.visualstudio.com", "credentialsRef.name=t"), "host"),
            ("gitea at sub.dev.azure.com", ("name=g", "provider=gitea", "host=sub.dev.azure.com", "credentialsRef.name=t"), "host"),
        )
        for label, args, want in bad_cases:
            with self.subTest(case=label):
                bad = _render(_CR_TEMPLATE, *_forge(0, **dict(a.split("=", 1) for a in args)))
                self.assertNotEqual(bad.returncode, 0, bad.stdout)
                self.assertIn(want, bad.stderr)
        for bad_identity in ("{0f3b2c1d-aaaa-bbbb-cccc-0123456789ab}", "user{1}"):
            with self.subTest(identity=bad_identity):
                bad = _render_values(
                    _CR_TEMPLATE,
                    {
                        "platformAgent": {
                            "integration": {
                                "forges": [{
                                    "name": "ado",
                                    "provider": "azure-devops",
                                    "namespace": "myorg/myproj",
                                    "credentialsRef": {"name": "ado-token"},
                                    "identity": bad_identity,
                                }],
                            },
                        },
                    },
                )
                self.assertNotEqual(bad.returncode, 0, bad.stdout)
                self.assertIn("without braces", bad.stderr)


if __name__ == "__main__":
    unittest.main()
