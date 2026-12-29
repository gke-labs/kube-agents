"""No build of a persona or plugin image answers its upgrade from a layer cache.

Each of those Dockerfiles upgrades the base's Debian packages in one RUN whose
text never changes (hack/check-image-inventory.sh holds it byte for byte) on a
base pinned by digest. A layer cache is keyed on exactly those two things, so
a build that reads one runs the upgrade once and returns that day's packages
from then on, while the Dockerfile says it upgrades.

The release and the presubmit build these images in three places, each on a
builder that starts empty and names no cache:

- .github/workflows/docker-publish-ghcr.yml, one docker/build-push-action step
  per image, with no `cache-from` and no `cache-to`;
- .github/workflows/docker-publish-gcp.yml, `gcloud builds submit --tag` per
  plugin image, which is a plain `docker build` on a new Cloud Build worker;
- deploy/docker/cloudbuild-ci.yaml, the `agent-plugins` and `a2a` steps, plain
  `docker build` on a new Cloud Build worker.

Within one run the images share the builder, so the layer is built once and
the six images hold the same one; that is the same day's archive, and wanted.
The plugin installers' docker build runs on a user's own daemon, which keeps
layers, and agentplugins/lib/tests/test_plugin_image.py holds its `--no-cache`.

These tests fail when one of those builds gains a cache, and each reader also
runs against a changed copy that has one, so a reader that finds no build
cannot pass.

The set of images is read from the tree (a2a/Dockerfile.persona-* and
agentplugins/*/Dockerfile), so a new Dockerfile of either kind fails here
until each of those places builds it, and the failure names the place.
"""

from __future__ import annotations

import copy
import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_GHCR_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-publish-ghcr.yml"
_GCP_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-publish-gcp.yml"
_CLOUDBUILD = _REPO_ROOT / "deploy" / "docker" / "cloudbuild-ci.yaml"

_PERSONA_DOCKERFILE_PREFIX = "a2a/Dockerfile.persona-"
_PLUGIN_CONTEXT_PREFIX = "agentplugins/"
_BUILD_PUSH_ACTION = "docker/build-push-action@"
# The build-push-action inputs that read or write a layer cache.
_CACHE_INPUTS = ("cache-from", "cache-to")
# The same for a `docker build` command line, and the word any other spelling
# of one (a kaniko cache, a registry cache ref) would carry.
_CACHE_WORD = "cache"
# What `--no-cache` is: the one spelling of the word that turns a cache off.
_NO_CACHE_FLAG = "--no-cache"
_SUBMIT_TAG_FLAG = "--tag="
_SUBMIT_CONFIG_FLAG = "--config"
_CLOUDBUILD_STEP_IDS = ("agent-plugins", "a2a")
# The images, read from the tree: a2a/Dockerfile.persona-<name> and
# agentplugins/<name>/Dockerfile. Each persona Dockerfile has a
# <Dockerfile>.dockerignore beside it, which the glob also matches.
_DOCKERIGNORE_SUFFIX = ".dockerignore"
_PERSONA_DOCKERFILES = sorted(
    path.relative_to(_REPO_ROOT).as_posix()
    for path in (_REPO_ROOT / "a2a").glob("Dockerfile.persona-*")
    if path.suffix != _DOCKERIGNORE_SUFFIX
)
_PLUGIN_CONTEXTS = sorted(
    path.parent.relative_to(_REPO_ROOT).as_posix()
    for path in (_REPO_ROOT / "agentplugins").glob("*/Dockerfile")
)
_GHCR_NAME = ".github/workflows/docker-publish-ghcr.yml"
_GCP_NAME = ".github/workflows/docker-publish-gcp.yml"
_CLOUDBUILD_NAME = "deploy/docker/cloudbuild-ci.yaml"


