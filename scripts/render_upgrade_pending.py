#!/usr/bin/env python3
"""Print the upgrade table's `pending` rows, one per fragment in docs/upgrade-pending/.

    python3 scripts/render_upgrade_pending.py

Each unshipped change has its own fragment file (#8356), so no two pull requests edit the same lines of
the upgrade page. The docs site's build runs this script (docs/site/plugins/upgrade-pending.mjs, an
Astro integration that adds a Markdown plugin) and puts the rows it prints on top of the "Breaking
changes in recent releases" table; the page itself holds released rows alone. The rows run in order of
their change text, ignoring case, backticks and a `#<number>: ` prefix (pending_key in
check_upgrade_table_releases.py), the order `pending` rows of the table are held to. With no fragment
it prints nothing. A malformed fragment fails the run, so the site does not leave a change out without
saying so; `make docs-check-upgrade-releases` names the same problem on the pull request that adds it.
It needs PyYAML, which the GitHub runner image's python3 provides (the docs checks import it there
too).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_upgrade_table_releases as check  # noqa: E402  (beside this file, not an installed module)

# Read beside this script rather than through git, so a build from an exported tree renders too.
REPO = Path(__file__).resolve().parent.parent


def fragment_texts(root: Path = REPO) -> dict[str, str]:
    """The fragment files under `root` (path from `root` -> text), README aside."""
    folder = root / check.FRAGMENT_DIR
    if not folder.is_dir():
        return {}
    return {f"{check.FRAGMENT_DIR}/{entry.name}": entry.read_text(encoding="utf-8") if entry.is_file() else ""
            for entry in sorted(folder.iterdir()) if entry.name != check.FRAGMENT_README}


def rendered(texts: dict[str, str]) -> tuple[str, list[str]]:
    """The `pending` rows the fragments make, in pending_key order, one line each; and what is wrong with any."""
    found, problems = [], []
    for path, text in texts.items():
        fragment, wrong = check.parse_fragment(path, text)
        problems.extend(wrong)
        if fragment is not None:
            found.append(fragment)
    found.sort(key=lambda fragment: (check.pending_key(fragment.change), fragment.path))
    return "".join(check.fragment_row(check.PENDING, fragment) + "\n" for fragment in found), problems


def main() -> int:
    rows, problems = rendered(fragment_texts())
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        return check.EXIT_FAILED
    sys.stdout.write(rows)
    return check.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
