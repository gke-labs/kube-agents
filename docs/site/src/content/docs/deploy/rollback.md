---
title: Rolling back a release
description: Moving an install from GA release N back to N-1 with the N-1 checkout's upgrade.sh — the two commands, what they change, what they leave, and what they refuse.
sidebar:
  order: 7
---

A rollback is an upgrade run from the older release's own checkout. There is no rollback flag:
`upgrade.sh` refuses to run unless the sources it runs from are the exact commit `--image-tag`
names. A move to `N-1` from a checkout or a release bundle therefore runs `N-1`'s copy of the
script, `N-1`'s chart and `N-1`'s CRDs against your install. Two of its three modes do that by Helm alone
and never run Terraform; the third re-applies `N-1`'s Terraform composition, Helm release
included. The supported rollback is the Helm-only pair below. The full mode is the GCP-level
revert, and it needs a plan read first.

Because the script that runs is `N-1`'s, its timeouts and Helm flags are `N-1`'s too, and this
page says where the published releases differ. A copy of the script that carries no baked version,
one taken from `main` rather than from release `N-1`, fetches `N-1`'s tree and runs its own steps
over it. It cannot complete a rollback to any release through `0.7.0`: it calls installer functions
the libraries of `0.4.0` through `0.7.0` do not define, and `0.3.0` and earlier have no installer
library to load. So its operator step, `--plan` and full mode each stop before they apply anything
of `N-1`. Roll back from the `N-1` checkout, which is what this page
describes.

The forward move, the three upgrade modes, and how a run resolves the version it targets are in
[Upgrade](/kube-agents/install/upgrade/); this page covers going backwards only.

## Before you start

Record what the install runs now, so you can tell afterwards what moved:

```bash
kubectl get deployment platform-agent-gateway -n kubeagents-system \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="platform-agent")].image}{"\n"}'
kubectl get deployment kube-agents-controller-manager -n kubeagents-system \
  -o jsonpath='{.spec.template.spec.containers[*].image}{"\n"}'
kubectl get deployment platform-agent-gateway -n kubeagents-system \
  -o jsonpath='{range .spec.template.spec.initContainers[*]}{.image}{"\n"}{end}{range .spec.template.spec.volumes[*]}{.image.reference}{"\n"}{end}'
helm history kube-agents -n kubeagents-system
```

The third command lists the gateway's init container and image volume images; the plugin ones are
the lines naming `pubsub-platform` or `gke-stockout-investigator` (a `stage-<plugin>` init
container or a `plugin-<name>` image volume, depending on the cluster). None means no plugin is
enabled.

Get `N-1`'s sources. Either a clean checkout of the tag or the release bundle passes the
source check:

```bash
git clone --branch <N-1> --depth 1 https://github.com/gke-labs/kube-agents.git kube-agents-<N-1>
cd kube-agents-<N-1>
```

