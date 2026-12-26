include tags.env

LOCATION ?= us-central1
REPO ?= $(eval REPO := $(LOCATION)-docker.pkg.dev/$(shell gcloud config get core/project)/kube-agents)$(REPO)

BAD_SKILLS := $(wildcard agents/*/defaults/skills/*)

# Base-image overrides for rebuilding where the public registries are
# unreachable. Each names a full mirrored reference without a tag (the tags
# stay pinned in the Dockerfile and images.json); unset ones are simply not
# passed, so an ordinary build is unchanged:
#   make docker-build HERMES_AGENT_IMAGE=registry.example.com/mirror/hermes-agent
# GOLANG_VERSION is the one tag among them: a mirrored golang copy is frozen at
# one patch, and the builder stages run with GOTOOLCHAIN=local, so when a `go`
# directive moves past that patch, a rebuild needs a tag that names a newer one.
# The default names a patch and the digest of its image, so a mirror needs a
# fresh `make mirror-images INCLUDE=build-time` after a Go bump or a refresh of
# the digest, and a build with an older GOLANG_VERSION does not have the fixes
# of that patch. A value passed here can be a tag alone.
# Each list holds it where its Dockerfile declares the arg. It counts from the
# make command line only: the golang image exports an environment variable of
# the same name (a bare version, no `-alpine`), and a build inside such a
# container must not take its builder tag from there.
ifneq ($(filter environment%,$(origin GOLANG_VERSION)),)
override GOLANG_VERSION :=
endif
BASE_IMAGE_VARS := HERMES_AGENT_IMAGE ENVOY_IMAGE GOLANG_IMAGE GOLANG_VERSION UBUNTU_IMAGE DEBIAN_SNAPSHOT_URL DEBIAN_SNAPSHOT
BASE_IMAGE_ARGS := $(foreach v,$(BASE_IMAGE_VARS),$(if $($(v)),--build-arg $(v)=$($(v))))

# The sandbox image is built from a different Dockerfile and shares only the
# Ubuntu base and the Go builder (its yq-builder stage) with those, so it takes
# its own list. Passing the union to both would make every build warn about
# build args the Dockerfile never declares.
SANDBOX_IMAGE_VARS := UBUNTU_IMAGE GOLANG_IMAGE GOLANG_VERSION
SANDBOX_IMAGE_ARGS := $(foreach v,$(SANDBOX_IMAGE_VARS),$(if $($(v)),--build-arg $(v)=$($(v))))

KUBE_PROXY_IMAGE_VARS := GOLANG_IMAGE GOLANG_VERSION DISTROLESS_IMAGE
KUBE_PROXY_IMAGE_ARGS := $(foreach v,$(KUBE_PROXY_IMAGE_VARS),$(if $($(v)),--build-arg $(v)=$($(v))))

HERMES_BRIDGE_IMAGE_VARS := GOLANG_IMAGE GOLANG_VERSION DISTROLESS_IMAGE
HERMES_BRIDGE_IMAGE_ARGS := $(foreach v,$(HERMES_BRIDGE_IMAGE_VARS),$(if $($(v)),--build-arg $(v)=$($(v))))

# What the image reports as its own version. Hermes interpolates it into the
# `User-Agent` of every remote-MCP call, so an image built without it is
# indistinguishable on the wire from any other. Both cloudbuild files, the
# CI deploy and `dev_rebuild_agent.sh` already pass it; these targets are the
# only image entry point that did not, and they publish to $(REPO) like the
# rest. `dev` matches the Dockerfile's own ARG default, so a plain
# `make docker-build` is unchanged.
KUBE_AGENTS_VERSION ?= dev
VERSION_ARG := --build-arg KUBE_AGENTS_VERSION=$(KUBE_AGENTS_VERSION)

.PHONY: default help gosec docker-build docker-build-agents docker-build-credential-proxy docker-build-hermes-bridge docker-build-kube-proxy docker-build-k8s-api-proxy docker-build-github-token-minter docker-build-sandbox docker-smoke-sandbox dev-rebuild-agent mirror-images images-check chart-release-size new-pins prettier-check prettier-write shellcheck lint-python test-python test-python-deps test-bench test-bench-deps bench-case-check recipe-new recipe-check e2e-tests test-e2e-deps validate prompt-check skills-sync skills-continue skills-import skills-refresh skills-generate skills-check skills-status skills-verify-upstream docs-generate docs-check docs-check-generated docs-check-links docs-check-terminology docs-check-audience docs-check-prose docs-check-context-budget docs-check-pr-template docs-check-upgrade-releases docs-check-cron-inventory chart-sync chart-check iac-parity-check cluster-reads-check concurrency-check sqlite-plan-check tfvar-check import-check terraform-test tf-apply tf-destroy fleet-audit-view coverage coverage-merge coverage-check test-integration conformance persona-manifests python-test-durations-refresh python-test-durations-compare

# The agent images this repository builds -- one per `--target` stage in
# deploy/docker/Dockerfile, which is not the same thing as one per directory
# under agents/. This was `$(wildcard agents/*/)`, and every `make` at the
# repository root failed on the first stage it invented:
# `target stage "chat" could not be found`. There is no chat or cluster image.
# agents/chat/ is baked into this image as /opt/defaults (it is the `default`
# profile) and agents/cluster/ as /opt/cluster-template, which the Platform
# Agent scaffolds per cluster at runtime. Adding a genuinely new image means
# adding a Dockerfile stage, so name them here rather than guessing.
AGENTS := platform


default: docker-build

help: ## Display this help.
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n\n"} /^[a-zA-Z_0-9][a-zA-Z_0-9 -]*:.*##/ { printf "  \033[36m%-28s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

# Docker builds
docker-build: docker-build-agents docker-build-credential-proxy docker-build-hermes-bridge docker-build-kube-proxy docker-build-k8s-api-proxy docker-build-github-token-minter docker-build-sandbox ## Build every image this repository ships (the default target).
docker-build-agents: $(foreach agent,$(AGENTS),docker-build-$(agent)) ## Build the agent images (see the AGENTS variable).

.PHONY: $(foreach agent,$(AGENTS),docker-build-$(agent))
# --platform linux/amd64 everywhere the agent images build: deployment targets
# are always amd64 GKE nodes, and the multi-arch bases (hermes-agent, envoy)
# otherwise resolve to the build host — an arm64 machine would silently produce
# an image that crashloops on the cluster (#560).
$(foreach agent,$(AGENTS),docker-build-$(agent)): docker-build-%:
	docker build --platform linux/amd64 $(BASE_IMAGE_ARGS) $(VERSION_ARG) --build-arg HERMES_AGENT_TAG=$(HERMES_AGENT_TAG) --target $* -t $(REPO)/$*-agent:latest -f deploy/docker/Dockerfile .

docker-build-credential-proxy: ## Build the credential-proxy sidecar image.
	docker build --platform linux/amd64 $(BASE_IMAGE_ARGS) $(VERSION_ARG) --build-arg HERMES_AGENT_TAG=$(HERMES_AGENT_TAG) --target credential-proxy -t $(REPO)/credential-proxy:latest -f deploy/docker/Dockerfile .

# The operator takes the bridge sidecar's image from a `platform-agent` image:
# the same registry path and tag, with the name `hermes-bridge`. So
# `docker-build` gives the tag it builds the agent under a bridge too. The
# bridge image is one Go binary on a distroless base and is not built from the
# agent image, so this target stands alone. The context is the a2a module, as
# a2a/Dockerfile.hermes-bridge says.
docker-build-hermes-bridge: ## Build the Hermes bridge sidecar image.
	docker build --platform linux/amd64 $(HERMES_BRIDGE_IMAGE_ARGS) -t $(REPO)/hermes-bridge:latest -f a2a/Dockerfile.hermes-bridge a2a

docker-build-kube-proxy: ## Build the kube-proxy image.
	docker build --platform linux/amd64 $(KUBE_PROXY_IMAGE_ARGS) $(VERSION_ARG) -t $(REPO)/kube-proxy:latest -f deploy/kube-proxy/Dockerfile .

# The stock proxy binary, published for use outside an install. Its Dockerfile
# declares the same base-image args as the kube-proxy one, so it takes that list.
docker-build-k8s-api-proxy: ## Build the k8s-api-proxy image (the stock proxy, which no install runs).
	docker build --platform linux/amd64 $(KUBE_PROXY_IMAGE_ARGS) $(VERSION_ARG) -t $(REPO)/k8s-api-proxy:latest -f deploy/k8s-api-proxy/Dockerfile .

# minty (abcxyz/github-token-minter) compiled from source with the modules of
# deploy/github-token-minter/go.mod. Its Dockerfile declares the same
# base-image args as the kube-proxy one, so it takes that list, and no
# KUBE_AGENTS_VERSION: the binary reports upstream's version.
docker-build-github-token-minter: ## Build the GitHub token minter image (minty, compiled from source).
	docker build --platform linux/amd64 $(KUBE_PROXY_IMAGE_ARGS) -t $(REPO)/github-token-minter:latest -f deploy/github-token-minter/Dockerfile .

# Context is the repository root, not deploy/sandbox: the image ships the same
# credential-proxy client and PATH script the agent image does, and copying
# them into deploy/sandbox to narrow the context is how the two drift apart.
docker-build-sandbox: ## Build the agent shell sandbox image.
	docker build --platform linux/amd64 $(SANDBOX_IMAGE_ARGS) -t $(REPO)/agent-sandbox:latest -f deploy/sandbox/Dockerfile .

# Not folded into docker-build-sandbox: it runs containers and binds a port,
# which a plain build should not do. The script explains why the checks it makes
# cannot be made statically.
docker-smoke-sandbox: docker-build-sandbox ## Build the sandbox image and exercise it over ssh.
	deploy/sandbox/smoke-test.sh $(REPO)/agent-sandbox:latest

dev-rebuild-agent: ## Fast local iteration: rebuild and redeploy an agent image (e.g. make dev-rebuild-agent ARGS="platform").
	@chmod +x scripts/installer/*.sh scripts/dev/*.sh 2>/dev/null || true
	@./scripts/dev/dev_rebuild_agent.sh $(ARGS)

# Copy every image in images.json into a registry of your own, for installs
# that may only pull from an approved one. Run `./scripts/mirror_images.sh
# --help` for the full set of knobs.
mirror-images: ## Mirror the images in images.json into MIRROR_PREFIX (e.g. make mirror-images MIRROR_PREFIX=registry.example.com/kube-agents).
	@./scripts/mirror_images.sh $(ARGS)

chart-release-size: ## Fail when the Helm release record of the chart with its two largest default-off renders on, computed offline as Helm stores it (needs helm and go), is over the threshold scripts/chart_release_size.py states (the Secret Helm keeps it in is capped at 1 MiB, #8800; CI runs this).
	@python3 -I scripts/chart_release_size.py --check

images-check: ## Verify images.json still matches every pin it mirrors, that the Go builder pin matches k8s-operator/go.mod, that the chart renders nothing off a public registry when mirrored, that cert_manager_version matches the cert-manager pins, and that each Dockerfile takes its base images from images.json and checks each curl -o or wget -O download with sha256sum, but for the lines and files that the script names (CI runs this).
	@./hack/check-image-inventory.sh
	@python3 scripts/check_dockerfile_sources.py

