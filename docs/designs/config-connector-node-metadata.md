# Config Connector node metadata: what a read returns

**Status:** the rule below is in effect in kube-proxy, the broker's MCP relay and the broker's own
`kubectl`.

## Context

Config Connector manages GKE clusters and node pools as Kubernetes objects: `ContainerCluster` and
`ContainerNodePool` in the `container.cnrm.cloud.google.com` group. Both carry the node metadata
the customer sets on the cluster's nodes, at `spec.nodeConfig.metadata`, as a map of string to
string. We treat those values the way the GKE API path already treats the same field
(`gcloud container clusters describe` and the gke MCP cluster and node-pool tools): keys are
shown, values aren't.

This document is the one statement of the rule. Each read path that can return these objects
applies it, and points here rather than restating it.

## The rule

For a read of a `ContainerCluster` or `ContainerNodePool`, at any version:

- Each value under `spec.nodeConfig.metadata` becomes `[REDACTED]`. Every key stays, so an
  agent can still see which keys are set.
- Every annotation value becomes `[REDACTED]`, and every annotation key stays, except for the
  Config Connector settings listed below. Any annotation can hold a copy of the object, eg
  `kubectl.kubernetes.io/last-applied-configuration`, another deploy tool's record of what it
  applied, or Config Connector's own `cnrm.cloud.google.com/mutable-but-unreadable-fields`. The
  copy can be in a form (escaped, YAML, renamed fields) no check can be sure to spot, so the rule
  doesn't try.
- The kept settings are short identifiers or keywords Config Connector reads, under
  `cnrm.cloud.google.com/`: `project-id`, `folder-id`, `organization-id`, `deletion-policy`,
  `state-into-spec`, `management-conflict-prevention-policy`, `reconcile-interval-in-seconds` and
  `remove-default-node-pool`. Nothing else under that prefix is kept. The one other kept
  annotation is the API server's `k8s.io/initial-events-end` on a watch-list bookmark, which a
  client reads to know its initial list is complete, and only with the value `"true"`.
- An object that had something redacted gets the annotation key the Secret redaction uses,
  `kubeagents.x-k8s.io/redacted`, with a value naming the path:
  `"true (node metadata values are redacted by kube-proxy)"` or
  `"true (node metadata values are redacted by the credential proxy)"`.
- Nothing else in the object changes.

It covers every response that carries one of these objects: get, list, watch events, the `status`
subresource, a Table row's embedded object, and a delete's answer. A PartialObjectMetadata
response carries no spec, so only the annotation step applies.

Update and patch on these two kinds, and on their subresources, are refused, dry run or not.
A write answers with the stored object, and a JSON patch can copy a metadata value into a field
the rule keeps. The Secret redaction refuses the same two verbs for the same reason. Changes to
these objects go through the customer's GitOps repo, not through `kubectl`.

A Table of either kind may have only the API server's Name column and the CRDs' printer columns
(Age, Ready, Status, Status Age), none of which reads spec. A Table with any other column is
refused, so a printer column added to the CRD later can't carry a value in a cell. The broker's
paths read the printed table, so they also allow kubectl's `NAMESPACE` column (and, on the
broker's `kubectl`, the label columns), and each row's cells must sit under those columns, one
word each.

A reply the path can't read is refused, not passed through. That means a body that isn't JSON,
an object of some other kind, or a `spec`, `nodeConfig` or `metadata` of the wrong type. kube-proxy
answers with a 502 Status (a watch ends with an ERROR event), as its Secret redaction does.

The broker's `kubectl` can't redact every form a read takes, so on these two kinds it refuses
`describe`, output formats other than a table, `name`, `yaml`, `json` and (for `get`) `wide`,
watches, `--sort-by` on a field other than name, namespace or creation time, `wait --for=jsonpath`,
the verbosity flags `-v` and `--vmodule` (a verbose log prints each response whole), and arguments
it can't read. A read counts as one of these two kinds when a word in it that isn't a flag names
either kind, `gcp` or `all`, or when any word names their group, so a few reads of other objects
are refused too. It reads the arguments as kubectl's flag parser does, so the token after a flag that
takes a value is that flag's value. A help request passes, since kubectl then reads nothing. A raw
read of their collections, which the broker's raw path rule admits for Config Connector groups,
is parsed as JSON and redacted, and must name its kind. Output it can't read, or that
was cut short, is withheld: the command's output is replaced by a note.

The rule is a list of two kinds. It is not a walk of every custom resource, and other Config
Connector kinds pass unchanged.

## Where it applies

| Path             | Callers                                                             | Where                                                                                                                          |
| ---------------- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| kube-proxy       | `kubectl` in the shell sandbox and session pods                     | `k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go`, on unless `KUBE_PROXY_REDACT_SECRETS` is false (the operator sets it to true) |
| broker MCP relay | `get_k8s_resource` and `describe_k8s_resource` naming these kinds   | `agents/platform/scripts/config_connector_metadata.py`, hooked in the broker's MCP relay for every caller                      |
| broker `kubectl` | every caller of `/v1/exec`, a profile worker's `kubectl` among them | `agents/platform/scripts/config_connector_metadata.py`, hooked in the broker's exec route for every caller                     |

kube-proxy asks the API server for JSON on these resources, with no content encoding. The
caller keeps the view it asked for (a Table, PartialObjectMetadata or the object), always in its
JSON form. A custom resource is served as JSON anyway, and `kubectl` converts to YAML on its side. The redaction runs
before the response cache stores anything.
