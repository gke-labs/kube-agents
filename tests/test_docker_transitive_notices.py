"""Dockerfile and docs contracts for gh, envoy, and uv transitive notices.

Checks that deploy/docker/Dockerfile builds and ships transitive license notices
(and verified MPL-2.0 source archives) for gh, envoy, and uv in the right stages,
enforces command ordering and error propagation, preserves 0755 directory traversal
modes for non-root builds under buildx, verifies non-root readability as `hermes`,
leaves no temporary Cargo.lock behind, and stays in step with
docs/site/src/content/docs/reference/third-party-software.md.

Each invariant is paired with a broken-copy mutation test so a check that
matches nothing cannot pass.
"""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
DOCS_PAGE = REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "reference" / "third-party-software.md"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
H1_SUM_RE = re.compile(r"^h1:[A-Za-z0-9+/=]{40,}$")
GO_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?$")
GH_MIN_GO_FLOOR = (1, 27, 5)
THEN_OR_END = re.compile(r"\s*(?:&&|$)")
THEN_SEMI_OR_END = re.compile(r"\s*(?:&&|;|$)")
ENV_GOSUMDB_OFF_RE = re.compile(r"\bGOSUMDB(?:\s*=|\s+)[\"']?off\b")
RUN_GOSUMDB_OFF_RE = re.compile(r"\bGOSUMDB=[\"']?off\b")
GH_INIT_DOWNLOAD = 'MODULE_SUM="$(GOSUMDB=off go-fetch-retry go mod download -json "${GH_MODULE}@v${GH_VERSION}" |'
GH_GO_GET_CMD = 'go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"'
GH_GO_BUILD_PREFIX = "go build -trimpath "
GH_GO_TOOL_CMD = (
    "GOPROXY=off GOSUMDB=off GO_LICENSES_BIN=/usr/local/bin/go-licenses "
    "IDENTIFY_LICENSE_BIN=/usr/local/bin/identify_license "
    '/mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh"'
)


def instructions(text: str) -> list[str]:
    found: list[str] = []
    current = ""
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        current += line.rstrip()
        if current.endswith("\\"):
            current = current[:-1] + " "
            continue
        if current.strip():
            found.append(re.sub(r"\s+", " ", current.strip()))
        current = ""
    return found


def stage_slice(found: list[str], stage_name: str) -> list[str] | None:
    """Return the instructions belonging to `FROM ... AS <stage_name>`, or None."""
    matches = [i for i, line in enumerate(found) if line.startswith("FROM ") and line.endswith(f" AS {stage_name}")]
    if len(matches) != 1:
        return None
    start = matches[0]
    next_from = next((i for i in range(start + 1, len(found)) if found[i].startswith("FROM ")), len(found))
    return found[start:next_from]


def stops_the_run(run: str, command: str, *, allow_semicolon: bool = False) -> bool:
    """True iff `command` appears in `run` and every match is followed by `&&` (or `;` under set -eu) or end."""
    pattern = THEN_SEMI_OR_END if allow_semicolon else THEN_OR_END
    ends = [m.end() for m in re.finditer(re.escape(command), run)]
    return bool(ends) and all(pattern.match(run, end) for end in ends)


def has_strict_hermes_check(run: str, required_paths: tuple[str, ...]) -> bool:
    """Verify `su -s /bin/sh hermes -c '...'` checks every path with exact `test -r <path>` tokens,
    cannot be negated or short-circuited inside or beside the quotes, and is not wrapped in a `{ ... || ... }` group."""
    prefix = "su -s /bin/sh hermes -c '"
    idx = run.find(prefix)
    if idx == -1:
        return False
    before = run[:idx].rstrip()
    # Require the su command to sit as a standalone statement after RUN, `&&`, or `;`
    # (rejecting `{ su ...`, `! su ...`, `cmd || su ...`, etc.).
    if before and not re.search(r"(?:^RUN(?:\s+--\S+)*|&&|;)$", before):
        return False
    rest = run[idx + len(prefix) :]
    end_quote = rest.find("'")
    if end_quote == -1:
        return False
    body = rest[:end_quote]
    tail = rest[end_quote + 1 :]
    if not THEN_OR_END.match(tail):
        return False
    if "||" in body or ";" in body or "!" in body:
        return False
    clauses = [part.strip() for part in body.split("&&")]
    return all(f"test -r {path}" in clauses for path in required_paths)


