---
title: ScheduleRunners fields
description: Every spec field of the ScheduleRunners custom resource, generated from the operator's Go API types.
sidebar:
  order: 15
---

<!-- BEGIN GENERATED: crd-fields-schedulerunners -->
<!-- Regenerate with: make docs-generate -- do not edit by hand. -->
<!-- prettier-ignore-start -->

Every field of the `ScheduleRunners` resource's `spec` and `status`, generated from the operator's Go API types. The standard Kubernetes `apiVersion`, `kind` and `metadata` are not listed. A field whose type comes from the Kubernetes API (`corev1`, `metav1`, `networkingv1`, `resource.Quantity`) names that type and is not expanded; the Kubernetes API reference describes it. The CRD leaves the inside of those types undescribed too, to stay small, so `kubectl explain` prints no text below such a field; run it on the built-in resource that uses the type instead (`kubectl explain pod.spec.volumes` for `corev1.Volume`). Paths read `parent.child`, with `[]` for each item of a list and `{}` for each value of a map. Each description is the opening paragraph of the field's documentation, plus its deprecation notice when it has one, and names other fields in their Go spelling (`MaxSessions` for `maxSessions`). To keep the CRD and Helm release record under Kubernetes' size limits, `kubectl explain schedulerunners.spec.<field>` (`schedulerunners.status.<field>` for a row of the Status table) prints a shortened, length-capped one-sentence summary plus the opening sentence of any deprecation notice rather than the full field documentation. The Constraints column lists the schema bounds on a field: allowed values, ranges, lengths and patterns. The API server also enforces CEL rules on these fields and on whole sections, which the column does not show; `kubectl get crd schedulerunners.kubeagents.x-k8s.io -o yaml` lists them under `x-kubernetes-validations`, each with the message the API server returns when a value breaks it. For what the fields do together, read the [ScheduleRunners CRD](/operator/schedulerunners-crd/) guide.

## Spec

| Field | Type | Required | Default | Constraints | Description |
| ----- | ---- | -------- | ------- | ----------- | ----------- |
| `usernames` | `[]string` | no |  | max items `32`; items min length `1`; items max length `253`; items pattern `^system:serviceaccount:[a-z0-9]([-a-z0-9]*[a-z0-9])?:[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` | Usernames are A2A gateway ServiceAccount usernames as the API server reports them, system:serviceaccount:&lt;namespace&gt;:&lt;agent&gt;-a2a-gateway: the cluster's active (oldest) PlatformAgent's, when it is here, while its A2A gateway Deployment and ServiceAccount are the agent's own and it isn't being deleted, else none. The operator writes them; nothing else writes this object (no aggregated role grants it). |

## Status

No fields.

<!-- prettier-ignore-end -->
<!-- END GENERATED: crd-fields-schedulerunners -->