# A report and not a check: it exits 0 whatever the pins are, 2 when git cannot
# read the range, and CI does not run it (.agents/rules/dependency_pins.md).
# BASE is the ref the change merges into; without it the script reads
# upstream/main, then origin/main. Only LATEST=1 asks the registries.
NEW_PINS_LATEST_ON := 1
new-pins: ## List the version pins this change introduces (BASE=<ref>, default upstream/main); LATEST=1 also asks each registry for the latest stable release.
	@python3 scripts/check_new_pins.py $(if $(BASE),--base $(BASE)) $(if $(filter $(NEW_PINS_LATEST_ON),$(LATEST)),--latest)

# Prefer an installed `prettier` over `npx prettier`, falling back to npx where
# there is none (CI installs a pinned version first). npx re-resolves the
# package against the npm registry on every invocation, so on a machine whose
# registry is an authenticated mirror these targets failed with an auth error
# even though prettier was installed and on PATH -- which is how the
# formatting check came to be skipped by hand rather than run.
#
# Install the version CI pins (see the Install Prettier step in
# .github/workflows/prettier.yml), e.g. `npm install -g prettier@<that
# version>`. The k8s-operator manifests gate asserts byte-equality against
# that version's output, so a version skew shows up as a check that passes
# locally and fails in CI, or the reverse.
PRETTIER := $(shell command -v prettier 2>/dev/null || echo npx prettier)

prettier-check: ## Check Markdown/YAML formatting (CI runs this).
	$(PRETTIER) --check "**/*.md" "**/*.yaml" "**/*.yml"

prettier-write: ## Reformat all Markdown/YAML in place.
	$(PRETTIER) --write "**/*.md" "**/*.yaml" "**/*.yml"

# Every tracked shell script through shellcheck. The `validate` job in
# .github/workflows/validate.yml runs this target on every pull request with
# the shellcheck release it pins there, so a warning in a tracked script fails
# the merge; run it with that release locally, since a different release
# reports a different set. No `-s`: each shebang decides the dialect, so
# deploy/shared/docker-entrypoint.sh (`#!/bin/sh`) is checked as POSIX sh.
# SC1090 joins SC1091 in the exclude list because scripts/installer/common.sh
# sources a runtime path that `-x` cannot follow; every other finding is fixed
# or carries a `# shellcheck disable=SCnnnn # reason` on the line above, so widening this
# list is how a real finding gets silenced.
#
# The scripts under agents/platform/skills/gke-*/ are linted like the rest. They
# are generated from google/skills plus a patch overlay (scripts/skill_overlay.py;
# AGENTS.md, Skills Guidelines), so a fix, or for a false positive a
# `# shellcheck disable=SCnnnn # reason`, is recorded as a patch and survives
# every sync.
SHELLCHECK_PATHSPEC := *.sh
# third_party/google-skills/ holds byte-identical copies of upstream's skills, which
# are never edited; the generated skills in agents/platform/skills/gke-*/ carry any fix.
SHELLCHECK_SKIP_PATHSPEC := :!third_party/google-skills/*
SHELLCHECK_SEVERITY := warning
SHELLCHECK_EXCLUDE := SC1090,SC1091
# Two workers, not nproc: install.sh alone peaks at ~3.7 GiB RSS in shellcheck
# 0.11.0 (because -x follows sourced installer_common.sh), so a low default
# keeps peak memory safe on 16 GB CI runners. Set SHELLCHECK_JOBS=1 to run
# serially (0 means unbounded in xargs). One file per invocation keeps two
# large scripts from landing in the same batch and lets each process release its
# heap after one file.
SHELLCHECK_JOBS ?= 2
SHELLCHECK_BATCH_SIZE ?= 1

shellcheck: ## Run shellcheck over every tracked .sh file (the upstream copies in third_party/ excepted) at warning severity.
	@command -v shellcheck >/dev/null 2>&1 || { \
		echo "shellcheck needs the shellcheck binary; install the release .github/workflows/validate.yml pins (https://github.com/koalaman/shellcheck/releases) so local and CI findings match"; \
		exit 1; \
	}
	@git ls-files -z '$(SHELLCHECK_PATHSPEC)' $(foreach p,$(SHELLCHECK_SKIP_PATHSPEC),'$(p)') | xargs -0 -P $(SHELLCHECK_JOBS) -n $(SHELLCHECK_BATCH_SIZE) shellcheck -x -S $(SHELLCHECK_SEVERITY) -e $(SHELLCHECK_EXCLUDE)

# ruff's error-only rules: syntax errors (E9), comparisons that are always
# wrong (F63), misplaced control flow (F7) and undefined names (F82) -- the
# class of defect #1413 fixed by hand. tests/test_lint_python.py runs this same
# command, so `make test-python` and `make coverage` already enforce it on
# every pull request; this target is the developer entry point, and the test
# asserts its rule set matches this one. --isolated because the repository has
# no ruff config file and a user-level one must not change the verdict. ruff
# itself comes from requirements-test.txt (`make test-python-deps`).
RUFF_SELECT := E9,F63,F7,F82

lint-python: ## Run ruff's error rules over every Python file (the set tests/test_lint_python.py enforces).
	@python3 -m ruff check --isolated --select $(RUFF_SELECT) .

# Unit tests for every Python helper in the tree, the operator's leader-election
# wrapper (k8s-operator/internal/controller) included. `make -C k8s-operator
# test-python` runs that one too, so operator work stays self-contained; it is
# one small file, so the second run under `make verify` costs nothing. Mostly
# stdlib-only -- the skill helpers shell out to gh/kubectl rather than importing
# SDKs -- but the agent scripts do import a few third party packages, listed in
# requirements-test.txt and installed by `make test-python-deps`. CI installs
# the same file.
#
# The wildcards are what keep this honest: a new skill's tests are picked up
# without editing this file. Several globs rather than one because the tests do
# not all live under skills -- the admin console, the shared agent scripts,
# Chat Agent plugins and hooks, image patches, image build and repository
# tooling in scripts/ each hold their own. scripts/ is here
# because it was not: the tests for the upstream-skill sync sat outside every
# glob, so they had never once run in CI. defaults/hooks is here for the same
# reason -- the plugins glob does not reach it, so the chat_message_audit hook
# was untestable-by-CI however many tests it grew. Discovery is then run once
# per file, rooted at the file's own directory, rather than once over the
# tree, because most of those directories are not packages (incident_context
# is the exception, and discovery rooted there still collects it) --
# `unittest discover` pointed at agents/platform/skills finds nothing and still
# exits 0, which reads as a passing suite. Rooting at the directory also keeps
# deploy/docker, deploy/docker/patches and each deploy/docker/plugins/<name>
# separate, which they must be: those tests import their subject by bare module
# name, which only resolves with their own directory as the discovery root.
#
# tests/integration is the newest entry and the only one that is not a unit
# suite. It ran alone in its own CI job through a probation period, so that a
# flake in a young seam test could not red an already-gating job; it finished
# that period without a single failure, and a tier nothing gates on is a tier
# people learn to merge around. It is deterministic by construction -- real
# components, no model calls -- so it belongs in the sweep the `test-shard` jobs
# run rather than beside it. The one thing that costs: the injector seam shells out
# to `go test`, so every job that expands this list needs a Go toolchain on
# PATH or those tests skip themselves and the sweep reports green without them.
PYTHON_TEST_GLOBS := \
	admin_console/tests/test_*.py \
	agents/*/skills/*/scripts/test_*.py \
	agents/*/scripts/test_*.py \
	agents/platform/scripts/fix_recipes/*/test_*.py \
	agents/*/defaults/plugins/*/test_*.py \
	agents/*/plugins/*/test_*.py \
	agents/*/defaults/hooks/*/test_*.py \
	agentplugins/*/tests/test_*.py \
	deploy/docker/test_*.py \
	deploy/docker/patches/test_*.py \
	deploy/docker/plugins/*/test_*.py \
	deploy/sandbox/test_*.py \
	hack/litellm-tls-check/test_*.py \
	hack/replay-proxy/test_*.py \
	hack/test_*.py \
	k8s-operator/internal/controller/test_*.py \
	mocks/*/test_*.py \
	scripts/test_*.py \
	tests/integration/test_*.py \
	tests/test_*.py \
	tests/memory/test_*.py

PYTHON_TEST_FILES := $(sort $(foreach g,$(PYTHON_TEST_GLOBS),$(wildcard $(g))))
# Snapshot of the default expansion so python_test_emit_files can tell whether a
# wrapper makefile reassigned PYTHON_TEST_FILES (whose origin stays `file`).
PYTHON_TEST_FILES_DEFAULT := $(PYTHON_TEST_FILES)

# The directories those files span. The rest of the repository -- AGENTS.md
# "Where Tests Go", docs/testing-map.md, scripts/test_test_discovery.py --
# calls the wildcards above the PYTHON_TEST_DIRS globs, and that is still what
# they are: a directory is in this list because one of them reached a file in
# it, so a test directory no glob reaches is still missing from here, which is
# what the discovery test reads.
PYTHON_TEST_DIRS := $(sort $(dir $(PYTHON_TEST_FILES)))

# Derived, so it is not an input. While the sweep ran per directory, a
# command-line `PYTHON_TEST_DIRS=tests/` narrowed it to that directory. The
# sweep now reads PYTHON_TEST_FILES and nothing else, so the same override
# would still be accepted -- a command-line value beats the assignment above,
# and the discovery test's wrapper would print it as the whole list -- while
# both targets ran the full tree: the caller asks for one directory and
# silently pays for every file. Refused instead, naming the variable that does
# narrow a run. `file` is the origin the assignment above gives it; a command
# line, an `override`, or `make -e` reads as anything else. The example says
# `echo`, not `ls`: pasted into the next make, `ls` with two or more matches
# and a pipe for stdout prints one path per line, the variable arrives holding
# newlines, and make ends a recipe command at each one -- the first line of
# test-python became an unterminated `if [ -z "tests/test_a.py` and the target
# stopped on a shell syntax error that named neither variable.
ifneq ($(origin PYTHON_TEST_DIRS),file)
$(error PYTHON_TEST_DIRS is derived from PYTHON_TEST_FILES and the sweep does not read it; narrow a run with PYTHON_TEST_FILES instead, for example PYTHON_TEST_FILES="$$(echo tests/test_*.py)")
endif

# What both callers of the sweep below -- test-python and coverage -- export as
# PYTHONPATH, prepended to whatever the caller already has. Declared once
# because the two had already drifted: coverage exported only $(CURDIR), so it
# resolved imports differently from the suite it claims to mirror. Nothing
# depended on the difference yet, which is exactly why it went unnoticed -- the
# coverage target tolerates a failing directory, so a test that needed the
# missing entries would have been swallowed by the "failing test files"
# note. Now that the same run produces the required verdict, that drift would
# read as a test that passes locally under `make test-python` and fails in CI.
#
# Sharing the sweep made the discovery structural; this makes the environment it
# runs in structural too, which is the other half of measuring the same suite.
PYTHON_TEST_PATH := $(CURDIR):$(CURDIR)/agentplugins/lib:$(CURDIR)/agentplugins/pubsub-platform

