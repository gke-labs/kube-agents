"""The chart pins the shipped profiles' persona and worker images by the digests
a release recorded (release-digests.yaml, kube-agents.profileImage), and only
under the conditions that make the digest the image the profile asked for.

Renders a copy of the chart with helm, so it needs the binary; skipped without
it. Each case writes its own appVersion and digest file into the copy, because
the repository's chart is main's: no digest file and a placeholder appVersion.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_COMMON_SH = _REPO_ROOT / "scripts" / "release" / "common.sh"
_PROFILES_TEMPLATE = _CHART / "templates" / "profiles.yaml"
_VALUES = _CHART / "values.yaml"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_ENABLE_TSE = ["--set", "profiles.tse.enabled=true"]
_VERSION = "0.54.0"
_PERSONA_DIGEST = "sha256:" + "a" * 64
_WORKER_DIGEST = "sha256:" + "b" * 64
_DEFAULT_PREFIX = "ghcr.io/gke-labs/kube-agents/"
_PIN_ANNOTATION = "kubeagents.x-k8s.io/image-pin"
# Helm 4 (the CI version) renders NOTES.txt on a client dry run without a
# cluster; Helm 3 asks the API server for its version first and fails with this.
_CLUSTER_UNREACHABLE = "cluster unreachable"
_NOTES_NEED_CLUSTER = "this helm needs a cluster to render NOTES.txt (Helm 3); Helm 4 does not"
# The first helm major that needs no cluster for it. Only an older helm may
# skip: on this one or a newer one the failure stays a failure.
_NOTES_WITHOUT_CLUSTER_HELM_MAJOR = 4
_HELM_VERSION_COMMAND = ["helm", "version", "--short"]
_HELM_MAJOR_PATTERN = re.compile(r"^v?(\d+)\.\d+")


_SHIPPED_PROFILE_KEYS = ("tse", "cluster", "fleetAudit", "fleetAuditProject", "helpers", "helpersCluster", "projectPlanner")


def _stamped_images():
    """The images the release stamp records digests for (common.sh)."""
    listed = re.search(r"RELEASE_PROFILE_DIGEST_IMAGES=\(\n(.*?)\n\)", _COMMON_SH.read_text(), re.S).group(1)
    return re.findall(r'"([a-z0-9-]+)"', listed)


def _digest_of(name):
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()


def _digests(app_version=_VERSION, images=None):
    images = {"persona-tse": _PERSONA_DIGEST, "a2a-worker": _WORKER_DIGEST} if images is None else images
    return {"appVersion": app_version, "images": images}


def _helm_major(version):
    """The major of a `helm version --short` line ("v3.21.4+g813176c"), or None
    when it does not read as a version."""
    found = _HELM_MAJOR_PATTERN.match(version.strip())
    return int(found.group(1)) if found else None


def _may_skip_for_a_cluster(version):
    """Whether this helm is old enough to need a cluster for the notes. A
    version that cannot be read is not: the test then runs and fails."""
    major = _helm_major(version)
    return major is not None and major < _NOTES_WITHOUT_CLUSTER_HELM_MAJOR


def _local_helm_version():
    try:
        proc = subprocess.run(_HELM_VERSION_COMMAND, capture_output=True, text=True)
    except OSError:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


_HELM_VERSION = _local_helm_version()


class HelmVersionGateTest(unittest.TestCase):
    def test_only_a_helm_older_than_the_first_that_needs_no_cluster_may_skip(self):
        for version, may_skip in (
            ("v3.21.4+g813176c", True),
            ("v3.14.0", True),
            ("3.18.2\n", True),
            ("v4.2.3", False),
            ("v4.2.3+gabcdef0", False),
            ("v10.0.0", False),
            ("", False),
            ("helm: command failed", False),
            ("version.BuildInfo{Version:\"v3.21.4\"}", False),
        ):
            with self.subTest(version=version):
                self.assertEqual(_may_skip_for_a_cluster(version), may_skip)


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class ProfileImageDigestTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.chart = pathlib.Path(self._tmp.name) / "kube-agents"
        shutil.copytree(_CHART, self.chart)

    def tearDown(self):
        self._tmp.cleanup()

    def _stamp(self, app_version=_VERSION, digests=None):
        chart_yaml = self.chart / "Chart.yaml"
        chart_yaml.write_text(re.sub(r'(?m)^appVersion:.*$', f'appVersion: "{app_version}"', chart_yaml.read_text()))
        if digests is not None:
            (self.chart / "release-digests.yaml").write_text(yaml.safe_dump(digests))

    def _render(self, *extra, check=True):
        cmd = ["helm", "template", "rel", str(self.chart), *_REQUIRED, *_ENABLE_TSE, *extra]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _tse(self, *extra):
        docs = [d for d in yaml.safe_load_all(self._render(*extra).stdout) if d]
        return next(d for d in docs if d.get("kind") == "AgentProfile" and d["metadata"]["name"] == "tse")

    def _images(self, *extra):
        tse = self._tse(*extra)
        return tse["spec"]["persona"]["image"], tse["spec"]["harness"]["image"], tse["metadata"]["annotations"][_PIN_ANNOTATION]

    def test_a_release_chart_pins_both_images_by_tag_and_digest(self):
        self._stamp(digests=_digests())
        persona, worker, pin = self._images()
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:{_VERSION}@{_PERSONA_DIGEST}", persona)
        self.assertEqual(f"{_DEFAULT_PREFIX}a2a-worker:{_VERSION}@{_WORKER_DIGEST}", worker)
        self.assertEqual("persona: pinned by digest; worker: pinned by digest", pin)

    def test_the_global_tag_equal_to_app_version_still_pins(self):
        """What the Terraform example sets on every install: image_tag, stamped
        to the release version."""
        self._stamp(digests=_digests())
        persona, worker, _ = self._images("--set", f"platformAgent.deployment.image.tag={_VERSION}")
        self.assertTrue(persona.endswith(f"@{_PERSONA_DIGEST}"), persona)
        self.assertTrue(worker.endswith(f"@{_WORKER_DIGEST}"), worker)

    def test_no_digest_file_renders_by_tag(self):
        self._stamp(digests=None)
        persona, worker, pin = self._images()
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:{_VERSION}", persona)
        self.assertEqual(f"{_DEFAULT_PREFIX}a2a-worker:{_VERSION}", worker)
        self.assertIn("this chart records no release digests", pin)

    def test_main_chart_renders_by_tag(self):
        """The repository's own chart: no digest file, so nothing changes."""
        proc = subprocess.run(["helm", "template", "rel", str(_CHART), *_REQUIRED, *_ENABLE_TSE], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("@sha256:", "".join(l for l in proc.stdout.splitlines() if "persona-" in l or "a2a-worker" in l))

    def test_an_images_entry_that_is_not_a_map_renders_by_tag(self):
        """A digest file whose `images` is a list pins nothing instead of
        failing the render at its lookup."""
        self._stamp(digests={"appVersion": _VERSION, "images": ["persona-tse", "a2a-worker"]})
        persona, worker, pin = self._images()
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:{_VERSION}", persona)
        self.assertEqual(f"{_DEFAULT_PREFIX}a2a-worker:{_VERSION}", worker)
        self.assertIn("this chart records no release digests", pin)

    def test_digests_for_another_version_are_not_used(self):
        self._stamp(digests=_digests(app_version="0.53.0"))
        persona, _, pin = self._images()
        self.assertNotIn("@", persona)
        self.assertIn("another chart version", pin)

    def test_a_different_global_tag_renders_by_tag(self):
        self._stamp(digests=_digests())
        persona, worker, pin = self._images("--set", "platformAgent.deployment.image.tag=0.53.0")
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:0.53.0", persona)
        self.assertEqual(f"{_DEFAULT_PREFIX}a2a-worker:0.53.0", worker)
        self.assertIn("is not the chart's appVersion", pin)

    def test_a_v_prefixed_tag_renders_by_tag(self):
        """main's Chart.yaml carries a v-prefixed appVersion; a release does not.
        A tag that differs only by the prefix is not the release's tag."""
        self._stamp(digests=_digests())
        persona, _, pin = self._images("--set", f"platformAgent.deployment.image.tag=v{_VERSION}")
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:v{_VERSION}", persona)
        self.assertIn("is not the chart's appVersion", pin)

    def test_a_per_profile_tag_renders_that_image_by_tag(self):
        self._stamp(digests=_digests())
        persona, worker, pin = self._images("--set", f"profiles.tse.persona.image.tag={_VERSION}")
        self.assertEqual(f"{_DEFAULT_PREFIX}persona-tse:{_VERSION}", persona)
        self.assertTrue(worker.endswith(f"@{_WORKER_DIGEST}"), worker)
        self.assertIn("persona: by tag (the profile sets its own image tag)", pin)
        self.assertIn("worker: pinned by digest", pin)

    def test_another_repository_renders_by_tag(self):
        self._stamp(digests=_digests())
        persona, _, pin = self._images("--set", "profiles.tse.persona.image.repository=registry.example.com/own/persona-tse")
        self.assertEqual(f"registry.example.com/own/persona-tse:{_VERSION}", persona)
        self.assertIn("the image repository is not the chart's default", pin)

    def test_a_mirror_keeps_the_digest_and_rewrites_the_repository(self):
        self._stamp(digests=_digests())
        persona, worker, _ = self._images("--set", "global.imageRegistry=mirror.example.com/ka")
        self.assertEqual(f"mirror.example.com/ka/persona-tse:{_VERSION}@{_PERSONA_DIGEST}", persona)
        self.assertEqual(f"mirror.example.com/ka/a2a-worker:{_VERSION}@{_WORKER_DIGEST}", worker)

    def test_a_mirror_can_opt_out_of_the_digest(self):
        self._stamp(digests=_digests())
        persona, _, pin = self._images(
            "--set", "global.imageRegistry=mirror.example.com/ka",
            "--set", "global.imageRegistryKeepsDigest=false",
        )
        self.assertEqual(f"mirror.example.com/ka/persona-tse:{_VERSION}", persona)
        self.assertIn("global.imageRegistryKeepsDigest is false", pin)

    def test_an_image_with_no_recorded_digest_renders_by_tag(self):
        self._stamp(digests=_digests(images={"a2a-worker": _WORKER_DIGEST}))
        persona, worker, pin = self._images()
        self.assertNotIn("@", persona)
        self.assertTrue(worker.endswith(f"@{_WORKER_DIGEST}"), worker)
        self.assertIn("no digest is recorded for persona-tse", pin)

    def test_a_malformed_recorded_digest_is_not_rendered(self):
        self._stamp(digests=_digests(images={"persona-tse": "sha256:short", "a2a-worker": "latest"}))
        persona, worker, _ = self._images()
        self.assertNotIn("@", persona)
        self.assertNotIn("@", worker)

    def test_values_cannot_supply_a_digest(self):
        """Only the chart file names a digest: a value of that name, at the top
        level or on the image, is refused by the schema or has no effect."""
        self._stamp(digests=None)
        for extra in (
            ["--set", f"profiles.tse.persona.image.digest={_PERSONA_DIGEST}"],
            ["--set-json", '{"releaseDigests":{"appVersion":"%s","images":{"persona-tse":"%s"}}}' % (_VERSION, _PERSONA_DIGEST)],
        ):
            with self.subTest(extra=extra):
                proc = self._render(*extra, check=False)
                rendered = proc.stdout if proc.returncode == 0 else ""
                self.assertNotIn(_PERSONA_DIGEST, rendered)

    def _install_notes(self, *extra):
        """A client dry-run install, which prints the notes `helm template` never
        renders. No kubeconfig is handed over, and a helm old enough to still
        want a cluster for it skips the test."""
        proc = subprocess.run(
            ["helm", "install", "--dry-run=client", "rel", str(self.chart), *_REQUIRED, *_ENABLE_TSE, *extra],
            capture_output=True, text=True, env={**os.environ, "KUBECONFIG": os.devnull},
        )
        if proc.returncode != 0 and _CLUSTER_UNREACHABLE in proc.stderr and _may_skip_for_a_cluster(_HELM_VERSION):
            self.skipTest(_NOTES_NEED_CLUSTER)
        return proc

    def test_the_install_notes_say_whether_the_images_are_pinned(self):
        self._stamp(digests=_digests())
        pinned = self._install_notes()
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertIn("render by the digests this", pinned.stdout)
        self.assertIn(_PIN_ANNOTATION.replace(".", "\\."), pinned.stdout)
        for extra, reason in (
            (["--set", "platformAgent.deployment.image.tag=0.53.0"], "the image tag 0.53.0 is not the chart's appVersion"),
            (["--set", "global.imageRegistry=mirror.example.com/ka", "--set", "global.imageRegistryKeepsDigest=false"],
             "global.imageRegistryKeepsDigest is false"),
        ):
            with self.subTest(extra=extra):
                other = self._install_notes(*extra)
                self.assertEqual(other.returncode, 0, other.stderr)
                notes = " ".join(other.stdout.split())
                self.assertIn("render by tag, not by the digests this release recorded", notes)
                self.assertIn(reason, notes)
        self._stamp(digests=_digests(app_version="0.53.0"))
        stale = self._install_notes()
        self.assertEqual(stale.returncode, 0, stale.stderr)
        self.assertIn("the recorded digests are for another chart version", " ".join(stale.stdout.split()))


    def test_the_install_notes_say_nothing_of_digests_for_a_non_map_images_entry(self):
        """The notes' digest notice follows the helper: an `images` that is not a
        map records no digests, so the notes claim none were recorded."""
        self._stamp(digests={"appVersion": _VERSION, "images": ["persona-tse", "a2a-worker"]})
        notes = self._install_notes()
        self.assertEqual(notes.returncode, 0, notes.stderr)
        self.assertNotIn("digests this release recorded", " ".join(notes.stdout.split()))
        self.assertNotIn("render by the digests this", notes.stdout)

    def test_every_shipped_profile_pins_each_image_by_its_own_digest(self):
        names = _stamped_images()
        self._stamp(digests=_digests(images={n: _digest_of(n) for n in names}))
        enable = [a for k in _SHIPPED_PROFILE_KEYS for a in ("--set", f"profiles.{k}.enabled=true")]
        docs = [d for d in yaml.safe_load_all(self._render(*enable).stdout) if d]
        profiles = [d for d in docs if d.get("kind") == "AgentProfile"]
        self.assertEqual(len(_SHIPPED_PROFILE_KEYS), len(profiles), [p["metadata"]["name"] for p in profiles])
        for profile in profiles:
            for role in ("persona", "harness"):
                ref = profile["spec"][role]["image"]
                with self.subTest(profile=profile["metadata"]["name"], role=role):
                    repo, _, digest = ref.partition("@")
                    name = repo.rsplit("/", 1)[1].split(":")[0]
                    self.assertTrue(repo.startswith(_DEFAULT_PREFIX), ref)
                    self.assertEqual(_digest_of(name), digest, ref)

    def test_the_opt_out_without_a_mirror_still_pins(self):
        self._stamp(digests=_digests())
        persona, worker, pin = self._images("--set", "global.imageRegistryKeepsDigest=false")
        self.assertTrue(persona.endswith("@" + _PERSONA_DIGEST), persona)
        self.assertTrue(worker.endswith("@" + _WORKER_DIGEST), worker)
        self.assertEqual("persona: pinned by digest; worker: pinned by digest", pin)


class ProfileDigestImageListTest(unittest.TestCase):
    """The release stamps a digest for exactly the images the shipped profiles
    run: the persona of each and the worker; tools images are not pinned."""

    def test_the_stamp_list_is_the_shipped_profiles_images(self):
        stamped = set(_stamped_images())
        values = yaml.safe_load(_VALUES.read_text())["profiles"]
        shipped = {"a2a-worker"}
        for key in _SHIPPED_PROFILE_KEYS:
            if key == "projectPlanner":
                continue  # its persona default lives in its template defaults, below
            repo = values[key]["persona"]["image"]["repository"]
            self.assertTrue(repo.startswith(_DEFAULT_PREFIX), repo)
            shipped.add(repo[len(_DEFAULT_PREFIX):])
        # The project planner's persona default lives in its template defaults.
        shipped.update(re.findall(r"ghcr\.io/gke-labs/kube-agents/(persona-project-planner)\b", _PROFILES_TEMPLATE.read_text()))
        self.assertEqual(shipped, stamped)


if __name__ == "__main__":
    unittest.main()
