# VERSION is the release version injected into the binary and, by default, the image tag.
VERSION ?= latest
# Image URL to use all building/pushing image targets
IMG ?= ghcr.io/gke-labs/kube-agents/k8s-operator:$(VERSION)
# Unlike the Dockerfile's ldflags, -s -w is deliberately omitted here so locally
# built binaries keep their symbol tables for dlv debugging.
LDFLAGS ?= -ldflags "-X github.com/gke-labs/kube-agents/k8s-operator/internal/controller.DefaultPlatformAgentVersion=$(VERSION)"
# YEAR defines the year value used for substituting the YEAR placeholder in the boilerplate header.
YEAR ?= $(shell date +%Y)

# Get the currently used golang install path (in GOPATH/bin, unless GOBIN is set).
# Resolved lazily and memoized in a separate cache variable so targets that
# never read GOBIN do not spawn `go env`, exported empty GOBIN="" still runs
# default discovery, GNU Make 3.81 does not self-redefine GOBIN during
# expansion, and `#` or `$` in paths are preserved literally.
_GOBIN_SET :=
ifeq ($(strip $(GOBIN)),)
GOBIN = $(if $(_GOBIN_SET),,$(eval _GOBIN_VAL := $$(or $$(shell go env GOBIN),$$(shell go env GOPATH)/bin))$(eval _GOBIN_SET := 1))$(_GOBIN_VAL)
endif

# CONTAINER_TOOL defines the container tool to be used for building images.
CONTAINER_TOOL ?= docker

# Prefer an installed `prettier` over `npx prettier`, same as the root
# Makefile: npx re-resolves the package against the npm registry on every
# invocation, so behind an authenticated mirror it can fail even though
# prettier is installed and on PATH. CI installs the pinned version before
# running the manifests gate (see .github/workflows/k8s-operator-test.yml).
# Resolved lazily and memoized so targets that never run prettier do not spawn
# a subshell, exported empty PRETTIER="" still runs default discovery, and `#`
# or `$` in the resolved path are preserved literally.
_PRETTIER_SET :=
ifeq ($(strip $(PRETTIER)),)
PRETTIER = $(if $(_PRETTIER_SET),,$(eval _PRETTIER_VAL := $$(shell command -v prettier 2>/dev/null || echo npx prettier))$(eval _PRETTIER_SET := 1))$(_PRETTIER_VAL)
endif

# The CRD field reference pages on the docs site are generated from the API
# types in api/v1alpha1, and the PlatformAgent conditions table from
# internal/controller/condition_docs.go, so `manifests` refreshes them beside
# the CRD YAML and one command leaves all of it current. scripts/generate_docs.py
# registers every such block under this prefix, so a kind added there is
# covered here without an edit; `make docs-check-generated` at the repository
# root fails when a page is stale.
CRD_DOC_BLOCK_PREFIX := crd-

# The kinds whose CRDs `manifests` trims after controller-gen: cmd/crd-trim drops
# the descriptions copied in from Kubernetes' own types (corev1.Volume and the
# like) and keeps every description on kube-agents' fields, to hold the CRDs and
# the Helm release record under their size limits. The list is the kinds the
# docs site's field pages cover (CRD_KINDS in scripts/generate_docs.py), whose
# shared intro tells the reader `kubectl explain` shows no text inside those types.
CRD_TRIM_KINDS := PlatformAgent,AgentProfile,AgentPlugin,Tier,AgentSchedule,TeamBinding,ScheduleRunners

# Setting SHELL to bash allows bash commands to be executed by recipes.
# Options are set to exit when a recipe line exits non-zero or a piped command fails.
SHELL = /usr/bin/env bash -o pipefail
.SHELLFLAGS = -ec

.PHONY: all
all: build ## Default target: build the manager binary.

##@ General

.PHONY: help
help: ## Display this help.
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n"} /^[a-zA-Z_0-9][a-zA-Z_0-9 -]*:.*##/ { printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2 } /^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) } ' $(MAKEFILE_LIST)

##@ Development

.PHONY: manifests
manifests: controller-gen ## Generate WebhookConfiguration, ClusterRole and CustomResourceDefinition objects, and the CRD field pages and conditions table on the docs site.
	$(CONTROLLER_GEN) rbac:roleName=manager-role crd webhook paths="./..." output:crd:artifacts:config=config/crd/bases
	(cd .. && GOTOOLCHAIN=local go run scripts/gen_crd_docs.go -dir k8s-operator/api/v1alpha1 -kinds $(CRD_TRIM_KINDS)) | go run ./cmd/crd-trim -dir config/crd/bases
	python3 ../scripts/generate_docs.py --block-prefix $(CRD_DOC_BLOCK_PREFIX)
	@$(PRETTIER) --write "config/crd/bases/*.yaml" "config/rbac/*.yaml" "config/webhook/*.yaml" \
		|| echo "WARNING: prettier did not run (not installed, or npm registry unreachable?). The regenerated YAML is left unformatted, which CI's prettier check will reject. Re-run prettier --write over config/ once prettier is available." >&2