or unpack `kube-agents-<N-1>.tar.gz` from
[the release](https://github.com/gke-labs/kube-agents/releases), whose scripts carry `N-1` as
their baked version. A checkout at any other commit, or one with uncommitted changes, is refused
before anything is touched.

The script also refuses to run without the install's configuration, because it re-renders the
`PlatformAgent` resource from it. Copy the install's `install.env` into the new checkout, or point
`KUBE_AGENTS_INSTALL_ENV` at where it lives:

```bash
export KUBE_AGENTS_INSTALL_ENV=/path/to/your/install/install.env
```

Read `N`'s release notes before you go. Everything they list is something `N-1` does not know
about, and the next two sections say what happens to each kind of thing.

Every release from the one that retired `spec.mode: today` runs the A2A stack, and the
`PlatformAgent` reads `spec.mode: next` whatever it carried before. A rollback to an earlier
release keeps the stack, since that release's operator reads the same field. To return to the
earlier stack there, follow that release's own "Switching back to `today`" section after the
rollback. A full run with `PLATFORM_AGENT_MODE=today` alone changes nothing there, because that
release's record already renders no mode and Helm sends no patch. Patch the field first
(`kubectl patch platformagent <name> -n <namespace> --type=merge -p '{"spec":{"mode":"today"}}'`),
or run that release's `upgrade.sh` once with `PLATFORM_AGENT_MODE=next` and then with `today`. That
release refuses a full run over a file with no key while the install runs `next`.

### A bus left down by a rollback

Since the release that separates the bus's accounts, the bus keeps its stored streams under a
`TRUSTED` account that earlier releases do not configure, and `upgrade.sh` refuses a direct rollback
past that change unless it is given `--allow-breaking-downgrade`. If one ran anyway, the bus pod `<name>-a2a-nats-0` stays
not Ready with `JetStream account 'TRUSTED' could not be resolved` in its log, and the auth callouts,
the A2A gateway and the agent's bridge fail behind it.

Upgrade forward to the release you came from. The operator then replaces the stuck pod: once the
StatefulSet carries the forward template, it deletes a bus pod that has not been Ready for two
minutes on an earlier revision, and records an `A2ABusPodReplaced` event on the `PlatformAgent`. The
forward upgrade usually rolls the auth callouts too, and they cannot become Ready without the bus.
The operator does not make a bus that has not been Ready for two minutes wait for callouts that
cannot become Ready: it moves the bus to the forward template at once and records an
`A2ABusHoldSkipped` event.
The bus is back within about two minutes of the forward upgrade, and the callouts follow it.

A forward run in harness or full mode waits for the agent, and completes once the bus is back.
To see the replacement:

```bash
kubectl get events -n kubeagents-system --field-selector reason=A2ABusPodReplaced
```

An operator that predates this repair does not replace the pod. If the pod is still not Ready about
fifteen minutes after the forward upgrade was applied, run the checks below. Delete the pod once its
`controller-revision-hash` label differs from the StatefulSet's `status.updateRevision` (the default
agent name is `platform-agent`); a pod deleted before then comes back on the earlier template. The
delete is the same one the operator makes, so it is safe with either operator:

```bash
kubectl get statefulset platform-agent-a2a-nats -n kubeagents-system \
  -o jsonpath='{.status.updateRevision}{"\n"}'
kubectl get pod platform-agent-a2a-nats-0 -n kubeagents-system \
  -o jsonpath='{.metadata.labels.controller-revision-hash}{"\n"}'
kubectl delete pod platform-agent-a2a-nats-0 -n kubeagents-system
```

