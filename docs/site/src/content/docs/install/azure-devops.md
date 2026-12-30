---
title: Azure DevOps as the GitOps forge
description: Connect Azure DevOps Services repositories to kube-agents using Microsoft Entra bearer tokens in a Secret, with report-store audit ledgers.
---

`kube-agents` supports Azure DevOps Repos on Azure DevOps Services (`dev.azure.com`) through the `azure-devops` provider. The credential broker holds the Microsoft Entra bearer token in a Kubernetes Secret in the agent's namespace so agent pods never read the raw credential.

On-premises Azure DevOps Server does not accept Microsoft Entra bearer tokens; self-hosted Server instances are not usable until Personal Access Token Basic authentication is added.

## Behaviour on Azure DevOps

Audit ledgers route to the install's report store rather than Azure Boards work items. Fleet audits post summaries to chat and open remediation pull requests against your Azure DevOps GitOps repository. Pull requests carry no broker-managed labels; the agent identifies its own pull requests by its branch prefix (`platform-agent/`) and body marker.

Repositories use three-segment paths (`<org>/<project>/<repo>`). You can also paste an HTTPS clone or web URL containing `/_git/` (`https://dev.azure.com/<org>/<project>/_git/<repo>`) and the operator normalizes it to `<org>/<project>/<repo>`.

## Prerequisites

Create the GitOps repository in Azure DevOps with a default branch and at least one commit. Confirm that branch policies allow the Entra identity to create branches under `platform-agent/*` and open pull requests against the default branch.

Mint a Microsoft Entra bearer token for the Azure DevOps resource scope `499b84ac-1321-427f-aa17-267ca6975798/.default` (for example with `az account get-access-token --resource 499b84ac-1321-427f-aa17-267ca6975798`). Grant the token's Entra identity Contributor access on the target repository so it can push branches and open pull requests. The broker presents the token as `Authorization: Bearer` to the Azure DevOps REST API and via `authtype=Bearer` to git. For a dedicated read-only context repository credential, mint a second Entra bearer token for an identity with Reader access on that repository.

Store the token in a Kubernetes Secret in the `PlatformAgent` namespace under the key `token`. Optionally store the read-only token under `read-token` in the same Secret:

```bash
kubectl create secret generic azure-devops-forge-token \
  --namespace kubeagents-system \
  --from-literal=token='<YOUR_ENTRA_BEARER_TOKEN>' \
  --from-literal=read-token='<OPTIONAL_READ_ONLY_ENTRA_BEARER_TOKEN>'
```

**Token lifetime and rotation.** Microsoft Entra access tokens have a default lifetime of 60 to 90 minutes, and `credential-proxy` does not refresh them. Once a token expires, API and git calls fail with HTTP 401 until the Secret is updated. Run an external refresher (such as a Kubernetes CronJob or External Secrets Operator) to mint a new token and update the `token` (and `read-token`, if set) keys in the Secret before expiry. The broker reads the mounted Secret file on each call, so updating the Secret rotates the credential without restarting the pod once kubelet syncs the volume.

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

## Reconciler pairing

Flux v2 (`GitRepository`, `Kustomization`, `HelmRelease`) and Argo CD (`Application`) work with Azure DevOps Repos without changes to `PlatformAgent`. Point your reconciler at the same Azure DevOps repository and branch declared in `spec.integration.repositories`. The agent pushes remediation commits to `platform-agent/*` branches and opens pull requests; once reviewed and completed, your reconciler applies the merged state to the cluster.