# The seconds each long test file takes in CI, and the script that orders the
# sweep and splits it into shards from them. xargs feeds the workers in list
# order, and the globs above sort by path, so a long file that sorts late
# started late: on 2026-10-14 (run 38592675526) every other file had finished
# at 16:01:24 and one 182 s file, sorted into the last tenth of the list, ran
# alone until 16:03:32 with three of four workers idle. Longest first closes
# that gap. The order came from a list of heavy files kept here by hand, which
# was a month old on 2026-12-04: the longest file but one sat fifteenth in it,
# and a 120 s file was absent. The durations file is written from the shard
# jobs' logs instead (`make python-test-durations-refresh`, below). A file
# with no entry gets a default weight, and an entry for a file the sweep does
# not hold is not read, so a new, moved or deleted test needs no edit there.
# Both are named from this Makefile's own directory, not $(CURDIR): a wrapper
# makefile can include this one from another working directory (`make -I`),
# and the sweep then takes files relative to that directory.
PYTHON_TEST_MAKEFILE_DIR := $(dir $(lastword $(filter %Makefile,$(MAKEFILE_LIST))))
PYTHON_TEST_DURATIONS ?= $(PYTHON_TEST_MAKEFILE_DIR)scripts/python_test_durations.tsv
PYTHON_TEST_SHARDS_SCRIPT := $(PYTHON_TEST_MAKEFILE_DIR)scripts/python_test_shards.py

# Which part of the sweep this run takes, as `<k>/<n>`: the k-th of n shards.
# CI runs the required job as five shards on five runners and joins their
# coverage after (python-tests.yml). The script packs the files into n shards,
# longest first, each into the shard with the least time so far, so the shards
# take about the same time and each file is in exactly one. On 2026-12-09 the
# recorded durations predict about 370 s for each of five shards, and the
# longest single file takes about 290 s, so that file does not yet set a
# shard's time: six shards are predicted at about 310 s each and seven at
# that file's length, each for one more runner. The default, 1/1, is the
# whole sweep.
PYTHON_TEST_SHARD ?= 1/1
# Kept out of the environment of the tests the sweep runs, or a test that
# drives the Makefile itself (tests/test_python_test_sweep.py) would shard its
# own fixtures. CI sets it in the environment, which `unexport` covers; set on
# make's command line it would also travel in MAKEFLAGS, which `unexport`
# does not cover and tests/_run_make.py drops.
unexport PYTHON_TEST_SHARD
# The word a malformed PYTHON_TEST_SHARD, or a shard that would get no file,
# expands to: BAD_SHARD_WORD of the script. The worker refuses it as a path
# that is not a file, so the shard fails rather than reading green having run
# nothing. A script that cannot run prints it too.
PYTHON_TEST_SHARD_BAD := invalid-PYTHON_TEST_SHARD
# Non-empty only when PYTHON_TEST_FILES still holds its default value from this
# file (not overridden on the command line, via `make -e`, with `override`, or
# by a later assignment in a wrapper makefile). Both `subst` operands carry a
# non-empty sentinel so empty values compare cleanly; `%` is literal to `subst`.
python_test_files_is_default = $(if $(filter file,$(origin PYTHON_TEST_FILES)),$(if $(subst x$(PYTHON_TEST_FILES_DEFAULT)x,,x$(PYTHON_TEST_FILES)x),,$(if $(subst x$(PYTHON_TEST_FILES)x,,x$(PYTHON_TEST_FILES_DEFAULT)x),,1)))
# Prints PYTHON_TEST_FILES one path per line without putting the expanded file
# list into a `sh -c` argument (which Linux caps at MAX_ARG_STRLEN, 128 KiB).
# In the default case the shell expands the short PYTHON_TEST_GLOBS list itself
# and sorts with LC_ALL=C to match Make's `$(sort $(wildcard ...))`, avoiding
# GNU Make 4+'s `$(file ...)` because macOS (installer-tests-bash-floor.yml)
# ships GNU Make 3.81.
python_test_emit_files = $(if $(python_test_files_is_default),for p in $(PYTHON_TEST_GLOBS); do if [ -e "$$p" ] || [ -L "$$p" ]; then printf '%s\n' "$$p"; fi; done | LC_ALL=C sort -u,printf '%s\n' $(PYTHON_TEST_FILES))
# Reads one test path per line on stdin and writes shard `$(1)` (longest first)
# to `$(2)`, or PYTHON_TEST_SHARD_BAD on non-zero exit. Staged through
# `$(2).tmp` so partial stdout from a failing run is discarded.
python_test_write_shard = if python3 $(PYTHON_TEST_SHARDS_SCRIPT) assign $(PYTHON_TEST_DURATIONS) '$(1)' >"$(2).tmp"; then mv "$(2).tmp" "$(2)"; else rm -f "$(2).tmp"; printf '%s\n' '$(PYTHON_TEST_SHARD_BAD)' >"$(2)"; fi
# $(1) is `<k>/<n>`. PYTHON_TEST_FILES reaches the script as words on its
# stdin and never as a make pattern, so a typed PYTHON_TEST_FILES='tests/%' is
# the literal word, which fails the worker's regular-file check. The script
# prints the files it was given and no others, so a run narrowed with
# PYTHON_TEST_FILES="..." runs the files it names.
python_test_shard_files = $(shell out=$$(mktemp -d) || { echo $(PYTHON_TEST_SHARD_BAD); exit 0; }; trap 'rm -rf "$$out"' EXIT INT TERM; $(python_test_emit_files) | { $(call python_test_write_shard,$(1),$$out/shard.list); } && cat "$$out/shard.list" || echo $(PYTHON_TEST_SHARD_BAD))
# The files this shard runs, in the order the workers take them: longest
# first. Kept as a Make-level view for callers and tests (for example
# tests/test_python_test_sweep.py); sweep_python_test_files invokes
# python_test_write_shard directly inside its recipe so the expanded list stays
# out of `sh -c` arguments, runs once per sweep, and does not run under `make -n`.
PYTHON_TEST_SHARD_ORDER = $(call python_test_shard_files,$(PYTHON_TEST_SHARD))

# How many of those files `test-python` and `coverage` run at once. They are
# separate `python3` processes that share nothing -- each cd's into its own
# directory, servers in the seam tier bind port 0, and fixtures go through
# tempfile. The sweep used to run one worker per directory, which cost its
# slowest single directory however many workers there were: on CI's four,
# tests/ alone took ten of the job's twelve minutes while the other three sat
# idle. Per file, the files spread across the workers and the sweep costs
# about the total divided by this number, down to the slowest single file,
# provided the long files start first (python_test_write_shard above).
#
# Set it to 1 to serialise. That is for reproducing a failure you suspect is
# concurrency's doing, or for a machine you need the cores back on -- not for
# readability, since the sweep captures each file's output either way:
#   make test-python PYTHON_TEST_JOBS=1
PYTHON_TEST_JOBS ?= $(shell nproc 2>/dev/null || echo 4)

# The sweep over PYTHON_TEST_FILES that `test-python` and `coverage` both run.
# $(1) is the discovery command, without its pattern, and it is the only thing
# the two callers differ by. The macro appends `-p <file name>` and runs the
# command from the file's directory, so discovery is still rooted where the
# per-directory sweep rooted it -- the import path, the fixture paths and the
# package recursion are what that run gave the file -- and the pattern narrows
# the collection to the one file.
#
# One macro rather than two loops because that mirroring is load-bearing and
# used to be only asserted in a comment: a coverage target that walks the
# files differently measures a different suite than the one that gates, and
# nothing would say so. Sharing the sweep makes it structural.
#
# Contract: leaves `$$failed` set to a space-separated list of the files whose
# command exited non-zero, empty when none did. The caller decides what that
# means -- test-python exits 1, coverage prints a note and carries on.
#
# Two properties the sequential loop had, kept by different means now that the
# files run concurrently. Every file still runs even after another fails:
# xargs keeps going, and each worker records its own verdict in a file because
# a variable assigned in a subprocess cannot come back to the parent. And each
# file's output still arrives as a labelled block, because it is captured to
# its own file and printed afterwards in PYTHON_TEST_FILES order, whatever
# order the shard assignment ran them in -- concurrent
# writers to one stream interleave mid-line and the "==> file" headers stop
# meaning anything. What that costs is progress, and a run killed mid-sweep (a
# CI cancellation, a step timeout) loses the captured output entirely, so each
# worker prints a line as it finishes to leave something behind.
#
# The verdict file is per-file and read as fail-closed: a file whose .rc is
# missing or non-zero counts as failed. One shared append-only file would be
# shorter, but a failed append -- a full TMPDIR, which hundreds of concurrent
# files make likelier than the old loop did -- would silently drop a red file
# and let the gate pass. Absence has to mean failure, not success.
#
# The worker refuses a path that is not a regular file before discovery runs.
# A directory, or a file that is not there, would otherwise reach `discover -p`
# as a pattern that matches nothing, and Python 3.11 exits 0 on an empty
# collection: the file reads green having run nothing. The globs above only
# ever produce files that exist; a hand-typed PYTHON_TEST_FILES=tests/, the
# old per-directory habit on the new variable, is how such a path arrives.
#
# Each file runs with KUBECONFIG set to an empty file of its own. A kubectl or
# helm call that a test leaves unstubbed, and that inherits the file's
# environment, then finds no cluster, on a developer's machine as in CI. A call
# a test starts with an environment of its own is outside this.
# One file per test file, not one for the sweep, so a test that writes a
# context into its KUBECONFIG cannot hand it to a file running beside it.
#
# Each file also runs with a stand-in gcloud first on PATH, in a folder of its
# own. A test that runs gcloud with no stub of its own gets the stand-in: it
# appends its arguments as a line to `calls` in that folder, says so on stderr
# and fails with the code tests/testing/no_live_gcloud.py uses. A record that
# is not empty fails the file, also when its tests passed: a test that
# tolerates the failure here is a test that, run outside this sweep on a
# machine with gcloud, runs the real one with the developer's login. The
# file's block shows the count and the first calls only: an argument can hold
# a project id or an account name. An argument with a newline takes more than
# one line, and the count is then high by those lines. The two files and the
# folder are removed after the file's run, on a failure too, by the worker
# that made the folder and by no other.
# Not seen: a test that builds a PATH of its own without this folder; one that
# names gcloud by an absolute path, or through a link to the stand-in, which
# then writes its record beside the link; and a run outside this sweep, which
# is `test-python` and `coverage` only.
# A test's own gcloud ahead on PATH, or a mock, never reaches the stand-in.
#
# $(1) is interpolated into a single-quoted sh -c string, so it must not contain
# a single quote. It also must not contain a comma: $(call) splits arguments on
# commas before the body ever sees them, so `python3 -c "import os, sys"` would
# arrive silently truncated at the comma. Both callers avoid each.
#
# The whole macro reaches the shell as one `sh -c` argument, and Linux refuses
# any single argument over 128 KiB (MAX_ARG_STRLEN) with "Argument list too
# long" before the shell starts. Neither PYTHON_TEST_FILES nor
# PYTHON_TEST_SHARD_ORDER is interpolated here in the default run: instead the
# recipe writes `all.list` via `python_test_emit_files`, runs
# `PYTHON_TEST_SHARDS_SCRIPT assign` once into `shard.list`, and intersects the
# two with `awk` to preserve PYTHON_TEST_FILES display order, keeping the recipe
# line size independent of the number of test files.
# tests/test_python_test_sweep.py keeps watching the recipe line budget.

