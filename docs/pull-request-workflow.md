# Pull-request workflow mechanics

**Scope:** The commands for getting a branch from "about to start" to "merged" in this repository —
finding work already in flight, measuring drift from `main`, validating locally, working the
automated review, the labels the merge queue reads, re-running a check that flaked, quarantining a flaky test, and whose move it is
at any point in between.

**Owns:** the mechanics. Every _requirement_ — that you scan for duplicate work, run the pre-PR
review passes, live-test the change, resolve every thread — is stated in
[`AGENTS.md`](../AGENTS.md) and stays there. This page is what you open at the moment you carry one
out. When the two disagree, `AGENTS.md` is right and this page needs fixing.

A rule about how to run a command correctly can sit here rather than in `AGENTS.md`, because it
means nothing until you have the command in front of you — that self-assigning an issue needs
`triage` access is the example. The test is when a rule has to fire, though, not how
procedural it sounds: that a draft is not in the review queue reads like mechanics, but it has to
reach an agent before it decides to wait, so `AGENTS.md` states it and only the measurement behind
it is here. `AGENTS.md` is loaded into every session and this page is not, so anything that has to
fire before an agent thinks to open a link belongs on that side of the line, not this one.

The split is by form, not by topic: this page owns the mechanics that are commands, and
[`.agents/rules/`](../.agents/rules/) owns the ones that are prose. `AGENTS.md` had no budget left
to hold prose mechanics itself, so the pre-PR passes' went to
[`.agents/rules/pre_pr_review.md`](../.agents/rules/pre_pr_review.md) and the workflow-authoring
rules' to [`.agents/rules/github_actions.md`](../.agents/rules/github_actions.md). A mechanic with
no command in it goes there rather than here, whichever rule it serves.

Related: [`.agents/skills/review-preflight/SKILL.md`](../.agents/skills/review-preflight/SKILL.md)
owns the pre-PR review plumbing,
[`.agents/rules/`](../.agents/rules/) owns the rules an agent follows by family, and
[`.claude/commands/pr-review-batch.md`](../.claude/commands/pr-review-batch.md) owns the mechanics of
reviewing somebody else's pull request.

---

## Check whether someone is already doing it

`AGENTS.md`, "Before Starting a Task", requires this scan and says what to report. Branches live on
forks, so name the upstream repository on every call:

```bash
# Open PRs, with the files each one touches. File overlap is the strongest duplicate
# signal and one call gets it for every open PR.
gh pr list --repo gke-labs/kube-agents --state open --limit 100 \
  --json number,title,author,headRefName,isDraft,updatedAt,files

# Open issues, and who has already claimed them.
gh issue list --repo gke-labs/kube-agents --state open --limit 100 \
  --json number,title,assignees,labels

# Already tried? A closed pull request is a decision, not an absence.
gh search prs --repo gke-labs/kube-agents --state closed --limit 20 '<keywords>'
```

Claiming an unassigned issue, once the user has agreed:

```bash
gh issue edit <number> --repo gke-labs/kube-agents --add-assignee @me
```

`@me` is the account whose token you hold, and `AGENTS.md` is explicit that this makes it a person
you are volunteering. A contributor without `triage` access cannot self-assign; offer a comment
instead.

## Measure how far a branch has drifted from `main`

The files you are changing that `main` has also changed since you diverged — the list `AGENTS.md`
sends you here for:

```bash
# Fetch again before measuring anything. Every command below compares against the
# remote-tracking ref, and one you have not refreshed is stale in exactly the way
# this is about -- it answers "nothing has changed" for a main that has.
# The guard is for the offline case: `git diff` reports an unresolvable range on
# stderr while comm still exits 0, so a missing upstream/main prints an all-clear.
git fetch upstream main
git rev-parse --verify --quiet upstream/main >/dev/null || echo 'no upstream/main -- fetch first'

git rev-list --count HEAD..upstream/main   # how far this branch has drifted

# Files you are changing that main has also changed since you diverged. Three
# things the obvious version of this gets wrong:
#
#   - Your side has to count work that is not committed yet. Mid-branch, most of
#     what you are changing is still in the working tree, and a commit-only
#     comparison calls that case clean. `git diff HEAD` covers staged and
#     unstaged; `ls-files --others` adds files you have created but not added.
#   - --no-renames keeps both sides naming the same path. Rename detection is on
#     by default, so when main renames a file you are editing, its side reports
#     only the new path and yours only the old, and the intersection is empty.
#     Docs restructures move whole trees here, so this is not hypothetical.
#   - The two `...` ranges are in opposite orders -- your side of the fork point,
#     then main's. Do not pass the first as a pathspec to the second: a branch
#     with no commits of its own passes an empty pathspec, which git reads as no
#     filter and answers "every file main touched".
comm -12 <( { git diff --no-renames --name-only upstream/main...HEAD
              git diff --no-renames --name-only HEAD
              git ls-files --others --exclude-standard; } | sort -u ) \
         <(git diff --no-renames --name-only HEAD...upstream/main | sort)
```

`AGENTS.md` says what to do with the result. The one mechanical detail it leaves out: rebase refuses
on a dirty tree, so commit or stash before you start one.

## Local validation before committing

`AGENTS.md` names these checks; the detail is here.

**Formatting.** Run `prettier --write <files>` on changed Markdown or YAML files — `.md`, `.yaml`,
and `.yml` are the three extensions both CI and `make prettier-check` look at, so a reformatted
`.json` file is churn nothing asked for. `make prettier-check` checks all files — note that this
covers files outside your PR scope, while CI only checks the ones your branch changed. Install the version CI pins (see the Install Prettier step
in `.github/workflows/prettier.yml`), e.g. `npm install -g prettier@<that version>`: the manifests
gate in `k8s-operator-test.yml` asserts byte-equality against that version's output, so a skew fails
CI on files you did not touch. Prefer the installed binary over `npx prettier`, which re-resolves the
package against the npm registry on every run and fails outright behind an authenticated mirror —
that failure is why this step has previously been skipped rather than run.

**Shell scripts.** If you change a `.sh` file, run `make shellcheck`. The `validate` job runs the
same target on every pull request, and it is a required check, so a warning-severity finding in
any tracked script fails the merge. Install the shellcheck release that job pins (see the Install
shellcheck step in `.github/workflows/validate.yml`): a different release reports a different set
of findings than CI. A distribution package is whatever release that distribution ships, so check
`shellcheck --version` against the pin and install from
<https://github.com/koalaman/shellcheck/releases> when it differs; the job does the same with the
runner image's package.
Fix a finding or suppress it with `# shellcheck disable=SCnnnn # reason` on the line above the
command (shellcheck rejects a directive placed after one); the Makefile's exclude list is not the
place, and the comment above the target says why. In a mirrored `gke-*` skill, make the edit in
place and record it as a patch with `make skills-refresh SKILL=<skill>`, or `make skills-check`
fails; see `.agents/skills/edit-mirrored-skill/SKILL.md`.

**A new or changed test.** Run it through `scripts/dev/repeat_under_load.sh -- <test command>`.
By default it runs the command ten times pinned to four cores (fewer on a smaller machine, and
unpinned where `taskset` is missing or cannot bind them, which the line then says), with three busy
loops per core on the same cores; `-n`, `-c` and `-l` change those. It keeps each run's output and
prints the line the Testing section carries. A failure in any run blocks the push. The rule is in
`.agents/rules/pre_pr_review.md`, "Repeat a new or changed test".

**Agent blueprints.** If you add a `kubectl get` to a `.py`, `.sh` or `.md` under `agents/`, run
`make cluster-reads-check`. It fails a read of several kinds, or of one kind in one page, across
every namespace as full objects (`-A -o json|yaml`), because the credential proxy cuts such a reply
at its output cap on a large cluster. Read one kind per call, project the fields with
`-o jsonpath=` or `custom-columns=`, or read per namespace; the reads already in the tree are pinned
with a reason in `scripts/cluster_reads_allowlist.txt`, which only shrinks, except for an
`unresolved-kinds` read of one runtime kind per call that falls back when the broker cuts it, which
is pinned with a reason that says so. A Markdown span that
quotes the shape only to warn against it carries `<!-- cluster-reads-check: warning -->` on its
line, and the check skips the spans on that line. CI runs the same check through
`scripts/test_check_cluster_reads.py`.

**SQL in the session KV server.** If you add or change a SQL statement in
`agents/platform/scripts/session_kv_server.py`, `findings_queue.py`, `session_retention.py`,
`session_manager.py`, `chat_notify.py` or `eod_report_generator.py`, run `make sqlite-plan-check` (it imports the server, so it needs
`make test-python-deps`). It prepares every fixed statement under `EXPLAIN QUERY PLAN` against the
schema the server builds and fails a plan that reads a whole table this repository defines (a
`SCAN <table>`, through an index or not, since a scan through an index walks the whole index; or a
`SEARCH` through an automatic index, which is built by reading the table), because such a read
grows with the fleet; a scan through a partial index passes as bounded only when the script's
`BOUNDED_INDEXES` vouches for that index's `WHERE` as a bound (the pending drift backlog today).
A statement handed to a helper that executes its parameter (`_ids_where_in`) is read at the call
site, an `IN` list's `",".join("?" * n)` marks as one parameter (a `VALUES` row built that way is
dynamic, since its count is the statement's shape). Statements on the Hermes tables the script's
`FOREIGN_TABLES` lists are skipped; a statement on any other table the schema does not build fails
the check until the table is built in the schema or listed there with its owner; a statement on a
table any target creates itself fails until that table is built in the schema (a `FOREIGN_TABLES`
entry for a created table is itself a problem); and a statement that names an owned table beside a
Hermes one fails rather than skipping, since the owned read cannot be planned here. The scans
already in the tree, and the statements the check
cannot read statically (one `(dynamic)` entry per function), are pinned with a reason in
`scripts/sqlite_query_plan_baseline.txt`: a rise against an entry fails, so a new scan or a new
dynamic statement needs a baseline hunk the reviewer sees. CI runs the same check through
`scripts/test_check_sqlite_query_plans.py`.

**Docker build.** Validate the agent runner Dockerfile by building it locally:

```bash
docker build --platform linux/amd64 -f deploy/docker/Dockerfile --target platform .
```

`make docker-build-platform` runs the same build and supplies `HERMES_AGENT_TAG` from `tags.env`,
the build argument the Dockerfile has no default for and the `Docker Build` CI job passes from the
same file.

