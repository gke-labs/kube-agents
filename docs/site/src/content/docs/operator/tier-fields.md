---
title: Tier fields
description: Every spec and status field of the Tier custom resource, generated from the operator's Go API types.
sidebar:
  order: 8
---

<!-- BEGIN GENERATED: crd-fields-tier -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

Every field of the `Tier` resource's `spec` and `status`, generated from the operator's Go API types. The standard Kubernetes `apiVersion`, `kind` and `metadata` are not listed. A field whose type comes from the Kubernetes API (`corev1`, `metav1`, `networkingv1`, `resource.Quantity`) names that type and is not expanded; the Kubernetes API reference describes it. The CRD leaves the inside of those types undescribed too, to stay small, so `kubectl explain` prints no text below such a field; run it on the built-in resource that uses the type instead (`kubectl explain pod.spec.volumes` for `corev1.Volume`). Paths read `parent.child`, with `[]` for each item of a list and `{}` for each value of a map. Each description is the opening paragraph of the field's documentation, plus its deprecation notice when it has one, and names other fields in their Go spelling (`MaxSessions` for `maxSessions`). To keep the CRD and Helm release record under Kubernetes' size limits, `kubectl explain tier.spec.<field>` (`tier.status.<field>` for a row of the Status table) prints a shortened, length-capped one-sentence summary plus the opening sentence of any deprecation notice rather than the full field documentation. The Constraints column lists the schema bounds on a field: allowed values, ranges, lengths and patterns. The API server also enforces CEL rules on these fields and on whole sections, which the column does not show; `kubectl get crd tiers.kubeagents.x-k8s.io -o yaml` lists them under `x-kubernetes-validations`, each with the message the API server returns when a value breaks it. For what the fields do together, read the [Tier CRD](/operator/tier-crd/) guide.

## Spec

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `mode` | `string` | yes |  | one of `interactive`, `unattended` | Mode is whether people or triggers run at this tier: interactive gives the read tier's verbs and unattended the unattended tier's. It can't change once set: a grant already minted at the tier would gain or lose verbs with it. A tier that needs another mode is a new tier. (Deleting a tier and recreating it under the same name with another mode still re-scopes live grants, until GrantTTL ends them.) |
| `writeMode` | `string` | no | `propose` | one of `none`, `propose` | WriteMode is what a task at this tier may do with a change it finds: propose it (the default), or explain only (none). It has no effect yet: the VCS broker reads it in a later change. |
| `permissions` | `object` | no |  |  | Permissions is what the tier's tasks may do on a cluster, as rules the operator renders into a ClusterRole bundle and into a tier table. Absent, the tier keeps the install's default read policy. Phase one holds read rules only, and they can only narrow that policy. |
| `permissions.kubernetes` | `object` | yes |  |  | Kubernetes is the tier's Kubernetes permission set. Required: an empty permissions block would mean something other than an absent one. |
| `permissions.kubernetes.rules` | `[]object` | yes |  | min items `1`; max items `64` | Rules are the tier's RBAC rules, each read-only. A Secret can't be read through them, no rule may use a wildcard, and none may name a proxy, exec, attach or portforward subresource, or any subresource of a node. |
| `permissions.kubernetes.rules[].apiGroups` | `[]string` | yes |  | min items `1`; max items `16`; items max length `253` | APIGroups are the API groups the rule covers; "" is the core group. |
| `permissions.kubernetes.rules[].resources` | `[]string` | yes |  | min items `1`; max items `32`; items max length `253` | Resources are the resources the rule covers, with a subresource as resource/subresource (pods/log). |
| `permissions.kubernetes.rules[].resourceNames` | `[]string` | no |  | max items `32`; items max length `253` | ResourceNames, when set, holds the rule to the named objects. |
| `permissions.kubernetes.rules[].verbs` | `[]string` | yes |  | min items `1`; max items `3`; items one of `get`, `list`, `watch` | Verbs are the read verbs the rule allows. A tier has no write verb in phase one: a task proposes a change, it doesn't make it. |

## Status

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `observedGeneration` | `integer` | no |  |  | ObservedGeneration is the .metadata.generation the status was last computed from. |
| `conditions` | `[]metav1.Condition` | no |  |  | Conditions represent the latest available observations of the tier. |

<!-- prettier-ignore-end -->
<!-- END GENERATED: crd-fields-tier -->