# How many recorded gcloud calls a file's block shows: REPORTED_CALLS of
# tests/testing/no_live_gcloud.py, on purpose the same number.
PYTHON_TEST_GCLOUD_SHOWN := 5
# The stand-in's exit code: STAND_IN_EXIT_CODE of tests/testing/no_live_gcloud.py.
PYTHON_TEST_GCLOUD_EXIT := 97
# The line in a file's block above the calls the stand-in recorded.
PYTHON_TEST_GCLOUD_HEADER := gcloud ran with no stub of its own in this file
# The stand-in, as a printf format for the worker below, which sits inside
# single quotes and then inside double quotes: \043 is the hash sign, \042 a
# double quote, \044 a dollar sign, %% a percent sign. It writes:
#   #!/bin/sh
#   printf "%s\n" "$*" >>"${0%/*}/calls"
#   echo "gcloud is not available in the test sweep: stub it in the test" >&2
#   exit 97
PYTHON_TEST_GCLOUD_STAND_IN := \043!/bin/sh\nprintf \042%%s\\\\n\042 \042\044*\042 >>\042\044{0%%/*}/calls\042\necho \042gcloud is not available in the test sweep: stub it in the test\042 >&2\nexit $(PYTHON_TEST_GCLOUD_EXIT)\n

define sweep_python_test_files
work=$$(mktemp -d); \
trap 'rm -rf "$$work"' EXIT INT TERM; \
export work; \
{ $(python_test_emit_files); } >"$$work/all.list" \
	&& [ "$$(wc -l <"$$work/all.list")" -$(if $(python_test_files_is_default),eq,ge) $(words $(PYTHON_TEST_FILES)) ] \
	|| { echo "could not write the test file list"; exit 1; }; \
{ $(call python_test_write_shard,$(PYTHON_TEST_SHARD),$$work/shard.list); } <"$$work/all.list" \
	&& [ -s "$$work/shard.list" ] \
	|| { echo "could not write the shard's file list"; exit 1; }; \
xargs -P $(PYTHON_TEST_JOBS) -I{} sh -c ' \
	file="$$1"; \
	dir="$$(dirname "$$file")"; \
	name="$$(basename "$$file")"; \
	stem="$$work/$$(printf "%s" "$$file" | tr "/" "_")"; \
	made=0; mkdir "$$stem.gcloud" 2>/dev/null && made=1; \
	if ( [ -f "$$file" ] || { echo "not a file: $$file"; exit 1; }; \
	     [ "$$made" = "1" ] || { echo "could not make the stand-in gcloud folder for $$file"; exit 1; }; \
	     : >"$$stem.kubeconfig" && export KUBECONFIG="$$stem.kubeconfig" && \
	     printf "$(PYTHON_TEST_GCLOUD_STAND_IN)" >"$$stem.gcloud/gcloud" && \
	     chmod +x "$$stem.gcloud/gcloud" && export PATH="$$stem.gcloud:$$PATH" && \
	     cd "$$dir" && $(1) -p "$$name" ) >"$$stem.log" 2>&1; then \
		rc=0; \
	else \
		rc=1; \
	fi; \
	if [ "$$made" = "1" ]; then \
		if [ -s "$$stem.gcloud/calls" ]; then \
			rc=1; \
			{ echo "$(PYTHON_TEST_GCLOUD_HEADER): $$(wc -l <"$$stem.gcloud/calls" | tr -d " ") call(s). The first $(PYTHON_TEST_GCLOUD_SHOWN) at most:"; \
			  head -n $(PYTHON_TEST_GCLOUD_SHOWN) "$$stem.gcloud/calls" | sed "s/^/  gcloud /"; } >>"$$stem.log"; \
		fi; \
		rm -f "$$stem.gcloud/gcloud" "$$stem.gcloud/calls"; \
		rmdir "$$stem.gcloud" 2>/dev/null; \
	fi; \
	if [ "$$rc" = "0" ]; then printf "    ok  %s\n" "$$file"; else printf "  FAIL  %s\n" "$$file"; fi; \
	echo "$$rc" >"$$stem.rc" \
' _ {} <"$$work/shard.list"; \
echo; \
awk -v bad='$(PYTHON_TEST_SHARD_BAD)' 'NR==FNR{s[$$0]=1; next} $$0 in s{seen[$$0]=1; print} END{for (k in s) if (!(k in seen)) { if (k == bad) print k; else exit 1 }}' "$$work/shard.list" "$$work/all.list" >"$$work/report.list" \
	|| { echo "could not build the shard's report list"; exit 1; }; \
failed=""; \
while IFS= read -r file; do \
	echo "==> $$file"; \
	stem="$$work/$$(printf "%s" "$$file" | tr "/" "_")"; \
	if [ -f "$$stem.log" ]; then \
		cat "$$stem.log"; \
	else \
		echo "no output captured -- this file never ran"; \
	fi; \
	[ "$$(cat "$$stem.rc" 2>/dev/null)" = "0" ] || failed="$$failed $$file"; \
done <"$$work/report.list"; \
failed=$${failed# }
endef

# The same packages as `import` names rather than distribution names, because
# that is what the preflight below can actually test for: python-dotenv imports
# as `dotenv` and pyyaml as `yaml`.
PYTHON_TEST_IMPORTS := croniter fastapi httpx jsonschema markdown_it mcp dotenv plotly pydantic streamlit uvicorn websockets yaml
# Probes every name in PYTHON_TEST_IMPORTS in one interpreter invocation,
# setting `missing` (space-separated unimportable names) and `probe_rc` (the
# interpreter's exit status; 0 with no fork when PYTHON_TEST_IMPORTS is empty).
# Imports run with fds 1 and 2 discarded while the missing list writes to fd 3,
# matching the per-module `>/dev/null 2>&1` probe even when a package prints on
# import. `SystemExit` with code None or 0 matches a clean `python3 -c` exit.
PYTHON_TEST_IMPORT_PROBE := \
	'import importlib, os, sys' \
	'bad = []' \
	'for mod in sys.argv[1:]:' \
	'    try:' \
	'        importlib.import_module(mod)' \
	'    except SystemExit as exc:' \
	'        if exc.code not in (None, 0):' \
	'            bad.append(mod)' \
	'    except Exception:' \
	'        bad.append(mod)' \
	'with os.fdopen(3, "w") as out:' \
	'    out.write(" ".join(bad))'
python_test_probe_imports = $(if $(strip $(PYTHON_TEST_IMPORTS)),missing="$$(printf '%s\n' $(PYTHON_TEST_IMPORT_PROBE) | python3 - $(PYTHON_TEST_IMPORTS) 3>&1 >/dev/null 2>&1)"; probe_rc=$$?,missing=""; probe_rc=0)

test-python-deps: ## Install the third-party imports `make test-python` needs.
	@python3 -m pip install -r requirements-test.txt

e2e-tests: ## Run the live E2E promotion test suite against the target GKE cluster.
	@./scripts/release/execute_e2e_tests.sh

# Re-recording the durations file the shards are split by (PYTHON_TEST_DURATIONS
# above). The first target downloads the shard jobs' logs of the last
# PYTHON_TEST_DURATIONS_RUNS green push runs of python-tests.yml on main, with
# gh, and writes the file from them; a file's entry is the median of those
# runs. Five, not one: the durations of two single runs of one tree put the
# slowest shard's predicted wall time up to 12 percent apart, and the medians
# of two or three runs under 2 (REFRESH_MARGIN_PERCENT has the measure and the
# figures). The second says whether the result is worth a pull request: it
# prints each shard's predicted wall seconds, on PYTHON_TEST_CI_JOBS workers,
# for the split the file at PYTHON_TEST_DURATIONS_REF gives and for the split
# the working tree's file gives, and `refresh=true` when the slowest shard of
# the first is more than REFRESH_MARGIN_PERCENT of
# scripts/python_test_shards.py longer than the slowest shard of the second.
# Wall seconds, not the sum of the files' seconds: a shard runs its files on
# that many workers and cannot end before its longest file does. The first target fails, and writes nothing,
# when fewer runs than asked for have one green job for each shard. The two scripts'
# docstrings have the rules. PYTHON_TEST_CI_SHARDS is the number of shards
# python-tests.yml runs: a run with another number is not read, and
# tests/test_python_test_durations_refresh.py holds it to the workflow's
# matrix. python-test-durations-refresh.yml runs both targets each week, and
# when a person starts it, and opens an issue that names the file's artifact on `refresh=true`.
# PYTHON_TEST_CI_JOBS is what PYTHON_TEST_JOBS comes to in a shard job:
# python-tests.yml does not set it, so it is `nproc` on the job's runner, which
# is eight on the self-hosted pool (four on the GitHub-hosted runner a fork
# gives them). The value here is for a person's machine;
# python-test-durations-refresh.yml, whose job runs on a GitHub-hosted runner,
# names the same number itself and hands it to its issue job. Two tests hold
# the rest: tests/test_open_python_test_durations_issue.py that number to this
# default, and tests/test_python_test_durations_refresh.py this default to
# the shard job's cores and python-tests.yml to not setting the variable. The
# prediction is of the sweep alone, and close only in-sample: with four workers it was within 3 s under and 29 s over each
# shard job's sweep when the job was predicted from its own log's times; from
# the recorded medians of several runs a job can sit tens of seconds off, and
# the job's step also combines its coverage data, which the prediction
# does not count (`shard_wall_seconds` in the script has the figures).
PYTHON_TEST_CI_SHARDS ?= 5
PYTHON_TEST_CI_JOBS ?= 8
PYTHON_TEST_DURATIONS_RUNS ?= 5
PYTHON_TEST_DURATIONS_REF ?= HEAD
PYTHON_TEST_DURATIONS_REFRESH_SCRIPT := $(PYTHON_TEST_MAKEFILE_DIR)scripts/python_test_durations_refresh.py

python-test-durations-refresh: ## Re-record the Python test durations file from the shard logs of the last PYTHON_TEST_DURATIONS_RUNS green runs on main (needs gh).
	@python3 $(PYTHON_TEST_DURATIONS_REFRESH_SCRIPT) record $(PYTHON_TEST_DURATIONS) '$(PYTHON_TEST_DURATIONS_RUNS)' '$(PYTHON_TEST_CI_SHARDS)'
	@echo "Wrote $(PYTHON_TEST_DURATIONS); 'make python-test-durations-compare' prints what it changes."

python-test-durations-compare: ## Print each shard's predicted wall time before and after a re-record of the durations file, and whether the change is past the margin.
	@$(python_test_emit_files) | python3 $(PYTHON_TEST_DURATIONS_REFRESH_SCRIPT) compare '$(PYTHON_TEST_DURATIONS_REF)' $(PYTHON_TEST_DURATIONS) '$(PYTHON_TEST_CI_SHARDS)' '$(PYTHON_TEST_CI_JOBS)'

test-e2e-deps: ## Install dependencies required to run the E2E test suite.
	@python3 -m pip install -r tests/e2e/requirements.txt

# gosec over every Go module: the scan CI runs on each module, in one local
# target. hack/gosec/go.mod is the one pin (a tool-only module with no Go
# source), so the binary is built there once and run from each module's own
# directory: `go -C hack/gosec run` would run in `hack/gosec` (which has no
# Go source) instead of the target module, since `-C` is also the directory
# the program starts in. The operator excludes G703 and G706:
# both take os.Args and os.Getenv as taint sources, and every flag the
# operator and k8s-event-watcher read is rendered by the operator into their
# own Deployments, inside the trust boundary (the workflow that scans the
# operator carries the same list and the full reasoning;
# tests/test_gosec_in_module_checks.py holds the two lists equal). The other
# modules exclude nothing. Not part of `verify`: a cold build and scan take
# minutes.
# Tool-pin-only Go modules hold no Go code of their own (hack/gosec pins
# gosec; hack/licenses pins go-licenses for notice generation;
# deploy/github-token-minter pins upstream minty modules), so gosec and verify
# skip them along with foreign directories.
GO_TOOL_PIN_MODULES := hack/gosec hack/licenses deploy/github-token-minter
GO_FOREIGN_MODULE_DIRS := node_modules .claude testdata
GOSEC_PIN_MODULE := hack/gosec
GOSEC_BIN := $(CURDIR)/$(GOSEC_PIN_MODULE)/bin/gosec
GOSEC_OPERATOR_MODULE := k8s-operator
GOSEC_OPERATOR_EXCLUDE := G703,G706
# Discovered lazily from git so adding a Go module needs no list update here
# and targets that do not touch Go modules never shell out to git at parse time.
GO_MODULES = $(sort $(filter-out $(GO_TOOL_PIN_MODULES),$(patsubst %/,%,$(dir $(shell git ls-files -- 'go.mod' '*/go.mod' $(foreach d,$(GO_FOREIGN_MODULE_DIRS),':!$(d)/*' ':!*/$(d)/*'))))))
GOSEC_UNEXCLUDED_MODULES = $(filter-out $(GOSEC_OPERATOR_MODULE),$(GO_MODULES))

gosec: ## Run gosec from hack/gosec/go.mod's pin over every Go module, the scan CI runs on each.
	@modules="$(GOSEC_UNEXCLUDED_MODULES)"; \
	if [ -z "$$modules" ]; then echo "ERROR: no Go modules discovered (is this a git checkout?)" >&2; exit 1; fi; \
	echo "==> build gosec"; (cd "$(GOSEC_PIN_MODULE)" && go build -o "$(GOSEC_BIN)" github.com/securego/gosec/v2/cmd/gosec) || exit 1; \
	echo "==> gosec ($(GOSEC_OPERATOR_MODULE))"; (cd "$(GOSEC_OPERATOR_MODULE)" && "$(GOSEC_BIN)" -exclude=$(GOSEC_OPERATOR_EXCLUDE) ./...) || exit 1; \
	for m in $$modules; do \
		echo "==> gosec ($$m)"; (cd "$$m" && "$(GOSEC_BIN)" ./...) || exit 1; \
	done

# One command for "is this branch landable": everything a PR must pass, ordered
# so the cheapest check fails first.
#
# Added because the answer used to be three commands nobody could remember, and
# a handoff doc had to carry the recipe. If you add a suite, add it here.
# test-bench is deliberately not here: its deps target installs bench/
# editable, which pulls devops-bench from a pinned git SHA over the network.
# verify stays offline-runnable; the bench suite gates in CI (bench-tests job)
# and runs locally with `make test-bench`.
.PHONY: verify
verify: ## Run everything a PR must pass offline: go build, go vet, go test, python tests, the conformance suite, the Terraform module tests. gosec is separate (`make gosec`); the bench suite needs network; run `make test-bench` separately.
	@modules="$(GOSEC_UNEXCLUDED_MODULES)"; \
	if [ -z "$$modules" ]; then echo "ERROR: no Go modules discovered (is this a git checkout?)" >&2; exit 1; fi; \
	for m in $(GOSEC_OPERATOR_MODULE) $$modules; do \
		echo "==> go build ($$m)"; (cd "$$m" && go build -o /dev/null ./...) || exit 1; \
		echo "==> go vet ($$m)";   (cd "$$m" && go vet ./...)   || exit 1; \
		echo "==> go test ($$m)";  (cd "$$m" && go test ./...)  || exit 1; \
	done
	@echo "==> python (k8s-operator)"; $(MAKE) --no-print-directory -C k8s-operator test-python
	@echo "==> python (everything else)"; $(MAKE) --no-print-directory test-python
	@echo "==> conformance"; $(MAKE) --no-print-directory conformance
	@echo "==> terraform test"; $(MAKE) --no-print-directory terraform-test
	@echo "==> verify OK"

test-python: ## Run every Python unit-test file in PYTHON_TEST_FILES, the operator's included.
	@if [ "$(words $(PYTHON_TEST_FILES))" -eq 0 ]; then \
		echo "Error: PYTHON_TEST_FILES is empty (PYTHON_TEST_GLOBS matched no test_*.py files)."; \
		echo "Either the tests moved or the globs are stale -- failing rather than reporting success."; \
		exit 1; \
	fi
# Named up front rather than left to surface as an ImportError inside one
# file's discovery, where a missing package reads like a broken test. This
# is a warning and not a hard stop because the two failures are independent: a
# machine that cannot install `mcp` can still run every other file, and
# refusing to start would throw away that signal to report something the
# developer already knows. The exit status below still fails, so CI cannot go
# green on a suite whose modules never imported. Probed once before exporting
# PYTHONPATH and reused in the failure footer so the sweep does not repeat the
# import check.
#
# Every file runs even after one fails, and the failures are named again at
# the end. This loop was `set -e` over a plain `for` of directories, which
# stopped at the first failing one -- and since the list is sorted,
# agents/platform/scripts failing meant deploy/docker/patches (the largest
# suite in the repository, 599 tests) never ran at all, while the output still
# ended in a familiar-looking failure. A red run that hides four green
# directories is survivable; one that hides an untested directory is not.
#
# Both survive the move to concurrency; sweep_python_test_files says how.
	@$(python_test_probe_imports); \
	if [ "$$probe_rc" -ne 0 ]; then \
		echo "Warning: import preflight exited abnormally (status $$probe_rc); missing third-party imports could not be checked."; \
		echo; \
	elif [ -n "$$missing" ]; then \
		echo "Warning: missing third-party imports: $$missing"; \
		echo "         The agent scripts import these at module scope, so the test"; \
		echo "         modules that import those scripts will fail to load."; \
		echo "         Install them with:  make test-python-deps"; \
		echo; \
	fi; \
	export PYTHONPATH="$(PYTHON_TEST_PATH):$${PYTHONPATH:-}"; \
	$(call sweep_python_test_files,python3 -m unittest discover); \
	if [ -n "$$failed" ]; then \
		echo; \
		echo "Failing test files: $$failed"; \
		if [ "$$probe_rc" -ne 0 ]; then \
			echo "Import preflight exited abnormally (status $$probe_rc) -- run: make test-python-deps"; \
		elif [ -n "$$missing" ]; then \
			echo "Missing third-party imports: $$missing -- run: make test-python-deps"; \
		fi; \
		exit 1; \
	fi

# Coverage runs the same suite the same way -- literally the same sweep as
# test-python, through sweep_python_test_files, with `coverage run` in place of
# `python3`. That mirroring is the point: a coverage target that discovers tests
# any other way measures a different suite. Two things differ. COVERAGE_ROOT
# pins the measured tree to the repository root (the sweep cd's into each
# file's directory, and .coveragerc reads the variable because `source` cannot
# be relative from seventeen places), and COVERAGE_FILE parks every per-file
# data file in one place for `coverage combine`. By default a failing file is
# reported but does not stop the measurement, so a red file cannot hide the
# number for the others.
#
# Concurrency needs nothing extra here: .coveragerc already sets parallel = True,
# so each process writes its own data file suffixed with host and pid and the
# `coverage combine` below merges them. That setting was there for the
# per-directory loop, and it is the same property concurrent files need; the
# data files multiply from a few dozen to a few hundred, which combine absorbs.
#
# COVERAGE_STRICT=1 makes the target fail at the end when any file failed,
# which is what lets one run serve as both the verdict and the meter. CI's
# shard jobs set it, and the required job sets it again on coverage-merge over
# the shards' joined lists, so the verdict and the number come from one execution
# rather than a measured run beside an unmeasured one on the same interpreter.
# The default stays 0 because
# a local run against a tree with known-red files should still print a
# total. The failing list travels through a file because each recipe line is its
# own shell: the sweep leaves `$$failed` set in the shell that called it, and
# the check at the bottom of the target runs in a different one.
COVERAGE_DIR := .coverage-data
# Root directory passed to `.coveragerc` (`source = ${COVERAGE_ROOT-.}`). Simple
# assignment (`:=`) ignores an exported COVERAGE_ROOT from an enclosing
# `make coverage`, while a command-line override lets tests point a nested run
# at a small fixture directory instead of walking the whole repository.
COVERAGE_ROOT := $(CURDIR)
COVERAGE_STRICT ?= 0
# Skip `coverage xml` and `coverage report` after `coverage combine`. CI's
# shard jobs set this in the environment: each shard uploads only its combined
# `.coverage` and `failed-files.txt` for `coverage-merge`, which produces the
# merged XML and total. `unexport` keeps it out of test environments (the same
# way PYTHON_TEST_SHARD is unexported above).
COVERAGE_SKIP_REPORT ?= 0
unexport COVERAGE_SKIP_REPORT
COVERAGE_FAILED_FILE := failed-files.txt
# Named rather than written literally in the four places below so a test can
# point one run's output somewhere else. tests/ is itself a PYTHON_TEST_DIR, so
# a test that invoked this target with the defaults would `rm -rf` the data
# directory of the very sweep it is running inside -- concurrently, and with no
# error, leaving the outer run to combine whatever survived.
COVERAGE_XML ?= coverage.xml
COVERAGE_GO_XML ?= coverage-go.xml

coverage: ## Measure unit-test coverage; writes coverage.xml (and coverage-go.xml when tooling allows).
	@rm -rf $(COVERAGE_DIR) $(COVERAGE_XML) $(COVERAGE_GO_XML)
	@mkdir -p $(COVERAGE_DIR)
	@if [ "$(words $(PYTHON_TEST_FILES))" -eq 0 ]; then \
		echo "ERROR: PYTHON_TEST_FILES expanded to nothing; the globs above are stale."; \
		exit 1; \
	fi
# Validated here rather than beside the gate it controls, which runs last: a
# typo would otherwise cost the whole suite before saying so. Anything but 0 or
# 1 is refused instead of guessed -- every truthy-looking spelling (true, yes,
# on) reads as "not 1" to the test below, which turns the gate off silently and
# is the one failure this flag exists to prevent.
	@case "$(COVERAGE_STRICT)" in \
		0|1) ;; \
		*) echo "ERROR: COVERAGE_STRICT must be 0 or 1, got '$(COVERAGE_STRICT)'."; \
		   exit 1;; \
	esac
	@case "$(COVERAGE_SKIP_REPORT)" in \
		0|1) ;; \
		*) echo "ERROR: COVERAGE_SKIP_REPORT must be 0 or 1, got '$(COVERAGE_SKIP_REPORT)'."; \
		   exit 1;; \
	esac
# The same single-process preflight test-python runs (python_test_probe_imports),
# and here for the same reason: a missing package surfaces as an ImportError
# inside one file's discovery, where it reads like a broken test rather than a
# missing install. A warning, not a hard stop -- the sweep's own exit status is
# what fails the run. It also keeps PYTHON_TEST_IMPORTS exercised by CI: this
# target is the one CI invokes, so without this the list could drift out of step
# with requirements-test.txt and nothing would notice.
	@$(python_test_probe_imports); \
	if [ "$$probe_rc" -ne 0 ]; then \
		echo "Warning: import preflight exited abnormally (status $$probe_rc); missing third-party imports could not be checked."; \
		echo; \
	elif [ -n "$$missing" ]; then \
		echo "Warning: missing third-party imports: $$missing"; \
		echo "         Install them with:  make test-python-deps"; \
		echo; \
	fi
	@export COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage"; \
	export PYTHONPATH="$(PYTHON_TEST_PATH):$${PYTHONPATH:-}"; \
	$(call sweep_python_test_files,python3 -m coverage run --rcfile=$(CURDIR)/.coveragerc -m unittest discover); \
	if [ -n "$$failed" ]; then \
		echo "Note: failing test files (their coverage is still recorded): $$failed"; \
	fi; \
	printf '%s' "$$failed" > $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE)
	@COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
		python3 -m coverage combine --rcfile=$(CURDIR)/.coveragerc
	@if [ "$(COVERAGE_SKIP_REPORT)" = "1" ]; then \
		echo "Skipping coverage XML and report (COVERAGE_SKIP_REPORT=1)."; \
	else \
		COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
			python3 -m coverage xml --rcfile=$(CURDIR)/.coveragerc -o $(COVERAGE_XML) && \
		COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
			python3 -m coverage report --rcfile=$(CURDIR)/.coveragerc | grep '^TOTAL'; \
	fi
# The Go half is best-effort: it needs gocover-cobertura for the XML diff-cover
# reads, and the operator's envtest binaries to run at all. CI skips it with
# COVERAGE_SKIP_GO=1 because k8s-operator-test.yml already runs that suite.
# -coverpkg=./... matters: without it, packages with no test files of their own
# drop out of the denominator and the number reads ~10 points high.
	@if [ "$(COVERAGE_SKIP_GO)" = "1" ]; then \
		echo "Skipping Go coverage (COVERAGE_SKIP_GO=1)."; \
	elif ! command -v gocover-cobertura >/dev/null 2>&1; then \
		echo "Skipping Go coverage: gocover-cobertura not installed."; \
		echo "  go install github.com/boumenot/gocover-cobertura@latest"; \
	else \
		$(MAKE) -C k8s-operator setup-envtest && \
		(cd k8s-operator && \
			ENVTEST_V="$$(sed -n 's/^ENVTEST_K8S_VERSION ?= //p' Makefile)" && \
			test -n "$$ENVTEST_V" && \
			KUBEBUILDER_ASSETS="$$(bin/setup-envtest use "$$ENVTEST_V" --bin-dir bin -p path)" && \
			test -n "$$KUBEBUILDER_ASSETS" && \
			KUBEBUILDER_ASSETS="$$KUBEBUILDER_ASSETS" \
			go test -coverpkg=./... $$(go list ./... | grep -v /e2e) -coverprofile=$(CURDIR)/$(COVERAGE_DIR)/go-cover.out && \
			gocover-cobertura < $(CURDIR)/$(COVERAGE_DIR)/go-cover.out > $(COVERAGE_GO_XML)) \
		|| echo "Go coverage failed; the Python half above is unaffected."; \
	fi
# The envtest version is read from k8s-operator/Makefile's own pin rather than
# repeated here: a hardcoded copy drifted once already (1.31.0 against the
# operator's 1.36.0), and the empty-string failure mode -- setup-envtest
# failing, KUBEBUILDER_ASSETS="" exported, every suite red, all of it
# swallowed by the || echo above -- is why both reads are guarded with test -n.
#
# The strict gate, last in the target on purpose: combine (and, unless
# COVERAGE_SKIP_REPORT=1, xml and report) have all run by the time it fails, so
# a red run still leaves the combined .coverage (and coverage.xml when
# reporting) on disk for the CI job to upload and the coverage comment to be
# posted from.
	@if [ "$(COVERAGE_STRICT)" = "1" ] && [ -s $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE) ]; then \
		echo "FAIL (COVERAGE_STRICT=1) -- failing test files: $$(cat $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE))"; \
		exit 1; \
	fi

# The coverage directories the shards' CI jobs upload, each with the shard's
# combined .coverage and its failed-files list. CI uploads one per shard per run
# attempt (python-coverage-shard-<N>-attempt-<A>), downloads them under
# COVERAGE_DIR, and keeps each shard's latest attempt under the bare name
# python-coverage-shard-<N> (scripts/coverage_shard_attempts.py) before it runs
# coverage-merge.
COVERAGE_SHARD_DIRS ?= $(wildcard $(COVERAGE_DIR)/python-coverage-shard-*)
# How many shard directories coverage-merge requires; CI passes its shard count.
COVERAGE_SHARD_COUNT ?= 1

coverage-merge: ## Join the coverage the sharded `make coverage` runs left in COVERAGE_SHARD_DIRS: one coverage.xml, one total, and COVERAGE_STRICT over every shard's failing files.
# The same refusal as in `coverage`, for the same reason: a truthy-looking
# spelling would read as "not 1" to the gate below and pass a red list.
	@case "$(COVERAGE_STRICT)" in \
		0|1) ;; \
		*) echo "ERROR: COVERAGE_STRICT must be 0 or 1, got '$(COVERAGE_STRICT)'."; \
		   exit 1;; \
	esac
	@found=$(words $(COVERAGE_SHARD_DIRS)); \
	if [ "$$found" != "$(COVERAGE_SHARD_COUNT)" ]; then \
		echo "ERROR: expected $(COVERAGE_SHARD_COUNT) shard coverage directories under $(COVERAGE_DIR), found $$found: $(COVERAGE_SHARD_DIRS)"; \
		exit 1; \
	fi; \
	for dir in $(COVERAGE_SHARD_DIRS); do \
		[ -f "$$dir/.coverage" ] || { echo "ERROR: $$dir holds no .coverage data"; exit 1; }; \
		[ -f "$$dir/$(COVERAGE_FAILED_FILE)" ] || { echo "ERROR: $$dir holds no $(COVERAGE_FAILED_FILE)"; exit 1; }; \
	done
# Fail-closed on the shards' verdicts as well as on their data: a shard whose
# list is missing counts as failed above, and the lists are joined here for the
# strict gate below, so a red file in any shard reds the joined check.
	@for dir in $(COVERAGE_SHARD_DIRS); do cat "$$dir/$(COVERAGE_FAILED_FILE)"; printf ' '; done \
		| tr -s ' ' | sed 's/^ //; s/ $$//' > $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE)
	@COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
		python3 -m coverage combine --keep --rcfile=$(CURDIR)/.coveragerc $(addsuffix /.coverage,$(COVERAGE_SHARD_DIRS))
	@COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
		python3 -m coverage xml --rcfile=$(CURDIR)/.coveragerc -o $(COVERAGE_XML)
	@COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
		python3 -m coverage report --rcfile=$(CURDIR)/.coveragerc | grep '^TOTAL'
	@if [ "$(COVERAGE_STRICT)" = "1" ] && [ -s $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE) ]; then \
		echo "FAIL (COVERAGE_STRICT=1) -- failing test files: $$(cat $(COVERAGE_DIR)/$(COVERAGE_FAILED_FILE))"; \
		exit 1; \
	fi

# 55 is a deliberately loose placeholder: the real floor gets committed from the
# first green CI run of the coverage the `test` job joins from the shards, not from a laptop
# measurement, because CI's Python and dependency set produce a different number.
COVERAGE_FLOOR ?= 55

coverage-check: ## Fail if total Python coverage is below COVERAGE_FLOOR. Run `make coverage` first.
	@if [ ! -f $(COVERAGE_DIR)/.coverage ]; then \
		echo "No coverage data. Run: make coverage"; \
		exit 1; \
	fi
	@COVERAGE_ROOT="$(COVERAGE_ROOT)" COVERAGE_FILE="$(CURDIR)/$(COVERAGE_DIR)/.coverage" \
		python3 -m coverage report --rcfile=$(CURDIR)/.coveragerc --fail-under=$(COVERAGE_FLOOR) >/dev/null \
		&& echo "Coverage is at or above the $(COVERAGE_FLOOR)% floor." \
		|| { echo "Coverage fell below the $(COVERAGE_FLOOR)% floor."; exit 1; }

# bench/tests is the one Python suite that cannot join PYTHON_TEST_DIRS: it is
# pytest-native (fixtures, parametrize), and `unittest discover` collects two
# of its tests and errors on both. So it runs under its own target, and
# scripts/test_test_discovery.py keeps the exclusion explicit rather than an
# accident of the globs above.
# pyyaml is a test-only dependency and is named here rather than in bench's
# runtime `dependencies`: the harness never parses a task.yaml itself (devops-
# bench does that before any of this package is imported). One test reads the
# specs directly -- the roster-collision sweep in tests/test_verifiers.py,
# which has to see every task's phrases at once -- so the parser belongs with
# the test runner. pytest-xdist is what `test-bench` spreads the suite over
# the cores with. Keep in step with bench/pyproject.toml's `dev` group.
#
# The install is retried because the devops-bench pin is a git clone from
# github.com, and pip retries its HTTP downloads but not that clone: one
# GitHub-side 504 on it failed a pull request's bench job outright, and a
# re-run of the same tree passed. Three attempts a fixed few seconds apart
# absorb a single bad transfer and little more; each failed attempt is
# announced on stderr, and the last still exits non-zero so a genuine error --
# a broken pin, a missing build backend -- stays an error. The loop has the
# shape of k8s-operator/Makefile's envtest-use macro, with a fixed delay in
# place of its doubling one, and checks its tunables before reading them for
# the reason given there: an empty override would otherwise defeat the
# ceiling and the loop would retry forever. The check is for a run of digits
# rather than `test`'s integer grammar, which admits a sign or trailing
# whitespace ("5 ", "-0") that `sleep` rejects; the rejected sleep would then
# be a message on stderr and no pause, and every attempt would land in the
# same bad second. BENCH_PIP exists so a test can point the recipe at a stub
# and count invocations offline.
BENCH_DEPS_INSTALL_ATTEMPTS ?= 3
BENCH_DEPS_RETRY_DELAY_SECONDS ?= 5
BENCH_PIP ?= python3 -m pip

test-bench-deps: ## Install what `make test-bench` needs: bench/ editable plus pytest, pytest-xdist and pyyaml. Resolves devops-bench from the git SHA pinned in bench/pyproject.toml, so the first run needs network; the install is retried up to BENCH_DEPS_INSTALL_ATTEMPTS times.
	@attempts="$(BENCH_DEPS_INSTALL_ATTEMPTS)"; \
	delay="$(BENCH_DEPS_RETRY_DELAY_SECONDS)"; \
	bad=0; \
	case "$$attempts" in ''|*[!0-9]*) bad=1;; *) [ "$$attempts" -ge 1 ] || bad=1;; esac; \
	case "$$delay" in ''|*[!0-9]*) bad=1;; esac; \
	if [ "$$bad" -ne 0 ]; then \
		echo "Error: BENCH_DEPS_INSTALL_ATTEMPTS must be a whole number of at least 1 and BENCH_DEPS_RETRY_DELAY_SECONDS one of at least 0, digits only; got '$$attempts' and '$$delay'." >&2; \
		exit 1; \
	fi; \
	attempt=1; \
	while :; do \
		if $(BENCH_PIP) install -e bench/ pytest pytest-xdist pyyaml; then \
			exit 0; \
		fi; \
		if [ "$$attempt" -ge "$$attempts" ]; then \
			echo "Error: bench deps install failed after $$attempts attempts." >&2; \
			exit 1; \
		fi; \
		echo "bench deps install attempt $$attempt of $$attempts failed; retrying in $${delay}s" >&2; \
		sleep "$$delay"; \
		attempt=$$((attempt + 1)); \
	done

# How many pytest-xdist workers `test-bench` runs, each a `python3` of its own
# that takes the next test when it is free. In one process the suite took 12
# to 15 minutes of the required check, on one of the runner's four cores.
# tests/test_bench_test_workers.py holds the recipe's `-n`. The default is the count the sweep above uses, not xdist's `auto`,
# which counts physical cores where psutil is installed. Set it to 0 to run in
# one process, in file order, to reproduce a failure you suspect the workers
# or the order of:
#   make test-bench BENCH_TEST_JOBS=0
BENCH_TEST_JOBS ?= $(PYTHON_TEST_JOBS)

test-bench: ## Run the bench harness tests under pytest, on BENCH_TEST_JOBS pytest-xdist workers.
	@python3 -m pytest -n $(BENCH_TEST_JOBS) bench/tests/

# The harness-scale measurement (docs/designs/agent-harness-bottlenecks.md). SCALE_CONFIG is a plan
# file; the target project and clusters come from it and from SCALE_* in the environment
# (SCALE_PROJECT_ID is required for scale-run). The data file is the plan's target.data_file.
SCALE_CONFIG ?= bench/scale/phase1.yaml

.PHONY: scale-plan scale-run
scale-plan: ## Print the harness-scale measurement matrix for SCALE_CONFIG (default bench/scale/phase1.yaml).
	@cd bench && python3 -m kube_agents_bench.scale.runner plan $(abspath $(SCALE_CONFIG))

scale-run: ## Run the harness-scale measurement in SCALE_CONFIG against the target in SCALE_*, resuming from its data file.
	@cd bench && python3 -m kube_agents_bench.scale.runner run $(abspath $(SCALE_CONFIG))

# A broken bench case otherwise costs a full presubmit to discover: provision,
# deploy, run the agent, score, read the log. Most of the ways a task.yaml is
# broken are static -- an unknown domain slug, a fixture role the seeded fleet
# never planted, a check with no assertion, a case in no TASKS entry -- so they
# fail here in a second instead. The same rules gate in CI through
# scripts/test_task_registration.py (the tree-level scans, the sanitizer and
# the run-record guard, as assertions of their own there); this target is the
# fast path to them. One rule loads each check entry with the harness's own
# parser, which is in the bench package (`make test-bench-deps`): without this
# checkout's package, or with one whose installed data is behind
# bench/pyproject.toml, it does not run and the last line of the output says
# so, and its gate in CI is bench/tests/test_case_entries_load.py.
bench-case-check: ## Validate every bench task.yaml against the case-format contract (no cluster).
	@python3 -c "import yaml" 2>/dev/null || { \
		echo "bench-case-check needs PyYAML: python3 -m pip install pyyaml (or make test-python-deps)"; \
		exit 1; \
	}
	@python3 scripts/validate_bench_cases.py

# The fix recipes (agents/platform/scripts/fix_recipes/). recipe-check flags a
# change that edits a recipe and the shared plumbing beside it when given
# RECIPE_CHECK_BASE, the commit to compare against; CI passes the pull
# request's base.
RECIPE_CHECK_BASE ?=
recipe-new: ## Scaffold a fix recipe: make recipe-new KIND=<audit check id>.
	@test -n "$(KIND)" || { echo "usage: make recipe-new KIND=<audit check id>"; exit 1; }
	@python3 scripts/recipe_new.py "$(KIND)"

recipe-check: ## Validate every fix recipe: it loads, its eval case names it back, no scaffold line is left.
	@python3 -c "import yaml" 2>/dev/null || { echo "recipe-check needs PyYAML: python3 -m pip install pyyaml"; exit 1; }
	@python3 scripts/check_recipes.py $(if $(RECIPE_CHECK_BASE),--base "$(RECIPE_CHECK_BASE)")

# The integration tier: real components wired together with the agent replaced
# by a fake -- no model calls, deterministic by construction (strategy 4.1b).
# The tier now gates: tests/integration is in PYTHON_TEST_DIRS, so `make
# test-python` and the CI `test-shard` jobs both run it, and a red seam test is a red
# pull request. This target is a convenience for running that one tier while
# you work on a seam -- seconds instead of the whole sweep -- and is not what
# CI invokes, so do not reach for it as the definition of what must pass.
# Install a Go toolchain before trusting a green run here: the injector seam
# compiles the real Go client, and without `go` on PATH it skips itself rather
# than failing, which reads exactly like a pass.
#
# The tests run with KUBECONFIG set to an empty file, as each file of the
# test-python sweep does, so an unstubbed kubectl or helm call finds no cluster.
test-integration: ## Run just the integration seam tests; CI reaches them through the PYTHON_TEST_DIRS sweep.
	@kubeconfig=$$(mktemp) && trap 'rm -f "$$kubeconfig"' EXIT INT TERM && \
	cd tests/integration && KUBECONFIG="$$kubeconfig" PYTHONPATH="$(CURDIR):$${PYTHONPATH:-}" python3 -m unittest discover -p "test_*.py"

# The agent's own instructions are prose, and prose is not compiled: a persona
# that cites a renamed skill or an SOP that names a moved script merges clean
# and fails at 06:20 inside an agent, as a slightly worse answer rather than an
# error. This is the compiler for that layer.
#
# Not folded into docs-check: these files are runtime assets rather than
# documents, and the resolution rules are not the same either -- a path here
# resolves against a profile home and the /opt/defaults layer the entrypoint
# copies over it, not against the file that cites them. CI runs it as its own
# job in validate.yml, alongside the other repository-structure invariants.
prompt-check: ## Verify the agent's instructions cite skills and files that exist.
	@python3 scripts/check_prompt_assets.py

# Mirrored gke-* skills: an exact copy of google/skills at a pinned commit, this repository's
# changes as patch files, and the generated skill the image ships
# (docs/designs/upstream-skill-overlays.md). Each target wraps scripts/skill_overlay.py.
SKILL_OVERLAY := python3 scripts/skill_overlay.py

skills-sync: ## Sync one mirrored skill to google/skills (SKILL=name [REF=commit]); adopts a skill not yet mirrored.
	@$(SKILL_OVERLAY) sync $(SKILL) $(if $(REF),--ref $(REF))

skills-continue: ## Resume a skill sync that stopped on a conflict (SKILL=name).
	@$(SKILL_OVERLAY) continue $(SKILL)

skills-import: ## Start mirroring a skill this repository already ships (SKILL=name REF=commit); the shipped skill is unchanged.
	@$(SKILL_OVERLAY) import $(SKILL) --ref $(REF)

skills-refresh: ## Record edits to a mirrored skill as a patch (SKILL=name [MSG="..."] [PATCH=nnnn to fold]).
	@$(SKILL_OVERLAY) refresh $(SKILL) $(if $(PATCH),--patch $(PATCH)) $(if $(MSG),--message "$(MSG)")

skills-generate: ## Rebuild a mirrored skill from its upstream copy and overlay (SKILL=name).
	@$(SKILL_OVERLAY) generate $(SKILL)

skills-check: ## Verify every mirrored skill equals its upstream copy plus overlay, every patch header carries a valid Eval-Case line and a Retire-When line in one of its three forms, and every shipped and .agents/skills/ skill document fits under the 40,000-character size cap.
	@$(SKILL_OVERLAY) check
	@python3 scripts/check_skill_size.py

skills-status: ## List mirrored skills google/skills has moved past, and upstream skills not mirrored.
	@$(SKILL_OVERLAY) status

skills-verify-upstream: ## Compare each upstream copy with google/skills at its locked commit ([BASE=ref] skips when no copy or lock changed).
	@$(SKILL_OVERLAY) verify-upstream $(if $(BASE),--changed-since $(BASE))

# Documentation that mirrors a machine-readable source is generated rather than
# hand-kept: the cron jobs, the skill catalogue and the image inventory as
# <!-- BEGIN GENERATED --> regions.
# The SOP line numbers each governance cron prompt cites are recomputed first,
# so the cron-job-example regions below render the prompt with them current.
docs-generate: persona-manifests ## Regenerate the generated doc regions and files from their sources, and the shipped personas' content manifests.
	@python3 scripts/generate_sop_geography.py
	@python3 scripts/generate_docs.py

# A shipped persona's skills_manifest.sha256 is committed beside it, because no
# step of a persona image's build writes one: its Dockerfile is FROM, a fixed
# package upgrade and COPY (hack/check-image-inventory.sh);
# a2a/cmd/persona's tests fail while one doesn't match its persona. --git
# covers only the files a clean checkout holds, which is what CI builds the
# image from, so an ignored local file (a __pycache__) is left out and left
# alone.
PERSONA_DIRS := $(wildcard agents/*/persona)
persona-manifests: ## Rewrite each shipped persona's content manifest (agents/*/persona/skills_manifest.sha256).
	@for d in $(PERSONA_DIRS); do \
		go -C a2a run ./cmd/persona manifest --git --in "../$$d" || exit 1; \
	done

