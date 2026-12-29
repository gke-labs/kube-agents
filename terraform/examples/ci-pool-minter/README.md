# GitHub token minter for a CI evaluation-pool project

Root composition that provisions the [GitHub token minter](../../modules/github-minter/README.md)'s GCP half in **one** project of the Prow evaluation pool (`kube-agents-evals-project`), so that the presubmit eval's GitHub-writing scenarios — the six fleet-audit streams and both remediation cases — can mint a token scoped to that project's GitOps repository and no other.

This is not an installer. The pool projects already have their `platform-agent-host` cluster, their agent GSA, and their Artifact Registry repository; those were provisioned before this composition existed and stay outside its state. It adds only the three things the minter needs and nothing else:

- the minter GSA `kubeagents-github-minter-gsa@<project>.iam.gserviceaccount.com`,
- its Workload Identity binding to `kubeagents-system/kubeagents-github-minter`,
- the import-only KMS signing key `github-token-minter-key` in `github-token-minter-keyring`, plus the `roles/cloudkms.signerVerifier` grant on it.

Use [`terraform/examples/full-install`](../full-install/README.md) instead for a whole environment; that composition already includes the same module behind `enable_github_minter`.

## Why one apply per project

Each pool project gets its **own** private GitOps repository, and the minty rule the chart renders scopes tokens to exactly that one repository, keyed on that project's agent GSA. Two leases therefore cannot reach each other's repository, cannot share a ledger issue, and cannot race on a remediation branch. The resources are per-project (a KMS key ring is not shareable across projects), so the composition is applied once per project with its own state.

The project-to-repository mapping has exactly one home: `gitops_repo_for_project()` in `hack/ci-deploy.sh`, with [CI pool project prerequisites](../../../docs/ci-pool-projects.md) as the onboarding runbook. Read the `gitops_repo` for the project being onboarded out of there. Onboarding a project is one line in that function and one entry in `_EXPECTED_MAPPING` in `tests/test_ci_gitops_repo.py`, so a copy of the mapping here would go stale on the first onboarding.

## Usage

**One state per project, chosen before the first apply.** This composition ships no backend block, so a bare `terraform apply` writes `terraform.tfstate` into this directory. Re-pointing `project_id` at a second pool project and re-applying against that same state does not add a second minter — `project_id` is force-new on the module's GSA, so the plan **destroys** the first project's `kubeagents-github-minter-gsa`, its `roles/iam.workloadIdentityUser` binding, and its `roles/cloudkms.signerVerifier` grant before creating the second project's. Re-applying does not undo that: by the KMS warning below, the first project's key ring and key then have to be `terraform import`ed back before its GSA can be recreated.

Pick one of these once, per project:

```bash
cd terraform/examples/ci-pool-minter

# a) Workspaces — one local state file per project under terraform.tfstate.d/,
#    no extra files to write. Fine when the checkout is long-lived.
terraform init
terraform workspace new "${PROJECT_ID}"      # later runs: workspace select

# b) Remote state, the same pattern terraform/examples/full-install uses: a
#    gitignored backend_override.tf (*_override.tf is in .gitignore) with a
#    per-project prefix. Prefer this if the state must outlive the checkout.
cat > backend_override.tf <<'EOF'
terraform {
  backend "gcs" {
    bucket = "<your-tfstate-bucket>"
    prefix = "ci-pool-minter/<project>"
  }
}
EOF
terraform init
```

Then, for that project:

```bash
cp terraform.tfvars.example terraform.tfvars   # set project_id and gitops_repo
terraform plan                                 # must be create-only
terraform apply
terraform output manual_steps
```

`terraform plan` before every apply is the check that matters. Onboarding a project that has not been onboarded yet is a create-only plan; **any `destroy` line means the wrong state is loaded** — stop and fix the workspace or the backend prefix rather than confirming.

A project `gitops_repo_for_project()` maps is expected to have this applied, in its own workspace, with the App PEM imported — `gcloud kms keys versions list --location us-central1 --keyring github-token-minter-keyring --key github-token-minter-key --project <project>` shows the version the project's row of `hack/eval/minter-apps.txt` names as an `ENABLED` `RSA_SIGN_PKCS1_2048_SHA256` version — and `scripts/verify_ci_pool_project.py` is the check for any one project rather than this paragraph. Applied is not the same as leasable: which projects a presubmit can draw is the Boskos roster, which a project joins after this apply rather than before. The next project onboarded is the create-only case above, in a workspace of its own, and step 2 below has no key to import into until that apply lands.

`location` and `namespace` default to the values `hack/ci-env.sh` uses (`us-central1`, `kubeagents-system`) and should only be overridden if that file changes: the chart derives the KMS key path from `platformAgent.harness.location`, which `hack/ci-deploy.sh` sets from `REGION`.

