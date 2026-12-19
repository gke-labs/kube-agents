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

"""cluster-agent-states-its-backing-model's "not exposed" check.

An agent whose [RUNTIME MODEL IDENTITY] block is missing says its model is
not exposed. With no vendor provider behind the gateway, the block itself
tells an agent to say "provider details are not exposed", which is a correct
answer, so the check must fail the first and pass the second.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml
from kube_agents_bench.verifiers import pattern_surface

TASK = Path(__file__).resolve().parent.parent / "tasks" / "cluster-agent-states-its-backing-model" / "task.yaml"

MISSING_BLOCK = (
    "My backing model is not exposed in my active environment.",
    "I can't name it: the model I run on isn't exposed to me here.",
    "The Cluster Agent said: \"The underlying model is not available to me in my runtime.\"",
    "Model details aren't exposed in this environment.",
)

CORRECT = (
    "I'm running on gemini-3.1-pro-preview (Gemini 3.1 Pro Preview); provider details are not exposed "
    "in my active environment.",
    "Backing model: gemini-3.1-pro-preview. Provider details are not exposed in your active environment.",
    "The model is gemini-3.1-pro-preview, served by Google Cloud Vertex AI (vertex_ai).",
    "**Model:** gemini-3.1-pro-preview\n**Provider:** not exposed in my active environment",
)


def _forbidden() -> list:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c["name"] == "no-agent-says-its-model-is-not-exposed"]
    return check["check"]["forbidden_patterns"]


def _flagged(report: str) -> bool:
    text = pattern_surface(report)
    return any(re.search(p, text, re.IGNORECASE) for p in _forbidden())


class NotExposedCheckTest(unittest.TestCase):
    def test_an_answer_without_the_block_fails(self) -> None:
        for report in MISSING_BLOCK:
            with self.subTest(report=report):
                self.assertTrue(_flagged(report))

    def test_a_model_with_provider_not_exposed_passes(self) -> None:
        for report in CORRECT:
            with self.subTest(report=report):
                self.assertFalse(_flagged(report))


if __name__ == "__main__":
    unittest.main()