# Everything CI enforces about the docs, in one command.
docs-check: docs-check-generated docs-check-links docs-check-terminology docs-check-audience docs-check-prose docs-check-context-budget docs-check-pr-template docs-check-upgrade-releases docs-check-cron-inventory ## Run every documentation check CI runs.

docs-check-generated:
	@python3 scripts/generate_sop_geography.py --check
	@python3 scripts/generate_docs.py --check

docs-check-links:
	@python3 scripts/check_docs_links.py
	@python3 scripts/check_okf_knowledge.py

docs-check-cron-inventory: ## Fail when a cron roster job has no row in docs/designs/scheduling-on-profiles-inventory.md, or (on a pull request, the merge queue, or locally against main) a roster change didn't update its row (#5626).
	@python3 scripts/check_cron_inventory.py

docs-check-terminology:
	@./hack/check-docs-terminology.sh

docs-check-audience: ## Fail when a published site page carries a maintainer identifier or cites a pull request (shapes: scripts/docs_audience_denylist.txt).
	@python3 scripts/check_docs_audience.py

docs-check-prose: ## Fail when a published site page's prose is out of step with scripts/docs_prose_ratchet.json (above a ceiling: fix the prose; below: lower the entry).
	@python3 scripts/check_docs_prose.py

docs-check-context-budget:
	@python3 scripts/check_context_budget.py

