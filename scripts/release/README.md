# Release Automation Scripts

This directory contains executable scripts supporting the environment pipelines: the
release-candidate (RC) pipeline, the staging promotion pipeline that promotes a validated candidate to
staging, and the GA release. The provisioning, teardown and E2E scripts are shared between the
first two — which environment they act on comes from the calling workflow's GitHub environment,
not from anything here.

## Release note: `PLATFORM_AGENT_PERMISSION_SET=gke-admin` now fails the deploy

**Action required before the next RC deploy** for any GitHub environment whose
`PLATFORM_AGENT_PERMISSION_SET` variable is set to `gke-admin`. That value has been removed and
`install.sh` now exits non-zero on it, so the deploy hard-fails rather than falling back to a
default.

**It does not fail before doing damage.** `provision_environment.sh` is `uninstall.sh` followed
by `install.sh`, and the refusal fires while `install.sh` is collecting configuration — before
`terraform apply`, but after the teardown has already run. Expect a torn-down environment that
was not rebuilt, not a run that refused to start.

`deploy-environment.yml` forwards `vars.PLATFORM_AGENT_PERMISSION_SET` verbatim to both
`validate_and_log_deploy_summary.sh` and `provision_environment.sh`, so the summary step logs the
doomed value and proceeds. The refusal itself is fail-closed by design — `roles/container.admin`
authorizes the agent through IAM regardless of its Kubernetes RBAC, and its
`container.clusters.impersonate` permission cannot be scoped by IAM — but nothing warns you ahead of
the run.

Fix it by editing the environment variable to `read-only`, or to `custom` with
`PLATFORM_AGENT_CUSTOM_ROLES` naming every role, if you accept that risk explicitly. The reasoning
is on the site's [Security & IAM](../../docs/site/src/content/docs/reference/security-and-iam.md)
page under "Why there is no `gke-admin` set".

## Overview of Scripts

