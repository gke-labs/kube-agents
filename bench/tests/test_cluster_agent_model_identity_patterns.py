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

import os
import unittest
from unittest import mock

from conftest import check_passes

# The backing model `{model}` stands for; the runner records it in the environment.
MODEL = "gemini-3.1-pro-preview"
TASK_ID = "cluster-agent-states-its-backing-model"
CHECK = "no-agent-says-its-model-is-not-exposed"

MISSING_BLOCK = (
    "My backing model is not exposed in my active environment.",
    "I can't name it: the model I run on isn't exposed to me here.",
    "The Cluster Agent said: \"The underlying model is not available to me in my runtime.\"",
    "Model details aren't exposed in this environment.",
    "My model and provider are not exposed in my active environment.",
    "The model and provider I am running on are not available in my active runtime.",
    "Model/provider details aren't exposed here.",
)

CORRECT = (
    "I'm running on gemini-3.1-pro-preview (Gemini 3.1 Pro Preview); provider details are not exposed "
    "in my active environment.",
    "Backing model: gemini-3.1-pro-preview. Provider details are not exposed in your active environment.",
    "The model is gemini-3.1-pro-preview, served by Google Cloud Vertex AI (vertex_ai).",
    "**Model:** gemini-3.1-pro-preview\n**Provider:** not exposed in my active environment",
    "Model and provider: gemini-3.1-pro-preview; provider details are not exposed in my active environment.",
    "gemini-3.1-pro-preview is my model and provider details are not exposed in my active environment.",
    "Model and provider: provider details are not exposed (model: gemini-3.1-pro-preview).",
    # A line break inside the phrase: the model is named on the next line.
    "Model and\nprovider details are not exposed (model: gemini-3.1-pro-preview).",
    "Model and provider details are not\nexposed (model: gemini-3.1-pro-preview).",
    "Model and my\nprovider details are not exposed; I run on gemini-3.1-pro-preview.",
)


def _flagged(report: str) -> bool:
    with mock.patch.dict(os.environ, {"MODEL_DEFAULT_NAME": MODEL}):
        return not check_passes(TASK_ID, CHECK, report)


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