.PHONY: generate
generate: controller-gen ## Generate code containing DeepCopy, DeepCopyInto, and DeepCopyObject method implementations.
	$(CONTROLLER_GEN) object:headerFile="hack/boilerplate.go.txt",year=$(YEAR) paths="./..."

.PHONY: fmt
fmt: ## Run go fmt against code.
	go fmt ./...

.PHONY: vet
vet: ## Run go vet against code.
	go vet ./...

# GO_TEST_TIMEOUT is go test's per-package -timeout. internal/controller is
# the long one: about 575s under CI when this was set to 20m, about 1030s on
# main by 12-14, so 20m failed runs with no test failing as envtests were
# added. 30m keeps the package clear of it and the whole job inside
# k8s-operator-test.yml's 35-minute timeout-minutes (build and setup take a
# few minutes before the tests).
GO_TEST_TIMEOUT ?= 30m

.PHONY: test
test: manifests generate fmt vet test-python ## Run tests.
# KUBEBUILDER_ASSETS comes from envtest-path, which installs the binaries if
# they are absent, so every envtest-asset fetch in this file goes through the
# retrying macro and this target needs no setup-envtest prerequisite of its
# own. Dropping it costs the "Setting up envtest binaries..." line and saves a
# second `use`. go-install-tool's `go install` of setup-envtest itself is a
# separate fetch with the same retry: the module cache usually serves it, but
# `release-0.24` is a branch, so a miss asks the proxy and the checksum
# database, and one stream error there failed this target (#3029).
#
# Resolved on a line of its own and then checked, not written as a prefix
# assignment on the `go test` line: a command substitution in a prefix
# assignment has its exit status discarded, exactly as the $(shell ...) this
# replaced did, so a fetch that exhausted its retries would leave
# KUBEBUILDER_ASSETS empty, skip every envtest-backed test, and still report
# success. The root Makefile's coverage target resolves it the same way, though
# it settles for a non-empty check.
#
# --no-print-directory because -s suppresses only the directory banners that
# -C turns on implicitly, not an explicit -w inherited through MAKEFLAGS, and
# those go to stdout. The check is for the kube-apiserver rather than for a
# non-empty string for the same reason -- a2a-test.yml makes the same check on
# the same value -- since a banner-wrapped path is not empty, just wrong.
#
# `make -n test` runs this recipe rather than printing it: make executes any
# recipe line holding $(MAKE) even under -n, so $assets ends up holding the
# sub-make's printed recipe. The kube-apiserver check then rejects it, which
# is why `make -n test` errors out instead of reaching `go test`.
	assets="$$($(MAKE) -s --no-print-directory envtest-path)"; \
	if [ ! -x "$$assets/kube-apiserver" ]; then \
		echo "Error: envtest-path gave '$$assets', which holds no kube-apiserver." >&2; \
		exit 1; \
	fi; \
	KUBEBUILDER_ASSETS="$$assets" go test -timeout $(GO_TEST_TIMEOUT) $$(go list ./... | grep -v /e2e) -coverprofile cover.out

.PHONY: test-python
# Discovery, not a hand-maintained list, so a new test file beside
# leader_elect.py runs without an edit here. Only the operator's own Python:
# the platform scripts suite used to run from this target as well, which made
# `make verify` run it twice, since the root Makefile's PYTHON_TEST_DIRS sweep
# already reaches agents/*/scripts. That sweep reaches this directory too, so
# the leader-elect test runs on every pull request through python-tests.yml
# and not only when a change touches k8s-operator/**.
#
# The tests run with KUBECONFIG set to an empty file, as each file of that
# sweep does, so an unstubbed kubectl or helm call finds no cluster.
test-python: ## Run the operator's own Python tests (internal/controller).
	kubeconfig=$$(mktemp) && trap 'rm -f "$$kubeconfig"' EXIT INT TERM && \
	cd internal/controller && KUBECONFIG="$$kubeconfig" python3 -m unittest discover -s . -p 'test_*.py'

##@ Build

.PHONY: build
build: manifests generate fmt vet ## Build manager binary.
	go build $(LDFLAGS) -o bin/manager cmd/main.go

.PHONY: run
run: manifests generate fmt vet ## Run a controller from your host.
	go run $(LDFLAGS) ./cmd/main.go

