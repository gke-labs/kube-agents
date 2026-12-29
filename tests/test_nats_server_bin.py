"""hack/nats-server-bin.sh takes the nats-server binary out of a pinned image
without a container runtime, checking every blob against its digest (#8350).

The script reads the registry through `crane`; here a fake crane on PATH
serves a synthetic image (an index, two platform manifests, layers) from a
directory, so each refusal is exercised offline: a reference without a
digest, a blob whose bytes don't match its digest, a later layer deleting the
binary, and an image with no binary or no matching platform. The --matrix
mode is checked against the real tree.
"""
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = _REPO_ROOT / "hack" / "nats-server-bin.sh"

_INDEX = "application/vnd.oci.image.index.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"

_FAKE_CRANE = """#!/usr/bin/env bash
# crane manifest|blob <repo>@<digest>: the blob named by its digest's hex.
echo "$*" >> "$FAKE_REGISTRY/calls"
ref="$2"
hex="${ref##*@sha256:}"
[ -f "$FAKE_REGISTRY/$hex" ] || { echo "MANIFEST_UNKNOWN: $ref" >&2; exit 1; }
cat "$FAKE_REGISTRY/$hex"
"""


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _layer(files: dict, links=None) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return gzip.compress(raw.getvalue(), mtime=0)


class Registry:
    """A directory of blobs by digest, and the image built in it."""

    def __init__(self, root: pathlib.Path):
        self.root = root
        root.mkdir()

    def put(self, data: bytes) -> str:
        digest = _digest(data)
        (self.root / digest.split(":", 1)[1]).write_bytes(data)
        return digest

    def image(self, layers: list, platforms=("amd64", "arm64"), index_media_type=True) -> str:
        """An index whose platform manifests each list layers; returns the
        index digest."""
        entries = []
        for arch in platforms:
            manifest = {
                "schemaVersion": 2,
                "mediaType": _MANIFEST,
                "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": self.put(b"{}"), "size": 2},
                "layers": [{"mediaType": _LAYER, "digest": self.put(layer), "size": len(layer)} for layer in layers],
            }
            data = json.dumps(manifest).encode()
            entries.append({"mediaType": _MANIFEST, "digest": self.put(data), "size": len(data), "platform": {"os": "linux", "architecture": arch}})
        index = {"schemaVersion": 2, "manifests": entries}
        if index_media_type:
            index["mediaType"] = _INDEX
        return self.put(json.dumps(index).encode())

    def calls(self) -> list:
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []


_BINARY = b"#!/bin/sh\necho 'nats-server: v2.10.29'\n"
_BASE = _layer({"etc/os-release": b"alpine\n"})
_WITH_BINARY = _layer({"usr/local/bin/nats-server": _BINARY, "usr/local/bin/docker-entrypoint.sh": b"#!/bin/sh\n"})


class NatsServerBinTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.registry = Registry(self.tmp / "registry")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        crane = bindir / "crane"
        crane.write_text(_FAKE_CRANE)
        crane.chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            FAKE_REGISTRY=str(self.registry.root),
            NATS_SERVER_BIN_CACHE=str(self.tmp / "cache"),
            NATS_SERVER_BIN_PLATFORM="linux/amd64",
            NATS_SERVER_BIN_RETRY_PAUSE="0",
            TMPDIR=str(self.tmp),
        )
        self.env.pop("NATS_SERVER_BIN_REGISTRY", None)

    def run_script(self, *args, **env):
        return subprocess.run(["bash", str(_SCRIPT), *args], check=False, capture_output=True, text=True, env=dict(self.env, **env))

    def test_a_pinned_image_yields_its_binary_and_a_second_call_reads_the_cache(self):
        digest = self.registry.image([_BASE, _WITH_BINARY])
        result = self.run_script(f"nats:2.10.29-alpine@{digest}")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = pathlib.Path(result.stdout.strip())
        self.assertEqual(path.read_bytes(), _BINARY)
        self.assertTrue(os.access(path, os.X_OK))
        self.assertIn(digest.split(":", 1)[1], str(path))
        # The bare name reads Docker Hub's library repository.
        self.assertTrue(all(" docker.io/library/nats@sha256:" in f" {c}" for c in self.registry.calls()), self.registry.calls())
        fetched = len(self.registry.calls())
        again = self.run_script(f"nats:2.10.29-alpine@{digest}")
        self.assertEqual(again.stdout, result.stdout)
        self.assertEqual(len(self.registry.calls()), fetched, "a cached binary was fetched again")
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith("nats-server-bin.")], [], "work directory left behind")

    def test_the_registry_override_reads_docker_hub_images_through_the_mirror(self):
        digest = self.registry.image([_WITH_BINARY])
        result = self.run_script(f"docker.io/library/nats:2.10.29-alpine@{digest}", NATS_SERVER_BIN_REGISTRY="mirror.example")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.registry.calls())
        self.assertTrue(all("mirror.example/library/nats@sha256:" in c for c in self.registry.calls()), self.registry.calls())

    def test_a_reference_without_a_digest_is_refused_before_any_fetch(self):
        for ref in ("nats:2.10.29-alpine", "nats@sha256:abc", "nats:2.10.29-alpine@md5:" + "0" * 32):
            with self.subTest(ref=ref):
                result = self.run_script(ref)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("is not pinned by a sha256 digest", result.stderr)
        self.assertEqual(self.registry.calls(), [])

    def _tamper(self, digest: str):
        path = self.registry.root / digest.split(":", 1)[1]
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(bytes(data))

    def test_a_blob_whose_bytes_do_not_match_its_digest_is_refused(self):
        digest = self.registry.image([_BASE, _WITH_BINARY])
        index = json.loads((self.registry.root / digest.split(":", 1)[1]).read_bytes())
        manifest_digest = next(m["digest"] for m in index["manifests"] if m["platform"]["architecture"] == "amd64")
        manifest = json.loads((self.registry.root / manifest_digest.split(":", 1)[1]).read_bytes())
        layer_digest = manifest["layers"][-1]["digest"]
        for name, blob in (("the index", digest), ("the platform manifest", manifest_digest), ("the layer", layer_digest)):
            with self.subTest(blob=name):
                self._tamper(blob)
                result = self.run_script(f"nats:2.10.29-alpine@{digest}")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"want {blob}", result.stderr)
                self.assertFalse((self.tmp / "cache").exists() and list((self.tmp / "cache").rglob("nats-server")), "a refused binary was cached")
                self._tamper(blob)  # flip it back

    def test_a_later_layer_deleting_the_binary_is_refused(self):
        whiteout = _layer({"usr/local/bin/.wh.nats-server": b""})
        result = self.run_script(f"nats:x@{self.registry.image([_WITH_BINARY, whiteout])}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deletes /usr/local/bin/nats-server", result.stderr)

    def test_a_later_layer_clearing_the_directory_or_a_parent_is_refused(self):
        for whiteout in (
            "usr/local/bin/.wh..wh..opq",
            "usr/local/.wh..wh..opq",
            "usr/.wh..wh..opq",
            ".wh..wh..opq",
            "usr/local/.wh.bin",
            "usr/.wh.local",
        ):
            with self.subTest(whiteout=whiteout):
                result = self.run_script(f"nats:x@{self.registry.image([_WITH_BINARY, _layer({whiteout: b''})])}")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("deletes /usr/local/bin/nats-server", result.stderr)

    def test_an_opaque_whiteout_beside_the_recreated_binary_is_taken(self):
        newer = b"\x7fELF newer nats-server\n"
        for whiteout in ("usr/local/bin/.wh..wh..opq", "usr/.wh..wh..opq"):
            with self.subTest(whiteout=whiteout):
                recreated = _layer({whiteout: b"", "usr/local/bin/nats-server": newer})
                result = self.run_script(f"nats:x@{self.registry.image([_WITH_BINARY, recreated])}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(pathlib.Path(result.stdout.strip()).read_bytes(), newer)

    def test_a_link_in_place_of_the_binary_is_refused(self):
        linked = _layer({}, links={"usr/local/bin/nats-server": "/bin/sh"})
        result = self.run_script(f"nats:x@{self.registry.image([linked])}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not a regular file", result.stderr)

    def test_an_index_without_its_optional_media_type_is_read_as_an_index(self):
        result = self.run_script(f"nats:x@{self.registry.image([_WITH_BINARY], index_media_type=False)}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pathlib.Path(result.stdout.strip()).read_bytes(), _BINARY)

    def test_a_cached_binary_that_changed_is_fetched_again(self):
        digest = self.registry.image([_WITH_BINARY])
        path = pathlib.Path(self.run_script(f"nats:x@{digest}").stdout.strip())
        path.write_bytes(b"#!/bin/sh\necho tampered\n")
        fetched = len(self.registry.calls())
        result = self.run_script(f"nats:x@{digest}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("changed; fetching it again", result.stderr)
        self.assertEqual(path.read_bytes(), _BINARY)
        self.assertGreater(len(self.registry.calls()), fetched)

    def test_the_last_layer_carrying_the_binary_wins(self):
        newer = b"#!/bin/sh\necho 'nats-server: v2.10.30'\n"
        digest = self.registry.image([_WITH_BINARY, _layer({"usr/local/bin/nats-server": newer})])
        result = self.run_script(f"nats:x@{digest}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pathlib.Path(result.stdout.strip()).read_bytes(), newer)

    def test_an_image_without_the_binary_or_the_platform_is_refused(self):
        result = self.run_script(f"nats:x@{self.registry.image([_BASE])}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("carries /usr/local/bin/nats-server", result.stderr)
        result = self.run_script(f"nats:x@{self.registry.image([_WITH_BINARY], platforms=('arm64',))}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lists no linux/amd64 image", result.stderr)

    def test_a_hop_at_the_pin_digest_is_left_out_of_the_matrix(self):
        """The same binary twice would only run the same job twice."""
        root = self.tmp / "tree"
        (root / "hack").mkdir(parents=True)
        shutil.copy(_SCRIPT, root / "hack" / _SCRIPT.name)
        manifests = root / "k8s-operator/internal/controller/platformagent_a2a_manifests.go"
        manifests.parent.mkdir(parents=True)
        d_pin, d_hop = "sha256:" + "1" * 64, "sha256:" + "2" * 64
        manifests.write_text(f'package controller\n\nconst (\n\tdefaultA2ANATSImage = "nats:2.11.17-alpine@{d_pin}"\n)\n')
        hop = {"repository": "docker.io/library/nats", "override": "A2A_NATS_HOP_IMAGES"}
        (root / "images.json").write_text(json.dumps({"images": [
            dict(hop, name="nats-hop-2-11-17", tag=f"2.11.17-alpine@{d_pin}"),
            dict(hop, name="nats-hop-2-12-15", tag=f"2.12.15-alpine@{d_hop}"),
        ]}))
        result = subprocess.run(["bash", str(root / "hack" / _SCRIPT.name), "--matrix"], check=False, capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(r["label"], r["digest"]) for r in json.loads(result.stdout)], [("pin", d_pin), ("hop 2.12.15", d_hop)])

    def test_the_matrix_is_the_pin_and_every_hop_in_the_tree(self):
        result = self.run_script("--matrix")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        manifests = (_REPO_ROOT / "k8s-operator/internal/controller/platformagent_a2a_manifests.go").read_text()
        pin = re.search(r'defaultA2ANATSImage\s*=\s*"([^"]+)"', manifests).group(1)
        inventory = json.loads((_REPO_ROOT / "images.json").read_text())
        hops = [f"{i['repository']}:{i['tag']}" for i in inventory["images"] if i.get("override") == "A2A_NATS_HOP_IMAGES"]
        hops = [h for h in hops if h.split("@")[1] != pin.split("@")[1]]
        self.assertEqual([r["ref"] for r in rows], [pin, *hops])
        self.assertEqual(rows[0]["label"], "pin")
        for row in rows:
            with self.subTest(ref=row["ref"]):
                tag = row["ref"].split("@")[0].rsplit(":", 1)[1]
                self.assertTrue(tag.startswith(row["version"] + "-") or tag == row["version"], row)
                self.assertEqual(row["digest"], row["ref"].split("@")[1])
                if row["label"] != "pin":
                    self.assertEqual(row["label"], f"hop {row['version']}")
        self.assertEqual(self.registry.calls(), [], "--matrix fetched something")


if __name__ == "__main__":
    unittest.main()
