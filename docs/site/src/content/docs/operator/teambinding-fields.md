---
title: TeamBinding fields
description: Every spec field of the TeamBinding custom resource, generated from the operator's Go API types.
sidebar:
  order: 13
---

<!-- BEGIN GENERATED: crd-fields-teambinding -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

Every field of the `TeamBinding` resource's `spec` and `status`, generated from the operator's Go API types. The standard Kubernetes `apiVersion`, `kind` and `metadata` are not listed. A field whose type comes from the Kubernetes API (`corev1`, `metav1`, `networkingv1`, `resource.Quantity`) names that type and is not expanded; the Kubernetes API reference describes it. The CRD leaves the inside of those types undescribed too, to stay small, so `kubectl explain` prints no text below such a field; run it on the built-in resource that uses the type instead (`kubectl explain pod.spec.volumes` for `corev1.Volume`). Paths read `parent.child`, with `[]` for each item of a list and `{}` for each value of a map. Each description is the opening paragraph of the field's documentation, plus its deprecation notice when it has one, and names other fields in their Go spelling (`MaxSessions` for `maxSessions`). To keep the CRD and Helm release record under Kubernetes' size limits, `kubectl explain teambinding.spec.<field>` (`teambinding.status.<field>` for a row of the Status table) prints a shortened, length-capped one-sentence summary plus the opening sentence of any deprecation notice rather than the full field documentation. The Constraints column lists the schema bounds on a field: allowed values, ranges, lengths and patterns. The API server also enforces CEL rules on these fields and on whole sections, which the column does not show; `kubectl get crd teambindings.kubeagents.x-k8s.io -o yaml` lists them under `x-kubernetes-validations`, each with the message the API server returns when a value breaks it. For what the fields do together, read the [TeamBinding CRD](/operator/teambinding-crd/) guide.

## Spec

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `members` | `[]object` | yes |  | min items `1`; max items `200` | Members lists the people of the team, in the form of spec.tiers.membership of a PlatformAgent without the tier: a backend and the person's id on it. A person can be in more than one binding. |
| `members[].backend` | `string` | yes |  | one of `gchat`, `slack`, `teams`, `discord`, `a2a-google`, `a2a-entra` | Backend is the surface the person writes from: one whose requester is one verified person, as for a tier member. The a2a door's eval class isn't one: its callers name themselves under a shared token; its Google and Entra sign-in classes are. |
| `members[].user` | `string` | yes |  | min length `1`; max length `128`; pattern `^[^,=\s\v\x85\p{Z}]+$` | User is the person's id on that backend, as for a tier member: their email on Google Chat and on a2a-google, their Entra object id on a2a-entra and on Microsoft Teams, their user id on Slack or Discord. |
| `clusters` | `[]object` | yes |  | min items `1`; max items `8` | Clusters lists the clusters of the team, each with the namespaces of the team on it. |
| `clusters[].name` | `string` | yes |  | min length `1`; max length `63`; pattern `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` | Name is a name for the cluster in this binding, a DNS label. |
| `clusters[].cluster` | `object` | yes |  |  | Cluster identifies the GKE cluster. |
| `clusters[].cluster.projectId` | `string` | yes |  | pattern `^[a-z0-9][a-z0-9-]*$`; max length `63` | ProjectID is the project the cluster lives in. |
| `clusters[].cluster.location` | `string` | yes |  | pattern `^[a-z0-9][a-z0-9-]*$`; max length `63` | Location is the cluster's region or zone. |
| `clusters[].cluster.clusterName` | `string` | yes |  | pattern `^[a-z0-9][a-z0-9-]*$`; max length `63` | ClusterName is the GKE cluster's name. |
| `clusters[].namespaces` | `[]string` | yes |  | min items `1`; max items `32`; items min length `1`; items max length `63`; items pattern `^[a-z0-9]([-a-z0-9]*[a-z0-9])?$` | Namespaces lists the namespaces of the team on this cluster. |

## Status

No fields.

<!-- prettier-ignore-end -->
<!-- END GENERATED: crd-fields-teambinding -->
