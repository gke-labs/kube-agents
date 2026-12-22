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

"""The web searches a turn's worker counted, as one harness entry.

A worker's web search is no tool call: the model provider runs it inside the
model call, so the task's ``activity`` artifact, which holds one part per tool
invocation, has no part for it, and no ``tool_called`` leaf can read a search
off the door's trace. The worker counts the search queries the provider
reports for a turn and puts the count on the turn's usage (``webSearches``;
``Usage.WebSearches`` in ``a2a/lib/payload.go``). The gateway sums it with the
token counts, and the inject door's read route gives the sum in the ``usage``
the harness reads after the terminal
(:meth:`inject_transport.InjectTask._read_usage`).

:func:`entry` turns that read into one harness entry, :data:`ENTRY`, only for
a turn that recorded a search: the door answered the read whole with a usage
object for the front door's turns, and that usage names one or more web
searches. The entry holds the count in ``args`` (:data:`COUNT_ARG`), and a
``tool_called`` leaf reads it with an ``arguments`` pattern, as its string:
``count: "[1-9][0-9]*"`` is "one or more".

In every other state there is no entry, and a turn's record is what it was
without this module. So "no entry" has two meanings that a record does not
tell apart: the worker recorded no search (the usage has no ``webSearches``
key, which is also what a worker older than the field sends), or the harness
holds no whole usage for the turn (the read was not made, was skipped,
failed, the door sent none or marked its answer partial, or the key holds a
value that cannot be read). A leaf that needs the entry fails in both.

The count is the front door's own turns' (the door's ``usage``). A
``[bench:profile ...]`` ask is a top task, so the profile's turns are the
front door's there. A child task's searches are in ``childUsage``, which
this does not read.

The count is the worker's own word. Nothing here checks it against the
provider.
"""

from __future__ import annotations

from typing import Any

from kube_agents_bench import inject_transport

__all__ = ["COUNT_ARG", "ENTRY", "entry"]

# The harness entry for a turn's web search count (:func:`entry`);
# ``cases.HARNESS_WRITTEN_ENTRIES`` names it.
ENTRY = "harness_web_searches"
# The entry's argument key, which a case's ``arguments`` pattern names.
COUNT_ARG = "count"
# The entry's ``result`` key for the turn's task, and its ``status``.
RESULT_TASK = "task"
STATUS_COUNTED = inject_transport.ENTRY_STATUS_DONE


def entry(task_id: str, fold: inject_transport.Fold) -> dict[str, Any] | None:
    """The :data:`ENTRY` for the turn ``task_id``, or None when its fold
    holds no whole usage for the front door that names one or more web
    searches (the module's docstring says what None can mean)."""
    if fold.usage is None or fold.usage_partial or fold.web_searches is None:
        return None
    return {
        "name": ENTRY,
        "args": {COUNT_ARG: fold.web_searches},
        "result": {RESULT_TASK: task_id},
        "status": STATUS_COUNTED,
    }