# Base-image overrides for rebuilding where the public registries are
# unreachable; unset ones are not passed, so an ordinary build is unchanged.
# The root Makefile carries the same mechanism for the agent images.
BASE_IMAGE_VARS := GOLANG_IMAGE DISTROLESS_IMAGE
BASE_IMAGE_ARGS := $(foreach v,$(BASE_IMAGE_VARS),$(if $($(v)),--build-arg $(v)=$($(v))))

.PHONY: docker-build
docker-build: ## Build docker image with the manager.
	$(CONTAINER_TOOL) build $(BASE_IMAGE_ARGS) --build-arg VERSION=$(VERSION) -t ${IMG} .

.PHONY: docker-push
docker-push: ## Push docker image with the manager.
	$(CONTAINER_TOOL) push ${IMG}

##@ Deployment

ifndef ignore-not-found
  ignore-not-found = false
endif

# Deployment targets apply the manifests as committed. They deliberately do NOT
# depend on `manifests`: regenerating during a deploy means applying something
# that may differ from what is in git, and it rewrites tracked files as a side
# effect of shipping. Run `make manifests` yourself after changing the API types;
# CI fails if the committed output is stale.

.PHONY: install
install: kustomize ## Install CRDs into the K8s cluster specified in ~/.kube/config.
	@out="$$( $(KUSTOMIZE) build config/crd 2>/dev/null || true )"; \
	if [ -n "$$out" ]; then echo "$$out" | kubectl apply --server-side -f -; else echo "No CRDs to install; skipping."; fi

.PHONY: uninstall
uninstall: kustomize ## Uninstall CRDs from the K8s cluster specified in ~/.kube/config. Call with ignore-not-found=true to ignore resource not found errors during deletion.
	@out="$$( $(KUSTOMIZE) build config/crd 2>/dev/null || true )"; \
	if [ -n "$$out" ]; then echo "$$out" | kubectl delete --ignore-not-found=$(ignore-not-found) -f -; else echo "No CRDs to delete; skipping."; fi

# Tags that float. A controller deployed from one is upgraded on its next pod
# reschedule while the RBAC and CRDs applied beside it stay where they were,
# and the first verb the newer controller needs that the older ClusterRole
# lacks becomes an unbounded `Reconciler error` loop (#1009). The supported
# installers go further (validate_immutable_ref in install.sh allows only a
# 40-hex commit SHA or a numeric SemVer tag); this is a denylist of the tags
# that are known to float, deliberately looser so the short SHAs and dev tags
# a local build uses still deploy, with an escape hatch for a cluster that will
# be thrown away before the next reschedule.
MUTABLE_IMAGE_TAGS := latest main master HEAD dev
ALLOW_MUTABLE_IMG ?=

