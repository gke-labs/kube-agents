---
title: TeamBinding CRD
description: Custom resource listing the people of a team, and the team's namespaces on its clusters.
sidebar:
  order: 12
---

A `TeamBinding` lists the people of one team, and the team's namespaces on its clusters.

**A `TeamBinding` changes no task yet.** The operator reads the bindings and reports one that it refuses. No other component of the install reads a binding.

The operator reports on the bindings in the namespace of a PlatformAgent, the install's namespace. A binding in another namespace has no effect. Put a binding in the install's namespace:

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

- `members` lists the people of the team, 1 to 200 of them. Each is a backend and the person's id on it, the same form as a member of `spec.tiers.membership` ([Mapping people to a tier](/kube-agents/operator/tier-crd/#mapping-people-to-a-tier)) without the tier. A binding can't list the same backend and user twice; a person can be in more than one binding.
- `clusters` lists 1 to 8 clusters. Each has a `name` (a DNS label), the `cluster` it stands for (`projectId`, `location` and `clusterName`) and its `namespaces`, 1 to 32 DNS labels.
- A binding can't list the `default`, `kube-system`, `kube-public` or `kube-node-lease` namespace: the API server refuses it.
- A binding can't list the install's own namespace. The API server takes such a binding, and the operator refuses it: the `TeamBindings` condition of the PlatformAgent is `False` with the reason `BindingsRefused`, and its message names the refused bindings, up to 100 of them ([`status`](/kube-agents/operator/platformagent-crd/#status)). Remove the namespace from the binding to clear the condition.

The operator looks for the `TeamBinding` kind once, at startup. If the CRD isn't installed, or the operator's ClusterRole predates the kind (the RBAC self-check reports the missing `teambindings` permissions), it reads no binding and writes no `TeamBindings` condition, and a `TeamBindings` condition from before stays as it was. Restart the operator after you apply the CRD and the current ClusterRole.

A `TeamBinding` has no status: the operator writes nothing to a binding. `spec`, `members` and `clusters` are each required: the API server refuses a binding that lacks one of them. [TeamBinding fields](/kube-agents/operator/teambinding-fields/) lists each field and its limits.
