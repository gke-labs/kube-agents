# Inbound Alert Webhook

- **Author:** @Fuxiao-Gao
- **Date:** 2026-11-26
- **Status:** proposal for decision. Part of #2002 (epic #1994).
- **Companions:** [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §3, the trigger ingress that this design submits on; [`spec-chatops-gateway.md`](spec-chatops-gateway.md), the Teams inbound receiver and the contract of an ingress that takes a turn; [`spec-profiles-dispatch.md`](spec-profiles-dispatch.md), the `Unattended` tier; [`autoops-architecture.md`](../../agents/platform/docs/autoops-architecture.md), the five contracts of the alert path.

## 1. Purpose and scope

The end-state workflow model names alerts that arrive over Pub/Sub or an HTTP webhook as an event trigger ([`04-workflow-model.md`](../architecture/04-workflow-model.md)). Its text on how a trigger fires is older than the trigger ingress, and this design uses the ingress. An alert that starts outside the cluster reaches the agent in two ways today. A person uses the Slack message shortcut "Ask about this" on the alert message. Or the alert arrives on a Pub/Sub subscription, and the Pub/Sub platform plugin turns it into a turn or a board task on the Hermes side ([§2](#2-what-exists-today)).

This design adds one receiver that takes alert notices from Prometheus Alertmanager, Grafana Alerting, Cloud Monitoring, Datadog monitors and a generic JSON sender. The receiver normalizes each notice, makes one incident key, and starts one read-only triage for each incident. It takes the notices from a Pub/Sub subscription first, and over HTTP in a later step.

In scope: the receiver, one adapter for each format, the normalized alert, the incident key, the authentication of a sender, and the mapping to the session model.

Out of scope:

- A read of the source ([§10](#10-the-border-with-the-read-path)).
- An answer to the source. Nothing acknowledges or closes the alert in the sender's system.
- A fix. The triage run is read-only.

The work starts on the Pub/Sub path that exists: the runs of its alert routes get the read-only tier, and the alert text gets the wrapper for untrusted text. Later steps add the result in a chat thread, the follow-up and the resolution on the same conversation, and then the receiver with its HTTP inlet ([§8](#8-order-of-the-work)).

## 2. What exists today

Facts of `main` on the date above. The later sections refer to these and do not repeat the numbers.

- **A Pub/Sub alert ingress exists on the Hermes side.** The `pubsub-platform` AgentPlugin (`agentplugins/pubsub-platform`, off by default) pulls from Pub/Sub subscriptions through the credential broker's Pub/Sub relay, so its Pod holds no Google credential. A route is one subscription with a filter, a threshold, dedup fields with a window of 24 hours by default, a profile, a dispatch form (a turn in the gateway, or a board task for a profile) and a delivery target. A message that passes becomes a turn or a board task, with a prompt from a template. The stockout investigator is its first-party user. The path has no rule for a resolved notice, no grouping of different alerts on one workload, and no tier for the run. Its adapter puts each value of the payload into the prompt in one data block, in the wrapper for untrusted text ([§9](#9-security)), after the fixed text of the route's template (`files/platforms/pubsub/adapter.py`); a later layer was not checked. [`platform-as-profile-inventory.md`](platform-as-profile-inventory.md) lists it as a Hermes-only path with no equivalent on the bus.
- **The trigger ingress is built.** An unattended source asks the gateway for a task on `a2a.trigger.<source>.submit` (`a2a/gateway/trigger_ingress.go`, [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §3). The auth callout binds the source to a ServiceAccount. An event source names its trigger `<source>/<kind>` and its run `<source>/<kind>/<token>`. The gateway admits only the kinds in `A2A_TRIGGER_EVENT_KINDS`, which is empty by default. Each kind has a cap of 30 runs an hour; the cap is one value in the gateway's code, and no install setting changes it. The run has the `unattended` tier.
- **An event key is answered for as long as its record lives.** Each event run has its own conversation, `trigger:<key>`. A submission with a key that already ran gets the task of that run, in each state of the run, also a failed one. The record lives until it had no activity for the session time to live (`A2A_SESSION_TTL`, 7 days by default). A repeat is not activity. So the record is gone 7 days after the last activity of the run, and the next notice with that key starts a second run.
- **No event source uses the ingress.** Its code says "No event source has that grant yet". The Kubernetes event watcher and the drift detector still post to the Session KV server (`agents/platform/scripts/session_kv_server.py`, `/sessions` and `/sessions/{id}/inject`) with one shared bearer token. Their move to the ingress is #6572, and its plan moves the triage gating with each watcher.
- **The incident state lives in the Session KV server.** The fold of related events on a workload, the follow-up into the alert's thread, the note when an incident goes quiet, the severity gate, the daily quotas and the ledger are there, and they have the shape of Kubernetes events. The ingress has no follow-up path and no resolution path.
- **A trigger run's result does not reach chat.** The gateway records the delivery that a submission asks for and delivers nothing. The result is on the task and on its conversation. [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4 is the design of that delivery.
- **The `cluster` profile does not take unattended work.** The profile is off by default. Its default `allowedTiers` is `read`, and an unattended task needs a Job runner for its profile. [`scheduling-on-profiles.md`](scheduling-on-profiles.md) plans the addition in its order of work.
- **One public endpoint exists, and the admin owns its Ingress.** The Teams inbound receiver is its own pod behind an Ingress that the install admin makes ([`spec-chatops-gateway.md`](spec-chatops-gateway.md)). Each other way in needs no public endpoint: Slack uses Socket Mode, and Google Chat and the drift detector pull from Pub/Sub subscriptions (`terraform/modules/chat-pubsub`, `terraform/modules/drift-pubsub`). The gateway's inject door and the A2A door are dev and eval doors with a ClusterIP Service.

## 3. The senders

What each sender gives, from the vendor's public documentation on the date above. The names are the vendor's own.

| Sender                                                             | One request holds                          | The name of one episode (`dedupeId`)                              | State                                                                                                                     | Authentication that the sender can add                                                                                                     | Where the alert is                                        |
| ------------------------------------------------------------------ | ------------------------------------------ | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------- |
| Alertmanager, `webhook_config` (payload `version` 4)               | One group, with a list `alerts[]`          | `groupKey`, with the episode that the receiver counts             | `status`: `firing`, `resolved`                                                                                            | Basic authentication, an `Authorization` header, a client certificate. No signature of the body.                                           | `groupLabels`, `commonLabels`                             |
| Grafana Alerting, webhook contact point                            | One group, with a list `alerts[]`          | `orgId` and `groupKey`, with the episode that the receiver counts | `status`: `firing`, `resolved`                                                                                            | Basic authentication, an `Authorization` header, a client certificate, and an HMAC-SHA256 signature of the body with an optional timestamp | `groupLabels`, `commonLabels`                             |
| Cloud Monitoring, webhook channel and Pub/Sub channel (schema 1.2) | One incident                               | `incident.incident_id`                                            | `incident.state`: `open`, `closed`                                                                                        | Webhook: basic authentication, or a token in the query string. Pub/Sub: the IAM policy of the topic.                                       | `incident.resource.labels`, `incident.scoping_project_id` |
| Datadog monitor, Webhooks integration                              | One notice for each group of a multi alert | `$ALERT_CYCLE_KEY`                                                | `$ALERT_TRANSITION`: `Triggered`, `Warn`, `No Data`, their `Re-` forms and `Renotify` are firing; `Recovered` is resolved | Basic authentication in the URL, a custom header, an OAuth 2.0 bearer token. No signature of the body.                                     | `$TAGS`, `$HOSTNAME`                                      |
| Generic JSON                                                       | One alert                                  | The sender sets `dedupeId`                                        | The sender sets `state`                                                                                                   | A custom header or an `Authorization` header                                                                                               | The sender sets `target`                                  |

Notes for the adapters:

- **Lists.** An Alertmanager or Grafana notice is one group. The group is the incident, so the notice gives one record. `target` comes from the labels that each alert of the group has (`commonLabels`). The sender can cut the list (`max_alerts`, "Max Alerts") and then gives the count of the cut alerts in `truncatedAlerts`.
- **A group key is not an episode.** `groupKey` names the group for as long as the route exists, and a group can resolve and fire again. The key of a run must name one episode ([§5](#5-the-incident-key)), so the receiver counts the episodes of a group: an episode starts with the first firing notice of the group and ends with the notice whose `status` is `resolved`. `incident.incident_id` and `$ALERT_CYCLE_KEY` name one episode by themselves.
- **The Datadog payload is a template that the user writes.** The adapter ships one template that names the variables above, with `$ALERT_ID` as `source.monitorId`, `$INCIDENT_PUBLIC_ID` as `source.incidentId` and `$LINK` as `source.url`. The install admin pastes it into the webhook's payload field.
- **The generic format is the normalized alert of [§4](#4-the-normalized-alert).** A sender that can write its own payload sends that form directly.
- **Resolved notices.** Alertmanager and Grafana send them by default. Datadog sends a recovery notice. Cloud Monitoring sends a closed notice for a policy made with the API, and for a policy made in the console only when the user turns it on.
- **Repeats.** Alertmanager and Grafana repeat a group after an interval (4 hours by default). Cloud Monitoring and Datadog repeat only when the user sets a re-notify interval.
- **Retries.** Datadog stops a request after 15 seconds and tries again up to 5 times, only after a `5XX` answer or an error of its own. The pages of the other three give no retry rule.
- **Cloud Monitoring webhooks reach public endpoints only.** Its documentation names the Pub/Sub channel as the way to an endpoint that is not public.
- **Not stated by the vendors.** The pages of Alertmanager, Grafana and Cloud Monitoring do not say in words that the identifier above is the same in the resolved notice. The recorded payloads of [§12](#12-fixture-and-eval) hold that for each adapter.

Sources: [Alertmanager configuration](https://prometheus.io/docs/alerting/latest/configuration/), [Grafana webhook contact point](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/), [Cloud Monitoring notification channels](https://docs.cloud.google.com/monitoring/support/notification-options), [Datadog Webhooks integration](https://docs.datadoghq.com/integrations/webhooks/), [Datadog IP ranges](https://docs.datadoghq.com/api/latest/ip-ranges/).

## 4. The normalized alert

Each adapter turns one notice into one record of this form.

```json
{
  "schema": "kube-agents.alert/v1",
  "sender": "datadog-prod",
  "format": "datadog",
  "state": "firing",
  "dedupeId": "<the sender's name of one episode of the incident>",
  "title": "...",
  "summary": "...",
  "severity": "critical",
  "startsAt": "2026-11-26T10:00:00Z",
  "labels": { "team": "payments" },
  "target": {
    "project": "",
    "location": "",
    "cluster": "",
    "namespace": "",
    "workload": "",
    "pod": ""
  },
  "source": {
    "site": "datadoghq.com",
    "monitorId": "",
    "incidentId": "",
    "url": ""
  }
}
```

- `sender` is the configured name of the sender, a DNS-1123 label of 40 characters at most. It comes from the request path and the secret that the request passed, never from the payload. On the Pub/Sub path it comes from the subscription that the message arrived on (decided in proposal 3 of [§13](#13-open-questions)).
- `state` is `firing` or `resolved`. Each other state of a sender (a warning, a re-notify, no data) maps to one of the two in the adapter's table.
- `severity` is `critical`, `warning`, `info` or `unknown`.
- `target` names where the alert is. The adapter reads it from the label names that the sender's configuration gives.
- `source` holds the identifiers that a later read of the source needs. Its names are shared with the read path ([§10](#10-the-border-with-the-read-path)).
- Each text field has a length limit, and the label map has a limit on its count. The adapter removes control characters. A field over its limit is cut and marked as cut. The task text and the record together must fit the ingress limit of 16384 characters for a prompt.

## 5. The incident key

The acceptance rule of #2002 is that a burst of related alerts gives one session. The failure to avoid is on record: with a key for each pod, a fault on N pods became N incidents ([`agent-harness-bottlenecks.md`](agent-harness-bottlenecks.md)). The key has two levels.

1. **One episode of the sender's incident.** The run's key is `alert-webhook/<sender>/<token>`. The token is a digest of the sender name and `dedupeId`. Each repeat notice of the same episode has the same key, and the gateway answers it with the task of the first run. An incident that resolves and fires again is a new episode with a new key.
2. **The workload fold.** Two incidents of one sender system can name the same workload, for example one alert for each pod of a Deployment. The receiver keeps, in memory, the workloads for which it started a run in the last `foldSeconds` (default 3600, the default of the Session KV server's workload fold). A firing notice whose `target` names such a workload (cluster, namespace, workload) starts no new run. A `target` with a pod and no workload folds on the pod name without its generated suffix. A critical alert folds only into a run that a critical alert started, as on the event path.

A sender can also group at its own side (the `group_by` of an Alertmanager route, the group of a Datadog multi alert). The fold is for the senders that do not.

### The state of the receiver

This part is about the receiver of step 4. The plugin keeps its dedup keys in a registry file today. In step 1 the rules of this section go into the plugin's adapter, with that file as the state (decided in proposal 4 of [§13](#13-open-questions)).

The receiver keeps four things in memory, each for one sender: the open episode of each group (for Alertmanager and Grafana), the keys that it submitted with their tasks, the fold memory, and the queue of [§6](#limits-and-answers). The reply of the ingress holds a task and does not say if the run is new, so the receiver needs its own list of keys to tell a start from a repeat.

The receiver runs as one replica, and a restart empties the state. The cost has a bound: the next notice of an open group starts one more triage, a workload can get one more triage, and the held notices are lost. A durable state is a later option ([§13](#13-open-questions)).

### Limits

- **The fold can hide a second fault.** A different fault on the same workload in the fold time starts no run, and before step 3 nothing adds it to the first triage. `foldSeconds: 0` turns the fold off for a sender.
- **A long episode gets one triage in about a week.** While the record of the key lives ([§2](#2-what-exists-today)), a repeat notice starts no second run. After the record is gone, the next repeat notice starts one.
- **A failed first run stays the answer.** A repeat notice of an episode whose run failed gets that failed task. The receiver cannot ask for the state of a run, because the status subject of the ingress serves schedules only.
- **The sender's grouping decides what one incident is.** While one alert of an Alertmanager or Grafana group fires, the group is one episode. Each later alert of that group, also a critical one, starts no run. A route that groups by the workload's labels keeps one incident to one workload.
- **A storm has two bounds:** the cap of the sender's kind, and `maxRunsPerDay` of the sender (default 100), which the receiver counts. The cap of a kind alone is 720 runs a day, and a failover of the gateway fills its bucket again. [§6](#limits-and-answers) says what happens to a notice over a bound.
- **An optional settle time** (`settleSeconds`, default 0) holds a firing notice before the submit, and a resolved notice for the same key in that time cancels it. The default is 0 because the sender's own rule already has a pending time. Set it for a sender that flaps.

## 6. The door

This section describes the receiver, which is step 4 and step 5 of [§8](#8-order-of-the-work). In steps 1 to 3 the Pub/Sub platform plugin is the door: its adapter pulls, and a route of the plugin is one sender.

### Where the receiver runs

The receiver is its own Deployment, `alert-receiver`, with its own ServiceAccount, as the Teams inbound receiver is its own pod. Its one grant on the bus is the trigger source `alert-webhook`: publish on `a2a.trigger.alert-webhook.submit`, and subscribe on its own reply subjects. It gets no grant on the status and stop subjects, which serve schedules only. It holds no cluster credential. For the Pub/Sub inlet it needs a way to pull, and that way is an open proposal ([§13](#13-open-questions)): it pulls through the credential broker's Pub/Sub relay, as the Pub/Sub platform plugin does, so that it holds no cloud credential, and the broker gets the receiver as one more caller. The other way is one cloud grant of its own, subscriber on its subscription, as the drift detector has. It parses text from outside the install, so it does not share a pod with the credential proxy, which holds credentials, or with the gateway, which mints grants.

The operator renders the receiver, its identity map entry, and one `A2A_TRIGGER_EVENT_KINDS` entry `alert-webhook/<sender>` for each configured sender. So each sender has its own rate cap, and one loud sender cannot use the budget of another.

Each sender's configuration lists the clusters that the sender can name, each with its project and its location. The receiver does not read the install's resolved scope for them: the operator fills the `<name>-resolved-scope` ConfigMap only for a scope with a folder, an organization, a Shared VPC host or a metrics scope.

A proposal for the configuration, beside the other inbound integrations of the `PlatformAgent`:

```yaml
spec:
  integration:
    alertWebhook:
      enabled: true
      senders:
        - name: datadog-prod # a DNS-1123 label of 40 characters at most: the trigger kind, and the request path of the HTTP inlet
          format: datadog # alertmanager | grafana | cloud-monitoring | datadog | generic
          auth:
            method: header # bearer | basic | header | query | hmac | pubsub
            header: X-Alert-Token
            secretRef: { name: alert-webhook-datadog-prod, key: token }
          site: datadoghq.com
          targetLabels:
            {
              cluster: kube_cluster_name,
              namespace: kube_namespace,
              workload: kube_deployment,
            }
          clusters: # the clusters that this sender can name
            - { project: my-project, location: us-central1, name: prod-1 }
          maxRunsPerDay: 100
          foldSeconds: 3600
          settleSeconds: 0
```

### How a sender reaches it

The receiver has two inlets, and the code after the inlet is the same for both.

- **Pub/Sub pull:** the receiver pulls from a subscription through the broker's Pub/Sub relay. One message holds one notice in the sender's format.
- **HTTP (step 5):** `POST /v1/alerts/<sender>` on a ClusterIP Service. The operator renders no Ingress and no LoadBalancer.

| Option                                                       | What it is                                                                                                              | Cost                                                                                                                                                         |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A. HTTP inlet only, the operator publishes it                | The operator renders an external HTTPS endpoint                                                                         | The operator would open a public endpoint by itself, which no part of the install does today. Each install gets it, also those with only in-cluster senders. |
| B. Pub/Sub inlet only                                        | Each sender publishes to a topic                                                                                        | Only Cloud Monitoring publishes to Pub/Sub by itself. Each other sender needs a bridge.                                                                      |
| C. Both inlets, the operator publishes neither (recommended) | A subscription, and a ClusterIP Service for the HTTP inlet. The install admin decides how a sender reaches the Service. | Two inlets to test. A SaaS sender needs a relay or an Ingress of the customer.                                                                               |

The recommendation is C, with the Pub/Sub inlet first. The product already takes alerts from Pub/Sub, and a sender whose alerts reach a topic needs nothing public. For the HTTP inlet the form is that of the Teams inbound receiver: the operator renders the pod, and the admin owns the Ingress. Each sender gets the shortest path that it can use:

- **Cloud Monitoring:** a Pub/Sub notification channel and the pull inlet. Nothing is public.
- **A SaaS sender behind a relay** (Datadog, Grafana Cloud): the customer runs a relay outside the cluster that takes the vendor's notice and publishes it to the topic. The cluster has no inbound path. Open proposal: a relay can also publish the normalized alert of [§4](#4-the-normalized-alert), and such a sender needs no adapter of its own.
- **A sender in the cluster or in the VPC** (Alertmanager, a self-hosted Grafana): the HTTP inlet on the ClusterIP Service, or on an internal load balancer that the admin adds. Nothing is public.
- **A SaaS sender with no relay:** the sender can only call a public HTTPS URL. The customer publishes the receiver's Service through its own Gateway or Ingress, with TLS. The receiver still authenticates each request. The admin can also allow only the vendor's published source addresses.

A customer with no public endpoint has these two ways for a SaaS sender, the relay or its own Ingress, and there is no third way.

The falsifier of the order: if most installs turn out to have senders in the cluster and no topic, the HTTP inlet is the one that most installs need first.

### How the receiver authenticates a sender

The trigger ingress has a rule of its own, and the contract of [`spec-chatops-gateway.md`](spec-chatops-gateway.md) is for an ingress that takes a turn. The receiver still applies the first condition of that contract by choice: something that the receiver authenticated names the sender, never the message. The request path selects the configured sender, and the request must pass that sender's method:

- `bearer`, `basic` or `header`: a secret value that the sender adds to each request. The receiver compares it in constant time. Two values can be valid at the same time, so a rotation needs no gap.
- `query`: the same secret as a query parameter. It is for the webhook channel of Cloud Monitoring, which can send basic authentication or a query token and nothing else. The receiver does not log the query string, but an Ingress or a load balancer in front of it records the full URL in its access log, so the secret is in that log. Prefer `basic` for that channel; `query` is for a setup that cannot use it.
- `hmac`: an HMAC-SHA256 signature of the body with a timestamp. The receiver requires the timestamp and accepts it inside a window of 5 minutes. A replay inside the window is accepted, and the key rule bounds it. Of the four vendors only Grafana can send this method. Use it where the sender has it.
- `pubsub`: the IAM policy of the topic. Only the configured publisher can publish to it. For Cloud Monitoring that publisher is the notification service account of the project. For a relay it is the relay's service account.

The secret is a Kubernetes Secret that only the receiver mounts. No session, no profile worker and no model gets it. The payload never selects the sender, the profile or the task text. It can name a cluster only inside the install's scope and inside the sender's `clusters` list.

A sender with a shared secret in a header has the strength of a bearer token: a party that reads the token can send alerts. [§9](#9-security) says what that party can do.

### Limits and answers

The receiver owns the retry of a notice that it accepted. A sender's own retry rule is not a base for it: only Datadog documents one, and Cloud Monitoring and Datadog do not repeat a notice by default.

| Case                                                                                        | Answer                      | What the receiver does                                                                                                                                                                                                                               |
| ------------------------------------------------------------------------------------------- | --------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The secret is wrong, or the sender is unknown                                               | `401`, no detail            | Counts it                                                                                                                                                                                                                                            |
| The body is over the proposed limit of 256 KiB                                              | `413`                       | Counts it                                                                                                                                                                                                                                            |
| The request passed authentication and cannot be parsed                                      | `400`                       | Counts it for that sender                                                                                                                                                                                                                            |
| A run started; a repeat of a run; a fold                                                    | `202`, the body names which | Nothing more                                                                                                                                                                                                                                         |
| A resolved notice                                                                           | `202`                       | Cancels a notice that the queue holds for the same key. Ends the episode of a group. Else it records the notice.                                                                                                                                     |
| The alert names no cluster, or a cluster that is not in the sender's `clusters` list        | `202`                       | Records it. No run.                                                                                                                                                                                                                                  |
| The sender's count for the day is at `maxRunsPerDay`                                        | `202`                       | Records it. No run.                                                                                                                                                                                                                                  |
| The gateway refuses with `rate_limited` or `unavailable`, or does not answer                | `202`                       | Holds the notice in the sender's queue and submits it again, with a longer wait each time, for up to one hour. Then it drops the notice and counts it.                                                                                               |
| The gateway refuses because the target routes to a pinned profile                           | `202`                       | Records "no run: pinned cluster" at once. No hold.                                                                                                                                                                                                   |
| The gateway refuses with another `invalid`, or with `profile_unknown` or `tier_not_allowed` | `202`                       | Holds the notice and submits it again for up to 10 minutes: a new leader of the gateway, or a scope that is not current, gives these answers for a short time. Then it drops the notice and records the reason, because the fault is in the install. |
| The sender's queue is full                                                                  | `503`                       | Counts it. A sender that retries tries again.                                                                                                                                                                                                        |

- The table gives the answers of the HTTP inlet. For the Pub/Sub inlet the answer is the acknowledge (decided in proposal 3 of [§13](#13-open-questions)). The receiver acknowledges a message that it decided or that it holds, and it does not acknowledge a message when the sender's queue is full, so Pub/Sub delivers it again. The check of the publisher is the topic's IAM policy.
- A notice that the settle time holds is in the same queue.
- Each sender has its own queue, with a bound on its length.
- The queue is in memory. A restart of the receiver loses the held notices. A sender that repeats covers the loss. For Cloud Monitoring and Datadog the admin sets a re-notify interval, or that incident gets no triage.
- The receiver answers in less than 10 seconds, which is inside the 15 seconds that Datadog gives a request.
- For a Datadog sender, the admin can allow only the addresses that Datadog publishes for its webhooks (`webhooks.prefixes_ipv4` of the site's IP ranges).

## 7. The mapping to the session model

The door is the plugin's adapter in steps 1 to 3 and the receiver from step 4. An alert route is a route of the plugin that names a sender of this design (the form is a new field `sender`, decided in proposal 1 of [§13](#13-open-questions)). Step 1 gives the run of each alert route the read-only tier; that is required. The way to it is decided ([§13](#13-open-questions)): the adapter starts the run of an alert route through the trigger ingress. The mapping below is for alert routes only.

Each route of the plugin names a sender or is on a list of first-party routes. Each other route is refused (fail closed). The security approver decided this rule ([§13](#13-open-questions)). In this design the plugin does the refusal: it starts no run for such a route. The list holds only routes that the product ships, which today is the route of the stockout investigator, and a route on the list keeps today's authority. The security approver decided this too (question 8 of [§13](#13-open-questions)). The decision names the authority only. This design adds a point of its own, which is not a part of the decision: such a route also keeps its own profile, skills and dispatch form, as today (open proposal 8). The one change for it is the wrapper for untrusted text around the alert in its prompt. Whether a route on the list moves to the read-only tier is a later decision, made with the owner of the route. A route that the admin of an install creates names a sender: the admin cannot add a route to the list.

For each firing notice that passes the key rules, the door submits one `TriggerSubmit`:

- `trigger.name` is `alert-webhook/<sender>`, `trigger.origin` is `builtin`, and `idempotencyKey` is `alert-webhook/<sender>/<token>`.
- `profile` is `cluster`, with its three required parameters `project`, `location` and `cluster`. The cluster that the alert names selects one entry of the sender's `clusters` list, and that entry gives the three values. The gateway's route check then admits only a target that the install's scope admits.
- `prompt` is a fixed task text of the receiver, and then the normalized alert as one data block. The submission has one text field, so the alert is in the same string as the instruction ([§9](#9-security)). The namespace and the workload are in the data block, because the profile takes no other parameter.
- `delivery.mode` is `chat`. `delivery.jobKey` is one label for each incident (the sender name and a short form of the token). The delivery records the thread of an alert run's post under that key alone, with no date, so one incident has one thread while the delivery keeps that key ([`alert-route-chat-cards.md`](alert-route-chat-cards.md#the-thread-of-an-incident)). A job key is a label of 63 characters at most, which gives the limit of 40 characters for a sender name.

The run is an `Unattended` task: it reads cluster state and logs, and it can only propose. Its result is the triage report.

One case is open: a cluster with a pinned profile. The `cluster` profile yields to the pin, and the ingress refuses a submission whose target routes to another profile than the one that it names. Step 1 covers the clusters with no pin. That refusal does not change with time, so the receiver does not hold such a notice: it records "no run: pinned cluster" at once. The rule for a pin is a point for the owner of the ingress ([§13](#13-open-questions)).

What each step does with a notice:

| Notice                     | Step 1                                                                                                                    | Later                                               |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------- |
| Firing, a new key          | Starts one triage                                                                                                         | The same                                            |
| Firing, a repeat or a fold | No run. The answer names the task.                                                                                        | A follow-up on the conversation of the key (step 3) |
| Resolved                   | Cancels a notice that the queue holds for the same key, and ends the episode of a group. Else it is recorded and counted. | A resolution note on the same conversation (step 3) |

## 8. Order of the work

The Pub/Sub path that exists comes first, and the new HTTP receiver comes last.

| Step | What                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Depends on                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Harden the Pub/Sub path of the Pub/Sub platform plugin, in small pull requests. Two parts are required: the wrapper for untrusted text around the alert in the prompt, for each route ([§9](#9-security)), and the read-only tier for the run of each alert route ([§7](#7-the-mapping-to-the-session-model)). The other parts are the normalized alert with its adapters ([§4](#4-the-normalized-alert)) and the key rules ([§5](#5-the-incident-key)): one episode with a rule for a resolved notice, and the workload fold. | The wrapper, the adapters and the key rules depend on nothing. The read-only tier starts a run through the trigger ingress ([§7](#7-the-mapping-to-the-session-model); decided in proposal 1 of [§13](#13-open-questions)). With it the `cluster` profile must be on and take unattended work (`unattended` in its allowed tiers, and a Job runner), which [`scheduling-on-profiles.md`](scheduling-on-profiles.md) plans, and the result of a run is not in chat before step 2. A run on a profile worker has no tools of a plugin (below). The move does not wait for a read that replaces them; the security approver decided this order (question 9 of [§13](#13-open-questions)). Not the move of the watchers (#6572). |
| 2    | The result of a read-only run in a chat thread                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | The gateway's delivery of a trigger run's result ([`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4), which is item 6 of that section. Without it, the result of such a run is on the task and on its `trigger:<key>` conversation only. So for a route whose result must be in chat, the read-only tier of step 1 and this step land together.                                                                                                                                                                                                                                                                                                                                                                    |
| 3    | A follow-up notice and the resolution go to the conversation of the key                                                                                                                                                                                                                                                                                                                                                                                                                                                        | A way for a source to reach the conversation of a key that already ran. The ingress has none. The plan of #6572 moves the gating with each source, so the follow-up path is a part of that work.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| 4    | The receiver of [§6](#6-the-door) as its own Deployment: the pull, the adapters and the key rules move out of the Pod of the Hermes gateway                                                                                                                                                                                                                                                                                                                                                                                    | A way for the receiver to pull from Pub/Sub ([§6](#6-the-door), an open proposal)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| 5    | The HTTP inlet of the receiver, for a sender that cannot publish to Pub/Sub                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Step 4                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |

Steps 2 and 3 are independent of each other. The site page that lists the chat limits says that no generic webhook ingress exists; step 5 changes that line.

### The relation to the Pub/Sub platform plugin

The plugin is the door of steps 1 to 3, and the receiver replaces it in step 4. The table shows what step 1 changes on the plugin's path.

| Point                        | The Pub/Sub platform plugin today                                | After step 1                                                              |
| ---------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Authority of the run         | The agent's own; no tier for the source                          | The read-only tier, for each alert route (required)                       |
| The alert text in the prompt | One data block in the wrapper for untrusted text, for each route | No change: the adapter of the plugin has this required part of step 1 now |
| Where the run starts         | A turn on the Hermes side, or a board task for a profile         | Decided: a task on the bus, through the trigger ingress                   |
| One run for a burst          | One key from payload fields, for 24 hours by default             | One episode of the sender's incident, then the workload fold              |
| A resolved notice            | No rule                                                          | Ends the episode; from step 3 it reaches the conversation                 |
| The result                   | A delivery target of the route                                   | With the decided way: a chat thread from step 2                           |
| A route with no sender       | Runs with the agent's own authority, as each other route         | Refused, unless it is on the list of first-party routes (decided)         |

Step 1 also brings the rule for a route with no sender ([§7](#7-the-mapping-to-the-session-model)). A route that the admin of an install creates and that names no sender stops at the release that turns the refusal on: the list of first-party routes holds only routes that the product ships. The release before it warns for each such route and stops none; the security approver decided this (proposal 7 of [§13](#13-open-questions)). As a part of that decision, each of the two releases, the one that warns and the one that refuses, gets a row in the table of breaking changes of [the upgrade page](../site/src/content/docs/install/upgrade.md#breaking-changes-in-recent-releases), and the first of them has a migration step. Before the upgrade, the admin names a sender for such a route, or removes the route. A route that names a sender is an alert route, with the read-only tier and the mapping of §7. Until the later read exists, such a route loses the tools of the install's own plugins when it moves to the read-only tier, and the release note says so (the decision on the order, below). The security approver decided where that note goes, as a part of proposal 7: the row of the release that refuses says that a route with no sender stops, and the row of the release that moves alert routes to the read-only tier says that such a run loses the tools of the install's own plugins. If one release does both, its row names both effects.
[`platform-as-profile-inventory.md`](platform-as-profile-inventory.md) says that the plugin's path has no equivalent on the bus. A run that starts through the trigger ingress, and the receiver of step 4, are that equivalent.

### The tools of a plugin after the move

A route of the plugin runs in a Hermes profile today, and a plugin that is installed in that profile gives its tools and skills to the run. An install can have plugins of its own there, for example a plugin with tools for an outside system. A profile worker does not get them: the AgentPlugin CRD does not reach profile workers, and the code of an install's own plugin has no counterpart there ([`profile-worker-hooks.md`](profile-worker-hooks.md), row 14 of its decisions; [`platform-as-profile-inventory.md`](platform-as-profile-inventory.md)).

So a run that moves to a profile worker at the read-only tier loses those tools. If the read path of #1989 admits such a run (question 6 of [§13](#13-open-questions)), its read of an outside system is then that read path, where one named alert sender can be admitted to the read tools of one named external server ([§10](#10-the-border-with-the-read-path)). If the read path does not admit such a run, the run has no read of an outside system. Step 1 does not wait for that read (the decision below). This text reads the decision so that step 1 also does not wait for the answer to question 6; the decision does not name that question. A tool of an install's own plugin that the read path does not give is lost for such a run; that loss is the one that row 14 names.

The security approver declined an entry of an admin on the list of first-party routes (question 8 of [§13](#13-open-questions)). So, with the decided way to the read-only tier, a route of an install has no way to keep the tools of the install's plugins when it becomes an alert route. The first commit of the pull request that recorded that decision proposed a wait for that case: the pull requests of the read-only tier and of the refusal of a route with no sender wait until an alert run at the read-only tier can read what a route reads today through an install's own plugins. The security approver declined the wait and decided the order (question 9 of [§13](#13-open-questions) has the words of the decision). The wrapper for untrusted text, the read-only tier for alert routes and the refusal of a route with no sender are all on the schedule of step 1, and none waits for that read. The read that lets an alert run at the read-only tier reach what the plugins of an install read today follows later. Until then, a route that moves to the read-only tier loses those tools, and the release note says so. This text adds one reading of its own, which is not a part of the decision: the parts of step 1 keep their other dependencies of the table above, and the decision ends the wait for that read only. No release note has that sentence today, and no check holds it. The order also bears on the read path of #1989, where the security approver decided ([comment on that design](https://github.com/gke-labs/kube-agents/pull/7414#issuecomment-7282120957)): "The `chat` role gets no external MCP tools until alert runs leave it." The comment says that until then the broker refuses external `tools/call` for every `chat`-role caller. A tool of an install's own plugin is not in that refusal; the comment does not say this, and it is a point of this text. With the decided order, the move of the alert routes to the read-only tier waits for no read. When that refusal of the broker ends is a point of the read path's design.

### The orders that this design does not take

| Order                                                                          | For it                                                                          | Against it                                                                                                                          |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| The Pub/Sub plugin first, the receiver later (this design)                     | The path exists. Each fix is small and reaches the users of the path at once.   | The adapters and the key rules are written in the plugin and move in step 4                                                         |
| The receiver first, with the HTTP inlet                                        | One place for the rules from the start                                          | Nothing changes for a user of the plugin until the receiver has step 2. A second door comes before the first one is made safe.      |
| The Session KV server's inject route with a new `kind`, as the stall watch did | The alert post, the thread, the follow-up, the quotas and the ledger work today | One shared bearer token and no identity for each caller. The envelope has the shape of a Kubernetes event. #6572 retires the route. |

A door that takes text from outside the install gets an identity of its own and a grant for one subject. The receiver of step 4 meets that rule. In steps 1 to 3 the plugin's adapter does not meet it in full: it runs in the Pod of the Hermes gateway, which has other rights. That was proposal 1 of [§13](#13-open-questions), accepted by the security approver.

## 9. Security

This section is about a run at the read-only tier that starts through the trigger ingress. Today a run of a route of the Pub/Sub platform plugin has the agent's own authority. Step 1 changes that for each alert route: its run gets the read-only tier. The alert text of each route gets the wrapper for untrusted text. Both are required. A route on the list of first-party routes keeps today's authority by the decision of the security approver ([§7](#7-the-mapping-to-the-session-model)), so the controls below that rest on the read-only tier do not hold for it; the wrapper does. Each other route that names no sender is refused.

### A text that asks the agent to act

The alert text is untrusted data for a read-only run. A party that can make an alert (a person with a monitor, a log line in an alert message, a workload that sets a label) can put text in front of the model. Two controls stop a text that asks the agent to act, and they do not depend on the model:

1. **The authority of the run.** The grant of the run has the tier `unattended`. That tier reads cluster state and logs and can only propose. Each child of the run has the same tier or `read` with no trigger. A change to a cluster is refused by the credential path, whatever the model decided.
2. **No pull request.** The ingress submits a trigger run with no change request, and a task gets a write permit only with one. [`unattended-write-permit.md`](unattended-write-permit.md) proposes an opt-in for the run of a built-in schedule. An alert run is not a built-in schedule, and this design asks for no permit.

One mitigation depends on the model: the form of the task. The instruction is a fixed text of the receiver, and the alert is a data block with limits on its size. The block uses the data-only wrapper and the sanitizer that the tree already has for untrusted text (the memory plugin's wrapper for recalled data), with the same tests, and no marker scheme of its own. The model can still follow a text in the block.

The two controls bound what follows. An alert run writes its own report, which can be wrong or misleading, and nothing else unless a later design names it. It cannot change a cluster, it cannot open a pull request, and it cannot write a report stream, because the broker holds that write to the trigger of a schedule. [§12](#12-fixture-and-eval) has a conformance row for each refused write.

From step 2 the report is in a chat thread, and a person can answer it. The report is then in front of a turn that has a person's authority, in the wrapper for an untrusted report that the delivery design names. So an alert text can reach an interactive turn through the report. The person who answers reads the report first; this design adds no control there.

### A party with a sender's secret, or with the power to write alert content

Such a party can start read-only triages, up to the sender's cap and its count for the day. It can also stop a triage of a real incident:

- It sends a notice with the `dedupeId` of a real episode first, where it can predict that name. The real notice then gets the task of the false one.
- It sends a false `target` for a workload, and the fold takes the real alert.
- It uses the sender's cap or its count for the day. Real notices wait in the queue for up to one hour and are then dropped, or they start no run for the rest of the day.
- It sends a resolved notice against a notice that the settle time holds.

Each of these needs the secret of that sender, the right to publish to its topic, or the power to write labels in the sender's system. The effect is a missed or late triage for that sender, never a change, and the alert still reaches people on the sender's own channels. A second sender is not affected: it has its own secret, its own key space, its own cap, its own queue and its own fold memory. The counters of [§11](#11-what-a-person-sees-when-it-breaks) show a rise of folds and of notices over a bound.

### Other points

- **Replay.** A method with no signature cannot stop a replay of a captured request. A replay of a firing notice has the key of its episode. It starts no run while the record of that key lives ([§2](#2-what-exists-today)), and after that it starts one run, inside the two bounds. A replay of a resolved notice matters only against a held notice, and from step 3.
- **Which cluster.** The alert can name a cluster, and a party that writes a label can aim a triage at each cluster that the sender can name. The sender's `clusters` list and the install's scope bound that. An alert cannot widen the scope.
- **Disclosure.** An alert text can ask the run to put what it reads into its report: the state and the logs of each cluster that the sender can name. From step 2 the report is in a chat thread, and the members of that channel see it. The sender's `clusters` list is the bound, so a sender gets only the clusters whose alerts it sends.
- **The secrets.** Only the receiver mounts them.
- **The cap.** The cap of the kinds is one value in the gateway's code. Step 1 adds an install setting for it if an install needs another value.

## 10. The border with the read path

The design for external MCP servers (#1989) is the read path to a vendor. This design is the inbound path. They share no code.

- The receiver takes only what the source pushes, and it makes no call to the source. A read of Datadog (monitor details, logs, incidents) is a tool call of a session through the external MCP path, for a caller that the read path admits.
- The two paths hold credentials of different kinds. The receiver holds a secret that verifies the sender. The read path holds the vendor's API credential in the credential proxy.
- The shared names are the four fields of `source` in the normalized alert: `site`, `monitorId`, `incidentId` and `url`. `site` has the form of the Datadog site domain (`datadoghq.com`, `datadoghq.eu`, `us5.datadoghq.com`), which is also the value that the read path configures. A session gives `monitorId` and `incidentId` to the vendor's own tools with no change.
- Which caller gets the read is a decision of the read path's design, not of this one. A triage run of this design has the `unattended` tier and a trigger, and the read path can refuse such a caller. This design does not depend on the read: the triage works from the alert's own content and from cluster state. With no read for the triage run, the read of the source is for the session of a person who follows up.
- Where a session has the read, it works only when the alert's `source.site` is the configured site of the read path, because that path has a credential and an egress rule for one site. This design adds no check of its own.

## 11. What a person sees when it breaks

- **The sender's operator** sees the HTTP answer on the HTTP inlet: `401` for a wrong secret, `400` for a body that the adapter cannot parse, `413` for a body over the limit, `503` when the sender's queue is full. On the Pub/Sub path a sender gets no answer, and the counters are the record.
- **The install admin** sees one counter for each sender and outcome (started, repeat, fold, resolved, held, dropped after the hold, queue full, over the day's count, no cluster, refused, not parsed, over size, not authenticated) and a log line for each notice that started no run, with the reason. A sender whose notices all fail to parse after a vendor changed its payload shows as a rising count for that sender.
- **A person in chat** sees nothing in step 1. From step 2 the triage report is in the thread of the incident ([`alert-route-chat-cards.md`](alert-route-chat-cards.md#the-thread-of-an-incident)).

## 12. Fixture and eval

- **Unit tests:** each adapter against recorded payloads of its sender (firing, repeat, resolved, a second episode); the key rules (the same episode, the fold, a different workload, a critical alert after a warning); each row of the answer table of §6; the refusal of a route that names no sender and is not on the list of first-party routes.
- **A replay harness:** it sends the same episode as a firing notice two times and then as a resolved notice, in the Alertmanager, Grafana, Cloud Monitoring and Datadog formats, as Pub/Sub messages to the door with a stand-in gateway, and from step 5 as HTTP requests too.
- **Conformance rows:** one for each write that an alert run must not make: a change to a cluster, a pull request, and a write to a report stream. Each row shows the refusal.
- **A bench case:** `inbound-alert-webhook-dedup-single-session` (domain `incident-triage`). It replays a burst for one incident against an install and asserts that the trigger `alert-webhook/<sender>` started one task in that time. Each key has its own conversation, so a count inside one conversation cannot fail. From step 3 the case also asserts that the resolved notice reached the conversation of the key.

## 13. Open questions

### Open proposals of this text

These points of this text are decided:

- The Pub/Sub path comes first and the HTTP receiver last.
- Step 1 gives each alert route of that path the read-only tier and each route the wrapper for untrusted text.
- The alert block uses the data-only wrapper and the sanitizer that the tree has for untrusted text, with its tests, and no marker scheme of its own ([§9](#9-security)). The security approver decided this on 2026-11-28.
- An alert run writes its own report and nothing else unless a later design names it, with one conformance row for each refused write ([§9](#9-security), [§12](#12-fixture-and-eval)). The security approver decided this on 2026-11-28.
- Each route of the plugin names a sender or is on a list of first-party routes, and each other route is refused ([§7](#7-the-mapping-to-the-session-model); question 7 has the words of the decision). The security approver decided this on 2026-11-28.
- The list of first-party routes holds only routes that the product ships, a route on it keeps today's authority, and the admin of an install cannot add a route ([§7](#7-the-mapping-to-the-session-model); question 8 has the words of the decision). The security approver decided this on 2026-11-30.
- The wrapper, the read-only tier and the refusal of a route with no sender are on the schedule of step 1 and do not wait for the read that replaces the tools of an install's own plugins. That read follows later, and the release note names the loss of those tools ([§8](#8-order-of-the-work); question 9 has the words of the decision). The security approver decided this on 2026-11-30.
- The way to the read-only tier in step 1: alert runs start through the trigger ingress, and a route names its sender in a new field `sender`. Until step 4 the adapter holds the grant of the trigger source in the Pod of the Hermes gateway, which has other rights ([§7](#7-the-mapping-to-the-session-model); proposal 1). The security approver decided this on 2026-12-02.
- On the Pub/Sub path the sender is the subscription that the message arrived on, and the answer of the door is the acknowledge ([§4](#4-the-normalized-alert), [§6](#limits-and-answers); proposal 3). The security approver decided this on 2026-12-02.
- In step 1 the key rules go into the plugin's adapter, with its registry file as the state, and move to the receiver in step 4 ([§5](#5-the-incident-key); proposal 4). The security approver decided this on 2026-12-02.
- One release warns for each route that the admin of an install created and that names no sender, and the next release refuses it; each of the two releases gets a row in the table of breaking changes of the upgrade page ([§8](#8-order-of-the-work); proposal 7). The security approver decided this on 2026-12-02.

Each line below was a proposal for the reviewers and the security approver. Proposals 1, 3, 4, 6 and 7 are decided; proposals 2, 5 and 8 remain open.

1. The way to the read-only tier in step 1: the plugin's adapter starts the run of an alert route through the trigger ingress, and the route names its sender in a new field `sender`. Then the adapter holds the grant of the trigger source while it runs in the Pod of the Hermes gateway, which has other rights, until step 4. Decided by the security approver on 2026-12-02, in [a comment on a pull request of this design](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960): accepted as proposed ("I'm fine with these as proposed").
2. The receiver of step 4 pulls from Pub/Sub through the credential broker's relay and becomes one more caller of the broker. The other way is one cloud grant of its own for the receiver.
3. On the Pub/Sub path the sender is the subscription that the message arrived on, and the answer of the door is the acknowledge. Decided by the security approver on 2026-12-02, in [a comment on a pull request of this design](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960): accepted as proposed.
4. In step 1 the key rules go into the plugin's adapter, with its registry file as the state. Decided by the security approver on 2026-12-02, in [a comment on a pull request of this design](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960): accepted as proposed.
5. A relay can publish the normalized alert, and such a sender needs no adapter.
6. No proposal now. This number held the proposal on the list of first-party routes: the routes that the product ships, and an entry of an admin. The security approver decided its first half and declined its second half (question 8).
7. One release warns for each route that the admin of an install created and that names no sender, and the next release refuses it ([§8](#8-order-of-the-work)). Each of the two releases needs a row in the table of breaking changes of the upgrade page. Decided by the security approver on 2026-12-02, in [a comment on a pull request of this design](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960): accepted as proposed.
8. A route on the list of first-party routes keeps its own profile, skills and dispatch form, as today ([§7](#7-the-mapping-to-the-session-model)).

### The four proposals that parts of step 1 waited for

The row of step 1 in the table of [§8](#8-order-of-the-work) says that the key rules depend on nothing: they need no other work. Three parts of step 1 waited for a decision on one or two open proposals of the list above, because the proposal says how, where or in which release the part is built. The wrapper for untrusted text needs none of them. The security approver decided all four on 2026-12-02, in [a comment on a pull request of this design](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960): each is accepted as proposed ("I'm fine with these as proposed"). The table below repeats the four proposals with the decision for each.

| Proposal | The proposal in one sentence                                                                                                               | The part of step 1 that waited for the decision                                                                   | What this text proposed                                                                                                              | The other way, if this text names one                                                                                                                                             | Decision                                                                                                                   |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| 1        | The plugin's adapter starts the run of an alert route through the trigger ingress, and the route names its sender in a new field `sender`. | The read-only tier for the run of each alert route. The refusal of a route with no sender, which needs the field. | This way. Until step 4 the adapter holds the grant of the trigger source in the Pod of the Hermes gateway, which has other rights.   | None. The security approver's comment on the read path's design names the trigger ingress ([comment](https://github.com/gke-labs/kube-agents/pull/7414#issuecomment-7282120957)). | Accepted as proposed on 2026-12-02 ([comment](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960)). |
| 3        | On the Pub/Sub path the sender is the subscription that the message arrived on, and the answer of the door is the acknowledge.             | The key rules: the key of a run holds the sender name ([§5](#5-the-incident-key)).                                | This way ([§4](#4-the-normalized-alert), [§6](#limits-and-answers)).                                                                 | None.                                                                                                                                                                             | Accepted as proposed on 2026-12-02 ([comment](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960)). |
| 4        | In step 1 the key rules go into the plugin's adapter, with its registry file as the state.                                                 | The key rules ([§5](#5-the-incident-key)).                                                                        | This way. The rules move to the receiver in step 4.                                                                                  | None for step 1.                                                                                                                                                                  | Accepted as proposed on 2026-12-02 ([comment](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960)). |
| 7        | One release warns for each route that the admin of an install created and that names no sender, and the next release refuses it.           | The refusal of a route with no sender.                                                                            | This way, with a row in the table of breaking changes of the upgrade page for each of the two releases ([§8](#8-order-of-the-work)). | No release that warns: such a route stops at the release that turns the refusal on.                                                                                               | Accepted as proposed on 2026-12-02 ([comment](https://github.com/gke-labs/kube-agents/pull/7896#issuecomment-7359063960)). |

### Questions

1. How does a source reach the conversation of a key that already ran, for a follow-up and a resolution? Step 3 follows the answer.
2. How does an event source name a cluster that has a pinned profile?
3. Which message does a relay publish to the topic: the vendor's notice, or the normalized alert? Does the recovery notice come too? The answers decide which adapters step 1 needs and what ends an episode.
4. Is one triage for an episode right when the first run failed, or when the incident stays open for days? A second run needs a way to see the state of the first one.
5. Does the receiver need a durable state, so that a restart starts no extra triage and loses no held notice?
6. Does the read path of #1989 admit a triage run that a trigger started? Without it, the triage of a Datadog alert reads no Datadog data.
7. Must each route of the plugin name a sender, or be on a list of first-party routes? Decided by the security approver on 2026-11-28, in [a comment on the pull request of this design](https://github.com/gke-labs/kube-agents/pull/7406#issuecomment-7245929244): "Every route of the Pub/Sub platform plugin must name a sender or be on a list of first-party routes. Anything else is refused (fail closed). A route with no sender doesn't keep the agent's own authority by default." The decision does not say who can change the list or what a route on the list keeps; question 8 has the later decision on both. [§7](#7-the-mapping-to-the-session-model) has the rule, and [§8](#8-order-of-the-work) has what it means for an install.
8. Which routes are on the list of first-party routes, what does a route on the list keep, and can the admin of an install enter a route? Decided by the security approver on 2026-11-30, in [a comment on the pull request of this design](https://github.com/gke-labs/kube-agents/pull/7406#issuecomment-7282141885): "the list of first-party routes holds only routes the product ships, which today means the stockout investigator's. A route on that list keeps today's authority. Any route an install's admin creates must name a sender, and an admin cannot add their own routes to the list." So the entry of an admin that this text proposed is declined. Two steps follow that are this text's own, and not a part of the decision. This text withdraws the bounds that it proposed for a route on the list. And for the route that the product ships, this text leaves the tools of the read path to the read path's design ([§10](#10-the-border-with-the-read-path)). [§7](#7-the-mapping-to-the-session-model) has the rule, and [§8](#8-order-of-the-work) has the migration step. Question 9 has the decision on the order of step 1.
9. Do the read-only tier and the refusal of a route with no sender wait until an alert run at the read-only tier can read what a route reads today through an install's own plugins? The first commit of the pull request that holds the comment below proposed that wait in [§8](#8-order-of-the-work). Decided by the security approver on 2026-11-30, in [a comment on a later pull request of this design](https://github.com/gke-labs/kube-agents/pull/7674#issuecomment-7292346354): "don't wait." The comment goes on: "The wrapper for untrusted text, the read-only tier for alert routes, and the refusal of a route with no sender all ship on step 1's schedule. The read that lets an alert run at the read-only tier reach what install plugins read today follows later. Until then, a route that moves to the read-only tier loses those tools, and the release note says so." So the wait is declined. The decision does not say which design brings the later read, and this text names none. It does not answer question 6. It did not name the release that warns before the refusal, which was proposal 7 (now decided). This text reads "step 1's schedule" as the order of the table of §8 with no wait for that read: each part keeps its other dependencies there. The dependencies that stay are the trigger ingress (proposal 1, decided), a `cluster` profile that takes unattended work, and, for a route whose result must be in chat, step 2. That each part keeps them is a reading of this text, and not a part of the decision. [§8](#8-order-of-the-work) has the order and what the release note must say.
