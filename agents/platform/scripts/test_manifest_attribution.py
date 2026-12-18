"""Tests for manifest_attribution: which objects get which key, and that nothing else moves.

PyYAML is the oracle for "nothing else moves": a stamped document must parse to
the original with exactly the one metadata key added.
"""

import copy
import os
import sys
import unittest
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import manifest_attribution as m  # noqa: E402

LABEL = ("labels", "app.kubernetes.io/created-by")
ANNOTATION = ("annotations", "attribution.kubeagents.x-k8s.io/assisted-by")

PDB = """\
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: web-pdb
  namespace: shop
spec:
  maxUnavailable: 1
  selector: {"matchLabels": {"app": "web"}}
"""

DEPLOYMENT = """\
# The web tier.
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web  # matches the Service
  namespace: shop
  labels:
    app: web
spec:
  replicas: 2
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
      annotations:
        checksum: abc
    spec:
      containers:
        - name: web
          image: web:1
"""

STATEFULSET = """\
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: db
  namespace: data
  annotations:
    owner: team-data
spec:
  selector:
    matchLabels:
      app: db
  template:
    metadata:
      labels:
        app: db
    spec:
      containers:
        - name: db
          image: db:1
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: ["ReadWriteOnce"]
"""

KCC = """\
apiVersion: storage.cnrm.cloud.google.com/v1beta1
kind: StorageBucket
metadata:
  name: logs
  namespace: infra
spec:
  location: US
"""


def added(before: str, after: str) -> list:
    """The `(document index, field, key, value)` entries `after` adds to top-level metadata, asserting nothing else changed."""
    old, new = list(yaml.safe_load_all(before)), list(yaml.safe_load_all(after))
    assert len(old) == len(new), "document count changed"
    found = []
    for i, (o, n) in enumerate(zip(old, new)):
        rest = copy.deepcopy(n)
        for field in ("labels", "annotations"):
            meta = (rest or {}).get("metadata") or {}
            was = ((o or {}).get("metadata") or {}).get(field)
            now = meta.get(field)
            if now == was:
                continue
            for key in set(now) - set(was or {}):
                found.append((i, field, key, now[key]))
            if was is None:
                meta.pop(field)
            else:
                meta[field] = was
        assert rest == o, f"document {i} changed outside top-level metadata"
    return found


class NewObjects(unittest.TestCase):
    def test_a_new_object_gets_the_created_by_label(self):
        out = m.stamp(PDB, {})
        self.assertEqual(added(PDB, out), [(0, *LABEL, "kube-agents")])
        self.assertIn("  namespace: shop\n  labels:\n    app.kubernetes.io/created-by: kube-agents\nspec:\n", out)

    def test_the_label_joins_an_existing_labels_mapping(self):
        out = m.stamp(DEPLOYMENT, {})
        self.assertEqual(added(DEPLOYMENT, out), [(0, *LABEL, "kube-agents")])
        self.assertIn("    app: web\n    app.kubernetes.io/created-by: kube-agents\nspec:\n", out)

    def test_another_creator_is_kept_and_the_annotation_added(self):
        text = PDB.replace("  namespace: shop\n", "  namespace: shop\n  labels:\n    app.kubernetes.io/created-by: helm-gen\n")
        out = m.stamp(text, {})
        self.assertEqual(added(text, out), [(0, *ANNOTATION, "kube-agents")])

    def test_a_label_already_naming_kube_agents_is_left_alone(self):
        text = m.stamp(PDB, {})
        self.assertEqual(m.stamp(text, {}), text)

    def test_a_config_connector_object_gets_only_the_annotation(self):
        out = m.stamp(KCC, {})
        self.assertEqual(added(KCC, out), [(0, *ANNOTATION, "kube-agents")])

    def test_a_custom_kind_that_ends_in_list_without_items_is_an_object(self):
        text = "apiVersion: networking.example.com/v1\nkind: IPAllowList\nmetadata:\n  name: office\nspec:\n  cidrs: []\n"
        out = m.stamp(text, {})
        self.assertEqual(added(text, out), [(0, *LABEL, "kube-agents")])