def _ghcr_steps(workflow: dict) -> list[dict]:
    """The build-push-action steps that build a persona or a plugin image."""
    found = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if not str(step.get("uses", "")).startswith(_BUILD_PUSH_ACTION):
                continue
            inputs = step.get("with", {})
            if str(inputs.get("file", "")).startswith(
                _PERSONA_DOCKERFILE_PREFIX
            ) or str(inputs.get("context", "")).startswith(_PLUGIN_CONTEXT_PREFIX):
                found.append(step)
    return found


def _ghcr_cached(workflow: dict) -> list[str]:
    return [
        step["name"]
        for step in _ghcr_steps(workflow)
        if any(key in step.get("with", {}) for key in _CACHE_INPUTS)
    ]


def _gcp_submits(workflow: dict) -> list[str]:
    """The `run` text of each step that submits a plugin directory to Cloud Build."""
    return [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if f"cloud_build_submit.sh {_PLUGIN_CONTEXT_PREFIX}" in str(step.get("run", ""))
    ]


def _gcp_cached(workflow: dict) -> list[str]:
    return [
        run
        for run in _gcp_submits(workflow)
        if _SUBMIT_TAG_FLAG not in run
        or _SUBMIT_CONFIG_FLAG in run
        or _CACHE_WORD in run
    ]


def _cloudbuild_scripts(config: dict) -> dict[str, str]:
    """The shell text of the steps that build the plugin and the persona images."""
    return {
        step["id"]: "\n".join(str(arg) for arg in step.get("args", []))
        for step in config["steps"]
        if step.get("id") in _CLOUDBUILD_STEP_IDS
    }


def _commands(script: str) -> str:
    """The script without its comment lines, which may say `cache` freely."""
    return "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )


def _cloudbuild_cached(config: dict) -> list[str]:
    return [
        step_id
        for step_id, script in _cloudbuild_scripts(config).items()
        if _CACHE_WORD in _commands(script).replace(_NO_CACHE_FLAG, "")
    ]


