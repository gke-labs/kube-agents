# GitOps Repository & Forge Configuration

Reference for `.agents/skills/install-kube-agents/SKILL.md`. Covers GitHub App / Cloud KMS token minter setup, GitLab, and Bitbucket Cloud/Data Center configuration.

## GitOps Repository & GitHub Token Minter Configuration

When deploying `kube-agents` with GitOps pull-request workflows enabled, the Platform Agent creates pull requests against an infrastructure-as-code repository via the [GitHub Token Minter](https://github.com/abcxyz/github-token-minter) (`minty`). The minter runs in-cluster and signs short-lived GitHub App installation tokens using a private key securely stored in Google Cloud KMS. (For GitLab or self-managed Gitea GitOps repositories, which use a Kubernetes Secret token instead of the GitHub App token minter, see [GitLab as the GitOps forge](../../../../docs/site/src/content/docs/install/gitlab.md) and [Gitea as the GitOps forge](../../../../docs/site/src/content/docs/install/gitea.md).)

### Prerequisites

The GitHub App and its permissions, the private key, the Cloud KMS signing key and its default names, and the Go toolchain the import needs are documented once, in [Token minter](https://gke-labs.github.io/kube-agents/deploy/token-minter/). Read it before running either path below. Restating those values here is how the two copies drift apart, and this file already defers the same way for flag defaults.

One input decides whether the minter can work at all, so it is worth stating where the command is: `--gitops-org` must be a GitHub **organization**. Minty resolves App installations at `/orgs/{org}/installation`, which returns 404 for a personal account, and `install.sh` refuses one rather than deploying a minter that can never mint a token.

The commands below are stage 2 dry runs showing the GitOps flags. Replace the placeholders and example values with the operator's values from stage 1, review the output as stage 2 describes, and apply through stage 3 once the operator confirms — Path 1 creates a Cloud KMS key ring and key, which cannot be deleted.

### Deployment Path 1: Automated Import via `install.sh`

In this path, `install.sh` automatically creates the Cloud KMS keyring/key (if missing) and imports the GitHub App private key using the Minty CLI before Terraform applies:

```bash
./install.sh --dry-run --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --gitops-org="YOUR_GITHUB_ORG" \
  --gitops-repo="YOUR_GITOPS_REPO" \
  --github-app-id="YOUR_GITHUB_APP_ID" \
  --github-pem-path="/path/to/app-private-key.pem"
```

Delete the `.pem` once the stage 3 apply succeeds. Cloud KMS keys cannot be destroyed, and a later run or upgrade finds the `ENABLED` version and skips the import.

### Deployment Path 2: Pre-Provisioned / Ahead-Of-Time (AOT) Key

For CI/CD pipelines and anywhere runners must not handle raw private keys, the key is imported ahead of time — the procedure, and the keyring and key names `install.sh` expects, are in [Token minter](https://gke-labs.github.io/kube-agents/deploy/token-minter/). Once the key holds an `ENABLED` version, invoke `install.sh` without `--github-pem-path`:

```bash
./install.sh --dry-run --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --gitops-org="YOUR_GITHUB_ORG" \
  --gitops-repo="YOUR_GITOPS_REPO" \
  --github-app-id="YOUR_GITHUB_APP_ID" \
  --kms-keyring="YOUR_KEY_RING" \
  --kms-key="YOUR_KEY"
```

Pass both KMS flags with the names the operator pre-provisioned. A pre-provisioned key carries no owner labels, and the installer adopts one only when both names are given explicitly.

### GitHub Enterprise Server

If the operator's GitOps repository is on a GitHub Enterprise Server (a GitHub instance at a host they run, not github.com), `install.sh`, `upgrade.sh` and `uninstall.sh` install, upgrade and remove it, with `--gitops-host` and, for a private CA, `--gitops-ca-file`. Follow [GitHub Enterprise Server in INSTALL.md](../../../../INSTALL.md#github-enterprise-server) with them. Its steps and their order:

1. Decide the cluster. A new cluster goes into the project's `default` VPC network (the installer has no network setting). If the instance is reachable only from another VPC or a Shared VPC, the operator creates the cluster in that VPC, and you install onto it with `--gke-cluster-name`.
2. On an existing cluster, check the network path now (DNS and HTTPS on port 443) with the two `kubectl run` commands in INSTALL.md. On a new cluster, run them right after the install. A private instance needs a route, firewall rules and, for a private DNS zone, a Cloud DNS forwarding zone; those are the operator's to set up.
3. The operator creates the GitHub App on the instance (not on github.com), with the same permissions as on github.com and no webhook, installed on the organization, the GitOps repository, each managed repository and each context repository, and downloads its private key. The repository must exist and belong to an organization.
4. Run `install.sh --dry-run` with `--gitops-host=<host>`, `--gitops-org`, `--gitops-repo` (the name, not a URL), `--github-app-id`, `--github-pem-path` and, only for a private CA, `--gitops-ca-file=<regular PEM file>`. Show the operator the summary. Then run it without `--dry-run`. The installer imports the App's key into Cloud KMS before the apply, writes the CA into the Secret `github-forge-ca` after the apply, and restarts the token minter so that it reads the CA.
5. Check the minter's `SOURCE_SYSTEM_API_BASE_URL` and the gitops-state ConfigMap's `github_host` with the commands in INSTALL.md.

Rules for the agent:

- `--gitops-host` is a lowercase hostname with no scheme, path or port. Do not give it for github.com, except to switch an install back to github.com. The installer refuses a host under `github.com`, `githubusercontent.com`, `ghe.com` or another domain where GitHub runs its own services, and `gitlab.com`.
- Do not give `--gitops-ca-file` when a public CA signed the certificate. Do not use `/dev/stdin` or a process substitution for it.
- The organization check asks the instance with the CA and sends no credential. On an instance in private mode it warns that it cannot verify the organization and goes on.
- To upgrade, run `upgrade.sh`. To remove, run `uninstall.sh`. Both read the forge from `install.env` (`GITOPS_FORGE=github`, `GITOPS_HOST`, `GITOPS_CA_SECRET`).
- A switch between github.com and an instance needs the App on the new host and a new `--kms-key`, because `install.sh` imports a key only into a key with no `ENABLED` version. The installer refuses a change of host that keeps the recorded App or key. INSTALL.md, "Switch between github.com and a GitHub Enterprise Server", gives the command. `--gitops-host=github.com` switches back. After a switch, `platform-agent-gitops-state` still lists the old host's repositories (the operator never removes an entry). Remove them as INSTALL.md says in the same section; after a switch back to github.com this is required, because an entry on the instance holds the minter's policy pruning (`Degraded`, `MinterPruningHeld`).
- With `--generate-only`, the operator creates the CA Secret and restarts the minter after `lifecycle.sh apply`; INSTALL.md gives the commands. Over an existing `install.env`, generate-only does not record the forge keys: have the operator set `GITOPS_FORGE=github`, `GITOPS_HOST` and, for a private CA, `GITOPS_CA_SECRET` there before `lifecycle.sh apply`, or the next `upgrade.sh` renders github.com.
- When `install.env` records `GITOPS_FORGE=gitlab`, also pass `--gitops-forge=github` to switch to an instance.

Ask the operator for: the instance's hostname (port 443 only), the organization and repository on it, the App ID and the path of its private key, the CA file if a private CA signed the certificate, whether the cluster exists, and which VPC reaches the instance. An install serves one GitHub host, so this install has no github.com repositories. If the operator does not want `install.sh`, INSTALL.md also has the Terraform + Helm method.

## GitOps Repository on GitLab

A GitLab install has no GitHub App and no token minter. The credential broker holds a GitLab access
token in a Kubernetes Secret, and the agent and its shell sandbox never get it.
[GitLab as the GitOps forge](https://gke-labs.github.io/kube-agents/install/gitlab/) has the
procedure, the network, DNS and certificate rules, a reachability test, the connection check,
token expiry and rotation, and the `install.env` keys. Read it before the dry run.

Rules for the agent:

- Use release 0.9.0 or later. An earlier release has no `--gitops-forge` flag.
- The operator creates the GitOps project first. The installer does not create it.
- `--gitops-repo` is the project's full path with its nested groups (`group/subgroup/project`), or
  its `https://` URL on that host. Put the host in `--gitops-host`, not in the path. Leave
  `--gitops-host` out for gitlab.com.
- The broker uses the token only for the declared repositories. Another project in the
  same group gets no write token. `inspect-repository` reads a public project with no token, and a
  private one only when it is a context repository and a read-only token is stored. A project outside those groups is refused. Tell the operator to use the token with the smallest reach. That is a project access
  token on the GitOps project, or a group access token on the project's own group. For
  `platform/infra/gitops`, that group is `platform/infra`, not `platform`. Tell the operator to
  record the token's expiry date, and to check the token before the install, as the GitLab page
  shows.
- Do not ask the operator to paste the token. Do not put the token in a flag value, a variable or
  the transcript. Use one of these:
  - Do not give `--gitlab-token-file`. The install completes and prints the command that creates
    the Secret, and the operator runs it. Until then, GitLab calls answer
    `FORGE_CREDENTIAL_UNAVAILABLE`. No restart is necessary afterwards.
  - The operator gives a file path or a password-manager command, which you pass as
    `--gitlab-token-file=<(…)`. The installer reads the whole source and removes all whitespace,
    newlines inside it too. The source must hold only the token. For a `pass` entry with more
    lines, use `<(pass show gitlab/agent-token | head -n1)`. The operator unlocks `gpg-agent`
    before the run. Do not use `/dev/stdin` under `curl … | bash`, because standard input is the
    script there.
- Only when the operator wants the agent to read a private GitLab context repository, also set
  `GITLAB_READ_TOKEN_FILE` to a source that holds a read-only token (Reporter role,
  `read_repository` scope only), with the same rules as the token source above. It must not be
  the same source as `--gitlab-token-file`. Use a release whose `install.env.example` lists
  `GITLAB_READ_TOKEN_FILE`; an older release ignores it. The GitLab page's "Private context
  repositories" section has the setup.
- Only when a private CA signed the instance's certificate, add `--gitops-ca-file` to the dry run
  and to the stage 3 run. Do not give it for gitlab.com or for a public CA. Ask the operator
  for the CA certificates (public; never a private key) as a regular PEM file: the root CA, and the
  intermediate CAs if the server does not send them. Do not use `/dev/stdin` or a process
  substitution for the CA. The installer refuses the flag without a self-managed `--gitops-host`.
  Use a release whose `install.sh --help` lists `--gitops-ca-file`.
- The dry run checks that the token source is readable, and stops if a regular token file is
  empty. It stores no token, and `install.sh` never connects to GitLab. Only the stage 3 run
  reads the token into the Secret, after the apply.
- On a cluster that already exists, have the operator run the network-path test from the GitLab
  page before stage 3, in the `default` namespace: `kubeagents-system` does not exist yet. On a
  new cluster, run it after stage 3, in `kubeagents-system`. After stage 3, run the connection
  check from the same page.

The command below is a stage 2 dry run. Apply through stage 3 once the operator confirms:

```bash
./install.sh --dry-run --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --gitops-forge=gitlab \
  --gitops-host="gitlab.example.com" \
  --gitops-repo="platform/infra/gitops" \
  --gitlab-token-file=<(pass show gitlab/agent-token | head -n1)
```

Pass the same `--gitlab-token-file` source, and the same `GITLAB_READ_TOKEN_FILE` if you set one, to
the stage 3 run. The dry run only checks them.

## GitOps Repository on Bitbucket

A Bitbucket install, Cloud or Data Center, has no GitHub App and no token minter. The credential
broker holds the Bitbucket token in a Kubernetes Secret, and the agent and its shell sandbox never
get it. [Bitbucket as the GitOps forge](https://gke-labs.github.io/kube-agents/install/bitbucket/)
has the procedure, the token scopes, the identity, the certificate and network rules, the
connection check and token rotation. Read it before the dry run.

Rules for the agent:

- Use release 0.29.0 or later. An earlier release refuses `--gitops-forge=bitbucket`.
- Ask which product it is. `bitbucket` is Bitbucket Cloud, at `bitbucket.org` only.
  `bitbucket-datacenter` is an instance the operator runs.
- The operator creates the GitOps repository first, with one commit on its default branch.
- `--gitops-repo` is `workspace/repo-slug` on Cloud (a lowercase workspace ID) and
  `PROJECTKEY/repo-slug` on Data Center. A Data Center personal repository (`~user/repo`) is not
  supported.
- Data Center needs `--gitops-host`, the hostname alone. The instance must serve at the root path
  on port 443. A context path or another port is not supported in this release: tell the operator,
  and do not try another host. Cloud takes no `--gitops-host` and no `--gitops-ca-file`.
- The token: on Cloud, the API token (with scopes) of an account that exists only for this install,
  a workspace access token on Premium, or a repository access token for an install with one
  repository; on Data Center, a project HTTP access token with Repository write. Never a person's
  own token.
- A Cloud workspace, project or repository access token needs `--gitops-identity='{<account-uuid>}'`.
  If the operator does not know the UUID, install without it and follow "Find the identity of an
  access token" on the Bitbucket page. An API token and a Data Center project token need none.
- Do not ask the operator to paste the token. Either leave out `--gitops-token-file` (the install
  prints the command that creates the Secret), or pass the operator's file or password-manager
  command as `--gitops-token-file=<(…)`. `--gitlab-token-file` is the same flag under its old name.
- When `install.env` records another forge with a token (GitLab, or the other Bitbucket product),
  the run needs `--gitops-token-file` or `--gitops-token-secret`. Without one, a non-interactive run,
  or a run with no terminal, stops before it changes anything, because the recorded Secret holds the
  old forge's token. When the recorded Secret is kept and no read token is given, the installer
  removes its `read-token` key; pass the new read token with `GITOPS_READ_TOKEN_FILE`. A switch also
  drops the recorded repository path: pass `--gitops-repo`. If `install.env` has
  `GITOPS_SWITCH_FROM_FORGE`, an earlier switch stopped before the new token was stored; the same
  rules apply until a run stores it.
- Only for a Data Center instance behind a private CA, add `--gitops-ca-file` (a regular PEM file).
- Tell the operator that Bitbucket has no issue tracker: the fleet audits keep their ledger in the
  report store and post to chat, and still open pull requests in the GitOps repository.

The command below is a stage 2 dry run for Bitbucket Cloud. Apply through stage 3 once the operator
confirms:

```bash
./install.sh --dry-run --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --gitops-forge=bitbucket \
  --gitops-repo="acme/gitops" \
  --gitops-token-file=<(pass show bitbucket/agent-token | head -n1)
```

For Data Center, use `--gitops-forge=bitbucket-datacenter`, add `--gitops-host`, and give
`--gitops-repo="PROJECTKEY/repo-slug"`.