- `common.sh`: Centralized registry/repository helpers (`DEFAULT_REGISTRY_PREFIX`, `DEFAULT_RELEASE_REPO`, `REQUIRED_RELEASE_IMAGES`, and `required_release_images_at`, which reads that array from `scripts/release/common.sh` at a candidate commit — the list the candidate's own publish run built from, so a candidate or a release line from before the list grew is not refused for a name it never built, and a line that grew its list by backport is held to every name it has — and falls back to this checkout's array, saying so on stderr, when the commit, the file or a readable array is not there, or `git show` cannot read the file; every rung that iterates the list reads it this way, for its own candidate), commit discovery (`find_latest_built_commit`), validation check (`is_rc_candidate_commit_already_validated`, anchored to the `rc_*_validated` family so no other tag family can answer for it), the release commit-range read and the Conventional Commits breaking-change test (`release_read_commit_range`, `commit_messages_have_breaking_change` — both shared by the version calculator and the scheduled-release gate, so a bump and a halt cannot end up scoped to different commits or disagreeing about what "breaking" means; the range read also keeps git's stderr out of the captured subjects, since an ambiguous-refname warning on a successful, empty range would otherwise read as "there are commits to ship"), the staging promotion tag transform and the shape-anchored lookups the GA gate reads (`staging_tag_for_rc`, `get_existing_staging_tag`, `STAGING_TAG_SHAPE_REGEX`, `get_latest_staging_tag`, `staging_promotion_tags_at_commit` — the last three match `staging_<ts>_<sha>` rather than the `staging_` prefix `staging-deploy.yml` triggers on, so a hand-pushed trigger tag cannot read back to the release path as evidence the nightly matrix passed), the eval-candidate tag family that sits one step ahead of it (`evalcand_tag_for_rc`, `get_existing_evalcand_tag`, `EVALCAND_TAG_SHAPE_REGEX`, `evalcand_tags_at_commit` — the tag whose push fires the release-candidate eval, shape-anchored for the same reason and mirrored by the `branches` regex on `post-kube-agents-eval-rc` in `GoogleCloudPlatform/oss-test-infra`), the shared `rc_tag_core` both families compose through, so an `evalcand_` tag always reads back to the `staging_` tag it becomes without a lookup, the GA tag family and its lookups (`GA_TAG_SHAPE_REGEX`, `get_latest_ga_tag` — the numerically highest, which the rollback runbook and the `latest` mark on a GitHub Release read — and `get_base_ga_tag_for_commit` — the GA tag a candidate's history descends from, qualified against main's head for a main candidate: the base the version bump, the scheduled-release range and the release notes all start from, by ancestry, so a patch cut on a line never becomes main's base and a release cut by hand from a later main commit still does; its ceiling argument is how the publish step finds where the notes start once the release's own tag is in its history), container image promotion (`promote_release_images`), automated bot tagging (`ensure_git_tag`), the release-line helpers (`release_line_for_version`, `release_branch_for_line`, `release_line_head`, `release_line_candidate`, `release_line_resolve_candidate`, `validated_rc_tags_at_commit`, `release_branch_placement`, `set_release_branch_locally`, and `ensure_ga_release_refs`, which `tag_ga_release.sh` runs: it creates `release/<X.Y>` at the line's first release and fast-forwards it at a patch, and pushes the tag and the line in one atomic push through `release_push_refs`, of which `release_push_ref` is the one-ref form the candidate rungs use), `list_tags_on_main` (the newest-first tag listing behind `get_latest_validated_rc_tag`, `get_latest_staging_tag` and the eval's candidate resolver, restricted to commits on `main` so a tag cut on a release line never reads as main's candidate; in CI it reads the release repository's `main` through `release_main_ref`, fetched then and there, and fails when that fetch fails or a shallow checkout cannot be deepened, rather than fall back to a tracking ref that may be stale; off CI it uses the tracking or local `main` and says so, and in a shallow checkout returns the list unfiltered with a warning), and `release_fetch_tags` — the CI-only tag sync the resolvers (`resolve_rc_tag.sh`, `resolve_deploy.sh`, `resolve_promotion_candidate.sh`, `resolve_scheduled_release.sh`) run first, since a shallow or tagless checkout otherwise resolves "no such tag" rather than failing; the publish step relies on its job's full checkout instead. It also holds `release_resolve_target`, which resolves the cluster the kubectl-facing scripts act on. **In CI that resolution has no defaults**: `GKE_CLUSTER_NAME`, `GCP_REGION`, `GCP_PROJECT_ID` and `AGENT_NAMESPACE` must all be set — they come from the job's `env:` block, which reads them from the workflow's GitHub environment — and the script exits non-zero naming whichever is missing. A release script guessing which project it targets is the failure this prevents, since the old default pointed a teardown-and-reinstall at `kube-agents-rc` whatever the caller meant. Outside CI (`CI` unset or falsy) the developer defaults still apply, so running these by hand after `install.sh` needs no extra exports.
- `resolve_rc_tag.sh`: Validates candidate commit SHAs, resolves input tags/commit inputs, discovers the latest built commit on `main` during scheduled runs, checks for an existing `rc_*_validated` tag to skip redundant runs, and sets workflow step outputs. With no `rc_tag` input it reuses the pipeline's own tag for the commit, `rc_<ts>_<its short sha>`, if one exists and mints one otherwise; a hand-named `rc_*` tag is never reused, the pipeline's shape with another commit's sha included, and a hand-named input draws a warning, because the marker it earns (`<name>_validated`) is one a release line's gate does not read.
- `verify_candidate_images.sh`: Verifies that the prebuilt container images (`REQUIRED_RELEASE_IMAGES` as `common.sh` lists it at the candidate) exist in the environment's registry for the target candidate SHA.
- `tag_commit.sh`: The one place a candidate-rung Git tag is created and pushed; the GA tag goes with its release line, atomically, through `ensure_ga_release_refs`, so `tag_ga_release.sh` prints the same banner but is not a wrapper over this. Prints a banner naming what is being tagged, then calls `ensure_git_tag`, which no-ops when the tag already points at the same commit and fails when it points at a different one. Every candidate-rung tagger below is a wrapper over it, keeping only what is genuinely its own; a second copy of this body is how the rungs of the release ladder drift apart.
- `create_release_tag.sh`: Creates and pushes candidate release tags (`rc_YYMMDDHHMM_<short_sha>`, derived from commit timestamp) safely and idempotently. When executed locally outside CI, runs in dry-run mode (creates tag locally and skips remote push).
- `resolve_promotion_candidate.sh`: Picks the candidate the staging promotion pipeline tests and decides whether passing it promotes anything. Emits `commit_sha`, `rc_tag`, `evalcand_tag`, `staging_tag`, `skip_reason`, `skip_pipeline` (the run does nothing at all — either no validated candidate exists, or the newest one is refused because its tree predates the shared-pipeline restructure; see "Workflow Mapping" below) and `skip_promotion` (the candidate already carries an `evalcand_*` or `staging_*` tag, so the matrix still runs, no eval is started and nothing is pushed — both families are checked because a candidate promoted before the eval gate landed carries the second and not the first). Selection and the validated check come from `common.sh`, so the promotion gate and the RC gate answer the same question. Every skip is exit 0; the exits that are not are a tag that does not resolve, and a hand-passed tag the RC pipeline never validated or whose tree predates the shared-pipeline restructure.
- `record_promotion_candidate_summary.sh`: Renders step 1 of the staging promotion pipeline into the job summary — which candidate the run picked, and whether a green matrix and a green eval will move staging. Keeps the two skips distinct: `SKIP_PIPELINE` means no run at all and carries `SKIP_REASON` to say which of its two causes applied, `SKIP_PROMOTION` means the matrix runs against a commit already nominated or promoted and a pass pushes nothing.
- `dispatch_rc_pipeline.sh`: Starts `rc-release-pipeline.yml` for a candidate `rc-scheduler.yml` resolved. Since the scheduler is the only thing that starts the pipeline, a failure here means no candidate is being tested at all, so it raises an `::error` annotation saying so before exiting non-zero, rather than leaving a bare exit code for the reader to interpret. The default `GITHUB_TOKEN` is enough: GitHub's recursion suppression exempts `workflow_dispatch`, which is why the staging tag push needs a PAT and this does not.
- `rollback_environment.sh`: Runs the rollback runbook against an installed environment from a clean checkout of the newest GA tag (`upgrade.sh --upgrade-mode=operator` then `--upgrade-mode=harness`, `--image-tag` that GA), checks that every first-party image in the gateway and operator Deployments carries the tag, that the `PlatformAgent` reports `Ready` and that the gateway rollout is complete, then rolls forward with the same pair from the candidate checkout. The rollback passes `--drop-undeclared-values` when the GA's `upgrade.sh` takes it, so a value the candidate's install recorded and the GA's chart does not declare is dropped, and the roll-forward renders it from the candidate chart's default rather than restoring it. It also passes `--allow-breaking-downgrade` when the GA's `upgrade.sh` takes it, because most GA pairs carry a commit marked as a breaking change and the leg exists to prove the move back works. Before either move it checks that the target tag exists in the registry each of the install's images is pulled from, so a missing tag is a refusal rather than an `ImagePullBackOff` after the CRDs have moved. When the live `litellm-policy` is the operator's and the GA is `0.5.0` or earlier (the last chart that renders it), it performs the chart README's handoff first, with the operator scaled to zero for the operator step and back up after it, because Helm refuses to adopt an object carrying another manager's ownership labels; before the roll-forward it then annotates the object `helm.sh/resource-policy: keep`, so the candidate's `helm upgrade` leaves it for the operator to adopt instead of pruning it. Inputs: `CANDIDATE_SHA` (required), `ROLLBACK_TAG`, `ROLL_FORWARD`, `KUBE_AGENTS_INSTALL_ENV` (rendered from the environment when unset, not strictly, because the re-tag applies nothing from it), `ROLLBACK_MODE=resolve` to print the tag and stop. Writes `diagnostics_dir` to `GITHUB_OUTPUT`. Called by `staging-promotion-pipeline.yml` step 3b.
- `record_rc_scheduler_skip.sh`: Records a quiet three-hourly tick. Because such a tick deliberately leaves no pipeline run behind, this summary is its only trace, and it says outright that a green scheduler reports nothing about the last pipeline run's result.
- `dispatch_promotion_pipeline.sh`: Starts `staging-promotion-pipeline.yml` for a candidate `staging-promotion-scheduler.yml` resolved. Since the scheduler is the only scheduled mechanism that starts the pipeline, a failure here raises an `::error` annotation saying so before exiting non-zero, rather than leaving a bare exit code for the reader to interpret.
- `record_promotion_scheduler_skip.sh`: Records a quiet daily tick in the scheduler's job summary when no candidate requires staging promotion, leaving no pipeline run behind.
- `run_optional_e2e_suites.sh`: Runs `e2e-run.yml`'s `optional_suites` list one suite at a time. Every suite runs regardless of what the ones before it did — a failure that short-circuited the loop would silently drop the coverage behind it — and the script exits non-zero if any failed, which the `continue-on-error` step turns into a red-but-tolerated result with the failing suites named in the job summary. A suite that exits 0 having skipped everything (pytest's summary says `skipped` and never `passed`, as when its credentials are unset) is reported as skipped, not passed. The list is comma-separated because `workflow_call` has no list input type.
- `tag_eval_candidate.sh`: Pushes the `evalcand_<ts>_<sha>` tag that nominates a validated candidate for the release-candidate eval. What the push has to reach is the `branches` regex on `post-kube-agents-eval-rc` in `GoogleCloudPlatform/oss-test-infra`, which is why the script checks the tag's whole shape rather than just its prefix — a tag that clears the prefix guard but not the shape fires nothing, and the pipeline then waits out its entire poll deadline on a job that was never going to start. Inside this repository the tag has one reader, `resolve_promotion_candidate.sh`, which treats a commit carrying one as already answered about and skips it — so the tag is also what keeps a rejected candidate rejected, and what `drop_eval_candidate.sh` deletes when no verdict arrived. It applies the same guards as `tag_staging_promotion.sh`, including the staging-trigger check, deliberately early: a candidate that would be refused at promotion is a candidate whose eval is hours of a leased project spent on a verdict nobody can act on. Same GitHub App token, for the tag-protection rulesets rather than for the workflow trigger.
- `tag_staging_promotion.sh`: Pushes the `staging_<ts>_<sha>` tag that `staging-deploy.yml` deploys on. It derives the tag from the candidate rather than trusting one passed in, and refuses anything outside the `staging_` namespace — the tag is a live deploy trigger. It must be pushed with the dedicated GitHub App token (`kube-agents-release-bot`, configured via `RELEASE_BOT_APP_ID` and `RELEASE_BOT_APP_PRIVATE_KEY`); a tag pushed with the default `GITHUB_TOKEN` triggers no workflow, so the promotion would go green having deployed nothing.
- `check_slack_canary_gate.py`: Release gate requiring the real-Slack nightly canary (`ci-kube-agents-eval-nightly-slack`) to be green on its last 3 distinct UTC nights (`finished.json` `passed: true` with a valid finite timestamp and `artifacts/slack-lane/summary.jsonl` non-empty with every case from `hack/slack-lane/cases.txt` reporting integer `exit == 0`, boolean `passed: true` from `hack/slack-lane/grade.py`, and any `slack_then_outcome` settled, newest build within 48 hours and oldest build in the N-night window within `max_stale_hours + (required_nights - 1) * 24h`, i.e. 96 hours by default, so multi-night gaps fail closed). Deduplicates multiple builds on the same UTC date to the newest finished build: a later green rerun on the same UTC date supersedes an earlier red build for that date (allowing a rerun to clear a flaky night), while same-day reruns still count as one UTC night and cannot wash out an earlier red night. Skips only the single newest in-flight build and fails closed on fewer than 3 distinct UTC nights, a stale newest or oldest build, or any GCS read error. Note that adding a case or a `then:` reply to `hack/slack-lane/cases.txt` blocks staging promotion until 3 new nightlies have run the updated list. Step 3c of `staging-promotion-pipeline.yml` runs it (including on quiet `skip_promotion` nights, since it is read-only) after a green matrix and before step 4 nominates the candidate for the release-candidate eval.
- `poll_rc_eval_verdict.py`: Waits for the release-candidate eval's verdict on one nominated commit, by polling the GCS artifact archive of `post-kube-agents-eval-rc` (the eval job in `GoogleCloudPlatform/oss-test-infra`) for a build whose `started.json` names that commit. It lists both of the lane's archives, the Prow cluster's default bucket and the private bucket the lane moved to (`--logs-prefix`, repeatable or comma-separated, narrows that), and links a build in the private one at the Cloud Console, since Deck cannot read it. Newest build first, so a re-run from Deck supersedes the build it re-runs, and an in-flight re-run holds the answer rather than the stale verdict beneath it. The verdict comes from that build's `artifacts/rc-eval-summary.md`, not from the build's own pass/fail: `hack/ci-eval-rc.sh` writes GREEN, RED or NOT RUN there, and the exit status collapses the last two into the first — a Boskos project that never leased and an eval catalog that went red both exit non-zero, and a dormancy gate that measured nothing exits 0. A summary that is missing entirely reads as NOT RUN for the same reason: the driver writes it on every path that reaches its reporting step, so its absence means the run stopped before then. `finished.json` is consulted only to contradict the summary, and only in one direction: a GREEN summary under a build Prow failed becomes NOT RUN, while a RED summary stays RED whatever the build says. Symmetry there would be a promotion gate that a passing build could talk out of a red verdict. Exit codes: 0 green, 10 red, 11 not run, 12 the deadline passed with a build still running, 13 no build ever appeared, 14 the poller itself crashed. None of them is 1 or 2, which belong to an uncaught exception and to argparse, so a poller that died cannot be read as a release that failed. Alongside the exit code it writes `verdict`, `settled`, `build_id` and `log_url` to `GITHUB_OUTPUT`; `settled` is true only for green and red, which is what tells the caller whether the candidate was judged or its lane broke and may be retried. The short clock is the important one: nothing appearing within 45 minutes means the `evalcand_` tag shape and the job's `branches` regex have stopped matching, and waiting out the 330-minute deadline to say so would hide a configuration failure behind what looks like a slow eval. `--not-before` is what makes a second attempt at one candidate a retry rather than an echo: a re-nomination reuses the same tag at the same commit, so the previous attempt's build matches on commit alone and would answer in seconds, during the minute or two before Prow uploads the new `started.json` — the caller passes the unix second it pushed the tag and builds that began earlier are skipped. Omitting it is allowed, for a hand-run against a commit, and warns. Step 5 of `staging-promotion-pipeline.yml` runs it, between the nomination and the staging tag, passing the second step 4 recorded as it pushed.
- `drop_eval_candidate.sh`: Deletes the `evalcand_<ts>_<sha>` tag again, which is how a candidate gets a second eval. `ensure_git_tag` skips silently when the tag already points at the commit, so re-pushing the same name fires no webhook and starts no eval; the tag is therefore read as "this candidate has been answered about", and withdrawing the nomination is the only way to ask again. Whether the run may withdraw at all is not this script's decision — step 5b of `staging-promotion-pipeline.yml` runs it only when `poll_rc_eval_verdict.py` reported no settled verdict, so a RED candidate keeps its tag and is not retried. What the script owns is deleting nothing else: it refuses a tag that fails `EVALCAND_TAG_SHAPE_REGEX` and one that points at a commit other than the one it was given, which is what stands between a mis-set variable and a deleted `staging_` or `rc_*_validated` tag, both of which are in scope of the release bot token it holds. A tag that is not there is success, because that is the state it was asked to produce — checked against the remote as well as the local clone, since `release_fetch_tags` swallows a failed fetch and a clone that knows about no tags would otherwise read every tag as already withdrawn. A failed remote delete is fatal: the retry did not happen, the candidate is stranded until someone deletes the tag by hand, and this job is the only place that says so. Reding it costs nothing, because step 6 does not depend on it and step 5 has already failed.
- `peel_tag_commit.sh`: Resolves the ref a push event fired on to the commit it points at and writes it to `GITHUB_OUTPUT` as `commit_sha`. `staging-deploy.yml` runs it because `ensure_git_tag` creates annotated tags: a push event's `github.sha` is the new value of the ref, which for an annotated tag is the tag object's SHA, and passing that to container image tags names an image that was never published. Peeling a lightweight tag or a branch head returns the same SHA, so a caller need not know which it got.
- `resolve_deploy.sh`: Resolves candidate target commit SHA and validates lease policy for long-lived environments (`autopush` and `staging`). Configured via `TARGET_ENVIRONMENT` environment variable (`autopush` or `staging`). Called by `autopush-deploy.yml` and `staging-deploy.yml`.
- `validate_and_log_deploy_summary.sh`: Validates required environment variables and secrets, then logs a formatted deployment matrix and GCP cluster target overview for auditing before provisioning.
- `teardown_common.sh`: Sourced by the two scripts below, which both call `uninstall.sh` and read the same three outcomes out of its exit code (`./uninstall.sh --help` lists them). Holds the invocation, the `TEARDOWN_STRICT` parsing, and the job-summary rendering; each caller decides for itself what a failure means. A failed `uninstall.sh` runs again before either caller sees the status, up to `TEARDOWN_ATTEMPTS` runs in all (2) with `TEARDOWN_RETRY_WAIT_SECONDS` (60) between them, because the teardown failures on record were Google APIs that answered 5xx for a short time, and a second `uninstall.sh` resumes a destroy that stopped partway. The variable is read under both names — `TEARDOWN_STRICT` first, then the legacy `RC_TEARDOWN_STRICT` — because reading only the new one would have left the parser on an unset variable until the settings caught up, and unset is "off" with no error. Both `rc` and `nightly` now define `TEARDOWN_STRICT`, so `deploy-environment.yml` forwards that name alone; the fallback stays for anyone running these scripts by hand against an environment nobody has migrated, and is dropped when the old variable is deleted from both settings pages. The teed log holds every run's output, a later run behind a marker line; the job summary renders the log's last 40 lines.
- `provision_environment.sh`: Tears the environment down with `uninstall.sh`, then reinstalls it at the candidate commit with `install.sh`. An install that fails on a GCE stockout ("does not have enough resources available to fulfill request", or `ZONE_RESOURCE_POOL_EXHAUSTED`) is provisioned again after a wait, teardown and all, up to `PROVISION_STOCKOUT_ATTEMPTS` attempts in all (3) with `PROVISION_STOCKOUT_WAIT_SECONDS` (600) between attempts: the cluster whose create failed stays in state tainted and in GCP in `ERROR` with no endpoint, which a second `install.sh` alone would refuse at its scope check, while `uninstall.sh` destroys it and the install that follows creates afresh. Any other failure returns as it is. `deploy-environment.yml`'s job timeout is sized to that budget. Which environment is entirely `GCP_PROJECT_ID` / `GCP_REGION` / `GKE_CLUSTER_NAME` and the rest of the install inputs, which `deploy-environment.yml` reads from the GitHub environment named by its `github_environment` input — `rc` for the RC pipeline, `nightly` for the nightly one. A failed teardown raises an `::error` annotation and a job-summary entry carrying the teardown output, and provisions anyway unless `TEARDOWN_STRICT` is truthy — the choice between validating a candidate against stale state and letting a teardown problem block every release. It also forwards the GitOps repository and, with it, the GitHub token minter; see "Enabling the GitHub token minter on the RC" below for what to set. After the install it runs `a2a_readiness.sh`'s gate, so the step ends on an A2A stack that is up rather than one still coming up.
- `render_install_env.sh`: The one mapping from a GitHub environment's `vars.*`/`secrets.*` to the installer's `install.env`. A runner is ephemeral and has no hand-authored one, so every job that drives the installer renders one and points `KUBE_AGENTS_INSTALL_ENV` at it. `--strict` additionally requires every setting whose absence would _remove_ something from an install that already exists — the gVisor node pool, Hindsight, the backup plan, the Chat topic — and names all the missing ones in one annotation rather than one per run. That distinction is the whole difference between the two families of environment: `rc` and `nightly` are rebuilt every run, so an omitted setting costs a feature; the long-lived environments stay up for weeks, so the same omission is a `terraform apply` that plans a destroy. A key with no value is omitted from the file rather than written empty, because `KEY=` beats `install.defaults.env` and means "explicitly nothing".
- `a2a_readiness.sh`: Sourced by `provision_environment.sh` and `wait_for_gke_readiness.sh`. Holds the gate that waits, inside one budget (`A2A_READINESS_GATE_TIMEOUT_SECONDS`, 1800s), for the `PlatformAgent` to report `Ready` for its current generation, for `BusProvisioned` and `BusCredentialsReady`, and for the NATS, auth callout, verifier, agent and A2A gateway rollouts.
- `reconcile_environment.sh`: Applies `terraform/examples/full-install` to a long-lived environment, or reports what applying it would change. Renders the configuration strictly, waits out any `*-redeploy-*` run already in flight (both drive `helm upgrade` on the release `helm_release.kube_agents` owns), takes the live-test lease for an apply, and then runs `upgrade.sh --plan` or `upgrade.sh --upgrade-mode=full`. `LEASE_POLICY` picks what a held lease means: `defer` for the scheduled path, `fail` for a manual one. A plan takes no lease and holds no lock, because it changes nothing. Called by `reconcile-environment.yml`.
- `report_drift.py`: Turns a non-empty plan into one tracked issue per environment, labelled `infra-drift`, edited in place while the drift lasts and closed by the first clean plan. Found again by a marker in the body rather than by title, so retitling one does not orphan it. A plan that failed to run leaves whatever is open exactly as it is: a failure is evidence of nothing either way. Called by `drift-detect.yml`.
- `notify_release_stage_broken.py`: Turns a failed run of a watched release pipeline (`WATCHED_WORKFLOWS`: the RC, staging promotion and GA pipelines) into one tracked issue per pipeline, labelled `ci:release-stage-broken`, rewritten while the pipeline stays red and closed by the next passing run in which the failed stage ran, or that has renamed it. Found again by a marker in the body; hidden stamps record the runs the body reflects and the stage, so a run handled twice writes nothing and a green run with the stage skipped closes nothing. Reads the candidate and the first failure line out of the job logs; the issue, which is public, names the failing step and points at the log, and only the internal Chat line carries the failure line itself. For the staging promotion pipeline it also opens one `ci:release-stalled` issue after two settled-RED nights in a row (`STALL_NIGHTS`), each row naming the night's red cases and their owners from the step-5 log, adds a row for each later RED run, and closes it on the next run that passes the eval. Posts the open and the close to the CI-health Chat space through `post_health.py`'s sender. Called by `release-stage-broken-notify.yml` every 15 minutes; see "When a stage fails" under "Pipeline Cadence & Execution Flow".
- `teardown_environment.sh`: Destroys the environment after a run that passed end to end, so the cluster exists only for the length of a run rather than idling between them. A failure here is always fatal and `TEARDOWN_STRICT` does not apply: nothing runs afterwards, so the alternative to a red job is a GKE cluster billing under a green pipeline. It runs when the deploy and the matrix succeeded, and in the staging promotion pipeline also when the deploy itself did not succeed, since a half-built environment has nothing to examine beyond the deploy log (the rollback leg's result is deliberately not consulted); a failed matrix is what leaves an environment standing to be examined live (on the RC pipeline, any earlier failure does) — until the next scheduled run reclaims it (up to three hours later on the RC, and on the next daily run for the nightly).
- `wait_for_gke_readiness.sh`: Connects `kubectl` to the target cluster, configures Artifact Registry credentials, optionally verifies the gateway is running the candidate commit's image — delegated to `scripts/confirm_agent_image.sh`, which the agent redeploy workflow runs for the same purpose — and waits for `litellm` and `platform-agent-gateway` to report ready. It then runs `a2a_readiness.sh`'s gate, so the suites do not start while the A2A stack is still coming up.
- `tag_validated_release.sh`: Attaches the `rc_*_validated` marker to a candidate commit upon 100% test pass, by appending `_validated` to its `rc_*` tag.
- `resolve_scheduled_release.sh`: Decides whether an unattended run of `release-publish.yml` should publish. Three conditions — a candidate carries a shape-valid `staging_<ts>_<sha>` tag, commits exist between the GA release that candidate descends from (`get_base_ga_tag_for_commit`, qualified against main's head) and that candidate, and nothing in the range is a major breaking change on a stable GA release (`>= 1.0.0`) — emitted as `should_release`, `release_commit`, `gate_tag` and `skip_reason`. Under SemVer 2.0 Clause 4, pre-1.0 breaking changes bump minor (`0.4.0 -> 0.5.0`) and release unattended; on stable releases (`>= 1.0.0`), a major breaking change halts with exit 1 and raises an `::error` so a human publishes by hand. The first two failing are skips with exit 0. A repository with no GA tag yet skips both remaining conditions rather than evaluating them against all of history, matching what `calculate_next_version.sh` does in that state — checking would halt on some long-shipped `feat!:` with no range left to shrink, permanently. There is no weekday or elapsed-time check in it — the trigger is the cadence, a promotion's dispatch or the daily tick — and no "already released?" condition either, because a GA tag on the gated commit empties the range and the second condition covers it. It takes the candidate lookup (`get_latest_staging_tag`), the commit-range read (`release_read_commit_range`) and the breaking-change definition (`commit_messages_have_breaking_change`) from `common.sh` rather than re-implementing any of them: the first keeps it agreeing with `verify_release_eligibility.sh` about which candidate has been promoted, and the other two keep it agreeing with `calculate_next_version.sh` about which commits are in the range and which of them count as breaking. See "The daily GA release" below for what the gate is actually buying over the publishing path's own behaviour.
- `decide_release_gate.sh`: Chooses which way into `release-publish.yml` a run is taking and emits the verdict the publish job is gated on. A dispatch reads the workflow's `schedule_gate` input — `bypass` (the default, and what every dispatch did before the gate existed, emergency path included), `dry-run` (run the resolver, report the verdict, publish nothing) and `evaluate` (act on it, as dispatched by `release-scheduler.yml` on candidate match). A defense-in-depth `schedule` event branch also forces `evaluate`. An unrecognised mode exits non-zero rather than falling back to publishing, and so does `dry-run` or `evaluate` dispatched alongside a `target_commit`: those two modes let the resolver pick the commit from the tag graph, while the publish job's `TARGET_COMMIT` prefers the input, so honouring both would release a commit whose range the breaking-change halt never scanned. Naming a commit is `bypass`, which is the default.
- `dispatch_release_pipeline.sh`: Starts `release-publish.yml` with `-f schedule_gate=evaluate` when `release-scheduler.yml` evaluates that candidate conditions are satisfied (`should_release=true`). Verifies `gh` CLI presence defensively, emits error annotations on failure, and records the dispatch event into the Job Summary.
- `dispatch_release_scheduler.sh`: Starts `release-scheduler.yml` from step 6b of `staging-promotion-pipeline.yml`, right after the run pushed its `staging_<ts>_<sha>` tag, with the default `GITHUB_TOKEN` and `actions: write` and no inputs (the scheduler declares none). The scheduler then evaluates as on a tick, so a promotion that finishes after 06:17 UTC ships the same day, and one the tick already released publishes nothing a second time. The scheduler evaluates on `main` only, and step 6b runs only there. A failed dispatch exits non-zero with an `::error` annotation that says the release ships a day late unless someone dispatches the scheduler by hand; that reds the night's promotion run, which `release-stage-broken-notify.yml` turns into a stage issue naming step 6b.
- `record_release_scheduler_skip.sh`: Records a quiet evaluation (a daily tick, or a promotion's dispatch that found the tick had already released) into the Job Summary when `release-scheduler.yml` candidate evaluation determines no GA release should be published (e.g. no staging tag present, or zero commits since the GA release the candidate descends from). Because a quiet tick deliberately leaves no `release-publish.yml` run behind, this summary is its only trace, explicitly clarifying that a green scheduler run reflects a clean evaluation and reports nothing about publishing status.
- `build_release_binaries.sh`: Builds the standalone binaries from the release commit (extracted with `extract_commit_tree`, so the working tree is never built), with `CGO_ENABLED=0`, `-trimpath`, the image's `-ldflags="-s -w"`, `-X main.version=<X.Y.Z>` (so `--version` names the release) and `GOTOOLCHAIN=local`. Each archive holds a top-level directory of its own name with the binary, `LICENSE`, a README and `licenses/`: what `hack/licenses/notices.sh save` writes for that platform's `GOOS` and `GOARCH` (the license of each Go module in the binary, and the other license and notice files beside it in the module, under `third_party/`, Go's own under `third_party/go/`, `LICENSE` again and a `README`), the directory an image carries as `/usr/share/licenses/kube-agents`. The script builds `go-licenses` once, from this checkout's `hack/licenses/go.mod` (not the release commit's, which may predate it) with the same `GOTOOLCHAIN=local`, unless `GO_LICENSES_BIN` names one; that build needs the Go module proxy for `go-licenses`' own modules, and collecting the notices reads only the module cache the binary's build filled. A failure to build it fails the script. A dependency whose license is not on `hack/licenses/allowed-licenses.txt` fails that binary's build before its archive is written: the script for `k8s-api-proxy`, the drop described below for `kube-agents-mcp`. `k8s-api-proxy` is built for `linux/amd64`, `linux/arm64`, `darwin/amd64` and `darwin/arm64` and packed as `k8s-api-proxy_<X.Y.Z>_<os>_<arch>.tar.gz` with the module README; any failure fails the script. `kube-agents-mcp` (from `a2a/cmd/kube-agents-mcp`) is built for `darwin/amd64`, `darwin/arm64`, `linux/amd64` and `linux/arm64` and packed as `kube-agents-mcp_<X.Y.Z>_<os>_<arch>.tar.gz` with the repository README (neither the command nor the `a2a` module has one). The script packs a Windows platform as a `.zip` holding `<name>.exe`; no binary lists one yet, since the bridge does not compile for Windows. Its build is optional: a failed build or archive on any platform emits a `::warning::` naming the binary and the step that failed (the platform, its license notices, or extracting the source), adds the same line to the job summary, and removes every `kube-agents-mcp` archive from `DIST_DIR`, so the release publishes without them and `checksums.txt` never lists a missing or partial file. `package_release_bundle.sh` runs it into its staging directory, so `checksums.txt`, its Cosign signature and the GitHub Release cover the archives. `go` is mandatory in CI (`release-publish.yml` sets it up from main's `k8s-api-proxy/go.mod`, and `tests/test_build_release_binaries.py` holds `a2a/go.mod`'s `go` directive equal to it, since a newer one would drop the `kube-agents-mcp` archives, and `hack/licenses/go.mod`'s at or below it, since a newer one fails the `go-licenses` build and the script) and skipped with a warning off CI. A release commit without a binary's main package (`k8s-api-proxy/cmd/k8s-api-proxy` on a line cut before 0.24) ships none of that binary rather than fail, since the GA tag is already public when the bundle is built. `RELEASE_REPO_ROOT` names another repository to build from (the tests use it). The archives carry no SBOM of their own and are not byte-reproducible (`tar` and `zip` record mtimes).
- `calculate_next_version.sh`: Automatically calculates the next SemVer 2.0 version from Conventional Commits since the candidate's base GA release (`get_base_ga_tag_for_commit`; in CI the tag list is first pruned to the release repository's, so a tag only the checkout holds is never the base). With `RELEASE_LINE=X.Y` the candidate is the head of `release/X.Y` (or, when that head is a stamped release commit, the commit it was cut from), the base must be on the line, and the bump is PATCH: a `feat:` or a breaking change on a line is refused by name, with `explicit_release_version` as the way to release one on purpose. Once a base's line has a branch, a fix-only range on main bumps MINOR (`bump_type=minor-line`) and an explicit patch version on that line is refused on main; patch numbers belong to the line.
- `verify_release_eligibility.sh`: Release gatekeeper. On every path it performs tag collision detection and verifies every image in `REQUIRED_RELEASE_IMAGES`, as `common.sh` lists it at the candidate commit (`required_release_images_at`), exists in registry. The validation gate differs by path: a release from `main` needs a shape-valid staging promotion tag (`staging_<ts>_<sha>`, meaning the full nightly matrix and the release-candidate eval both passed on the commit; it does not also require `rc_*_validated`, since a staging tag is only ever derived from a candidate that carries one, and two gates would be two to keep in step), and with `RELEASE_LINE=X.Y` the candidate must be the line's own (as the calculator resolves it, through `release_line_resolve_candidate`) and the gate is the RC pipeline's own `rc_<ts>_<its short sha>_validated` tag on it (`validated_rc_tags_at_commit`, bound to the candidate's sha), earned by dispatching `rc-release-pipeline.yml` against the line's head. `skip_staging_validation` with an audit reason is the emergency bypass of either gate.
- `tag_ga_release.sh`: Creates and pushes official GA SemVer Git tags (`X.Y.Z`) on a detached HEAD commit stamped with the release version in installer scripts (`install.sh`, `uninstall.sh`, `upgrade.sh`), Helm charts (`charts/kube-agents/Chart.yaml`), and Terraform defaults (`terraform/examples/full-install/variables.tf`, `terraform.tfvars.example`). With `RELEASE_STAMP_IMAGE_DIGESTS=true`, which only the release workflow sets, the same commit also records the digest of each shipped profile's persona and worker image in `charts/kube-agents/release-digests.yaml` (`stamp_release_image_digests`), read from the candidate's images. The names come from this checkout's `RELEASE_PROFILE_DIGEST_IMAGES`, cut to those the candidate's own `common.sh` lists (`required_release_images_at`), so a patch on an older line records only the images that line publishes; the verify step below reads the same cut at the release commit. With the switch on, a re-run that finds the version's tag already cut without that version's digest file (none, or a release line's previous one) stops before anything is pushed, since that tag would fail the verify step on every re-run; the refusal and the verify step share `release_digests_at`. The chart renders those images by digest (`kube-agents.profileImage`). It pushes the same commit to the version's _release line_, `release/<X.Y>`, together with the tag (`ensure_ga_release_refs` in `common.sh`): the line's first release creates it at the stamped commit (a minor, or the first patch of a minor that predates the lines), and a later patch — stamped from the line's head, so its single parent is that head — fast-forwards it. Every release commit on a line stays reachable from the branch, nothing is ever force-pushed, and a line anywhere but at the release commit, at its candidate, or already past the release commit (the re-run case below) is an error. Before anything is pushed, `release_branch_placement` makes the same read, so a line already elsewhere stops the run with nothing pushed. The tag and the line then go in one atomic push (`ensure_ga_release_refs`), so neither exists on the remote without the other: a merge that lands on the line meanwhile rejects both and the re-run stamps from the new head, and a run that fails after the push re-runs like one that failed at image promotion, reusing the tagged commit — a line that took a merge in between is already past the release commit and is left where it is. For a patch from a line, name the version on that re-run (`release_line` with `explicit_release_version`): the line's candidate is then the commit that release was cut from, whatever merged since, where a plain re-dispatch would cut the next patch from the new head. A rejected push takes the tag and the line back out of the checkout that ran it, so nothing local outlives it; and in CI both reads — is the tag there, where is the line — are of the remote, never of the checkout, so a tag or line left behind some other way (a dry run, a run killed before its push) is recreated at the release commit and pushed with the other, stamped afresh if the candidate moved, while a local line that has moved on from the remote's is refused rather than moved. Outside CI both are created locally and neither is pushed. A merge Tide pushes to a line publishes SHA-tagged images (`docker-publish-ghcr.yml`; its `decide` job runs `decide_image_publish.sh`, which builds nothing for a push by anyone else — the GA tagger's push of a stamped release commit included, since the tagger pushes as the release App — or for a commit whose images already exist, since a rebuild under the same `:<sha>` tags would replace the manifests the ladder validated, and fails the run rather than build when the registry cannot be asked; no `:latest` moves. The pusher test guards against a mistaken push, not a deliberate one: the script runs from the pushed commit, so who may push a release line at all is a branch rule, not this). Releases 0.1.0 to 0.7.0 predate the lines and sit on per-release `release/<X.Y.Z>` branches, left as they are; pushes to those build nothing. Note: candidate commits must carry the `^BAKED_RELEASE_VERSION=` placeholder line in root installer scripts, `version`/`appVersion` fields in Helm charts, and `image_tag` defaults in Terraform examples.
- `tag_go_modules.sh`: Tags each Go module listed in its `PUBLISHED_GO_MODULE_DIRS` (today `k8s-api-proxy`) `<dir>/v<X.Y.Z>` at the commit the GA tag `X.Y.Z` points to, so `go get github.com/gke-labs/kube-agents/k8s-api-proxy@v<X.Y.Z>` resolves to the code that release shipped. Go requires the directory prefix and the `v`, which the GA tag has neither of. `release-publish.yml` runs it after `tag_ga_release.sh`; it reads the GA tag rather than stamping anything, and fails only when that tag is missing. Everything else it skips with a notice rather than fail, because the GA tag is already public by then and a failure would hold the release short of its GitHub Release on every re-run: a module whose `go.mod` is absent at the release commit (a patch on a line cut before the module existed), a `go.mod` whose module path is not `github.com/gke-labs/kube-agents/<dir>`, and any release at major 1 or later, where a v1 tag would promise a compatibility nobody has decided on and a v2 tag is one Go rejects on a path without `/v2`. Tagging goes through `ensure_git_tag`, so a re-run skips a tag already at the commit and refuses one elsewhere, and nothing is pushed outside CI. In CI it then asks `proxy.golang.org` for the new version so the first consumer does not wait for the fetch; a failure there is a warning. That request also has `sum.golang.org` record the tag's checksum, so a module tag is permanent once pushed: re-cutting a GA tag by hand cannot move it. Releases before this script existed carry no module tag.
- `promote_release_images.sh`: Promotes verified container images from candidate commit SHA to GA release tag in GHCR without rebuilding; the images are the ones the candidate's own `common.sh` lists. It reads them from the candidate registry and tags the version there too when that is a second registry, publishes to the additional release registry when one is set, and moves `latest` in each registry it publishes to when the version is the newest GA release ([Where a release reads the commit's images](#where-a-release-reads-the-commits-images-and-publishes-them)).
- `copy_candidate_images.sh`: Copies a commit's SHA-tagged images from the registry they were published to into a second registry without rebuilding, so that each is there at the source's digest; one already there at another digest is replaced, with a warning. `docker-publish-ghcr.yml` pushes each commit it builds to the candidate repository itself, so `copy-candidate-images.yml` runs this only on a dispatch, for one named commit whose images are in GHCR and not there (a `release/<X.Y>` line whose own copy of the workflow pushes to GHCR, or a `main` commit from before the workflow pushed to the candidate repository); the images are the ones the commit's own `common.sh` lists. The destination repository has to exist, and the workflow's identity needs write on it.
- `read_scan_image_inventory.sh`: Writes the `images.json` of one branch or tag of this repository to a file for `mirror-third-party-images.yml`: the input of a dispatch, else the tag of the published release, else the newest release. The copy step then runs `scripts/mirror_images.sh` on that file with a Google credential, so the script takes the ref only when the remote lists it as exactly one of `refs/heads/<ref>` and `refs/tags/<ref>` (a pull request head and a bare commit are refused), and refuses an inventory in which an entry of a copied origin has a `tagFrom`, a `name` that is not one path segment, or no `repository` or `tag`.
- `resolve_artifact_registry_hosts.sh`: Writes the Artifact Registry Docker host of `CANDIDATE_REGISTRY_PREFIX` and of `ADDITIONAL_RELEASE_REGISTRY_PREFIX` to `GITHUB_OUTPUT` for `release-publish.yml`'s logins, which send a Google access token to it, and the host of `THIRD_PARTY_SCAN_REGISTRY_PREFIX` for `mirror-third-party-images.yml`'s login. Another kind of registry writes nothing; a value that carries the Artifact Registry suffix and whose host is not one fails the run.
- `verify_release_image_digests.sh`: After promotion, checks that each digest `release-digests.yaml` records at the release tag's commit is what the promoted `<prefix>/<image>:<version>` names in every registry the release is published to (`release_registry_prefixes`): the same manifest, or an index that lists it (`verify_release_image_digests`). A release commit with no digest file fails it, so a stamp that did not run cannot ship profile images by tag unnoticed.
- `sign_release_images.sh`: Signs promoted GA release container images in GHCR, and in the additional release registry when one is set, using Keyless Cosign OIDC; the images are the ones `common.sh` lists at the release tag's commit (`required_release_images_for_release`: a stamp changes installer, chart and Terraform files only, so that is the candidate's list). Each signature, here and in `publish_helm_chart.sh` and `sign_release_artifacts.sh`, goes through `cosign_with_retry` in `common.sh`, which runs `.github/scripts/cosign_retry.sh`: a transient Sigstore error is tried again, at most 3 attempts in all, and any other failure fails the step at once.
- `publish_helm_chart.sh`: Packages, publishes, and signs the official kube-agents Helm chart to GHCR as an OCI artifact, and to the additional release registry when one is set. Extracts the chart tree directly from the release commit SHA via `extract_commit_tree`.
- `generate_release_sbom.sh`: Generates Software Bill of Materials (SBOM) in SPDX 2.3 JSON (`.spdx.json`) and CycloneDX 1.5 JSON (`.cdx.json`) formats using Syft for the staged filesystem bundle (both formats) and each release container image in `REQUIRED_RELEASE_IMAGES` as `common.sh` lists it at the release tag's commit (SPDX only). Staged in an isolated temporary directory and moved atomically into `DIST_DIR`. The `syft` CLI is mandatory in CI (exits 1 if missing or if image SBOM generation fails) and optional locally (warns and skips).
- `openvex_statements.json`: The maintainers' assessments of Critical vulnerabilities with no upstream fix in the release images, and the one source of both the release's OpenVEX document and the security section of its notes. Each entry of `statements` carries `vulnerability` (a CVE or GHSA identifier), `images` (names from `REQUIRED_RELEASE_IMAGES` or `RETIRED_RELEASE_IMAGES`), `assessed` (`YYYY-MM-DD`), `applies_from` (a release version `X.Y.Z`) and `status`: `not_affected` with an OpenVEX `justification` and an `impact_statement`, or `affected` (no upstream fix) with an `action_statement`. `status_notes`, `subcomponents` (package URLs of the affected packages), and `applies_before` (an exclusive upper-bound release version `X.Y.Z` later than `applies_from`) are optional; any other key is refused. An entry is a security claim: add one only with the evidence in the pull request, and remove it once no active release line needs it (or bound it with `applies_before` when a newer release ships the fix or supersedes the assessment while an older release line still needs it). A change to the file needs the approval of a `security-approvers` member; the approval of an approver who is not in the alias does not clear it ([`scripts/OWNERS`](../OWNERS) has the rule and what it leaves to the root approvers). A release gets an entry only when three things hold. The entry is in the file of the checkout the release runs from (`main`), so removing it there takes it out of the next release at once. The release commit's own copy of the file (`git show <release commit>:scripts/release/openvex_statements.json`) has an entry for the same vulnerability that lists the image, whose own `[applies_from, applies_before)` bounds (when present) cover the release, and whose `applies_from` is at or above the checkout entry's `applies_from` (`applies_from` may be absent only when the checkout has a single entry for that `(vulnerability, image)` pair) — so a statement that depends on a change (a package removed from an image, say) is added in the pull request that makes the change and reaches only releases cut from a commit that has both, and an earlier window on an older commit cannot confirm a newer or replacement window on `main`; a candidate older than that pull request, an older line without the file, or a copy that does not parse, gets none and the release does not fail. And the release version is at or above `applies_from` and, when `applies_before` is set, below `applies_before` (`[applies_from, applies_before)`), compared number by number (`0.10.0` is above `0.9.0`). Multiple entries for the same `(vulnerability, image)` pair are allowed when their `[applies_from, applies_before)` windows do not overlap. When the two copies of an entry both cover the release for that vulnerability and image but differ in wording, status, or notes, the checkout's text is the one published, so a wording fix on `main` reaches the next release of every line that carries the entry. For a change backported to a release line, backport the entry with it and set `applies_from` on `main` to the lowest release that has the change on any line: with a backport in `0.3.5` and the change on `main` from `0.5.0`, `applies_from` is `0.3.5`, and `0.4.2`, whose commit has no such entry, gets no statement. A key that occurs twice in one object is refused. Free text is one line with no backtick. `tests/test_release_vex.py` validates the file on every pull request, against this checkout's `REQUIRED_RELEASE_IMAGES` and `RETIRED_RELEASE_IMAGES` (for bounded historical statements on retired release images).
- `check_known_issues.py`: Fails a release's notes whose `### Known Issues` subsection names a CVE ID. That subsection is for functional or operational regressions only (`SECURITY.md`, `.agents/rules/third_party_cves.md`); the `### Security` part and the generated changelog may name CVEs. `release-notes-check.yml` runs it on every published or edited release, and by hand for a tag. Standard library only.
- `release_vex.py`: Validates `openvex_statements.json` (`validate`) and renders from it the OpenVEX v0.2.0 document (`document`) and the `## Known Issues & Security` section of the release notes (`notes`); `images` prints the release images the statements name, and `asset-name` the document's file name, which no other script spells. Standard library only. `document`, `images` and `notes` take `--release-commit` and select the same way: an entry below its `applies_from`, at or above its `applies_before`, or not confirmed by the release commit's own copy of the file for that image and active window, is left out; the others are cut to the images the release ships and dropped when they name none of them. Each product is a `pkg:oci/<image>@sha256%3A<digest>?repository_url=<registry>/<image>` package URL; statements are sorted and the document's time is an argument, so the same inputs give the same bytes. OpenVEX requires at least one statement, so a release no statement applies to gets no document. `notes` reads the document in `DIST_DIR` and fails when statements apply but the document is missing, so the notes never say "no statement applies" beside a source that has one, and fails when a document is there and no statement applies, which is a document an earlier run left; with `--require-signature`, which the publish script passes, it also fails when the document is there and its `.bundle` is not. Each statement's text is rendered as an indented prose sub-paragraph under its bullet, with Markdown and GitHub triggers (`@`, `#`, `<`, `>`, `&`, `~`, backticks, emphasis, brackets, and leading list/rule markers) escaped.
- `generate_release_vex.sh`: Writes `kube-agents-<version>.openvex.json` into `DIST_DIR` with `release_vex.py`. It takes the release commit from `RELEASE_COMMIT` (the bundle step passes the commit it packages) or else from the release tag, and hands it to `release_vex.py`. It validates the source against the images this checkout (including `RETIRED_RELEASE_IMAGES`) and the release list, so a misspelt image name fails the step. It resolves the digest of each image the statements name, at the release tag, in each registry the release is published to (`release_registry_prefixes`), and reads no registry when no statement applies. The digest is the one the registry reports (`docker buildx imagetools inspect --format '{{.Manifest.Digest}}'`), with none of `get_image_manifest_digest`'s local-hash fallbacks, since it is published in a signed statement. The document's time is `BUILD_DATE`, else the release commit's date. A digest that cannot be read, a malformed source or a missing `python3` fails the script in CI; off CI the first and last warn and skip.
- `release_scan_report.py`: Prints the Artifact Analysis vulnerability scan results of one release's images in an Artifact Registry repository: each image's scan state and findings by severity, then the findings grouped and filtered by image, severity, fix, package or vulnerability id, as a table, CSV or JSON. It is for a person to read; no workflow runs it and it gates nothing. `--version`, `--project`, `--location` and `--repository` are required; [Where a release reads the commit's images and publishes them](#where-a-release-reads-the-commits-images-and-publishes-them) says which repositories hold a `<VERSION>` tag. It reads only. It needs `crane` with credentials for the registry host and a `gcloud` credential that may read the repository and its occurrences. `scripts/image_scan.py` is a different scan of a different list: trivy, in CI, over the `images.json` inventory, which also holds third-party images. `--help` has the states, the formats, the filters and the exit codes.
- `package_release_bundle.sh`: Assembles self-contained offline distribution archives (`kube-agents-<version>.tar.gz` and `.zip`) for air-gapped environments. Extracts tracked files directly from the resolved release commit via `extract_commit_tree` to ensure dirty or untracked files are never packaged. Stamps `BAKED_RELEASE_VERSION` into root installer scripts, Helm `Chart.yaml`, and Terraform example defaults, writes the `.release-bundle` provenance marker, packages Helm charts, invokes `generate_release_sbom.sh`, `generate_release_vex.sh` and `build_release_binaries.sh` (a failure of any of them fails the step), carries the newest published Validated Capabilities list into the assets as `validated-capabilities.json` (`scripts/eval_dashboard/publish_validated_list.py carry`, re-stamped with the release and the commit its images were built from; it reads the lane's bucket as the job's Google identity and only warns when no list can be carried, so a release never waits on it), removes a list an earlier run left, removes from `DIST_DIR` the OpenVEX document an earlier run for the version left when this run writes none, and that document's Cosign bundle in every case, sanitizes sensitive files (tokens, credentials, keys, real tfvars while preserving `terraform.tfvars.example`), computes SHA256 checksums into `checksums.txt`, and promotes verified assets atomically into `DIST_DIR`.
- `sign_release_artifacts.sh`: Signs `checksums.txt` in `DIST_DIR` using Keyless Cosign OIDC, producing `checksums.txt.bundle` to provide verifiable cryptographic supply-chain provenance for all offline distribution archives, SBOMs, the OpenVEX document and the Validated Capabilities list. When `kube-agents-<version>.openvex.json` (the name `release_vex.py asset-name` prints) is in `DIST_DIR` it also signs that file the same way into `kube-agents-<version>.openvex.json.bundle`, so the document can be verified without the checksums; the bundle is written after `checksums.txt`, so, like `checksums.txt.bundle`, it is not listed there. With no document it signs nothing more and removes a bundle an earlier run left. The `cosign` CLI is mandatory in CI (exits 1 if missing or signing fails) and skipped with a dry-run warning locally.
- `open_upgrade_relabel_pr.sh`: Run by `release-publish.yml`'s `relabel-upgrade-table` job once a release is published, from a full clone of `main` with the tags. A change that has not shipped is a fragment under `docs/upgrade-pending/` (#8356). `scripts/relabel_upgrade_table_pending.py` moves each fragment a release contains into the upgrade page's breaking-changes table as a row labelled with that release, by the rule `make docs-check-upgrade-releases` checks (`fragment_release` in `scripts/check_upgrade_table_releases.py`), deletes its file, adds the commit that shipped it to `docs/upgrade-table-traces.txt`, so the check traces the row to that commit rather than to the relabel's, and puts the table's rows back in newest-first order, so `main`'s Documentation Checks is not left failing until someone moves the fragments by hand. The relabel stages what it changes and the script commits the whole index, after refusing to if anything outside the page, `docs/upgrade-pending/`, the traces file and `scripts/release/release-dates.txt` is staged. It also adds every GA tag that `release-dates.txt` lacks, dated by its tag (UTC), which `upgrade.sh` reads to hold an upgrade to the 30-day window. With nothing to relabel and every release dated it does nothing; otherwise it pushes the relabel to one fixed branch, `relabel-upgrade-table/pending` (not under `release/`, which the release-line ruleset guards), and opens a pull request against `main`, or updates the branch of the one already open, so a re-run or a later release while it is unmerged doesn't open a second. Its title names the releases the rows are labelled with, which can include an earlier release whose relabel hadn't merged; with no row to move, it is `docs(release): record the publish date of <releases>`. Its description carries every heading of `.github/PULL_REQUEST_TEMPLATE.md` with an answer under it, which `tests/test_open_upgrade_relabel_pr.py` holds it to: the review bot opens a thread on a section left out, and an open thread keeps the pull request out of the merge queue. On the pull request already open, the title and description are rewritten to match the rows now relabelled. The release App opens it, with `pull-requests: write`, because a pull request opened with the workflow's `GITHUB_TOKEN` starts no workflow and its required checks would never run. It writes nothing to `main` itself: the pull request needs a reviewer and goes through the merge queue.
- `publish_github_release.sh`: Publishes official GitHub Releases with notes GitHub generates (`gh release create --generate-notes`) from the pull requests merged since the release commit's own previous GA tag (`get_base_ga_tag_for_commit` below the release: `0.7.1`'s notes start at `0.7.0`, and `0.8.0`'s at `0.7.0` even when `0.7.2` exists on the line), grouped by the label categories in `.github/release.yml` and excluding Dependabot's and anything labelled `duplicate`, `invalid` or `wontfix`; discovers and attaches all distribution artifacts (`.tar.gz`, `.zip`, `.tgz`, `*.spdx.json`, `validated-capabilities.json`, `*.cdx.json`, `*.openvex.json`, `*.openvex.json.bundle`, `checksums.txt`, `checksums.txt.bundle`) from `DIST_DIR`; and handles idempotent re-runs via `gh release upload --clobber`. A new release's body starts with the `## Known Issues & Security` section `release_vex.py notes` renders (`--notes-file`, which `gh` puts above the generated notes): the OpenVEX statements or the sentence that none applies, links to the document's own signature, the SBOMs and the signed checksums, and a `Known Issues` subsection. A re-run for a release that exists uploads assets, after the same refusal of an OpenVEX document with no `.bundle`, and leaves the body alone, so a known issue a maintainer added there after the release (`gh release edit <version> --notes-file`, or the release's edit page) survives. Those notes and the compare view, not a milestone, are where a release's contents are; no milestones are kept. The notes start from the previous GA tag, passed explicitly as `--notes-start-tag`: GA tags sit on stamped commits that never return to `main`, and left to pick the start tag itself GitHub started 0.4.0's notes from 0.2.0 and 0.5.0's from the first commit. The tag is `get_base_ga_tag_for_commit` from `common.sh` with the release as its ceiling, or `PREVIOUS_VERSION` from the environment for a hand run (`release-publish.yml` sets none). With no lower GA tag the flag is omitted and the script warns: that is the first release, or a checkout that did not fetch its tags, and the script cannot tell them apart locally, so the banner's `Notes Start Tag` line and the warning are the check. It does not call `release_fetch_tags`; like `resolve_release_commit`, it relies on the publish job's `fetch-depth: 0` checkout.

## Tag families

Every commit and build moves through six tag families. The site's
[release versioning page](../../docs/site/src/content/docs/deploy/release-versioning.md) describes
the GA tag `X.Y.Z` in prose; the other families are this runbook's.

| Family            | Shape                                 | Pushed by                                                   | What it means                                                                                                                                                                  |
| ----------------- | ------------------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Candidate build   | `<COMMIT_SHA>` (bare 40-char SHA)     | A push to `main` or to a `release/<X.Y>` branch             | Images built once and pushed to the candidate repository in Artifact Registry; no tag in Git.                                                                                  |
| Release candidate | `rc_YYMMDDHHMM_<SHORT_SHA>`           | The three-hourly RC scheduler, or a manual dispatch         | A candidate selected for the live-cluster suite.                                                                                                                               |
| RC validated      | `rc_YYMMDDHHMM_<SHORT_SHA>_validated` | A green RC pipeline (step 4)                                | `install.sh` and the narrow E2E suite passed on a real GKE cluster. The GA gate for a patch from a release line.                                                               |
| Eval candidate    | `evalcand_YYMMDDHHMM_<SHORT_SHA>`     | A green nightly matrix (`tag_eval_candidate.sh`)            | A nomination, not a promotion: starts the release-candidate eval and deploys nothing. Stays on a rejected candidate; `drop_eval_candidate.sh` removes it when no verdict came. |
| Staging promoted  | `staging_YYMMDDHHMM_<SHORT_SHA>`      | A green eval on the nomination (`tag_staging_promotion.sh`) | The GA gate for `main`: the full matrix and the eval both passed. Also the deploy trigger for the staging estate.                                                              |
| GA release        | `X.Y.Z`                               | `release-publish.yml`, daily or dispatched                  | The release, on a stamped commit parented by the target commit, pushed with the release line `release/X.Y`.                                                                    |

The two nightly tags name the same candidate, and the eval runs between them: one tag could not
both start the eval and trigger the staging deploy, since the deploy reaches the cluster in
minutes while the eval is hours from a verdict. Nothing deploys from an `evalcand_` tag with no
`staging_` tag beside it; [The nightly environment](#the-nightly-environment) says what each such
tag means and which are retried.

## Pipeline Cadence & Execution Flow

The end-to-end pipeline (`.github/workflows/rc-release-pipeline.yml`) is dispatched by a scheduler and can also be triggered manually:

- **Scheduled Cadence (`rc-scheduler.yml`, every 3 hours `17 */3 * * *`, best-effort)**:
  - Automatically scans recent commits on `main` (`FETCH_HEAD`) for published container images in the environment's registry, using the same `resolve_rc_tag.sh` the pipeline runs.
  - **Redundant Run Skipping**: If the latest candidate commit already carries an `rc_*_validated` tag or was previously attempted, the scheduler dispatches nothing and records why in its job summary. The pipeline gets no run at all, which is the point — a skipped pipeline run concluded `success` and painted over the last run that failed.
  - Dispatches with the default `GITHUB_TOKEN` and `actions: write` on the job. `workflow_dispatch` and `repository_dispatch` are the two events GitHub exempts from the rule that suppresses runs triggered by that token, so no PAT is needed here — unlike a tag push, where the suppression is real and the release bot GitHub App token is required.
  - _Note_: Scheduled runs are scheduled at minute `17` to avoid GitHub Actions peak top-of-the-hour queue congestion; actual start times are best-effort based on GitHub scheduler availability.
- **Staging Promotion Scheduled Cadence (`staging-promotion-scheduler.yml`, daily at `17 2 * * *`, best-effort)**:
  - Automatically resolves the latest validated candidate (`rc_*_validated`) on `main` using `resolve_promotion_candidate.sh`.
  - **Redundant Run Skipping**: If no eligible validated candidate exists, the scheduler dispatches nothing and records the reason in its job summary via `record_promotion_scheduler_skip.sh`.
  - Dispatches `staging-promotion-pipeline.yml` using `dispatch_promotion_pipeline.sh` with the default `GITHUB_TOKEN` and `actions: write`.
- **Daily GA Scheduled Cadence (`release-scheduler.yml`, daily at `17 6 * * *`, best-effort, and on every staging promotion)**:
  - The tick is the fallback. `staging-promotion-pipeline.yml` step 6b dispatches the scheduler through `dispatch_release_scheduler.sh` as soon as it pushes a `staging_<ts>_<sha>` tag, because a promotion that tags after the tick (the eval wait can run past 06:17 UTC) otherwise ships a day late. Both paths run the evaluation below.
  - Automatically resolves whether an eligible candidate exists using `resolve_scheduled_release.sh` (requiring a valid `staging_<ts>_<sha>` tag and unreleased commits since the GA release the candidate descends from, while halting on major breaking changes on stable `>= 1.0.0` releases).
  - **Redundant Run Skipping**: If no eligible candidate exists or no new commits have merged, the scheduler dispatches nothing and records why in its job summary via `record_release_scheduler_skip.sh`.
  - Dispatches `release-publish.yml` using `dispatch_release_pipeline.sh` (`-f schedule_gate=evaluate`) with the default `GITHUB_TOKEN` and `actions: write`.
- **Manual Trigger (`workflow_dispatch`)**:
  - Schedulers and pipelines support manual trigger via `workflow_dispatch`. For manual dispatches, the RC pipeline requires `commit_sha` (mandatory), the staging promotion pipeline accepts an optional `rc_tag` candidate override (defaulting to the newest eligible validated candidate on `main` when omitted), and `release-publish.yml` accepts `schedule_gate` (`bypass` by default, `dry-run`, or `evaluate`), `explicit_release_version`, `target_commit`, `release_line`, and emergency override flags. Schedulers take no inputs (evaluating live state).
- **When a stage fails (`release-stage-broken-notify.yml`, every 15 minutes)**:
  - A failed run of a watched pipeline is otherwise a red row in the Actions tab, and what follows says nothing about it: the RC scheduler skips a commit it has already attempted and records that in its summary; the promotion scheduler re-dispatches the same candidate the next night; the GA scheduler records a skip reason (no gate tag, or no new commits past the gate-passing commit) that says nothing about why no newer `staging_<ts>_<sha>` tag arrived. The sweep (`notify_release_stage_broken.py`, `WATCHED_WORKFLOWS`) reads each watched pipeline's newest run and, when it is completed and failing, opens one `ci:release-stage-broken` issue per pipeline, titled "🔴 release pipeline stage broken: _workflow_", naming the stage (the failing job), the step, the candidate (`rc_tag` / `commit_sha`, read from the job logs, since a `workflow_dispatch` run's inputs are not in the API), the failing step with a pointer at its log (the first failure line itself goes only to the internal Chat message: the issue is public, and no word list can say in advance which lines name a model, a count or a verdict), and the runs of the streak. A later failing run rewrites the body and adds one comment. A later passing run in which that stage ran comments and closes it; a green run with the stage skipped (a GA dry run, a promotion `skip_pipeline`) is no recovery, a green run that no longer has a job by that name (a renamed stage) closes it with a comment saying so, and a run being re-run decides nothing until it completes. The stage is the gating job that failed and completed last; the compensation and non-gating legs (`COMPENSATION_JOB_MARKERS` in the script: the rollback leg, the withdrawal of an unsettled nomination, the teardowns) are named as the stage only when nothing else failed, since they fail after the gating failure or inside green runs and are skipped on an ordinary green night, which would otherwise hold the close for good. The open and the close each post a few lines to the CI-health Chat space through the same identity `ci-health.yml` uses ([`docs/ci-health.md`](../../docs/ci-health.md), "The Chat space"); `CI_HEALTH_MUTE=true` silences the Chat half and the issue still files.
  - A night the promotion pipeline goes red on the release-candidate eval's RED verdict alone (step 5 failed, step 5b skipped because the verdict settled) is read as a green night: a RED is the gate rejecting the candidate, visible in the eval dashboard's Brief, not a stage failure. It opens no stage issue, and it closes an open one whose stage ran in it, with the comment and the Chat line saying what the run was red on. The rollback leg failing beside the verdict counts for nothing, as on a green night; a teardown that failed beside it files, naming the teardown. A step 5 that produced no verdict (step 5b ran) files like any other failing stage. An issue a person closes while the pipeline is still red stays closed for the runs it names, and the next failing run opens a fresh one.
  - Two settled-RED nights in a row (`STALL_NIGHTS` in the script), with no green run and no stage failure between them, open one `ci:release-stalled` issue. A night is a UTC date: several RED runs on one date, such as a hand dispatch beside the scheduled run, are one night. The issue is also labelled `needs-triage` and titled "🔴 release chain stalled: the RC eval has returned RED _n_ nights in a row": the promotion pipeline has cut no `staging_<ts>_<sha>` tag, so the GA scheduler has nothing to publish. A night that skips the eval step, a `skip_promotion` night or a hand-dispatched `skip_pipeline` one, neither counts nor breaks the streak; past `STALL_SKIP_RUNS_MAX` such runs (7) the walk stops looking further back, so with no issue open the streak counts only the RED nights it reached. Its table has one row per RED run, newest first: the night (UTC date), the promotion run, the candidate commit, the eval build that the step-5 log's verdict line links (or `(eval link unavailable)`), and the red cases that log's `red_cases=` line names (the blocking cases of the build's `eval-verdict.json`, which `poll_rc_eval_verdict.py` prints after a settled RED), each with its rung and its owner as an @-mention (`scripts/case_owner.py`: the case's `owner:` in task.yaml, else its domain's owner in `docs/designs/domains.yaml`; `(no owner)` when neither resolves, `(cases unavailable)` for a log without the line). The same text goes in the RED-again comment and the Chat line, and the footer says where the release pipeline owner is listed (`docs/ownership.md`). Nobody is assigned: the mention is the notification. Each later RED run adds its row; a run on a new night also rewrites the count in the title and adds one comment. The next run whose eval passed closes it, with a comment and a Chat line, whether or not a later stage then failed; when one did, both say the stall is over and point at the stage issue rather than saying the chain is moving. A night that fails on a stage before the eval passes leaves it alone: the stage issue covers that night, and the stall stands until the eval passes. A hidden marker of its own (`release-stalled`) keeps it apart from the stage issue, and a closed one that already stamps the newest run is not filed again.
  - Dispatch the workflow with `dry_run` (the default) to see what a sweep would write, or with `run_id` to reconcile one pipeline's run. Locally: `GH_TOKEN="$(gh auth token)" python3 scripts/release/notify_release_stage_broken.py --sweep --dry-run`.

## What Happens to the RC Cluster

The pipeline builds a full GKE cluster per candidate and destroys it twice over: step 2 removes whatever was there before it installs, and step 5 removes what the run itself built. A run that passes therefore leaves nothing behind and nothing billing.

Steps 2 and 3 install and test the candidate, and step 4 waits on them. The deploy and E2E jobs each add up to 30 minutes for the A2A readiness gate (`a2a_readiness.sh`).

A run that fails anywhere does leave its environment standing, deliberately — step 5 hangs off the success of every earlier job (in the staging promotion pipeline, step 7, of the deploy and the matrix; there a deploy that did not succeed is torn down in the same run, and only a failed matrix keeps the cluster, as its section says), and the E2E failures worth diagnosing are the ones that only reproduce on the cluster that produced them. Two consequences to know about:

- Nothing else removes that environment. The next run's step 2 does, which on the schedule is up to three hours later, so an investigation that needs longer than that wants the schedule paused rather than a race against it.
- Step 2 is the only thing standing between a surviving environment and a candidate validated against stale state, which is what `TEARDOWN_STRICT` decides. Truthy stops the run instead of installing on top; the same failure in step 5 is fatal regardless, because no later step compensates for it. Set it on each environment the pipeline runs against, where `GCP_PROJECT_ID` and every other value these jobs read already live — the repository level holds none of them, and `vars` resolving environment over repository makes a stray repository-level copy easy to set and then not find again.

## Enabling the GitHub token minter on the RC

`test_github_token_minting_and_connectivity` mints a real GitHub App token inside the agent pod and reads a repository back through it. It fails on an install where the minter was never provisioned: the chart renders the `github-token-minter` Deployment only under `githubMinter.enabled`, so the credential sidecar's refresh reaches no broker and answers `HTTP 502`, with the reason logged inside the sidecar where CI never sees it.

The repository it probes comes from the same two variables that scope the minter, so the two cannot drift: `deploy-environment.yml` gives them to the installer and `e2e-run.yml` gives them to the suite. The GitHub App has to be installed on that repository — a token minted for one repository does not authenticate against another.

Three settings on the `rc` GitHub environment turn it on, and all three must be present before the minter is provisioned at all ([`installer_common.sh`](../../scripts/installer/installer_common.sh)). All three empty is a supported configuration — an install without a minter, which is the default everywhere outside the RC. Some set and some empty is not: `provision_environment.sh` refuses, before the teardown, rather than reprovisioning an RC whose token-minting test would fail with an HTTP 502 forty minutes later.

`GH_APP_ID` is a _secret_, and that takes one thing the two variables do not. A called workflow receives only the secrets its caller passes, so reaching the `rc` environment's copy needs both halves: `rc-release-pipeline.yml` calling this workflow with `secrets: inherit`, and the `deploy-environment` job declaring an `environment:` — which it renders from its `github_environment` input, so the RC caller has to pass `rc`. An explicit `secrets:` mapping in the caller cannot substitute — a `uses:` job has no environment, so it resolves the names against nothing and forwards empty strings, which is indistinguishable from never having configured the minter. `tests/test_minter_secret_wiring.py` pins both halves.

Set all three on the environment rather than the repository. A repository-level copy is not invisible — `vars` resolve environment over repository, and `secrets: inherit` carries the caller's repository secrets too — which is the problem: the wrong scope quietly works, so a stray copy is easy to set and then never find again.

| Setting                | Value                  | Notes                                                                                                 |
| ---------------------- | ---------------------- | ----------------------------------------------------------------------------------------------------- |
| Variable `GITOPS_ORG`  | `gke-agentic`          | Repository owner.                                                                                     |
| Variable `GITOPS_REPO` | `kube-agents-rc-infra` | Bare name, not `owner/repo`. Terraform's `github_repo` is composed as `${GITOPS_ORG}/${GITOPS_REPO}`. |
| Secret `GH_APP_ID`     | the App ID             | Same App that is installed on the repository above.                                                   |

`GITOPS_ORG` and `GITOPS_REPO` are deliberately separate from `GH_ORG` and `GH_REPO`, which every other workflow does use for this. On the `rc` environment that pair names the _release_ repository (`gke-labs/kube-agents`) and is what `common.sh`'s `get_target_repo` resolves for tag and release operations; pointing the minter at it would scope a live App token to this repository.

The App's private key is separate, because it is signing material rather than configuration and never enters Terraform state. Import it into the minter's KMS key once Ahead-Of-Time following the [upstream guide](https://github.com/abcxyz/github-token-minter#readme) (see also [`terraform/modules/github-minter/README.md`](../../terraform/modules/github-minter/README.md)). For the RC, the parameters it asks for are project `kube-agents-rc` and location `us-central1` (the KMS location is `GCP_REGION` with any zone suffix stripped, so it moves if the region does), with the default `github-token-minter-keyring` and `github-token-minter-key` names.

Do not hand-create the key from the `gcloud kms keys create` in that module's Terraform without `--skip-initial-version-creation`: KMS rejects an import-only key that does not skip it, which is why `skip_initial_version_creation = true` is set on the resource and why `install.sh`'s own pre-create passes the flag.

That import is a one-off. The key ring survives the teardown/reinstall cycle — `terraform destroy` cannot delete a Cloud KMS key ring, so `lifecycle.sh adopt-kms` re-adopts it on every apply — and both the enable decision and `install.sh`'s own import step short-circuit on an existing enabled version. Confirm with:

```bash
gcloud kms keys versions list --key=github-token-minter-key \
  --keyring=github-token-minter-keyring --location=us-central1 \
  --project=kube-agents-rc --filter=state=ENABLED
```

## The nightly environment

`staging-promotion-pipeline.yml` resolves the newest `rc_*_validated` candidate on `main`, builds a whole environment
at that commit, and runs the `nightly` matrix on it. A green matrix no longer promotes the
candidate; it nominates it, by creating and pushing `evalcand_<ts>_<sha>`. That tag starts the
release-candidate eval in Prow, `poll_rc_eval_verdict.py` waits for its verdict, and only a green
one produces `staging_<ts>_<sha>`. The nightly environment is destroyed as soon as the matrix
finishes — teardown depends on none of those jobs, because none of them touches the cluster
and waiting on the eval would hold it for hours — and also when the deploy itself did not
succeed, whatever stopped it, so a provision that stopped on a stockout does not leave a
cluster in `ERROR` standing until the next night. A failed matrix is the one outcome that
keeps the cluster, to be examined live.

Two of the three verdicts end the candidate's night. Green promotes it; red holds it back, the
`evalcand_` tag staying put so `resolve_promotion_candidate.sh` skips the commit from then on. The
third is no verdict at all — a Boskos pool with nothing free, a job that never started, the
poller's own deadline — and that is the one the tag must not outlive, because a commit recorded as
answered about that nobody ever answered is a candidate stranded until a newer one supersedes it.
So `drop_eval_candidate.sh` runs in that case and deletes the tag again, which is enough on its
own: the next nightly resolves the same commit, finds no nomination on it, and nominates it afresh.

The staging tag is the deploy trigger: pushing it starts `staging-deploy.yml`, which atomically
reconciles the composition, Helm release, and images together via `upgrade.sh --upgrade-mode=full`.

Similarly, `autopush` receives atomic deploys through `autopush-deploy.yml`
whenever container images are published. These workflows enforce atomic full upgrades, preventing image drift and
contention.
[`environment-reconcile.md`](../../docs/environment-reconcile.md) is
the canonical page for that whole path.

After the matrix, and before the teardown, step 3b runs the rollback runbook
([`rollback.md`](../../docs/site/src/content/docs/deploy/rollback.md)) on the same cluster, so from the fresh install the matrix ran on:
`rollback_environment.sh` checks out the newest GA tag, runs its `upgrade.sh --upgrade-mode=operator`
and `--upgrade-mode=harness` back to that GA, checks that both images carry the GA tag, that the
`PlatformAgent` reports `Ready`, and that the gateway rollout is complete, then runs the same pair
from the candidate checkout to bring the cluster back to the candidate. The job carries
`continue-on-error` and is not in step 4's `needs`, so a red leg is reported in the run and in the
`promotion-rollback-leg` artifact (the upgrade logs and, on failure, the pod list, events, operator log and Helm history)
without holding the promotion; admitting it as a gate is a decision taken on its record, by moving it
into that list and dropping the flag together. Step 7 depends on it for ordering only and its condition names the deploy and matrix results rather than the leg's, so a red leg still tears the cluster down.

It reuses the RC pipeline's machinery unchanged. `deploy-environment.yml`, `teardown-environment.yml`,
`e2e-run.yml` and `reconcile-environment.yml` each take a `github_environment` input that renders
into the job's `environment:` key and into its concurrency group, so `rc` yields `rc-environment`
and `nightly` yields `nightly-environment` and the two pipelines never contend for a cluster. The
input is required and has no default, because a nightly caller that omitted it would tear down and
rebuild the RC.

It is scheduled via a decoupled trigger workflow (`staging-promotion-scheduler.yml`, daily at `17 2 * * *`),
which resolves the newest validated candidate on `main` and dispatches this pipeline only when promotion is needed.
Unlike the RC pipeline (which marks attempted candidates to avoid repeating failing runs), the nightly
scheduler retries nightly until a candidate passes the E2E matrix and receives a `staging_*` tag or a newer
validated candidate arrives. A candidate whose eval returned no verdict is picked up again by that same
retry, because the withdrawal above leaves it looking exactly as it did before it was nominated.

One case is not retried, and it is the "or a newer validated candidate arrives" half of the sentence
above that ends it: a candidate whose eval returned GREEN and whose `staging_*` push then failed.
The withdrawal is keyed on the eval not having answered, so a green verdict followed by a failed
push leaves the `evalcand_` tag in place, and the resolver skips that commit from then on. It is
not promoted at all; staging waits for the next validated candidate, which the RC pipeline produces
within hours. Recovering it sooner means re-running the failed job from the Actions UI, which
reuses the verdict already on record. See #1767.

### What has to exist before it can run

None of this is in the repository, and the pipeline fails at `google-github-actions/auth` without
it — a job bound to an environment that does not exist resolves every `vars.*` to empty. The
project and the environment now exist and the variables are complete; the secrets are not, and
item 3 says which. The list stays whole because it is what a second environment would have to
reproduce, and because a value deleted from the web form fails the same way as one never created.
A long-lived environment is first created the same way, configured with
[every setting `docs/environment-reconcile.md` requires](../../docs/environment-reconcile.md#what-each-environment-has-to-be-configured-with)
and dispatched through [the rebuild button](../../docs/environment-reconcile.md#the-rebuild-button).

1. **A GCP project of its own.** `kube-agents-nightly`, not `kube-agents-rc`: sharing the project
   would put the two pipelines back on one cluster, which is the collision this exists to remove.
2. **Workload Identity Federation and the deploy service account**, created with
   [`setup-gcp-github-wif.sh --admin`](../../scripts/dev/setup-gcp-github-wif.sh)
   against that project. It creates the pool, the provider with its `assertion.repository`
   attribute condition, the service account and the full autonomous-E2E role set. Do not hand-roll
   the equivalent `gcloud` calls.
3. **A `nightly` GitHub environment** holding the same variables as `rc` rather than a trimmed
   subset — a missing one surfaces as an install failure deep in Terraform, not as a clear error.
   The ones the pipeline reads directly are `GCP_PROJECT_ID`, `GCP_REGION`, `GKE_CLUSTER_NAME`,
   `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `AGENT_NAMESPACE`, `GH_ORG`, `GH_REPO`,
   `GITOPS_ORG`, `GITOPS_REPO`, `CHAT_TOPIC_NAME`, `TEARDOWN_STRICT`, `ENABLE_PUBSUB_PLATFORM` and
   `ENABLE_STOCKOUT_INVESTIGATOR`. The rest are install inputs. Both environments also still carry
   the legacy `RC_TEARDOWN_STRICT`; nothing forwards it any more, so it can be deleted along with `teardown_common.sh`'s fallback.

   `REGISTRY_PREFIX` is read too, and names the registry an environment reads a commit's images
   from: the candidate repository `docker-publish-ghcr.yml` pushes each commit to. Unset, the
   workflows forward an empty string and `get_registry_prefix` falls back to
   `DEFAULT_REGISTRY_PREFIX`, `ghcr.io/gke-labs/kube-agents`, which holds releases and no commit
   image, so an environment's image check fails there for a commit of `main`. Note how
   `registry_image_exists` — the probe `check_commit_images_exist` runs per image — asks. An Artifact
   Registry prefix (`*-docker.pkg.dev`) is asked over the registry API with the caller's `gcloud`
   access token, docker or not, so the job has to be logged in to Google as an identity that can read
   the repository. The candidate image checks of `autopush-deploy.yml`, `staging-deploy.yml`,
   `rc-create-tag.yml`, `rc-scheduler.yml` and `staging-promotion-pipeline.yml` log in for such a
   prefix, as their environment's `GCP_SERVICE_ACCOUNT`; `release-publish.yml` logs in for
   `CANDIDATE_REGISTRY_PREFIX`, as the identity that publishes, and signs in as the same identity before packaging so the bundle step can read the Validated Capabilities list (a failed sign-in ships the release without one). Where the
   API cannot be asked, and for every other
   registry, a GitHub Actions runner takes the `docker manifest inspect` branch, which reads a private
   repository only after a `docker login` to it. A caller without docker has a docker-free fallback
   for `ghcr.io` and Artifact Registry only, and gets a warning and a "missing image" answer when
   pointed at another registry, or at Artifact Registry with no `gcloud` credential it accepts.

   Two of those earn a line of their own because getting them wrong is silent rather than loud.
   `GITOPS_ORG`/`GITOPS_REPO` name the repository the token minter is scoped to and the suite
   probes — not this repository, which is what `GH_ORG`/`GH_REPO` name. And `CHAT_TOPIC_NAME` has
   no fallback in `e2e_config.yaml`: `e2e-run.yml` exports it unconditionally, and an Actions
   `env:` key is defined even when its expression is empty, so an unset variable reaches the suite
   as an empty string rather than letting a configured default apply.

   The secrets are separate from the variables, and `nightly` needs `GH_APP_ID` and
   `GEMINI_API_KEY` on top of them. `GH_APP_ID` is not optional and its absence is not a skipped
   feature — `provision_environment.sh` treats `GITOPS_ORG`/`GITOPS_REPO`/`GITHUB_APP_ID` as
   all-or-nothing and hard-exits before teardown when two of three are set.

   The four `E2E_CHAT_*` secrets exist at repository scope and cascade, so an environment that
   overrides **none** of them still resolves all four. Override them as a set or not at all. Three
   of the four are a client id, a client secret and the refresh token issued against that pair: a
   refresh token does not exchange against a different client, so an environment that overrides the
   credentials and inherits the repository-scope refresh token fails the Chat token exchange whenever
   the suite falls back to it (the service account being denied `spaces.messages.list`) — and on the
   RC pipeline, where `gchat` is the blocking suite, that stops the candidate tag as a Chat regression.

### Integrations the nightly matrix needs and the RC does not

`nightly` is a superset of `rc`, so the nightly environment needs everything the RC
environment needs, bar Slack (below), and three things more. Setting them up is environment configuration rather than
repository code, and none of it happens automatically.

| Integration               | RC                                                          | Nightly                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **GitHub token minter**   | Configured                                                  | Required. `nightly` runs `test_agent_fleet_audit.py`, which contains `test_github_token_minting_and_connectivity`, and here it is a **blocking** suite where on the RC it sits behind `continue-on-error`. Needs `GITOPS_ORG`, `GITOPS_REPO` and the `GH_APP_ID` secret on the `nightly` environment, the App installed on that repository, and its private key imported into the nightly project's KMS key — the whole of "Enabling the GitHub token minter on the RC" above, against the new project. |
| **Google Chat**           | Configured                                                  | Required, same shape: `GOOGLE_CHAT_ENABLED`, `GOOGLE_CHAT_MODE`, `CHAT_TOPIC_NAME` and `E2E_CHAT_SPACE_ID`; the three OTA `E2E_CHAT_*` secrets until the service account's read scope is approved (`tests/e2e/README.md`, "Hybrid Auth Model"). `gchat_agent_test.py` is in the matrix.                                                                                                                                                                                                                 |
| **Pub/Sub alert ingress** | `ENABLE_PUBSUB_PLATFORM` and `ENABLE_STOCKOUT_INVESTIGATOR` | Required. Set both `ENABLE_PUBSUB_PLATFORM` and `ENABLE_STOCKOUT_INVESTIGATOR` to `true` on the environment (`rc` and `nightly`). Provisioned via Terraform and Helm during environment deployment (`deploy-environment.yml`), and `test_stockout_investigation.py` runs **all** scenarios here against the RC's one.                                                                                                                                                                                   |
| **Model provider**        | `GEMINI_API_KEY` on `rc`                                    | Required. Its own key, so a nightly run cannot exhaust the RC's quota.                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Operator plugin suite** | Not run                                                     | New. `operator/agentplugins_e2e_test.py` builds and pushes a plugin image, so the nightly project needs an Artifact Registry repository and the deploy service account needs write access to it. `setup-gcp-github-wif.sh --admin` grants the roles; the repository itself is created by `install.sh`.                                                                                                                                                                                                  |

Slack runs the other way. `SLACK_ENABLED`, `SLACK_HOME_CHANNEL`, `SLACK_BOT_TOKEN`,
`SLACK_APP_TOKEN` and the three `E2E_SLACK_*` values would belong on `rc` only, for the optional
`slack` suite on the RC pipeline, and are left unset there for now: the installer has no variable yet for the chart's
`operator.slackTestUsers`, without which the A2A gateway drops the suite's posts
([`tests/e2e/README.md`](../../tests/e2e/README.md#-slack-e2e-test-testse2eslack_agent_testpy)). The
`nightly` suite does not include it.

Two things this list deliberately does not cover, because they are not part of the nightly
pipeline: the `staging` environment, which is a deploy target that nothing tests, and the GA
release path, which runs from `release-publish.yml` against the release repository.

## The daily GA release

`release-publish.yml` has a gate job, `evaluate-schedule`, that answers the question a human used
to answer by choosing when to click "Run workflow". It runs before anything is published and the
publishing job is conditioned on its verdict, so the decision is one `if:` rather than one per
publishing step.

The gate reads the newest `staging_<ts>_<sha>` tag on `main`, and that tag is the only evidence a
GA release from `main` needs. It means the full nightly matrix and the release-candidate eval both passed on the commit,
where an `rc_*_validated` tag means only the narrow three-hourly suite did. `verify_release_eligibility.sh` reads the same family, so
the gate and the publishing path agree about which commits are releasable.

An `rc_*_validated` tag is not checked alongside it, because it is implied: a staging tag is only
ever created by `tag_staging_promotion.sh`, which refuses a commit that does not already carry one.
Requiring both would re-check a property the first guarantees and leave two gates to keep in step.

What replaces it as the defence against a fabricated tag is the **shape**. `staging-deploy.yml`
triggers on the bare `staging_` prefix, so a hand-typed `staging_hotfix` is a supported way to
redeploy staging — and must not read back as "the matrix passed here". `STAGING_TAG_SHAPE_REGEX` in
`common.sh` is what the release path matches: the timestamp and short SHA in the positions
`staging_tag_for_rc` puts them, which is not a thing you compose by accident.

**Why the gate is a script rather than a `schedule:` block.** Less of the answer than you might
expect is "the quiet day would go red". It would not: on an ordinary day with nothing merged
since the last release, `calculate_next_version.sh` exits 0 with `has_changes=false`, then
`verify_release_eligibility.sh` recognises the GA tag as the stamped single-parent child of the
gated candidate, finds the GitHub Release, and takes its idempotent-skip branch. `skip_release=true`
gates every publishing step and the job finishes green today, with none of this.

Three narrower things are left, and together they are the gate:

- **The halt.** On stable releases (`>= 1.0.0`), nothing in the publishing path stops for a major
  breaking change, and an unattended run is exactly where one should not go out unwatched. It will not
  clear itself either — every following run takes the same branch and GA releases stop — so it fails
  the job rather than skipping. Publish that one by hand. During initial pre-1.0 development (`0.y.z`),
  breaking changes bump minor under SemVer 2.0 Clause 4 (`0.4.0 -> 0.5.0`) and release unattended.
- **Two shapes that do exit 1 with nothing to ship.** No staging tag anywhere in history trips
  `verify_release_eligibility.sh`; and a GA tag sitting on a commit that is not the gated
  candidate's stamped child — what an emergency release leaves behind — trips its "tag already
  exists on a different commit" collision. Condition 2 covers the second, which is the one that
  recurs.
- **Deciding in one place.** The idempotent-skip branch reaches its answer through a
  `gh release view` network call and a commit-shape heuristic several scripts deep. The gate reads
  the tag graph and says so in the job summary.

Be clear about how little the first of those saves on an ordinary day: the publish job's checkout,
a version calculation and that `gh release view` call. Not the registry inspections — both the
idempotent skip and the emergency-leftover collision return well before
`check_commit_images_exist` — and not a checkout on balance either, since the gate job pays its own
`fetch-depth: 0` on every run. Condition 2 earns its place on the emergency-leftover shape, where it
turns a red run into a green one, rather than on the quiet day, where it turns one green outcome
into a more legible green outcome. Red is left to mean the machinery is broken.

### Where a release reads the commit's images and publishes them

`release-publish.yml` reads the candidate commit's SHA-tagged images from the repository variable
`CANDIDATE_REGISTRY_PREFIX` and publishes the release to `ghcr.io/gke-labs/kube-agents` (and to a
second registry when one is set, below). Unset, the
variable falls back to that same registry (`get_candidate_registry_prefix`), which holds no image
of a commit `docker-publish-ghcr.yml` built since it stopped pushing there: the eligibility check
then fails and names the commit, so the variable has to name the candidate repository.

Set to a second registry (the one `docker-publish-ghcr.yml` pushes each commit to; nothing fills another),
the eligibility check and the promotion both read there, and `promote_release_images` tags each
image twice from the one source: `<VERSION>` in that registry, where `rollback_environment.sh`
looks for the previous release when an environment is installed from it, then `<VERSION>` in GHCR,
at the same digest. Set the variable once the environments that validate a candidate install from
that registry too, so the images a release publishes are the ones they ran. A re-run skips a tag that already names the source and refuses one that
names anything else. For an Artifact Registry repository (`*-docker.pkg.dev`) the publish job signs
in as the workflows' Google service account before the eligibility check; that account needs to
read and write the repository.

Nothing falls back to GHCR for a commit the registry lacks: the eligibility check fails and names
the commit. `docker-publish-ghcr.yml` pushes each commit it builds there and nowhere else; for a
commit whose images are in GHCR alone (the head of a release line whose copy of that workflow
pushes to GHCR, or a `main` commit from before the workflow pushed there), dispatch
`copy-candidate-images.yml` with `commit_sha` first.

`latest` in GHCR, and in the additional release registry, is the newest GA release: the promotion
moves it once that registry holds every image of the version, and only when the version is the
highest `X.Y.Z` tag (`release_is_newest_ga`), so a patch cut from an older line leaves it alone.
No push to `main` moves it, so GHCR's `latest` stays on the last `main` commit that was pushed
there until the first release that is the newest GA version. The candidate repository has no
`latest`: a commit's images are there under the commit tag alone.

A push to `main` also builds `platform-agent`, `credential-proxy`, `kube-proxy`, `github-token-minter`,
`agent-sandbox`, `pubsub-platform` and `gke-stockout-investigator` with Cloud Build into an Artifact
Registry repository of its own (`docker-publish-gcp.yml`); `k8s-operator` and the A2A images are
not built by that workflow. Its runs on `main` go one at a time, the newest waiting run winning, so
a burst of merges skips the commits between its first and last, which get no commit-tagged images
there. Its `latest` job, which runs one at a time (`queue: max`), points the
`latest` tag of `pubsub-platform` and `gke-stockout-investigator` there at the head
of `main`, whatever order the runs end in; the other five get `latest` from their Cloud Build
config, as a build cache.

The repository variable `ADDITIONAL_RELEASE_REGISTRY_PREFIX` names a second registry the release
is published to (`release_registry_prefixes`). Set, the promotion tags every image in GHCR first
and then there, one more tag per image from the same source at the same digest;
`sign_release_images.sh` signs the images in both; and `publish_helm_chart.sh` pushes the one
packaged chart to both, under `charts/`, and signs it in each. A failure there fails the run with
GHCR's images whole, and a re-run resumes. The job's Google sign-in covers an Artifact Registry
repository, which the account needs to write; a registry of another kind gets no login, and a
value whose host only resembles Artifact Registry's fails the run before any login
(`resolve_artifact_registry_hosts.sh`). Unset, the release is published to GHCR alone.

A name added to `REQUIRED_RELEASE_IMAGES` is asked for only at commits whose own `common.sh`
lists it (`required_release_images_at`), so the same change adds its build and its signing line to
`docker-publish-ghcr.yml`, and earlier commits and release lines stay promotable without it. From
that commit on, a failed build of it fails the publish run like any other image's: that commit is
not deployed to autopush and cannot become a candidate, and the next push builds again. Before
the change merges, its GHCR package has to exist: the GA promote pushes with the release workflow's
`GITHUB_TOKEN`, which cannot create a package in the org, so a release that ships a name with no
package fails at the promote. An org admin creates the package, makes it public, and grants
`gke-labs/kube-agents` write access under "Manage Actions access". `validate.yml` warns on the pull
request that adds such a name (`check_new_release_image_packages.sh`, advisory; see "A new release
image" in [`docs/pull-request-workflow.md`](../../docs/pull-request-workflow.md)).
`registry_image_exists` on a caller without docker asks GHCR with no login (`ghcr_image_status`),
and reads a package it cannot see as an error or a missing image.

`k8s-api-proxy` is in the list though no install pulls it: it is the standalone proxy binary,
published for platforms other than kube-agents, and `kube-proxy` stays the image an install runs.
It is therefore not in `images.json`, and `docker-publish-gcp.yml` does not build it.

### Where the third-party images are copied for the scan

Artifact Analysis scans the images in Artifact Registry, and the images the project does not build
are not there: an install pulls them from GHCR, Docker Hub, Quay and another project's registry.
[`mirror-third-party-images.yml`](../../.github/workflows/mirror-third-party-images.yml) copies each
`third-party` entry of `images.json` into one private Artifact Registry repository, so that the
same scanner reads them. The copies are for the scan only: no install pulls from that repository.

The workflow starts when a release is published (the pins of that release), each day (the pins
of the newest release) and on a dispatch, which can name a branch or a tag of this repository in
`inventory_ref`: `main` gives the pins of the next release. `read_scan_image_inventory.sh` reads
the `images.json` of that ref. It refuses a pull request head and a bare commit, which can hold
the commit of a fork, and an entry that could change where a copy goes. No step of
`release-publish.yml` waits for the workflow, so a copy that fails makes its own run red and stops
no release.

`scripts/mirror_images.sh` makes the copies with `INCLUDE=third-party`, so the image list has no
second copy: an entry is at `<prefix>/<name>:<tag>`, with each platform of the source at the
source's digest. Two entries with one pin (`nats` and the hop of the same version) are two names
for one digest. A `build-time` entry is not copied: it is a base or builder image, what ships of it
is inside the first-party images, and the scan of those covers it.

Artifact Analysis stops the updates of the findings of an image that nobody pushed or pulled for 30
days. A copy of an image that is already there at the source's digest is one existence check, with
no upload, so the run also reads the manifest of each destination back (`--read-back`). The daily
run is meant to keep each copy inside the 30 days this way. That is not verified: Artifact Analysis
may not count a read of a manifest as a pull. `(stale)` on a copy's findings shows that it does not.

The repository variable `THIRD_PARTY_SCAN_REGISTRY_PREFIX` names the destination. While it is
unset the job is skipped. A maintainer provisions the repository once:

```bash
gcloud services enable \
  artifactregistry.googleapis.com \
  containerscanning.googleapis.com \
  --project <PROJECT>
gcloud artifacts repositories create <REPOSITORY> \
  --project <PROJECT> \
  --location <LOCATION> \
  --repository-format docker \
  --description "Copies of the third-party images of images.json, for vulnerability scanning"
gcloud artifacts repositories add-iam-policy-binding <REPOSITORY> \
  --project <PROJECT> \
  --location <LOCATION> \
  --member "serviceAccount:<the workflows' Google service account>" \
  --role roles/artifactregistry.writer
gh variable set THIRD_PARTY_SCAN_REGISTRY_PREFIX \
  --repo gke-labs/kube-agents \
  --body "<LOCATION>-docker.pkg.dev/<PROJECT>/<REPOSITORY>"
```

Do not grant `allUsers` or `allAuthenticatedUsers` a role on the repository: it is private. A
person who reads the findings needs `roles/artifactregistry.reader` on the repository and
`roles/containeranalysis.occurrences.viewer` on the project. Start from
`gcloud artifacts vulnerabilities list <prefix>/<name>:<tag>`. The tag of a multi-platform copy
names a manifest list, and the findings can be on the digest of each platform and not on the list.
Each entry has its own tag, so the default image list and the one `--version` of
`release_scan_report.py` do not fit this repository; `--image <name> --version <tag>` reads one
copy.

### Read this before you dispatch a release

**Every candidate selected for a GA release from `main` must carry a `staging_<ts>_<sha>` tag
produced by the staging promotion pipeline** — whether released by the promotion's dispatch, by cron or by hand.
(A patch from a release line has the other gate, `rc_*_validated` on the line's head; see
"Patch releases from a release line" below.) `bypass` short-circuits the gate job, but in the
publish job `verify_release_eligibility.sh` verifies staging promotion on the candidate commit and
exits 1 if unpromoted:

```
❌ BLOCKED: Commit <sha> has NOT been promoted to staging!
   No tag matching 'staging_<ts>_<sha>' points to this commit.
```

Staging tags are pushed by `staging-promotion-pipeline.yml`, on the nights whose matrix and release-candidate
eval both came back green. The gate works as designed
to ensure only thoroughly validated commits reach GA; `skip_staging_validation` with an audit
reason is strictly the emergency override for hotfixes rather than a way to cut an ordinary release.

### Dispatching a release by hand

Before dispatching:

1. The target commit exists on `main` (a patch from a release line names no commit; it passes
   `release_line` instead — see below).
2. It carries a `staging_<ts>_<sha>` tag from the staging promotion. An `rc_*_validated` tag is
   not checked alongside it: a staging tag is only ever derived from a candidate that already
   carries one.
3. The release images in `REQUIRED_RELEASE_IMAGES`, as `common.sh` lists them at that commit,
   exist under that commit
   [where the release reads them](#where-a-release-reads-the-commits-images-and-publishes-them). The gate reads the
   candidate's list, not the checkout's (`required_release_images_at`), so a commit or a
   release line from before the list grew needs only the images it was published with.
4. `gh`, authenticated with `repo` and `workflow` permissions (`gh auth status`).

Then dispatch `release-publish.yml` from the Actions tab or the CLI:

```bash
# Standard release: the next version is calculated from Conventional Commits.
gh workflow run release-publish.yml --repo gke-labs/kube-agents

# A specific staging-promoted commit.
gh workflow run release-publish.yml --repo gke-labs/kube-agents \
  -f target_commit="<TARGET_COMMIT_SHA>"

# An explicit version, which is how 0.y.z graduates to 1.0.0.
gh workflow run release-publish.yml --repo gke-labs/kube-agents \
  -f explicit_release_version="1.0.0"
```

A dispatch runs with `schedule_gate=bypass` unless told otherwise, so it publishes without the
scheduled gate's verdict; `verify_release_eligibility.sh` still enforces staging promotion in the
publish job. `dry-run` reports the verdict in the job summary and publishes nothing. After
`Publish GitHub Release` succeeds, `release-publish.yml` dispatches `docs-deploy.yml` on `main`
(warning rather than failing the completed release if the dispatch call errors) so the GitHub Pages
installer scripts stage the numerically highest published `X.Y.Z` GA release, and the Validated
Capabilities page the list the newest release carries (see
[`docs/site/README.md`](../../docs/site/README.md)).

### Emergency hotfix

`skip_staging_validation: true` skips the live GKE validation gate and nothing else. It is
reserved for two situations: a zero-day CVE in a container dependency that needs immediate
publication, or a production regression where waiting for the next nightly promotion would
prolong user-facing downtime.

Three invariants hold under the bypass:

1. `verify_release_eligibility.sh` still requires every image in `REQUIRED_RELEASE_IMAGES`, as
   `common.sh` lists it at `<TARGET_COMMIT>`, to exist under that commit
   [where the release reads them](#where-a-release-reads-the-commits-images-and-publishes-them); an unbuilt
   commit hard-fails.
2. `emergency_override_reason` must carry a non-whitespace justification; an empty one aborts the
   workflow.
3. The target SemVer tag must not already exist on another commit; a collision aborts the release.

Where the hotfix goes decides the number. Once a minor's release line exists, its patch numbers
belong to the line: an emergency release from `main` takes the next MINOR (a fix-only range bumps
MINOR, and an explicit patch version on that line is refused on `main`), and a patch is released
from the line with `release_line` (the same bypass applies, and `target_commit` is refused because
the line names its own head). For a release from `main`, always pass `target_commit`: omitting it
defaults to the tip of `main` and releases every intervening commit without live validation:

```bash
# Version calculated automatically.
gh workflow run release-publish.yml --repo gke-labs/kube-agents \
  -f skip_staging_validation=true \
  -f emergency_override_reason="CVE-2026-XXXX: critical vulnerability in base container dependencies" \
  -f target_commit="<HOTFIX_COMMIT_SHA>"

# Explicit version, before the base's line has a branch (afterwards a patch on
# that line is refused here; release it from the line, below).
gh workflow run release-publish.yml --repo gke-labs/kube-agents \
  -f skip_staging_validation=true \
  -f emergency_override_reason="Critical regression fix for gateway admission deadlock" \
  -f target_commit="<HOTFIX_COMMIT_SHA>" \
  -f explicit_release_version="0.3.1"

# An emergency patch from a release line: the fix is already merged onto
# release/<X.Y>, and the RC validation is what is being skipped.
gh workflow run release-publish.yml --repo gke-labs/kube-agents \
  -f release_line="<X.Y>" \
  -f skip_staging_validation=true \
  -f emergency_override_reason="Critical regression fix for gateway admission deadlock"
```

Afterwards:

1. Confirm the release, its tag and the attached assets with `gh release view <VERSION>`. The
   promoted images and the OCI chart are not release assets; check them separately, as the
   scripts do, with `docker manifest inspect ghcr.io/gke-labs/kube-agents/<image>:<VERSION>` and
   `docker manifest inspect ghcr.io/gke-labs/kube-agents/charts/kube-agents:<VERSION>`, and
   the same two under `ADDITIONAL_RELEASE_REGISTRY_PREFIX` when it is set.
2. Dispatch `rc-release-pipeline.yml` against the hotfix commit
   (`-f commit_sha="<HOTFIX_COMMIT_SHA>"`, the same SHA passed as `target_commit`) so the full
   GKE E2E suite runs on it. Do not pass the tagged release commit: `tag_ga_release.sh` creates a
   stamped commit on detached HEAD that has no SHA-tagged images, and the RC pipeline's
   image verification fails on it. For an emergency patch released from a line there was no
   `target_commit`; the commit to validate is the line's head before the stamp,
   `git rev-parse upstream/release/<X.Y>^`.
3. Attach the Actions run URL and the justification to the tracking issue or incident report.

### Patch releases from a release line

A release line, `release/<X.Y>`, is where a minor's patch releases come from. The GA tagger creates
it at the line's first release (a minor, or the first patch of a minor that predates the lines) and
each later patch fast-forwards it; a line takes fixes only, and
patch numbers belong to it, so once a line has a branch a fix-only day on `main` releases as the
next MINOR. The nightly matrix, the release-candidate eval and the release scheduler never look at a
line; a patch is validated by the RC pipeline and released by hand.

1. **Land the fix on the line.** Cherry-pick the merged `main` commit onto a branch cut from
   `upstream/release/<X.Y>`, open a pull request whose base is `release/<X.Y>` with a `fix:`
   title, and let Tide merge it (a `feat:` or a breaking change is refused at release time). The
   merge builds the commit's SHA-tagged images; with `CANDIDATE_REGISTRY_PREFIX` set to a second
   registry, and on a line whose copy of the publish workflow pushes to GHCR alone, dispatch
   `copy-candidate-images.yml` with the merged commit before releasing
   ([why](#where-a-release-reads-the-commits-images-and-publishes-them)). The lines carry `main`'s protection in three
   repository settings, none of them files in this tree. A `release/*` branch protection rule
   requires conversation resolution and restricts pushes to Tide and the release bot. The
   `kube-agents-release-lines` ruleset lets only those two create, push or delete a line. The
   `kube-agents-release-lines-checks` ruleset requires `main`'s status contexts, copied in by
   hand (the list is in `docs/pull-request-workflow.md`, "`main`'s required checks are in a ruleset";
   `Smoke gate`, `Merge labels` and, until a line carries the module, `Run k8s-api-proxy Tests`
   stay off the lines; any other context added to `main`'s set has to be added to the ruleset
   too), with the release bot as its only
   bypass actor. `Run A2A Module Tests` joined both on 2026-10-13; the lines `release/0.1.0` to
   `release/0.4.0` predate `a2a-test.yml`, so a backport to one of them can never post that context
   and merges only through the release bot's bypass. `Security invariants` joined both on 2026-12-15;
   the same four lines predate `conformance.yml`, with the same result. `Run k8s-api-proxy Tests` joined
   `main`'s set on 2026-10-28 but not the lines, because no line has
   `k8sapiproxy-test.yml` or the module, so every backport would need the bypass to merge. It
   joins the ruleset once a line carries the module (#4125). The contexts live in a ruleset rather than on the branch
   protection rule because a branch protection rule cannot exempt an app from required checks,
   and the tagger's push of a freshly stamped commit, which has had no checks run, was rejected
   by exactly that when it created the first line. Tide is deliberately not a bypass actor of the
   checks ruleset, so a backport merge still needs every context. If a backport pull request
   shows no required checks or merges without them, those three settings are where to look. A
   checkout of a line between stamps carries the previous release's
   `BAKED_RELEASE_VERSION`; run from it, with the release's tag and full history fetched,
   `install.sh` recognises the shape and defaults to the checkout's own commit, as on `main`,
   and `upgrade.sh` asks for `--image-tag`. `--image-tag <sha>` of the backport's images works
   from anywhere, as for any `main` commit.
2. **Validate the line's head.**

   ```bash
   gh workflow run rc-release-pipeline.yml \
     --repo gke-labs/kube-agents \
     --ref main \
     -f commit_sha="$(git rev-parse upstream/release/<X.Y>)"
   ```

   The pipeline has one concurrency group, so a dispatch during the three-hourly `main` run waits
   for it. It ends by tagging the head `rc_<ts>_<sha>_validated`, which is the gate the next step
   checks — that name exactly, with the head's own short SHA in it, as the staging gate reads its
   own shape: a hand-typed `rc_hotfix_validated` does not count, and neither does a composed
   `rc_<ts>_0000000_validated`. Leave the `rc_tag` input empty for the same reason: a
   run dispatched with `rc_tag=rc_hotfix` ends by tagging `rc_hotfix_validated`, which the gate
   refuses. If that has happened, dispatch again with the input empty; `resolve_rc_tag.sh` reuses
   only the pipeline's own tag for the commit, `rc_<ts>_<its short sha>`, so the re-run mints one
   beside the hand-named tag and validates under it. The nightly promotion ignores the line's tag either way: it reads
   `main`'s candidates only.

3. **Release.**

   ```bash
   gh workflow run release-publish.yml \
     --repo gke-labs/kube-agents \
     --ref main \
     -f release_line="<X.Y>"
   ```

   No `target_commit` and no `schedule_gate` other than `bypass` (the default): the line names its
   own candidate — its head, or, when the head is already a stamped release commit, the commit
   that stamp was cut from, which is how an idle line or a re-run lands in the idempotent skip.
   The version is the line's last release plus one PATCH; `explicit_release_version` must stay on
   the line.

4. **Check.** The tag `X.Y.Z` on a stamped commit whose parent is the line's previous head,
   `release/<X.Y>` fast-forwarded to it, the images promoted from that parent's SHA tags, and
   release notes starting at the line's previous release. A patch below the newest minor is
   published without GitHub's `latest` mark, so `releases/latest` — and the GitHub Pages installer
   scripts staged by `docs-deploy.yml` — keep pointing at the newest minor.

If the release job fails with "Release line 'release/<X.Y>' already exists ... but points to
commit", or earlier with "Release line X.Y resolves to its own head ..., not to ...", the line
moved after the candidate was picked, usually a merge that landed meanwhile: nothing was pushed,
and a re-run releases from the new head. A line that moved _after_ the push landed is not an
error: a re-run finds it past the release commit and carries on to promotion. If that re-run is
for a patch and the plain `release_line` dispatch now computes the next patch instead, add
`explicit_release_version=<the version>` to finish the one that was cut. If a hand push moved the
line somewhere else, put it back first.

### Scheduled execution & testing the gate

**Unattended execution is owned by `.github/workflows/release-scheduler.yml` via the decoupled
trigger pattern (dispatched by the promotion pipeline when it tags, and by its own
`cron: "17 6 * * *"`), while `release-publish.yml` remains dispatch-only.** The gate
reads the staging tag produced by `staging-promotion-pipeline.yml` (dispatched by `staging-promotion-scheduler.yml`).
The activation ladder progresses in order:

1. **Staging promotion is green and scheduled.** `staging-promotion-pipeline.yml` has successfully promoted
   candidates (producing real `staging_<ts>_<sha>` tags), and its automated daily dispatch is
   established via `staging-promotion-scheduler.yml` (`17 2 * * *`). Everything below is reachable now that
   staging tags exist.
2. **Exercise the gate via `dry-run` dispatch.** `workflow_dispatch` on `release-publish.yml` with
   `schedule_gate: dry-run` — the resolver runs against the real tag graph and reports what a cron
   tick would decide. Nothing is published. Note that a dry run still goes **red** if the verdict
   is a halt on `>= 1.0.0`: it reports what the cron would do, and going red is part of that.
3. **Validate evaluation end-to-end.** Same again with `evaluate` — the verdict is honoured, so a
   `should_release=true` publishes a real GA release. This is a cron tick in every respect except
   what started it.

   **On stable releases (`>= 1.0.0`), major breaking changes halt red until published by hand.**
   When a breaking change sits between the candidate's base GA tag and the gate tag on a repository with a
   `>= 1.0.0` GA release, condition 3 halts with exit 1 (`🛑 HALTED — A HUMAN HAS TO PUBLISH THIS ONE`)
   and step 3 publishes nothing. That is the gate doing its job, not a fault in it. The way out is
   the one the `skip_reason` names — dispatch `release-publish.yml` with `schedule_gate: bypass`
   and publish that release yourself. In initial pre-1.0 development (`0.y.z`), breaking changes
   bump minor under SemVer 2.0 Clause 4 (`0.4.0 -> 0.5.0`) and release unattended.

4. **Automate the evaluation: on every promotion, and on a daily tick as the fallback.** Automated
   execution is owned by `.github/workflows/release-scheduler.yml` via the decoupled trigger
   pattern. Unattended, it runs at two moments: `staging-promotion-pipeline.yml` dispatches it from
   its step 6b the moment step 6 has pushed `staging_*` (`dispatch_release_scheduler.sh`), and its own
   cron (`17 6 * * *`) runs it again at 06:17 UTC; a hand dispatch of either workflow adds a run. The dispatch is what ships a promotion the day
   it lands: the pipeline waits on the release-candidate eval between its matrix and its staging
   tag (a step allowed up to 345 minutes on its own), and on 2026-11-18 the tag landed three
   minutes after the tick had evaluated, so the candidate waited a day. The tick remains for the
   dispatch failing, and for a tag pushed by hand. Both run the same evaluation, and a candidate the
   other run already released has no commits left in its range, so the second publishes nothing.

Three things to know about the cadence. There is no rate limiter inside the resolver — the trigger
is the cadence, a promotion's dispatch or the daily tick, which is what keeps wall-clock arithmetic
out of the decision entirely — so a staging-promoted commit ships on its promotion, and a day that
promotes nothing produces no release. Quiet days are ordinary rather than rare: a release needs a staging
tag on a commit above main's last release, which needs a fresh validated candidate _and_ a green
matrix on the same night; and because `release-scheduler.yml` dispatches `release-publish.yml`
only when `should_release=true`, a quiet day leaves no `release-publish.yml` run behind at all, so
on the scheduler itself a green run can mean either a successful dispatch or a quiet skip, and
reading the scheduler's job summary is how you tell. And every release from `main` is a minor:
`calculate_next_version.sh` bumps MINOR for a range with a `feat:`, and for a fix-only range too
once the previous minor has its `release/X.Y` branch, so the minor number counts releases from
`main` rather than measuring how much changed, and each minor gets its own release line.

## Workflow Mapping

These modular scripts back the corresponding child workflows in `.github/workflows/`:

| GitHub Workflow                   | Release Step                                   | Executed Scripts                                                                                                                                                                                                                                                                                                                        |
| --------------------------------- | ---------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rc-create-tag.yml`               | Step 1 - Create Candidate Tag                  | `resolve_rc_tag.sh`, `verify_candidate_images.sh`, `create_release_tag.sh`                                                                                                                                                                                                                                                              |
| `deploy-environment.yml`          | Step 2 - Deploy Environment                    | `resolve_rc_tag.sh`, `render_install_env.sh` (lease check only), `validate_and_log_deploy_summary.sh`, `provision_environment.sh`                                                                                                                                                                                                       |
| `e2e-run.yml`                     | Step 3 - GKE Readiness & E2E Validation        | `install_e2e_deps.sh`, `install_pubsub_platform.sh`, `wait_for_gke_readiness.sh`, `execute_e2e_tests.sh`, `run_optional_e2e_suites.sh`                                                                                                                                                                                                  |
| `rc-tag-validated.yml`            | Step 4 - Validate Candidate Commit             | `resolve_rc_tag.sh`, `tag_validated_release.sh`                                                                                                                                                                                                                                                                                         |
| `teardown-environment.yml`        | Step 5 - Tear Down Environment                 | `resolve_rc_tag.sh`, `teardown_environment.sh`                                                                                                                                                                                                                                                                                          |
| `staging-promotion-pipeline.yml`  | Nightly promotion to staging                   | `resolve_promotion_candidate.sh`, `verify_candidate_images.sh`, `record_promotion_candidate_summary.sh`, `rollback_environment.sh`, `tag_eval_candidate.sh`, `poll_rc_eval_verdict.py`, `drop_eval_candidate.sh`, `tag_staging_promotion.sh`, `dispatch_release_scheduler.sh`, plus the shared workflows listed elsewhere in this table |
| `rc-scheduler.yml`                | Three-hourly RC trigger                        | `resolve_rc_tag.sh`, `record_rc_scheduler_skip.sh`, `dispatch_rc_pipeline.sh`                                                                                                                                                                                                                                                           |
| `staging-promotion-scheduler.yml` | Daily nightly promotion trigger                | `resolve_promotion_candidate.sh`, `record_promotion_scheduler_skip.sh`, `dispatch_promotion_pipeline.sh`                                                                                                                                                                                                                                |
| `staging-deploy.yml`              | Staging deploy on a promotion tag              | `resolve_deploy.sh`, `verify_candidate_images.sh`, `reconcile-environment.yml`, `verify_deploy_result.sh`                                                                                                                                                                                                                               |
| `autopush-deploy.yml`             | Autopush deploy on a published image set       | `resolve_deploy.sh`, `verify_candidate_images.sh`, `reconcile-environment.yml`, `verify_deploy_result.sh`                                                                                                                                                                                                                               |
| `reconcile-environment.yml`       | Reconcile a long-lived environment in place    | `render_install_env.sh`, `reconcile_environment.sh`                                                                                                                                                                                                                                                                                     |
| `drift-detect.yml`                | Daily drift report on long-lived envs          | `render_install_env.sh`, `reconcile_environment.sh`, `report_drift.py`                                                                                                                                                                                                                                                                  |
| `release-scheduler.yml`           | GA release trigger (per promotion, daily tick) | `resolve_scheduled_release.sh`, `record_release_scheduler_skip.sh`, `dispatch_release_pipeline.sh`                                                                                                                                                                                                                                      |
| `release-publish.yml`             | GA Release Orchestration                       | `decide_release_gate.sh`, `resolve_scheduled_release.sh`, `calculate_next_version.sh`, `resolve_artifact_registry_hosts.sh`, `verify_release_eligibility.sh`, `tag_ga_release.sh`, `tag_go_modules.sh`, `promote_release_images.sh`, `sign_release_images.sh`, `publish_helm_chart.sh`, `publish_github_release.sh`                     |
| `mirror-third-party-images.yml`   | Copy of the third-party images for the scan    | `resolve_artifact_registry_hosts.sh`, `read_scan_image_inventory.sh`, `scripts/mirror_images.sh`                                                                                                                                                                                                                                        |
| `release-stage-broken-notify.yml` | Issue and Chat alert: failed stage, stall      | `notify_release_stage_broken.py`                                                                                                                                                                                                                                                                                                        |

`deploy-environment.yml`, `teardown-environment.yml` and `e2e-run.yml` are the rows
where the workflow and the script come from different commits. Each checks the
candidate out over the workspace before running its script, so the script is the
candidate's copy while the workflow is the caller's — which means a rename lands in
the workflow before it exists in any tree the workflow runs against.

For the first two the mismatch is loud, so a fallback covers it.
`provision_environment.sh` and `teardown_environment.sh` were renamed from
`provision_rc_environment.sh` and `teardown_rc_environment.sh`, and every
`rc_*_validated` tag up to `rc_2608310656_cf038a2_validated` predates that, so both
steps fall back to the old name when the new one is absent. `get_latest_validated_rc_tag`
has no recency window, so those candidates keep being resolved until the RC pipeline
validates a post-rename commit.

`e2e-run.yml` cannot be papered over the same way, because
its two mismatches are silent rather than loud: it names the suite in `E2E_SUITE`,
which a pre-rename runner ignores in favour of its own default, and it calls
`run_optional_e2e_suites.sh`, which does not exist in those trees at all under a
`continue-on-error` step. Either way the run reports a green matrix having tested
something else. So the nightly refuses those candidates outright rather than
running against them — `candidate_supports_shared_pipeline` checks both markers and
`resolve_promotion_candidate.sh` turns a negative into `skip_pipeline`, so no
cluster is built and nothing is tagged. `tag_staging_promotion.sh` keeps its own
check on the redeploy trigger, since it is reachable by hand, and
`tag_eval_candidate.sh` applies the same check one rung earlier so that a
candidate the promotion would refuse does not first consume an eval.

Those last two outlive the transition, unlike the script-name fallbacks above.
`staging-promotion-pipeline.yml`'s `rc_tag` input offers any validated candidate, and the
tag graph keeps every candidate it ever validated, so naming an old one by hand
stays possible long after the default path stops resolving one. So: delete the
two fallbacks once no `rc_*_validated` tag predates the rename, and keep the two
checks.

While any candidate is refused this way, a nightly dispatch reports that it did
nothing rather than exercising the pipeline — including the by-hand run the
"The nightly environment" section above asks for. Run the RC pipeline first and
let it validate a post-restructure commit.