class EditedObjects(unittest.TestCase):
    def test_an_edited_object_gets_the_annotation_in_top_level_metadata_only(self):
        edited = DEPLOYMENT.replace("replicas: 2", "replicas: 3")
        out = m.stamp(edited, m.objects_in(DEPLOYMENT))
        self.assertEqual(added(edited, out), [(0, *ANNOTATION, "kube-agents")])
        doc = yaml.safe_load(out)
        self.assertEqual(doc["spec"]["selector"], {"matchLabels": {"app": "web"}})
        self.assertEqual(doc["spec"]["template"]["metadata"], {"labels": {"app": "web"}, "annotations": {"checksum": "abc"}})
        self.assertIn("# matches the Service", out)

    def test_the_annotation_joins_an_existing_annotations_mapping(self):
        edited = STATEFULSET.replace("image: db:1", "image: db:2")
        out = m.stamp(edited, m.objects_in(STATEFULSET))
        self.assertEqual(added(edited, out), [(0, *ANNOTATION, "kube-agents")])
        doc = yaml.safe_load(out)
        self.assertEqual(doc["spec"]["volumeClaimTemplates"][0]["metadata"], {"name": "data"})

    def test_an_unchanged_object_is_left_alone(self):
        self.assertEqual(m.stamp(DEPLOYMENT, m.objects_in(DEPLOYMENT)), DEPLOYMENT)

    def test_an_object_moved_unchanged_from_another_file_is_left_alone(self):
        self.assertEqual(m.stamp(PDB, m.objects_in(PDB + "---\n" + KCC)), PDB)

    def test_an_object_left_after_a_deleted_neighbour_is_left_alone(self):
        """Deleting the first document leaves `---` and a blank line above the
        next one, which are the file's, not the object's."""
        self.assertEqual(m.stamp("---\n\n" + PDB, m.objects_in(KCC + "---\n" + PDB)), "---\n\n" + PDB)

    def test_a_blank_line_of_spaces_above_an_object_is_the_files(self):
        """The head drops the line with the deleted neighbour, or keeps one the
        base does not have."""
        for base, head in ((KCC + "---\n  \n" + PDB, PDB), (KCC + "---\n" + PDB, "---\n  \n" + PDB)):
            with self.subTest(base=base, head=head):
                self.assertEqual(m.stamp(head, m.objects_in(base)), head)

    def test_the_module_imports_without_pyyaml(self):
        import subprocess

        probe = "import sys; sys.modules['yaml'] = None; import manifest_attribution; print(manifest_attribution.enabled())"
        done = subprocess.run([sys.executable, "-c", probe], cwd=os.path.dirname(os.path.abspath(m.__file__)), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_annotation_already_there_is_never_rewritten(self):
        text = STATEFULSET.replace("    owner: team-data\n", "    owner: team-data\n    attribution.kubeagents.x-k8s.io/assisted-by: someone\n")
        edited = text.replace("image: db:1", "image: db:2")
        self.assertEqual(m.stamp(edited, m.objects_in(text)), edited)

    def test_an_object_kube_agents_created_gets_no_annotation_when_edited_again(self):
        """A follow-up round diffs against the previous round's head, where the
        object it created already carries the label."""
        round_one = m.stamp(PDB, {})
        edited = round_one.replace("maxUnavailable: 1", "maxUnavailable: 2")
        self.assertEqual(m.stamp(edited, m.objects_in(round_one)), edited)

    def test_a_crlf_file_is_left_alone(self):
        edited = DEPLOYMENT.replace("replicas: 2", "replicas: 3").replace("\n", "\r\n")
        self.assertEqual(m.stamp(edited, m.objects_in(DEPLOYMENT)), edited)

    def test_only_the_changed_document_of_a_file_is_stamped(self):
        before = DEPLOYMENT + "---\n" + PDB
        after = DEPLOYMENT.replace("replicas: 2", "replicas: 3") + "---\n" + PDB
        out = m.stamp(after, m.objects_in(before))
        self.assertEqual(added(after, out), [(0, *ANNOTATION, "kube-agents")])


class LeftAlone(unittest.TestCase):
    def test_files_outside_the_editable_subset_are_returned_as_they_are(self):
        for name, text in {
            "helm template": PDB.replace("name: web-pdb", "name: {{ .Values.name }}"),
            "anchor and alias": PDB.replace("namespace: shop", "namespace: &ns shop\n  x: *ns"),
            "flow metadata labels": PDB.replace("  namespace: shop\n", "  namespace: shop\n  labels: {app: web}\n"),
            "not a kubernetes object": "replicas: 1\nimage: web\n",
            "a List": "apiVersion: v1\nkind: List\nmetadata:\n  name: l\nitems: []\n",
            "a kustomization": "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nmetadata:\n  name: k\nresources: []\n",
            "no name": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  generateName: c-\n",
        }.items():
            with self.subTest(name):
                self.assertEqual(m.stamp(text, {}), text)

    def test_a_refused_file_is_unknown_rather_than_empty(self):
        self.assertTrue(m.refuses(PDB.replace("namespace: shop", "namespace: &ns shop\n  x: *ns")))
        self.assertTrue(m.refuses(PDB.replace("namespace: shop", "namespace: no")))  # reads as a boolean
        self.assertFalse(m.refuses(PDB))
        self.assertFalse(m.refuses("# only a comment\n"))

    def test_kustomization_files_and_non_yaml_paths_are_not_manifests(self):
        self.assertTrue(m.is_manifest_path("clusters/a/pdb.yaml"))
        self.assertTrue(m.is_manifest_path("x.yml"))
        for path in ("a/kustomization.yaml", "a/kustomization.yml", "a/Kustomization", "main.tf", "README.md"):
            with self.subTest(path):
                self.assertFalse(m.is_manifest_path(path))


class IdentityFields(unittest.TestCase):
    """Identity fields are read as YAML reads them, not in the narrower forms
    the value editor writes; one that is not a string makes the file unknown."""

    ROLE = "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata:\n  name: {}\nrules: []\n"

    def test_names_yaml_reads_as_strings_identify_the_object(self):
        for name, read in (("system:monitoring-reader", "system:monitoring-reader"), ("2026-01", "2026-01"), ('"a:b"', "a:b"), ("'08'", "08"), ("n_o", "n_o"), ("_1", "_1")):
            with self.subTest(name):
                text = self.ROLE.format(name)
                self.assertEqual(list(m.objects_in(text)), [("rbac.authorization.k8s.io", "ClusterRole", "", read)])
                self.assertEqual(added(text, m.stamp(text, {})), [(0, *LABEL, "kube-agents")])

    def test_quoting_an_existing_name_is_an_edit_not_a_creation(self):
        before = self.ROLE.format("system:foo")
        after = self.ROLE.format('"system:foo"').replace("rules: []", "rules:\n  - verbs: [get]")
        self.assertEqual(added(after, m.stamp(after, m.objects_in(before))), [(0, *ANNOTATION, "kube-agents")])

    def test_an_identity_field_that_is_not_a_string_makes_the_file_unknown(self):
        for name, text in {
            "name YAML reads as a float": self.ROLE.format("08"),
            "name YAML reads as an int": self.ROLE.format("1_000"),
            "name go-yaml reads as a float once it drops the _": self.ROLE.format("0_8"),
            "name with an escape the reader does not decode": self.ROLE.format('"a\\tb"'),
            "namespace YAML reads as a bool": PDB.replace("namespace: shop", "namespace: no"),
            "kind with no value": PDB.replace("kind: PodDisruptionBudget", "kind:"),
        }.items():
            with self.subTest(name):
                self.assertTrue(m.refuses(text))
                self.assertEqual(m.objects_in(text), {})
                self.assertEqual(m.stamp(text, {}), text)


class UnreadableKeys(unittest.TestCase):
    """A metadata mapping the reader refuses says nothing about which keys it
    holds, so an object whose keys cannot be read gets no key, new or edited."""

    def test_an_object_whose_labels_or_annotations_cannot_be_read_gets_no_key(self):
        for name, metadata in {
            "flow-style labels": "  labels: {app: web, app.kubernetes.io/created-by: kube-agents}\n",
            "a label key YAML reads as a bool": "  labels:\n    on: prod\n",
            "flow-style annotations": "  annotations: {owner: team}\n",
            "a created-by value with an escape": '  labels:\n    app.kubernetes.io/created-by: "kube\\x2dagents"\n',
        }.items():
            text = PDB.replace("  namespace: shop\n", "  namespace: shop\n" + metadata)
            edited = text.replace("maxUnavailable: 1", "maxUnavailable: 2")
            for case, (after, existing) in {"new": (text, {}), "edited": (edited, m.objects_in(text))}.items():
                with self.subTest(name, case=case):
                    logged = []
                    self.assertEqual(m.stamp(after, existing, log=logged.append), after)
                    self.assertEqual(len(logged), 1, logged)
                    self.assertIn("cannot be read", logged[0])


class KustomizePatches(unittest.TestCase):
    def test_every_patch_field_names_its_files(self):
        text = (
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources: [../../base]\n"
            "patches:\n  - path: checkout-patch.yaml\n  - patch: |-\n      - op: remove\n        path: /spec\n"
            "patchesStrategicMerge:\n  - replicas.yaml\n  - |-\n    apiVersion: v1\n    kind: ConfigMap\n"
            "patchesJson6902:\n  - path: ops/json.yaml\n    target: {kind: Deployment, name: web}\n"
        )
        self.assertEqual(m.kustomize_patch_paths(text), {"checkout-patch.yaml", "replicas.yaml", "ops/json.yaml"})

    def test_a_kustomization_that_does_not_read_is_unknown(self):
        self.assertEqual(m.kustomize_patch_paths(""), set())
        self.assertIsNone(m.kustomize_patch_paths("patches: [\n"))
        self.assertIsNone(m.kustomize_patch_paths("- a\n"))
        self.assertIsNone(m.kustomize_patch_paths("patches: x.yaml\n"))


class OneSpelling(unittest.TestCase):
    """The keys are written in three modules; a rename in one alone would make
    attributed edits medium risk or the broker refuse the no-pdb fix."""

    def test_the_classifier_and_the_no_pdb_recipe_spell_the_keys_as_this_module_does(self):
        from fix_recipes import registry
        from risk_classifier import k8s_rules

        self.assertEqual(k8s_rules.ATTRIBUTION_ANNOTATION, (m.ASSISTED_BY_ANNOTATION, m.ATTRIBUTION_VALUE))
        self.assertIn(f"{m.CREATED_BY_LABEL}: {m.ATTRIBUTION_VALUE}\n", registry.generator("no-pdb").ATTRIBUTION_LINES)


class Switch(unittest.TestCase):
    def test_on_unless_the_install_says_false(self):
        for value, on in ((None, True), ("true", True), ("", True), ("off", True), ("false", False), (" FALSE ", False)):
            env = {} if value is None else {m.SWITCH_ENV: value}
            with self.subTest(value=value), mock.patch.dict(os.environ, env, clear=True):
                self.assertIs(m.enabled(), on)


if __name__ == "__main__":
    unittest.main()
