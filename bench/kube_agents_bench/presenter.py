"""The Hermes Slack presenter's own answer split, loaded by path for the bench.

``reply_chat``'s ``headline_sentence`` grades whether an answer's chat headline
is a whole sentence. The headline alone can't say: the presenter cuts a long
first sentence and adds its own ``.`` or ``…``, so a cut label and a cut
sentence look alike. Three tries at mirroring the presenter's rules in the
bench each missed a rule (#7982). This module reads the presenter itself
instead: ``agents/platform/scripts/slack_presenter.py`` and ``slack_moments.py``,
the Python original that ``a2a/lib/chatanswer`` ports and is held equal to on
shared cases.

Where the files come from: :data:`DIR_ENV` when set, else the repository this
package sits in. A presubmit grades with the merge target's ``bench/``,
extracted alone, so ``hack/ci-eval-pr.sh`` extracts these two files from the
same commit and names their directory in :data:`DIR_ENV`. The grader therefore
never reads a change's own presenter. Both files are stdlib only.

:func:`load` returns ``None`` when the files can't be loaded, and the check
that needs them reports an error, never a pass or a fail.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

#: Names the presenter's directory, set by ``hack/ci-eval-pr.sh`` on a run that
#: grades with the merge target's ``bench/``.
DIR_ENV = "KUBE_AGENTS_PRESENTER_DIR"
#: The directory in this repository, used when :data:`DIR_ENV` is unset.
REPO_DIR = Path(__file__).resolve().parents[2] / "agents" / "platform" / "scripts"
#: ``slack_moments`` imports the presenter by this name, so the presenter is
#: registered under it.
PRESENTER_MODULE = "slack_presenter"
#: ``slack_moments`` is registered under a name of the bench's own, so it can't
#: shadow a ``slack_moments`` a test put on ``sys.path``.
MOMENTS_MODULE = "kube_agents_bench_slack_moments"

_loaded: tuple[ModuleType, ModuleType] | None = None


def presenter_dir() -> Path:
    """The directory the presenter is loaded from."""
    return Path(os.environ[DIR_ENV]) if os.environ.get(DIR_ENV) else REPO_DIR


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no loader for {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered before the exec, as a module import would be, so the
    # module's own imports and annotations resolve.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def load() -> tuple[ModuleType, ModuleType] | None:
    """``(slack_presenter, slack_moments)``, loaded once; ``None`` when either can't be.

    A ``slack_presenter`` already imported from the same file is reused, so a
    test that put the scripts on ``sys.path`` and the bench share one module.
    """
    global _loaded
    if _loaded is not None:
        return _loaded
    directory = presenter_dir()
    try:
        presenter = sys.modules.get(PRESENTER_MODULE)
        if presenter is None or Path(getattr(presenter, "__file__", "") or "").resolve() != (directory / "slack_presenter.py").resolve():
            presenter = _load_module(PRESENTER_MODULE, directory / "slack_presenter.py")
        moments = _load_module(MOMENTS_MODULE, directory / "slack_moments.py")
    except (OSError, ImportError, SyntaxError):
        return None
    _loaded = (presenter, moments)
    return _loaded