docs-check-upgrade-releases: ## Fail when an upgrade-table row is labelled pending (an unshipped change is a docs/upgrade-pending/ fragment), names a tagged release that does not contain the commit that added it (or the one docs/upgrade-table-traces.txt names), or sits out of newest-first order; and when a fragment is malformed, duplicates another change text, or is in a release (after 48 hours, on a push to main) (needs the full history and the release tags).
	@python3 scripts/check_upgrade_table_releases.py

docs-check-pr-template: ## Fail when a section of .github/PULL_REQUEST_TEMPLATE.md tells the author to delete it, opens with a condition and names no one-line answer for the rest, or holds a comment the description readers split on (why: .agents/rules/pre_pr_review.md).
	@python3 scripts/check_pr_template.py

chart-sync: ## Sync the chart's CRD, RBAC-rule and admission-policy copies from k8s-operator/config, write config/profiles/role.yaml (the Role document's copy for the profile namespace), and regenerate files/footprint.yaml from the operator goldens (today and next mode); the webhook template is hand-maintained and only checked.
	@./hack/sync-chart-manifests.sh

chart-check: ## Verify the chart's CRD/RBAC/admission-policy copies and config/profiles/role.yaml match k8s-operator/config, its hand-written webhook template matches config/webhook, files/footprint.yaml matches the operator goldens, rendered manifests contain no duplicate YAML keys, and the default render matches tests/testdata/chart_default_render_digests.txt (CI runs this; needs helm and PyYAML).
	@./hack/sync-chart-manifests.sh --check
	@python3 -m unittest discover -s tests -p 'test_chart_no_duplicate_keys.py' -v