.PHONY: check-img
check-img: ## Refuse a mutable image tag in IMG for deploy (ALLOW_MUTABLE_IMG=1 overrides).
	@ref='$(IMG)'; \
	case "$$ref" in *@sha256:*) exit 0 ;; esac; \
	tag="$${ref##*:}"; \
	case "$$tag" in "$$ref"|*/*) tag="" ;; esac; \
	mutable=""; \
	if [ -z "$$tag" ]; then mutable="an untagged reference"; fi; \
	for t in $(MUTABLE_IMAGE_TAGS); do [ "$$tag" = "$$t" ] && mutable="the floating tag ':$$t'"; done; \
	if [ -n "$$mutable" ] && [ "$(ALLOW_MUTABLE_IMG)" != "1" ]; then \
	  echo "ERROR: IMG=$$ref is $$mutable. A controller deployed from it is silently upgraded on its next" >&2; \
	  echo "       pod reschedule while the ClusterRole and CRDs applied with it stay put, and the newer" >&2; \
	  echo "       controller then fails every reconcile with 'forbidden' (see issue #1009)." >&2; \
	  echo "       Deploy an immutable ref instead, e.g. IMG=<registry>/k8s-operator:\$$(git rev-parse HEAD)," >&2; \
	  echo "       or set ALLOW_MUTABLE_IMG=1 for a cluster you will throw away before then." >&2; \
	  exit 1; \
	fi

# The image is pinned in a throwaway copy of config/ so that `kustomize edit`
# does not rewrite the tracked config/manager/kustomization.yaml.
.PHONY: deploy
deploy: kustomize check-img ## Deploy controller to the K8s cluster specified in ~/.kube/config.
	@tmp="$$(mktemp -d)"; trap 'rm -rf "$$tmp"' EXIT; \
	cp -R config "$$tmp/config"; \
	(cd "$$tmp/config/manager" && $(KUSTOMIZE) edit set image controller=${IMG}); \
	$(KUSTOMIZE) build "$$tmp/config/default" | kubectl apply --server-side -f - && \
	$(KUSTOMIZE) build "$$tmp/config/profiles" | kubectl apply --server-side -f -

.PHONY: undeploy
undeploy: kustomize ## Undeploy controller from the K8s cluster specified in ~/.kube/config. Call with ignore-not-found=true to ignore resource not found errors during deletion.
	$(KUSTOMIZE) build config/profiles | kubectl delete --ignore-not-found=$(ignore-not-found) -f -
	$(KUSTOMIZE) build config/default | kubectl delete --ignore-not-found=$(ignore-not-found) -f -

# The integration manifests carry `image: $${..._IMAGE}` so a mirrored install
# can point them at its own registry. envsubst leaves an unset variable as the
# empty string rather than failing, which renders `image:` — a null the API
# server rejects with a message that says nothing about the missing variable.
# Check first, and name where the value comes from.
# $(2) says where the value lives, because the integrations do not agree: the
# third-party pins are in images.json, while the replay proxy is built here
# and follows REGISTRY_PREFIX.
require-var = @test -n "$${$(1)}" || { echo "$(1) is not set. Export it; the reference lives in $(2)." >&2; exit 1; }

# The third-party images default to their upstream pin straight from the
# inventory, so the documented manual sequences (INSTALL.md Step 5,
# k8s-operator/README.md) keep working without exporting anything. Checking
# `$(origin ...)` lets an environment, command-line, or file override win for a
# mirrored deploy without invoking jq. Resolving here rather than hardcoding
# keeps images.json the only place any of these pins is written; if jq is
# missing or the entry is gone the variable stays empty and require-var reports
# it by name.
#
# Each default is memoized lazily in a separate cache pair on first expansion
# (avoiding GNU Make 3.81 self-redefining variable corruption and keeping
# `#`/`$` in jq output literal) and exported only on the targets that read it
# through the shell (envsubst and require-var) when undefined. Exporting
# recursive `$(shell jq ...)` variables globally forces GNU Make to re-run jq
# when building the environment for every recipe and `$(shell ...)` call, even
# in unrelated targets like `help` and `envtest-k8s-version`. When a variable
# is already defined (including `origin == file`, such as `--eval=` or an
# including Makefile), the `else` branch keeps it exported without invoking jq.
#
# Each jq-backed default (_LITELLM_IMAGE_DEFAULT, _HINDSIGHT_*_DEFAULT, and
# GITHUB_MINTER_REPOSITORY) invokes `$(shell jq ...)` directly instead of
# calling a shared recursive macro: under GNU Make 4.4+, `$(shell ...)` builds
# the target environment while expanding the first exported variable
# (`HINDSIGHT_API_IMAGE` and `HINDSIGHT_POSTGRES_IMAGE` share
# `deploy-hindsight`), so a shared macro would already be marked `expanding`
# and return empty for the second variable.
IMAGES_JSON ?= $(CURDIR)/../images.json
IMAGE_JQ_FILTER := .images[] | select(.name == $$n) | "\(.repository):\(.tag)"
# The GitHub token minter is an image this project builds, so its inventory
# entry has a repository and no tag: the tag is VERSION, as for IMG.
REPOSITORY_JQ_FILTER := .images[] | select(.name == $$n) | .repository // empty
_GITHUB_MINTER_REPOSITORY_SET :=
ifeq ($(strip $(GITHUB_MINTER_REPOSITORY)),)
GITHUB_MINTER_REPOSITORY = $(if $(_GITHUB_MINTER_REPOSITORY_SET),,$(eval _GITHUB_MINTER_REPOSITORY_VAL := $$(shell jq -r --arg n "github-token-minter" '$$(REPOSITORY_JQ_FILTER)' "$$(IMAGES_JSON)" 2>/dev/null))$(eval _GITHUB_MINTER_REPOSITORY_SET := 1))$(_GITHUB_MINTER_REPOSITORY_VAL)
endif
_LITELLM_IMAGE_DEFAULT_SET :=
_LITELLM_IMAGE_DEFAULT = $(if $(_LITELLM_IMAGE_DEFAULT_SET),,$(eval _LITELLM_IMAGE_DEFAULT_VAL := $$(shell jq -r --arg n "litellm" '$$(IMAGE_JQ_FILTER)' "$$(IMAGES_JSON)" 2>/dev/null))$(eval _LITELLM_IMAGE_DEFAULT_SET := 1))$(_LITELLM_IMAGE_DEFAULT_VAL)
_GITHUB_MINTER_IMAGE_DEFAULT = $(if $(GITHUB_MINTER_REPOSITORY),$(GITHUB_MINTER_REPOSITORY):$(VERSION))
_HINDSIGHT_API_IMAGE_DEFAULT_SET :=
_HINDSIGHT_API_IMAGE_DEFAULT = $(if $(_HINDSIGHT_API_IMAGE_DEFAULT_SET),,$(eval _HINDSIGHT_API_IMAGE_DEFAULT_VAL := $$(shell jq -r --arg n "hindsight-api" '$$(IMAGE_JQ_FILTER)' "$$(IMAGES_JSON)" 2>/dev/null))$(eval _HINDSIGHT_API_IMAGE_DEFAULT_SET := 1))$(_HINDSIGHT_API_IMAGE_DEFAULT_VAL)
_HINDSIGHT_POSTGRES_IMAGE_DEFAULT_SET :=
_HINDSIGHT_POSTGRES_IMAGE_DEFAULT = $(if $(_HINDSIGHT_POSTGRES_IMAGE_DEFAULT_SET),,$(eval _HINDSIGHT_POSTGRES_IMAGE_DEFAULT_VAL := $$(shell jq -r --arg n "hindsight-postgresql" '$$(IMAGE_JQ_FILTER)' "$$(IMAGES_JSON)" 2>/dev/null))$(eval _HINDSIGHT_POSTGRES_IMAGE_DEFAULT_SET := 1))$(_HINDSIGHT_POSTGRES_IMAGE_DEFAULT_VAL)
ifeq ($(origin LITELLM_IMAGE),undefined)
LITELLM_IMAGE = $(_LITELLM_IMAGE_DEFAULT)
deploy-litellm undeploy-litellm: export LITELLM_IMAGE = $(_LITELLM_IMAGE_DEFAULT)
else
export LITELLM_IMAGE
endif
ifeq ($(origin GITHUB_MINTER_IMAGE),undefined)
GITHUB_MINTER_IMAGE = $(_GITHUB_MINTER_IMAGE_DEFAULT)
check-github-minter-image deploy-github undeploy-github: export GITHUB_MINTER_IMAGE = $(_GITHUB_MINTER_IMAGE_DEFAULT)
else
export GITHUB_MINTER_IMAGE
endif
ifeq ($(origin HINDSIGHT_API_IMAGE),undefined)
HINDSIGHT_API_IMAGE = $(_HINDSIGHT_API_IMAGE_DEFAULT)
deploy-hindsight undeploy-hindsight: export HINDSIGHT_API_IMAGE = $(_HINDSIGHT_API_IMAGE_DEFAULT)
else
export HINDSIGHT_API_IMAGE
endif
ifeq ($(origin HINDSIGHT_POSTGRES_IMAGE),undefined)
HINDSIGHT_POSTGRES_IMAGE = $(_HINDSIGHT_POSTGRES_IMAGE_DEFAULT)
deploy-hindsight undeploy-hindsight: export HINDSIGHT_POSTGRES_IMAGE = $(_HINDSIGHT_POSTGRES_IMAGE_DEFAULT)
else
export HINDSIGHT_POSTGRES_IMAGE
endif

LITELLM_VARS = $$NAMESPACE $$MODEL_PROVIDER $$MODEL_DEFAULT_NAME $$LITELLM_IMAGE
LITELLM_VERTEX_VARS = $(LITELLM_VARS) $$PROJECT_ID $$LITELLM_KSA_NAME $$LITELLM_GSA_NAME $$VERTEX_PROJECT_ID $$VERTEX_LOCATION
# Hindsight's manifests need no other substitution: the namespace comes from
# `kubectl apply -n`, and every in-cluster address is a short service name.
HINDSIGHT_VARS = $$HINDSIGHT_API_IMAGE $$HINDSIGHT_POSTGRES_IMAGE

.PHONY: deploy-litellm
deploy-litellm: kustomize ## Deploy LiteLLM integration.
	$(call require-var,LITELLM_IMAGE,images.json)
	@if [ "$$MODEL_PROVIDER" = "vertex_ai" ]; then \
		$(KUSTOMIZE) build config/integrations/litellm/overlays/vertex_ai | envsubst '$(LITELLM_VERTEX_VARS)' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -; \
	elif [ "$$MODEL_PROVIDER" = "anthropic" ]; then \
		$(KUSTOMIZE) build config/integrations/litellm/overlays/anthropic | envsubst '$(LITELLM_VARS)' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -; \
	else \
		$(KUSTOMIZE) build config/integrations/litellm/base | envsubst '$(LITELLM_VARS)' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -; \
	fi

.PHONY: undeploy-litellm
undeploy-litellm: kustomize ## Undeploy LiteLLM integration.
	@if [ "$$MODEL_PROVIDER" = "vertex_ai" ]; then \
		$(KUSTOMIZE) build config/integrations/litellm/overlays/vertex_ai | envsubst '$(LITELLM_VERTEX_VARS)' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -; \
	elif [ "$$MODEL_PROVIDER" = "anthropic" ]; then \
		$(KUSTOMIZE) build config/integrations/litellm/overlays/anthropic | envsubst '$(LITELLM_VARS)' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -; \
	else \
		$(KUSTOMIZE) build config/integrations/litellm/base | envsubst '$(LITELLM_VARS)' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -; \
	fi

.PHONY: deploy-hindsight
deploy-hindsight: kustomize ## Deploy the Hindsight memory store.
	$(call require-var,HINDSIGHT_API_IMAGE,images.json)
	$(call require-var,HINDSIGHT_POSTGRES_IMAGE,images.json)
	$(KUSTOMIZE) build config/integrations/hindsight | envsubst '$(HINDSIGHT_VARS)' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -

.PHONY: undeploy-hindsight
undeploy-hindsight: kustomize ## Undeploy the Hindsight memory store (keeps its PVC).
	$(KUSTOMIZE) build config/integrations/hindsight | envsubst '$(HINDSIGHT_VARS)' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -

.PHONY: deploy-inference-replay
deploy-inference-replay: kustomize ## Deploy Inference Replay proxy integration.
	$(call require-var,REPLAY_IMAGE,REGISTRY_PREFIX)
	$(KUSTOMIZE) build config/integrations/inference-replay/base | envsubst '$$NAMESPACE $$REPLAY_IMAGE' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -

.PHONY: undeploy-inference-replay
undeploy-inference-replay: kustomize ## Undeploy Inference Replay proxy integration.
	$(KUSTOMIZE) build config/integrations/inference-replay/base | envsubst '$$NAMESPACE $$REPLAY_IMAGE' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -

.PHONY: check-github-minter-image
check-github-minter-image: ## Refuse a mutable image tag in GITHUB_MINTER_IMAGE for deploy-github (ALLOW_MUTABLE_IMG=1 overrides).
	$(call require-var,GITHUB_MINTER_IMAGE,images.json)
	@ref='$(GITHUB_MINTER_IMAGE)'; \
	case "$$ref" in *@sha256:*) exit 0 ;; esac; \
	tag="$${ref##*:}"; \
	case "$$tag" in "$$ref"|*/*) tag="" ;; esac; \
	mutable=""; \
	if [ -z "$$tag" ]; then mutable="an untagged reference"; fi; \
	for t in $(MUTABLE_IMAGE_TAGS); do [ "$$tag" = "$$t" ] && mutable="the floating tag ':$$t'"; done; \
	if [ -n "$$mutable" ] && [ "$(ALLOW_MUTABLE_IMG)" != "1" ]; then \
	  echo "ERROR: GITHUB_MINTER_IMAGE=$$ref is $$mutable. Its default is the images.json repository at" >&2; \
	  echo "       VERSION, and VERSION is '$(VERSION)'. Name a release: VERSION=<release tag>, or" >&2; \
	  echo "       GITHUB_MINTER_IMAGE=<registry>/github-token-minter:<release tag>. Or set" >&2; \
	  echo "       ALLOW_MUTABLE_IMG=1 for a cluster you will throw away." >&2; \
	  exit 1; \
	fi

