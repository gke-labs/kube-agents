---
title: Tier CRD
description: Custom resource naming what a task may do at a tier, and how people are mapped to one.
sidebar:
  order: 7
---

A `Tier` names what a task may do. An `AgentProfile` lists the tiers it allows in `allowedTiers`, and a task runs at its requester's tier.

**Profiles run at a `Tier`, and people are mapped to one in the PlatformAgent** (see [Mapping people to a tier](#mapping-people-to-a-tier)). The operator renders every `Tier` in the install's namespace into the ConfigMap `<agent>-a2a-tiers`. The capability verifier, the gateway and the auth callout read it and add each tier to their tier table, at the verb set its `mode` gives: `interactive` gets what `read` permits, and `unattended` what `unattended` permits.

The built-in `read` and `unattended` tiers, and the legacy ones, are compiled in: a `Tier` with one of their names changes nothing, and a missing or unreadable file leaves the built-in set. A profile can list a tier in `allowedTiers` (see [AgentProfile](/operator/agentprofile-crd/)), and it renders worker pools for an `interactive` tier and Jobs for an `unattended` one. A person not mapped to a tier runs at `read`. (The full name is `tiers.kubeagents.x-k8s.io`, since Calico has a `tiers` resource of its own.) A later change enforces `writeMode`.

**Deleting a `Tier` is not a revoke.** A profile that served it drains it: nothing new starts there, but tasks already running at it finish, and the tier stays in the tiers file at its mode until the drain ends, so they're still judged at it. To end a profile's drain of it now, use the `kubeagents.x-k8s.io/end-tier-drain` annotation described on the [AgentProfile](/operator/agentprofile-crd/) page.

**A tier's `mode` can't change.** A grant already minted at the tier would gain or lose verbs with it, so the API server refuses the edit: a tier that needs the other mode is a new tier. Deleting a tier and recreating it under the same name with the other mode still re-scopes live grants, until they expire (`GrantTTL`, an hour). A `Tier` the components would skip, such as one named after a legacy tier or a built-in tier under another mode, reports `Accepted=False` with the reason.

A `Tier` lives in the install's namespace:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: Tier
metadata:
  name: read
  namespace: kubeagents-system
spec:
  mode: interactive # or unattended
  writeMode: propose # or none; not enforced yet
```

- `mode` is whether people or triggers run at the tier. A profile renders worker pools for an `interactive` tier and Jobs for an `unattended` one, a trigger's (the event watcher, a named cron), and a profile serves at most one `unattended`-mode tier. What a tier may do will follow from its mode, so a tier can't name an action of its own.
- A built-in schedule or an event runs a profile at whichever `unattended`-mode tier it lists. A run that names no cluster gets its report credential at any `unattended`-mode tier, the built-in one or one you add: the credential broker reads each tier's mode from the install's tiers file. A schedule that runs a helper script (`spec.script`) is the exception: at a `Tier` you add it must name a cluster, by the profile's `clusterRef` or the schedule's `cluster` parameter, or it reads `Accepted=False` (`ProfileTierDisallowed`). A profile pinned to a cluster admits a run there only at a tier it lists by name.
- `writeMode` is whether a task at the tier may propose a change it finds (`propose`, the default) or only explain it (`none`). It has no effect yet.

A tier's name is a token in the task submission subject, so it must be a DNS-1123 label.

## Permissions

A tier can carry the rules for what its tasks may read from the Kubernetes API, in `spec.permissions`:

```yaml
spec:
  mode: interactive
  permissions:
    kubernetes:
      rules:
        - apiGroups: ["", "apps"]
          resources: ["pods", "pods/log", "deployments"]
          verbs: ["get", "list", "watch"]
```

The operator's `TierIdentityReady` check reads this field. The operator renders each tier that sets `permissions` into two ConfigMaps, from the same rules:

- **`<agent>-a2a-tier-permissions`**, key `tier-permissions.json`. It lists each such tier with its rules in a fixed order and a `sha256:` hash of them. A tier being deleted, or one reported `Accepted=False`, isn't listed: its narrowing ends with it, even while a profile still drains it. It's separate from `<agent>-a2a-tiers`, whose `tiers.json` doesn't change. kube-proxy and the credential broker read it (see below).
- **`<agent>-tier-rbac`**, with one key per tier (`<tier>.yaml`). Each holds a ClusterRole named `kubeagents-tier.<namespace>.<tier>` with those rules and the hash in the `kubeagents.x-k8s.io/tier-permissions-hash` annotation. It's there for your own per-cluster provisioning (Config Sync, Terraform, GitOps) to apply to the clusters agents work on. A tier rendered deny-all keeps its key, as a ClusterRole with no rules, so applying the bundle overwrites a role applied earlier. A deleted tier's key is gone, so removing its role from a cluster takes a consumer that prunes. The operator doesn't apply it anywhere, and it renders no binding yet: the ServiceAccount a tier runs as on each cluster comes with a later change.

Both are removed once no tier sets permissions. A tier without `permissions` keeps the install's default read policy.

**How a tier's rules are enforced.** A profile task's `kubectl` goes through kube-proxy when the operator routes it there, which is the default. kube-proxy's task credential gate checks each request against the task's tier. A request passes only if one of the tier's rules covers its verb, API group and resource. A subresource is written `resource/subresource`, and a rule that lists object names also has to name the request's object. The proxy's own read-only policy still applies after that, so a tier can only narrow what its tasks read. A dry-run write that the default policy allows is refused for a tier whose rules only list reads.

Discovery requests (`/api`, `/apis`, `/version`, `/openapi`) aren't resource requests, so the proxy's policy decides those.

The credential broker only sees a `kubectl` command line, not the requests it makes, so it can't check them. It doesn't run `kubectl` at all for a task whose tier has permissions, and the refusal says to turn on the kube-proxy route (the operator's `A2A_PROFILE_KUBE_PROXY`). `gcloud` is unaffected: a tier's rules are Kubernetes rules. Both refuse under the rule `caller.tier-permissions`.

A tier's rules don't cover Cloud Logging. A task can still read container logs there (`gcloud logging read`), within what the install's Cloud Logging access already allows.

**When a change takes effect.** The kubelet updates a mounted ConfigMap within a minute or two. kube-proxy checks the file every second, and the broker checks it each time a profile task runs `kubectl`. When a tier's rules change, kube-proxy closes the watches and log follows that tier's tasks have open, so nothing opened under the old rules keeps streaming. The task's `kubectl` opens them again under the new rules.

If `<agent>-a2a-tier-permissions` is deleted, every tier goes back to the default read policy until the operator renders it again. That's never wider than what tasks could already read, and kube-proxy and the broker each log it once. While the file is there but can't be read, both refuse every profile task's Kubernetes reads. A file read earlier stays in effect instead, if there is one.

**Large permission sets.** A ConfigMap holds 1 MiB. Tiers are taken in name order until about 700 KiB of each ConfigMap is used. Any tier past that renders with no rules and an error, and its ClusterRole has no rules. kube-proxy refuses such a tier's tasks every request, and the broker every `kubectl`. The PlatformAgent's `TierPermissionsRendered` condition is `False` with reason `OverBudget` and names those tiers.

If `tier-permissions.json` would still pass 960 KiB, nothing is rendered and the condition is `False` with reason `RenderFailed`, naming the number of tiers: reduce how many set permissions. A refused ConfigMap write does the same. Either way the last rendered files stay in place, and the rest of the reconcile goes on.

### The built-in tiers

The chart's built-in `read` and `unattended` tiers carry no `permissions` by default. The [preview](/reference/preview-features/) switch `platformAgent.security.tierIdentity: Enabled` gives them the rules in `charts/kube-agents/files/builtin-tier-read-rules.yaml`. It isn't for production yet, and it's only partly wired.

Those rules allow get, list and watch on every built-in Kubernetes resource but Secrets. They also cover metrics, kube-agents' own resources, and the Argo CD, Flux and Config Sync resources it reads. Other CustomResourceDefinitions aren't listed. With `platformAgent.security.tierIdentity: Enabled`, the chart writes these rules into the built-in Tiers, and kube-proxy holds each of a task's requests to them, so a task at a built-in tier can't read another CRD until you add its group in `platformAgent.security.builtinTierExtraReadRules`.

With the switch on, installing, upgrading, rolling back or uninstalling the chart writes or deletes tiers that have permissions. So does any upgrade that changes the rules list. Whatever applies the chart (helm, Config Sync, Argo CD) needs `escalate` on clusterroles for those, as a cluster administrator has.

The rules are written out in the tier. There's no way to point at an existing ClusterRole by name, since an edit to that role would change the tier without anyone touching it. The API server refuses a rule that:

- has a verb other than `get`, `list` or `watch`
- uses `*` anywhere in its API groups or resources (RBAC reads `*/log` as every resource's log)
- reads Secrets (`secrets` in the core group)
- names a `proxy`, `exec`, `attach` or `portforward` subresource, since a read verb on one of those reaches past the API
- names any subresource of a node (`nodes/log`, `nodes/stats` and the rest), since the kubelet serves those from the node itself

These limits are part of the `Tier` CRD, so they hold whether or not the chart's admission policies are installed.

**Setting a tier's permissions needs `escalate` on clusterroles.** Kubernetes refuses a role that grants more than its writer holds, unless the writer may escalate roles. A tier's rules end up in a role written by someone else, so the chart's admission policy `kube-agents-tier-permissions` asks the same of whoever sets, changes or removes them, or deletes a tier that has them. Removing them is checked too, since a tier without permissions falls back to the install's default read policy, which can be wider, and deleting a tier then creating it again without them would be a removal. Creating a tier without permissions, or editing a tier without changing them, isn't checked.

A delete in a namespace that is being deleted isn't checked either, so the namespace controller can empty it. The garbage collector gets no such pass, so don't put an owner reference on a tier that has permissions: its delete through one is refused, and the tier stays.

With `platformAgent.enabled`, the chart creates `read` (`interactive`) and `unattended`, and owns them: an edit to either is reverted on the next upgrade. It creates them only when the API server serves the `Tier` kind, so apply `charts/kube-agents/crds/` before a hand `helm upgrade`, as `upgrade.sh` does.

**Who may write tiers.** A tier is authority, so only cluster administrators should write one. No agent ServiceAccount gets a verb on `tiers`. The operator reads them and writes their status, and nothing in the install aggregates `tiers` into the `admin` or `edit` roles, so a namespace admin doesn't get them by default. The operator reports each tier it has read with an `Accepted` condition. It looks for the `Tier` kind once, at startup: if the CRD isn't installed or its role can't read tiers, it skips the Tier controller and the Tier watch, and keeps running everything else until it restarts. Its tiers file is then an empty list, so the built-in tiers serve.

While the operator can't read tiers, the two tier-permission ConfigMaps and the `TierPermissionsRendered` condition stay as last rendered.

## Mapping people to a tier

The PlatformAgent's `spec.tiers.membership` lists the people whose profile tasks run at a tier other than `read`. [How permissions flow](/concepts/permissions/) shows where this lookup sits in a request's path.

```yaml
spec:
  tiers:
    membership:
      - backend: slack # gchat, slack, teams, discord, a2a-google, a2a-entra or console
        user: U0ABC123 # an email on gchat and a2a-google, an Entra object id on teams and a2a-entra, a user id on slack and discord, the login token's sub on console
        tier: oncall
```

- **Anyone not listed runs at `read`.** So does the A2A door's shared-token caller, which names itself.
- **On the console, only a verified login counts.** A `console` entry names a person by the `sub` of the login token the gateway checks (`spec.integration.console.identityToken`), under that setting's `issuer`, so the same `sub` from another issuer is someone else. A console turn without a verified token shares one principal and runs at `read` whatever the list says.
- **Console entries need the login check rendered.** With no `identityToken`, or one the operator can't render (its `ConsoleIdentityNotRendered` event says why), the operator leaves console entries out of the gateway's list, so they do nothing. Admission refuses a console `user` with a control character, which no login token's subject holds. Changing the `issuer` re-points every console entry at the new issuer's subjects, so review them when you change it. It also leaves each existing console conversation owned by someone the new issuer can't sign in as, so people start new ones.
- **Listing a console person trusts the web console with their tier.** The login token the web console forwards is what the gateway checks, so a web console pod that is compromised, or anyone who can publish console turns with a captured token, acts at that person's tier until the token expires. Without a console entry, a console turn is capped at `read`. Prefer an issuer that can mint a token for the gateway's own audience, with a short lifetime (`maxLifetimeSeconds`).
- **A console person's tier also opens that tier's report channel.** In the web console's `#scheduled`, a person listed at a tier reads the reports of every user schedule recorded at that tier, whoever made it and on whichever backend. The default tier never matches.
- **The tier must be `interactive`.** Admission refuses a member mapped to an `unattended`-mode tier or a legacy tier, and a person listed twice. Google Chat ids and Entra object ids are compared without case, as the gateway compares them.
- **A Microsoft Teams member is named by Entra object id.** A `teams` entry covers Teams chat only: a person who also calls the A2A door needs an `a2a-entra` entry too. The entry matches the id the Teams turn is attributed to: the Entra object id, unless the Teams allowlist names the person by Bot Framework user id. List the object id.
- **A tier no `Tier` defines yet is allowed.** That member's profile tasks are refused with a notice until the `Tier` exists. They don't fall back to `read`.
- **A thread runs at one tier.** A profile task runs at its authors' tier: the requester's, and the other authors the gateway has on record for the conversation (its current session's writers, or the requesters and steer authors of its recent tasks). If they're at different tiers, the turn is refused with a notice naming the tiers. A steer from an author at another tier than the running task's is refused the same way, and isn't sent.
- **The tier must stay inside the gateway's authority.** Apart from running a profile, everything a tier permits must be in the gateway's own authority tier, or its tasks are refused. Today every interactive tier permits the same and passes; this binds once tiers differ in what they permit.
- The profile must also list the tier in `allowedTiers`, or the task is refused as before.

Groups aren't supported yet: list each person. A change to the list rolls the gateway.

Changing someone's tier, or removing them, applies to their next task: a task already running keeps the tier it started at.

**Rolling back** to a release without membership runs everyone at `read` again, and a task already running at a custom tier can then be steered by anyone in its thread until it ends. Remove every `teams` entry before rolling back to a release whose gateway doesn't take that backend: it doesn't start on one.
