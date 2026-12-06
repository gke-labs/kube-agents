package controller

// The PlatformAgent's status conditions as the CRD reference page documents
// them (docs/site/src/content/docs/operator/platformagent-crd.md, the table
// under status). scripts/generate_docs.py renders the table from this slice
// through scripts/gen_condition_docs.go, which reads this file's syntax rather
// than importing the package, so every value here must be a string literal or
// a string constant of this package. The page and the controller cannot drift:
// TestEveryWrittenConditionIsDocumented fails when the controller writes a
// condition type that has no entry here, and docs-check fails when the page
// differs from what this renders. Add a row here with the constant the
// controller writes, then run `make docs-generate`.
//
// Written says when the condition is present; Meaning says what it holds and
// what to do about it. Both are markdown, rendered into a table cell as they
// stand. A Meaning that contains {reasons} has it replaced by the entry's
// Reasons, rendered as a code-spanned list ("`A`, `B` or `C`"). Reasons is a
// package-level []string variable, named rather than written inline.

// conditionDoc is one row of the page's conditions table.
type conditionDoc struct {
	Type    string
	Written string
	Meaning string
	Reasons []string
}

// degradedConditionReasons are the reasons the Degraded condition carries,
// for its row, in the order updateStatusReady ranks them. A parked pass reads
// this order (degradedRanksAbove) when following poller-owned Degraded reasons
// (A2ABusStreamsMissing, SlackConnectionFailed and
// A2ABusServerOutsideMetaGroup), so a new reason goes where
// the chain puts it. Listed by constant, so a renamed reason fails to compile;
// a new reason has to be added here by hand (the writer passes it as a value,
// which the completeness test cannot follow).
var degradedConditionReasons = []string{
	conditionReasonInvalidGitRepoURL,
	conditionReasonCorruptManagedRepos,
	conditionReasonMinterPruningHeld,
	conditionReasonA2ABusStreamsMissing,
	conditionReasonA2AGatewayWaitingForTasks,
	conditionReasonSlackConnectionFailed,
	conditionReasonA2ABusServerOutsideMetaGroup,
	conditionReasonA2ABusVersionHopStuck,
	conditionReasonInvalidCredentialProxyResources,
	conditionReasonInvalidAgentAPIAuthResources,
	conditionReasonInvalidShellSandboxResources,
	conditionReasonInvalidCredentialProxyExec,
	conditionReasonInvalidKanbanAdmission,
	reasonRBACIncomplete,
}