.PHONY: deploy-github
deploy-github: kustomize check-github-minter-image ## Deploy GitHub integration.
	$(KUSTOMIZE) build config/integrations/github | envsubst '$$NAMESPACE $$PROJECT_ID $$REGION $$CLUSTER_NAME $$KMS_KEYRING $$KMS_KEY $$KMS_KEY_VERSION $$KMS_LOCATION $$GITHUB_ORG $$GITHUB_REPO $$GITHUB_MINTER_KSA_NAME $$GITHUB_MINTER_GSA_NAME $$PLATFORM_AGENT_GSA_NAME $$GITHUB_MINTER_IMAGE' | kubectl apply -n $${NAMESPACE:-kubeagents-system} -f -

.PHONY: undeploy-github
undeploy-github: kustomize ## Undeploy GitHub integration.
	$(KUSTOMIZE) build config/integrations/github | envsubst '$$NAMESPACE $$PROJECT_ID $$REGION $$CLUSTER_NAME $$KMS_KEYRING $$KMS_KEY $$KMS_KEY_VERSION $$KMS_LOCATION $$GITHUB_ORG $$GITHUB_MINTER_KSA_NAME $$GITHUB_MINTER_GSA_NAME $$PLATFORM_AGENT_GSA_NAME $$GITHUB_MINTER_IMAGE' | kubectl delete --ignore-not-found=$(ignore-not-found) -n $${NAMESPACE:-kubeagents-system} -f -



