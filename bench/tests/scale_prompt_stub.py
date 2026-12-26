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

"""Stand-ins for the harness's ask in a scale prompt worker, for the run_prompts tests.

Each starts a long-sleeping child and registers it in the harness's port-forward table the way
``_ensure_port_forward`` registers a ``kubectl port-forward``, and writes the child's PID under
``$STUB_PID_DIR`` so the test can check it is gone after the run. They live in a module of their
own because a spawn-context pool worker imports what it runs by name.

The harness's atexit cleanup is taken off first: a pool worker that exits on its own runs it, one
that is terminated does not, and which happens is a race. Without it, the test sees only the stop
that the prompt worker itself makes.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from kube_agents_bench import harness

PID_DIR_ENV = "STUB_PID_DIR"
FORWARD_SECONDS = 300
HANG_SECONDS = 600


def _start_forward() -> None:
    atexit.unregister(harness._cleanup_port_forwards)
    proc = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({FORWARD_SECONDS})"])
    with harness._PF_LOCK:
        harness._PF_PROCESSES[proc.pid] = proc
    (Path(os.environ[PID_DIR_ENV]) / str(proc.pid)).write_text("")


def forward_then_answer(prompt: str) -> SimpleNamespace:
    _start_forward()
    return SimpleNamespace(tokens={"input": 10, "output": 5}, errors=[], output=f"answered {prompt}")


def forward_then_hang(prompt: str) -> SimpleNamespace:
    _start_forward()
    time.sleep(HANG_SECONDS)
    return SimpleNamespace(tokens={}, errors=[], output="")
