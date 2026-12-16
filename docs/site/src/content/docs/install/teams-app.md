---
title: Microsoft Teams app setup
description: Register the bot with Microsoft, store its credentials, turn Teams on for a kube-agents install, and give Teams a way to deliver messages.
---

kube-agents talks to Microsoft Teams as a bot you register in your own Microsoft Entra tenant. The install holds the bot's credentials in its credential broker and posts replies through Microsoft's Bot Framework. Teams delivers each message to an HTTPS address you publish, so unlike Slack and Google Chat, Teams needs one inbound route to the install. A preview, [without a public address](#without-a-public-address-preview), needs none.

This page is the short path. The [Microsoft Teams guide](https://github.com/gke-labs/kube-agents/blob/main/docs/chatops/microsoft-teams.md) in the repository has every option, the PlatformAgent resource form of each setting, and the list of what ships.

## Before you start

- A Microsoft Entra tenant where you may register an application and create an Azure Bot resource. Many tenants need an administrator for both.
- Permission to upload a custom app to the team or chat where the bot will live.
- A public host name with a TLS certificate, and an Ingress or Gateway on the cluster that can route it. [Without a public address](#without-a-public-address-preview) describes a preview that needs none of them.
- The Entra object id of each person who may talk to the bot. The allowlist matches object ids, not email addresses or display names.

## Register the bot

1. In the Azure portal, open **Microsoft Entra ID**, then **App registrations**, and create a single-tenant registration. This page sets `tenantId`, and a multi-tenant bot can then get a 401 on its replies.
2. Note the **Application (client) ID** and the **Directory (tenant) ID**.
3. Under **Certificates & secrets**, create a client secret and copy its value.
4. Create an **Azure Bot** resource with that application id, as a single-tenant bot.
5. In the bot's **Channels**, add **Microsoft Teams**.

## Store the credentials

Add the application id and the client secret to the install's credentials Secret, as two keys beside the ones it already holds. Do not replace the Secret: it carries the install's other credentials.

```bash
kubectl -n kubeagents-system patch secret platform-agent-secrets --type merge \
  -p '{"stringData":{"TEAMS_APP_ID":"<application id>","TEAMS_APP_PASSWORD":"<client secret>"}}'
```

## Turn Teams on

Set the Teams block in your Helm values. The guide shows the same settings on the PlatformAgent resource; prefer the values, since the chart does not know about a hand edit of the resource and a later chart apply can replace it.

```yaml
platformAgent:
  credentials:
    secretName: platform-agent-secrets
  integration:
    teams:
      enabled: true
      tenantId: "<directory (tenant) id>"
      allowedUsers:
        - "<entra object id>"
      homeChannel: "<conversation id>"
      inbound:
        enabled: true
```

On an install made with `install.sh` there is no values file. Put the same keys on the `TF_VAR_extra_helm_values` line in `install.env`, as an HCL object, and run the installer again. [Operator settings](/kube-agents/install/quickstart-gke/#operator-settings) describes that line; there is one of it, so add these keys to whatever it already carries.

```bash
TF_VAR_extra_helm_values='{platformAgent={integration={teams={enabled=true,tenantId="<directory (tenant) id>",allowedUsers=["<entra object id>"],homeChannel="<conversation id>",inbound={enabled=true}}}}}'
```

- `tenantId` limits the bot to your tenant. The receiver below needs it.
- `allowedUsers` lists who may talk to the bot. A message from anyone else gets a refusal.
- `homeChannel` is the conversation the agent's own posts go to, by its Teams conversation id: a channel's starts with `19:` and ends in `@thread.tacv2`, a group chat's ends in `@thread.v2`, and a personal chat's starts with `a:`. Alerts and the built-in scheduled reports reach it while Teams runs on the chat gateway (below). On the Planning Agent's adapter only a scheduled job whose `deliver` names `teams` posts there. Leave it out and Teams gets replies only.
- `inbound.enabled` runs the receiver that takes messages from Teams.

## Give Teams an address

With `inbound.enabled`, the install runs a small receiver behind a Service named `<agent>-teams-inbound` on port 8100, where `<agent>` is the PlatformAgent's name, `platform-agent` by default. It checks that each request is signed by Microsoft for your bot and comes from your tenant, and refuses anything else.

1. Route your public host to that Service, for the path `/api/v1/teams/events`, with your own Ingress or Gateway and certificate. The guide has an example Ingress, and [the section below](#on-gke-a-gateway-with-a-google-managed-certificate) has a worked example for GKE.
2. Check the address from your own machine, with [the check below](#check-the-address).
3. In the Azure Bot resource, open **Configuration**, set **Messaging endpoint** to `https://<your host>/api/v1/teams/events` and select **Apply**.

If your ingress can restrict sources, Microsoft publishes Bot Framework's address ranges under the `AzureBotService` service tag.

### Check the address

Run the check from a checkout of the kube-agents repository, on a machine outside the cluster. It needs `bash`, `curl` and `openssl`, reads no credential, and makes no call to Microsoft.

```bash
scripts/installer/check_teams_endpoint.sh teams.example.com
```

It prints one `PASS`, `FAIL` or `SKIP` line for each of these checks. Each `FAIL` says what to fix, and a check that cannot run because an earlier one failed prints `SKIP`.

- The name resolves to a public address. With `dig` installed it asks a public resolver; without it, it asks your machine's resolver and says so. A name that resolves only to a private address fails, because Microsoft cannot reach it.
- The certificate is valid for the name and chains to a root your machine trusts. A private or inspection CA in your machine's trust store also passes.
- The certificate has more than 14 days left.
- A request with no token to `/api/v1/teams/events` gets the receiver's own refusal: status 401 with the header `WWW-Authenticate: Bearer realm="teams-inbound"`.

With a public DNS answer, the checks after it connect to its first public address, whatever your machine's own resolver says. The Certificate and Route lines name the address; with a proxy variable set and used, the proxy picks it.

A 404, a 2xx, a redirect or another server's 401 on the last check means something other than the receiver answered. The `FAIL` line names the likely cause: the path is not routed, a default backend answered, or an authenticating proxy sits in front. The script exits non-zero when any check fails.

### On GKE: a Gateway with a Google-managed certificate

This example publishes the receiver through a GKE Gateway, with a reserved address and a Google-managed certificate. It works on Autopilot and Standard clusters. It assumes the host `teams.example.com`, the namespace `kubeagents-system` and the default agent name; put your own values in their place.

Autopilot clusters have the Gateway API on. On a Standard cluster, turn it on first; the update can take up to 45 minutes.

```bash
gcloud container clusters update <CLUSTER_NAME> --location=<LOCATION> \
  --gateway-api=standard --project=<PROJECT_ID>
```

Reserve a global address, read it back, and create the certificate for your host:

```bash
gcloud compute addresses create teams-inbound --global --ip-version=IPV4 --project=<PROJECT_ID>
gcloud compute addresses describe teams-inbound --global --project=<PROJECT_ID>
gcloud compute ssl-certificates create teams-inbound --domains=teams.example.com --global \
  --project=<PROJECT_ID>
```

In your DNS zone, create an A record for `teams.example.com` with the address the second command printed. Google issues the certificate only once the name points at the load balancer.

Apply the Gateway, the route and the health check:

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: teams-inbound
  namespace: kubeagents-system
spec:
  gatewayClassName: gke-l7-global-external-managed
  listeners:
    - name: https
      protocol: HTTPS
      port: 443
      tls:
        mode: Terminate
        options:
          networking.gke.io/pre-shared-certs: teams-inbound
  addresses:
    - type: NamedAddress
      value: teams-inbound
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: teams-inbound
  namespace: kubeagents-system
spec:
  parentRefs:
    - name: teams-inbound
  hostnames:
    - teams.example.com
  rules:
    - matches:
        - path:
            type: Exact
            value: /api/v1/teams/events
      backendRefs:
        - name: platform-agent-teams-inbound
          port: 8100
---
apiVersion: networking.gke.io/v1
kind: HealthCheckPolicy
metadata:
  name: teams-inbound
  namespace: kubeagents-system
spec:
  default:
    config:
      type: TCP
      tcpHealthCheck:
        port: 8100
  targetRef:
    group: ""
    kind: Service
    name: platform-agent-teams-inbound
```

The HealthCheckPolicy is required. A GKE Gateway checks a backend with an HTTP request for `/` unless a policy says otherwise, and takes only a 200 as healthy. The receiver serves nothing but the events route on port 8100, so that check fails and the load balancer sends it no traffic. Its probes listen on another port, which the install's NetworkPolicy keeps closed to the load balancer. The policy above checks that port 8100 accepts a TCP connection.

On a cluster in a Shared VPC, GKE does not create the firewall rule for the Gateway's health checks. Create an ingress rule in the host project that lets `35.191.0.0/16` and `130.211.0.0/22` reach the cluster's nodes on TCP port 8100.

Wait for the certificate. The first command prints the Gateway's address, which must be the one you reserved. The second prints the certificate's status, which turns from `PROVISIONING` to `ACTIVE`.

```bash
kubectl -n kubeagents-system get gateway teams-inbound \
  -o=jsonpath="{.status.addresses[0].value}"
gcloud compute ssl-certificates describe teams-inbound --global \
  --format="get(name,managed.status, managed.domainStatus)" --project=<PROJECT_ID>
```

Issuing can take up to 60 minutes after the DNS record and the Gateway exist, and the load balancer can take up to 30 more to serve an active certificate. Run [the check](#check-the-address) after the certificate is active, then set the messaging endpoint.

## Without a public address (preview)

:::caution[Preview]
This feature is off unless you turn it on, and it can change or be removed in any release. See
[Preview features](/kube-agents/reference/preview-features/).
:::

Microsoft can also hand the bot's messages over connections the install opens outward, which Microsoft calls socket mode. The install then needs no public host name, certificate or route for Teams. Socket mode is a public preview at Microsoft, which recommends the HTTPS endpoint for production, so it is a preview here too.

Microsoft sets three limits on it. Socket mode is for newly created bots only. A bot published to the Teams Store must use an HTTPS endpoint. Microsoft may not have made socket mode available to your tenant yet.

Turn it on in two places:

1. Set `delivery: socket` beside `inbound.enabled` in the Teams block and apply it. With `install.sh`, the same key goes inside `inbound={...}` on the `TF_VAR_extra_helm_values` line, as `delivery="socket"`.

   ```yaml
   inbound:
     enabled: true
     delivery: socket
   ```

2. In the Teams Developer Portal, open **Tools**, then **Bot management**, select the bot and **Configure**. Under **Delivery method** select **Socket mode** and save. Microsoft's page [Configure the delivery method for an agent](https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/configure-delivery-methods-for-agents) has the same step for the Teams CLI.

Teams is silent between the two steps, in either order: the bot delivers one way and the receiver listens the other. The receiver asks Microsoft again once a minute, so the second step needs no restart.

With `delivery: socket` the operator removes the `<agent>-teams-inbound` Service and the receiver's NetworkPolicy no longer admits port 8100. The receiver listens on no public port. It keeps one connection open in each of Microsoft's three regions, `amer`, `emea` and `apac`. An Ingress or Gateway, a certificate and a DNS record you made for the HTTPS path are yours to remove.

Socket mode needs outbound access on port 443 to two sets of Microsoft hosts. The credential broker calls `amer.botapi.skype.com`, `emea.botapi.skype.com` and `apac.botapi.skype.com`. The receiver opens a WebSocket to the host Microsoft names in the answer, under `service.signalr.net`. Where the install has an outbound proxy ([`spec.proxy`](/kube-agents/operator/platformagent-crd/#specproxy)), both go through it, and the proxy must let WebSocket connections through.

To see that it works, check the receiver's pod: it is Ready once at least one region's connection is ready. `kubeagents_teams_inbound_socket_state` is 1 for each `geo` whose connection is ready, and `kubeagents_teams_inbound_socket_connects_total` counts each attempt by `geo` and `outcome`. All three regions should show 1: with one missing, some conversations do not reach the bot. Then send the bot a message.

While the bot is not in socket mode at Microsoft, or Microsoft has not made socket mode available to your tenant, the pod stays unready and Teams is silent. The receiver's log says `Microsoft refused a socket` with Microsoft's reason, "Socket mode is not enabled for this bot.", at most once a minute for each region. `kubeagents_teams_inbound_socket_connects_total` grows under `outcome="refused"`. If it grows under `outcome="socket_failed"` instead, Microsoft accepted the bot and the WebSocket could not be opened: check the proxy or firewall.

The receiver runs as one pod, and it restarts on an upgrade or a change to its settings. Until the new pod has a connection, Microsoft delivers nothing. In a test of this preview, messages sent during a restart did not arrive after the receiver reconnected, so send them again.

To switch back:

1. In the Teams Developer Portal, select **HTTPS endpoint** under **Delivery method**, with your messaging endpoint, and save.
2. Set `delivery: https`, or remove the line. The operator brings back the Service and the rule for port 8100.

Teams is silent between these two steps as well. If you never set up the address, do [Give Teams an address](#give-teams-an-address) first. Switch the bot back before you roll the install back to a release without `delivery`: that receiver takes HTTPS requests only.

## Install the app in Teams

1. Take the sample manifest from the repository, [`docs/samples/teams-manifest.json`](https://github.com/gke-labs/kube-agents/blob/main/docs/samples/teams-manifest.json), and put your application id in it.
2. Rename it `manifest.json` and zip it with two icons, `color.png` (192x192) and `outline.png` (32x32).
3. In Teams, open **Apps**, then **Manage your apps**, then **Upload an app**, and add the bot to the team or chat.

The sample declares one message action, "Ask Kage about this message", which only the chat gateway serves. Where the Planning Agent serves Teams, remove the `composeExtensions` block before you upload: a click there shows the "received" dialog and is never answered.

An app uploaded from an earlier sample has no such entry, and Teams no longer accepts that sample's manifest. Teams currently refuses an upload without the `supportsChannelFeatures` line, which its manifest schema marks optional. The refusal reads "Update your manifest to include `supportsChannelFeatures=tier1`": the earlier sample at version 1.16, and manifests at 1.24 and 1.30 without the line, were each refused that way. To add the action, copy the sample's `$schema`, `manifestVersion` and `supportsChannelFeatures` line, remove `packageName`, spell the scope `groupchat` as `groupChat` wherever it appears, and put the sample's `composeExtensions` block in your manifest. Then raise its `version` and upload the package again.

The `supportsChannelFeatures` line also lets the app be added to shared and private channels, and a shared channel can hold members of other organizations. With `allowAllUsers` on and `tenantId` set, each sender's member record is read in a channel or a group chat, whether the chat gateway or the Planning Agent serves Teams. A sender whose record names another tenant gets no answer and is told once. A sender whose record cannot be read, or names no tenant, gets no answer. In a channel or a group chat, with an older credential broker, every sender whose Entra object id is not in `allowedUsers` gets no answer.

A guest account of your own tenant is still served. To admit one outside person, add their Entra object id to `allowedUsers`.

## Talk to the bot

- In a personal chat, every message reaches the bot.
- In a channel or a group chat, Teams delivers only messages that mention the bot. Type `@` and pick the bot from the list so its name becomes a mention. A reply inside a thread needs its own mention.
- On the chat gateway, **…** on any message, then **More actions**, then **Ask Kage about this message** asks the bot about that message ([what it does](/kube-agents/concepts/chatops/#which-messages-it-answers)). The menu item needs the bot in the chat, on every install. Where `allowAllUsers` is on and `tenantId` is set, a person who uses it in a chat the bot is not in is told so in their personal chat with the bot.

## Verify

Send the bot a short message. A reply means the whole path works: Teams reached the receiver, the receiver accepted the message, and the agent answered.

If nothing comes back:

- An accepted message leaves no line in the receiver's log, so a quiet log does not tell you whether Teams reached the receiver. The receiver counts every request that reaches it in `kubeagents_teams_inbound_requests_total`, by `outcome`, with `accepted` for the ones it took; the install's metrics collection scrapes it with the other pods. If no outcome has moved, Teams did not reach the receiver: check the messaging endpoint, the certificate and the route, or in socket mode the [connection state](#without-a-public-address-preview).
- The receiver logs each kind of refusal with its reason, such as a request from another tenant or one not signed for your bot.
- A person outside the allowlist does get a reply, a short refusal. On the chat gateway the refusal comes the first time they write and names their id, which is the value to add to `allowedUsers`. On the Planning Agent's adapter the id is in the agent's log instead, on the line that says it rejected an unauthorized user.
- In a channel, check that the bot's name was a mention and not plain text.
- With `allowAllUsers` on, a person in a channel or a group chat gets no reply when their member record could not be read or names no tenant. The log has a line for each: the chat gateway's, or the agent's on the Planning Agent's adapter. The one exception is a person who uses the message action in a chat the bot is not in: where `tenantId` is set, the bot tells them so in their personal chat.

## The chat gateway

Teams runs through the A2A chat gateway, which also serves Slack and Google Chat. A running task shows its status on one line that updates in place. To keep Teams on the Planning Agent's adapter, set `platformAgent.integration.teams.backend: hermes` in the chart values, which renders `spec.integration.teams.backend` on the PlatformAgent. `A2A_TEAMS_BACKEND=false` in the operator's environment (`operator.extraEnv` in the chart) does the same for every PlatformAgent that names no backend. [ChatOps](/kube-agents/concepts/chatops/#microsoft-teams) describes both paths.
