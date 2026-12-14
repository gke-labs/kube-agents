# kube-agents Drift Detection

> **STATUS — design of record; partially implemented.** Two pieces exist: [`terraform/modules/drift-pubsub`](../../terraform/modules/drift-pubsub/) provisions the sink (and one more in each project the install's scope lists, routed into the same topic), topic, and subscription, and [`k8s-operator/cmd/drift-detector`](../../k8s-operator/cmd/drift-detector/) pulls that subscription, parses the audit records, and classifies each one by principal, forwarding only successful changes made by a person to declarative state — calls that changed nothing (a failure, or a subresource such as `exec`) are dropped and counted. It then joins `managedFields` off the live object, routing each record to the cluster it names: readers come from the pod's own credentials and from the cluster profiles the Platform Agent scaffolds, so one detector can enrich records from several clusters, in whichever project a profile names. The subscription carries whatever the install's sinks export, so a record naming a cluster it holds no reader for is still forwarded unenriched and counted `unreachable`, and the shutdown report names those clusters; when no readable Cluster Agent profile names that cluster it is outside the install's scope, and the record is logged and held rather than injected. What survives is posted to the core-agent daemon as a `gitops-drift` inject — off unless `--daemon-url` is set, and off by default. The daemon routes that kind to its own chat alert and its own triage card, which asks the drifted cluster's agent whether the live state or the declared state should win; that is where the pipeline below takes over. A record that reached the detector late goes to a digest instead (see the paragraph under the diagram). The detector ships in the agent images and the credential proxy's entrypoint starts it, but only on an install that has set `spec.harness.driftDetector.enabled` on its `PlatformAgent`; absent that, it is present and not running. The Terraform module is a precondition for it to work rather than a second start gate: enabled without a subscription to read, the detector comes up and retries a pull that cannot succeed until its first-pull deadline (ten minutes) passes, then exits and is restarted, logging the entrypoint's ALERT after the third exit, and the pod stays Ready throughout. The pipeline this design plugs into — session, agent, chat, approval, GitOps PR — does ship, and is described in [`agents/platform/docs/session_management.md`](../../agents/platform/docs/session_management.md). Treat everything below as the reference design, not as shipped behaviour.

**Drift** = a cluster's live state no longer matches what Git (the GitOps source of truth) says it should be, usually from out-of-band `kubectl`/`gcloud`/console changes during an incident. It matters because it silently breaks **reliability** (hotfixes vanish on next sync), **disaster recovery** (rebuild-from-Git no longer reproduces prod), **security/compliance** (guardrails removed invisibly, running state no longer provably matches approved state), and **fleet consistency**.

Most shops disable auto-heal (reverting a live hotfix mid-incident is dangerous), so someone has to notice each change, judge whether it's safe, and reconcile it manually. That's the gap, and the opportunity.

```mermaid
%%{init: {'flowchart': {'curve': 'basis', 'nodeSpacing': 50, 'rankSpacing': 60}}}%%
flowchart LR
    subgraph STEP1["① drift lands"]
        direction LR
        G1["📄 <b>Git</b><br/>desired"] -->|sync| L1["☸️ <b>Live</b><br/>desired + hotfix"]
        OOB["🧑‍💻 <b>Out-of-band hotfix</b><br/>kubectl · gcloud · console"] -.->|drift| L1
    end
    subgraph STEP2["② next GitOps sync"]
        direction LR
        G2["📄 <b>Git</b><br/>desired"] -->|re-applies desired| L2["☸️ <b>Live</b><br/>hotfix wiped 💨"]
    end
    STEP1 --> STEP2

    classDef plain fill:#475569,stroke:#334155,color:#fff;
    classDef oob fill:#14B8A6,stroke:#0F766E,stroke-width:3px,color:#fff;
    classDef gone fill:#F43F5E,stroke:#BE123C,stroke-width:3px,color:#fff;
    class G1,L1,G2 plain;
    class OOB oob;
    class L2 gone;
```

## The two jobs hiding in "drift detection"

- **Job A: compute the diff** (what's out of sync). Commoditized, mechanical. ArgoCD does it; so does `kubectl diff`, `managedFields`, audit logs. No need to reinvent this; lean on existing procedural code.
- **Job B: judge the diff** (security loosening, forgotten hotfix, or benign controller noise? revert or codify?). ArgoCD does none of this. This is the ambiguous, higher-value work, and where we go beyond ArgoCD.

## How we compute the diff (Job A)

Tool-agnostic, two signals that cover each other:

- **`managedFields`:** every object records which _manager_ owns each field. A field owned by `kubectl`/a console session instead of the GitOps controller is an out-of-band change. This is the field-level "what drifted," read straight off the live object (no GitOps tool required). _Attribution quality depends on Server-Side Apply being in use; where it isn't, we lean on audit logs._
- **Audit logs:** the mutating-call record, with the actual **principal, verb, object, and timestamp**. This is the "who did it, when, from where" that `managedFields` can't give you. Kubernetes audit is not served by the Kubernetes API: on GKE these are Cloud Audit Logs (`log_id("cloudaudit.googleapis.com/activity")`, `protoPayload.serviceName="k8s.io"`), read through a logging sink → Pub/Sub → subscriber. The GCP requirements (a sink, a topic, a subscription, `roles/pubsub.subscriber`) live here, in this signal, not in the `managedFields` one; [`terraform/modules/drift-pubsub`](../../terraform/modules/drift-pubsub/README.md) provisions them, and [`terraform/examples/full-install`](../../terraform/examples/full-install/README.md#drift-audit-log-ingress) composes the module behind `enable_drift_pubsub`, default off.

The subscriber is `k8s-operator/cmd/drift-detector`, a Go sibling of the event watcher, rather than a route on the `agentplugins/pubsub-platform` adapter that already pulls Pub/Sub for the stockout investigator. Reusing the adapter looked like the cheaper option and is not: its filter expressions support only `==` and `!=` on a dot-path, while classifying a principal needs prefix, suffix, substring and exact matching, and the adapter is a gateway singleton with no route to per-cluster credentials that the `managedFields` join needs. The argument in full, with what the Go path costs instead, is on [#911](https://github.com/gke-labs/kube-agents/issues/911).

Detection can be **event-driven** (a resource informer or an audit-log subscription fires the moment a change lands) or a **periodic sweep**. Together, `managedFields` says _what fields a non-GitOps actor owns_ and audit logs say _who changed them and when_, giving a complete, attributed diff.

**Where the desired value comes from: Git.** `managedFields` says which fields a non-GitOps manager owns; it does not keep the value those fields held before the change, and neither does the live object. To show a diff or propose a revert, the agent reads the desired manifest out of the GitOps repository — the same copy `submit-suggestion` takes to write the PR, so this is an existing path and not a new dependency.

The MVP takes **no dependency on any GitOps tool**. This baseline works on every cluster and covers resources no tool manages. Argo/Flux is an optional enrichment we add later (see _Future enhancements_), never a prerequisite. **No GitOps tool is not the same as no Git:** Argo and Flux are what we do without; the repository is still the source of desired state. Three cases fall outside that:

- **Rendered manifests.** Where the repo goes through Kustomize or Helm, the file in Git is not the applied object, so the comparison needs a render step first. This is the drift-from-Git long tail the Argo/Flux enrichment covers.
- **Resources not in Git at all.** There is no desired state to revert to, so the only sound proposals are **codify** or **delete** — never revert. Codifying says whether the manifest keeps the change or undoes it. Deleting brings the cluster in line with Git, which declares nothing, but no pull request can delete an object Git never held, so the triage names it in an unlettered manual-step bullet with the command a person runs. It is never a lettered option or the recommendation, because chat renders every lettered option as an `apply` button. The Cluster Agent that writes the triage has no repository to check (reading the desired manifest is the pull-request path's step, above), so it reads the absence off the live object: no GitOps field manager, no tracking label or annotation (the `gke-load-bearing-change` skill lists them), and only a person's `kubectl-*` subcommands as field managers. That is a heuristic over what the tools leave, not a dependency on any of them. A marker a person's `kubectl apply` or `helm install` also leaves, or a field manager it does not recognise, is ambiguous and keeps the revert beside the other options, and a deleted object carries nothing to read, so its absence of markers settles nothing and the revert stays.
- **No repository registered with the install.** The agent can't open a pull request at all, so the triage explains the change and proposes nothing until a repository is registered.

## How we judge the diff (Job B)

This is the agent's job, and where the value is. The attributed diff, plus its context (namespace and data sensitivity, whether an incident is active, a matching change ticket, related resources, policy), goes to the agent, which decides:

- **Benign controller noise / expected mutation:** ignore it (the noise filtering that keeps drift usable).
- **Forgotten hotfix that's actually correct:** propose **codifying** it into Git rather than reverting.
- **Security loosening or accidental change:** propose **reverting** to the desired state.

The decision lands as a `gitops-drift` inject into the existing pipeline: session, chat, human approval, then GitOps PR. Same downstream path as every other signal, and nothing touches production without approval.

## Where it fits the pipeline

Drift is **just another signal source.** The Drift Detector is a new ingestion adapter that emits a `gitops-drift` inject; everything downstream (session, agent, chat, approval, GitOps PR) is the pipeline we already run.

```mermaid
%%{init: {'flowchart': {'curve': 'linear', 'nodeSpacing': 60, 'rankSpacing': 60}}}%%
flowchart TB
    subgraph SOURCES["📡 Signal Sources"]
        direction LR
        CLUSTER["☸️<br/><b>GKE Cluster</b><br/>Warning events"]
        DRIFT["🌀<br/><b>Live state + audit log</b><br/>Out-of-band changes"]
        CLUSTER ~~~ DRIFT
    end

    subgraph INGEST["🔌 Ingestion · one adapter per source"]
        direction LR
        WATCH["👀<br/><b>Event Watcher</b><br/>Filters noise, dedups"]
        DDET["🧭<br/><b>Drift Detector</b><br/>Informers + audit log sink<br/>→ managedFields check"]
        WATCH ~~~ DDET
    end

    SESS["🗂️<br/><b>Session Manager</b><br/>One session per incident"]
    GW["🚪<br/><b>Agent Gateway</b>"]
    DIAG["🔍<br/><b>Diagnose / Judge prompt</b><br/>Root cause · revert-or-codify"]
    CHAT["💬<br/><b>Chat</b><br/>Slack / Google Chat"]
    HUMAN["👍<br/><b>Engineer</b><br/>Approves"]
    FIX["🛠️<br/><b>Fix prompt</b><br/>Open GitOps PR"]

    CLUSTER -->|warning events| WATCH
    DRIFT -->|change + attribution| DDET

    WATCH -->|inject · kind: k8s-event| SESS
    DDET -->|inject · kind: gitops-drift| SESS

    SESS --> GW
    GW -->|① diagnose / judge| DIAG
    DIAG -->|post triage| CHAT
    CHAT --> HUMAN
    HUMAN -->|approval| GW
    GW -->|② fix| FIX
    FIX -->|ready-to-merge PR| CHAT

    classDef source fill:#475569,stroke:#334155,color:#fff;
    classDef drift fill:#14B8A6,stroke:#0F766E,stroke-width:3px,color:#fff;
    classDef ingest fill:#8B5CF6,stroke:#6D28D9,color:#fff;
    classDef sess fill:#A855F7,stroke:#7E22CE,color:#fff;
    classDef gw fill:#EC4899,stroke:#BE185D,color:#fff;
    classDef agent fill:#F43F5E,stroke:#BE123C,color:#fff;
    classDef chat fill:#06B6D4,stroke:#0E7490,color:#fff;
    classDef human fill:#10B981,stroke:#047857,color:#fff;
    classDef fix fill:#F59E0B,stroke:#B45309,color:#fff;

    class CLUSTER source;
    class DRIFT,DDET drift;
    class WATCH ingest;
    class SESS sess;
    class GW gw;
    class DIAG agent;
    class CHAT chat;
    class HUMAN human;
    class FIX fix;
```

> **Legend:** teal (thick border) = the only new pieces drift adds, a source and its adapter. Everything else already ships today.

One exception to one session per incident: a record that reached the detector late (it queued while
no detector was pulling, or waited over 30 minutes) is backlog. It goes to `POST /v1/drift-backlog`
with no session, and the daemon posts one digest per burst instead of a card each. An install's own
Helm apply runs under the installer's account and arrives as exactly such a burst. A late `kubectl`
write to anything but a kube-agents CRD, and the late rows of a principal with fewer than three in
the burst, are still carded. An
upgrade's writes reach the detector it is about to replace while that detector is pulling, so they
are not late; the detector sends a write to its own release's objects (its two namespaces, the
cluster-scoped RBAC and admission objects named after it, and objects that carry its Helm
annotations) by a client other than `kubectl`, and a write to a kube-agents CRD, to the same route.
The daemon digests the release writes only while their principal has a Helm upgrade under way,
from Helm's create of its release record Secret to its first update of it, and cards them
otherwise. The detector's README, "The
backlog", has both rules and their cost.

## Choosing CUJs: the test

Take _"detect an admin patched a LoadBalancer to a public IP and auto-revert it."_ **Not enough:** ArgoCD self-heal reverts it, Gatekeeper/Kyverno _block it at admission_, and it's a crisp rule with an obvious fix (zero judgment); auto-reverting also fights our PR-behind-approval posture.

**The test:** a CUJ earns its place only when the answer needs context a static rule can't hold (data sensitivity, incident state, who/why, combinatorial risk) and the right fix isn't just "revert to Git." Every MVP CUJ below clears that bar.

## Where we start: MVP CUJs

| CUJ                                      | The drift                                                                                       | Agent does                                                                                     | Why it beats Argo/Gatekeeper                                                                                        |
| ---------------------------------------- | ----------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| **1. Security loosening** _(flagship)_   | NetworkPolicy deleted, Service opened to a public IP, or `securityContext` loosened out-of-band | Names the actor, weighs the security impact, recommends **revert or codify** as a PR           | Self-heal reverts blindly (bad if it was an emergency fix); with it off, just `OutOfSync`, no actor and no judgment |
| **2. Emergency hotfix**                  | Mid-incident, someone bumps a limit/replica/timeout directly on the cluster                     | Correlates with the active incident, judges it sound, PRs it to **codify into Git**            | Self-heal reverts the fix and re-triggers the incident, with no concept of "good drift"                             |
| **3. Noise-filtered triage** _(enabler)_ | 40 things "drift," mostly benign controller churn                                               | Filters controller noise via `managedFields`, reports the real human changes in plain language | Argo dumps `OutOfSync: 40` with no actor and no filter, so you drown                                                |
| **4. Unwritten-norm exposure**           | Service in a `data-classification: pii` namespace goes public, **no policy rule forbids it**    | Reasons from data sensitivity + firewall rules, flags high-severity, PRs it back to internal   | No rule fires for Gatekeeper; self-heal reverts with no severity or reasoning                                       |

## Future enhancements

Once the MVP CUJs land:

- **Argo/Flux enrichment:** where the customer runs it, consume its OutOfSync status (skip recomputing the diff) and use its rendered desired state for the drift-from-Git long tail. An adapter that degrades gracefully where absent, never a prerequisite.
- **Cross-domain blast radius:** correlate multiple related drifts (public IP + bypassed NetworkPolicy + loosened `securityContext`) into one exposure finding.
- **Composed privilege escalation:** RBAC that's fine alone but escalates in combination with an existing binding.