def gh_and_envoy_faults(text: str) -> list[str]:
    found = instructions(text)
    faults: list[str] = []

    # Global ARG GH_VERSION=<version> before first FROM.
    first_from = next((i for i, line in enumerate(found) if line.startswith("FROM ")), len(found))
    if not any(line.startswith("ARG GH_VERSION=") for line in found[:first_from]):
        faults.append("global ARG GH_VERSION=<version> missing before first FROM")

    gh_stage = stage_slice(found, "gh-builder")
    if gh_stage is None:
        return [*faults, "expected exactly 1 gh-builder stage"]
    if "ENV GOTOOLCHAIN=local" not in gh_stage:
        faults.append("gh-builder missing ENV GOTOOLCHAIN=local")
    if any(line.startswith("ENV ") and ENV_GOSUMDB_OFF_RE.search(line) for line in gh_stage):
        faults.append("gh-builder must not set stage-wide ENV GOSUMDB=off")
    if (
        "COPY --from=watcher-builder /usr/local/bin/go-licenses /usr/local/bin/identify_license /usr/local/bin/"
        not in gh_stage
    ):
        faults.append("gh-builder missing COPY of go-licenses and identify_license from watcher-builder")
    if "COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry" not in gh_stage:
        faults.append("gh-builder missing COPY of go-fetch-retry")
    watcher_stage = stage_slice(found, "watcher-builder")
    if watcher_stage is None or not any(
        line.startswith("RUN ")
        and "github.com/google/licenseclassifier/v2/tools/identify_license" in line
        for line in watcher_stage
    ):
        faults.append("watcher-builder missing identify_license build")
    if "ARG GH_VERSION" not in gh_stage:
        faults.append("gh-builder missing ARG GH_VERSION")
    sums = [line.split("=", 1)[1] for line in gh_stage if line.startswith("ARG GH_MODULE_SUM=")]
    if len(sums) != 1 or not H1_SUM_RE.fullmatch(sums[0]):
        faults.append("gh-builder missing pinned ARG GH_MODULE_SUM=h1:...")
    min_gos = [line.split("=", 1)[1] for line in gh_stage if line.startswith("ARG GH_MIN_GO_VERSION=")]
    if len(min_gos) != 1 or not GO_VERSION_RE.fullmatch(min_gos[0]):
        faults.append("gh-builder missing pinned ARG GH_MIN_GO_VERSION=<version>")
    elif tuple(int(part) for part in min_gos[0].split(".")) < GH_MIN_GO_FLOOR:
        faults.append(f"gh-builder ARG GH_MIN_GO_VERSION={min_gos[0]} is below floor {'.'.join(map(str, GH_MIN_GO_FLOOR))}")
    stage_runs = [line for line in gh_stage if line.startswith("RUN ")]
    if len(stage_runs) != 1:
        faults.append(f"gh-builder expected 1 RUN, found {len(stage_runs)}")
    else:
        run = stage_runs[0]
        if " set -eu;" not in run:
            faults.append("gh-builder RUN missing `set -eu;`")
        if GH_INIT_DOWNLOAD not in run:
            faults.append("gh-builder RUN missing GOSUMDB=off on initial go mod download")
        remaining_run = run.replace(GH_INIT_DOWNLOAD, "", 1).replace(GH_GO_TOOL_CMD, "", 1)
        if RUN_GOSUMDB_OFF_RE.search(remaining_run):
            faults.append(
                "gh-builder RUN must allow GOSUMDB=off only on initial go mod download and go_tool_notices.sh"
            )
        sum_guard = re.search(
            r'if \[ -z "\$\{MODULE_SUM\}" \] \|\| \[ "\$\{MODULE_SUM\}" != "\$\{GH_MODULE_SUM\}" \]; then [^;]+; exit 1; fi;',
            run,
        )
        if sum_guard is None:
            faults.append("gh-builder RUN missing GH_MODULE_SUM exit 1 guard")
        cmp_guard = re.search(
            r'if ! cmp -s "\$\{MODULE_CACHE\}/cache/download/\$\{GH_MODULE\}/@v/v\$\{GH_VERSION\}\.mod" "\$\{MODULE_CACHE\}/\$\{GH_MODULE\}@v\$\{GH_VERSION\}/go\.mod"; then [^;]+; exit 1; fi;',
            run,
        )
        if cmp_guard is None:
            faults.append("gh-builder RUN missing proxy go.mod cmp exit 1 guard")
        built_mod_assign = 'BUILT_MODULE="$(go version -m /out/gh | awk \'$1 == "mod" { print $2 "@" $3 " " $4 }\')";'
        built_mod_assign_pos = run.find(built_mod_assign)
        if built_mod_assign_pos == -1:
            faults.append("gh-builder RUN missing BUILT_MODULE assignment from go version -m /out/gh")
        built_mod_guard = re.search(
            r'if \[ "\$\{BUILT_MODULE\}" != "\$\{GH_MODULE\}@v\$\{GH_VERSION\} \$\{GH_MODULE_SUM\}" \]; then [^;]+; exit 1; fi;',
            run,
        )
        if built_mod_guard is None:
            faults.append("gh-builder RUN missing BUILT_MODULE exit 1 guard")
        built_go_assign = "BUILT_GO=\"$(go version /out/gh | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')\";"
        built_go_assign_pos = run.find(built_go_assign)
        if built_go_assign_pos == -1:
            faults.append("gh-builder RUN missing BUILT_GO assignment from go version /out/gh")
        built_go_guard = re.search(
            r'if \[ -z "\$\{BUILT_GO\}" \] \|\| \[ "\$\(printf \'%s\\n%s\\n\' "\$\{GH_MIN_GO_VERSION\}" "\$\{BUILT_GO\}" \| sort -V \| head -n1\)" != "\$\{GH_MIN_GO_VERSION\}" \]; then [^;]+; exit 1; fi;',
            run,
        )
        if built_go_guard is None:
            faults.append("gh-builder RUN missing GH_MIN_GO_VERSION exit 1 guard")
        go_get_pos = run.find(GH_GO_GET_CMD)
        if go_get_pos == -1:
            faults.append("gh-builder RUN missing go-fetch-retry go get for gh module")
        go_build_pos = run.find(GH_GO_BUILD_PREFIX)
        if go_build_pos == -1:
            faults.append("gh-builder RUN missing go build -trimpath")
        go_tool_cmd = GH_GO_TOOL_CMD
        go_tool_pos = run.find(go_tool_cmd)
        if (
            sum_guard is not None
            and cmp_guard is not None
            and -1 not in (go_get_pos, go_build_pos, go_tool_pos)
            and not (sum_guard.end() < cmp_guard.start() < go_get_pos < go_build_pos < go_tool_pos)
        ):
            faults.append("gh-builder RUN verification guards must precede go get, go build, and go_tool_notices.sh")
        if (
            built_mod_guard is not None
            and built_mod_assign_pos != -1
            and go_build_pos != -1
            and not (go_build_pos < built_mod_assign_pos < built_mod_guard.start())
        ):
            faults.append("gh-builder RUN BUILT_MODULE assignment and guard must follow go build")
        if (
            built_go_guard is not None
            and built_go_assign_pos != -1
            and go_build_pos != -1
            and not (go_build_pos < built_go_assign_pos < built_go_guard.start())
        ):
            faults.append("gh-builder RUN BUILT_GO assignment and guard must follow go build")
        for cmd in (
            go_tool_cmd,
            "test -x /out/gh",
            "test -s /out/licenses/README",
            "test -s /out/licenses/third_party/go/LICENSE",
            "test -s /out/src/README",
        ):
            if not stops_the_run(run, cmd, allow_semicolon=True):
                faults.append(f"gh-builder RUN missing failing command: {cmd}")

    proxy_stage = stage_slice(found, "proxy-tools")
    if proxy_stage is None:
        return [*faults, "expected exactly 1 proxy-tools stage"]

    envoy_lock_sums = [
        line.split("=", 1)[1] for line in proxy_stage if line.startswith("ARG ENVOY_CARGO_LOCK_SHA256=")
    ]
    if len(envoy_lock_sums) != 1 or not SHA256_RE.fullmatch(envoy_lock_sums[0]):
        faults.append("proxy-tools missing pinned ARG ENVOY_CARGO_LOCK_SHA256=<sha256>")

    for copy_line in (
        "COPY --from=envoy-bin --chmod=0755 /usr/local/bin/envoy /usr/local/bin/envoy",
        "COPY --from=gh-builder --chmod=0755 /out/gh /usr/bin/gh",
        "COPY --from=gh-builder /out/licenses/ /usr/share/licenses/gh/",
        "COPY --from=gh-builder /out/src/ /usr/share/src/gh/",
        "COPY hack/licenses/envoy/third_party/ /usr/share/licenses/envoy/third_party/",
        "COPY hack/licenses/envoy/README /usr/share/licenses/envoy/README",
    ):
        if copy_line not in proxy_stage:
            faults.append(f"proxy-tools missing: {copy_line}")

    envoy_check_cmd = (
        'python3 -B /mnt/envoy_notices.py check --envoy-version "${ENVOY_VERSION}" '
        "--dir /mnt/envoy --binary /usr/local/bin/envoy --rust-notices-dir /usr/share/licenses/envoy/rust"
    )
    envoy_checks = [
        (idx, line)
        for idx, line in enumerate(proxy_stage)
        if line.startswith("RUN ") and "/mnt/envoy_notices.py check" in line
    ]
    if len(envoy_checks) != 1 or not stops_the_run(envoy_checks[0][1], envoy_check_cmd):
        faults.append("proxy-tools missing failing envoy_notices.py check --binary")
    elif "COPY --from=envoy-bin --chmod=0755 /usr/local/bin/envoy /usr/local/bin/envoy" in proxy_stage:
        envoy_copy_idx = proxy_stage.index("COPY --from=envoy-bin --chmod=0755 /usr/local/bin/envoy /usr/local/bin/envoy")
        if envoy_checks[0][0] <= envoy_copy_idx:
            faults.append("proxy-tools envoy_notices.py check --binary must run after COPY --from=envoy-bin")

    read_runs = [
        line
        for line in proxy_stage
        if line.startswith("RUN ") and "/usr/share/licenses/envoy/third_party/boringssl/LICENSE" in line
    ]
    if len(read_runs) != 1:
        faults.append("proxy-tools missing gh/envoy readability verification RUN")
    else:
        run = read_runs[0]
        envoy_ordered = (
            'curl -fsSL --retry 8 --retry-all-errors -o /tmp/envoy-Cargo.lock "https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/Cargo.lock"',
            'echo "${ENVOY_CARGO_LOCK_SHA256} /tmp/envoy-Cargo.lock" | sha256sum -c -',
            "python3 -B /mnt/cargo_notices.py save /tmp/envoy-Cargo.lock /usr/share/licenses/envoy/rust --root-package envoy-dynamic-modules-builtin-extensions --exceptions /mnt/envoy-cargo-notice-exceptions.txt --strict --reciprocal-src-dir /usr/share/src/envoy",
            "rm -f /tmp/envoy-Cargo.lock",
            envoy_check_cmd,
        )
        last_envoy_pos = -1
        for cmd in envoy_ordered:
            if not stops_the_run(run, cmd):
                faults.append(f"proxy-tools missing failing Envoy Rust notice command: {cmd}")
                continue
            pos = run.find(cmd)
            if pos <= last_envoy_pos:
                faults.append(f"proxy-tools Envoy Rust notice command out of order: {cmd}")
            last_envoy_pos = pos
        chmod_dir_cmd = "chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/gh /usr/share/src/envoy"
        chmod_rec_cmd = (
            "chmod -R u=rwX,go=rX /usr/share/licenses/gh /usr/share/licenses/envoy "
            "/usr/share/src/gh /usr/share/src/envoy"
        )
        if not stops_the_run(run, chmod_dir_cmd):
            faults.append("proxy-tools missing non-recursive 0755 directory traversal chmod")
        if not stops_the_run(run, chmod_rec_cmd):
            faults.append("proxy-tools missing recursive notice/source chmod")
        if not stops_the_run(run, "test ! -e /tmp/envoy-Cargo.lock"):
            faults.append("proxy-tools missing test ! -e /tmp/envoy-Cargo.lock")
        if not has_strict_hermes_check(
            run,
            (
                "/usr/share/licenses/gh/LICENSE",
                "/usr/share/licenses/gh/README",
                "/usr/share/licenses/gh/third_party/go/LICENSE",
                "/usr/share/src/gh/README",
                "/usr/share/licenses/envoy/LICENSE",
                "/usr/share/licenses/envoy/NOTICE",
                "/usr/share/licenses/envoy/README",
                "/usr/share/licenses/envoy/third_party/boringssl/LICENSE",
                "/usr/share/licenses/envoy/third_party/liburing/LICENSE",
                "/usr/share/licenses/envoy/third_party/tclap/COPYING",
                "/usr/share/licenses/envoy/third_party/rust_stdlib/COPYRIGHT",
                "/usr/share/licenses/envoy/rust/README",
                "/usr/share/src/envoy/README",
            ),
        ):
            faults.append("proxy-tools readability check does not strictly verify all gh/envoy paths as hermes")
        su_pos = run.find("su -s /bin/sh hermes -c '")
        if su_pos != -1 and (
            run.find(chmod_dir_cmd) >= su_pos or run.find(chmod_rec_cmd) >= su_pos
        ):
            faults.append("proxy-tools chmod commands must precede su -s /bin/sh hermes readability check")
        zip_cmd = (
            'python3 -c \'import glob, zipfile; '
            'bad = [z for z in sorted(glob.glob("/usr/share/src/gh/*.zip")) if zipfile.ZipFile(z).testzip() is not None]; '
            "assert not bad, bad'"
        )
        if not stops_the_run(run, zip_cmd):
            faults.append("proxy-tools missing failing zip integrity assertion for /usr/share/src/gh/*.zip")

    return faults