##@ Dependencies

## Location to install dependencies to
LOCALBIN ?= $(CURDIR)/bin
$(LOCALBIN):
	mkdir -p "$(LOCALBIN)"

## Tool Binaries
KUSTOMIZE ?= $(LOCALBIN)/kustomize
CONTROLLER_GEN ?= $(LOCALBIN)/controller-gen
ENVTEST ?= $(LOCALBIN)/setup-envtest

## Tool Versions
KUSTOMIZE_VERSION ?= v5.4.2
CONTROLLER_TOOLS_VERSION ?= v0.20.1
ENVTEST_VERSION ?= release-0.24

# ENVTEST_K8S_VERSION is the version of Kubernetes to use for setting up ENVTEST binaries (i.e. 1.36)
ENVTEST_K8S_VERSION ?= 1.36.0

# The envtest binaries come from GitHub's release-asset CDN, which has bad
# seconds: two unrelated jobs on #1562 each died on a 504 from it, four minutes
# apart, neither of them related to the change under test (#1603). Each was a
# single failed transfer rather than one long outage, which is what a retry
# absorbs. Four attempts with a doubling delay (5s, 10s, 20s) spends at most 35
# seconds on that before giving up, so an asset that is genuinely unreachable
# does not hold a runner. The same two bound go-install-tool's `go install` of
# setup-envtest, controller-gen and kustomize (#3029), so lowering the ceiling
# to shorten the asset retry shortens those too.
ENVTEST_DOWNLOAD_ATTEMPTS ?= 4
ENVTEST_RETRY_DELAY_SECONDS ?= 5

