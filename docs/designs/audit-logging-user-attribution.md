# Design: Audit Logging and User Attribution for kube-agents

**Status:** Draft for review

**Priority:** P0 — addresses external concern (Waze #2) and the internal "Audit log all agents"
objective

---

## TL;DR

Kubernetes and Cloud audit logs identify the agent ServiceAccount, but that identity alone does
not identify the human who requested an action. kube-agents can close most of that gap by adding
the authenticated requester and trace or session ID to telemetry records it already produces.

The current runtime enriches Hermes spans with the Google Chat sender and session. This change
wires the Platform Agent Deployment to the GKE Managed OpenTelemetry endpoint, adds stable agent
resource attributes, documents the correlation contract, and provides a reference Kubernetes
audit policy. LLM-request attribution and cluster-object annotations remain runtime follow-ups.

---

## 1. Problem

An investigation should be able to connect these identities:

| Boundary                     | Identity available at that boundary       |
| ---------------------------- | ----------------------------------------- |
| Human to Platform Agent      | Authenticated chat sender                 |
| Platform Agent to Kubernetes | Kubernetes ServiceAccount                 |
| Platform Agent to Cloud APIs | Google service account                    |
| Platform Agent to LiteLLM    | Agent or workload identity, but not human |

Chat history cannot be the only join:

- Messages can age out, spaces can be deleted, and retention differs by platform.
- A chat message does not inherently carry the trace ID of the work it initiated.
- Kubernetes and Cloud audit entries name the workload identity, not the chat sender.

### Goals

- Provide durable, queryable records for agent traces and Kubernetes API mutations.
- Carry an authenticated requester identifier through the records where the runtime can do so
  reliably.
- Correlate records using trace and Hermes session IDs.
- Reuse Managed OpenTelemetry, Cloud Logging, LiteLLM, and Kubernetes audit infrastructure.

### Non-goals

- Cryptographic non-repudiation of the human identity.
- Per-action authorization or policy enforcement.
- Treating a model-generated field as trusted identity.
- Claiming that an object annotation alone attributes every update or deletion.

---

## 2. Existing Components

| Component                            | Current behavior                                                                                                                                                   |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Managed OpenTelemetry for GKE**    | Provides an in-cluster OTLP endpoint and exports accepted signals to Google Cloud Observability                                                                    |
| **Hermes OTel and session plugins**  | Add `hermes.sender.id`, `user.id`, and `session.id` to spans using authenticated gateway session metadata                                                          |
| **LiteLLM proxy**                    | Receives agent LLM calls and exports telemetry, but requester fields are a follow-up                                                                               |
| **Dedicated agent ServiceAccount**   | Gives Kubernetes audit entries a stable workload actor                                                                                                             |
| **Chat and tool audit records**      | Append structured records to the profile's `logs/audit.jsonl`, which the fluent-bit sidecar tails as JSON and streams to its stdout for the platform logging agent |
| **Kubernetes API-server audit logs** | Record the requesting ServiceAccount, verb, target resource, and timestamp independently of workload metadata                                                      |

The expensive storage and query pipelines already exist. The remaining work is to use consistent
identity and correlation fields at each boundary.

---

## 3. Attribution Contract

| Plane                       | Carrier                                                                                               | Status            |
| --------------------------- | ----------------------------------------------------------------------------------------------------- | ----------------- |
| **Agent traces**            | `hermes.sender.id=<email>`, `user.id=<platform>:<user>`, and `session.id=<Hermes session>` span attrs | Implemented       |
| **Kubernetes actions**      | API audit record naming the agent ServiceAccount                                                      | Implemented       |
| **LLM calls**               | OpenAI `user` and `metadata.requested_by`                                                             | Runtime follow-up |
| **Created cluster objects** | `attribution.kubeagents.x-k8s.io/requested-by` and optional `request-id` annotations                  | Runtime follow-up |

The operator also adds process-level resource identity:

```text
service.name=<agent-name>-gateway
service.namespace=<namespace>
k8s.namespace.name=<namespace>
kubeagents.agent_type=platform
kubeagents.agent_name=<agent-name>
```

Object identity must use an annotation rather than a label. The current requester identifier is
an email address, and `@` is not valid in a Kubernetes label value. An annotation accepts the
identity without lossy encoding and makes clear that this is correlation metadata, not a selector
or authorization input.

### Object attribution keys

One scheme covers two questions about a Kubernetes object that an agent pull request or the agent
runtime writes: did kube-agents write or change it, and which person asked for that. The table holds
the keys of the scheme, and each annotation key in it uses the prefix
`attribution.kubeagents.x-k8s.io/`. In the table, the submit step is
`submit_suggestion.py submit`, the deterministic code that records and publishes the change of an
agent pull request.

| Key                                            | Carrier    | Value                      | Set on                                                                                                                                 | Set by              | State             |
| ---------------------------------------------- | ---------- | -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ------------------- | ----------------- |
| `app.kubernetes.io/created-by`                 | label      | `kube-agents`              | A new object in an agent pull request whose manifest has no `app.kubernetes.io/created-by` label                                       | The submit step     | Implemented       |
| `attribution.kubeagents.x-k8s.io/assisted-by`  | annotation | `kube-agents`              | An existing object that an agent pull request edits, and a new object that already names another creator or that cannot take the label | The submit step     | Implemented       |
| `attribution.kubeagents.x-k8s.io/requested-by` | annotation | The requester identity     | Objects created through trusted runtime paths                                                                                          | The trusted runtime | Runtime follow-up |
| `attribution.kubeagents.x-k8s.io/request-id`   | annotation | The OpenTelemetry trace ID | Objects created through trusted runtime paths, when a trace exists                                                                     | The trusted runtime | Runtime follow-up |

The two `kube-agents` keys record a fact about the change, not about a person, so the submit step
writes them and the model does not. The step writes them only in top-level `metadata`. It
never writes them in `spec.selector`, in a pod template, or in a `volumeClaimTemplates` entry,
because a change there either fails against an immutable field or starts a rollout. It keeps an
`app.kubernetes.io/created-by` label that another tool already set, and adds the annotation instead.
An object whose label already says `kube-agents` gets no annotation when a later change edits it.
A follow-up round of an open pull request diffs against the previous round's head, because the copy
holds the proposal's branch alone, so without that rule an object the first round created would carry
both keys.
Config Connector copies an object's `metadata.labels` to the Google Cloud resource it manages. A
Cloud label key cannot hold `.` or `/`, and some Config Connector controllers send the key without
removing it, so the Cloud API rejects the change
([k8s-config-connector issue 15439](https://github.com/GoogleCloudPlatform/k8s-config-connector/issues/15439)).
A Config Connector object (`*.cnrm.cloud.google.com`) therefore gets only the annotation.
`KUBEAGENTS_GITOPS_ATTRIBUTION=false` in the PlatformAgent's `spec.deployment.env` turns both keys
off for the install; the operator forwards it to the shell sandbox, where the submit step runs.

The fleet audit's `no-pdb` fix is the one other writer. It commits its PodDisruptionBudget without
the submit step, so its recipe generator writes the label itself, and the broker, which re-runs the
generator to verify the file byte for byte, reads from the file whether the label is there. Edit
recipes cannot carry the keys, because an edit recipe may not change labels or annotations. Pull
requests that change no plain Kubernetes manifest carry none either: Helm templates, `values.yaml`,
kustomization files, the patch files a kustomization file lists, files the YAML editor refuses in
the change or in their base version (anchors, aliases, tags, flow-style metadata),
and the reverts and configuration pull requests the agent commits without the submit step.

The prefix is outside the protected metadata prefixes of the pull-request risk classifier
(`kube-agents/` and `kubeagents.`). An edit to a protected key is a high-risk finding. The
classifier's `ATTRIBUTION_ANNOTATION` entry allows the `assisted-by` key with the value
`kube-agents` together, in top-level `metadata` only and on any kind, so an attributed edit keeps
the risk level of the edit itself. The same key in a pod template is still an unallowlisted field
change. `requested-by` and `request-id` are in the classifier's protected exact keys, so a pull
request that writes either of them stays a high-risk finding, as it was under the old
`kubeagents.x-k8s.io/` prefix.

`requested-by` and `request-id` stay reserved until the trusted runtime sets them. They identify a
person, so the [trust model](#4-trust-and-security-model) applies: the model never writes them, and
the submit step does not write them either, because nothing it receives authenticates the requester.

The `kubeagents.x-k8s.io/created-by-backend` and `created-by-subject` annotations on a user
AgentSchedule are a separate mechanism. They record who created the schedule through the schedule
tool, in a pseudonymous form, and an admission policy lets only the operator write them. They
stay under the protected prefix because that admission policy, not this scheme, is what makes them
trustworthy.

### Correlation

- Start from a person: filter spans by `hermes.sender.id`, then follow the trace and session IDs.
- Start from a Kubernetes mutation: inspect the audit entry for the agent ServiceAccount, then
  correlate by time and target object. When present, the object's requester and request-ID
  annotations narrow the join.
- Start from a chat log: use its `session_id` to find spans with the same `session.id`.
- Start from an LLM call after the follow-up lands: use `requested_by` or its trace ID.

The [operational runbook](https://kubeagents.dev/reference/attribution/) contains
concrete queries.

---

## 4. Trust and Security Model

- **Workload actor:** The Kubernetes API server generates the audit entry. A workload-supplied
  annotation cannot change the ServiceAccount recorded by the API server.
- **Human requester:** The gateway/runtime asserts the requester from authenticated ingress
  metadata. The model must not supply or rewrite this value.
- **Object annotation:** This is supporting evidence only. It can be changed, might not exist on
  updates, and can disappear with the object. It must not be used for authorization.
- **Audit-log isolation:** Server-generated records are tamper-resistant only if the agent cannot
  modify their sink or retention. The standard provisioning grants read-only log access. Higher
  assurance deployments should export an immutable copy to a separate security project.
- **Data minimization:** Emails, prompts, outputs, chat messages, and tool inputs can be sensitive.
  Apply least-privilege access and retention, and scrub secrets before export. The reference audit
  policy records only metadata for arbitrary mutations so Secret bodies are not captured.
- **Dedicated identity:** Each Platform Agent uses a dedicated ServiceAccount rather than the
  namespace's `default` ServiceAccount.

---

## 5. Delivery Plan

| Step                             | Work                                                                                              | State             |
| -------------------------------- | ------------------------------------------------------------------------------------------------- | ----------------- |
| **Session and trace identity**   | Persist authenticated session metadata and attach the fixed identity allowlist to Hermes spans    | Implemented       |
| **Agent telemetry export**       | Set OTLP endpoint, protocol, service name, namespace, and agent resource attributes               | This change       |
| **Server-side action ledger**    | Document GKE behavior and provide a reference audit policy for self-managed clusters              | This change       |
| **LLM requester fields**         | Set `user` and `metadata.requested_by` deterministically on LiteLLM requests                      | Runtime follow-up |
| **Agent attribution keys**       | Stamp `created-by` or `assisted-by` on objects in agent pull requests, at the submit step         | Implemented       |
| **Cluster object annotations**   | Stamp `requested-by` and `request-id` on objects created through trusted runtime paths            | Runtime follow-up |
| **End-to-end correlation tests** | Verify a chat request, trace, LLM record, and Kubernetes mutation can be joined in a test cluster | Follow-up         |

---

## 6. Stronger Guarantees

If gateway-asserted attribution is insufficient for compliance or policy decisions, add one or
more of these controls:

- An admission component that stamps immutable request metadata from authenticated context.
- Signed requester assertions verified before a tool or API call executes.
- A request record written by deterministic gateway code and protected from agent mutation.
- A cross-project log sink with retention lock and access controlled by the security team.

These controls are intentionally outside the first version, but the trace and session join keys
remain useful if they are added later.