def uv_transitive_faults(text: str) -> list[str]:
    found = instructions(text)
    agent_stage = stage_slice(found, "agent-base")
    if agent_stage is None:
        return ["expected exactly 1 agent-base stage"]
    faults: list[str] = []
    digests = [line.split("=", 1)[1] for line in agent_stage if line.startswith("ARG UV_CARGO_LOCK_SHA256=")]
    if len(digests) != 1 or not SHA256_RE.fullmatch(digests[0]):
        faults.append("agent-base missing pinned ARG UV_CARGO_LOCK_SHA256=<sha256>")
    runs = [line for line in agent_stage if line.startswith("RUN ") and "/mnt/cargo_notices.py save" in line]
    if len(runs) != 1:
        return [*faults, f"agent-base expected 1 RUN calling cargo_notices.py save, found {len(runs)}"]
    run = runs[0]
    ordered_cmds = (
        'curl -fsSL --retry 8 --retry-all-errors -o /tmp/uv-Cargo.lock "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}/Cargo.lock"',
        'echo "${UV_CARGO_LOCK_SHA256} /tmp/uv-Cargo.lock" | sha256sum -c -',
        '/opt/hermes/.venv/bin/python3 -B /mnt/cargo_notices.py save /tmp/uv-Cargo.lock /usr/share/licenses/uv --root-package uv --exceptions /mnt/cargo-notice-exceptions.txt --strict --reciprocal-src-dir /usr/share/src/uv --workspace-licenses /mnt/uv-workspace-licenses.txt --workspace-base-url "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}"',
        "rm -f /tmp/uv-Cargo.lock",
        "chmod -R u=rwX,go=rX /usr/share/licenses/uv",
        "chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/uv",
        "test ! -e /tmp/uv-Cargo.lock",
    )
    last_pos = -1
    for cmd in ordered_cmds:
        if not stops_the_run(run, cmd):
            faults.append(f"uv notices RUN missing failing command: {cmd}")
            continue
        pos = run.find(cmd)
        if pos <= last_pos:
            faults.append(f"uv notices RUN command out of order: {cmd}")
        last_pos = pos
    if not has_strict_hermes_check(
        run,
        (
            "/usr/share/licenses/uv/README",
            "/usr/share/licenses/uv/workspace/uv-netrc/LICENSE",
            "/usr/share/src/uv/README",
        ),
    ):
        faults.append("uv notices RUN missing strict non-root hermes readability check")
    su_pos = run.find("su -s /bin/sh hermes -c '")
    if su_pos != -1 and su_pos <= last_pos:
        faults.append("uv notices chmod and lockfile checks must precede su -s /bin/sh hermes")
    return faults