// platformAgentConditionDocs is the table, in page order.
var platformAgentConditionDocs = []conditionDoc{
	{
		Type:    readyConditionType,
		Written: "Always",
		Meaning: "Tracks `phase`; its `reason` and `message` carry whatever the reconcile is waiting on, including the reasons that park `phase: Degraded` (`ReservedServiceAccountName`, `RuntimeClassNotFound`, `ShellSandboxCannotBeDisabled`, `UniverseDomainMismatch`, `ForbiddenVolumeMount`, `EgressAllowlistRefused`, `ShellSandboxKeysMissing`, and `A2AProvisionFailed`). [What `Ready` reports](#what-ready-reports) says what `UniverseDomainMismatch`, `ShellSandboxKeysMissing`, and `A2AProvisionFailed` mean and how a failed provisioning Job is cleared. Under `spec.deployment.scaleToZero: true` it reads `False` with reason `ScaledToZero` beside `phase: Paused` once the gateway has no ready replica; the same section says when. With the A2A gateway's election on, the gateway counts as ready only while its elected leader is, after a 30-second grace from the leader's election; with no current leader (no holder, its pod gone, or a holder that stopped renewing) it counts its ready replicas.",
	},
	{
		Type:    degradedConditionType,
		Written: "Only while degraded",
		Meaning: "Something in the spec, cluster state, or operator install cannot be honoured. `Reason` is one of {reasons}; [What `Degraded` reports](#what-degraded-reports) says what each means. The refusals above ride the `Ready` condition instead of this one.",
		Reasons: degradedConditionReasons,
	},
	{
		Type:    busCredentialsReadyCondition,
		Written: "While a callout Deployment exists",
		Meaning: "Whether every replica the callout Deployment asks for is ready, and therefore both serving an identity map and attached to the bus. `Reason: CalloutServing` (`True`), `CalloutUnavailable`, or `CalloutAbsent`. The operator's own gates do not read it, and it reads `False` with `1 of 2 replicas ready` while the gateway exists and dispatches; [What `BusCredentialsReady` reports](#what-buscredentialsready-reports) has the gate it differs from.",
	},
	{
		Type:    dispatcherJobModeCondition,
		Written: "While the operator runs the profile dispatcher (on by default; `operator.profileDispatcher.enabled`) with the chart's `A2A_DISPATCHER_JOB_POLICY` signal set, from the first pass that reaches the dispatcher",
		Meaning: "Whether the dispatcher runs profile tasks as Jobs: unattended ones, and permit-carrying ones at any tier. `Reason: InPlace` (`True`), `PolicyMissing`, `NamespaceNotSelected`, `NamespaceNotReady`, `ForeignJobTemplate`, or `GrantFailed`; [What `DispatcherJobMode` reports](#what-dispatcherjobmode-reports) has each.",
	},
	{
		Type:    a2aConsoleCondition,
		Written: "While the PlatformAgent carries kubeagents.x-k8s.io/network-policy-enforcement: absent-accepted",
		Meaning: "`status: False`, `Reason: NetworkPolicyNotEnforced`, with a Warning event: the A2A console requires NetworkPolicy enforcement, so the operator runs no `<agent>-a2a-console`. Removed once the annotation is gone: the cluster enforces NetworkPolicy and the installer has run again, or, on a direct Helm install that set it, it is removed from `platformAgent.annotations`.",
	},
	{
		Type:    sessionHarnessCondition,
		Written: "While spec.harness.sessionWorker.type names a harness this operator doesn't render",
		Meaning: "`status: False`, `Reason: SessionHarnessNotSupported`, with a Warning event: the CRD admitted a session harness this operator doesn't know (after a rollback, for example), so the operator doesn't pass it to the gateway and session pods run the default harness, `core-agent`. Removed once the value is supported or unset.",
	},
	{
		Type:    runClaimsCondition,
		Written: "While spec.harness.tuning.runClaims is true",
		Meaning: "Whether the operator renders `A2A_MINT_RUN_CLAIMS` on the A2A gateway, which then mints run claims and session turn credentials. The gateway and the credential-proxy broker must both be at a release that ends a session turn credential with its turn, or later, and tags can't be compared as versions. `True`, `Enabled`: both images are the ones the operator derives from its own image (`OPERATOR_IMAGE`, which must match the image the operator runs; a mirror prefix included), or the annotation `kubeagents.x-k8s.io/run-claims-images-verified` lists both rendered refs, comma-separated. `False`, `ImagesOverridden`, with a Warning event: `A2A_GATEWAY_IMAGE`, `CREDENTIAL_PROXY_IMAGE`, `PLATFORM_AGENT_IMAGE` or `spec.deployment.image` renders an image other than the derived one; the message names it and its ref. `False`, `VersionUnknown`, with a Warning event: `OPERATOR_IMAGE` is unset, pinned by digest alone, or differs from the image the operator runs, or the operator couldn't read its own pod. A refusal renders no env; the message gives the fixes: remove the override (or make `OPERATOR_IMAGE` match), or set the annotation to the refs it quotes. Removed when the field is off.",
	},
	{
		Type:    dispatcherCeilingCondition,
		Written: "While the profile dispatcher is switched on",
		Meaning: "How the dispatcher's identity-map entry and its config compare with what one shard and one ConfigMap can hold. `WithinBudget` (`True`); `NearBudget` (`True`), past four fifths of either, with a Warning event; `ProfilesRefused` (`False`), with a Warning event: the newest profiles aren't bound and the dispatcher serves the rest; `OverBudget` (`False`), with a Warning event, only from draining profiles: no dispatcher until their drains run out. About 650 profiles at two tiers; the config fills first only for profiles that declare many parameters.",
	},
	{
		Type:    a2aIdentityMapAppliedConditionType,
		Written: "Once the operator renders an identity map",
		Meaning: "Whether the auth callout took the identity map this operator rendered, read from every Ready callout pod's `/status` by pod IP, again every 30 seconds while unsettled. `True`, `Serving`: every Ready pod answered and serves it. `False`, `Refused`: a pod refused it and serves its previous map, which can be wider; the message quotes the refusal. `False`, `Pending`: a pod is still on an older map or mid-way through its shards. `Unknown`, `StatusUnreadable`: a Ready pod didn't answer and may hold a refusal, so turning to it is a Warning event (a NetworkPolicy on the callout must admit the operator). `Unknown`, `NoReadyCallout`: no pod is Ready. Removed when the A2A stack is off.",
	},
	{
		Type:    inferenceKeysServedCondition,
		Written: "While the namespace runs the inference gateway (the `litellm` Deployment)",
		Meaning: "Whether every Ready inference gateway pod has loaded the caller keys the operator mints, one per caller class: `agent`, `a2a-session`, `curator`, and `tier-<tier>` for each AgentProfile tier in use. Each key is in Secret `<name>-inference-key-<class>`, a tier's in the profile namespace, and the `litellm-caller-keys` Secret lists their SHA-256 digests. These names are reserved for the operator: it records the UID of each Secret it creates in `status.inferenceKeys`, and replaces any other Secret it finds at one of them, with an `InferenceKeySecretReplaced` Warning event naming it, so its key never reaches the map. After a rollback to a release that drops that record, every key is replaced once and the condition comes back on a later pass. A pass that finds the condition `True` marks each class's key Secret with the annotation `kubeagents.x-k8s.io/inference-key-served-sha256`, and from the next pass the class's callers send their key ([which key each caller sends](/kube-agents/concepts/inference-gateway/#which-key-each-caller-sends)). The operator also mints a probe key, class `gateway-probe` in Secret `<name>-inference-key-gateway-probe`, which no caller is given and the gateway admits on `GET /v1/models` alone. Every map the operator writes carries a fresh probe key, its digest in the same update and the previous one dropped, so a pod still on an older map refuses it. It sends only the probe key, as `GET /v1/models` by pod IP, to each Ready pod the `litellm` Deployment owns through its ReplicaSet, skipping pods on the host network. `True`, `Served`: every pod answered 200. `False`, `NotServed`: a pod answered something else; the message names the pod and the status, and the operator looks again every 15 seconds, since a pod loads a new map when the kubelet refreshes its mounted Secret. `Unknown`, `ProbeIncomplete`: a pod didn't answer, and the operator looks again every minute. `Unknown`, `NoReadyGatewayPod`: no gateway pod is Ready, and the operator looks again every minute. `False`, `CRDOutdated`: the served PlatformAgent CRD's `status.inferenceKeys` schema isn't current (it lacks the field or its `tierUnboundAt`), so the operator writes no key Secret and no map until the current CRD is applied (Helm doesn't upgrade CRDs on `helm upgrade`); it looks again on its steady interval. `False`, `NotWritten`: the keys or the map weren't written, because another PlatformAgent shares the namespace, the CRD couldn't be read (nothing is written on that pass), a Secret at one of those names is being deleted (the operator creates its own once it's gone), a Secret to replace couldn't be checked against the record as the API server holds it (nothing is replaced on that pass), or an API call failed; the message says which.",
	},
	{
		Type:    a2aCalloutStalledConditionType,
		Written: "While the auth callout Deployment's rollout is past its progress deadline",
		Meaning: "`status: True`, `Reason: ProgressDeadlineExceeded`. The bus applies a config change without waiting for every callout replica to load the current identity map, so until the rollout finishes some connections may be placed by the previous map. Check the `<agent>-a2a-callout` Deployment's rollout (`kubectl rollout status`) and its pods' events. Removed once the rollout completes.",
	},
	{
		Type:    a2aBusImageHeldConditionType,
		Written: "While the bus version guard keeps the bus off the server image the operator would render",
		Meaning: "`status: True`, `Reason: OlderBusImageRefused`. The operator records the newest NATS server version it has rendered for the bus in the `kubeagents.x-k8s.io/a2a-bus-server-version` annotation, before the roll that starts it; with no record, the version the bus StatefulSet runs counts as one. It never applies an older server than that, or an image whose tag doesn't start with a server version, because an older server isn't promised to read a newer one's stores. It keeps the image the StatefulSet already runs if that is the operator's own image repository with a version at or above the record; otherwise it doesn't apply the StatefulSet, and the running bus is left as it is. An annotation that can't be read is treated the same way. This follows an operator rollback to a release with an older bus image, or a bus image (`A2A_NATS_IMAGE`, the chart's `a2aBus.images.nats`) set to an older version or to a reference without a version tag. A digest alone counts as versioned when it is one of the NATS images this operator has pinned; for any other, put the version tag in front of the digest (`<repository>:2.11.17-alpine@sha256:...`), which pins the same image. The record holds only a version, so it can't choose an image. The message names both images and what to do, and a Warning event with the same reason is sent when the message changes. Upgrade the operator, or set a bus image whose tag starts with the recorded version or a later one. Removing the annotation clears the guard; do that only for a bus whose data you can lose. Removed once the operator's image has a versioned tag at or above the record. Only operators from this release on read the record, so it protects rollbacks to this release and later.",
	},
	{
		Type:    a2aBusServerVersionConditionType,
		Written: "With the A2A stack, by each reconcile that renders the bus; absent while the version guard's record annotation can't be read (`A2ABusImageHeld` reports that)",
		Meaning: "The bus's NATS server version and the operator's walk to its own. Upstream supports upgrading a NATS cluster one minor line at a time, and an install can take several operator releases at once, so the operator steps the bus through each listed version above the one it has run (2.11.17, 2.12.15, then its pin, 2.14.10), each a rolling restart, and takes the next step only once every server reports the step's version from `/varz`, the meta group has an agreed leader listing every server as current, every stream's replicas are current by its own leader's report (a one-server bus needs `BusStreamsPresent`), no provision Job runs, and that has held for 4 reads at least 15 seconds apart. It doesn't step during a bus migration, and no migration starts while it steps. `True`, `Current`: the bus is on the operator's version. `False`, `Stepping`: the walk is under way; the message names the version the bus runs and the next. `False`, `HopStuck`: a step's roll finished 15 minutes or more ago and its servers still aren't all current on it; the message names the signal that fails and what to check (the step's image pulled, which a mirrored install needs for every step; a quorum of running, current servers). The bus stays on that version, which upstream supports, and the walk goes on by itself once the step passes; `Degraded` follows with `A2ABusVersionHopStuck` and a Warning Event is sent. `True`, `Pinned`: `A2A_NATS_IMAGE` sets a version other than the operator's (a mirror of the operator's image isn't pinned), which the operator doesn't step; the version guard still refuses an older one. `False`, `BelowSupportedFloor`: that pinned version is below 2.11, upstream's oldest supported line, with a Warning Event. The walk's progress is held in the operator's memory, so an operator restart keeps the step it is on and counts its reads afresh.",
	},
	{
		Type:    a2aProvisionRetryingConditionType,
		Written: "While the current A2A provision Job has failed pods and has neither completed nor failed",
		Meaning: "`status: True`, `Reason: ProvisionJobPodsFailing`. The message names the Job, how many of its pods have failed, and the `kubectl logs` command that shows why. The Job retries up to its `backoffLimit`, which can take over an hour, before it fails and `A2AProvisionFailed` takes over. Not `Degraded`; `BusProvisioned`, `Ready` and the phase are unaffected, because the Job also re-runs on a bus that is already provisioned and a retry can clear by itself (NATS briefly unreachable). A Warning Event is recorded each time the operator sees the failed-pod count rise; it checks every 30 seconds while the Job runs, so pods that fail between two checks share one Event. Removed once the Job is replaced, or once the Job controller decides it has completed or failed, which can be a few seconds before `Complete` or `Failed` appears while its pods terminate. Written and cleared by every pass that renders the stack and reaches a status write, whichever phase it ends on; a pass that stops before then leaves it as it stands.",
	},
	{
		Type:    a2aGatewayConditionType,
		Written: "Only on an install upgraded from an operator that ran the A2A gateway at zero replicas for want of a chat backend: from the pass that scales it back to one replica until that replica is ready. Written and cleared by every pass that renders the stack, whichever phase it ends on (`Ready`, `Provisioning`, or `Degraded` for `A2AProvisionFailed` and `ShellSandboxKeysMissing`), so only a pass that stops before rendering leaves it as it was",
		Meaning: "`status: False`, `Reason: WaitingForReplica`. Every install runs the A2A gateway, on the console door alone when no chat backend is configured. After the upgrade the next pass renders it at one replica, `Ready` waits on it, and the condition clears once a replica is ready. [What `A2AGateway` reports](#what-a2agateway-reports) covers the older `NoChatBackend` reason and the `discord-bot` Secret.",
	},
	{
		Type:    slackConnectedConditionType,
		Written: "While Slack is enabled on the A2A gateway and any scraped gateway pod exports `kubeagents_a2a_gateway_slack_connected` (first poll 30 seconds after operator leader election, then every five minutes); removed when Slack is disabled or after two consecutive polls with no pod exporting the gauge",
		Meaning: "`True`, `SocketModeConnected`: the A2A gateway's Slack Socket Mode connection is up (maximum reading across reporting replicas is `1`; set on the first poll reading `1`). `False`, `ConnectionFailed`: two consecutive polls read `0` across reporting replicas (Slack `auth.test` or Socket Mode is failing); projects onto `Degraded=True` (`Reason: SlackConnectionFailed`) without changing `Ready` or `phase` so an external Slack outage does not take down the console, A2A doors, or gateway PodDisruptionBudget.",
	},
	{
		Type:    busProvisionedConditionType,
		Written: "From the first pass that sees the bus provisioning Job complete, whichever phase that pass ends on; kept through the Job's later re-runs",
		Meaning: "`status: True`, `Reason: ProvisionJobComplete`. The record that lets `Ready` stop counting the Job: the finished Job is removed by its 24 h TTL and rendered again, and a spec edit renders a new one under a new digest, and neither re-run should flip a Ready install to `Provisioning` for the minute it takes. Until this condition exists the Job counts, so an install upgraded from an operator that never counted the Job (one that could read `Ready` over an unprovisioned bus) does not inherit a completion nobody saw. The message names the Job that first provisioned the bus. A re-run that fails is still reported as `A2AProvisionFailed`.",
	},
	{
		Type:    a2aProfileSupervisorFormCondition,
		Written: "`True` once, from the first pass that finds every profile-task reader (the A2A gateway, the agent pod and, with its door on, the MCP server) on this release's image and fully rolled out and the bus provisioning Job that adds the gateway relay's third filter complete; never removed. `False` while this install renders a reader on an image other than this release's (a pinned `spec.deployment.image`)",
		Meaning: "`status: True`, `Reason: SixTokenSupervisorSubject`. The dispatcher writes a profile task's terminal on the six-token supervisor subject (`a2a.tasks.p.<profile>.<task>.supervisor`) instead of the five-token one, and the gateway relay filters both. It is a latch: a later upgrade that rolls a reader again keeps the dispatcher on the six-token form rather than moving it back for the length of the roll. One pass after it is written, the operator renders `A2A_PROFILE_SUPERVISOR_CUTOFF` on the A2A gateway and the MCP server, set to this condition's `lastTransitionTime` plus ten minutes (on an install that latched earlier, that time may already be in the past at the upgrade), and mounts the `<agent>-a2a-profile-names` ConfigMap on both, which rolls each once: past that time they no longer take a five-token terminal as the end of a task addressed to a profile that ConfigMap lists. From the latch the dispatcher no longer falls back to the five-token form when the six-token one is refused, and settles the task without a terminal after its retry bound (`terminal-unpublished`). Each such give-up is logged on the dispatcher container as an `ALERT dispatcher_terminal_unpublished` line naming the profile, tier and task; a log-based alert matches it with `resource.type=\"k8s_container\" resource.labels.container_name=\"dispatcher\" jsonPayload.msg:\"ALERT dispatcher_terminal_unpublished\"`. It means a profile's six-token grant never reached the dispatcher's connection, an install fault, and the requester sees no end until a stop: the gateway ends a task with no events as never started and holds one with executor events as working. Until it is written, the dispatcher writes the five-token form, which every reader watches. `status: False`, `Reason: ReaderNotOnReleaseImage`: the operator renders the reader the message names on an image other than this release's, the hermes-bridge of a pinned `spec.deployment.image`, so the install stays on the five-token form. A later release that drops that form keeps it for this install while this holds. Setting the pin to this release's tag, or removing it, clears it. A reader still on an older release's image, before or during its rollout, writes nothing.",
	},
	{
		Type:    busStreamsPresentConditionType,
		Written: "Once `BusProvisioned` is True",
		Meaning: "Whether the streams and KV buckets the provisioning Job creates are still on the bus, read every five minutes from the bus's metrics exporter on port 7777. `True`, `AllPresent`: every one was seen. `False`, `StreamsMissing`: three polls in a row found the ones the message names missing, and the operator deletes the completed provisioning Job so it runs again and recreates them (`Reprovisioning` while it runs); once `TASKS` is back after a loss, however it came back, the operator restarts the A2A gateway and the agent pod whose client container has been running since before the loss, because their `TASKS` consumers don't come back on their own (`A2ABusClientsRestarted`); one that started since binds by itself, and a restart that fails is retried on every poll, with `Reprovisioning` saying so. A loss of `TASKS` counts once three polls in a row saw it, or once the operator re-runs the Job while it's missing. It's kept in the `kubeagents.x-k8s.io/a2a-bus-tasks-lost` annotation, so removing the re-run record doesn't clear an owed restart; removing that annotation does. Re-runs are at most one per 15 minutes and three per 6 hours, recorded in the `kubeagents.x-k8s.io/a2a-bus-reprovision` annotation. A re-run that completed without bringing some of them back stops the re-runs for exactly those names (`ReprovisionDidNotRestore`), each lifted on its own once seen back or all of them when the annotation is removed. A loss of any other stream is still confirmed and re-run while a stop holds, and its message names the stopped ones. A failed Job is not re-run. While `False`, `Degraded` reads `A2ABusStreamsMissing`. `Unknown`, `DetectionUnavailable`: the bus runs without its exporter ([`A2A_NATS_EXPORTER_IMAGE`](/kube-agents/deploy/docker-images/)). `Unknown`, `ExporterUnreachable`: three polls in a row had no usable answer. No verdict is taken while the bus rolls, converts or provisions, and the condition keeps its last one meanwhile, however long that lasts; the bus's own conditions report the rollout.",
	},
	{
		Type:    busMetaCurrentConditionType,
		Written: "Once `BusProvisioned` is True on a bus of more than one server, by the five-minute bus poll while the bus is settled (no roll, conversion or bus migration; a provisioning Job held or running doesn't stop it, since a roll that re-creates the Job holds it until the meta group forms). Removed on a one-server bus, and while the operator doesn't know its own namespace and service account (it then can't reach the servers)",
		Meaning: "Whether every bus server is in the JetStream meta group, read from each server's `/jsz` on its monitor port (with or without the metrics exporter). `True`, `AllCurrent`: the servers agree on a meta leader that lists every other server as current. `False`, `ServerOutsideMetaGroup`: a server has been outside the meta group for at least 5 minutes, either not listed as current by the leader the others agree on, or with no leader agreed at all. For one stray, the other servers still hold every stream's quorum, so the bus serves but one more server down stops it, and the message names the server, the leader, since when, and what the operator did about it: that it restarted it, or which guard holds the restart back (below), rather than a delete command. With more than one server outside under an agreed leader, it says to leave the pods as they are. With no leader agreed, the message says the bus can't place or change streams and that it isn't one stray to restart. `Degraded` follows `False` with `A2ABusServerOutsideMetaGroup`; `Ready` doesn't. When a single stray is named, the operator restarts it once by deleting its pod (the StatefulSet recreates it on the same volume), but only if the others are a current quorum, every stream it hosts keeps a majority of current replicas without it, its meta lag hasn't fallen since the last poll (or the leader doesn't list it at all, two polls running), no roll, bus migration or config reload is under way, it hasn't been restarted for the StatefulSet's revision or in the last 24 hours, and its pod is this StatefulSet's and not already terminating. Quorum is read from each stream's own leader, counting only this bus's servers, so a stream the stray leads, or one with a member nats-server can't name, holds the restart back, as does a server whose streams can't be read or a restart record that can't be read. The record is the `kubeagents.x-k8s.io/a2a-meta-repaired` annotation on the bus StatefulSet, written before the delete. A restart is a Warning `A2ABusServerRestarted` Event, the message ends by saying when the operator restarted it, and a server still outside after that is left for a person. A delete that fails may still have happened, so it isn't tried again, but the message says it failed and no Warning is sent; a delete that deleted nothing (the pod changed or went) takes its record back and is tried afresh on the next poll. An error inside the repair still writes the condition, saying the restart couldn't be tried that poll. A guard that holds the restart back is named at the end of the message and in a Normal `A2ABusServerRepairHeld` Event when it changes. `True`, `NoneOutsideLong`: a server named earlier has rejoined while another has been outside less than 5 minutes. A healthy server is listed current within seconds of its pod turning Ready, so one still outside after 5 minutes is stuck, not slow. A poll that can't read a server leaves the condition and the clock as they stand; a server not running (usually one being restarted) restarts the clock. A server the condition already names stays named while it's still outside, across an operator restart or a roll, from the time kept in the `kubeagents.x-k8s.io/a2a-bus-meta-outside` annotation. `A2ABusMetaGroup` is the provisioning Job's own check and is separate.",
	},
	{
		Type:    a2aVerifierConditionType,
		Written: "While the capability verifier's Deployment exists and has no ready replica. A pass that cannot read the Deployment leaves it as it stands",
		Meaning: "`status: False`, `Reason: VerifierNotReady`. A capability check that gets no answer is refused, so every submission is refused terminally while this holds. The CR stays `Ready`: the verifier is on the request path, not the readiness path. Check the `<agent>-a2a-verifier` Deployment's pods and their logs, including the previous container's: a verifier that cannot bind its capability bucket exits, and its log says why. Removed once a replica is ready.",
	},
	{
		Type:    a2aBusMetaConditionType,
		Written: "On a multi-server bus, on a pass that checks the JetStream meta group before creating the provision Job: present while the group isn't formed, a server isn't running, or a server's view can't be read, and removed on the pass that sees it formed. Also removed on any pass where the provision Job already exists, on a one-server bus, on a pass where another hold (the callout, or the bus rolling out) keeps the check from running, and when the mode flips to `today`",
		Meaning: "`status: False`. `Reason: ServerOutsideMetaGroup` names the server or servers that don't report the meta leader a quorum agrees on, or that the leader doesn't list as current. The provision Job waits, so no stream is created, and the CR isn't `Ready`. A server still outside 3 minutes later is restarted once, with an `A2ABusServerRestarted` Warning, when it is the only one outside, the rest are a quorum, the bus hasn't been provisioned yet with no server holding a stream or consumer, and its own meta node has started. A server already restarted once and still outside is named as left for a person: delete its pod, or wipe the bus. When no leader is agreed at all, on a fresh bus under the same guards (never provisioned, no server holding a stream or consumer, every meta node started, none restarted before), every server is restarted once after the same 3 minutes, with an `A2ABusMetaGroupRestarted` Warning; a bus still without a leader after that, or one where a server was already restarted, is named as left for a person (wipe the bus). `Reason: ServerNotRunning` names a server whose pod is absent, being deleted, or not Running while the others run, such as the one just restarted: the Job waits for it, and nothing is restarted on that account. `Reason: MetaGroupUnknown` names a running server whose view couldn't be read, or says no server is running; nothing is held or restarted on its account. The check also runs when the Job is re-created on a running bus, where it can hold the re-run and set this condition; it never restarts anything on a bus that has been provisioned. A server outside a provisioned bus's meta group is reported by `A2ABusServersCurrent`, and restarted once under guards by the bus poller.",
	},
	{
		Type:    gatewayElectedConditionType,
		Written: "With the election on, from the first pass that reads a gateway pod holding the Lease. Kept while the gateway runs that image or the operator's own release. Removed on a roll to another image, or with the election off",
		Meaning: "`status: True`, `Reason: LeaseHeld`. The message is the image the Lease holder runs. The operator renders `availability.a2aGateway.replicas` gateway replicas only while it is set, since a gateway from before the election would act beside an elected one. A status condition doesn't survive most restores, so a restored install runs one replica until a gateway takes the Lease again.",
	},
	{
		Type:    eventWatcherConditionType,
		Written: "Only while `eventWatcher.enabled` is `false`",
		Meaning: "`status: False`, `Reason: DisabledBySpec`. The emergency stop is still pressed and no cluster events are reaching the agent.",
	},
	{
		Type:    dataVolumeNearlyFullCondition,
		Written: "While the operator has a reading of the data volume",
		Meaning: "`True` (`NearlyFull`) from 90% used, back to `False` (`HasSpace`) only below 85%, so a volume at the line does not flap. A full volume fails every task-board and session write with a bare `disk I/O error`, so this is the early warning. It does not change `phase` or `Ready`, since the agent still answers. The message holds no figure and points to `storageStatus` and the `kubeagents_data_volume_bytes` metric; `freeBytes` is current to within a hundredth of the volume, and exact when the status changes. The reading comes from the event watcher, so it clears at once while the watcher is disabled or answers ready without the volume series. With no fleet reading (unreachable or `k8s_event_watcher_watch_set_ready` below `1`), it holds for one poll and clears after two in a row. The Session KV server in the agent container makes the same check and posts to the home channel when usage crosses 90% and when it is back below 85%.",
	},
	{
		Type:    kanbanDispatcherFailingCondition,
		Written: "From the first time the task-board dispatcher fails for a whole poll, or a tick on a board runs past 300 s or fails on a database lock after a busy timeout",
		Meaning: "`True` with reason `TicksFailing` once a board's dispatcher fails 60 ticks in a row (about one five-minute poll), or 3 in a streak at least a poll old. `True` with reason `TickStuck` once a board's tick runs past 300 s or fails on a database lock after waiting the busy timeout (120 s by default), as on a locked board; a stuck board takes precedence over a streak, and a good tick that runs past 300 s can set it for one poll. The message names the board with the last error class, or the stuck board, and no tick count or duration; it is written again when the reason, the board, the error class or the count of failing boards changes. Cards on that board are not dispatched; a full data volume is a common cause. `False` (`Ticking`) at the first poll where no board meets any rule. A good tick resets a streak and a stuck board, and a quick failure of another kind ends a stuck board; a board the dispatcher stops trying drops out after ten minutes. It does not change `phase` or `Ready`. A poll that cannot read the gateway's chat metrics listener leaves it as it is. A board quarantined as corrupt drops out after ten minutes too.",
	},
	{
		Type:    forgeConnectedCondition,
		Written: "While the credential broker reports a forge that holds a managed repository",
		Meaning: "`True` (`RepositoriesAnswer`) when every managed repository on every forge answered the broker's last readings sweep, which attempts each one about every four minutes, the GitOps repository among them. `False` when one did not, with the worst state as the reason: `Unauthorized` (the forge refused the credential, or none could be had, as for a GitHub App with no installation on the repository), `NotFound`, `Unreachable`, `IdentityUnknown` (the credential cannot name its account), `RateLimited` or `Failed`. `Unknown` (`SweepStale`) when the broker's readings sweep last reported over an hour ago. A repository in the `IdentityUnknown` state is not attempted again until the broker restarts, so the reason does not clear before then while the sweep reports. The message names forges by provider and the hosts the spec declares for it. When `True` it gives every forge with how many of its managed repositories answer; when `False`, only the forges that do not answer, with their failing repositories by state out of the forge's total; when `Unknown`, the forges that the sweep no longer reports. It names no repository, and the broker's log does. The broker reports by provider, so two hosts of one provider are counted together. A change shows in about two polls. A poll that cannot read the broker leaves the condition as it is. The condition is removed while the broker reports no forge: on an install with no managed repository, with the readings sweep turned off, or after a broker restart until its first sweep ends. It does not change `phase` or `Ready`, since the agent still answers.",
	},
	{
		Type:    scopeUndeclaredCondition,
		Written: "While `spec.scope` names no project, folder, organization, Shared VPC host or Metrics Scope, `spec.harness` names the host cluster, and the event watcher registers a cluster in the management project other than the host",
		Meaning: "`status: True`, `Reason: ClustersAdoptedFromProject`. Without a membership list the reconcile adopts every GKE cluster in the management project. The message counts them, names the first eight as `name (project/location)`, and points at the remedy: name the management project in `spec.scope.projects` to keep them, or list each under `spec.scope.exclude.clusters` ([`spec.scope`](#specscope)); on an installer-made install, set `SCOPE_PROJECTS` or `SCOPE_EXCLUDE_CLUSTERS` in `install.env`. The management project stays in scope under any declaration, so a scope that names other projects silences the condition without retiring the neighbours. Written by the usage poll from the watcher's `k8s_event_watcher_cluster_up` series. Absent with the watcher disabled or after two polls in a row without a fleet reading, and removed once that project registers no cluster beyond the host or a scope is declared. Not `Degraded`; `Ready` is unaffected.",
	},
	{
		Type:    homeChannelUnsetConditionType,
		Written: "While the A2A gateway holds a chat backend whose `homeChannel` is empty (Google Chat, Slack, or Microsoft Teams when the gateway serves it under `spec.integration.teams.backend`, any of them) and no learned channel or space is admitted for it",
		Meaning: "`status: True`, `Reason: NoHomeChannel`. Conversation replies still arrive. When another platform has a home channel, proactive posts go there meanwhile (Chat's first, then Slack's, then Teams'). When no platform has one, the gateway refuses them and keeps them for one digest once a channel is set. The message names each platform; the `install.env` key beside the field only for the platforms the installer configures. Not `Degraded`; `Ready` is unaffected. Written and cleared on a pass that ends `Ready` or `Provisioning`, and on one that renders the A2A stack and then parks `Degraded` (`ShellSandboxKeysMissing`, `A2AProvisionFailed`); a refusal that returns before the render leaves it as it stands. Set `homeChannel`, or under `homeChannelPolicy` `auto` mention the agent in a channel or a space, or on Slack pick one on the Home tab ([`spec.integration`](#specintegration) has the admission rule).",
	},
	{
		Type:    a2aBusMigratingConditionType,
		Written: "While a bus migration runs (True), and after one ended without converting the bus (False, `Abandoned`) or stopped for a person (False, `Failed`); absent once one converted the bus, or when none has run",
		Meaning: "`status: True`, `Reason: InProgress` while a run is under way; the message names its phase, which `status.busMigration` also carries. `False`, `Abandoned`: the run ended and the bus runs on as before, data kept. `False`, `Failed`: the run stopped where a person has to act, and the message names the step. A reshape (leg `Reshape`, [recreating TASKS wider](#recreating-tasks-wider)) reads the same way, its message naming TASKS rather than a server count. `True`, `LegUnknown`: the run's leg is one this operator does not run, a later release's found after a rollback; it is held where it is, with the freeze, until that release is back or a person abandons it ([a run this operator does not run](#a-run-this-operator-does-not-run)). An install upgraded from an operator that refused bus conversions loses that operator's `A2ABusConversionRefused` condition on its first status write. [Changing the bus's server count](#changing-the-buss-server-count) has the phases.",
	},
	{
		Type:    noChatPlatformConditionType,
		Written: "While neither Google Chat nor Slack is enabled, and the gateway does not serve Microsoft Teams (`spec.integration.teams.backend`)",
		Meaning: "`status: True`, `Reason: NoChatPlatform`. Nothing the agent raises unprompted reaches chat. Its audit findings stay in the report store on the data volume and reach the GitOps repository (ledger issues, fix pull requests) when one is registered; alerts are still triaged on the board; other scheduled reports are not delivered. Ask the agent for the audits in the A2A console's chat pane (on an install that enforces NetworkPolicy), or read the volume with `kubectl exec`. Not `Degraded`; `Ready` is unaffected. A Discord-backed gateway carries it too, since no notifier posts to Discord. Written and cleared on the same passes as `HomeChannelUnset`. Enable one platform (`spec.integration.slack` or `spec.integration.googleChat` with `enabled: true`, or `spec.integration.teams` with `enabled: true`, unless `backend` is `hermes` or the operator's `A2A_TEAMS_BACKEND=false` applies) to clear it.",
	},
	{
		Type:    shellSandboxImagePinnedConditionType,
		Written: "While `spec.harness.experimental.shellSandbox.image` names an image other than the one the operator would run without it",
		Meaning: "`status: True`, `Reason: ImageDiffersFromOperator`. The message names both images. A pin survives operator and agent upgrades, and a sandbox older than the agent fails every `kubectl` call at the credential proxy with a policy refusal. Not `Degraded`; `Ready` is unaffected, since a pin to a mirror or a test build can be deliberate. Written and cleared on a pass that ends `Ready` or `Provisioning`, and on one that parks `Degraded` on `ShellSandboxKeysMissing` or `A2AProvisionFailed`. Clear the field, or set it to the operator's image, to clear it.",
	},
	{
		Type:    a2aMCPIdentityConditionType,
		Written: "While the operator runs the MCP server (on by default; `operator.mcpServer.enabled`) and a ServiceAccount named `<agent>-a2a-mcp` or a Secret named `<agent>-a2a-mcp-token` exists that this PlatformAgent does not control",
		Meaning: "`status: True`, `Reason: UnownedServiceAccount` or `UnownedTokenSecret`. Both names are reserved: an account somebody else created would run the MCP server as whatever Workload Identity it carries, and a foreign Secret would arm it with their credential. So the server is not rendered; a server and Service rendered earlier are removed, while the fence and the operator's own token stay. For an unowned account the broker's caller list and `CREDENTIAL_PROXY_MCP_CALLERS` do not name it. `Ready` is unaffected. The message names the object. Delete it; the condition clears on the next periodic pass, within 15 minutes. A controller reference is not a remedy: the operator would adopt the object as it is, annotations and contents included.",
	},
	{
		Type:    scopeResolvedConditionType,
		Written: "While a scope publisher may run (the chart renders the `kube-agents-a2a-gateway-pod` admission policy and `<agent>-scope-publisher` is this PlatformAgent's), for any `spec.scope`; and while `spec.scope` declares a folder, organization, Shared VPC host or Metrics Scope, also when one can't",
		Meaning: "A Job named `<agent>-scope-publisher-<suffix>` (shortened for long names) resolves the scope's folders, organizations, Shared VPC hosts and Metrics Scopes, and lists the clusters of the management project and the explicit projects, into the `<agent>-resolved-scope` ConfigMap 15 minutes after each start, or at once for a new membership when no run is active. `True`, `Resolved`: a lookup answered within twice the sum of 15 minutes and 5 minutes per started 100 of `maxProjects` (40 minutes at the default). `False` reasons: `Missing`, no readable result yet. `Stale`, no lookup answered within that bound. `HashMismatch`, the result predates the membership. `TooLarge`, the members did not fit. `Error`, read the Job's log. `UnownedServiceAccount`, somebody else owns `<agent>-scope-publisher`; delete it; it clears within 15 minutes. `ScopeRoleNotConferred`, the install has no `kube-agents-a2a-gateway-pod` admission policy from the chart, which the broker's scope role needs. `ScopeBrokerNotReady`, there's no current result and the credential broker hasn't finished rolling out the template that grants the publisher the scope role; the message gives its replica counts, and no publisher Job starts until it has. `Ready` is unaffected.",
	},
	{
		Type:    builtinSchedulesConditionType,
		Written: "While something about the built-in AgentSchedules or `spec.schedules.overrides` needs saying. `OverrideUnknown` is written whether or not the operator runs AgentSchedules; the other reasons only while it does",
		Meaning: "`status: False`, one of {reasons}. `OverrideUnknown`: an entry in `spec.schedules.overrides` names no built-in schedule and no job in the Platform Agent's cron roster, and is ignored; overrides key on the rendered name, so a canary's entry is `<name>-canary`. `OverrideRefused`: an override sets `suspend: false` on a run-now-only schedule such as `onboarding`, which would put it on its nominal cron; only `suspend: true` is taken there. `WritesForbidden`: a write the renderer needs was refused with a 403; the message names the verb, the schedule and the API's reason. If RBAC refused it, as an operator image ahead of its RBAC sees, apply the chart's RBAC: the writes are on the operator's namespaced Role in the install namespace. `ReplacedUnownedSchedule`: an AgentSchedule sat on a reserved built-in name without the operator's marks, and was deleted to be created again as the built-in (an Event says so too). Built-in names are reserved; don't create a schedule under one. Fix the override, or let the replacement finish, to clear it.",
		Reasons: builtinSchedulesConditionReasons,
	},
	{
		Type:    hostPathDroppedConditionType,
		Written: "Only after a pass that rendered the Pod template around a `hostPath` on `spec.deployment.extraVolumes` or `.sidecarVolumes`, or a volume or mount that would hand a container the credential proxy's watcher token",
		Meaning: "`status: True`, `Reason: HostPathVolumeDropped` or `WatcherTokenVolumeDropped`. The render leaves the named `hostPath` or watcher-token entries and every mount naming them out of the Pod template the operator applies, and the message lists them by field and index. Not `Degraded`: the Pod runs without them. [What `VolumesDropped` reports](#what-volumesdropped-reports) says which passes write it and which leave it as it stands. Remove the entries to clear it.",
	},
	{
		Type:    replicasLimitedConditionType,
		Written: "Only while `spec.deployment.availability.replicas` is above 1, after a pass that rendered the gateway",
		Meaning: "`status: True`, `Reason: HighAvailabilityNotSupported`. The operator runs the gateway as a single replica, whatever the field asks for; the message names the requested count and why a second replica does not start. Not `Degraded`: the single replica runs. Written on whichever status the pass ends on, on the same terms as `VolumesDropped`: a refusal that returns before the render neither writes nor clears it. Set the field to 1, or remove it, to clear it.",
	},
	{
		Type:    credentialProxyExecReadyConditionType,
		Written: "Only while `credentialProxy.exec.replicas` is above 0 and the agent's name is accepted for the tier",
		Meaning: "`status: True`, `Reason: AllReplicasReady` when every exec-tier replica is Ready. `status: False` otherwise: `Reason: Unschedulable` when the scheduler cannot place a replica, with the pod's name and the scheduler's message (often `Insufficient cpu`); `Reason: ReplicasUnavailable` for any other shortfall. The message counts the Ready replicas against the field. Re-read every 30 s while short; a failed read leaves it as it stands. Not `Degraded`: a caller that cannot reach the tier falls back to the stateful broker. Each replica needs a node with 2 free CPU. Removed when the field is 0 or unset, or when the name is refused (`InvalidCredentialProxyExec`). A park that returns before the broker is reconciled (`ReservedServiceAccountName`, `ForbiddenVolumeMount`, `ShellSandboxCannotBeDisabled`, `RuntimeClassNotFound`, `UniverseDomainMismatch`) leaves it as it stands, count included, until the park clears.",
	},
	{
		Type:    sizingCappedByQuotaConditionType,
		Written: "Only while `spec.deployment.sizingProfile` is `auto` and a tier transition is blocked by a namespace `ResourceQuota`, a `LimitRange` bound, an unschedulable `credential-proxy` surge pod (`SurgeUnschedulable`), or after admission refused a surged or recreated pod",
		Meaning: "`status: True`, `Reason: ResourceQuotaShort`, `LimitRangeShort`, or `SurgeUnschedulable`. The message names the desired tier, the running tier, and the blocking quota key, LimitRange bound, or pending surge pod; `ResourceQuotaShort` and `LimitRangeShort` record numeric details in their Warning event, while `SurgeUnschedulable` carries the pending pod and scheduling reason directly in both the condition and Warning event. Not `Degraded`: the running tier keeps serving safely during an unschedulable surge without dropping the active broker. Cleared once capacity, quota, or bounds allow the step or utilization no longer requires it. Raise the quota, adjust cluster capacity/LimitRange, or name the tier explicitly in `sizingProfile`.",
	},
	{
		Type:    sessionCapFittedConditionType,
		Written: "Only while the session cap is fitted below `maxSessions` on an install that sets `spec.harness.tuning.defaultRoute: session`, the install fell back to `platform`, its cap waits on its first reading of the bus, or the served CRD drops the cap. Never on `platform`, which an unset field resolves to",
		Meaning: "`status: True`, `Reason: TasksStreamNarrow`: the live `TASKS` stream has room for fewer sessions than `maxSessions`, so `status.effectiveSessionCap` holds the fitted cap, which the gateway's cap, the session quota and the provision Job follow. `Reason: NoRoomForASession`: not one session fits, so plain conversations go to `platform`. The cap stays fitted until `TASKS` is widened: on a one-server bus, setting `busReplicas` to 3 widens it and keeps its history; on any bus, a new value on the `kubeagents.x-k8s.io/bus-reshape` annotation recreates it at the rendered width, keeping its messages. `status: Unknown`, `Reason: WaitingOnBusWidth`: on a provisioned bus the width can't be read yet, so plain conversations go to session pods at `maxSessions` and the provision Job waits until it is read. `status: True`, `Reason: StatusFieldPruned`: the served PlatformAgent CRD is older than the operator and drops `status.effectiveSessionCap`, so plain conversations stay with `platform` until the chart's `crds/` is applied; the operator checks again every five minutes. The message carries no figures; the Warning event names the live width, what `maxSessions` needs and the fitted cap. Removed once none of these holds, and on `platform`.",
	},
	{
		Type:    dataVolumeExpansionConditionType,
		Written: "Only while a data claim is smaller than `spec.storage.size` (or the 50Gi default, raised by `expectedClusterProfiles` for the agent's claim) and its StorageClass cannot expand it",
		Meaning: "`status: True`, `Reason: StorageClassCannotExpand`. The message names each blocked claim, its current request, the size asked for, and why the class cannot expand it. Not `Degraded`: the agent runs on the smaller volume. Written on whichever status the pass ends on, `Ready` or `Degraded`, and removed once the claims can grow or the size no longer asks for more. After an operator restart it is left as it stands until the next pass reads the claims. Set `allowVolumeExpansion: true` on the class to clear it. The agent's claim, when it is below that size and will not grow (its class cannot expand it, or this PlatformAgent does not control it), also gets one `DataVolumeUndersized` Warning Event per state.",
	},
	{
		Type:    externalModelEgressConditionType,
		Written: "Only while the resolved Google Cloud universe domain is not `googleapis.com` and `status.inference.provider` is an external SaaS provider (any provider other than `openai_compatible`, `vertex_ai`, `hosted_vllm`, `vllm`, `ollama`, or `custom`)",
		Meaning: "`status: True`, `Reason: ExternalSaaSProviderInCustomUniverse`. Prompts, cluster telemetry excerpts, and tool results leave the sovereign or partner universe boundary to reach the external model provider. Not `Degraded`: `Ready` is unaffected, since an operator may authorize external model egress deliberately. Switch LiteLLM to an in-universe endpoint (`openai_compatible` or `vertex_ai` with `platformAgent.harness.universeDomain` set on the chart) to clear it.",
	},
}