Then roll back as this page says, and move the bus's store back as the bus-accounts entry under
[Upgrade → Breaking changes](/kube-agents/install/upgrade/#breaking-changes-in-recent-releases)
says. The flip through `today` that entry names exists only on a release before the one that
retired it: roll back to such a release first, and make the flip and the move there.

## The rollback

From the `N-1` checkout, a dry run, then operator and harness back to back:

```bash
./upgrade.sh --dry-run --upgrade-mode=operator --image-tag <N-1>
./upgrade.sh --upgrade-mode=operator --image-tag <N-1>
./upgrade.sh --upgrade-mode=harness --image-tag <N-1>
```

Where `N-1` is a release after `0.7.0`, add `--drop-undeclared-values` to the operator and harness
commands. Without it, their script stops before any of `N-1` is applied when the release records a
value `N-1`'s chart does not declare, and names each one; with it, the script drops and names them.
The scripts of `0.7.0` and earlier do not take the flag.

Where `N-1`'s script takes `--allow-breaking-downgrade`, it reads the commits between the tag the
install runs and `N-1`, and stops when one of them is marked as a breaking change: a `type!:`
subject or a `BREAKING CHANGE:` footer. Each mode reads the tag of what it moves: the operator mode
the operator's, the harness mode the agent's, and the full mode both. It names each such commit. Read what each one changed, then
add the flag to the operator and harness commands, or to a full-mode run, to roll back anyway. The
check is in the script that runs, which in a rollback is `N-1`'s, so a release from before the flag
rolls back without it.

`--dry-run` prints the target and the image references the step would apply, from the
configuration alone, and contacts nothing. It refuses a checkout at the wrong commit, as the real
run does, and only warns about uncommitted changes, which the real run refuses.

The operator step applies `N-1`'s CRDs to the cluster with a server-side apply, then runs one
`helm upgrade` on the existing release with `N-1`'s chart, re-tagging the operator image. `N-1`'s
operator then reconciles the `PlatformAgent` from `N-1`'s schema, and its first pass re-renders
the agent Deployment with `N-1`'s spec, rolling the pod wherever that spec differs. The pod is
still on `N`'s image, because the agent tag in the release's values has not moved yet.

The harness step is a second `helm upgrade` with the same chart re-tagging the agent image,
followed by a wait for the rollout. On releases that ship the shell sandbox it re-tags the sandbox
image with it, and from the first release after `0.6.0` the plugin images the release records.
Operator first
because the CRD schema and the controller have to agree before the agent the controller renders
is replaced. Between the two commands `N`'s agent image runs under `N-1`'s Deployment spec,
without whatever `N`'s operator had added to it, which is why the pair is run back to back rather
than a step at a time.

Each step's `helm upgrade` waits up to ten minutes for the objects the chart renders, the
controller Deployment among them. A timeout there leaves the release `failed`, which the next run
does not un-stick on its own: the current script un-sticks a `pending-*` release alone, and
`0.4.0`'s un-sticks nothing.

After Helm returns, the script first reads the gateway Deployment's release images back against
the tag and fails the step on any still on `N` (from `0.5.0`; the current script reads plugin
image volumes too). It then waits with `kubectl rollout status` for the rollouts the chart does
not cover, the agent Deployment first. Those waits are `N-1`'s: the current script gives the agent
twenty-five minutes in the namespace `install.env` names, while `0.4.0`'s gives it two minutes in
`kubeagents-system` whatever `NAMESPACE` says.

So on a slow image pull, or on an install in another namespace, `0.4.0`'s harness step can report a
failure after both Helm moves have succeeded. A timeout is not a signal to run the step again.
Read the rollout yourself first:

```bash
kubectl get pods -n kubeagents-system
kubectl rollout status deployment/platform-agent-gateway -n kubeagents-system
kubectl describe pod -n kubeagents-system -l app=platform-agent-gateway
```

## What the two steps change

- The Helm release: `N-1`'s chart version, two new revisions in `helm history`.
- The operator and agent images, at tag `N-1`; the sandbox image too when `N-1`'s chart has it,
  and the plugin images when `N-1`'s script is from after `0.6.0`. `0.4.0`, `0.5.0` and `0.6.0`
  all leave the plugin images on `N`'s tag. With a plugin enabled, `0.5.0`'s and `0.6.0`'s image
  check then refuses where the plugin is staged by an init container (GKE Autopilot, and Standard
  below 1.35), with both Helm moves already made. Where it is mounted as an image volume the check
  does not read it and passes, and `0.4.0` has no check. In every case, finish that rollback from
  the `N-1` checkout by re-tagging the two plugin keys by hand (`--reuse-values` for `0.4.0`, to
  match its script):

  ```bash
  helm upgrade kube-agents charts/kube-agents -n kubeagents-system --reset-then-reuse-values \
    --set plugins.pubsubPlatform.image.tag=<N-1> \
    --set plugins.stockoutInvestigator.image.tag=<N-1>
  kubectl rollout status deployment/platform-agent-gateway -n kubeagents-system
  ```

- The CRD schema, now `N-1`'s.
- Every object the chart renders, including the `PlatformAgent` resource, re-rendered from
  `N-1`'s templates. Objects `N`'s chart rendered and `N-1`'s does not are deleted by the upgrade;
  that is Helm's ordinary behaviour.
- Which values those templates are rendered with depends on the script. From `0.5.0` through
  `0.7.0` the re-tag is `helm upgrade --reset-then-reuse-values`: `N-1`'s chart defaults, with the
  values the install set on top. From the first release after `0.7.0` it is the same, less any
  value the install set that `N-1`'s values schema refuses as undeclared. The script drops and
  names each such value before any of `N-1` is applied when it is given `--drop-undeclared-values`,
  and names and stops on it when it is not. `0.4.0` and earlier use `--reuse-values`, which
  keeps every value `N`'s release computed, defaults included, so a chart default `N` changed
  stays at `N`'s value after a rollback to `0.4.0` even though the chart version reads `0.4.0`.

## What they leave as it is

Terraform state and every GCP resource. The Helm-only modes write nothing to state, so it keeps
recording `N` as the installed tag. What `./upgrade.sh --plan` then reports depends on the copy it
runs from. The `N-1` checkout's script carries `N-1` as its baked version, so it plans at `N-1` and
the report holds the re-tag along with every composition difference between `N-1` and `N`, which is
the next section's subject. A copy carrying no baked version plans at the tag state records
instead, and the re-tag is not in that report.

The state and the cluster disagree on the tag until
the next `--upgrade-mode=full`, which re-applies whatever tag it is given. The `terraform.tfvars`
in the `N-1` checkout is regenerated on every run and is not a record of anything.

Secrets. The script never rewrites a Secret value that exists. A key that `N-1`'s script knows and
finds missing is generated and added, which is what a forward upgrade does too.

Objects `N`'s operator created that `N-1`'s operator does not know. The operator only reconciles
what its own release renders, so an object introduced by a later release stays in place, on `N`'s
image, unmanaged, until the next forward upgrade re-adopts it.

The shell sandbox is the current example: rolling back to a release whose chart has no `agentSandbox` values (`0.4.0` and earlier)
leaves the `platform-agent-shell` StatefulSet behind, and that release's harness step re-tags the
agent alone. It keeps running until its pod next restarts: the same Helm move deleted the
`platform-agent-shell-authorized-keys` Secret it mounts, because `0.4.0`'s chart does not render
it, so the replacement pod stays in `ContainerCreating`. That is harmless to the `0.4.0` agent,
which has no sandbox, and the next forward upgrade renders the Secret again.

Fields `N` added to the `PlatformAgent` schema. Once `N-1`'s CRD is applied, the API server prunes
them from the stored object, and `N-1`'s chart does not render them. The full mode discards the
Helm values that produced them. A re-tag by the script of `0.7.0` or earlier keeps those values in
the release's recorded values: a later forward re-tag renders them again, and the schema refusal
below turns on them. A re-tag by a script from after `0.7.0`, run with `--drop-undeclared-values`,
drops each one `N-1`'s values schema refuses as undeclared. After such a rollback the release no
longer records it, and the next forward re-tag renders it from `N`'s chart default until a
full-mode apply sets it again.

The agent's persistent volume, apart from what the entrypoint re-syncs from the image. The
harness step rolls the pod, and the volume follows it; what the next start does to it is `N-1`'s
entrypoint's doing, and every published release's entrypoint does the same. Skills are not kept:
on every start the entrypoint replaces the platform profile's `skills/` whole from the image, and
a cluster profile's whenever its boot stamp does not match the image, which a start on a
different image always is. A skill `N` added is therefore gone at the first start after the
harness step rather than staying and failing on use
([Skills](/kube-agents/concepts/skills/#importing-external-skills) says the same of an injected
skill).

The platform profile's persona files, governance, hindsight configuration and plugin directories
are overwritten with `N-1`'s copies too, though a governance file only `N` shipped stays, because
that overlay prunes nothing. The default profile's persona files and the shared scripts are
overwritten the same way.
Its plugin directories depend on `N-1`. A release after `0.27.0` cut from `main` overwrites every
plugin directory the image ships, except `hermes_otel`, which follows the `cp -ru` rule below. A
plugin or module only `N` shipped stays, and a plugin's own state files survive, because that copy
prunes nothing. Releases `0.21.0` to `0.27.0` overwrite `bootstrap_onboarding` only, and `0.20.0`
and earlier overwrite none, so with those every other default-profile plugin directory follows the
`cp -ru` rule.

Cron definitions are merged per job id: `N-1`'s image wins every key
it ships, the scheduler's own state stays, and a job only `N` shipped keeps its entry and keeps
firing, now against `N-1`'s tools. The exception is a job the Hermes cron off-switch keeps off
because its built-in AgentSchedule runs it: from the release that carries the off-switch, it stays
off on a rollback while the operator still marks it. The rest of what the image seeds is copied with `cp -ru`,
which skips any file the volume holds that is newer, so those files stay at `N`'s copy, and the
state the agent itself wrote is kept.

A cluster profile's remote MCP entries. Since the `gke` and `developer_knowledge` MCP servers went
through the credential proxy, the entrypoint rewrites those two entries in every cluster profile's
`config.yaml` (and the platform profile's, when it is the front door) to the proxy's relay. An
earlier release's entrypoint repairs only the User-Agent header in them, so after a rollback across
that change each Cluster Agent's two servers name a relay address the older operator never sets,
and every call to them fails.

Put the two entries back from the rolled-back image's own templates,
keeping the rest of each file, from the gateway's `platform-agent` container. The command covers
every cluster profile and, when the platform profile is the front door, that one too:

```sh
python3 - <<'PY'
import glob, os, yaml
home = os.environ.get("PLATFORM_AGENT_HOME", "/opt/data")
targets = [(path, "/opt/cluster-template/config.yaml")
           for path in glob.glob(f"{home}/profiles/cluster-*/config.yaml")]
if os.environ.get("HERMES_GATEWAY_PROFILE") == "platform":
    targets.append((f"{home}/profiles/platform/config.yaml", "/opt/platform-template/config.yaml"))
for path, template_path in targets:
    template = yaml.safe_load(open(template_path))
    live = yaml.safe_load(open(path))
    for name in ("gke", "developer_knowledge"):
        if name in template.get("mcp_servers", {}):
            live["mcp_servers"][name] = template["mcp_servers"][name]
    yaml.safe_dump(live, open(path + ".tmp", "w"), sort_keys=False)
    os.replace(path + ".tmp", path)
    print("restored", path)
PY
```

It prints each file it restored; an install with Cluster Agents that prints none is looking in the
wrong place.

## Reverting GCP resources too

```bash
./upgrade.sh --plan --image-tag <N-1>
./upgrade.sh --upgrade-mode=full --image-tag <N-1>
```

From the `N-1` checkout, the full mode applies `N-1`'s CRDs, then runs `terraform apply` on
`N-1`'s composition on top of the state `N` wrote. Its Helm half is not the re-tag: the
composition's own `helm_release` upgrades the release with `N-1`'s chart and the values `N-1`'s
composition computes from `install.env`. It sets neither `reuse_values` nor `reset_values`, so
the values the release recorded are discarded rather than reused. Anything in them that the
composition does not render goes with them: a value set by hand with `helm upgrade --set`, a key
`N`'s composition added, and on a `0.4.0` rollback the `N` defaults the pair's `--reuse-values`
kept.

The plan lists that as the `helm_release` change, next to the GCP resources. This is the GCP-level
revert: a resource `N`'s composition added is planned for destruction because `N-1`'s composition
does not declare it, and a setting `N` changed goes back.

Read the whole plan first. A plan that destroys a bucket, a KMS key or the cluster is a decision to
take with what those resources hold in front of you, not a rollback step. The composition on `N`
may have added a resource that now carries data. The plan's exit code follows Terraform's: `0` for no changes,
`2` for changes, `1` for an error.

The composition refuses some of those destructions itself: its `lifecycle.sh` exits before
`terraform apply` when the regenerated configuration disagrees with state on the cluster, the
agent's service account, the CMEK key, the release namespace, the Pub/Sub subscription or the
minter key. That refusal comes after the full mode's CRD apply, so it leaves `N-1`'s CRDs in
place, as the schema refusal below does when `N-1` is `0.7.0` or earlier. How to read a `destroy` line in the plan, as missing
configuration first and real drift second, is in the
[installer README](https://github.com/gke-labs/kube-agents/blob/main/scripts/installer/README.md).

## Checking the result

```bash
kubectl get deployment platform-agent-gateway -n kubeagents-system \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="platform-agent")].image}{"\n"}'
kubectl get deployment kube-agents-controller-manager -n kubeagents-system \
  -o jsonpath='{.spec.template.spec.containers[*].image}{"\n"}'
kubectl get platformagent platform-agent -n kubeagents-system \
  -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{"\n"}'
kubectl get deployment platform-agent-gateway -n kubeagents-system \
  -o jsonpath='{range .spec.template.spec.initContainers[*]}{.image}{"\n"}{end}{range .spec.template.spec.volumes[*]}{.image.reference}{"\n"}{end}'
kubectl get pods -n kubeagents-system
helm history kube-agents -n kubeagents-system
```

Both images end in `:<N-1>`, and so does every plugin image the fourth command lists (the lines
naming `pubsub-platform` or `gke-stockout-investigator`). A plugin installed on its own, outside
the release, keeps its own tag and is not the rollback's to move. The `Ready` condition reads
`True`, the gateway pod is `Running`, and the newest Helm revision is `deployed` at chart version `N-1`, with the operator step's
revision `superseded` just before it. `kubeagents-system` is the default namespace; an install
that set `NAMESPACE` in `install.env` uses that one. `platform-agent` is the chart's default
`platformAgent.name` value.

## When a rollback is refused

The first three refusals happen before anything on the cluster moves, and the fourth before any of
`N-1` is applied. The last two land in the operator step after `N-1`'s CRDs are applied, except
that from the first release after `0.7.0` the script makes the schema check itself, before the CRD
apply. Helm checks before it renders or applies anything, so the release itself keeps its last
revision.

- **The sources do not match the tag.** The checkout's `HEAD` is not the tag's commit, the tree
  has uncommitted changes, or the bundle's baked version is not the `--image-tag` given. Start
  again from a clean checkout or bundle of `N-1`.
- **No install configuration.** No `install.env` was found in `KUBE_AGENTS_INSTALL_ENV`, the
  checkout the script runs from, the working directory, or (when run from outside a checkout)
  `$HOME/kube-agents`. Or `KUBE_AGENTS_INSTALL_ENV` names a file that is not there, which is
  reported by that path rather than searched past. Supply the install's own file; a fresh one
  written from memory re-renders the `PlatformAgent` with whatever it forgets.
- **A commit between `N` and `N-1` is marked as a breaking change.** The script names each one, as
  a short SHA and its subject, after `kubectl` has been pointed at the cluster and before the
  Secret backfills. It reads the history from the checkout when that is a full (not shallow) clone
  with both commits, and otherwise from GitHub; when a rollback between two release tags cannot
  read it, the run also stops. Read the named commits, then re-run with
  `--allow-breaking-downgrade`. `--plan` reports the same commits as a warning and does not stop.
- **The memory store cannot be checked and the configuration does not name one.** A rollback runs
  `upgrade.sh`, and its `terraform.tfvars` is regenerated in every mode. An `install.env` with
  no `MEMORY` line therefore makes the run ask the cluster whether it is running Hindsight rather than
  default to a value that would plan the store away. If the cluster cannot be asked, the run stops.
  This lands after `kubectl` has been pointed at the cluster and, on a real run, after the Secret
  backfills, but before `N-1`'s CRDs are applied. Record `MEMORY=hindsight|file|off` in
  `install.env`, or restore access to the cluster and re-run. See
  [Upgrade](/kube-agents/install/upgrade/#when-an-upgrade-is-refused).
- **`N-1`'s chart carries a values schema and `N` added a chart value.** Every release after
  `0.5.0` ships a `values.schema.json` that closes each level of the chart's values. Through
  `0.7.0` the re-tag reuses the values the release recorded with no way to drop one, so a key
  `N`'s install set that `N-1`'s chart does not declare fails Helm's schema check. Helm checks
  before it renders, so the release keeps its last revision, but in the operator step the CRD
  apply has already run: put `N`'s CRDs back from the `N` checkout with the same command the
  script uses, `kubectl apply --server-side --force-conflicts -f charts/kube-agents/crds/`. For a
  pair whose `N-1` is `0.7.0` or earlier the Helm-only rollback therefore does not complete.

  From the first release after `0.7.0` the re-tag checks the recorded values against the schema before
  any of `N-1` is applied, and names and stops on each key the schema refuses as undeclared. Given
  `--drop-undeclared-values` it drops those keys instead, so with the flag the refusal no longer
  happens where `N-1` is that release or later. The full mode completes either way, because its
  Helm release renders from the composition's values rather than the recorded ones (the section
  above), at the price of a GCP-level apply and the plan read that goes before it.

  Two pairs are refused this way, each on an install the newer release's composition applied (a
  fresh install of it, or a full-mode upgrade to it). `0.7.0` rolling back to `0.6.0`: `0.7.0`'s
  composition records `litellm.maxTokens` on every apply, and `0.6.0`'s chart does not declare it.
  The first release after `0.7.0` rolling back to `0.7.0`: its composition records
  `platformAgent.scope` on every apply, empty lists included, and
  `platformAgent.harness.driftDetector` on an install with `enable_drift_pubsub`, and `0.7.0`'s
  chart declares neither. Either stops at the operator step with a schema error naming the key:
  `at '/litellm': additional properties 'maxTokens' not allowed` from a current Helm,
  `litellm: Additional property maxTokens is not allowed` from an older Helm 3 release. Take
  either through the full mode from the `N-1` checkout: `./upgrade.sh --plan --image-tag <N-1>`,
  read the plan, then `./upgrade.sh --upgrade-mode=full --image-tag <N-1>`.

- **`N`'s operator owns an object that `N-1`'s chart renders.** Helm refuses to adopt an object
  that carries another manager's ownership labels (`exists and cannot be imported into the
current release: invalid ownership metadata`). The `litellm-policy` NetworkPolicy is the case
  in hand: every chart through `0.5.0` renders it, and from the first release after `0.5.0` the
  operator creates and labels it instead. A rollback from that release to `0.5.0` or earlier is
  therefore refused at the operator step's `helm upgrade`, with `N-1`'s CRDs already applied and
  the release still at its last revision.

  The way through is the chart README's
  [handoff](https://github.com/gke-labs/kube-agents/blob/main/charts/kube-agents/README.md#handing-litellm-policy-back-to-helm):
  scale `N`'s operator to zero, relabel and annotate the object for Helm, then run the two
  commands; the operator step adopts it. Put `N`'s CRDs back first if the refusal has already
  happened, as for the schema case.

A further refusal is a future one. The API server rejects a CRD whose `spec.versions` drops a
version still listed in `status.storedVersions`. So if `N` introduced a new API version of the
`PlatformAgent` CRD and objects were stored in it, the operator step fails at the CRD apply,
before anything moves. Every published release serves `v1alpha1` alone; it is here so that the
day it happens the error is recognised as the rollback boundary it is.

Two things this page does not do. `helm rollback kube-agents <revision>` reverts the chart and
values to an earlier revision without applying that revision's CRDs and without the source check,
which is why the runbook goes through `upgrade.sh`. `upgrade.sh` itself uses `helm rollback` only
to un-stick a release left in a `pending-*` state. And nothing here restores data: the agent's
volume, the Terraform state bucket and anything `N`'s agent wrote to a repository or a cluster are
where `N` left them.