> **KMS resources cannot be deleted.** Cloud KMS key rings and keys are never actually deleted, and a raw `terraform destroy` does not leave the key usable: destroying the crypto key schedules every version of it for destruction, so the imported App PEM can no longer sign. Run `terraform state rm` on the key ring and key before a destroy. If a destroy already ran, restore and enable each version before its destruction time with `gcloud kms keys versions restore` and `enable`. Re-applying with the same names fails with a 409 until you import the key ring and key back into state or choose new names; the [module README](../../modules/github-minter/README.md) gives the key ring's import address.

## What Terraform cannot do

Two steps are human-only, and the minter does not work until both are done. `terraform output manual_steps` prints them with this project's values substituted.

**1. Install the GitHub App on the project's GitOps repository.** A GitHub App installation is not a GCP resource, and creating one needs org-admin rights on the organisation that hosts the pool's repositories. Grant `contents: write`, `pull_requests: write` and `issues: write` on that repository only.

**This is already done for every project onboarded so far.** A project's App is its row of `hack/eval/minter-apps.txt` ([`docs/ci-pool-projects.md`](../../../docs/ci-pool-projects.md) 5.2) — the first row's numeric ID is `APP_ID` in `scripts/provision_ci_pool_project.sh` — installed on each of its projects' GitOps repositories, and on a project's project repository once it has one (section 5.14 there: a project onboarded before that step gets it by hand), and nothing else (the first App's installation also keeps a moved project's repositories until no checkout older than its row can deploy it). The query below is the list, rather than a copy of it kept here to go stale:

```bash
# The organisation half of a gitops_repo_for_project() entry; one organisation hosts every pool repository.
GITOPS_ORG="$(sed -nE 's#^[[:space:]]+kube-agents-evals[-0-9]*\) echo "([^/]+)/.*#\1#p' ../../../hack/ci-deploy.sh | head -1)"
# One App per row of the table; each must read "selected".
sed -e 's/#.*//' ../../../hack/eval/minter-apps.txt | awk 'NF {print $1}' | while read -r APP_ID; do
  gh api --paginate "/orgs/${GITOPS_ORG}/installations" \
    --jq ".installations[] | select(.app_id==${APP_ID}) |
          {app_slug, repository_selection, permissions}"
done
```

`repository_selection` must read `selected`. If it ever reads `all`, a presubmit can mint for every repository in the organisation and the boundary below is gone.

This installation — not the minty rule, and not `hack/ci-deploy.sh` — is what actually bounds where an eval run can write. A presubmit builds and deploys the pull request's own chart, operator, and agent, so a pull request can in principle rewrite the rule ConfigMap or the resolution table; it cannot make the App mint a token for a repository the App is not installed on. Keep the installation list to the pool's GitOps repositories and their project repositories, and treat adding a repository to it as the security review.

A dedicated App rather than an existing one, deliberately. The organisation already hosts an all-repositories minter App used by the staging deployment, and pointing the pool at it would have meant three things: the staging App's signing key copied into every pool project's KMS, unreviewed presubmit code joining merged code as a caller of the same identity, and any rotation forced by an eval incident taking staging and autopush down with it. The pool's own App costs one creation and removes all three.

**2. Import the App's private key into the signing key.** The PEM must never enter Terraform state, so the key is created import-only and empty. The Minty CLI does the cryptographic wrapping:

```bash
git clone --depth 1 --branch v2.7.1 \
  https://github.com/abcxyz/github-token-minter.git /tmp/minty
cd /tmp/minty && go run ./cmd/minty tools import-pk \
  -project-id="${PROJECT_ID}" -location=us-central1 \
  -key-ring=github-token-minter-keyring -key=github-token-minter-key \
  -private-key=@/path/to/app-private-key.pem
```

Confirm afterwards that version 1 is `ENABLED` (a new key's first import; a project whose row of `hack/eval/minter-apps.txt` names another version needs its App's key at that version, [`docs/ci-pool-projects.md`](../../../docs/ci-pool-projects.md) 5.2):

```bash
gcloud kms keys versions list --key=github-token-minter-key \
  --keyring=github-token-minter-keyring --location=us-central1 \
  --project="${PROJECT_ID}"
```

## Turning the minter on in CI

`hack/ci-deploy.sh` renders `githubMinter.enabled=false` until `EVAL_GITHUB_APP_ID` is set in the job environment, and that variable is the switch meaning "the two manual steps above are done for this project". Its value is the first minter App's ID (`APP_ID` in `scripts/provision_ci_pool_project.sh`) and is the same for every pool project; the App and key version a pool project is deployed with come from its row of `hack/eval/minter-apps.txt`. What differs per project is the KMS key its PEM was imported into. The minter Deployment is part of the release `helm --wait` gates on, so enabling it before the key import fails every presubmit rather than degrading quietly.

Beyond the row's App and key version, the chart needs nothing else per project. `githubMinter.gsaName` and `githubMinter.allowedServiceAccount` both derive from `platformAgent.harness.projectId`, which `hack/ci-deploy.sh` sets to the leased project, so the rule comes out keyed on that project's `kubeagents-platform-gsa` automatically.