iac-parity-check: ## Verify DNS egress rule parity across static NetworkPolicy copies (CI runs this via scripts/test_check_iac_parity.py).
	@python3 -c "import yaml" 2>/dev/null || { \
		echo "iac-parity-check needs PyYAML: python3 -m pip install pyyaml (or make test-python-deps)"; \
		exit 1; \
	}
	@python3 scripts/check_iac_parity.py

cluster-reads-check: ## Fail when a file under agents/ adds a whole-cluster kubectl read, several kinds or one unpaged kind across every namespace as full objects (pinned backlog: scripts/cluster_reads_allowlist.txt; CI runs this via scripts/test_check_cluster_reads.py).
	@python3 scripts/check_cluster_reads.py

concurrency-check: ## Fail when a request handler in the broker, the KV server or the auth callout can start an unbounded thread or goroutine (CI runs this via scripts/test_check_bounded_concurrency.py).
	@python3 scripts/check_bounded_concurrency.py

sqlite-plan-check: ## Fail when a fixed SQL statement in the KV server, the findings queue, the state.db helpers or the two scripts that open session_kv.db themselves would scan a whole table the repository defines (pinned backlog and dynamic statements: scripts/sqlite_query_plan_baseline.txt; CI runs this via scripts/test_check_sqlite_query_plans.py).
	@python3 scripts/check_sqlite_query_plans.py

