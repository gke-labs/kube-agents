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

- `members` lists the people of the team. Each is a backend and the person's id on it, the same form as a member of `spec.tiers.membership` ([Mapping people to a tier](/kube-agents/operator/tier-crd/#mapping-people-to-a-tier)) without the tier. A binding can't list the same backend and user twice. The API server compares the two texts as they are written, so it takes `Ana@example.com` and `ana@example.com` on `gchat` in one binding. A tier's membership compares the ids of `gchat` and `a2a-entra` without case, so there the two are one person. A person can be in more than one binding.
- `clusters` lists the clusters of the team. Each has a `name` (a DNS label), the `cluster` it stands for (`projectId`, `location` and `clusterName`) and its `namespaces`, each a DNS label.
- A binding can't list the `default`, `kube-system`, `kube-public` or `kube-node-lease` namespace: the API server refuses it.
- A binding can't list the install's own namespace. The API server takes such a binding, and the operator refuses it: the `TeamBindings` condition of the PlatformAgent is `False` with the reason `BindingsRefused`, and its message names the refused bindings, up to 100 of them ([`status`](/kube-agents/operator/platformagent-crd/#status)). Remove the namespace from the binding to clear the condition.

The operator looks for the `TeamBinding` kind once, at startup. If the CRD isn't installed, or the operator's ClusterRole predates the kind (the RBAC self-check reports the missing `teambindings` permissions), it reads no binding and writes no `TeamBindings` condition, and a `TeamBindings` condition from before stays as it was. Restart the operator after you apply the CRD and the current ClusterRole.

A `TeamBinding` has no status: the operator writes nothing to a binding. `spec`, `members` and `clusters` are each required: the API server refuses a binding that lacks one of them. [TeamBinding fields](/kube-agents/operator/teambinding-fields/) lists each field and its limits.

## Who may write one

On Kubernetes 1.30 or later, with the chart's `admissionPolicy.enabled` on (the default), an admission policy lets only a named principal create or change a `TeamBinding`. Name each one in the chart value `admissionPolicy.teamBindingPrincipals`, by its user name as the API server sees it.

```yaml
admissionPolicy:
  teamBindingPrincipals:
    - ana@example.com
    - system:serviceaccount:ci:deployer
```

`kubectl auth whoami` prints your user name. On GKE it is the email of a Google account or of a Google service account. For a ServiceAccount it is `system:serviceaccount:<namespace>:<name>`. A name must match exactly, letter case included.

On an install made with `install.sh` there is no values file. Put the same key on the `TF_VAR_extra_helm_values` line in `install.env`, as an HCL object, and run the installer again. [Operator settings](/kube-agents/install/quickstart-gke/#operator-settings) describes that line; there is one of it, so add this key to whatever it already carries.

```bash
TF_VAR_extra_helm_values='{admissionPolicy={teamBindingPrincipals=["ana@example.com"]}}'
```

The list is empty by default, and an empty list refuses each create and each change. A cluster admin's own write is refused too, unless the list names the admin.

The policy holds a direct write. An identity that can act as a named principal writes under that name: one with the `impersonate` verb on a named user, or one that can get a token of a named ServiceAccount or run a pod as it.

The policy does not hold a delete. A delete with foreground or orphan propagation (`kubectl delete --cascade=foreground`) still finishes only when a named principal removes the finalizer from the binding: the garbage collector's update is refused like each other update.

Where the policy does not render, each principal with a role for the kind can write a binding.

## Bindings from chart values

The chart renders one `TeamBinding` for each entry of the value `teamBindings`, in the install's namespace. An entry has a `name`, and the `members` and `clusters` of the spec above. Give an entry another name than a binding that you made by hand.

```yaml
admissionPolicy:
  teamBindingPrincipals:
    - ana@example.com
teamBindings:
  - name: checkout
    members:
      - backend: slack
        user: U0ABC123
    clusters:
      - name: prod
        cluster:
          projectId: your-project
          location: us-central1
          clusterName: prod-cluster
        namespaces:
          - checkout
```

On an install made with `install.sh`, set the two keys in two runs of the installer, for the reason that the paragraphs below give. First run it with the `TF_VAR_extra_helm_values` line of the section above, which has only `admissionPolicy.teamBindingPrincipals`. Then put both keys on the line, and run it again:

```bash
TF_VAR_extra_helm_values='{admissionPolicy={teamBindingPrincipals=["ana@example.com"]},teamBindings=[{name="checkout",members=[{backend="slack",user="U0ABC123"}],clusters=[{name="prod",cluster={projectId="your-project",location="us-central1",clusterName="prod-cluster"},namespaces=["checkout"]}]}]}'
```

The chart refuses to render with an entry while `admissionPolicy.teamBindingPrincipals` is empty, and the message names that value. It refuses also where the policy does not render.

Where the policy is in force, the API server checks each create and each change of a binding against the list that the policy in the cluster has at that time. So set the two keys in two steps: name the principals in one upgrade, and add the entries in the next one. A principal that the list does not name is refused, and the upgrade then fails at that binding.

With Helm 3.22 on an install whose policy has the empty list, one `helm upgrade` that brings the first name and an entry together fails at the binding with `UPGRADE FAILED: failed to create resource`. The policy keeps the empty list, and the same upgrade fails again. The two steps pass. The Terraform provider that `install.sh` uses and Helm 4 were not tested.

The list must name the principal that applies the chart. With `install.sh`, Terraform applies the chart with the Google credential of the installer run. That account can be another one than the account that `kubectl auth whoami` prints.

A binding from the values is an object of the Helm release: an entry that leaves the list, and an uninstall, delete it. Another chart version renders the same binding for the same entry.

The chart's values check holds each entry to the limits that this chart's CRD of the kind has, so a value outside them fails at the render. A user id that is only digits, as on `discord`, needs quotes.

A hand-run `helm upgrade` applies no CRDs. On an install from before the kind, apply `charts/kube-agents/crds/` first; without the kind, an upgrade with an entry fails on the unknown kind. The [upgrade modes](/kube-agents/install/upgrade/#upgrade-modes) say which `upgrade.sh` runs apply the CRDs for you.