Keep `--platform linux/amd64`: the base images are multi-arch and deployment targets are amd64 GKE
nodes, so a bare build on an arm64 machine produces an image that cannot run on the cluster (#560).

**Image layer budget.** If you add a `RUN` or `COPY` to `deploy/docker/Dockerfile`, build the
`platform` target with `-t platform-agent:latest` and run `python3 scripts/check_image_layers.py`.
Docker's overlay2 driver stops mounting at 128 layers and `agent-base` → `platform` is the deepest
chain the file ships; the gate fails at 120, leaving a fix somewhere to go. Because buildx has no
such limit, an over-budget image passes every PR build and fails only in Cloud Build, on main,
after merge (#658). CI runs the same check in
`docker-build.yml`. The docstring in `scripts/check_image_layers.py` owns which image the gate points
at and why — read it before changing the target.

**Third-party download retries.** A non-piped `curl` that fetches over the network in
`deploy/docker/Dockerfile`, `deploy/sandbox/Dockerfile`, `hack/ci-env.sh` or
`.github/workflows/validate.yml` needs both
`--retry N` and `--retry-all-errors` — the count alone does not survive a connection reset
mid-transfer, and without either a bad second from the upstream CDN fails a build that has
nothing to do with the download. `tests/test_third_party_download_retry.py` fails the pull
request otherwise, and its `DOWNLOAD_SOURCES` is the hand-maintained list of files it walks — a new
file that downloads something is not covered until it is added there. A download piped into a
consumer is exempt, because curl retries by restarting the transfer and the consumer has already
been fed the bytes of the failed one. A GitHub release download in either Dockerfile must keep
retrying for at least four minutes, which is `--retry 8`: GitHub's release-asset CDN can fail one
runner for minutes while it serves others, and curl's doubling backoff waits 255 seconds over eight
retries but 31 over five. The test reads that wait from the flags, where `--retry-max-time` can only
shorten it; a release URL fetched any other way, such as a wget loop, an `ADD` or a piped curl,
fails it.

`docker-build.yml` also retries whole steps: the buildx setup and each image build that fetches
from the network run once more, after a pause, when the first attempt fails. The buildx retry pulls the same builder
image from Docker Hub, because the `mirror.gcr.io` throttle outlasts the pause;
every other retry repeats its first attempt. The in-image gate
check runs once, because its failure is a test verdict. A new `docker/setup-buildx-action` or
`docker/build-push-action` step there takes the same id, pause and retry steps, or joins
`_EXEMPT_STEPS` with a reason; a retry that changes an input is named in `_RETRY_INPUT_OVERRIDES`. `python3 -m unittest tests.test_docker_build_retry` checks the
shape.

The agent sandbox, kube-proxy and operator Dockerfiles run their Go module fetches through
`hack/go_fetch_retry.sh` (`/usr/local/bin/go-fetch-retry` in the image). It runs a fetch again, up
to three times with a growing pause, when the Go module proxy or checksum database answers with a
transient `stream error: ... INTERNAL_ERROR`, because Cloud Build and the GHCR publish have no step
retry (#9932). It changes no verification setting. The sandbox's `yq-builder` stage goes without
it, because that stage may take no file but its pins (`tests/test_sandbox_yq_from_source.py`), so its
module proxy fetches stay exposed. `python3 -m unittest tests.test_go_fetch_retry` holds the helper's
behaviour and checks that every other module fetch in those builds goes through it.

`deploy/docker/Dockerfile` uses the same helper in `watcher-builder`, `a2a-builder`, and
`gh-builder`, because a failed `RUN` keeps no module and the step retry starts the download again.
`watcher-builder` and `a2a-builder` each download their modules ahead of the sources and then set
`GOPROXY=off`, so the build and the notices read the module cache only; `tests.test_go_fetch_retry`
holds the helper in all three stages and that download-before-build order in the first two.

`docs-deploy.yml` retries its `actions/deploy-pages` step with the same pause and retry steps,
because the Pages service now and then refuses or times out a deployment that a later attempt
completes. `python3 -m unittest tests.test_docs_deploy_retry` checks the shape.

`tests/test_third_party_download_retry.py` gates more than the flags. It also runs the envtest retry loop in `k8s-operator/Makefile`,
the `go install` retry behind setup-envtest, controller-gen and kustomize, `a2a-test.yml`'s
nats CLI install step, `python-tests.yml`'s operator module download steps and the `terraform init`
retry in `validate.yml`'s Terraform steps against stubs, pins `make terraform-test`'s `terraform init` retry schedule (`TERRAFORM_TEST_INIT_ATTEMPTS` and `TERRAFORM_TEST_RETRY_DELAY_SECONDS`) to `k8s-operator/Makefile`'s (`tests/test_terraform_module_tests.py` runs that loop against stubs), and
reads the envtest cache steps in `k8s-operator-test.yml` and `a2a-test.yml` —
one shared key, restored everywhere and saved only on main — so editing the macro or dropping a
cache step fails it too. Run it with `python3 -m unittest tests.test_third_party_download_retry`.
`make test-bench-deps` retries its pip install the same way, because the devops-bench pin is a git
clone that pip does not retry, and `tests/test_bench_deps_install_retry.py` runs that loop against a
stub pip. The artifact download in `python-tests.yml`'s join gets a second attempt a minute after a
failed first one, because the action's own retries ran out twice with every shard uploaded;
`test_the_join_downloads_the_shards_coverage_twice` in `scripts/test_integration_contracts.py` holds
that shape. Every workflow that restores an Actions cache caps `@actions/cache`'s wait on one
segment at a minute (`SEGMENT_DOWNLOAD_TIMEOUT_MINS`), so a restore the service refuses under the
account's egress limit falls through to a cold install instead of holding the step for ten;
`.agents/rules/github_actions.md` has the rule and `tests/test_cache_segment_timeout.py` holds it.

**Operator code.** If you modify `k8s-operator/`, run `make` or `go build` inside that directory to
ensure compilation succeeds.

**A2A module code.** If you modify `a2a/`, run `make gosec` from the repository root (it scans every
module; the CI step scans `a2a/` alone, with the same binary built from `hack/gosec/go.mod`'s
pin), then `go vet ./...` and `go test -race -timeout 20m ./...` inside that directory — what the
`A2A Module Tests` CI job runs for this module (its slowest package has run close to go test's
default 10 minutes under `-race`). Then run `go test -timeout 20m ./lib/answerscrub/` there, without
`-race`: that package's large-input tests skip under `-race` (`largeInput` in
`a2a/lib/answerscrub/large_input_test.go`), and the CI job runs this second pass too. The conformance suite starts an embedded
JetStream server, so no cluster or credentials are needed. The CI job additionally installs the
envtest binaries and the `nats` CLI; without them the auth callout's API-server and CLI cases skip
and the run still reports green. To match it, run with
`KUBEBUILDER_ASSETS="$(make -C ../k8s-operator -s envtest-path)"` — the path is relative to
`a2a/`, and getting it wrong makes the substitution empty and the cases skip exactly as if it had
not been set.

**Image pins.** `images.json` is the source of truth for every image an install pulls, but a bump
starts there and rarely ends there. Several images keep a second copy that the file is the source
for — a chart value, a Dockerfile `ARG` default, a compiled constant in the operator, the chart's
template default for the A2A bus's four (`kube-agents.a2aBusImageDefaults` in
`charts/kube-agents/templates/_helpers.tpl`) — and
`make images-check` is what holds them in step. It covers every image the chart renders, on a
default and a mirrored install, what each off-by-default toggle it renders adds to each (the
GitHub token minter, the web console, the cluster profile, Hindsight), and the four bus env vars of
a `helm upgrade --reuse-values` render from before `a2aBus` (no `a2aBus` key), unmirrored and
mirrored; the build-time
bases against their Dockerfile `ARG` defaults; the Go builder pin against the `go` directive in
`k8s-operator/go.mod`; the pins and repositories compiled into the operator binary (the fluent-bit
fallback, the NATS, NATS exporter and nats-box pins, the A2A `next`-stack image names) and the gateway binary's
worker repository; the example manifests; the kustomize integrations, which it requires to name a variable the file owns
rather than a literal; and the `cert_manager_version` default in
`terraform/examples/full-install/variables.tf`, with its commented copy in the tfvars example,
against the tag of the cert-manager pins. It requires each `third-party` and `build-time` entry to
pin `tag@sha256:<digest>`: read the digest with `crane digest <repository>:<tag>`, which for a
multi-platform image is the digest of the index. A Dockerfile `ARG` default holds the whole pin, so
a line that needs the tag alone cuts the value at its `@` (the Envoy license download:
`${ENVOY_VERSION%%@*}`). It also reads each Dockerfile of the tree that
git does not ignore
(`scripts/check_dockerfile_sources.py`): each base image must be the repository and the pin of a
`build-time` entry of `images.json`, and each `curl -o` or `wget -O` download must have a
`sha256sum -c` line for that file after it in the same `RUN`. The script names the lines and the
files that it lets pass, each with a reason, and its docstring lists the downloads that it does not
see. To approve a new base image, add a `build-time` entry to `images.json`. Copies it does not
reach, where a stale pin passes every check: the
example fluent-bit tags in `INSTALL.md`, the commented example in
`k8s-operator/config/manager/manager.yaml`, and the cert-manager example in the header comment of
`scripts/mirror_images.sh` are prose; the `python` pin of the scripted model in
`hack/ci-install-smoke.sh` (`SCRIPTED_MODEL_IMAGE`) and the `distroless-static` pin of the `crane`
build in `tests/e2e/operator/agentplugins_e2e_test.py` (`OPERATOR_BASE_IMAGE`) are copies with the
digest. So: bump the pin in
`images.json`, run `make images-check` and `make docs-generate`, then grep the tree for the old
version before opening the pull request. A bump of a tag reads its digest again with
`crane digest <repository>:<tag>`: `make images-check` holds the form of a pin and does not compare
the digest with the tag, so a new tag beside the old digest passes it. The weekly pin report
(below) reads the digest of each tag from its registry and marks a pin whose tag has another one. Any Envoy tag bump fails the `credential-proxy` build until `hack/licenses/envoy/` is regenerated with `python3 hack/licenses/envoy_notices.py generate --version <tag> --out hack/licenses/envoy` (digest-only refreshes of the same tag pass with the existing notices); if Envoy's `LICENSE`, `NOTICE`, or `Cargo.lock` changed, move `ENVOY_LICENSE_SHA256`, `ENVOY_NOTICE_SHA256`, or `ENVOY_CARGO_LOCK_SHA256` in `deploy/docker/Dockerfile` too (and update `hack/licenses/envoy-cargo-notice-exceptions.txt` if a new Envoy Rust crate omits its license file).

**A new release image.** Adding a name to `REQUIRED_RELEASE_IMAGES` in `scripts/release/common.sh`
makes every release promote that image to GHCR. The promote pushes with the release workflow's
`GITHUB_TOKEN`, which can push to a package that exists but cannot create one in the org. So before
the pull request merges, an org admin has to create the package `ghcr.io/gke-labs/kube-agents/<name>`,
make it public, and grant `gke-labs/kube-agents` write access under "Manage Actions access". Until
then the daily release fails at the promote. `validate.yml` probes GHCR anonymously for each name a
pull request adds and posts a warning for one with no public package
(`scripts/release/check_new_release_image_packages.sh`). The check is advisory and never fails the
job. It can't see the Actions-access grant, so confirm that one with the admin. The release side of
the list is described in [`scripts/release/README.md`](../scripts/release/README.md).

**Refresh cadence.** The owners of the area "Container images and runtime assets" in
[`ownership.md`](ownership.md) set the refresh cadence for the `third-party` and `build-time` pins
of `images.json`, and they do the refresh, with the steps above. The cadence is 30 days as a first
value, and the owners change it to the number that fits their work. A refresh looks at each such
pin: it moves a pin that has a newer release upstream, moves a pin by digest whose tag has a new
digest, and leaves a pin that is current. Upstream builds the tags of the `ubuntu`, `python`,
`distroless-static`, `golang` and `debian` entries again when their operating system packages get
fixes, and the tag does not change: the new digest is the only signal, and the digest pin holds
each image build to the old packages until the refresh moves it. Move such a pin with
`crane digest <repository>:<tag>`: write the digest to `images.json`, to the `ARG` default of each
Dockerfile and to the two copies with the digest named above, then run `make docs-generate`. A
Critical or High fix in a base image does not wait for the cadence: move the digest at once.
[`image-pin-report.yml`](../.github/workflows/image-pin-report.yml) runs each Monday and lists in
its job summary the age of each pin, a newer patch release or release line where the registry has
one, and a tag that has a new digest. Above the table, one line names the pins that are due: older
than the cadence, with something newer upstream. A `build-time` pin whose tag has a new digest is
due at any age, with no wait for the cadence: no image build gets the new base until the pin moves.
A `third-party` pin whose tag has a new digest is due only when it is older than the cadence. An entry of `images.json` can state a hold: a
`lineHeld` field, whose text is the reason, says that the owners keep the pin on its release line on
purpose. The report then reads only the patch releases and the digest of that pin, so a newer release
line does not make it due. The NATS hop entries state one, since each pins a version the bus upgrade
steps through. The report changes no pin and opens no pull
request. It does not read the release date of a tag, so it also shows a release that is only some
days old.

A release tag is a version with a patch number and no suffix (`v1.2.3`, and not `1.2.3-alpine`). It
names one release, and upstream does not usually build it again. When such a tag has a new digest,
the report says so on its own line, at any age of the pin. Examine the new image and the reason for
the change before you move the pin. A pin can also be the manifest of one platform in the index of
its tag, and not the digest of that index. The report shows such a pin as not checked, because it
can never equal the digest of the tag. First find why the tag and the pin differ, then write the
digest of the index with `crane digest`. If the report cannot read the two manifests for this check,
the pin shows a new digest.

The same run can keep one tracking issue current with the pins that are due, so that the owners do
not have to open the run. The issue has the label `images:pin-refresh`. The run opens the issue when
a pin is due, with the primary owner of the area as its assignee. While the issue is open, each run
replaces its text and adds a comment when another pin becomes due. The run closes the issue when no
pin is due; if a person closes it while a pin is due, the next run opens it again. The report cannot
say whether some pins are due: a pin that is older than the cadence and whose registry read failed or whose pin is a platform digest,
a `build-time` pin by digest whose digest the report could not compare, and a pin whose age git did not give. Such a pin is listed as not checked: it opens no issue, and it
keeps an open issue open. Nothing writes until a maintainer starts it: a run by hand with `dry_run`
left on prints the action for the tracking issue and sends only reads for it, a run by hand with
`dry_run` off writes, and the weekly run writes only while the repository variable
`IMAGE_PIN_TRACKING` is `on`. A run that writes refuses a ref that is not `main`.
[`scripts/image_pin_tracking.py`](../scripts/image_pin_tracking.py) holds the rules and the text of
the issue.

**Tool pins.** A job of the same weekly workflow reports the pins of these tools in the image
Dockerfiles: helm, yq and tofu in `deploy/sandbox/Dockerfile`, and gh in `deploy/docker/Dockerfile`.
The report also has a row for Node, npm, uv, gcloud and kubectl, which stay a bump by hand, and a
row `go` for the Go patch bump; later paragraphs have their rules, and the rest of this one is
about the four tools above.
helm, yq, tofu, and gh are compiled from their Go modules in builder stages, so each pins a version
and one module sum (`HELM_MODULE_SUM`, `YQ_MODULE_SUM`, `OPENTOFU_MODULE_SUM`, `GH_MODULE_SUM`). gh
also pins the sha256 of its license text (`GH_LICENSE_SHA256`, read from the source repository at
the tag of the version).
That sum is the `h1:` hash of the module in a `go.sum` line. Each builder stage stops unless the
module it downloads has that sum.
[`scripts/tool_pin_report.py`](../scripts/tool_pin_report.py) holds the rules. The job changes no
pin and opens no pull request: its report is the job summary, with one row for each tool. A pin
moves only to a patch release on the line of the pin (`3.22.1` to `3.22.2`). A newer line (`4.3.3`)
is in the table for a person, who decides that bump. The cooldown is 7 days: a pin moves to a
release only when its publish time on GitHub is 7 days old or more. That is the same number as the
`cooldown` of Dependabot in `.github/dependabot.yml`; `scripts/test_tool_pin_report.py` holds the
two equal. A younger release is in the table with the day on which it leaves the cooldown. Before a pin moves
for helm, yq, tofu, or gh, the job downloads the zip file of the module from `proxy.golang.org`,
computes the module sum, and requires that sum in the answer of the Go checksum database
(`sum.golang.org`). The job does not verify the signed tree of that answer: the comparison trusts
that host and the HTTPS transport. To get the sum by hand, run
`go mod download -json <module>@v<version>` and read `Sum`. The run keeps the pins that can move as
one patch file, the artifact `tool-pin-patch`. To apply it, run
`gh run download <run id> -n tool-pin-patch` and then `git apply tool-pins.patch` in the repository
root, and open a pull request with the change. A Critical or High security fix does not wait for
the weekly run or for the cooldown: bump the pin by hand at once. A run by hand with `skip_cooldown`
on, and `dry_run` left on, gives the patch for a release that is younger than 7 days. That patch
holds each of those four tools with a newer patch release, and the bump of Go when a newer Go patch
is out (the row `go`, below); remove the part of a tool that must wait.

The same run can file one issue for each of helm, yq and gh whose pin can move, so that a
contributor opens the pull request. The issue has the label `ci:tool-pin` and no assignee. A
contributor finds it by that label and claims it as
[`agents/contributor/AGENTS.md`](../agents/contributor/AGENTS.md#claiming) says: it assigns itself.
The text of the issue holds the `ARG` lines with their old and new values, the release, and where
each sum comes from. A run opens at most one issue for a tool. It closes an issue as completed when
its values are on `main`, also when the issue has an assignee or the label `needs-human`. It leaves
each other issue that has an assignee or the label `needs-human`, and opens no issue for that tool.
It closes an issue as not planned when the report finds another change for the tool, or none. It
opens no second issue for a change whose issue is closed. tofu gets no issue:
`hack/install-opentofu.sh` holds a second copy of its version, with two sums of the release
archives that the report does not compute. Nothing writes until a maintainer starts it: a run by
hand with `tool_pin_issues` set to `dry-run` prints each action and each text and sends only reads,
a run by hand with `write` writes, and the weekly run writes only while the repository variable
`TOOL_PIN_ISSUES` is `on`. A run that writes refuses a ref that is not `main`. A run with
`skip_cooldown` on files no issue and prints no dry run of the issues. A person can still do the
bump by hand, with the patch file or without it; the next run closes the issue of that bump.
[`scripts/tool_pin_issues.py`](../scripts/tool_pin_issues.py) holds the rules and the text of the
issue.

Node, npm, uv, gcloud, kubectl and leeway stay a bump by hand. The report has a row for Node
(`NODE_VERSION` in `deploy/docker/Dockerfile`), npm (`NPM_VERSION` in `deploy/docker/Dockerfile`),
uv (`UV_VERSION` in `deploy/docker/Dockerfile`), gcloud (`GCLOUD_VERSION` in
`deploy/docker/Dockerfile`) and kubectl (`KUBECTL_VERSION` in `deploy/sandbox/Dockerfile`), and the
patch never holds them. A newer release on the line of such a pin shows with the words `by hand`,
and the cooldown applies to Node, npm, uv and kubectl. The line of Node and of npm is its major
(`26`, `11`); the line of uv and of kubectl is its minor (`0.13`, `1.38`), and a newer minor shows
as a newer line. npm and uv are a bump by hand because each pin is a floor: the image build
installs the pin only when the tool of the base image is older, so a person decides the move. The
row of gcloud reads the package index of the apt source that the image build installs
`google-cloud-cli` from. That index has no publish time, so the cooldown does not apply to this
row, and its line holds no number, because the first number moves with each release. kubectl
has a copy in each Dockerfile that installs it, and a version change measures its cost table again.
The image builds fail for a kubectl with a global flag that the tables of `command_policy.py` do not
have (`deploy/sandbox/check_kubectl_global_flags.py`); add the flag to the table that fits it.
The report reads the copy in `deploy/sandbox/Dockerfile` only. A Node bump moves `NODE_VERSION` and
the two `NODE_SHA256_*` lines below it, with the digests from the `SHASUMS256.txt` of the release.
A uv bump moves `UV_VERSION` and the two `UV_SHA256_*` lines below it; an npm bump moves
`NPM_VERSION` only. The release list of npm also holds the releases of its workspace packages, so a
pin of npm that is far behind can be absent from the list that the report reads; its row then shows
as not checked. leeway is not in the
report.

The Go that compiles yq, helm, leeway, tofu, and gh is not
a tool pin: it is the Go builder image (`GOLANG_VERSION`), and `*_MIN_GO_VERSION` in the Dockerfiles
(`YQ_MIN_GO_VERSION`, `HELM_MIN_GO_VERSION`, `LEEWAY_MIN_GO_VERSION`, `OPENTOFU_MIN_GO_VERSION` in
`deploy/sandbox/Dockerfile`, and `GH_MIN_GO_VERSION` in `deploy/docker/Dockerfile`)
is the lowest Go each build accepts. The builder tag names a Go patch, so the images do not take a
new Go patch by themselves. On each Go patch release, move the `toolchain` line of every `go.mod`,
the `golang` tag of `images.json` and each `GOLANG_VERSION` default together in one change;
`tests/test_go_toolchain_floor.py` fails when they name different patches. The report has a row
`go` for this bump: the Go of the `toolchain` lines, a newer patch on its line, and a newer line
for a person. The day of a Go release is from the release history of go.dev, and the cooldown
counts from the end of that day. The cooldown is for the Go release and not for the digest:
upstream builds a tag again when packages of its base get fixes, and the bump takes the digest that
the tag has at the read. When a patch can move, the patch file holds the whole bump: the
`toolchain` line of each `go.mod`, and the tag with its digest in `images.json`, in each
`GOLANG_VERSION` default and in the generated page of the images. The report reads the digest of
the tag `golang:<patch>`, with the suffix of the pin, from the tag page of Docker Hub, and the bump
is in the patch only when the mirror the presubmit build pulls `golang` from serves the manifest of
that digest; else the row shows as not checked. No issue is filed for the row `go`, and the patch
moves no floor.
For a bump by hand, check first that the mirror serves the digest of the pin
(`crane manifest mirror.gcr.io/library/golang@sha256:<digest>`). The build pulls by digest, so the
tag of the mirror can be older and the build still passes. Raise the floor, and `_GO_FLOOR` in
`tests/test_sandbox_yq_from_source.py`, in the same change when the patch corrects a finding that a
scanner reports for yq. A kubectl bump also moves `KUBERNETES_TAR_SHA256` in each Dockerfile that
has it: the sha256 of the `kubernetes.tar.gz` of that version, from the `.sha256` file beside it on
`dl.k8s.io`. The build takes the license texts of kubectl from that archive.

**New pins.** A change that introduces a version (a dependency, a tool, an image, a GitHub Action)
runs `make new-pins LATEST=1` and pastes what it prints under **Testing**.
[`dependency_pins.md`](../.agents/rules/dependency_pins.md) owns the rule, the exceptions and what
the report cannot read. `BASE=<ref>` names another base than `upstream/main`, and
`GITHUB_TOKEN="$(gh auth token)"` raises the request limit of the GitHub Actions lookups.

**CodeQL alerts.** CodeQL runs here through
[`codeql.yml`](../.github/workflows/codeql.yml): on every pull request that touches Python, Go,
JavaScript or workflow files, pull requests from forks included, on pushes to `main` and
`release/**`, and weekly. A push runs the workflow file on the pushed branch, so a release line
is covered once it is cut from a `main` that carries the file; a line cut before that
(`release/0.17` and older) gets no analysis after default setup is off until the file is
back-ported to it. It needs GitHub's default setup off: GitHub rejects the workflow's
uploads while default setup is on, so an administrator switches it off when this workflow lands
and leaves it off, and turning it back on fails every run at upload. A pull-request
run analyses the merge commit and reports the findings on changed lines as annotations on the
pull request and in the `CodeQL` check that GitHub posts once the `Analyze (<language>)` jobs have
uploaded, so an alert a change would introduce shows up before the merge. It does not show an
alert closing: a pull-request run reports changed lines only, and an absent annotation is not
evidence. To show an alert closing, or to see one before the pull request opens, reproduce it
locally: install the CLI as a `gh` extension, pin it to the version the alert's `tool.version`
reports, and build a database once before the change and once after. For Python the database is
over a scratch tree holding the flagged file at its repository path, or over the whole tree when the
alert's source is in another file (a `py/polynomial-redos` alert's user-provided value can be): the
flagged file alone then reports nothing. For Go it is over the module
that holds the file, because a Go database is built rather than read, and the build is named rather
than left to the autobuilder, which runs whatever build file its source root holds (from the
repository root, `make`, whose default target is the platform image's Docker build; it fails
fast on a runner where the image tag is empty and runs for real where it is not):

```bash
gh extension install github/gh-codeql
gh codeql set-version 2.27.3 # the alert's tool.version
# Python: the flagged file alone, at its repository path under /tmp/cq/tree,
# or --source-root . from the repository root when the source is in another file
gh codeql database create /tmp/cq/db --language=python --source-root /tmp/cq/tree
gh codeql database analyze /tmp/cq/db \
  codeql/python-queries:Security/CWE-312/CleartextLogging.ql \
  --download --format=sarif-latest --output /tmp/cq/out.sarif
# Go: the module that holds the flagged file, built under the tracer
gh codeql database create /tmp/cq/db-go --language=go --source-root a2a \
  --command 'go build ./...'
gh codeql database analyze /tmp/cq/db-go \
  codeql/go-queries:Security/CWE-312/CleartextLogging.ql \
  --download --format=sarif-latest --output /tmp/cq/out-go.sarif
```

An alert names a rule id, not a query. The query is the `.ql` in the pack whose `@id` matches it:
after the first `--download`,
`grep -rl '@id py/clear-text-logging-sensitive-data' ~/.codeql/packages/codeql/python-queries/`
finds `Security/CWE-312/CleartextLogging.ql`, and `CleartextStorage.ql` beside it is the storage
rule; the same grep for `@id go/clear-text-logging` over `codeql/go-queries/` finds the Go query
above. The before run has to reproduce the alert at `main`'s line, and the SARIF's `codeFlows`
names the source the flagged line was reached from; the after run reports none. Quote both under
**Testing**. The pack `--download` resolves can differ from the one the hosted analysis ran, so the
code-scanning tab on the merged head is still the final check.

**Image vulnerability scan.** [`image-scan.yml`](../.github/workflows/image-scan.yml) scans the
images that an install pulls for known vulnerabilities and for the licenses of their packages, at the
pins of the newest release. The license part counts each license category for each image, names each
package with a forbidden license, and keeps the license list of each image as an artifact. It is a
report, and it stops no merge and no release: its job is not a required check, and the release
workflow has no step for it. Its job also stays green when a registry, the scanner or code scanning
fails: the job summary then says what was not scanned. It runs on a pull request only when the pull
request changes the workflow or `scripts/image_scan.py`. A bump of a pin in `images.json` shows in the scan after the
release that ships it. A scheduled run compares with the last scheduled or manual run on `main` that sent
its result to code scanning: a Critical or High finding is new when that run had the image and not the
finding. A run for a release compares with that same result, and the runs on `main` do not compare with the
result of a run for a release. A run of a pull request reads no earlier result, so it reports no finding as
new. The header of `image-scan.yml` says what a run reports and where.

**Terraform module tests.** If you change a module or composition under `terraform/`, run
`make terraform-test`. It runs the `terraform test` suite of each directory under
`terraform/modules/` and `terraform/examples/` that has a `tftests/`, against mocked providers, so it
needs no credentials and makes no cloud call (without a committed `.terraform.lock.hcl`, `terraform init` still queries `registry.terraform.io` on every run and downloads providers unless `TF_PLUGIN_CACHE_DIR` is populated and `TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=true` is set, as the `validate` job does, retrying up to `TERRAFORM_TEST_INIT_ATTEMPTS` times from `TERRAFORM_TEST_RETRY_DELAY_SECONDS`); it needs Terraform 1.15 or newer (the Makefile's `TERRAFORM_TEST_MIN_VERSION` says
why), above the 1.5 floor the modules and the installer declare, and the `validate` job runs it on
the version it pins. Suites go in `tftests/`, for the reason
[`testing-map.md`](testing-map.md#the-trap-that-spans-every-tier) gives. `make verify` below includes it.

**Everything at once.** `make verify` runs what a pull request must pass offline — Go build, vet
and test, the Python suites, the conformance suite, the Terraform module tests; gosec is the
exception (`make gosec`, below). The per-area targets, for a faster loop while you work:

- `make shellcheck` — the `validate` job in `Validate Repo Structure` runs it after the structure
  check; see **Shell scripts** above for the release to install.
- `make validate` — the structure check in the `Validate Repo Structure` job; fails if skills
  live under `agents/*/defaults/skills/` instead of `agents/*/skills/`.
- `make -C k8s-operator test` — manifests, generate, fmt, vet, the Python suite under
  `k8s-operator/internal/controller` (the gateway's leader-election wrapper; `make test-python`
  runs it too), then the envtest download and `go test`. The `Operator Tests` job runs it after
  its gosec step (which the target does not include; `make gosec`, below, does) with
  `--assume-old=manifests --assume-old=generate --assume-old=fmt` because earlier steps in that
  job already run `gofmt`, `make manifests`, and `make generate`.
- `make test-integration` — the seam tier only, for a component another one talks to across a
  process or protocol boundary. Install a Go toolchain first: the injector seam compiles the real
  Go event-watcher client, and without `go` on `PATH` its tests skip and the run still prints
  `OK`. [`tests/integration/README.md`](../tests/integration/README.md) is the tier's contract;
  [`testing-map.md`](testing-map.md) says which suite runs where.
- `make docs-check`, plus `cd docs/site && npm ci && npm run build` if you touched `docs/site/`.
  `make docs-check` needs `go` on `PATH`: the CRD field pages are read from the operator's Go API
  types, and the check fails without it.
- `make gosec` — gosec, built once from `hack/gosec/go.mod`'s pin, over every Go module; the
  scan CI runs on each module. Not part of `make verify`: a cold build and scan take minutes.

## The automated review

`AGENTS.md`, "Automated Review After Opening a Pull Request", says what `kube-agents-bot` is, when
it runs, and what you owe its findings. This section is how you watch for one and answer it.

### How to read it

A 👀 reaction means the review started; a posted review means it finished. Across #630–#699 the 👀
landed within seconds of the trigger, and the review a median of **9 minutes** after that — 15
minutes at the 90th percentile, 45 in the slowest of the 54 reviews in that range (#634, an XXL
diff). A `/review` re-read is no quicker: median 11 minutes, and none of the 42 measured took longer
than 22. A review that runs always reports back, so a one-line "no findings" is a result, not
silence. Findings arrive as inline comments badged 🔴 High, 🟠 Medium, or 🟡 Low; findings the bot
could not anchor to a changed line appear in the summary body under **Findings outside this diff**. A
👀 with nothing following it is a bug in the bot, not a verdict — it happened to 3 of the 57 pull
requests picked up in that range (#647, #649, #679), which is rare enough to be worth waiting through
and common enough that you must not wait forever.

### What the check means

The `AI Review` check run beside the review is what `.github/workflows/auto_request_review.yml`
reads before it assigns a human — green on any round, or the third round whatever the colour (below)
— and what it says depends on the round. The reason it depends
on the round: once a first round was answered, further rounds kept about 2.5 findings each without
decaying, two thirds of them on code the previous round had already read, and most held checks held
on Medium alone — pull requests stopped converging on green while nearly everything they were shown
was being fixed (gke-labs/kube-agents-bot#191 has the measurement).

- **First review of a pull request:** `success` only on "No findings" (low-severity items folded
  into the body do not count); `neutral` under `Found N issues` when anything held.
- **Any later review of the same pull request**, once the bot has reviewed it at an earlier commit
  and can read that round back: only 🔴 High holds, and the description finding if the body still
  owes an answer, whether or not its thread is resolved. 🟠 Medium findings are still posted as threads with their fix and still
  counted in the title, but the check is `success` under `Found N issues, none holding`, and the
  review body carries a _Second look_ sentence beside the bar it applied. A Medium here needs no
  further round: fix it only if you would have unasked, saying so in the thread, or answer it there
  and resolve it, per the section below ([green is settled](#green-is-settled)); the check is not
  waiting on it.
- **Back on the first review's bar:** a diff that has more than doubled in lines since the commit
  the bot last reviewed — the softer bar is earned by a review of roughly this change, not by a
  commit count — and, silently, a pull request whose earlier round the bot could not read back (a
  reviews listing past its page cap, or a last-reviewed commit with no manifest in its bucket); the
  bot's log line `not a second look at …` is the only tell.
- **`/review` on a commit the bot already reviewed** re-cuts that review at whichever bar it
  recorded, without reading again: it neither earns nor loses the second look. Of the description
  it re-checks only that no section is missing or empty; `/review fresh` reads the commit and the
  body again.
- **`neutral` on any round** also covers the description finding, a change not fully checked, a
  review that broke, and a push since the last review (the pushed commit carries the previous title
  and no verdict).
- **The third round summons a human whatever the colour.** Once the bot has reviewed three distinct
  commits of a pull request, a grey check on a review it finished (its summary ends in the
  `ai-review:` tally with `findings` or `clean`) requests a reviewer exactly as green does, once:
  the workflow posts a hand-off comment carrying a marker, and a later grey round with that marker
  on the pull request asks nobody again. A pushed commit's carried-title row, a broken or superseded
  entry, and a re-cut of a commit already read do not count as rounds and never clear it. Measured
  before the rule (gke-labs/kube-agents-bot#191, 2026-10-08): the first human review arrived a median
  eleven hours and two rounds after round three, and two thirds of pull requests saw no further bot
  round once a human had reviewed — the human is what ends the loop, so the human comes earlier.

### Waiting for it

Poll on a schedule rather than continuously — nothing is worth checking in the first 5 minutes, then
once a minute. Expect the review by 15 minutes; at 30 with nothing posted, stop waiting and tell the
user the bot dropped this one. Nothing retries on its own, so ask whether to spend a trigger — and
say which: a review that goes missing was a first-review-width one, so `/review all` is what replaces
it, and `/review` narrows the retry to what the bot is certain of (plus any marked high-severity near
miss).

Two things make a wait read wrong:

- **The 👀 does not come back.** A reaction is one per user, so the eyes from the first review are
  still sitting there when you comment `/review` or mark a draft ready. Only the review list moves:
  note how many bot reviews exist _before_ you re-trigger, and wait for that count to change rather
  than for a reaction that already fired.
- **A draft is not waiting on anything.** The trigger is ready-for-review, not opened. Every
  multi-hour gap in the range above was a draft sitting unreviewed by design — #652 for 12 hours,
  #659 for 18 — and measured from the ready event each was picked up in seconds. Do not start the
  clock, or report the bot broken, while the pull request is still a draft.

Poll with:

```bash
# Both commands name gke-labs/kube-agents explicitly: PR branches live on forks,
# but the review lives on the upstream pull request.

# Has the bot reviewed yet? Takes the LAST bot review and prints its timestamp
# first: after a /review the earlier review is still there, and reading it back
# looks exactly like the new one having landed. No output = no review yet.
# (gh reports the login without the [bot] suffix; the REST API below adds it.)
gh pr view <number> --repo gke-labs/kube-agents --json reviews \
  --jq '[.reviews[] | select(.author.login == "kube-agents-bot")] | last | select(.)
        | "\(.submittedAt)\n\(.body)"'

# The inline findings, with the comment ids needed to reply. --paginate matters:
# the default page holds 30 comments and a truncated list still looks complete.
# .line is null once a finding's line falls out of the diff, hence the fallback.
gh api repos/gke-labs/kube-agents/pulls/<number>/comments --paginate \
  --jq '.[] | select(.user.login == "kube-agents-bot[bot]")
        | "\(.path):\(.line // .original_line) [id \(.id)]\n\(.body)\n"'
```

### Green is settled

The bot's part of a review ends on green, and the author does not reopen it. Measured before this
rule (gke-labs/kube-agents-bot#191, 2026-10-08): the second look made a later round green once only
🟠 Medium remained, and authors typed `/review` again after 79% of those rounds; 38% of the pull
requests since 09-21 went five rounds or more and took 86% of the review spend. The bot keeps
posting every Medium as a thread and sets no round budget of its own — the stop is this rule, which
`AGENTS.md`, "Automated Review After Opening a Pull Request", states in one sentence each.

- **Green is settled.** A `success` `AI Review` entry the bot wrote for a review of this pull
  request — `No findings`, `No findings above low severity`, and `Found N issues, none holding` are
  all green — ends the bot's part. After it, no author `/review` in any form (`all`, `fresh`, or
  any argument), and no draft-to-ready or close-and-reopen to buy one (a reopen that `/retest`
  advised, to replace runs GitHub lost, is not buying one). Answer each open 🟠 Medium
  by reply; push a fix only for a defect you would have fixed unasked, and say so in the thread;
  otherwise reply with the reason or a filed follow-up. The human reviewer the green summons rules
  on the rest. Settled ends, and one further `/review` is owed, only when a human review requests
  changes, a non-author types `/review`, or the diff has grown past twice the green head's size —
  the bot's own growth cap, [back on the first review's bar](#what-the-check-means).
- **Before green, at most two re-reads of your own.** The automatic first review, then at most two
  `/review`s of your own: after a push, or `/review fresh` after an edit to the body alone, which
  is one of the two; a retry of a review that never arrived ([waiting for it](#waiting-for-it)) is
  not. At the third reviewed commit, or once both are spent, the pull request goes to a human
  whatever the colour: comment `/request-review` if no human is on it yet (**who counts**, below) —
  the command on the first line, then a line for the reviewer naming the commit that fixed any 🔴 High and saying that
  the bot re-runs on their `/review` and you will not ask for one — and stop. A requested reviewer
  is the end of self-service — reply in the threads and wait for them. The reviewer-request
  workflow posts a hand-off comment, opening `<!-- auto-request-review:handoff -->`, whenever it
  requests one, at green or at the third reviewed commit; that comment is the end of self-service
  whether or not you typed anything.
- **Decline by default on a later round.** On a round after the first, fix a 🟠 Medium only when
  its **Kind** line says `behaviour`, it is on code this pull request added, and the fix is one
  mechanical edit per site that adds no file, helper, branch, flag, dependency or regex
  alternative; a class is fixed whole or deferred whole. Otherwise reply
  `declined: <reason about this change>` or `deferred to #N`, record it in **Self-Review**, resolve
  the thread ([resolving conversations](#resolving-conversations)), and request no re-read; a round that pushed nothing —
  every finding declined, deferred or refuted — goes to the human instead: `/request-review` if
  no human is on it yet. A finding that correctly applies a rule with no exemption is still a fix
  on a first review and, when it is a 🔴 High, on any round; a High you can show wrong is a
  refutation in its thread like any other, and a High whose fix would add a mechanism is the design
  question below, not a build.
- **A review round may not add a mechanism.** A finding, whatever its severity, whose fix would add
  a module or file, an exported type, command, flag, environment variable, config key or
  dependency, a test that parses or simulates another system, or more than about forty net lines,
  or would touch a non-test, non-doc file the pull request did not touch, is a design question:
  reply in its thread that it is, defer it to a follow-up issue, and leave the decision to the
  human reviewer (`/request-review` if no human is on it yet). Do not build it on a review round.
- **The body moves with the push.** Bring **Testing**, **Live validation** and **Self-Review**
  current in the same push as the fix, before any `/review`; write a skipped live run as
  `Not live-tested: <what a run would show, why no install reaches it>`. A description ask the bot
  repeats after your reply is a dispute for the human reviewer, not another edit.
- **A merge of `main` or a rebase that changes nothing of yours earns no `/review`.** The bot
  re-reads the whole pull request at full price and samples a large diff differently each time;
  eleven of the eighteen rounds on #2360 were on merges of `main`.
- **Resolving.** Reply to a declined or deferred bot finding with the reason, and the follow-up
  issue when there is one, record it in **Self-Review**, and then resolve the thread, with a user in
  the loop or without. An open thread keeps the pull request on its author's list as well as the
  reviewer's and blocks the merge ([who owns an open pull request](#who-owns-an-open-pull-request)),
  so the summoned reviewer sees an unanswered finding as the author's outstanding work. The reply
  stays on the resolved thread. A reviewer who disagrees replies in it (one with write access may
  also unresolve it); a reply does not reopen it, so on one that asks for the fix, unresolve it, and
  it is your move again
  (**who counts**, next;
  [resolving conversations](#resolving-conversations)).
- **Who counts, and how a reply is read.** A human is _on_ a pull request when a reviewer is requested,
  or a non-robot human other than the author has filed `CHANGES_REQUESTED`, or an `APPROVED` that
  `scripts/request_reviewers.py` counts (an `OWNERS` approver's, once the approvals with the author's
  own together cover every changed file, or an `OWNERS` reviewer's on a change the author's own approval already
  covers), or a requested or `OWNERS`-listed reviewer has replied
  in one of its threads. The author's own replies, a bystander's comment, an approval from outside
  `OWNERS`, `kube-agents-bot` and the `robot_accounts` of `.github/auto_request_review.yml` never
  count. A
  human's answer to a resolved bot thread is read for its content, not for the event GitHub files: a
  reply that accepts the decline needs nothing more; a `CHANGES_REQUESTED` review, or a reply or
  comment that asks for the fix, is a disagreement and owes the fix (or the design-question reply of
  the mechanism rule): unresolve the thread if the reply left it resolved, and keep it open until
  the fix lands. A `COMMENTED` review on its own is
  a reply, not a request for the fix — GitHub files one for every thread reply. When the human on it has replied without a
  verdict, their review request is cleared: answer them and re-request the same reviewer
  (`gh pr edit <n> --add-reviewer <login>`, the hand-back under
  [who owns an open pull request](#who-owns-an-open-pull-request)), not `/request-review`, which
  draws a new one.

### Replying to a finding

A finding you disagree with gets answered in its thread, not silently dropped:

```bash
gh api repos/gke-labs/kube-agents/pulls/<number>/comments/<comment-id>/replies \
  -f body='<the reasoning>'
```

## Resolving conversations

Reply first — `AGENTS.md` says why — naming what changed and the commit that changed it, or, for a
`kube-agents-bot` finding you decline or defer, the reason and the follow-up issue, if any, which
**Self-Review** gives too. Then resolve what a commit fixed, what you showed wrong, and the bot
findings you declined or deferred; the description thread waits for the body edit described below,
or for your reply declining an ask the bot repeated. An open thread keeps the pull request on its
author's list as well as the reviewer's ([who owns an open pull request](#who-owns-an-open-pull-request)),
so a declined bot thread left open reads as the author's unfinished work to the reviewer who has to
rule on it.
A reviewer who disagrees replies in the thread; only the author or a user with write access can
unresolve it. A reply does not reopen a resolved thread, so on a reply that asks for the fix,
unresolve it (`unresolveReviewThread`, below): it owes the fix and stays open until the fix lands
([green is settled](#green-is-settled), _who counts_). Nothing mechanical holds a pull request on a
resolved declined thread: `scripts/hold_unresolved_threads.py` counts unresolved threads only, and
`AI Review` is not a required check, so the reviewer's approval is their ruling on the declines. A
disagreement with a human reviewer stays open until they are satisfied: resolving it does not end a
disagreement with a person. A pull request carrying
both `lgtm` and `approved` with a thread still open also carries the `do-not-merge` label,
applied by a workflow so that the enqueue sweep keeps it out of the merge queue until then;
resolving the last thread is what removes it ([how a change merges](#how-a-change-merges)).

```bash
# Every unresolved thread, and every resolved one whose last comment is not
# yours (a reviewer's reply does not reopen a resolved thread), with both ids you
# need: resolveReviewThread and unresolveReviewThread take the thread's node id,
# while the reply endpoint above takes the first comment's databaseId. REST
# returns only the latter, which is why this one is GraphQL.
gh api graphql -f query='
query($pr: Int!) {
  repository(owner: "gke-labs", name: "kube-agents") {
    pullRequest(number: $pr) {
      reviewThreads(first: 100) {
        nodes {
          id isResolved isOutdated viewerCanResolve viewerCanUnresolve path line
          comments(first: 20) { nodes { databaseId author { login } body } }
          last: comments(last: 1) { nodes { author { login } } }
        }
      }
    }
  }
}' -F pr=<number> --jq '.data.repository.pullRequest.reviewThreads.nodes[]
  | select((.isResolved | not) or (.last.nodes[0].author.login != "<your-login>"))
  | "\(.path):\(.line // "outdated") thread \(.id) resolved=\(.isResolved) canResolve=\(.viewerCanResolve) canUnresolve=\(.viewerCanUnresolve)
  reply to \(.comments.nodes[0].databaseId) — \(.comments.nodes[0].author.login): \(.comments.nodes[0].body | split("\n")[0])
  replies so far: \(.comments.nodes | length - 1)"'

# Per thread, once the reply is posted:
gh api graphql -f query='
mutation($thread: ID!) {
  resolveReviewThread(input: {threadId: $thread}) { thread { isResolved } }
}' -f thread='<PRRT_...>'
```

Five ways that goes wrong quietly:

- `first: 100` is a cap, not a promise. A long-lived pull request can carry more threads than that;
  page for the rest, or say you only looked at the first hundred rather than reporting the branch
  clear.
- `line` is `null` once a thread's line falls out of the diff. Outdated is not addressed — the code
  moved, which says nothing about whether the finding still holds. Read the thread.
- `viewerCanResolve` is the authoritative answer to whether your token can resolve at all; it
  differs between a maintainer and a contributor pushing from a fork. Check it before you reply,
  because a mutation that fails after the reply is posted leaves a half-answered thread that looks
  handled.
- `unresolveReviewThread`, same `threadId`, is the undo. Use it the moment the user disagrees with
  something you resolved, or a reviewer replies in a resolved thread to ask for the fix.
- No unresolved threads does not mean the bot is answered. Its finding about the pull request
  description opens one thread, whose first comment starts `<!-- kube-agents-bot:description -->`,
  and only editing the body answers it. After that, every review that still finds the body owing an
  answer — a section missing, empty, contradicted by the tree, or judged not to answer — repeats the
  finding in its summary body, under **The pull request description is still unanswered.**, and
  opens a new thread only for a section no earlier thread named. A pull request with every thread
  resolved can therefore still hold the `AI Review` check. Resolve the description thread once
  the body is edited. Editing the body starts no review, and a plain `/review` on an unchanged commit
  is a re-cut that checks only for missing and empty sections, so comment `/review fresh` — one of
  the two re-reads of your own — and read the body of a review newer than your edit, with the first
  poll command in [Waiting for it](#waiting-for-it), before reporting the pull request clear. An ask
  that newer review repeats after your reply is a dispute for the human reviewer, not another edit:
  reply `declined: <reason>`, record it in **Self-Review**, and resolve the thread like any other
  declined bot thread; a reviewer who disagrees replies, and you unresolve it
  ([green is settled](#green-is-settled), _who counts_).

## How a change merges

Nobody presses Merge. `main` merges through a GitHub merge queue, and a pull request gets there in
four steps. The one exception is a private-track security fix, which a repository admin merges from
its advisory ([`SECURITY.md`](../SECURITY.md#private-track)):

1. Prow sets the labels from the commands and reviews below. The enqueue sweep (step 2) takes a pull request that is
   not a draft and carries `lgtm` and `approved`, with `do-not-merge`, `do-not-merge/hold`,
   `do-not-merge/invalid-owners-file`, and `do-not-merge/work-in-progress` all absent. Prow's
   configuration is
   [`prow/oss/plugins.yaml`](https://github.com/GoogleCloudPlatform/oss-test-infra/blob/master/prow/oss/plugins.yaml)
   in `GoogleCloudPlatform/oss-test-infra` — another repository, which is why nothing here can be
   authoritative about it. Read it there when the answer matters, and
   [oss.gprow.dev/command-help](https://oss.gprow.dev/command-help) for the full command set.
2. The enqueue sweep, [`auto-enqueue.yml`](../.github/workflows/auto-enqueue.yml) running
   `scripts/merge_gate.py sweep`, turns auto-merge on for such a pull request, which with a queue
   means "enqueue once the required checks pass". It runs every five minutes, and at once when a
   person or Prow changes one of those labels. It turns auto-merge off and takes the pull request
   out of the queue when it loses a label or gains a hold. No author here has write access, the
   robot included, so nobody else can do this.
3. GitHub adds the pull request to the queue when every required check (listed below) is green on
   its head.
4. The queue builds its own commit on a `gh-readonly-queue/main/pr-<number>-<sha>` branch: `main`,
   the pull requests ahead of it, and this one. It runs the required checks again on that commit,
   and squash-merges the pull request when they pass.

**When the queue removes a pull request** — a failed or cancelled required check on the queue
commit (`failed_checks`), a conflict (`merge_conflict`), or a person (`manual`) — the sweep leaves it
out until its head moves. Its head checks are still green, so putting it back would put the same
failing tree in the queue again. One exception: after the first `failed_checks` removal since the
last push, the sweep puts it back once, because a flake gets the same reason as a real failure. A
second `failed_checks` removal keeps it out, and a `manual` or `merge_conflict` removal is never
retried. When the sweep leaves a pull request out, it posts one comment with the reason and what to
do. The first step is always a push: a fix, a rebase onto `main`, or an empty commit. For a failed
check, or a reason the comment does not name, a write user can re-add it with the command in the
comment if the push does not work. To keep a pull request out past its next push, add a hold
(`/hold`).

**Do not push to a pull request that is in the queue.** The queue merges the commit it built when
the pull request entered it. GitHub does not remove the pull request from the queue on a later
push, and the sweep removes it only when the push costs it a label or gains it a hold, and the
sweep runs before the merge. Otherwise the pushed commits do not reach `main`, although GitHub
shows the pushed commit as the merged head. After each merge, the `dropped-push` job in
[`merge-gate.yml`](../.github/workflows/merge-gate.yml) runs `scripts/merge_queue_dropped_push.py`,
which repeats the queue's merge with the final head. When the result differs from what merged, it
posts one comment, which names the missing commits when it can find them; open a new pull request
for them. A late push that only merges `main` into the branch loses nothing and gets no comment.
A merge the script cannot decide, such as a final head that conflicts with `main`, gets no comment
either, and the job's log says why. The script's docstring is the reference.

The two labels are the two people:

- **`lgtm` is the reviewer's.** A GitHub "Approve" review sets it, and so does `/lgtm` in a comment
  — from an account the [`OWNERS`](../OWNERS) files name under `reviewers` or `approvers` for one of
  the changed paths, and from nobody else. The configuration lists this repository under
  `owners.skip_collaborators`, so Prow ignores collaborator and organisation-member status for this
  label: the `triage` the contributor agents hold does not make Prow set it, and anyone outside those
  lists is answered with "adding LGTM is restricted to approvers and reviewers in OWNERS files",
  whether they approved, requested changes, or typed the command. The reviewer half of that walk
  falls through [`hack/OWNERS`](../hack/OWNERS), which sets `no_parent_owners` but names no
  reviewers, so a change to the two presubmit roster files alone takes its `lgtm` from anyone in the
  root lists as well as from `eval-crew`, while its `approved` stays `eval-crew`'s alone — the reason
  the root approvers are repeated under `reviewers`. The same holds for the files the other
  `eval-crew` filters fence, in [`scripts/OWNERS`](../scripts/OWNERS),
  [`charts/kube-agents/files/OWNERS`](../charts/kube-agents/files/OWNERS) and
  [`tests/OWNERS`](../tests/OWNERS). This is what the auto-requested human reviewer
  is being asked for. Prow does not take an `/lgtm` from the pull request's own author, so every
  change needs one other person from those lists however it is approved.
  `trusted_team_for_sticky_lgtm: Googlers` is configured, which means a push after the label lands
  strips it again unless the author is in that team, and the reviewer has to give it a second time.
  `store_tree_hash: true` keeps it for every author across a push that leaves the tree unchanged,
  such as the empty commit that puts a pull request back in the queue
  (GoogleCloudPlatform/oss-test-infra#2748). An `lgtm` given before that change reached Prow
  (2026-10-22 14:43Z) has no stored tree, and a push still strips it.
- **`approved` is an `OWNERS` approver's.** `/approve`, from someone in the `OWNERS` file governing
  the changed paths — [`OWNERS`](../OWNERS) at the root,
  [`k8s-api-proxy/OWNERS`](../k8s-api-proxy/OWNERS) and [`kube-proxy/OWNERS`](../kube-proxy/OWNERS),
  which add approvers for those modules, and
  [`hack/OWNERS`](../hack/OWNERS) for the presubmit eval rosters (`hack/eval/presubmit-cases.txt` and `hack/eval/blocking-roster.txt`),
  the inject lane's exclusions and safeguards under `hack/eval/`, and `hack/replay-proxy/`, with [`OWNERS_ALIASES`](../OWNERS_ALIASES) expanding `eval-crew`. The last names only
  `eval-crew` and sets `no_parent_owners`, so a root approver's `/approve` does not clear a change
  to what the presubmit runs, what blocks, or what replay serves ([`eval-gate-roster.md`](eval-gate-roster.md)).
  The call-log hook, which the replay key leaves out whatever its bytes, is fenced the same way:
  `charts/kube-agents/files/litellm_call_log_callback.py` ([its `OWNERS`](../charts/kube-agents/files/OWNERS))
  and the tests that guard it, `tests/test_litellm_call_log.py` and `tests/test_litellm_replay_key.py`
  ([`tests/OWNERS`](../tests/OWNERS)); the nightly file and the case directories under
  `bench/tasks/` fall through to the root approvers (#1546). What the fleet reconcile's requirements backfill grants every pool project
  is fenced the same way, to `eval-crew` alone with `no_parent_owners`: the requirement lists in `scripts/pool_requirements.py`
  ([`scripts/OWNERS`](../scripts/OWNERS)) and `hack/fleet_reconcile.py`, which applies them (`hack/OWNERS`;
  [`ci-pool-projects.md`](ci-pool-projects.md) section 6.2). So is what the pool install reconcile applies there (section 6.4): `scripts/pool_install_inputs.py` (`scripts/OWNERS`), `hack/pool_install_reconcile.py` (`hack/OWNERS`), and `pool-reconcile-targets.json` and `pool-reconcile-allow.json` under `terraform/examples/full-install/` ([its `OWNERS`](../terraform/examples/full-install/OWNERS)). By the same file, a change to `scripts/release/openvex_statements.json`, the source of the OpenVEX statements a release signs, needs an approver from the
  `security-approvers` alias; the rule and the alias themselves change with a root approver's approval, as the `eval-crew` ones do. The rest of `scripts/`, the pool verifier and the rest of `scripts/release/` included, falls through to the root approvers. An approver's
  "Approve" review sets both labels at once, which is why most pull requests here need exactly one
  review from one person (#1070). An approver's own pull request counts as self-approved, so a
  change from someone in `OWNERS` starts with the `approved` half already satisfied and waits only
  on the `lgtm` (#1075).

Who to ask about a particular area, as opposed to who may approve, is
[`docs/ownership.md`](ownership.md).
Whoever `.github/auto_request_review.yml` assigns can give the pull request the label it was drawn
for. Its pool for an ordinary change is the `repository-owners` group, root approvers, plus
`repository-reviewers`, people `OWNERS` lists under `reviewers` alone, and the script decides
between them by what the author's own approval already covers (#1075): an approver's own change opens with `approved` on it and needs
only `lgtm`, so the draw is the whole pool at equal weight; any other change still needs an
approver's review, so the draw is narrowed to the `OWNERS` approvers for the changed files, and
`approved` is per file, so it takes as many of them as it needs to cover every file: first one for
the file with the fewest approvers, then one more for whatever that person cannot approve, from
the default reviewers when nobody the glob matched can approve it. Both draws pass over a
reviewer who is away while someone on the roster who is here can do the same job
([who owns an open pull request](#who-owns-an-open-pull-request)). A change
to `hack/replay-proxy/` plus a doc therefore gets an `eval-crew` member, and a root approver too
unless that member is one. The
same test decides what counts as already reviewed — an approval from a `reviewers`-only account
settles a self-approved change and nothing else, and on any other change the approvals count only
once together they cover every file; an approval that covers some of them leaves the draw to the
rest. The entries for the two presubmit roster files and the inject lane's two files under `hack/eval/` send a change there to its own `eval-crew` group, so for a change confined to those files the
reviewer the workflow summons can clear both labels in one action. The bot never requests the author, so a member's own case
or roster change goes to the rest of the group, with the author's `approved` already on it. That
is a property of the lists agreeing today — the alias in `OWNERS_ALIASES`, the `reviewers` list in
`OWNERS` and the groups in the bot's config — which `scripts/test_request_reviewers.py` pins; none
of the files guarantees it.

Before any of that, a pull request from an author Prow does not already trust is labelled
`needs-ok-to-test`, and its Prow presubmits hold until a member comments `/ok-to-test`. It gates
Prow's jobs, not the GitHub Actions checks, so a pull request can look fully green and still be
waiting on it.

`/hold` parks an otherwise-mergeable pull request without withdrawing anything else: the sweep
takes it out of the queue. `/hold cancel` releases it — #1045 held that way for a smoke test. The
bare `do-not-merge` label is a different thing:
[`hold-unresolved-threads.yml`](../.github/workflows/hold-unresolved-threads.yml) puts it on any
pull request carrying `lgtm` and `approved` whose review threads are not all resolved, and takes it off at the next
five-minute sweep after the last resolution. The enqueue sweep reads it as a hold, the same as
`/hold`. `/hold cancel` does not remove this label; resolving the threads does. A person who applies
the same label by hand keeps it: the workflow removes only what it added. `/override <context>`,
which only a repository admin can use, forces a check that cannot pass on its own: Prow posts a
green status for that context on the head. `Smoke gate` reads an override of the smoke as a green,
so it holds for the head it was given until a push. The queue runs the other required checks again
on its own commit, so an override of one of those on the head does not carry into the queue. This
Prow build has no `/override-cancel` (step 0 would honour one), and no `/override-sticky`: the
[plugin help](https://oss.gprow.dev/command-help?repo=gke-labs%2Fkube-agents) lists only
`/override`.

**`main`'s required checks are in a ruleset, and it requires no review.** The `main-merge-queue`
ruleset requires these checks — on the head for a pull request to enter the queue, and on the queue
commit for it to merge: `cla/google`, `actionlint`, `build`, `prettier`, `validate`,
`Run Controller Tests`, `Run Python Unit Tests`, `Documentation Checks`,
`Validate Conventional Commit PR Title`, `Agent instructions cite assets that exist`,
`Run A2A Module Tests`, `Run k8s-api-proxy Tests`, `Security invariants`, `Smoke gate`, and
`Merge labels`. It also
requires conversation resolution, but **zero** approving reviews, because approval is the labels' business, which `Merge labels`
checks. A reader who checks the repository settings for the review requirement therefore finds
nothing and concludes wrongly. Only these checks block a merge: a red or cancelled check outside
the list does not, and `AI Review` is not in it. `Run Python Unit Tests` is a join: it also needs
`Run Bench Harness Tests`, so a red bench job holds the merge through it even though the bench
job is not in the list itself.

`Run Python Unit Tests`, `Documentation Checks`, `Validate Conventional Commit PR Title` and
`Agent instructions cite assets that exist` joined the set on 2026-09-02,
`Run A2A Module Tests` on 2026-10-13, `Run k8s-api-proxy Tests` on 2026-10-28, and
`Security invariants` on 2026-12-15; before its
date, a pull request one of them had not run on could merge without it. `Smoke gate` and `Merge labels` joined with the move to the merge queue. The ruleset holds the full set, so read it from the rules for the branch:

```bash
gh api repos/gke-labs/kube-agents/rules/branches/main \
  --jq '.[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context'
```

Every workflow behind one of those checks, bar `Smoke gate` and `Merge labels`, also runs for a
pull request whose base is a `release/` branch, and `tests/test_merge_group_triggers.py` fails if one is filtered back to `main`.
A backport pull request branches from `upstream/release/<X.Y>` and targets it; the release runbook
in `scripts/release/README.md` ("Patch releases from a release line") is what happens after it
merges. A `release/` branch requires the same contexts bar `Smoke gate`, `Merge labels` and
`Run k8s-api-proxy Tests` (no line carries it yet; see `scripts/release/README.md`), also
through a ruleset; its branch protection rule has no `required_status_checks` at all. No queue
runs on a `release/` branch and Tide no longer merges in this repository, so nothing merges a
backport yet. How one merges is still open, and `scripts/release/README.md` still describes Tide. Read a line's
contexts back with the branch substituted, URL-encoded:

```bash
gh api repos/gke-labs/kube-agents/rules/branches/release%2F0.8 \
  --jq '.[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context'
```

The runbook section above says why the two differ, which three settings carry a line's
protection, and what has to follow when `main`'s set changes.

**The smoke reaches the queue through `Smoke gate`.** `pull-kube-agents-smoke-test` is a Prow
presubmit, not a required check, and the queue does not run it on its own commit. `Smoke gate` is
green when the latest smoke status on the pull request head is green (an `/override` included), or
when there is none and the change touches only paths the smoke skips. It reads the head whatever
base the run had, so **a green smoke run stays valid when `main` moves**, and nothing re-runs it.
What this trades away: the head is not smoke-tested together with the `main` it lands on, or with
the pull requests ahead of it in the queue. The nightly eval on `main` is what finds a bad
combination, as is the next smoke run that starts after it.
[`merge-gate.yml`](../.github/workflows/merge-gate.yml) posts `Smoke gate` and `Merge labels` as
statuses on the head when an input changes — a push, a label, a new smoke status — and only when
green, so a gate missing from the head has not passed yet. Its `merge_group` jobs decide the same
two again on the queue commit, and the enqueue sweep re-posts the head statuses of approved pull
requests on its schedule. `scripts/merge_gate.py` is the reference for what each one reads.

A push starts a fresh smoke run.
[`hack/ci-revalidate.sh`](../hack/ci-revalidate.sh), the job's step 0, makes some runs cheap: before
the job leases an evaluation project it looks for a green build of this job — at the pull request's
head, at an earlier head with the same tree, or at an earlier head from which every change since is
inert — attested by the Prow-posted success status, or failing all three an admin `/override` of
this job at the pull request's current head, and reuses that verdict whatever `main` has done since.
Such a run costs the minutes of a pod start and a clone rather than the 1.5 to 3.5 hours of the
matrix. So after a push, step 0 reuses an earlier head's green only when that head has the same tree
(an empty commit, or a message-only rewrite), or when everything since, on the pull request's side
and on `main`'s, is inert. `EVAL_SKIP_REVALIDATION=1` in the job's env in `oss-test-infra` is the
operator's lever: while it is set, step 0 is skipped and every run, an empty commit's included, runs
the matrix. `/test pull-kube-agents-smoke-test` on the same head posts `pending`, which wins until
that run reports (`/retest` does not, because it reruns only failed contexts), and that run too
reuses the head's green: a genuine re-run of the matrix at an unchanged head is not something a pull
request can ask for — a non-inert push is. Step 0 prefers the newest green at the head, so a newer
red at the same head is overridden on the next trigger, and the script's header says why to read
such a red as flake or as a real break, not as noise. The success status the Prow bot posts at the
head for an admin's `/override`, pointing at that comment on this pull request, counts as the third
kind of verdict, so a run after an override reuses it in seconds. The reused run reports as an
ordinary `Job succeeded.`; the `/override` comment, the build log's `REVALIDATED` line and a key the
run leaves in its `finished.json` metadata are the record that it was one, and step 0 reads the key
so that such a run is never itself taken for a green.

The smoke grades a pull request with `main`'s grader: `bench/` at the commit the change was merged
onto, with the change's own `bench/tasks/`, and the verdict's `Graded by` line names that commit
([`testing-strategy.md`](designs/testing-strategy.md#pinning-and-baselines) has the rule for a
case that needs a grader change).

Do not post `/test pull-kube-agents-smoke-test` on an approved pull request whose `Smoke gate` is
green, above all one in the merge queue. The run posts a pending smoke status, and if the queue's
`Smoke gate` reads it before the run reports, the queue fails the group and removes the pull
request. The sweep puts it back once after the first such removal since the last push, but a second
one keeps it out until a push. If `Smoke gate` is pending, a `/test` or a push is how you get a
fresh green. `/retest` is fine: it reruns only failed contexts.

No verdict carries across a change to what the job grades. When a change to the stack the blocking job
grades lands in `oss-test-infra`, set the repository variable `SMOKE_PIN_NOT_BEFORE` right after it merges, to that merge time plus the job's 360-minute
timeout (a run in flight at the change reports afterwards). `Smoke gate` then stays pending on a
green whose build first reported before that time, until a run from after it replaces it, and its
pending text asks for a push. Check the value before you set it: an unparsable one exits
`merge_gate.py` before it decides anything, so it fails `Smoke gate` on every queue commit and
stops the enqueue sweep, which then turns auto-merge on or off for nobody until the value is
fixed. A head `Smoke gate` already posted green stays green, so such a
pull request enters the queue, fails its group, and stays out after its one retry until a push.
Ship the change with `EVAL_SKIP_REVALIDATION=1` on the job, so its runs do not reuse the old green.
The follow-up that drops that lever sets `EVAL_REVALIDATION_NOT_BEFORE` on the job to the same time
as the variable, so step 0 never reuses a green first reported before it, however long its pull
request sat.

On-demand smoke triggering in [`auto-enqueue.yml`](../.github/workflows/auto-enqueue.yml) is wired
through [`scripts/smoke_trigger.py`](../scripts/smoke_trigger.py) and defaults to
`SMOKE_TRIGGER_MODE=off` (inert for minting and posting; runs on `main` only and never on
`merge-queue-dry-run`). It shares `auto-enqueue.yml`'s `vars.MERGE_QUEUE == 'on'` gate and its
`lgtm`/`approved`/`do-not-merge*` label fast path, so `push` mode, `ok-to-test`, eager/sample runs,
and `hold-unresolved-threads.yml` unholds wait up to five minutes for the scheduled sweep. When
switched on (`approval` or `push`), the sweep posts a deduplicated
`/test pull-kube-agents-smoke-test` comment using a separate `permission-pull-requests: write`-only
token minted from the merge-queue App (`SMOKE_TRIGGER_TOKEN`), skipping pull requests already in the
merge queue or already carrying a smoke status (re-checked via REST right before posting). Optional
repository variables `SMOKE_EAGER_RE` (regex matching high-signal paths) and `SMOKE_SAMPLE_PCT`
(`0`–`100` deterministic bucket) trigger earlier on unheld trusted pull requests in `approval` mode.
Before enabling on-demand mode, verify two runtime assumptions against the live repository: (a) that
`GITHUB_TOKEN` sees `OWNER`/`MEMBER` in GraphQL `authorAssociation` for private org members (see
[`pr-comment-conversation.md`](designs/pr-comment-conversation.md) — installation tokens without org
`members: read` can return `CONTRIBUTOR`), and (b) that one real comment post succeeds under the
`permission-pull-requests: write`-only App token. For (b), run `auto-enqueue.yml` by hand with
`smoke_trigger_test_pr` set to your own open pull request and `dry_run` off: the run mints that
token, posts one test comment that is not a command, and skips the sweep.
To switch the blocking job to on-demand: (1) list
the posting App under `trusted_apps` in `GoogleCloudPlatform/oss-test-infra`'s
`prow/oss/plugins.yaml`, (2) set `SMOKE_TRIGGER_MODE=approval` (and
`SMOKE_TRIGGER_ALLOW_EXTERNAL=true` only after `trusted_apps` is live, otherwise approved external
pull requests without `ok-to-test` wait), and (3) remove `skip_if_only_changed` (leaving explicit
`always_run: false` with no path trigger or YAML merge) from `pull-kube-agents-smoke-test` in
`oss-test-infra` alongside flipping `PROW_JOB_EXPECTED_MODE` to `PROW_MODE_ON_DEMAND` in
[`scripts/test_smoke_skip_paths.py`](../scripts/test_smoke_skip_paths.py). To revert immediately
without waiting on `oss-test-infra`, set `SMOKE_TRIGGER_MODE=push`; once `skip_if_only_changed` is
restored in `oss-test-infra` (and `PROW_JOB_EXPECTED_MODE` is back to `PROW_MODE_SKIP_LIST`), set
`SMOKE_TRIGGER_MODE=off`. Invalid trigger variable values (even while `SMOKE_TRIGGER_MODE=off`), a
token-mint failure, or a missing `SMOKE_TRIGGER_TOKEN` skip only the trigger so auto-merge and
dequeue keep running; scheduled and manually dispatched runs exit non-zero (red), while
`pull_request_target` runs log the error and continue.

**To see what a pull request is waiting for,** read the two gates and the smoke on its head, then
its labels and whether auto-merge is on. The gates are posted only when green; the log of a
`Merge Gate` run names the reason for one that is not (a run that a smoke status started is listed
under `main` in the Actions tab, not on the pull request). Once the labels pass, the sweep turns
auto-merge on, at once on a label event or within five minutes. Once every required check is also
green on the head, GitHub adds the pull request to the queue, and
[the queue page](https://github.com/gke-labs/kube-agents/queue/main) lists it. A pull
request the queue removed carries the sweep's comment with the reason.

```bash
# The gates and the smoke on the head (a gate shows only when green), then labels and auto-merge.
gh api repos/gke-labs/kube-agents/commits/<head-sha>/status \
  --jq '.statuses[] | select(.context == "Smoke gate" or .context == "Merge labels" or .context == "pull-kube-agents-smoke-test") | "\(.context): \(.state): \(.description)"'
gh pr view <number> --repo gke-labs/kube-agents --json labels,autoMergeRequest \
  --jq '{labels: [.labels[].name], auto_merge: (.autoMergeRequest != null)}'
```

## Re-running a check that failed

A GitHub Actions check that fails on a pull request whose diff cannot have caused it is worth one
re-run. Comment `/retest` on the pull request, as the first thing in the comment: Prow re-runs its
failed jobs, and [`retest-actions.yml`](../.github/workflows/retest-actions.yml) re-runs the GitHub
Actions runs behind the red checks at the head commit (a cancelled or timed-out run whole, since
a required check blocks on it the same way) for any owner, member or collaborator. Prow also reads the command
at the start of a later line; the Actions re-run, like `/request-review`, reads the start of the
comment only, so a `/retest` under a line of explanation re-runs the Prow jobs alone. It re-runs
only the pull request's own runs: a head commit that is also a commit on `main` or a release line
carries that line's push runs too, and a red one of those is named and left alone. It reads the best state per check name, so a run a newer success superseded is not re-run, except
under a check name the base branch requires: GitHub still counts that red run and keeps the pull request out
of the queue, so it is re-run once no run of its workflow on the pull request is still going, one run per workflow per `/retest`. A run cancelled while still queued made no check run and is never
re-run. A run still `queued` an hour after it started, which is what a run GitHub lost during an
Actions incident looks like, is cancelled (force-cancelled if a cancel does not take) and re-run
whole; when a newer run of its workflow on the pull request carries its checks, it is cancelled
and not re-run. That clears the checks without the push that would restart the smoke test. A run
GitHub lost before queueing it refuses every cancel ("has not been queued yet"), so it can be
neither cancelled nor re-run: the command stops on that answer, and when the run is still the
newest of its workflow it comments on the pull request that closing and reopening it starts fresh
runs, and the `Retest Actions Checks` run goes red unless something else was re-run. A reopen keeps
the approvals and needs no push, but it re-runs every check that runs on a reopen, the smoke test
included (on a head it has already passed, it has reported green again within a minute), and starts
a fresh automated review. A workflow that runs only on a label event gets no new run from a
reopen; removing and re-adding its label starts one. GitHub's own re-run button needs Write access, which most
collaborators here do not hold. The comment gets 👀 when something was re-run and 😕 when nothing
was, with the reason on the workflow run (a `Retest Actions Checks` run in the Actions tab; it is
red, carrying GitHub's message, when GitHub refused every re-run, which is what a token that cannot
re-run looks like). A green run whose comment got no reaction at all means GitHub refused the
reaction; the run's warning and summary say so, and the re-run or the decline reason is still there. A run already on its third attempt is left alone (the
second attempt is for a run that a lost runner or a superseding event cancelled on the way to the
one re-run the flake is worth); someone with Write access reads its log and decides, re-running from
the run's page or with `gh run rerun <run-id> --failed`. Either re-run is also a report.
[`flaky-check-notify.yml`](../.github/workflows/flaky-check-notify.yml) sweeps the recent runs
of the checks it watches every fifteen minutes, and when a run's latest attempt passed on the same
commit an earlier attempt failed on, it opens a `ci:flaky` issue per failing test class
(or Go test, or pytest file) the failed attempts' logs name, falling back to one per failing job and
step when they name none or name more than a handful (a join job beside its failed shards or upstream jobs gets none), or adds a row to the issue that class already
has. The tree did not change
between the attempts, so the code was not the cause; the issue is where the occurrences accumulate
until someone
reads them together. It never closes an issue, because every green run of a flaky check looks like a
fix from the outside; close it when the cause is fixed, and a recurrence opens a new one that links
back. The issue list can trail a write by more than an hour, so the tracker does not find its
issues through the list alone: it keeps their numbers in an index file that the workflow carries
between runs in the Actions cache, and reads each indexed issue by number, which is current. Two
issues for one class can still happen while the list trails, for example when a `run_id` dispatch
runs beside a sweep; the script and the workflow comments list the other cases. Close the later
issue as a duplicate. `scripts/notify_flaky_check.py` holds the reasoning and the watched list, and says why
`Validate PR Title` and `Security Scanning` are left off. The sweep reads runs created in the last
few days (`SWEEP_WINDOW_DAYS` in the script); a re-run later than that is recorded by dispatching
the workflow with the run's id and `dry_run` off.

A re-run that fails again records nothing, and neither does a push that happens to go green: only a
same-commit pass after a failure is evidence the code was innocent. Prow's `/retest` on the smoke
test is a different system and is not watched; the `presubmit-gate` label is that job's channel, and
a smoke green after a red at the same head may be step 0 reusing the older green rather than a pass
(see "A green smoke run stays valid when `main` moves" above).

## Quarantining a flaky test

A Go or Python test that flakes on pull requests or `main` is skipped in its own source the first
time, so pull requests stop paying for it with re-runs and merge-queue drops, and an issue tracks
the real fix. Quarantine is not triage: a flake can be a product race, and skipping the test hides
the bug. Quarantine a test only when all of these hold:

- No fix is already in review or in the merge queue. If one is, wait for it.
- The tracking issue says, each at the start of its own line,
  `Suspected cause: <one line>` and `Product race ruled out: yes, <why>`. Put them in a comment: the
  bot rebuilds a `ci:flaky` issue's body on every occurrence. Until a product race is ruled out, the
  test stays live and the issue gets an owner instead.
- The issue carries the `ci:quarantined` label and is assigned to the person who owns the fix: the
  area's primary owner in [`ownership.md`](ownership.md) when one is known. Reuse the `ci:flaky`
  issue when one exists.
- The test is not a conformance test, an auth-callout account-boundary or grant test, or any other
  security or isolation test. Those are fixed, not skipped, unless a security approver agrees: a
  skip under `PROTECTED_PREFIXES` needs its `<path> <issue>` line in
  [`hack/quarantine-approved.txt`](../hack/quarantine-approved.txt), which only the
  `security-approvers` alias can approve ([`hack/OWNERS`](../hack/OWNERS)).

The skip names the issue in a fixed form and checks `KA_RUN_QUARANTINED`, so whoever fixes it can
run the test without editing it:

```go
if os.Getenv("KA_RUN_QUARANTINED") == "" {
	t.Skip("quarantined: gke-labs/kube-agents#1234")
}
```

```python
@unittest.skipUnless(os.environ.get("KA_RUN_QUARANTINED"), "quarantined: gke-labs/kube-agents#1234")
```

Under pytest (`bench/tests/`) the same pair goes through
`pytest.mark.skipif(not os.environ.get("KA_RUN_QUARANTINED"), reason="quarantined: ...")`. The fix
pull request removes the skip and closes the issue.

[`scripts/check_quarantine.py`](../scripts/check_quarantine.py) checks both halves. Its offline
check runs with the Python unit tests and fails a quarantine string that is malformed, does not
read `KA_RUN_QUARANTINED`, or skips a protected test the approvals file does not list. [`quarantine-check.yml`](../.github/workflows/quarantine-check.yml) runs
it daily with `--github --notify`. That run fails when a cited issue is closed, unlabelled,
unassigned, or missing either line above, and comments once on that
issue naming its assignees. Its summary lists every quarantine with its age. A quarantine older
than `STALE_DAYS` (14) gets one comment too. The summary also flags an open `ci:quarantined` issue
that no test cites any more.

## Who owns an open pull request

Every open pull request has at least one party whose move it is, and the commonest way one sits
for a fortnight is that each side believes it is the other's. The rule:

**The author owns it while it is blocked on them** — a draft, a failing or cancelled required check,
a pull request the sweep left out of the merge queue, merge conflicts, unresolved review threads,
changes requested, or no human reviewer requested yet. An open thread is always the author's move,
the reviewers' dashboard counts it against the author (and the reviewers too, below), and a declined
or deferred `kube-agents-bot` finding is
resolved with its reply rather than left open for the reviewer
([resolving conversations](#resolving-conversations)).
**The requested reviewers own it** when one of them still owes a review — alone when nothing blocks
the author, and together with the author when the blocker is a failing check, a merge conflict, open
threads or a changes-requested verdict. None of those stops a review: the diff is readable as it
stands, so the pull request is on the author for the fix and on the reviewers for the review at the
same time, and the triage sweep counts it against both. Only a draft keeps a blocked pull request
off the reviewers' lists. A reviewer who finds the blocker matters says so in a changes-requested
review; submitting a review takes them off the requested list until review is requested of them
again. A past reviewer does not own it: an approval already given is not an outstanding obligation.
`kube-agents-bot` and other bot reviewers never count either way.

A draft is owned by its author and waited on by nobody, so it is not a backlog item — it is work in
progress, and chasing it is noise.

Four states that look like somebody else's problem and are not:

- **`CHANGES_REQUESTED` does not clear itself.** It stays set until a reviewer submits a _new_
  review. Pushing the fix does not clear it, resolving every thread does not clear it, and GitHub
  will report `CHANGES_REQUESTED` and "review requested from X" in the same breath. Re-requesting
  review is the explicit hand-back — do that rather than assuming the push spoke for itself. Until
  review is re-requested, the reviewer who gave the verdict is off the requested list, so if a
  second reviewer was requested the pull request is on that reviewer as well as on the author.
- **Nobody is requested at all.** A human is assigned once the `AI Review` check goes green, or
  once the bot has reviewed three commits whatever the colour (`AGENTS.md`, "Automated Review After
  Opening a Pull Request"); before either, an author with outstanding bot findings has no reviewer
  and no notification saying so. A green pass after `/review` summons one — clean on a first review,
  or nothing above Medium on a later one — and so does the third round; `/request-review` is the
  override. Answering every bot thread does not summon one by itself. The hand-off comment the
  workflow posts on its first request is the sign one has been asked: after it, reply in the
  threads (with the fixing commit for any 🔴 High) and wait rather than typing `/review` again.
- **A pull request the sweep left out of the merge queue.** It still carries `lgtm` and `approved`
  and its head checks are green, so it looks ready, but the sweep keeps it out until its head moves
  ([how a change merges](#how-a-change-merges)). The sweep's comment names the reason, and the next
  step is a push from the author.
- **`mergeable: UNKNOWN`.** GitHub computes mergeability lazily and the first query only triggers
  the job, so a conflict reads as conflict-free until you ask twice.

`skip_reason()` and `already_reviewed_reason()` in
[`scripts/request_reviewers.py`](../scripts/request_reviewers.py) are the same rule in code for the
one decision this repository automates — it declines to request a reviewer for a draft, for a title
carrying an ignored keyword, when someone is already requested, when no `OWNERS` approver covers
the change and the author's own approval does not either (a pull request with no changed files),
when `OWNERS` approvers, the author's implicit approval among them, have approved every changed
file between them (an approval
that covers only some leaves a draw for the rest; on a pull request the author's own approval
already covers, one from anyone `OWNERS` lists under `reviewers` for them is enough), and when a human other than the author has submitted `CHANGES_REQUESTED` — each person's
latest verdict, as GitHub counts them. An account
`.github/auto_request_review.yml` lists under `options.robot_accounts` is no person to either rule: a
robot that reviews under a user account re-reviews every push and files its follow-ups as
`COMMENTED`, so a `CHANGES_REQUESTED` it once filed would otherwise stand for the life of the pull
request and the check-run path would never request a human, and a review request outstanding to it
is answered by the robot and cleared, so it counts as nobody asked. An approval from an account in
neither `OWNERS` list never counts as already reviewed, and one from `reviewers` alone counts only
when the author's own approval already covers the change: on any other pull request it cannot produce
the `approved` label, so the auto-request counts it no more than a comment and still asks someone
who can `/approve`. Of these reasons, `/request-review`
skips the verdict check alone (it also bypasses the
`AI Review` gate, per `AGENTS.md`) — a person has already read the pull request and asked — and when
one of the other reasons still declines it, the comment gets 😕 and the run a warning annotation
naming the reason. A periodic
triage sweep applies the wider rule and messages whoever owns each pull request, both parties on
one they share; it runs outside this repository (`triage/` in the internal `gke-labs/kube-agents-bot`,
with the reasoning in its `docs/designs/2026-11-17-triage-shared-ownership.md`), so the rule above
is all this page can state about it.

The script passes over a reviewer who is away, on the check-run path and on `/request-review`. The
`REVIEWERS_AWAY` repository secret holds a JSON list of who is away and until when, and those people
leave the draw. A change that needs only `lgtm`, with everyone it routes to away, draws from the
default reviewers who are here. Where nobody here on the roster can approve a file, or nobody on it
is here at all, the script asks the person back soonest, at random among those back the same day,
in place of nobody; a file someone here can approve still gets that person. A request already
made stays with its reviewer. Time away starts at 17:00 Toronto time on the last weekday before
`from`: someone out on a Monday is not asked on the Friday evening or over the weekend. The script
knows no public holidays. When the weekday before the first day away is a holiday, give that
holiday as `from`. A maintainer sets the list, and each set replaces all of it. Keep the value on
one line: GitHub masks a secret in the log one line at a time.

```bash
# `back` is the first day the person reviews again; `from` is optional. Dates are Toronto time.
gh secret set REVIEWERS_AWAY --repo gke-labs/kube-agents \
  --body '[{"login":"<login>","from":"2026-12-21","back":"2027-01-05"}]'
# Nobody away: delete it. A list that is empty or does not parse also reads as nobody away.
gh secret delete REVIEWERS_AWAY --repo gke-labs/kube-agents
```

GitHub does not show a secret back, so keep the list you set. The run log names logins
and never a date. The hand-off comment says so when the reviewer it names was asked while away, also
with no date.

```bash
# Whose move is it: draft, conflicts, verdict, and who is on the hook now.
gh pr view <number> --repo gke-labs/kube-agents \
  --json isDraft,mergeable,reviewDecision,reviewRequests \
  --jq '{draft: .isDraft, mergeable, decision: .reviewDecision,
         requested: [.reviewRequests[].login]}'
```
