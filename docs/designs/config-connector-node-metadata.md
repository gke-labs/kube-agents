# Config Connector node metadata: what a read returns

**Status:** the rule below is in effect for every kind in the table, in kube-proxy, the broker's MCP
relay and the broker's own `kubectl`.

## Context

Config Connector manages Google Cloud resources as Kubernetes objects. Several of its kinds carry
the metadata the customer sets on Compute Engine VMs, startup scripts included: GKE clusters and
node pools (`ContainerCluster` and `ContainerNodePool`, at `spec.nodeConfig.metadata`), VM
instances and templates, Dataproc clusters, Notebooks and TPU VMs, among others. We treat those
values the way the GKE API path already treats the node metadata field (`gcloud container clusters
describe` and the gke MCP cluster and node-pool tools): keys are shown, values aren't.

This document is the one statement of the rule. Each read path applies it to the kinds listed for
it under "Where it applies", and points here rather than restating it.

## The rule

For a read of one of the kinds below, at any version:

- Each metadata value at the kind's paths becomes `[REDACTED]`. A path holds one of four shapes:
  - a map of key to value (`spec.nodeConfig.metadata`): every key stays;
  - a list of key/value pairs (`ComputeInstance`'s `spec.metadata`): every `key` stays. A pair
    with any field other than `key` and `value` is refused;
  - a script (`spec.metadataStartupScript`): the whole string becomes `[REDACTED]`;
  - a list of scripts (`HypercomputeClusterCluster`'s Slurm prolog and epilog scripts): each item
    becomes `[REDACTED]`. An item that isn't a string is refused.
- A path step marked `[]` is each item of a list. A null item at such a step is skipped.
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
  `"true (VM metadata values are redacted by kube-proxy)"` or
  `"true (VM metadata values are redacted by the credential proxy)"`.
- Nothing else in the object changes.

| Kind                                | Group                                       | Paths                                                                                                                                                                                                                                                  |
| ----------------------------------- | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ContainerCluster`                  | `container.cnrm.cloud.google.com`           | `spec.nodeConfig.metadata`                                                                                                                                                                                                                             |
| `ContainerNodePool`                 | `container.cnrm.cloud.google.com`           | `spec.nodeConfig.metadata`                                                                                                                                                                                                                             |
| `ComputeInstance`                   | `compute.cnrm.cloud.google.com`             | `spec.metadata` (pairs), `spec.metadataStartupScript` (script)                                                                                                                                                                                         |
| `ComputeInstanceTemplate`           | `compute.cnrm.cloud.google.com`             | `spec.metadata` (pairs), `spec.metadataStartupScript` (script)                                                                                                                                                                                         |
| `ComputeProjectMetadata`            | `compute.cnrm.cloud.google.com`             | `spec.metadata`                                                                                                                                                                                                                                        |
| `ComputeInstanceSetting`            | `compute.cnrm.cloud.google.com`             | `spec.metadata.items`                                                                                                                                                                                                                                  |
| `ComputePerInstanceConfig`          | `compute.cnrm.cloud.google.com`             | `spec.preservedState.metadata`                                                                                                                                                                                                                         |
| `ComputeRegionPerInstanceConfig`    | `compute.cnrm.cloud.google.com`             | `spec.preservedState.metadata`                                                                                                                                                                                                                         |
| `DataprocCluster`                   | `dataproc.cnrm.cloud.google.com`            | `spec.config.gceClusterConfig.metadata`                                                                                                                                                                                                                |
| `DataprocWorkflowTemplate`          | `dataproc.cnrm.cloud.google.com`            | `spec.placement.managedCluster.config.gceClusterConfig.metadata`                                                                                                                                                                                       |
| `NotebookInstance`                  | `notebooks.cnrm.cloud.google.com`           | `spec.metadata`                                                                                                                                                                                                                                        |
| `NotebookInstanceV2`                | `notebooks.cnrm.cloud.google.com`           | `spec.gceSetup.metadata`                                                                                                                                                                                                                               |
| `NotebooksRuntime`                  | `notebooks.cnrm.cloud.google.com`           | `spec.virtualMachine.virtualMachineConfig.metadata`                                                                                                                                                                                                    |
| `TPUVirtualMachine`                 | `tpu.cnrm.cloud.google.com`                 | `spec.metadata`                                                                                                                                                                                                                                        |
| `TPUQueuedResource`                 | `tpu.cnrm.cloud.google.com`                 | `spec.tpu.nodeSpec[].node.metadata`                                                                                                                                                                                                                    |
| `VMMigrationMigratingVM`            | `vmmigration.cnrm.cloud.google.com`         | `spec.computeEngineTargetDefaults.metadata`, `status.observedState.recentCloneJobs[].computeEngineTargetDetails.metadata`, `status.observedState.recentCutoverJobs[].computeEngineTargetDetails.metadata`                                              |
| `HypercomputeClusterCluster`        | `hypercomputecluster.cnrm.cloud.google.com` | `spec.orchestrator.slurm.loginNodes.startupScript` (script), `spec.orchestrator.slurm.nodeSets[].computeInstance.startupScript` (script), `spec.orchestrator.slurm.prologBashScripts` (scripts), `spec.orchestrator.slurm.epilogBashScripts` (scripts) |
| `AIPlatformNotebookRuntimeTemplate` | `aiplatform.cnrm.cloud.google.com`          | `spec.softwareConfig.postStartupScriptConfig.postStartupScript` (script)                                                                                                                                                                               |

A path not marked otherwise is a map.

It covers every response that carries one of these objects: get, list, watch events, the `status`
subresource, a Table row's embedded object, and a delete's answer. A PartialObjectMetadata
response carries no spec, so only the annotation step applies.

Update and patch on these kinds, and on their subresources, are refused, dry run or not. A write
answers with the stored object, and a JSON patch can copy a metadata value into a field the rule
keeps. The Secret redaction refuses the same two verbs for the same reason. Changes to these
objects go through the customer's GitOps repo, not through `kubectl`.

A Table of these kinds may have only the API server's Name column and the CRDs' printer columns
(Age, Ready, Status, Status Age), none of which reads spec. A Table with any other column is
refused, so a printer column added to the CRD later can't carry a value in a cell. Each row may
have no more cells than the Table has columns. The broker's paths read the printed table, so they
also allow kubectl's `NAMESPACE` column (and, on the broker's `kubectl`, the label columns after the
printer columns, in the order the read asked for them), and each row's cells must sit under those
columns, one word each.

kube-proxy reads a response of these kinds whole, up to the 16 MiB its Secret redaction allows.
A larger list page is answered with a 502, so a reader with very large objects pages with a
smaller `--chunk-size`.

A reply the path can't read is refused, not passed through. That means a body that isn't JSON,
an object of some other kind, or any step on a metadata path of the wrong type. kube-proxy
answers with a 502 Status (a watch ends with an ERROR event), as its Secret redaction does.

The broker's `kubectl` can't redact every form a read takes, so on these kinds it refuses
`describe`, output formats other than a table, `name`, `yaml`, `json` and (for `get`) `wide`,
watches, `--sort-by` on a field other than name, namespace or creation time, `wait --for=jsonpath`,
the verbosity flags `-v` and `--vmodule` (a verbose log prints each response whole), and arguments
it can't read. It reads the arguments as kubectl's flag parser does, so the token after a flag that
takes a value is that flag's value, not a resource word. A read counts as one of the kinds when a
resource word in it names one of them, `gcp` or `all`, or when it reads from a file (`-f`, `-k`).
Every word left after the flags is read as a resource word, an object's name too, so a read of
another resource whose name is one of the kinds' words counts as well.
A help request passes, since kubectl then reads nothing. A raw read of their collections, which the
broker's raw path rule admits for Config Connector groups, is parsed as JSON and redacted, and must
name its kind. The JSON or YAML output of any other `get` or `wait` that names one of the kinds' API
groups is redacted the same way, and the JSON of a watch that only names a group (a watch on the kinds
is refused) is read one object at a time. Output it can't
read, or that was cut short, is withheld: the command's output is replaced by a note. For a read
that only names a group, the note says so, since that output may hold none of the kinds.

Both broker paths also decide by the kinds' API groups. A word that carries one of those groups,
or a raw path in one, counts as one of the kinds unless it names another kind of that group in the
same review (the record below lists them, with their short names), so the other kinds read as
before. On the MCP relay, an error answering a call that names only those other kinds (the API
server's not found or forbidden message) passes too; other errors in a reply that names a group
are withheld. **A kind that a newer Config Connector adds to one of these groups is refused, in the forms
above, when a read names it with its group, until the review is run again and the record lists
it.** An object of an unknown kind in one of the groups is withheld (refused, on the MCP relay) for
the same reason. A bare word is matched against the word list only, so a short name a newer release
adds to a kind of the table is caught by the output check for JSON and YAML, and by the re-run
review for the other forms.

The rule is a list of kinds.

### How the list was made

The list comes from a review of every CRD in Config Connector at commit
`b434036a95bbce0315e51e2e5ea4c27acd8f94e4`. Every field at any depth of a served version whose name
is `metadata`, ends in `metadata`, starts with `metadataFrom`, contains `startup`, has `script` as a
word of its name (`prologBashScripts`, not `description`), or is `instanceTemplate` or
`gceClusterConfig` was a candidate. Each was judged. The ones that hold VM metadata, or scripts a
kind's VMs run as part of the VM's own setup, are the table above. The others are in
`k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json`, each with a note saying why,
and kube-proxy's tests hold the table to that file.

Scripts in other products' objects were seen and are out: an OS Config policy's scripts, a Batch
job step's script and a Cloud Build step's script are workload or configuration definitions that
those services run, not VM instance metadata.

To review a newer Config Connector, run `hack/kcc-instance-metadata-sweep.py` on a checkout of it
with `--check` against that file. It prints each candidate the record doesn't account for, each
other kind of the table's groups the record doesn't list, each path of the table whose CRD schema
isn't the shape the table gives it, and each kind of the table whose CRD gives it a name the
broker's word list doesn't derive. The broker's tables
(`agents/platform/scripts/config_connector_metadata.py`) are held to the same record by its tests.

Re-run `hack/kcc-instance-metadata-sweep.py --check` against the latest Config Connector release
monthly, and on any Config Connector bump. Customers' Config Connector versions move without us, and
a bare short name a newer release adds is only caught by this re-run outside JSON and YAML output.
`.github/workflows/kcc-instance-metadata-sweep.yml` does the monthly re-run
(`scripts/kcc_sweep_latest_release.py`). It is red, and opens or updates one tracking issue, when the
release has something the record doesn't account for. A release can lag the commit the record was
taken from, and a line that only says the release lacks a kind the record has fails nothing. The
job reads releases only, since a kind on Config Connector's main branch reaches no customer until a
release ships it.

## Where it applies

| Path             | Callers                                                             | Kinds                   | Where                                                                                                                          |
| ---------------- | ------------------------------------------------------------------- | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| kube-proxy       | `kubectl` in the shell sandbox and session pods                     | every kind in the table | `k8s-api-proxy/pkg/k8sapiproxy/nodemetadata.go`, on unless `KUBE_PROXY_REDACT_SECRETS` is false (the operator sets it to true) |
| broker MCP relay | `get_k8s_resource` and `describe_k8s_resource` naming these kinds   | every kind in the table | `agents/platform/scripts/config_connector_metadata.py`, hooked in the broker's MCP relay for every caller                      |
| broker `kubectl` | every caller of `/v1/exec`, a profile worker's `kubectl` among them | every kind in the table | `agents/platform/scripts/config_connector_metadata.py`, hooked in the broker's exec route for every caller                     |

kube-proxy asks the API server for JSON on these resources, with no content encoding. The
caller keeps the view it asked for (a Table, PartialObjectMetadata or the object), always in its
JSON form. A custom resource is served as JSON anyway, and `kubectl` converts to YAML on its side. The redaction runs
before the response cache stores anything.