class UpgradeLayerNotCachedTest(unittest.TestCase):
    def setUp(self):
        self.ghcr = yaml.safe_load(_GHCR_WORKFLOW.read_text())
        self.gcp = yaml.safe_load(_GCP_WORKFLOW.read_text())
        self.cloudbuild = yaml.safe_load(_CLOUDBUILD.read_text())

    def test_the_tree_holds_persona_and_plugin_dockerfiles(self):
        # The globs the other tests read their set from: one that matched
        # nothing would leave them with nothing to hold.
        self.assertTrue(_PERSONA_DOCKERFILES, "no a2a/Dockerfile.persona-* was found")
        self.assertTrue(_PLUGIN_CONTEXTS, "no agentplugins/*/Dockerfile was found")

    def test_the_release_builds_every_image_and_none_with_a_cache(self):
        steps = _ghcr_steps(self.ghcr)
        files = sorted(
            s["with"]["file"]
            for s in steps
            if str(s["with"].get("file", "")).startswith(_PERSONA_DOCKERFILE_PREFIX)
        )
        contexts = sorted(
            s["with"]["context"]
            for s in steps
            if str(s["with"].get("context", "")).startswith(_PLUGIN_CONTEXT_PREFIX)
        )
        self.assertEqual(
            files,
            _PERSONA_DOCKERFILES,
            f"each a2a/Dockerfile.persona-* needs one docker/build-push-action step in "
            f"{_GHCR_NAME} with `file:` set to it, and no cache-from or cache-to",
        )
        self.assertEqual(
            contexts,
            _PLUGIN_CONTEXTS,
            f"each agentplugins/<name>/Dockerfile needs one docker/build-push-action step in "
            f"{_GHCR_NAME} with `context: agentplugins/<name>`, and no cache-from or cache-to",
        )
        self.assertEqual(_ghcr_cached(self.ghcr), [])

    def test_a_release_step_given_a_cache_is_found(self):
        for key in _CACHE_INPUTS:
            for index in range(len(_ghcr_steps(self.ghcr))):
                with self.subTest(key=key, index=index):
                    changed = copy.deepcopy(self.ghcr)
                    step = _ghcr_steps(changed)[index]
                    step["with"][key] = "type=gha"
                    self.assertEqual(_ghcr_cached(changed), [step["name"]])

    def test_the_gcp_publish_submits_each_plugin_as_a_plain_tag_build(self):
        submits = _gcp_submits(self.gcp)
        for context in _PLUGIN_CONTEXTS:
            with self.subTest(plugin=context):
                self.assertEqual(
                    sum(f"cloud_build_submit.sh {context} " in run for run in submits),
                    1,
                    f"{context}/Dockerfile needs one step in {_GCP_NAME} that runs "
                    f"`cloud_build_submit.sh {context} --tag=...`",
                )
        self.assertEqual(len(submits), len(_PLUGIN_CONTEXTS), submits)
        self.assertEqual(_gcp_cached(self.gcp), [])

    def test_a_gcp_submit_given_a_config_or_a_cache_is_found(self):
        for old, new in (
            (_SUBMIT_TAG_FLAG, "--config=cloudbuild.yaml --substitutions=_IMAGE="),
            (_SUBMIT_TAG_FLAG, "--no-cache=false " + _SUBMIT_TAG_FLAG),
        ):
            with self.subTest(new=new):
                changed = copy.deepcopy(self.gcp)
                for job in changed["jobs"].values():
                    for step in job.get("steps", []):
                        if f"cloud_build_submit.sh {_PLUGIN_CONTEXT_PREFIX}" in str(
                            step.get("run", "")
                        ):
                            step["run"] = step["run"].replace(old, new)
                self.assertEqual(len(_gcp_cached(changed)), len(_PLUGIN_CONTEXTS))

    def test_the_presubmit_builds_them_in_two_steps_and_neither_names_a_cache(self):
        scripts = _cloudbuild_scripts(self.cloudbuild)
        self.assertEqual(sorted(scripts), sorted(_CLOUDBUILD_STEP_IDS))
        self.assertIn(
            f"{_PLUGIN_CONTEXT_PREFIX}$$plugin/Dockerfile", scripts["agent-plugins"]
        )
        for context in _PLUGIN_CONTEXTS:
            plugin = context.removeprefix(_PLUGIN_CONTEXT_PREFIX)
            with self.subTest(plugin=plugin):
                self.assertIn(
                    f'"{plugin}:$_',
                    scripts["agent-plugins"],
                    f'{context}/Dockerfile needs a `"{plugin}:$_<NAME>_URI"` entry in the '
                    f"`for spec in` list of the agent-plugins step in {_CLOUDBUILD_NAME}",
                )
        for dockerfile in _PERSONA_DOCKERFILES:
            suffix = dockerfile.removeprefix("a2a/Dockerfile.")
            with self.subTest(persona=suffix):
                self.assertIn(
                    f"build_and_push {suffix} ",
                    scripts["a2a"],
                    f"{dockerfile} needs a `build_and_push {suffix} <URI> <context>` line "
                    f"in the a2a step of {_CLOUDBUILD_NAME}",
                )
        self.assertEqual(_cloudbuild_cached(self.cloudbuild), [])

    def test_a_presubmit_step_given_a_cache_is_found(self):
        for step_id in _CLOUDBUILD_STEP_IDS:
            with self.subTest(step=step_id):
                changed = copy.deepcopy(self.cloudbuild)
                for step in changed["steps"]:
                    if step.get("id") == step_id:
                        step["args"][-1] = step["args"][-1].replace(
                            "docker build ",
                            'docker build --cache-from "$_CACHE_IMAGE" ',
                            1,
                        )
                self.assertEqual(_cloudbuild_cached(changed), [step_id])

    def test_no_cache_on_a_presubmit_step_is_not_a_cache(self):
        changed = copy.deepcopy(self.cloudbuild)
        for step in changed["steps"]:
            if step.get("id") in _CLOUDBUILD_STEP_IDS:
                step["args"][-1] = step["args"][-1].replace(
                    "docker build ", f"docker build {_NO_CACHE_FLAG} ", 1
                )
        self.assertEqual(_cloudbuild_cached(changed), [])


if __name__ == "__main__":
    unittest.main()
