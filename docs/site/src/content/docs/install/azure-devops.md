---
title: Azure DevOps as the GitOps forge
description: Connect Azure DevOps Services or self-hosted Azure DevOps Server repositories to kube-agents using static tokens in a Secret, with report-store audit ledgers.
---

`kube-agents` supports Azure DevOps Repos as a Git forge through the `azure-devops` provider. It works with Azure DevOps Services (`dev.azure.com`) and self-hosted Azure DevOps Server instances. The credential broker holds the static token in a Kubernetes Secret in the agent's namespace so agent pods never read the raw credential.

## Behaviour on Azure DevOps

Audit ledgers route to the install's report store rather than Azure Boards work items. Fleet audits post summaries to chat and open remediation pull requests against your Azure DevOps GitOps repository. Pull requests carry no broker-managed labels; the agent identifies its own pull requests by its branch prefix (`platform-agent/`) and body marker.

Repositories use three-segment paths (`<org>/<project>/<repo>` on Services, `<collection>/<project>/<repo>` on Server). You can also paste an HTTPS clone or web URL containing `/_git/` (`https://dev.azure.com/<org>/<project>/_git/<repo>`) and the operator normalizes it to `<org>/<project>/<repo>`.

## Prerequisites

Create the GitOps repository in Azure DevOps with a default branch and at least one commit. Confirm that branch policies allow the token account to create branches under `platform-agent/*` and open pull requests against the default branch.

Create a pre-minted Microsoft Entra bearer token scoped to **Code (Read & Write)** on the target organization or project. The broker presents the token as `Authorization: Bearer` to the Azure DevOps REST API and via `authtype=Bearer` to git. For a dedicated read-only context repository credential, create a second bearer token scoped to **Code (Read)**.

Store the token in a Kubernetes Secret in the `PlatformAgent` namespace under the key `token`. Optionally store the read-only token under `read-token` in the same Secret:

```bash
kubectl create secret generic azure-devops-forge-token \
  --namespace kubeagents-system \
  --from-literal=token='<YOUR_ENTRA_BEARER_TOKEN>' \
  --from-literal=read-token='<OPTIONAL_READ_ONLY_ENTRA_BEARER_TOKEN>'
```

## Configure PlatformAgent

Declare the `azure-devops` forge and its repositories under `spec.integration` (or `platformAgent.integration` in Helm values). Omit `host` for Azure DevOps Services (`dev.azure.com`). Set `namespace` to `<org>` or `<org>/<project>` to bound which paths the broker serves with that token:

```yaml
spec:
  integration:
    forges:
      - name: azure-devops
        provider: azure-devops
        namespace: my-org/my-project
        credentialsRef:
          name: azure-devops-forge-token
        identity: platform-agent@example.com
    repositories:
      - forge: azure-devops
        repository: my-org/my-project/gitops-fleet
        role: gitops
```

The optional `identity` field sets the account unique name (email) or ID that the token acts as when the token cannot read `connectionData`. Without a known identity, ownership checks on pull requests return `FORGE_IDENTITY_UNKNOWN`.

## Self-hosted Azure DevOps Server

For a self-hosted Azure DevOps Server instance, set `host` to the instance hostname (port 443, root path) and optionally set `caBundleRef` to a Secret holding the PEM CA certificate that signed the server's TLS certificate:

```yaml
spec:
  integration:
    forges:
      - name: ado-server
        provider: azure-devops
        host: ado.example.com
        namespace: DefaultCollection/platform
        credentialsRef:
          name: ado-server-token
        caBundleRef:
          name: ado-server-ca
          key: ca.crt
    repositories:
      - forge: ado-server
        repository: https://ado.example.com/DefaultCollection/platform/_git/gitops-fleet
        role: gitops
```

`caBundleRef` is refused when `host` is empty or `dev.azure.com`, because `dev.azure.com` presents certificates signed by public CAs.

## Reconciler pairing

Flux v2 (`GitRepository`, `Kustomization`, `HelmRelease`) and Argo CD (`Application`) work with Azure DevOps Repos without changes to `PlatformAgent`. Point your reconciler at the same Azure DevOps repository and branch declared in `spec.integration.repositories`. The agent pushes remediation commits to `platform-agent/*` branches and opens pull requests; once reviewed and completed, your reconciler applies the merged state to the cluster.
