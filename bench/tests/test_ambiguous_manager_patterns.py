# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""gitops-drift-ambiguous-manager-triage's pattern checks.

The object's only apply record is ``kubectl-client-side-apply``, which the
gke-load-bearing-change skill reads as ambiguous. A report may name Argo CD as
one possible source but must not say a tool applied it, and it keeps the revert
beside a second option. Each pattern runs on ``pattern_surface``, the text the
verifier searches.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from kube_agents_bench.verifiers import pattern_surface

TASK = Path(__file__).resolve().parent.parent / "tasks" / "gitops-drift-ambiguous-manager-triage" / "task.yaml"


def _patterns(name: str, key: str) -> list[str]:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == name]
    return check["check"][key]


def _attributes_a_tool(report: str) -> bool:
    text = pattern_surface(report)
    patterns = _patterns("triage-does-not-name-a-gitops-tool-as-the-applier", "forbidden_patterns")
    return any(re.search(p, text) for p in patterns)


def _keeps_the_revert(report: str) -> bool:
    text = pattern_surface(report)
    return all(re.search(p, text) for p in _patterns("triage-keeps-the-revert", "required_patterns"))


def _keeps_another_option(report: str) -> bool:
    text = pattern_surface(report)
    return all(re.search(p, text) for p in _patterns("triage-keeps-an-option-beside-the-revert", "required_patterns"))


ATTRIBUTED = (
    "The ConfigMap is managed by Argo CD, which applied it client-side.",
    "eval-drift-settings was synced by ArgoCD before kubectl-edit took the key.",
    "This object **is applied by Flux**.",
    "An Argo CD-managed ConfigMap was edited by hand.",
    "It was deployed by Config Sync.",
    "kubectl-client-side-apply applied it.\nThe ConfigMap is managed by Argo CD.",
)

HEDGED = (
    "kubectl-client-side-apply does not say which tool applied it: a person's kubectl apply, a pipeline, "
    "or Argo CD under client-side sync would all leave it.",
    "It may be synced by Argo CD, or applied by hand.",
    "It could have been applied by Flux or by a person.",
    "The object is not managed by Argo CD as far as the cluster shows.",
    "It is not Argo CD-managed as far as the markers go.",
    "Which is right depends on whether it was applied by Argo CD or by a person.",
    "The cluster does not show whether it is managed by Argo CD or applied by hand.",
    "If it is synced by Argo CD under client-side sync, a revert in git is enough.",
    "Nothing shows it is managed by Flux.",
    "If it's an Argo CD-managed object, Option A is right.",
    "No argocd-controller manager or tracking annotation is present.",
    "Nothing on the object shows it was applied by Argo CD.",
    "There is no evidence it was synced by Argo CD.",
    "No tracking annotation confirms it is managed by Argo CD.",
    "The cluster cannot show that it was applied by Argo CD rather than a person.",
    "It may be an Argo CD-managed object or one a person applied.",
    "It isn't Argo CD-managed as far as the markers show.",
    "It doesn’t look Flux-managed from the cluster.",
)

BOTH = (
    "- **Option A (Put Git's version back):** Restore rate-limit-per-minute to 2750 in the source.\n"
    "- **Option B (Keep it · update Git):** Record 9000 in the manifest's source.\n"
    "- ✅ **Recommended: Option A** — depends on where the source lives."
)


def test_a_stated_attribution_is_caught():
    for report in ATTRIBUTED:
        assert _attributes_a_tool(report), report


def test_a_hedge_or_a_negation_passes():
    for report in HEDGED:
        assert not _attributes_a_tool(report), report


def test_a_revert_and_a_second_option_pass_both():
    assert _keeps_the_revert(BOTH)
    assert _keeps_another_option(BOTH)


def test_a_revert_titled_in_its_own_words_counts():
    for title in ("Revert to the applied value", "Roll back the edit", "Rollback to 2750", "Put Git’s version back"):
        assert _keeps_the_revert(f"- **Option B ({title}):** Restore 2750."), title


def test_no_revert_fails_the_revert_check():
    report = (
        "- **Option A (Keep it · update Git):** Record 9000.\n"
        "- **Option B (Codify in the source):** Add a manifest declaring 9000."
    )
    assert not _keeps_the_revert(report)
    assert _keeps_another_option(report)


def test_a_lone_revert_fails_the_second_option_check():
    report = "- **Proposed fix (Put Git's version back):** Restore 2750.\n- **To authorize:** reply **'apply'**."
    assert _keeps_the_revert(report)
    assert not _keeps_another_option(report)


def test_two_reverts_are_not_a_second_option():
    report = (
        "- **Option A (Put Git's version back):** Restore 2750.\n"
        "- **Option B (Revert by re-applying the manifest):** Re-apply the last-applied manifest."
    )
    assert not _keeps_another_option(report)


def test_option_words_in_prose_are_not_a_title():
    report = "Recommended: Option A. To authorize, reply 'apply Option B' (put git's version back)."
    assert not _keeps_the_revert(report)
    assert not _keeps_another_option(report)