.PHONY: kustomize
kustomize: $(KUSTOMIZE) ## Download kustomize locally if necessary.
$(KUSTOMIZE): $(LOCALBIN)
	$(call go-install-tool,$(KUSTOMIZE),sigs.k8s.io/kustomize/kustomize/v5,$(KUSTOMIZE_VERSION))

.PHONY: controller-gen
controller-gen: $(CONTROLLER_GEN) ## Download controller-gen locally if necessary.
$(CONTROLLER_GEN): $(LOCALBIN)
	$(call go-install-tool,$(CONTROLLER_GEN),sigs.k8s.io/controller-tools/cmd/controller-gen,$(CONTROLLER_TOOLS_VERSION))

.PHONY: envtest-k8s-version
envtest-k8s-version: ## Print the Kubernetes version the envtest binaries are pinned to.
	@echo "$(ENVTEST_K8S_VERSION)"

.PHONY: envtest-path
envtest-path: envtest ## Print the KUBEBUILDER_ASSETS path (installs the binaries if absent).
	$(call envtest-use)

.PHONY: setup-envtest
setup-envtest: envtest ## Download the binaries required for ENVTEST in the local bin directory.
	@echo "Setting up envtest binaries for Kubernetes version $(ENVTEST_K8S_VERSION)..."
	$(call envtest-use)

.PHONY: envtest
envtest: $(ENVTEST) ## Download setup-envtest locally if necessary.
$(ENVTEST): $(LOCALBIN)
	$(call go-install-tool,$(ENVTEST),sigs.k8s.io/controller-runtime/tools/setup-envtest,$(ENVTEST_VERSION))