class DockerTransitiveNoticesTest(unittest.TestCase):
    def test_gh_and_envoy_dockerfile_contract(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertEqual(gh_and_envoy_faults(text), [])
        mutations = {
            "missing GOSUMDB=off on initial download": text.replace(
                "GOSUMDB=off go-fetch-retry go mod download -json ",
                "go-fetch-retry go mod download -json ",
                1,
            ),
            "missing identify_license build in watcher-builder": text.replace(
                "    go-fetch-retry go -C /licenses build -o /usr/local/bin/identify_license github.com/google/licenseclassifier/v2/tools/identify_license\n",
                "    true\n",
                1,
            ),
            "missing identify_license copy in gh-builder": text.replace(
                "COPY --from=watcher-builder /usr/local/bin/go-licenses /usr/local/bin/identify_license /usr/local/bin/\n",
                "COPY --from=watcher-builder /usr/local/bin/go-licenses /usr/local/bin/go-licenses\n",
                1,
            ),
            "missing set -eu": text.replace("    set -eu; \\\n    GH_MODULE=", "    GH_MODULE=", 1),
            "dropped GH_MODULE_SUM exit 1": text.replace(
                '      echo "the module ${GH_MODULE}@v${GH_VERSION} has sum \'${MODULE_SUM}\', not GH_MODULE_SUM (${GH_MODULE_SUM})" >&2; \\\n'
                "      exit 1; \\",
                '      echo "the module ${GH_MODULE}@v${GH_VERSION} has sum \'${MODULE_SUM}\', not GH_MODULE_SUM (${GH_MODULE_SUM})" >&2; \\\n'
                "      true; \\",
            ),
            "dropped cmp go.mod exit 1": text.replace(
                '      echo "the proxy go.mod for ${GH_MODULE}@v${GH_VERSION} does not match the checked module zip" >&2; \\\n'
                "      exit 1; \\",
                '      echo "the proxy go.mod for ${GH_MODULE}@v${GH_VERSION} does not match the checked module zip" >&2; \\\n'
                "      true; \\",
            ),
            "GH_MODULE_SUM guard after go_tool_notices": text.replace(
                '    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${GH_MODULE_SUM}" ]; then \\\n'
                '      echo "the module ${GH_MODULE}@v${GH_VERSION} has sum \'${MODULE_SUM}\', not GH_MODULE_SUM (${GH_MODULE_SUM})" >&2; \\\n'
                "      exit 1; \\\n"
                "    fi; \\\n",
                "",
            ).replace(
                '      /mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh"; \\\n',
                '      /mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh"; \\\n'
                '    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${GH_MODULE_SUM}" ]; then \\\n'
                '      echo "the module ${GH_MODULE}@v${GH_VERSION} has sum \'${MODULE_SUM}\', not GH_MODULE_SUM (${GH_MODULE_SUM})" >&2; \\\n'
                "      exit 1; \\\n"
                "    fi; \\\n",
            ),
            "suppressed go_tool_notices.sh": text.replace(
                '/mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh";',
                '/mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh" || true;',
            ),
            "bad GH_MODULE_SUM": re.sub(r"(?m)^ARG GH_MODULE_SUM=.*$", "ARG GH_MODULE_SUM=bad", text),
            "stage-wide ENV GOSUMDB=off in gh-builder": text.replace(
                "AS gh-builder\nENV GOTOOLCHAIN=local\n",
                "AS gh-builder\nENV GOTOOLCHAIN=local\nENV GOSUMDB=off\n",
                1,
            ),
            "stage-wide ENV GOSUMDB off in gh-builder": text.replace(
                "AS gh-builder\nENV GOTOOLCHAIN=local\n",
                "AS gh-builder\nENV GOTOOLCHAIN=local\nENV GOSUMDB off\n",
                1,
            ),
            'stage-wide ENV GOSUMDB="off" in gh-builder': text.replace(
                "AS gh-builder\nENV GOTOOLCHAIN=local\n",
                'AS gh-builder\nENV GOTOOLCHAIN=local\nENV GOSUMDB="off"\n',
                1,
            ),
            "stage-wide ENV GOSUMDB='off' in gh-builder": text.replace(
                "AS gh-builder\nENV GOTOOLCHAIN=local\n",
                "AS gh-builder\nENV GOTOOLCHAIN=local\nENV GOSUMDB='off'\n",
                1,
            ),
            "stage-wide ENV FOO=1 GOSUMDB=off in gh-builder": text.replace(
                "AS gh-builder\nENV GOTOOLCHAIN=local\n",
                "AS gh-builder\nENV GOTOOLCHAIN=local\nENV FOO=1 GOSUMDB=off\n",
                1,
            ),
            "export GOSUMDB=off in gh-builder RUN": text.replace(
                "    set -eu; \\\n",
                "    set -eu; \\\n    export GOSUMDB=off; \\\n",
                1,
            ),
            "GOSUMDB=off on go get in gh-builder": text.replace(
                'go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                'GOSUMDB=off go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                1,
            ),
            "GOSUMDB=off with GOPROXY on go get in gh-builder": text.replace(
                'go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                'GOSUMDB=off GOPROXY=https://proxy.golang.org go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                1,
            ),
            "dropped -trimpath on go build in gh-builder": text.replace(
                "go build -trimpath ",
                "go build ",
                1,
            ),
            "respelled go get gh module in gh-builder": text.replace(
                'go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                'go-fetch-retry go get -- "${GH_MODULE}/cmd/gh@v${GH_VERSION}"',
                1,
            ),
            "missing go-fetch-retry copy in gh-builder": text.replace(
                "ARG GH_MIN_GO_VERSION=1.27.5\nCOPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry\n",
                "ARG GH_MIN_GO_VERSION=1.27.5\n",
                1,
            ),
            "lowered GH_MIN_GO_VERSION": text.replace(
                "ARG GH_MIN_GO_VERSION=1.27.5\n",
                "ARG GH_MIN_GO_VERSION=1.27.4\n",
                1,
            ),
            "dropped BUILT_MODULE assignment": text.replace(
                'BUILT_MODULE="$(go version -m /out/gh | awk \'$1 == "mod" { print $2 "@" $3 " " $4 }\')";',
                'BUILT_MODULE="${GH_MODULE}@v${GH_VERSION} ${GH_MODULE_SUM}";',
                1,
            ),
            "dropped BUILT_MODULE exit 1": text.replace(
                '      echo "the Go build information of gh names its module \'${BUILT_MODULE}\', not ${GH_MODULE}@v${GH_VERSION} ${GH_MODULE_SUM}" >&2; \\\n'
                "      exit 1; \\",
                '      echo "the Go build information of gh names its module \'${BUILT_MODULE}\', not ${GH_MODULE}@v${GH_VERSION} ${GH_MODULE_SUM}" >&2; \\\n'
                "      true; \\",
            ),
            "dropped BUILT_GO assignment": text.replace(
                "BUILT_GO=\"$(go version /out/gh | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')\";",
                'BUILT_GO="9.9.9";',
                1,
            ),
            "dropped GH_MIN_GO_VERSION exit 1": text.replace(
                '      echo "gh was built with Go \'${BUILT_GO}\', below the floor ${GH_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \\\n'
                "      exit 1; \\",
                '      echo "gh was built with Go \'${BUILT_GO}\', below the floor ${GH_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \\\n'
                "      true; \\",
            ),
            "dropped test -x /out/gh": text.replace("test -x /out/gh && ", "", 1),
            "missing gh binary copy in proxy-tools": text.replace(
                "COPY --from=gh-builder --chmod=0755 /out/gh /usr/bin/gh\n",
                "",
                1,
            ),
            "missing envoy check": text.replace(
                'python3 -B /mnt/envoy_notices.py check --envoy-version "${ENVOY_VERSION}" --dir /mnt/envoy --binary /usr/local/bin/envoy --rust-notices-dir /usr/share/licenses/envoy/rust &&',
                'python3 -B /mnt/envoy_notices.py check --envoy-version "${ENVOY_VERSION}" --dir /mnt/envoy --binary /usr/local/bin/envoy --rust-notices-dir /usr/share/licenses/envoy/rust || true &&',
            ),
            "missing envoy binary flag": text.replace(
                "--binary /usr/local/bin/envoy --rust-notices-dir /usr/share/licenses/envoy/rust",
                "--rust-notices-dir /usr/share/licenses/envoy/rust",
            ),
            "unpinned Envoy Cargo.lock sha": re.sub(
                r"(?m)^ARG ENVOY_CARGO_LOCK_SHA256=.*$", "ARG ENVOY_CARGO_LOCK_SHA256", text
            ),
            "dropped Envoy Cargo.lock --strict": text.replace(
                "--exceptions /mnt/envoy-cargo-notice-exceptions.txt --strict",
                "--exceptions /mnt/envoy-cargo-notice-exceptions.txt",
            ),
            "dropped proxy 0755 chmod": text.replace(
                "chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/gh /usr/share/src/envoy &&",
                "true &&",
            ),
            "dropped proxy recursive chmod": text.replace(
                "chmod -R u=rwX,go=rX /usr/share/licenses/gh /usr/share/licenses/envoy /usr/share/src/gh /usr/share/src/envoy &&",
                "true &&",
            ),
            "proxy chmod after su hermes": text.replace(
                "    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/gh /usr/share/src/envoy && \\\n"
                "    chmod -R u=rwX,go=rX /usr/share/licenses/gh /usr/share/licenses/envoy /usr/share/src/gh /usr/share/src/envoy && \\\n"
                "    test ! -e /tmp/envoy-Cargo.lock && \\\n"
                "    su -s /bin/sh hermes -c '",
                "    test ! -e /tmp/envoy-Cargo.lock && \\\n"
                "    su -s /bin/sh hermes -c '",
            ).replace(
                "test -r /usr/share/src/envoy/README' &&",
                "test -r /usr/share/src/envoy/README' && \\\n"
                "    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/gh /usr/share/src/envoy && \\\n"
                "    chmod -R u=rwX,go=rX /usr/share/licenses/gh /usr/share/licenses/envoy /usr/share/src/gh /usr/share/src/envoy &&",
            ),
            "negated hermes test": text.replace(
                "test -r /usr/share/src/envoy/README'",
                "! test -r /usr/share/src/envoy/README'",
            ),
            "negated su command": text.replace(
                "su -s /bin/sh hermes -c 'test -r /usr/share/licenses/gh/LICENSE",
                "! su -s /bin/sh hermes -c 'test -r /usr/share/licenses/gh/LICENSE",
            ),
            "grouped hermes fallback": text.replace(
                "su -s /bin/sh hermes -c 'test -r /usr/share/licenses/gh/LICENSE",
                "{ su -s /bin/sh hermes -c 'test -r /usr/share/licenses/gh/LICENSE",
            ),
            "zip assert weakened to pass": text.replace("assert not bad, bad'", "pass'"),
        }
        for name, broken in mutations.items():
            with self.subTest(name):
                self.assertNotEqual(broken, text)
                self.assertNotEqual(gh_and_envoy_faults(broken), [])

    def test_uv_dockerfile_contract(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertEqual(uv_transitive_faults(text), [])
        sha_line = '    echo "${UV_CARGO_LOCK_SHA256}  /tmp/uv-Cargo.lock" | sha256sum -c - && \\\n'
        cargo_line = (
            "    /opt/hermes/.venv/bin/python3 -B /mnt/cargo_notices.py save /tmp/uv-Cargo.lock "
            "/usr/share/licenses/uv --root-package uv --exceptions /mnt/cargo-notice-exceptions.txt "
            "--strict --reciprocal-src-dir /usr/share/src/uv --workspace-licenses /mnt/uv-workspace-licenses.txt "
            '--workspace-base-url "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}" && \\\n'
        )
        mutations = {
            "unpinned Cargo.lock sha": re.sub(r"(?m)^ARG UV_CARGO_LOCK_SHA256=.*$", "ARG UV_CARGO_LOCK_SHA256", text),
            "ignored Cargo.lock sha": text.replace(
                'echo "${UV_CARGO_LOCK_SHA256}  /tmp/uv-Cargo.lock" | sha256sum -c - &&',
                'echo "${UV_CARGO_LOCK_SHA256}  /tmp/uv-Cargo.lock" | sha256sum -c - || true &&',
            ),
            "sha256sum after cargo_notices": text.replace(sha_line + cargo_line, cargo_line + sha_line),
            "lockfile left behind": text.replace("rm -f /tmp/uv-Cargo.lock &&", "true &&"),
            "missing uv workspace licenses flag": text.replace(
                " --workspace-licenses /mnt/uv-workspace-licenses.txt", ""
            ),
            "dropped uv 0755 chmod": text.replace(
                "chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/uv &&",
                "true &&",
            ),
            "dropped uv recursive chmod": text.replace(
                "chmod -R u=rwX,go=rX /usr/share/licenses/uv &&",
                "true &&",
            ),
            "uv chmod after su hermes": text.replace(
                "    chmod -R u=rwX,go=rX /usr/share/licenses/uv && \\\n"
                "    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/uv && \\\n"
                "    test -s /usr/share/licenses/uv/LICENSE-APACHE && test -s /usr/share/licenses/uv/LICENSE-MIT && \\\n"
                "    test -d /usr/share/licenses/uv/third_party && test -s /usr/share/licenses/uv/README && \\\n"
                "    test -s /usr/share/src/uv/README && test ! -e /tmp/uv-Cargo.lock && \\\n"
                "    su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README && test -r /usr/share/licenses/uv/workspace/uv-netrc/LICENSE && test -r /usr/share/src/uv/README' &&",
                "    su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README && test -r /usr/share/licenses/uv/workspace/uv-netrc/LICENSE && test -r /usr/share/src/uv/README' && \\\n"
                "    chmod -R u=rwX,go=rX /usr/share/licenses/uv && \\\n"
                "    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/uv && \\\n"
                "    test -s /usr/share/licenses/uv/LICENSE-APACHE && test -s /usr/share/licenses/uv/LICENSE-MIT && \\\n"
                "    test -d /usr/share/licenses/uv/third_party && test -s /usr/share/licenses/uv/README && \\\n"
                "    test -s /usr/share/src/uv/README && test ! -e /tmp/uv-Cargo.lock &&",
            ),
            "missing --strict": text.replace("--strict --reciprocal-src-dir /usr/share/src/uv", "--reciprocal-src-dir /usr/share/src/uv"),
            "bypassed hermes readability": text.replace(
                "su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README && test -r /usr/share/licenses/uv/workspace/uv-netrc/LICENSE && test -r /usr/share/src/uv/README'",
                "su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README || true'",
            ),
            "negated hermes readability": text.replace(
                "test -r /usr/share/src/uv/README'",
                "! test -r /usr/share/src/uv/README'",
            ),
            "short-circuited su hermes": text.replace(
                "su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README",
                "true || su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README",
            ),
        }
        for name, broken in mutations.items():
            with self.subTest(name):
                self.assertNotEqual(broken, text)
                self.assertNotEqual(uv_transitive_faults(broken), [])

    def test_third_party_docs_list_new_paths(self):
        docs = DOCS_PAGE.read_text(encoding="utf-8")
        for expected in (
            "`/usr/share/licenses/gh/`",
            "`/usr/share/licenses/envoy/`",
            "`/usr/share/licenses/uv/`",
            "`/usr/share/src/gh/`",
            "`/usr/share/src/uv/`",
        ):
            self.assertIn(expected, docs)


if __name__ == "__main__":
    unittest.main()