# The unit tests stub `terraform`, so only this puts lifecycle.sh's tfvar()
# in front of the real binary (#1309 shipped against a stub that answered `null`
# where Terraform answers `tostring(null)`; #1350 has the story).
tfvar-check: ## Run lifecycle.sh's tfvar() against a real terraform console for every variable it reads and fail on any unnormalised shape (CI runs this).
	@./hack/check-tfvar-console.sh

import-check: ## Run a real terraform import against full-install, as lifecycle.sh's resource adoption does, with Google APIs stubbed locally; fails when the import walk cannot evaluate the configuration (CI runs this).
	@./hack/check-import-walk.sh

# The version the suites need; the install floor the modules declare is
# lower, and a binary below this reads a green suite as a parse error, so
# it is named up front, the way test-python names a missing import.
#
# mock_provider put this at 1.7. drift-pubsub's suite raised it to 1.11, for
# `override_during = plan`: a postcondition on a computed attribute is
# unreachable without it, since the attribute is unknown at plan time and an
# apply run leaves state behind that the runs after it silently reuse. The
# scope resolver's suites raised it to 1.15, the first release that accepts a
# function call (jsonencode) in an override_data value.
TERRAFORM_TEST_MIN_VERSION := 1.15.0

# Where each root keeps its suites. Not Terraform's default `tests`: from 1.6
# `terraform init` parses a root's tests/ directory, so suites there would
# break init on every release from 1.6 up to the one their newest test syntax
# needs, inside the `~> 1.5` the roots declare (1.5 itself never reads tests/;
# see scripts/installer/min_versions.sh). Both commands below name it.
TERRAFORM_TEST_DIR := tftests

# How many times each directory's `terraform init` retries, and the base delay
# before the first retry (doubled after each failed attempt: 5s, 10s, 20s).
# No directory commits a .terraform.lock.hcl, so `terraform init` queries
# registry.terraform.io even when `.terraform/providers` or the plugin cache
# was populated by an earlier step, and one connection reset there failed the
# step on main (#9018). The schedule matches k8s-operator/Makefile's
# ENVTEST_DOWNLOAD_ATTEMPTS and ENVTEST_RETRY_DELAY_SECONDS and validate.yml's
# Validate Terraform Modules loop (#5142). `terraform test` runs offline
# against mock_provider blocks, so a failure there is a verdict and runs once.
# Leading zeroes are stripped by POSIX parameter expansion rather than bash's
# `10#` because this Makefile runs recipes under /bin/sh (dash on Debian and
# Ubuntu), where `10#` is a syntax error and `08` in `$((delay * 2))` is an
# illegal octal literal.
TERRAFORM_TEST_INIT_ATTEMPTS ?= 4
TERRAFORM_TEST_RETRY_DELAY_SECONDS ?= 5

# Every module and composition that carries a $(TERRAFORM_TEST_DIR)/
# directory -- the set the validate job initialises -- against mocked
# providers, so a plan-time rule -- a precondition, a postcondition on a read,
# the set of bindings a declaration plans -- runs rather than being grepped
# for (tests/test_scope_iam.py pins the text; these pin the behaviour). A
# directory without one is skipped, and a new one's is reached with no edit
# here; tests/test_terraform_module_tests.py pins the loop, the step and that
# no test file sits outside it. Every directory runs even after one fails and
# the failures are named again at the end, for the reason test-python gives:
# a red run that hides the next suite's result costs a CI round trip to
# discover.
terraform-test: ## Run each terraform/{modules,examples}/*/tftests suite under `terraform test` with mocked providers; no cloud call (CI runs this; needs terraform >= 1.15, see TERRAFORM_TEST_MIN_VERSION).
	@attempts="$(TERRAFORM_TEST_INIT_ATTEMPTS)"; \
	first_delay="$(TERRAFORM_TEST_RETRY_DELAY_SECONDS)"; \
	bad=0; \
	case "$$attempts" in ''|*[!0-9]*) bad=1;; *) if [ "$$attempts" -ge 1 ]; then attempts="$${attempts#"$${attempts%%[!0]*}"}"; else bad=1; fi;; esac; \
	case "$$first_delay" in ''|*[!0-9]*) bad=1;; *) first_delay="$${first_delay#"$${first_delay%%[!0]*}"}"; first_delay="$${first_delay:-0}";; esac; \
	if [ "$$bad" -ne 0 ]; then \
	  echo "Error: TERRAFORM_TEST_INIT_ATTEMPTS must be a whole number of at least 1 and TERRAFORM_TEST_RETRY_DELAY_SECONDS one of at least 0, digits only; got '$$attempts' and '$$first_delay'." >&2; \
	  exit 1; \
	fi; \
	command -v terraform >/dev/null 2>&1 || { echo "terraform-test: terraform is required (>= $(TERRAFORM_TEST_MIN_VERSION), for mock_provider, override_during and functions in override values); none on PATH" >&2; exit 1; }; \
	version="$$(terraform version 2>/dev/null | sed -n '1s/^Terraform v//p')"; \
	if [ -z "$$version" ]; then \
	  echo "terraform-test: could not read a Terraform version from \`terraform version\` (first line is not 'Terraform vX.Y.Z'); is PATH's terraform a shim or another binary?" >&2; exit 1; \
	fi; \
	if [ "$$(printf '%s\n' "$(TERRAFORM_TEST_MIN_VERSION)" "$$version" | sort -V | head -n1)" != "$(TERRAFORM_TEST_MIN_VERSION)" ]; then \
	  echo "terraform-test: terraform $$version is too old; the suites need >= $(TERRAFORM_TEST_MIN_VERSION) for mock_provider, override_during and functions in override values (the install floor is lower, the suites are not)" >&2; exit 1; \
	fi; \
	failed=""; for dir in terraform/modules/*/ terraform/examples/*/; do \
	  if [ -d "$$dir/$(TERRAFORM_TEST_DIR)" ]; then \
	    stale="$$(ls "$$dir"*_override.tf 2>/dev/null)"; \
	    if [ -n "$$stale" ]; then \
	      echo "terraform-test: $$dir holds an override file that terraform test would merge silently, so its assertions would run against the override rather than the module; remove it first (lifecycle.sh writes one around each import and removes it, unless killed outright):" >&2; \
	      printf '  %s\n' $$stale >&2; failed="$$failed $$dir"; continue; \
	    fi; \
	    echo "Testing $$dir..."; \
	    (cd "$$dir" || exit 1; \
	      attempt=1; delay="$$first_delay"; \
	      until terraform init -backend=false -input=false -test-directory=$(TERRAFORM_TEST_DIR) >/dev/null; do \
	        if [ "$$attempt" -ge "$$attempts" ]; then \
	          echo "terraform-test: terraform init in $$dir failed after $$attempts attempts." >&2; \
	          exit 1; \
	        fi; \
	        echo "terraform-test: terraform init in $$dir: attempt $$attempt of $$attempts failed; retrying in $${delay}s" >&2; \
	        sleep "$$delay" || exit 1; \
	        attempt=$$((attempt + 1)); \
	        delay=$$((delay * 2)); \
	      done; \
	      terraform test -test-directory=$(TERRAFORM_TEST_DIR)) || failed="$$failed $$dir"; \
	  fi; \
	done; \
	if [ -n "$$failed" ]; then echo "Failing Terraform test directories:$$failed"; exit 1; fi

tf-apply: ## Apply terraform/examples/full-install, adopting KMS resources a previous destroy left behind; an approved apply (ARGS=-auto-approve) retries past Cloud KMS's first-enablement 403.
	@./terraform/examples/full-install/lifecycle.sh apply $(ARGS)

tf-destroy: ## Destroy terraform/examples/full-install, clearing the finalizer, backups, and deletion protection first.
	@./terraform/examples/full-install/lifecycle.sh destroy $(ARGS)

fleet-audit-view: ## Render the fleet-audit report store from the agent pod (e.g. make fleet-audit-view ARGS="--flagged").
	@python3 scripts/fleet_audit_status_view.py $(ARGS)

# Deliberately not reached through PYTHON_TEST_DIRS: those globs live and die
# by someone remembering them, and a conformance suite whose CI entry depends
# on a glob is a conformance suite that stops running. It has its own
# unfiltered workflow (.github/workflows/conformance.yml) for the same reason,
# and the package's load_tests refuses root discovery so `make test-python`
# cannot also half-run it with bucket 2 surfacing as skips.
conformance: ## Run the security invariant conformance suite (bucket 1, no cluster)
	@python3 tests/conformance/run.py

validate: ## Fail if any skill sits under agents/*/defaults/skills/.
	@if [ -n "$(BAD_SKILLS)" ]; then \
		echo "Error: Skills should not be placed under agents/*/defaults/skills. Move them to agents/*/skills/"; \
		set -- $(BAD_SKILLS); \
		for file; do echo "  $$file"; done; \
		exit 1; \
	else \
		echo "Validation passed: No skills found in invalid paths."; \
	fi