# The two retry tunables, read into $$attempts and $$delay and checked before
# either loop below reads them. One copy, called from go-install-tool and
# envtest-use, so the two cannot drift. An empty one gets past `?=` -- an
# exported empty variable, or `make ... ENVTEST_DOWNLOAD_ATTEMPTS=` -- and
# `[ "$$attempt" -ge "" ]` then errors, which `if` reads as false: the ceiling
# never fires and the loop retries forever. Digits only, as the root
# Makefile's test-bench-deps checks: `test`'s integer grammar admits a sign or
# trailing whitespace ("5 ", "-0") that `sleep` rejects, and under this file's
# `-e` a rejected sleep ends the recipe after the first failed attempt, so the
# retry would not retry. The delay is then read as decimal (`10#`): a leading
# zero passes the digits check and `sleep`, but the doubling `$$(( ))` in both
# loops would read `08` as a bad octal literal and end the recipe after the
# first sleep, and `010` as 8, the shape deploy/shared/start-services.sh
# normalises for the same reason.
define retry-tunables
attempts="$(ENVTEST_DOWNLOAD_ATTEMPTS)"; \
delay="$(ENVTEST_RETRY_DELAY_SECONDS)"; \
bad=0; \
case "$$attempts" in ''|*[!0-9]*) bad=1;; *) [ "$$attempts" -ge 1 ] || bad=1;; esac; \
case "$$delay" in ''|*[!0-9]*) bad=1;; *) delay=$$((10#$$delay));; esac; \
if [ "$$bad" -ne 0 ]; then \
echo "Error: ENVTEST_DOWNLOAD_ATTEMPTS must be a whole number of at least 1 and ENVTEST_RETRY_DELAY_SECONDS one of at least 0, digits only; got '$$attempts' and '$$delay'." >&2; \
exit 1; \
fi;
endef

# go-install-tool will 'go install' any package with custom target and name of binary, if it doesn't exist
# $1 - target path with name of binary
# $2 - package url which can be installed
# $3 - specific version of package
#
# The `go install` is retried on the envtest-use schedule below, with the same
# two tunables, because it is the same kind of fetch: the module proxy and the
# checksum database answer it, and on 2026-10-14 one HTTP/2 stream error from
# sum.golang.org while verifying a dependency of setup-envtest failed the
# operator's Run Tests job on a change with no Go in it (#3029). The envtest
# binary download beside it had carried this retry since #1603; this fetch had
# not. The notices go to stderr for the reason envtest-use gives: a caller
# captures `make -s envtest-path` into a variable.
define go-install-tool
@[ -f "$(1)-$(3)" ] && [ "$$(readlink -- "$(1)" 2>/dev/null)" = "$(1)-$(3)" ] || { \
set -e; \
package=$(2)@$(3) ;\
$(retry-tunables) \
echo "Downloading $${package}" >&2 ;\
rm -f "$(1)" ;\
attempt=1; \
while ! GOBIN="$(LOCALBIN)" go install $${package}; do \
if [ "$$attempt" -ge "$$attempts" ]; then \
echo "Error: Failed to install $${package} after $$attempts attempts." >&2; \
exit 1; \
fi; \
echo "go install of $${package}: attempt $$attempt of $$attempts failed; retrying in $${delay}s" >&2; \
sleep "$$delay"; \
attempt=$$((attempt + 1)); \
delay=$$((delay * 2)); \
done; \
mv "$(LOCALBIN)/$$(basename "$(1)")" "$(1)-$(3)" ;\
} ;\
ln -sf "$$(realpath "$(1)-$(3)")" "$(1)"
endef

# envtest-use runs `setup-envtest use` and retries a failed fetch, because the
# unretried version turned a 504 from GitHub's release-asset CDN into a red
# check on pull requests whose diff held no Go at all (#1603).
#
# Everything except the assets path goes to stderr. .github/workflows/a2a-test.yml
# captures `make -s envtest-path` into a variable and then checks that what it
# captured holds a kube-apiserver, so a retry notice on stdout would break that
# caller rather than inform it.
#
# The two tunables are checked by retry-tunables above before the loop reads them.
define envtest-use
@$(retry-tunables) \
attempt=1; \
while :; do \
if $(ENVTEST) use $(ENVTEST_K8S_VERSION) --bin-dir "$(LOCALBIN)" -p path; then \
exit 0; \
fi; \
if [ "$$attempt" -ge "$$attempts" ]; then \
echo "Error: Failed to set up envtest binaries for version $(ENVTEST_K8S_VERSION) after $$attempts attempts." >&2; \
exit 1; \
fi; \
echo "envtest download attempt $$attempt of $$attempts failed; retrying in $${delay}s" >&2; \
sleep "$$delay"; \
attempt=$$((attempt + 1)); \
delay=$$((delay * 2)); \
done
endef

##@ Setup & Cleanup

.PHONY: dev-rebuild-agent
# The script moved to the repository root's scripts/dev/, so the root Makefile
# owns this target now and this one delegates up. Kept because the target has
# always been reachable from inside k8s-operator/.
dev-rebuild-agent: ## Fast local iteration: rebuild and redeploy an agent image (e.g. make dev-rebuild-agent ARGS="platform").
	@$(MAKE) -C .. dev-rebuild-agent ARGS="$(ARGS)"

.PHONY: images-check
images-check: ## Verify images.json matches pins and the chart mirrors cleanly (delegates to root).
	@$(MAKE) -C .. images-check

##@ Formatting

prettier-check: ## Check Markdown/YAML formatting.
	$(PRETTIER) --check "**/*.{md,yaml,yml}"

prettier-write: ## Apply Markdown/YAML formatting.
	$(PRETTIER) --write "**/*.{md,yaml,yml}"
