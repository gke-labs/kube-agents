# Microsoft Teams without a public address: socket mode beside the HTTPS endpoint

- **Author:** lapis2002
- **Date:** 2026-12-03
- **Status:** implemented. Phase 0 (`scripts/installer/check_teams_endpoint.sh` and the HTTPS example in [Give Teams an address](../site/src/content/docs/install/teams-app.md#give-teams-an-address)) and socket mode shipped; socket mode is [Preview](../site/src/content/docs/reference/preview-features.md) behind `spec.integration.teams.inbound.delivery: socket` with `inbound.enabled: true` (see [Without a public address](../site/src/content/docs/install/teams-app.md#without-a-public-address-preview)). The operator receiver golden-file follow-up remains open, and the body below otherwise reflects the original proposal. Part of the Teams parity epic #7052, the line "Public address".
- **Companions:** [the ChatOps gateway spec](spec-chatops-gateway.md#the-teams-adapter-added-1116), [the Teams guide](../chatops/microsoft-teams.md), [gateway replicas](gateway-replicas.md).

## 1. Purpose and scope

Slack and Google Chat connect outward from the cluster. Teams does not: Microsoft posts each activity to an HTTPS address the admin publishes. The admin supplies a host name, a certificate and a route by hand, and gets no feedback when one of them is wrong.

This document proposes two changes, in this order.

1. A smaller chore on the HTTPS path: a complete worked example, and a check that names the step that failed.
2. A second delivery method, Microsoft's socket mode, as an option beside the HTTPS endpoint. The install opens connections outward to Microsoft and receives activities over them. No host name, certificate or route is needed.

The HTTPS endpoint stays the default. Socket mode is a public preview at Microsoft, and this design ships it labelled as a preview.

Out of scope: any change to how replies are sent and the gateway's Teams adapter. The Planning Agent's adapter changes in one place: it gains the gateway's check for a repeated activity id (section 7). Both consumers read the same broker queue, so either one works with either delivery method. National clouds are also out of scope: socket mode's geo names are for Microsoft's public cloud, and national clouds are a separate line on the epic.

## 2. What exists today

The path of one Teams message has two stretches.

From Microsoft to the edge of the cluster, the admin does everything: a public host name, a TLS certificate, an Ingress or Gateway that routes `/api/v1/teams/events` to the receiver's Service, and that URL entered as the bot's messaging endpoint. The operator renders no Ingress. The guide carries one example Ingress to copy.

From the edge of the cluster inward, the operator does everything when `spec.integration.teams.inbound.enabled` is true. It renders a Deployment `<agent>-teams-inbound` with one replica and the `Recreate` strategy, a ServiceAccount, a ClusterIP Service on port 8100, and a NetworkPolicy. `TeamsInboundSpec` has one field, `enabled`.

The receiver (`a2a/teamsinbound`) handles one request in a fixed order: method, bearer present, body size (256 KiB), JSON object, Microsoft's signature on the token, channel `msteams`, tenant. It then posts the unchanged body to the credential broker at `/v1/chat/teams/events` under its own projected ServiceAccount token. The broker admits that token's role, `teams-inbound`, to that one path and method and nothing else. The broker queues the activity in memory (500 entries) and the gateway pulls it.

The receiver answers Microsoft 202 for a queued activity. One invoke gets a body: a message action's click (`composeExtension/fetchTask`) is answered 200 with a small fixed dialog, within a 4-second bound.

The bot's secret lives only in the broker. The broker mints the Bot Framework token (scope `https://api.botframework.com/.default`), caches it in memory, and relays a fixed list of Bot Framework calls for the gateway. No other pod holds the secret or a token.

Three facts about the network matter later. The receiver's NetworkPolicy already allows outbound TCP 443 to any public address, because the receiver reads Microsoft's signing keys. The broker's egress is open. Where `spec.proxy` is set, both pods get the proxy variables. The proxy's egress rule goes on the receiver's policy only: the broker's policy limits ingress alone, so it needs none.

The receiver's package comment says Bot Framework "offers no queue to pull and no socket to hold open". That was true when it was written.

## 3. What Microsoft offers now

Microsoft documents a second delivery method for bots, socket mode, on two pages dated 2026-11-06: [Configure the delivery method for an agent](https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/configure-delivery-methods-for-agents) and [Connect an agent to Teams without an SDK](https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/connect-agent-without-sdk).

The bot's registration carries one delivery method at a time, set in the Teams Developer Portal or with the Teams CLI. With socket mode on, Microsoft delivers activities only over connected sockets and not to the messaging endpoint. A change takes about a minute to apply. Switching back to HTTPS reuses the saved endpoint.

The protocol, as Microsoft describes it:

1. The bot calls `POST https://{geo}.botapi.skype.com/v3/websockets/connect` with its Bot Framework token. `{geo}` is `amer`, `emea` or `apac`. The answer holds a socket URL, an access token good for one socket, and its lifetime.
2. The bot opens a SignalR connection to that URL with that access token, using the JSON hub protocol over WebSocket.
3. Microsoft calls the client method `SocketReady` when the socket can receive.
4. Microsoft calls the client method `Activity` once per activity and waits for the handler's return value, the reply frame.
5. The bot replaces each socket before its token expires, naming the old connection so the new one does not count against the socket limit.
6. The bot reconnects after any close, each time with a new connect call.
7. The bot does all of this independently in every geo.

Microsoft's limits on it, quoted from those pages: "Socket mode is in public preview and only available for newly created bots and agents. We recommend using an HTTPS messaging endpoint for agents in production." Also: "Bots published to the Teams Store must use an HTTPS endpoint."

Microsoft ships clients for it in its Teams SDK for TypeScript, Python and .NET. It lists the SignalR feature the protocol needs, client results, for its .NET, JavaScript, Java and Swift clients. There is no Microsoft client for Go.

## 4. What the spike showed

On 2026-12-03 the existing test bot was switched to socket mode in the Teams Developer Portal. The option was offered and saved, although the bot was created weeks earlier.

Microsoft's Python sample (Teams SDK 2.2.1) ran on a workstation with the bot's credentials. Each of the three connect calls answered 200. The three geos reported ready within two seconds. Each socket's token had a lifetime of 600 seconds. One message typed in a personal chat arrived over the socket, and the sample's reply was accepted by the Bot Framework REST API and shown in Teams.

While the bot was in socket mode, the install's HTTPS receiver got nothing. After the switch back, the next message reached the receiver again.

The spike did not cover channels and group chats, card presses, invokes, the token refresh, a reconnect after a drop, two clients at once, or any load. Section 12's live test plan covers these except two clients at once and load. The design runs one replica, so what two clients would show stays an open question (section 14), and load is not tested.

### What the live test showed

On 2026-12-06 the receiver built from the socket-mode branch ran on the dev install against the test tenant for about 75 minutes (run `2026-12-04-teams-socket-live`).

What passed:

- The HTTPS path on the test build took one message and served it before the switch.
- With `delivery: socket` set, the pod was Ready after 8 seconds and the three geos were ready within 11 seconds. Each ticket had a lifetime of 10 minutes.
- A personal message and a channel mention arrived over the socket and were accepted, with no refusal counted.
- Six messages sent across a ticket replacement were all accepted.
- Four rounds of ticket replacement ran in every geo, with no reconnect and no pod restart.
- The broker's pod was deleted with sockets open. The sockets stayed up and no reconnect was counted.
- After the bot was switched back to the HTTPS endpoint at Microsoft, Microsoft closed the three sockets within about a minute, and the receiver was then refused once a minute with "Socket mode is not enabled for this bot." Setting `delivery: https` brought the Service and the ingress rule back, and the HTTPS endpoint answered again.

What did not:

- A message action's click over the socket was queued and the install answered it, but the dialog showed "Unable to reach app. Please try again." The receiver's reply frame carried `status` and `body` alone. Microsoft's page requires `protocolVersion` and the envelope's `envelopeId` in every reply frame and takes the delivery as failed without them. The receiver now sends both.
- After the receiver's pod was deleted, the new pod's three ticket requests were refused with a 401 and no detail within 60 milliseconds of its start. The receiver waited its one-minute refusal delay and connected on the first retry, about 88 seconds after the old pod went. The run did not record whether the broker or Microsoft answered the 401.
- Messages sent while no socket was connected were not delivered after the receiver reconnected. This is one run.
- The messages meant to arrive while the broker was down arrived after its new pod was up, so the run shows nothing about a 502 reply frame.

On 2026-12-07 the corrected build ran on the same install for about 80 minutes, 35 of them in socket mode (same run directory).

- With `delivery: socket` set, the pod was Ready after 4 seconds and the three geos were ready within 10 seconds.
- A message action's click opened the dialog with the receiver's text, and the install answered. The reply frame with `protocolVersion` and `envelopeId` is what Microsoft accepts.
- A personal message and a channel mention were answered.
- After the receiver's pod was deleted, the new pod's three ticket requests were refused once, by the broker, with a 401 and the detail "caller could not be authenticated". The receiver retried after about one second and the three geos were ready about 6 seconds after the old pod went. The 401 in the first run was likely the broker's as well; that run's log carried no detail.
- The broker's pod was deleted while a message was sent every few seconds. The sockets stayed up, no reconnect was counted and no message failed at the relay. The next ticket replacement went through the new broker pod. No message met the broker while it was down, so again no activity got a 502 reply frame.
- Two rounds of ticket replacement ran with no reconnect.
- After the switch back at Microsoft, the sockets were closed within about a minute with WebSocket close code 1000, and each geo was then refused once a minute.

The group chat and the card press were not run in either run.

## 5. Decisions

These were agreed before this document was written.

- Socket mode is an option beside the HTTPS endpoint. HTTPS stays the default.
- The outbound connection lives in the existing Go receiver.
- The broker makes the one call that needs the bot's token and hands back only its answer. Nothing outside the broker holds the bot's secret or a Bot Framework token.
- The HTTPS-path improvement is done first.
- The switch-over gap in section 8 is accepted and stated on the setup page. Socket mode does not keep the public listener open while it waits for its first socket.
- The receiver is ready when at least one geo is connected.
- The reachability check in section 6 is a script the admin runs by hand.
- The receiver uses a SignalR client of our own, not a third-party library.
- Operator golden files are left out of this change. A follow-up pull request adds the receiver's golden file.

Microsoft's SDK in a Python container beside the receiver was considered and set aside. Section 11 says why.

## 6. Phase 0: the HTTPS path

Two parts, both small, neither depending on socket mode.

A worked example on the Teams setup page: one complete path for GKE, with a reserved address, a Google-managed certificate and a Gateway or Ingress, written so each value is named once. The generic Ingress snippet stays in the guide for other clusters.

A check that answers "can Microsoft reach this address, and if not, which step is wrong". It is a script, `scripts/installer/check_teams_endpoint.sh`, that the admin runs by hand from a machine outside the cluster, before the address is given to Microsoft. The setup page names it. It prints one `PASS`, `FAIL` or `SKIP` line per check, each `FAIL` with what to fix. A failed DNS check skips the rest; otherwise one request serves the other three, and a check that cannot run because an earlier one failed prints `SKIP`.

| Check       | Passes when                                                                                                             | A failure means                                                                            |
| ----------- | ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| DNS         | The host name resolves to a public address, asked of a public resolver when `dig` is installed.                         | The record is missing or points at a private address.                                      |
| Certificate | The certificate is valid for the host name and chains to a root the machine trusts.                                     | Nothing answers on port 443, or the certificate is missing, for another name or untrusted. |
| Expiry      | The certificate has more than 14 days left.                                                                             | The certificate has ended or is about to.                                                  |
| Route       | A `POST` with no token to `/api/v1/teams/events` is answered 401 with `WWW-Authenticate: Bearer realm="teams-inbound"`. | Something other than the receiver answered. The line names the likely cause.               |

The Route check relies on the receiver's exact refusal, which no other component produces. The script reads no install state and no credential and makes no call to Microsoft, so the receiver does not change.

Whether Microsoft itself reaches the receiver is not part of the script, which runs before Microsoft has the address. The setup page covers it as a step after the messaging endpoint is set and a message is sent: the admin reads the receiver's counters. `kubeagents_teams_inbound_requests_total{outcome="accepted"}` growing means activities arrive and are taken. `kubeagents_teams_inbound_refusals_total{reason="token"}` growing means Microsoft's tokens are refused, so the app id differs. Any other series growing means Microsoft reaches the receiver and the activity stopped later: the `reason` label on the refusals counter says where, for example `tenant` for a tenant id that differs from the install's. `reason="no_bearer"` says nothing about Microsoft: the script's own request with no token is counted there. When no series of `kubeagents_teams_inbound_requests_total` grows after the message is sent, nothing has arrived, so the messaging endpoint in Azure is wrong. The counters are on the status port 9094, which admits only the collector's namespace, so the admin reads them with a metrics query or a port-forward to the pod.

## 7. Socket mode: the design

### The setting

`TeamsInboundSpec` gains one field.

```yaml
spec:
  integration:
    teams:
      inbound:
        enabled: true
        delivery: socket # https (default) or socket
```

`delivery` is an enum with the default `https`. It has meaning only where `inbound.enabled` is true, and the existing rule on `inbound.enabled` (Teams enabled, tenant in GUID form) covers it. The chart exposes it as `platformAgent.integration.teams.inbound.delivery`.

The admin also switches the bot's delivery method at Microsoft. The install cannot do that for them: it is a setting on the bot's registration, changed in the Teams Developer Portal or with the Teams CLI under the admin's own sign-in.

### What the operator renders

The same Deployment, ServiceAccount and image. In socket mode the operator:

- sets `TEAMS_INBOUND_DELIVERY=socket` on the receiver;
- renders no Service for port 8100, since nothing routes to it, and removes the one it rendered earlier;
- drops the NetworkPolicy's ingress rule for port 8100 and keeps the one for the status port;
- keeps the egress rules as they are. Outbound 443 to public addresses is already allowed, and the proxy rules already apply.

Removing the Service on a switch from `https` to `socket` is new operator behaviour: today the reconcile applies the receiver's objects and removes them only when the receiver is turned off.

The broker needs no new environment. The caller binding the operator already sets for the receiver (`CREDENTIAL_PROXY_TEAMS_INBOUND_AUDIENCE`, `CREDENTIAL_PROXY_TEAMS_INBOUND_CALLERS`) confers the `teams-inbound` role. Admitting the new route is a code change in the broker, where that role is held to one exact path and method today.

### The connect call goes through the broker

The broker gains one route.

`POST /v1/chat/teams/socket` with the body `{"geo": "amer"}` and, when replacing a socket, `"replaces": "<connection id>"`.

The broker:

1. admits the `teams-inbound` role alone, by `POST` only. Only the receiver opens sockets, so the consumers' roles, which the other Teams routes admit, are refused here. The `teams-inbound` role is then held to two exact paths and stays refused everywhere else;
2. refuses a `geo` outside the three Microsoft names, and a `replaces` value that is not a plain token of bounded length;
3. calls `POST https://{geo}.botapi.skype.com/v3/websockets/connect` with its cached Bot Framework token, through the opener that refuses redirects, adding `x-ms-socket-replaces-connection-id` when `replaces` is given;
4. checks the answer: `url` is https, has no userinfo, and its host is under `service.signalr.net`; `accessToken` is a non-empty string; `expiresIn` is a positive number;
5. answers `{"url", "accessToken", "expiresIn", "protocolVersion"}` and nothing else.

Microsoft's failures pass through as distinct answers the receiver can act on: 401 and 403 as a refusal with Microsoft's message, 429 with its `Retry-After`, 503 as temporary. The broker logs the geo and the outcome. It never logs the access token or the URL's query.

The host name `botapi.skype.com` is new to the broker. It is used for this one path and is not added to the list of service URLs the relay trusts for activities.

What crosses the pod boundary is the one-socket access token. Section 9 says what a holder can do with it.

### The socket in the receiver

In socket mode the receiver starts no public listener and no signature verifier. It keeps its status listener.

It runs one supervisor per geo. Each supervisor loops through the same steps.

1. Ask the broker for a ticket for its geo, under the projected ServiceAccount token.
2. Negotiate with the SignalR service at the ticket's URL, following a negotiate redirect only to a host under `service.signalr.net`, then open the WebSocket and complete the JSON hub handshake.
3. Wait up to 30 seconds for `SocketReady` and keep its connection id. Without it, close and start again.
4. Serve `Activity` calls until the socket closes or its replacement is due.
5. Replace the socket 60 seconds before the ticket expires: ask for a ticket naming the old connection id, bring the new socket to ready, then keep the old one for 5 more seconds and until its calls in flight are answered.
6. After a close, start again with a new ticket. The wait between attempts is 1, 2, 4 and 8 seconds, then 15, each with jitter.

A ticket is good for one socket. The supervisor never reuses one.

During a replacement two sockets are open in the geo. An activity that arrives on both must be handled once. The gateway drops a repeated activity id today. The Planning Agent's adapter does not, so the socket-mode change adds the same check there, bounded to the most recent ids.

Microsoft sends a `SocketClosing` notice before some closes. The supervisor acts on its code: `Replaced` needs nothing; `TokenReused` and `NoIdentity` mean a new ticket; `SocketModeDisabled` means the bot is no longer in socket mode.

The numbers above are Microsoft's recommended client settings. They are named constants in the receiver.

### When Microsoft refuses the connect call

Microsoft answers 403 when socket mode is not on for the bot. Its page says: "Stop retrying on `401` or `403`, which you need to fix". The receiver does not stop on either. It retries that geo once a minute and logs the refusal once per interval.

The reason is the switch-over. The admin turns the setting on in the install and then at Microsoft, in either order, and the receiver has to pick up the second step without a restart. One call a minute per geo is the cost.

The broker answers 401 or 403 in two cases, and the receiver tells them apart by the answer's body. A refusal the broker relays from Microsoft carries Microsoft's status under `teams`. A refusal of the broker's own carries none: the receiver's ServiceAccount token was not authenticated, the token could not be held to the receiver's pod, or the caller's role is not admitted on the route. The receiver logs the second kind in the broker's words and counts it under `ticket_failed`.

Only Microsoft's 403 gets the slow retry from the first attempt. Any other refusal, Microsoft's 401 or one of the broker's own, can pass by itself, as the live test showed at pod start. The receiver retries it after 1, 2, 4, 8 and 15 seconds, and once a minute after that. A socket that comes up starts the count again.

### One activity

Microsoft's `Activity` call carries an envelope. Its `payload` is the activity exactly as the HTTPS endpoint would receive it. Its `headers` hold what the HTTPS request's headers would be, without `Authorization`.

The receiver applies the checks that still apply, in the same order as today, with the `botKey` check in the place the signature check has: payload size, JSON object, the envelope's `botKey`, channel `msteams`, tenant. It then forwards the payload to the broker's `/v1/chat/teams/events` with the same bounds as today, 5 seconds, or 4 for a message action's click. From the broker on, nothing differs: the same queue, the same intake checks, the same pull by the gateway or the Planning Agent.

The reply frame goes back on the same call. It carries `protocolVersion` 1, the envelope's `envelopeId`, the `status` as a number, and for an invoke the `body` as the JSON object the HTTPS endpoint would return. Microsoft's page gives this shape and says a reply without the version or with another `envelopeId` counts as a failed delivery.

| Outcome                          | Reply frame                                                       |
| -------------------------------- | ----------------------------------------------------------------- |
| Queued, not an invoke            | status 200                                                        |
| Queued, a message action's click | status 200 with the same fixed dialog body the HTTPS path returns |
| Refused by a check               | status 403, counted and logged as a refusal                       |
| Broker queue full                | status 503                                                        |
| Broker unreachable or slow       | status 502                                                        |

Microsoft sends the next activity without waiting for the previous reply, so the receiver handles calls concurrently, with a bound on calls in flight per socket.

The live test showed the dialog for a message action's click answered with this frame. What Microsoft does with an activity whose reply is 502 or 503 is unverified.

### What replaces the signature check

On the HTTPS path the receiver trusts an activity because Microsoft signed the request. On a socket there is no signature per activity. Microsoft's page says: "You don't need to validate activities on the socket: ACS authenticated your agent when it connected, and only ACS can send on the socket."

The trust then rests on three things the design controls. The ticket came from Microsoft's connect endpoint, reached by the broker over TLS with redirects refused. The socket URL is the one that ticket carries, is held to hosts under `service.signalr.net`, and is reached over TLS with the system roots, or the install's proxy bundle where one is set. The envelope's `botKey` is the install's own app id, which the receiver checks.

The tenant check and the channel check stay, as does the broker's own tenant check at intake.

### The SignalR client

The receiver needs a small part of SignalR: negotiate, the JSON handshake, pings, an invocation from the server answered with a completion, and close.

The receiver uses a client of our own for that part, over `gorilla/websocket`. That module is already in `a2a/go.mod` as an indirect requirement and becomes a direct one. It dials through the proxy the environment names, which the receiver's pod already gets where `spec.proxy` is set.

The Go SignalR library `github.com/philippseith/signalr` was considered and set aside. Section 11 describes it.

### Replicas and rollouts

The receiver runs one replica with the `Recreate` strategy. On the HTTPS path a rollout is a short refusal that Microsoft's delivery tolerates. On a socket, a rollout is a period with no socket connected. Microsoft's page says it "won't deliver any activities to your agent until it establishes a socket connection". Whether those activities are held or lost is not stated.

This design keeps one replica and `Recreate` for socket mode, and measures the gap live before deciding anything further. Two overlapping pods would need answers this design does not have yet: Microsoft's socket limit per region, and whether an activity goes to one open socket or to all of them. The gateway drops a repeated activity id, and the Planning Agent's adapter does once the socket-mode change adds the check.

## 8. Switching between the two methods

From HTTPS to socket mode:

1. Upgrade to a release with socket mode and set `inbound.delivery: socket`. The receiver restarts, asks for tickets, and is refused once a minute.
2. Switch the bot to socket mode at Microsoft. Within about two minutes the receiver's next attempt succeeds.

Between the two steps Teams is silent: the public port is closed and the bot still delivers to it. The receiver's pod is NotReady for that whole gap, since no geo is connected. Doing the steps in the other order has the same gap. The setup page states the order and the gap.

Back to HTTPS:

1. Switch the bot to "HTTPS endpoint" at Microsoft. The saved address is reused.
2. Set `inbound.delivery: https`. The receiver restarts with its public listener, Service and ingress rule.

An admin who never used the HTTPS path has no saved address and no route, and would do the HTTPS setup from the start.

Rolling back to a release without the field while the bot is still in socket mode leaves Teams silent: the older receiver listens on HTTPS and Microsoft delivers only to sockets. Switch the bot back to "HTTPS endpoint" at Microsoft first, then roll back.

Upgrade needs nothing from an install that does not set the field. The upgrade table gets a row that says so, and that socket mode needs the broker and the receiver on the same release.

## 9. Security

The bot's secret and its Bot Framework token stay in the broker. That is the point of the shape chosen.

The one-socket access token crosses to the receiver. A holder can open one socket in one geo and, until the token expires, receive the bot's inbound activities there and answer their reply frames. A holder cannot send as the bot, call the Bot Framework API, or mint anything. The token is single use: once the receiver has opened its socket, a second use is refused by Microsoft with `TokenReused`.

The receiver already sees every inbound activity, so the token gives its pod nothing new. The new exposure is the hop between broker and receiver, which is in-cluster, authenticated by the projected token, and limited by the broker's NetworkPolicy to named peers.

The `teams-inbound` role grows from one path to two. It still cannot pull the queue, settle a receipt, or call the outbound API.

The broker admits that role to `POST /v1/chat/teams/socket` whatever the delivery setting, and puts no rate bound on the route. Each call makes one connect request to Microsoft under the bot's token. A compromised receiver could spend the bot's quota at Microsoft that way. It gets a ticket only while the bot is in socket mode at Microsoft. The preview accepts this. The only bounds are the receiver's own retry schedule and Microsoft's rate limiting.

A socket carries no signed token per activity, so on the socket path the receiver cannot run two checks the HTTPS path runs: the token's `serviceurl` claim matched against the activity's `serviceUrl`, and the signing key's endorsement for the activity's channel. Three receiver checks remain: the envelope's `botKey` against the app id, the channel and the tenant. The Bot Framework host allowlist on `serviceUrl` also remains. The broker applies it at intake, the gateway and the Planning Agent's adapter apply it to each activity they pull, and the broker applies it again to every outbound call. The bot's token therefore goes only to a Bot Framework host. Which allowed host an activity names is not bound. An activity's authenticity on the socket path rests on the TLS connection opened with Microsoft's one-socket ticket.

Socket mode removes the install's one port open to the internet. With `delivery: socket` nothing accepts a connection from outside the cluster.

The receiver's logging rule extends to the new values: no access token, no socket URL query, no activity body. A connection id may be logged; it identifies a socket and grants nothing.

The broker reaches one new host and the receiver one new family of hosts. Neither is taken from input: the broker builds the connect URL from a fixed geo name, and the receiver accepts only a socket URL under `service.signalr.net`. That suffix check bounds where the receiver dials and does not show who answers there, because the domain is shared by every Azure SignalR Service customer. What the receiver relies on is that the URL came from Microsoft's connect endpoint, over TLS, through the broker.

## 10. What a person sees when it breaks

| Failure                                    | What happens                                                                                                                                                                                                                                                   | What tells the admin                                                                                                                                                                         |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The bot is not in socket mode at Microsoft | Every geo is refused once a minute. Teams is silent. When the bot is switched away while sockets are open, Microsoft closes them within about a minute, with WebSocket close code 1000 and no `SocketClosing` notice in the live test, and the refusals start. | The receiver logs Microsoft's own message, "Socket mode is not enabled for this bot." The connect counter grows under `refused`, the state gauge is 0 in every geo, and the pod is NotReady. |
| One geo cannot connect                     | Conversations homed in that geo go unanswered and the others work. This is an assumption about Microsoft's routing (section 14).                                                                                                                               | The per-geo state gauge is 0 for that geo.                                                                                                                                                   |
| The broker restarts                        | Open sockets keep working. Activities that arrive while it is down get a 502 reply frame. New tickets fail until it is back.                                                                                                                                   | The receiver's relay-failure counter, as today.                                                                                                                                              |
| The receiver restarts                      | No socket from the old pod's end until the new pod connects. In the live test the new pod started 25 seconds after the old one was deleted, and messages sent meanwhile were not delivered afterwards.                                                         | The gap measured in section 12 goes on the setup page.                                                                                                                                       |
| A ticket request is refused at pod start   | In the live test the new pod's first requests got a 401 with no detail and the next attempt succeeded. The receiver retries after 1, 2, 4, 8 and 15 seconds, then once a minute.                                                                               | The log says whether Microsoft or the broker refused. The connect counter grows under `refused` for Microsoft and `ticket_failed` for the broker.                                            |
| The proxy blocks WebSocket                 | Tickets succeed and sockets fail to open.                                                                                                                                                                                                                      | The connect counter grows under `socket_failed`, with the proxy's status in the log.                                                                                                         |
| The broker's queue is full                 | The reply frame is 503.                                                                                                                                                                                                                                        | The receiver's `queue_full` outcome, as today.                                                                                                                                               |
| Microsoft changes the protocol version     | The receiver refuses a ticket or frame whose `protocolVersion` is not 1 and logs it.                                                                                                                                                                           | A distinct log line and counter label, so the cause is not mistaken for a network fault.                                                                                                     |

Metrics, in the receiver's existing namespace `kubeagents_teams_inbound`:

- `socket_state{geo}`: 1 while that geo's socket is ready.
- `socket_connects_total{geo, outcome}`: `ready`, `refused`, `rate_limited`, `ticket_failed`, `socket_failed`, `no_ready`.
- `socket_closes_total{geo, code}`: Microsoft's closing code, or `none`.
- The existing `requests_total{outcome}` and `refusals_total{reason}` count socket activities under the same labels. `reason` gains `bot_key`.

Readiness in socket mode is "at least one geo is ready". The per-geo gauge carries the finer state, and the scrape object the chart already ships collects it.

## 11. Alternatives considered

Microsoft's SDK in a Python container beside the receiver. Microsoft would own the protocol client and its edge cases. The SDK accepts a token provider in place of the secret, so the secret could stay in the broker. But the SDK then holds a Bot Framework token, good for about an hour and able to send as the bot, outside the broker. It also adds a second runtime to the receiver and, at version 2.2.1, 35 packages to keep patched. The SDK's socket mode is itself marked experimental. Set aside for the token outside the broker.

A third-party tunnel. Nothing inbound is opened, and the dev install runs this way. Every Teams message would pass through the tunnel provider, and the admin needs an account there. Not something to make a supported path.

The operator renders the route and certificate. This removes hand-written YAML and keeps the public address. Clusters differ in ingress class and certificate source, so it would support some and not others. Phase 0's worked example covers the common case at a fraction of the cost.

The installer sets up the route on GKE. The same idea outside the operator, and GKE only.

A Go SignalR library exists, `github.com/philippseith/signalr`, with a client and a server. Its message loop is shared by both, and its source answers an invocation that carries an id with a completion holding the method's return value, which is the one feature this protocol turns on. It would be a new dependency from a small project, and that support was read from its source and never run against Microsoft's service. Set aside for the client of our own in section 7.

The reachability check as a step of the installer's verification. At install time the DNS name and the certificate are often not ready. The step never runs again unless the installer is re-run, and it misses installs made with the chart or GitOps. Set aside for the script run by hand in section 6.

The reachability check as a status condition on the `PlatformAgent`. The operator would call the public address from inside the cluster, which can answer differently than from outside because of internal DNS or hairpin routing. It adds an API field that then has to be kept. Set aside for the script run by hand in section 6.

Wait until socket mode is generally available. The cautious choice. Rejected because the option is off by default, labelled a preview, and reversible by one setting.

## 12. Tests

Unit tests in `a2a/teamsinbound` run against a fake SignalR server and a fake broker, in the style of the existing rig: ready within the bound and not; an activity queued and answered; the message action's dialog body; each refusal; the replacement before expiry with calls in flight; each closing code; the retry schedule; a 403 retried once a minute; a ticket never used twice; a socket URL outside the allowed hosts refused.

Broker tests cover the new route: each role admitted and refused, each bad `geo` and `replaces`, the answer cut to four fields, a socket URL on another host refused, Microsoft's failures mapped, and no token in any log line.

Operator golden files are left out of this change. A follow-up pull request adds the receiver's golden file, covering both values of `delivery`: the Service and the ingress rule present for `https` and absent for `socket`.

A client of our own carries one risk the unit tests cannot cover by themselves: they run against a fake that we also write, so they catch only what we thought of. Four measures narrow it.

- The fake replays sessions recorded from Microsoft's own SDK against the real service: the negotiate answers, the handshake, `SocketReady`, activities, a replacement and a close. The recordings are captured once, with ids and tokens removed, and kept beside the tests.
- The supervisor follows the SDK's lifecycle step for step, and its tests cover each case the SDK's own socket-mode tests cover.
- Before the pull request merges, socket mode runs on the dev install for a day, across more than a hundred replacements, with a message sent on a schedule and the count received compared with the count sent.
- The receiver counts replacements and reconnects, so a loss in the field shows up beside a number that explains it.

The live plan covers what the spike did not, except two clients at once and load, on the dev install with the test tenant:

1. A channel mention, a group chat if the tenant allows one, and a personal chat.
2. A card press and a message action's click, with the dialog shown.
3. A run longer than one ticket lifetime, with messages sent across a replacement.
4. A receiver restart with messages sent during it, to measure the gap and learn whether Microsoft holds them.
5. A broker restart with sockets open.
6. Each geo blocked in turn.
7. The switch from HTTPS and back, timed.

The live tests of 2026-12-06 and 2026-12-07 (section 4) ran part of the plan, and the run of 2026-12-08 to 2026-12-09 most of the rest.

- Item 1: the channel mention and the personal chat passed. The group chat was not run.
- Item 2: the message action's click ran and failed at the dialog. On the corrected build, on 2026-12-07, the dialog opened and the install answered. The card press ran on 2026-12-09: a button on an earlier card was pressed and the card showed its result.
- Item 3 passed: six messages across a replacement, all answered.
- Item 4 ran twice. The first run had about 88 seconds without a socket, 60 of them the refusal delay after the 401 at start, and the messages sent in the gap were not delivered afterwards. On the corrected build the gap was about 6 seconds, with the broker's 401 retried after one second.
- Item 5: the sockets stayed open through the broker's restart in both runs. In the second, no message sent across the restart failed at the relay, and the next replacement went through the new broker pod. No activity got a 502 reply frame in either run. On 2026-12-09 the broker pod was deleted while messages were being sent: it was away for about 16 seconds, eight activities got a 502 or 503 reply frame, and Microsoft delivered them again once the broker was back (about 41 messages sent, 49 deliveries at the receiver, 41 handled). The sockets stayed open.
- Item 6 was not run. The install has no setting that keeps one geo from connecting, and a NetworkPolicy cannot match a host name.
- Item 7 ran: from `delivery: socket` to three ready geos took 11 seconds, and Microsoft closed the sockets within about a minute of the switch back.

The day-long run and the recordings were made on 2026-12-08 and 2026-12-09, after the pull request opened.

- Recordings: Microsoft's SDK (`microsoft-teams-apps` 2.2.1) ran as the bot against the service, alone (27 sockets over 73 minutes) and beside the receiver (6 sockets over ten minutes, one message). The SDK replaces a socket 60 seconds before its 600-second ticket expires, opens the new one and then closes the old one itself, and no `SocketClosing` was sent. One session, with a message and a replacement, is kept beside the tests with ids, names and tokens replaced, and the replay test plays it.
- Day-long run: a sender posted one personal message every two minutes for 17 hours, 511 in all. The broker accepted 510, each once; the one other went to the SDK, connected as a second client at the time. The sockets stayed in socket mode for 24 hours, across 158 or 159 replacements in each geo. The replacements span two receiver pods, 75 per geo on the first, because the cluster replaced a node during the night; the new pod had all three geos ready about 6 seconds after it started and no message was missed.
- Two clients at once: Microsoft accepted both and delivered each message to exactly one of them.
- A burst: 30 personal messages in 27 seconds were each accepted once.
- Two drops, both recovered without a lost message: a normal close by Microsoft (ready again after 1.8 seconds) and a socket that timed out (ready again after 3.6 seconds).

The group chat has not been run in socket mode: the test tenant has none.

## 13. Order of the work

Two pull requests, then a follow-up for the receiver's golden file. The two do not depend on each other and can be open at the same time.

1. The HTTPS path: the worked example on the setup page and the reachability check.
2. Socket mode: the broker's connect route, the SignalR client and the socket supervisor in the receiver, the `delivery` field with the operator's rendering and the chart value, the repeated-activity check in the Planning Agent's adapter, and the docs (the setup page's section "Without a public address (preview)", the spec's Teams section, the guide and the upgrade row).

The second is one pull request so that it is live-tested as a whole before it opens. The receiver's socket does nothing until the field turns it on, and only a receiver in socket mode calls the broker's route; the live plan in section 12 needs all three.

## 14. Open questions

1. Does Microsoft hold or drop activities while no socket is connected? In the first live run, activities sent during about 88 seconds with no socket were not delivered afterwards. The second run's gap was about 6 seconds and did not answer the question. Until a run shows otherwise, one replica with `Recreate` loses what is sent during a restart, and the setup page has to say so.
2. What does Microsoft do with an activity whose reply is 502 or 503? No activity got either in the live runs. The dialog for a message action's click is settled: it failed on a reply frame without `protocolVersion` and `envelopeId`, and opened in the second run once the receiver sent both, with the `body` as a JSON object.
3. What is Microsoft's socket limit per region, and does an activity go to one open socket or to all of them? The live plan does not cover this. A second replica needs the answer first.
4. Microsoft's page says socket mode is "only available for newly created bots and agents", yet the test bot, created weeks earlier, was accepted. Whether an older bot is always accepted is unknown.
5. Does Microsoft deliver a conversation's activities only to the socket of its home geo? Section 10 assumes so. Blocking each geo in turn would test it; the live runs could not, because the install has no way to block one geo.
6. Why does the broker refuse a new receiver pod's first ticket requests? The second live run showed the 401 at pod start is the broker's, "caller could not be authenticated", and passes within about a second. The broker's 401 covers a token it could not hold to the receiver's pod, which includes a pod the API server does not yet list an address for. The run did not confirm that this is the cause.
