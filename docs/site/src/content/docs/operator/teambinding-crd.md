---
title: TeamBinding CRD
description: Custom resource listing the people of a team, and the team's namespaces on its clusters.
sidebar:
  order: 12
---

A `TeamBinding` lists the people of one team, and the team's namespaces on its clusters.

**Nothing reads a `TeamBinding` yet.** The kind and the rules the API server applies to it are installed, and no component of the install reads a binding: creating one changes no task.

A `TeamBinding` lives in the install's namespace:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: TeamBinding
metadata:
  name: payments
  namespace: kubeagents-system
spec:
  members:
    - backend: slack # gchat, slack, discord, a2a-google or a2a-entra
      user: U0ABC123 # an email on gchat and a2a-google, an object id on a2a-entra, a user id on slack and discord
  clusters:
    - name: prod
      cluster:
        projectId: your-project
        location: us-central1
        clusterName: prod-cluster
      namespaces:
        - payments
```

- `members` lists the people of the team. Each is a backend and the person's id on it, the same form as a member of `spec.tiers.membership` ([Mapping people to a tier](/kube-agents/operator/tier-crd/#mapping-people-to-a-tier)) without the tier. A binding can't list the same backend and user twice. The API server compares the two texts as they are written, so it takes `Ana@example.com` and `ana@example.com` on `gchat` in one binding. A tier's membership compares the ids of `gchat` and `a2a-entra` without case, so there the two are one person. A person can be in more than one binding.
- `clusters` lists the clusters of the team. Each has a `name` (a DNS label), the `cluster` it stands for (`projectId`, `location` and `clusterName`) and its `namespaces`, each a DNS label.
- A binding can't list the `default`, `kube-system`, `kube-public` or `kube-node-lease` namespace: the API server refuses it.

A `TeamBinding` has no status. `spec`, `members` and `clusters` are each required: the API server refuses a binding that lacks one of them. [TeamBinding fields](/kube-agents/operator/teambinding-fields/) lists each field and its limits.
