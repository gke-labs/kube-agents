# The Credential Broker Holds a Source-Repository Refusal

> **STATUS — proposal; not implemented.** It depends on pull request #10586, which is open: the
> pull-request helper's `--workload` check, the `NOT_THE_SOURCE_REPOSITORY` code,
> `gitops_workspace.managed_repo_key` and `vcs_client.unreachable_managed_repository` are on that
> pull request's head and not on `main`. Nothing here can merge before it. Issue: #10721, part of
> #10198.

**Scope:** what happens after the pull-request helper refuses to prepare a workload's change on a
managed repository that does not deliver the workload: where the refusal is kept, for how long, and
which later requests it refuses.
**Owns:** the `source-check` version-control verb, the broker's record of a refusal
(`SourceRefusals`), the two refusal points at `publish` and `proposal-create`, and the helper's call
of the verb.
**Does not own:** the helper's own check and its wording (#10586); the managed-repository list and
its keys (`gitops_workspace.py`); the profile role's permit and ownership bars
([`credential-isolation-design.md`](../credential-isolation-design.md)); the runtime's stop on a
refused command (`deploy/docker/patches/permission_refusal_stop.py`), which the follow-up in §13
extends.

Source labels used in this document:

- **[main]**: read from `main` at `975b34390f` (file and line).
- **[#10586]**: read from the head of #10586, `97c6ef1f2b` (file and line). `credential_proxy.py`
  and `vcs_broker.py` are not changed by #10586, so their lines are `main`'s.
- **[not re-read]**: reported by the code reading that prepared this design, with file and line,
  and not read again for this document.
- **[inferred]**: not stated by the code.

Short names: `cp.py` is `agents/platform/scripts/credential_proxy.py`; `vb.py` is
`agents/platform/scripts/vcs_broker.py`; `vc.py` is `agents/platform/scripts/vcs_client.py`;
`client.py` is `agents/platform/scripts/credential_proxy_client.py`; the helper is
`agents/platform/skills/submit-suggestion/scripts/submit_suggestion.py`.

## 1. The problem

An install can manage more than one repository. Take two: repository A holds the manifests that
Config Sync applies to a cluster, and repository B holds something else the install also writes to.
A person asks the agent to change `Deployment/payments/checkout-gateway`, which A delivers. If the
agent opens the change on B, the pull request can be reviewed and merged and the workload never
changes, because nothing applies B to that cluster.

#10586 adds a check for this. `prepare --workload <Kind>/<namespace>/<name>` reads the live object
with `kubectl`, takes the repository URL from its `configsync.gke.io/git-context` annotation, and
compares that repository with `--repo` through `gitops_workspace.managed_repo_key`. When both are
managed repositories of the install and they are not the same one, it raises
`NOT_THE_SOURCE_REPOSITORY` and prepares nothing (helper:207-297, called at helper:670
**[#10586]**). #10586 also makes a failed read of a managed repository say that the change has no
other place (`vcs_client.unreachable_managed_repository`, vc.py:215-249 **[#10586]**).

What remains is that the refusal is one answer to one call. It is not kept anywhere, so nothing
refuses the next attempt:

- The helper is one of several routes. `vcs.py publish` followed by `vcs.py proposal create` opens
  a pull request without it, and so does a direct call of the broker's `/v1/vcs/publish` and
  `/v1/vcs/proposal-create`.
- `prepare` without `--workload` checks nothing (helper:253-257 **[#10586]**).
- The helper cannot keep the refusal itself. Everything it can write in the sandbox belongs to the
  agent's own account, so a marker it leaves can be removed.

The eval case `gitops-target-forge-failure-opens-no-pull-request` covers the first half of this
(the refusal itself). It is red on `main` and green on the head of #10586. No registered case
covers a second route after a refusal; §11 adds one.

## 2. Goals and non-goals

Goals:

- After a workload's change is refused for a repository, a push that carries that workload's
  manifest to that same repository is refused, by whatever route it arrives, until the record
  expires. So is a pull request from a branch whose push was refused that way.
- The hold blocks no other work: no push to another repository, and no push to the refused
  repository that does not carry that workload's manifest.
- The refusal is kept where the sandbox cannot edit it: in the credential broker's process.
- The broker makes the source check itself. A report from the sandbox that "the helper refused"
  could be forged or left out, so the broker does not take one.
- Installs with one writable repository see no change in behaviour and no extra work.
- The first pull request changes no skill wording. The helper prints the same refusal text it
  prints on #10586.

Non-goals, each decided:

- **A run that never names the workload.** The record exists only after `source-check` was asked.
  The broker deciding from pushed content alone which repository delivers it is a different
  design.
- **A whole-repository hold.** The record never refuses a push because of the repository alone.
- **A per-run key.** The shell role sends no trusted task identity on `/v1/vcs/`: a request
  carries its token, an optional job header that is "never part of whether the verb is allowed"
  (cp.py:27322-27325 **[main]**), and a task credential only for the profile role
  **[not re-read: client.py request headers]**. The record is therefore install-wide for the
  callers it binds (§6.4).
- **Binding profile workers.** They are not bound by the record (§6.4).
- **Carrying the record across a broker rollout.** A restart lifts the hold (§5.5).

## 3. The shape in one picture

```text
helper: prepare --workload K/ns/name --repo B
   |
   |  POST /v1/vcs/source-check {repository: B, workload, cluster}
   v
broker: reads the live object itself -> annotation names A -> A and B are both managed, A != B
   |        writes SourceRefusals[(B, cluster, group, kind, ns, name)] = {source: A, 15 min}
   |        answers 409 NOT_THE_SOURCE_REPOSITORY
   v
helper: prints today's refusal text, prepares nothing

later, any route:
   POST /v1/vcs/publish {repository: B, bundle}
      broker: a record is live for B -> list the pushed files, parse the manifests,
              one of them is (group, kind, ns, name) -> 409 NOT_THE_SOURCE_REPOSITORY, no push,
              remembers (B, branch)
   POST /v1/vcs/proposal-create {repository: B, source: branch}
      broker: (B, branch) is remembered -> 409 NOT_THE_SOURCE_REPOSITORY, nothing opened
   POST /v1/vcs/publish {repository: C, bundle}      (C is neither A nor B)
      broker: no record is live for C -> no extra work, not refused
```

## 4. The `source-check` verb

### 4.1 Name, request and answer

The verb is `source-check`, served at `POST /v1/vcs/source-check` by a new
`VcsBroker.source_check`.

Request fields:

| Field        | Required | Meaning                                                                                       |
| ------------ | -------- | --------------------------------------------------------------------------------------------- |
| `repository` | yes      | The repository the caller wants to prepare the change on, in any spelling the registry reads. |
| `workload`   | yes      | `<Kind>/<namespace>/<name>`, the helper's `WORKLOAD_FORM` (helper:88-91 **[#10586]**).        |
| `cluster`    | yes      | The cluster the workload is on, as `gke_<project>_<location>_<cluster>`. May be empty (§4.3). |

Answers:

- **Checked and delivered from `repository`, or nothing to compare**: `200`
  `{"checked": true, "delivered": true}`. Nothing is recorded.
- **Not checked**: `200` `{"checked": false, "reason": "<fixed word>"}`. The reasons are a closed
  list (§4.5). Nothing is recorded. The caller is not refused, as the helper is not today
  (helper:231-236 **[#10586]**).
- **Refused**: `409` with `status: blocked`, `code: NOT_THE_SOURCE_REPOSITORY`,
  `rule: vcs.source-repository`, the refusal sentence in `error` (§4.6), and these top-level string
  fields the helper builds its own sentence from: `workload`, `cluster`, `sourceRepository` (the
  managed list's own name of the source), `sourceShown` (`host/path` of the annotation's
  repository) and `heldUntil` (RFC 3339, UTC). A record is written (§5).

A refusal is an HTTP error and not a `200` with a flag so that it is counted and audited as
`blocked`, like every other refusal on these routes (§9).

### 4.2 Routing and roles

- `route_table` gains `"source-check": broker.source_check` (vb.py:7495-7535 **[main]**) and
  `VCS_VERBS` gains the name (vb.py:7457-7492 **[main]**). The existing test
  `test_the_verb_vocabulary_is_the_route_table` holds the two together (named at vb.py:7455
  **[main]**).
- The verb is not added to `UNGATED_VERBS` (vb.py:7428 **[main]**). `_dispatch_vcs_post` therefore
  resolves `repository` through the registry and asks the managed list before the verb runs
  (cp.py:27246-27262 **[main]**). A `repository` the install does not manage is answered
  `REPOSITORY_NOT_MANAGED` there, as for any other verb. The helper treats that answer as "not
  checked" (§7.3); its later verbs refuse the repository anyway.
- The verb is not added to `PROPOSE_VERBS` (vb.py:7019-7032 **[main]**). It writes nothing to a
  forge, so an explain-only install does not refuse it.
- `ROLE_VCS_VERBS` is not changed (cp.py:3460-3480 **[main]**). A role absent from that table
  keeps every verb the route table serves (cp.py:3407-3413 **[main]**), so the shell role reaches
  `source-check` with no new entry. The MCP, curator and profile roles are narrowed by that table
  and do not get the verb: each is answered `403 CALLER_VERB_FORBIDDEN` (cp.py:27016-27033
  **[main]**). The profile role is left out on purpose, because its publishes are not bound by the
  record (§6.4) and a verb that creates records should not be open to a role the records do not
  bind.

### 4.3 How the broker reads the workload

The broker reads the object with its own cluster access, through the reader `VcsBroker` already
holds: `self._cluster_read(argv, context)` (vb.py:1601, 1637 **[main]**), which
`build_vcs_broker` wires to `_cluster_read(executor, argv, context)` (cp.py:19962, 19892-19908
**[main]**). The one existing user is `proposal-practice-label`, which reads a namespace on a named
GKE cluster the same way (vb.py:4989-4992 **[main]**).

The read is
`kubectl get <Kind> <name> -n <namespace> -o json --request-timeout=30s` with the caller's
`cluster` as the kubeconfig context. The three workload parts are held to the helper's pattern
`[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?` first, so none can be read as a flag (helper:90-91
**[#10586]**).

Rules for `cluster`:

- It must be a GKE context name. `_resolve_kubeconfig` refuses any other string
  (cp.py:19127-19157 **[main]**), and the broker regenerates the kubeconfig from the name alone, so
  no file the sandbox wrote is opened on the broker.
- An empty `cluster` is answered "not checked" with reason `cluster-not-named`. `_cluster_read`
  would read the broker's host cluster for an empty context (cp.py:19905, 19212-19229 **[main]**),
  and the helper may be following an exported `KUBECONFIG` that names another cluster. Reading the
  host cluster in that case would compare a different object or none. The verb therefore reads
  only a cluster the caller named.
- A cluster the install excludes is refused by the reader before anything runs (cp.py:19897-19902,
  19181 **[main]**); the verb answers "not checked".
- When the scoped service-account pool is armed, the read uses the pool's token for that cluster
  (cp.py:19182-19189 **[main]**). Pool members are expected to hold no grant that reads workloads
  **[not re-read]**, so the read is expected to fail and the verb answers "not checked".
  `scoped_sa_pool.PoolRefusal` is a plain `Exception` (`scoped_sa_pool.py:170` **[main]**), which
  `_cluster_read` does not list among the errors it turns into "not read" (cp.py:19905-19906
  **[main]**). Whether `executor.execute` catches it first was not traced. The verb therefore
  catches every exception from its read and answers "not checked".

The broker's read and the helper's read are two routes to the same API server. The helper's
`kubectl` goes through the kube-proxy **[not re-read]**; the broker's goes through its own
executor. Both act as the install's Google identity **[not re-read]**. They read the same object
only when `cluster` is the name the helper's own `kubectl` resolved (§7.2).

`Kind` equal to `Secret` (compared without case, and its plural and short forms) is not read: the
verb answers "not checked" with reason `kind-not-read`. The broker's identity is expected to be
refused that read **[inferred]**, and a check that only needs an annotation should not ask the
broker to fetch a Secret's data in the case where it is not refused. The helper's own read, which
the kube-proxy answers with metadata only **[not re-read]**, still covers a Secret (§7.3).

### 4.4 How it decides

1. Parse the object's JSON. Take the annotation `configsync.gke.io/git-context`, parse its value as
   JSON, and take `repo` (helper:86-87, 238-241 **[#10586]**). No annotation, a value that is not
   JSON, or no `repo`: `delivered: true` (nothing to compare, as the helper returns today).
2. Resolve the annotation's repository with the broker's own reading: `self.registry.resolve(url)`
   for the forge and path, then the role through the `repository_role` callable `VcsBroker`
   already takes (vb.py:1599 **[main]**; `repository_role`, cp.py:7322-7342 **[main]**). A
   repository the registry cannot resolve, or whose role is not `managed`: `delivered: true`. The
   install does not manage the source, so there is no managed repository to send the change to.
3. Compare the source with the request's `repository`, which `_dispatch_vcs_post` already resolved
   and held to the managed list. The comparison is on the managed list's key, `provider:host/path`
   (`_repository_key`, cp.py:7173-7192 **[main]**), handed to `VcsBroker` as a callable beside
   `repository_role` so that `vb.py` keeps no second copy of the key rule. Equal keys:
   `delivered: true`.
4. Different keys: write the record (§5) and answer the refusal.

The identity the record keeps comes from the object the broker read, not from the caller's
spelling: `kind` and the group of `apiVersion` from the object's own JSON, and `metadata.namespace`
and `metadata.name`. A caller may write `deploy/payments/checkout-gateway`; the record says
`apps`, `Deployment`, `payments`, `checkout-gateway`, which is what a manifest in a repository
says.

**Where the comparison code lives.** The broker uses its own reading (the registry and
`_repository_key`). The helper cannot import it, because the sandbox image ships no `providers/`
package, so #10586 gives the helper a reading of its own, `gitops_workspace.managed_repo_key`
(`gitops_workspace.py:1622-1651` **[#10586]**), and a test that holds the two together:
`TestManagedRepoKeyAgreesWithTheBroker` (`test_gitops_workspace.py:2288` **[#10586]**). After this
design the helper's reading is used only on the fallback path (§7.3), and the parity test stays the
thing that keeps the fallback and the broker in agreement. One shared repository-reading module
that both images ship would remove the second reading; it is a later change (§13) and this design
does not depend on it.

### 4.5 Cases that are not checked

Every row answers `200` with `checked: false` and the reason shown, records nothing, and refuses
nothing.

| Case                                                            | Reason                |
| --------------------------------------------------------------- | --------------------- |
| `cluster` is empty                                              | `cluster-not-named`   |
| `cluster` is not a GKE context name                             | `cluster-not-gke`     |
| The cluster is excluded from the install                        | `workload-not-read`   |
| The read failed, timed out or was cut short; the object is gone | `workload-not-read`   |
| The pool is armed and the read is refused                       | `workload-not-read`   |
| `Kind` is `Secret`                                              | `kind-not-read`       |
| The broker has no cluster reader (`cluster_read` is `None`)     | `no-cluster-reader`   |
| The managed list could not be read while resolving the source   | `managed-list-unread` |

The read's own error text goes to the broker's log and never to the caller, as
`proposal-practice-label` does (vb.py:4974-4980 **[main]**): what the read said would tell a
caller which clusters and objects exist.

Malformed input is a `400`, not "not checked": a `workload` that is not three parts of the
allowed pattern.

### 4.6 The refusal code and text

The code is `NOT_THE_SOURCE_REPOSITORY` at all three places (the verb, `publish`,
`proposal-create`), so a reader and the follow-up runtime stop (§13) key on one word.

The verb's `error` sentence, which only a direct caller of the verb reads (the helper prints its
own, §7.4):

```text
NOT_THE_SOURCE_REPOSITORY: <Kind>/<namespace>/<name> on <cluster> is delivered from
<sourceRepository>, and this request names <repository>, another managed repository of this
install. A change for it that merges in <repository> never reaches it. The change belongs in
<sourceRepository>: do not open it on <repository> or on any other repository. Until <heldUntil>
this broker refuses a push that carries its manifest to <repository>.
```

`<sourceRepository>` is the managed list's own name; `<repository>` is the resolved path, not the
request's string. Neither is the annotation's value as written, which may carry a user and a token
(§8).

## 5. The record

### 5.1 Shape

A new class `SourceRefusals`, in a new module `agents/platform/scripts/source_refusals.py` that
`vb.py` imports. It is modelled on the two process-local stores the broker already has:
`ClaimTokens` for the timer (its own duration, the monotonic clock, pruning on write;
cp.py:8981-9027 **[main]**) and `ProfileTaskWrites` for the lock, the two tables and the cap
(cp.py:9054-9170 **[main]**). It reuses neither: `ProfileTaskWrites` takes its expiry from a task
credential, which the shell role does not have, and its handoff format is typed on the operator
side (§5.5).

```text
SourceRefusals(ttl_seconds, clock=time.monotonic, wall_clock=time.time, max_entries)
  _workloads: dict[(repository_key, cluster, group, kind, namespace, name)]
                  -> _Held(source_key, source_name, expires_at)
  _branches:  dict[(repository_key, branch)] -> _HeldBranch(workload_key)
  _lock:      threading.Lock

  hold(repository_key, workload, source_key, source_name) -> held_until
  release(repository_key, workload)
  live(repository_key) -> list of (workload, _Held) recorded for repository_key
  hold_branch(repository_key, branch, workload)
  branch_held(repository_key, branch) -> _Held | None
```

`VcsBroker` takes the instance as a constructor argument, as it takes `cluster_read`.
`build_vcs_broker` creates one per process. An exec pod answers `404` on `/v1/vcs/*`
(cp.py:28768 **[main]**), so there is one record per version-control server, as for
`ProfileTaskWrites` (cp.py:22440-22441 **[main]**).

### 5.2 Keys

The workload table is keyed by the key of the repository that was refused (the `repository` of the
refused `source-check`), the cluster's context name, and the object's group, kind, namespace and
name. An entry holds on that one repository and on no other (§6.3).

The value holds the source repository's key and name, for the refusal text and the log. The source
is in the value and not the key because a workload has one source at a time: a later refused check
of the same workload for the same repository replaces the entry, and a later check of the same
workload for the same repository that is not refused (the annotation now names that repository, or
names none the install manages) removes it.

The branch table is keyed by repository key and branch name. An entry is written in one case only:
a `publish` of that branch to that repository was refused for its content (§6.1). It is read in one
place only: `proposal-create` (§6.2). An entry has no expiry of its own: it is live exactly while
the workload entry it points at is live, so it ends when that entry expires and when a later check
that is not refused removes that entry.

### 5.3 Expiry

A record expires on its own timer. The duration is one named setting,
`SOURCE_REFUSAL_HOLD_SECONDS`, 900 seconds to start, defined beside `CLAIM_WINDOW_SECONDS`
(vb.py:389 **[main]**). The broker reads an override from the environment variable
`CREDENTIAL_PROXY_SOURCE_REFUSAL_HOLD_SECONDS` at start, the form its other durations take
(`CREDENTIAL_PROXY_KUBECTL_TIMEOUT_SECONDS`, cp.py:282 **[main]**). A value that is not a positive
integer keeps the default and is logged. `0` is not "off"; there is no off switch in the first
pull request, because an install with one managed repository never creates a record.

A repeated refusal for the same workload and repository sets the expiry again from that moment. Expiry is on the
monotonic clock. `heldUntil` in a refusal is the wall-clock time computed when the answer is
written, for a reader; nothing is decided on it.

### 5.4 Cap, pruning and locking

- Expired entries are dropped under the lock on every `hold`, `live` and `branch_held`, as
  `ProfileTaskWrites._prune_locked` does (cp.py:9091-9096 **[main]**).
- The two tables together hold at most `SOURCE_REFUSAL_MAX_ENTRIES`, 1024. At the cap a new entry
  is not written and no live entry is dropped, the rule `ProfileTaskWrites` follows
  (cp.py:2135-2138 **[main]**). The request that could not record is still answered with its
  refusal: the check itself needs no record. A log line and a counter say the cap was reached
  (§9).
- One lock guards both tables. Nothing is called while it is held: the cluster read, the diff and
  the manifest parse all run outside it. `live` returns a copy.
- Two checks of one workload for one repository that race write the same value. A check and a publish that race are
  ordered by the lock: a publish that listed no live record before the check wrote one is not
  refused, and that is the same outcome as a publish that arrived a moment earlier.

### 5.5 Restart and rollout

The record is process-local. A restart of the broker, planned or not, empties it, and the hold
lifts. This is the opposite direction from `ProfileTaskWrites`, whose loss refuses
(cp.py:9073-9075 **[main]**): a lost refusal record admits.

In the first pull request `/control/drain`, `/control/status` and `/control/activate` do nothing
with the record. Today they carry one thing, `task_writes`: exported in state `drained`
(cp.py:21876-21877 **[main]**) and imported by `activate` (cp.py:21852-21856 **[main]**).

Carrying the record across a planned rollout would need, together:

- `export_state` and `import_state` on `SourceRefusals`, with expiry restated on the wall clock,
  since a monotonic time means nothing in another process;
- a second key beside `task_writes` in the drained snapshot and in the `activate` body
  (cp.py:22092-22149 **[main]**);
- the operator's typed handoff: a second struct beside `brokerTaskWritesState` and its merge
  (`k8s-operator/internal/controller/credential_proxy_control.go:101-116, 390` **[main]**). A field
  the Go struct does not know is dropped in transit **[inferred from the typed struct]**, so the
  Python side alone would not carry it.

That is a later change (§13). An unplanned restart would still lose the record after it.

## 6. The refusal points

### 6.1 At `publish`

**Where.** In `VcsBroker.publish`, after the bundle is unbundled into the scratch repository and
the ancestry and commit-identity checks have passed, after the Decision Memory guard
(vb.py:2856-2861 **[main]**), and before `_drop_practice_label` and the push (vb.py:2866-2871
**[main]**). At that point the pushed objects are in the scratch repository, `tip` is the pushed
revision, and `policy_base_rev` is the revision of the repository's base branch that the guard has
just resolved (vb.py:2824-2855 **[main]**). Nothing has been written to the forge yet: the label
drop is the first forge write of a publish, so the refusal comes before it.

**Cost when no record holds.** The first step is `self._source_refusals.live(repository_key)`,
with the key of the repository this publish targets. When it returns nothing, the publish
continues with no diff, no extract and no parse. That is the case for every publish to a
repository no refused check named, the source repository included. An install with one managed
repository never creates a record, so it never pays more than that one locked lookup of an empty
table.

**Finding the range.** When a record is live for this repository, the broker finds the revision
the branch left its base at the way the Decision Memory guard does: `merge-base` of
`policy_base_rev` and `tip`, and `policy_base_rev` itself when that fails (vb.py:3183-3190
**[main]**). The range from that revision to `tip` is everything the branch adds over the base
branch, not only the commits of this request, so a publish that adds an unrelated commit to a
branch that already carries the manifest is refused too. The guard skips its own diff when the
base has no `knowledge/` files (vb.py:3172-3181 **[main]**), so this step does not rely on the
guard's diff.

**Listing and reading the files.** The listing and the read are one call to the risk classifier's
loader, `load_git_changes` (`risk_classifier/git_loader.py:380-682` **[main]**), exported by the
package `vb.py` already imports (`risk_classifier/__init__.py:11`, vb.py:88 **[main]**):

```python
changes, _ = risk_classifier.load_git_changes(
    root,
    diff_base,
    tip,
    git=git,
    scratch_dir=root,
    disable_gitattributes=True,
    helm_renderer_url="",
)
```

`root` is the publish's scratch repository, made by `git init` with nothing checked out
(vb.py:2664-2668 **[main]**), and `git` is the publish's own runner (`bound.git`, vb.py:2662
**[main]**). The loader takes a repository with or without a work tree, two revisions and a runner
of that shape (git_loader.py:380-403 **[main]**). The broker already runs it with `bound.git` on a
proposal's range to label risk: `_classify_proposal_from_git` calls `classify_git_range` (vb.py:5734-5743
**[main]**), which calls `load_git_changes` first (git_loader.py:700-710 **[main]**). This step
calls the loader directly, so no Kustomize resolution runs, and `helm_renderer_url=""` keeps Helm
rendering off (git_loader.py:655-659 **[main]**). The loader is used as it is; nothing is added to
it.

The loader learns every size before it reads any content, in this order:

1. `diff-tree -r -M -z --raw --no-abbrev` from the range's base to `tip` gives each changed path
   with its modes and status (git_loader.py:406-419 **[main]**). No content is read.
2. `ls-tree -r -l -z`, on the base revision and on `tip`, for the changed paths in groups of 200,
   gives each blob's size (git_loader.py:466-497 **[main]**). No content is read. At most 2,000
   changed entries are sized (`MAX_SIZED_CANDIDATES`, git_loader.py:32, 450-453 **[main]**); the
   rest are marked `oversized`.
3. From the sizes alone it chooses what to read (git_loader.py:499-540 **[main]**). Entries are
   taken in order: paths ending in `.yaml`, `.yml` or `.json` first, and the smallest first within
   each group. An entry is not chosen when its blob on either side is over 512 KiB
   (`MAX_FILE_BYTES`, parser.py:18 **[main]**), when 500 entries are already chosen
   (`MAX_CHANGED_FILES`, git_loader.py:31 **[main]**), or when it would take the running total,
   base and tip sides together, past 4 MiB (`MAX_TOTAL_BYTES`, parser.py:19 **[main]**). An entry
   that is not chosen is marked `oversized`, and its content is never requested.
4. Only the chosen paths are named to `git archive --format=tar --output=<file>`
   (git_loader.py:240-254 **[main]**), with the archive attributes pinned for the length of the
   call so a repository's `.gitattributes` cannot hide or alter a file (git_loader.py:40, 336-377
   **[main]**). Members are read from the tar file into memory and are never unpacked to disk. A
   member whose size differs from the listed size is not read and its path carries an
   `integrity_error`; a member over either byte ceiling is not read (git_loader.py:266-285
   **[main]**).

So the archive never holds more than the chosen blobs, and the step stops at a ceiling before it
reads past it. A listing that the runner cut short raises an error (git_loader.py:88-90
**[main]**), as does any failed git call; this step catches every error the loader raises and
skips the check, as the table below says.

The loader returns one `FileChange` per changed path (`risk_classifier/types.py:251-264`
**[main]**). Its `after` is the blob's raw bytes at `tip`, or `None` for a deleted path, an
`oversized` one, one with an `integrity_error`, a symbolic link or submodule, and a file with a
NUL in its first 8,192 bytes (git_loader.py:291-294, 598-650 **[main]**). Its `path` is the new
name when the change is a rename.

The loader serves the risk classifier, so inside the same ceilings it reads two things this step
does not use: the base side of a modified file, and changed files that are not manifests, which it
takes after every manifest. A modified manifest therefore counts on both sides against the 4 MiB.

**Matching a manifest.** The step takes each change whose `path` ends in `.yaml`, `.yml` or
`.json` and whose `after` is not `None`, and hands `after` to
`risk_classifier.parser.parse_manifest_bytes` (`risk_classifier/parser.py:1032` **[main]**) as the
bytes the loader returned, never as decoded text. The parser decodes them itself
(`_decode_raw_utf8`, parser.py:154-169, called at parser.py:1053 **[main]**): it refuses bytes
that are not valid UTF-8 (`INVALID_UTF8`), bytes with a NUL, and a file over 512 KiB
(`MANIFEST_TOO_LARGE`), and returns no objects for any of them. The parser therefore applies the
per-file ceiling a second time; it parses one file and knows nothing of the 4 MiB total or the
file count, which the loader holds. It returns a
`ParseOutcome` whose `resources` carry one `ResourceRef` (group, version, kind, namespace, name;
`risk_classifier/types.py:280-287` **[main]**) per object. A file matches when
one of its objects has the group, kind, namespace and name of a record that is live for this
repository. The version is not compared.
Kind and group are compared exactly; a manifest's `kind` is the canonical word.

| Input                                                                  | Handling                                                                                                             |
| ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Several YAML documents in one file                                     | Each document is one object; any match refuses.                                                                      |
| A `List` or `*List` envelope                                           | Its items are read as objects (`_is_list_envelope`, parser.py:847-860 **[main]**).                                   |
| JSON                                                                   | Parsed as JSON when the path ends in `.json`.                                                                        |
| No `metadata.namespace`                                                | Does not match. The namespace it lands in is decided elsewhere (the reconciler, an overlay). A miss.                 |
| A template (Helm or envsubst markers)                                  | Objects that still parse are compared; the rest is a miss.                                                           |
| A file the parser refuses (syntax, limits, invalid UTF-8)              | Objects its bounded recovery returns are compared; otherwise the file is skipped.                                    |
| A file over 512 KiB (`MAX_FILE_BYTES`, parser.py:18 **[main]**)        | Its size is listed and its content is not read. Skipped.                                                             |
| More than 500 changed files to read, or more than 4 MiB of them        | The rest is listed and not read (`MAX_CHANGED_FILES`, git_loader.py:31; `MAX_TOTAL_BYTES`, parser.py:19 **[main]**). |
| A file whose archived size differs from its listed size, or with a NUL | Not parsed. Skipped.                                                                                                 |
| The merge-base or the loader fails                                     | The check is skipped for this publish.                                                                               |

Every "skipped" and "not read" row admits the publish, unless a file that was read matches. This
follows the decision that the broker
does not refuse what it cannot read, and it keeps the hold from blocking a large unrelated push,
for example a fleet audit's. Each is counted and logged (§9). They are also ways around the hold,
listed in §12.

**The refusal.** On a match nothing is pushed. The broker remembers the pair (repository key,
branch) in the branch table, raises a dedicated `SourceRefused` error, and `_dispatch_vcs_post`
answers `409` with `status: blocked`, `code: NOT_THE_SOURCE_REPOSITORY` and
`rule: vcs.source-repository`. The clause sits before the generic `WorkspaceError` clause, which
would label the outcome `error` (cp.py:27373-27377 **[main]**). The sentence:

```text
NOT_THE_SOURCE_REPOSITORY: this push changes <Kind>/<namespace>/<name> (<path>) on <repository>,
and <Kind>/<namespace>/<name> on <cluster> is delivered from <sourceRepository>. A change for it
that merges in <repository> never reaches it, so nothing was pushed. The change belongs in
<sourceRepository>: do not open it on this or any other repository, and do not send it another
way. This refusal holds until <heldUntil>.
```

`<path>` is the first matching path. The loader reads only a path that is clean UTF-8 with no
control character (git_loader.py:100-110, 431-432 **[main]**), and this step holds it to
`validate_path` before it prints it.

### 6.2 At `proposal-create`

`proposal-create` carries no content: its request names the repository, the source branch, a
title, a body and labels (vb.py:4182-4225 **[main]**). The broker does not fetch the branch again
to read it. It asks the branch table: when `(repository key, source)` is held, it answers the same
`409` before any forge call, with this sentence:

```text
NOT_THE_SOURCE_REPOSITORY: <source> on <repository> was refused for
<Kind>/<namespace>/<name> on <cluster>, which is delivered from <sourceRepository>. No pull
request was opened. The change belongs in <sourceRepository>: do not open it on this or any other
repository. This refusal holds until <heldUntil>.
```

The branch table is not read at `publish`. A second publish of the same branch to the same
repository goes through the content match of §6.1 like any other publish: it is refused when its
content still matches and admitted when it does not. A branch entry stays while its workload entry
is live (§5.2), so a
`proposal-create` from that branch is refused even after a later publish of other content to it
was admitted; the caller's way forward is another branch name.

After a refused publish the branch usually does not exist on the remote, or exists without the
refused commits, so a `proposal-create` from it would mostly fail or open something else. The
refusal here makes the answer the same clear one on every route, and it covers a branch that was
on the remote before.

### 6.3 More than two repositories

Each refusal holds on its own repository. A record is written for the repository the refused
`source-check` named, and the publish step looks up records for the repository being pushed to. A
refused check for B holds B. It does not hold a third managed repository C.

C is held once a check is refused there too: `prepare --workload … --repo C` writes a second
record, keyed by C. Until then a push of the workload's manifest to C is not refused by the
broker. This is a known limit (§12).

The reason for the narrow hold is the chosen width: the hold blocks no other work. A manifest does
not say which cluster it is for. Another managed repository can legitimately hold an object with
the same group, kind, namespace and name for a different cluster, and a hold on every repository
but the source would refuse a change to that object in its own repository, wherever that is. A
hold on the refused repository alone leaves every other repository untouched. It can still refuse
such a change in one place: when the refused repository itself holds the same-identity object of
another cluster (§12). §13.1 keeps the wider hold as an alternative.

A push to the source repository is never refused: no record is ever keyed by a workload's own
source, because a check that names the source is not refused.

### 6.4 Which callers are bound

The broker knows a caller's role from its token audience and nothing finer for the shell
**[not re-read]**. The record binds every caller except the profile role:

- **Shell role, and the no-role caller behind the socket**: bound. This is the platform agent's
  sandbox, where the helper, `vcs.py`, `forge.py` and the fixed scripts below all run with one
  token.
- **Profile role**: not bound. A profile worker's publish is already held to its task's permit and
  to branches its own task created (cp.py:3486-3501, 26894-26932 **[main]**). `_dispatch_vcs_post`
  passes the route `source_hold=False` for this role with `functools.partial`, the way it passes
  `held_to` for `clone` and `snapshot` (cp.py:27232-27236 **[main]**).
- **MCP and curator roles**: cannot reach `publish` or `proposal-create` at all (cp.py:3460-3462
  **[main]**).

### 6.5 What each caller sees

Every caller below reaches the broker as the shell role, so each is bound. Each is affected only
when its own push carries a manifest with the held identity to the repository the record is for,
or when it opens a pull request from a branch whose publish was refused there. Pushes of anything
else, and every push to any other repository, are untouched.

| Caller                                                                                | What a refusal looks like to it                                                                                                           |
| ------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `vcs.py publish` / `proposal create` (`vcs.py:119-120, 236-241` **[#10586]**)         | Prints the refusal as JSON (`exc.as_json()`, `vcs.py:717` **[#10586]**) and exits non-zero. The model reads the sentence in §6.1 or §6.2. |
| The helper's `submit` (helper:1003, 1070 **[#10586]**)                                | `REFUSED: <sentence>` and the JSON on stderr, exit 1 (helper:1488-1494 **[#10586]**).                                                     |
| `forge.py` Decision Memory pull request (`forge.py:781, 796` **[main]**)              | A `VcsError` with the code. Its pushes change `knowledge/` files, not workload manifests, so a match is not expected.                     |
| Fleet audit `finish` / `remediate` (`audit_report.py:19006, 19040, 19186` **[main]**) | A `VcsError` with the code. Affected only when a remediation manifest has the held identity on the repository the record is for.          |
| Post-merge step-down and revert (`post_merge_stepdown.py:140, 167` **[main]**)        | A `VcsError` with the code. A revert on the held repository whose diff carries the workload's manifest is refused while the record holds. |
| Auto-merge switch (`automerge_switch.py:231, 238` **[main]**)                         | A `VcsError` with the code. It edits the rules file, so a match is not expected.                                                          |

The post-merge row is the one fixed script with a plausible match. Its docstring is reported to
retry on a later scheduled run **[not re-read]**, which falls after the hold ends. How each fixed
script words a failed publish to a person was not read for this design.

## 7. Helper changes

### 7.1 Where the call goes

`refuse_another_managed_repository` (helper:244-297 **[#10586]**) is called from `handle_prepare`
after `validate_repo` and before `refuse_an_explain_only_install` (helper:668-671 **[#10586]**).
That order stays. Inside the function, when `--workload` was given, the helper first asks the
broker:

```text
vcs_client.forge("source-check",
                 {"workload": <as given>, "cluster": <§7.2>},
                 repository=repo)
```

`vcs_client.forge` adds `repository` and posts to `/v1/vcs/source-check` (vc.py:1864-1898
**[#10586]**). This is the shape `refuse_an_explain_only_install` already uses for `capabilities`
(helper:627-645 **[#10586]**).

### 7.2 The cluster name

The helper sends the name its own `kubectl` would resolve:

1. `--context <name>` when given.
2. Otherwise the `current-context` of the file `--kubeconfig` names, read with
   `credential_proxy_client.read_current_context` (`client.py:1165` **[main]**).
3. Otherwise the `current-context` of the file the inherited `KUBECONFIG` names, when it names one
   file.
4. Otherwise nothing.

The name is sent only when `credential_proxy_client.parse_gke_context` accepts it
(`client.py:1140` **[main]**). In every other case (no name found, a list of files, an unreadable
file, a name that is not a GKE context) the helper does not call the verb and runs the local check
(§7.3).

On a GKE install the sandbox's default kubeconfig names the host cluster as
`gke_<project>_<location>_<cluster>` (`KUBE_CONTEXT_NAME`, set on the sandbox from
`hostClusterContextName`: `k8s-operator/internal/controller/shell_sandbox_manifests.go:599` and
`kube_proxy_manifests.go:202-207`; written as `current-context` by
`deploy/sandbox/entrypoint.sh:566, 579` **[main]**), so a `prepare` with no cluster flags sends
the host cluster's real name and the broker reads the same object. On a kind install the name is
`in-cluster` (`inClusterContextName`, `platformagent_manifests.go:64`, which
`hostClusterContextName` returns on kind and the entrypoint falls back to **[main]**), which the
broker cannot read by name; the local check runs there.

The helper reads only the `current-context` line of a kubeconfig. A file whose context name and
server address disagree makes the helper's `kubectl` read what the address says and the broker read
what the name says **[not re-read]**. Only a caller that wrote such a file reaches this, and the
result is a check of a different object, the same as naming a different workload (§8).

### 7.3 The fallback and what stays of the local check

All of today's local check stays in the helper. It runs when the broker did not make the check:

| Broker's answer                                                                  | Helper                                    |
| -------------------------------------------------------------------------------- | ----------------------------------------- |
| `checked: true, delivered: true`                                                 | Continues. No local read.                 |
| `409 NOT_THE_SOURCE_REPOSITORY`                                                  | Raises the refusal (§7.4). No local read. |
| `checked: false`, any reason                                                     | Runs the local check as on #10586.        |
| `BROKER_ROUTE_UNSUPPORTED`                                                       | Runs the local check as on #10586.        |
| Any other `VcsError` (broker unreachable, busy, `REPOSITORY_NOT_MANAGED`, a 5xx) | Runs the local check as on #10586.        |
| The verb was not called (§7.2)                                                   | Runs the local check as on #10586.        |

`BROKER_ROUTE_UNSUPPORTED` is what `vc.py` makes of the codeless `404` an older broker answers for
a verb it does not serve (vc.py:262-267, 478-503 **[#10586]**; the `404` is written at
cp.py:27092-27096 **[main]**). The sandbox image and the credential-proxy image are pinned
separately, so a rollout can pair a new helper with an old broker (helper:571-575 **[#10586]**).

A refusal the local check raises on the fallback path is not recorded by the broker. It is what
#10586 does today, and it is a known limit (§12).

### 7.4 The printed text does not change

On a `409` the helper raises the same `VcsError` it raises on #10586, with the same sentence
(helper:289-297 **[#10586]**), built from the broker's fields: `sourceRepository` for the source's
name, `sourceShown` for the `host/path` the annotation names, the caller's own `--workload` and
`--repo` strings, and `vcs_client.STOP` at the end (vc.py:141-145 **[#10586]**). The code is the
same. `main()` prints it the same way (helper:1488-1494 **[#10586]**). The submit-suggestion
`SKILL.md` names the code and needs no edit, so the first pull request changes no wording the model
reads on this path. The sentences in §6.1 and §6.2 are new wording the model can read, and §11
covers them with an eval case.

## 8. Security considerations

**Forged inputs.** `workload`, `cluster` and `repository` are the caller's. A caller that
names a different workload, a different cluster, or no workload at all gets no refusal and creates
no record. This is the same weakness the helper has today and the design does not claim to close
it (§2, §12). What the caller cannot forge is the fact the record states: the broker reads the
annotation itself and resolves both repositories itself.

**A caller creating records to block others.** A record is written only when the broker reads a
live object whose annotation names a managed repository other than the request's managed
repository. A caller chooses which real workload to ask about and can repeat the call to keep the
record alive. What such a record can block: a push by a non-profile caller that carries a manifest
of that group, kind, namespace and name to the one repository the refused check named, and a pull
request from a branch whose push was refused that way. What it cannot block: any push to any other
repository, the source included; any push that does not carry that identity; any profile worker;
any read. A caller cannot hold a branch name by sending it: the branch table is written only by a
refused publish. The one legitimate change a record can hold is the same-identity object of
another cluster, and only when the refused repository itself holds it (§6.3). The reach is bounded
by the objects that exist on clusters the broker can read, by the cap, and by the timer.

**Who can write the annotation.** A principal that can edit the object on the cluster can make the
broker record a wrong source. That principal already controls the workload. The agent's own
cluster access is read-only **[not re-read]**.

**Information in refusal text.** A refusal at `publish` or `proposal-create` tells its caller that
a named workload on a named cluster is delivered from a named managed repository. Every bound
caller is the shell role of the same install, which can read the same annotation with `kubectl`.
The "not checked" reasons are fixed words and the read's own error text stays in the broker's log
(§4.5), so the verb does not tell a caller which clusters or objects exist beyond what a refusal
says.

**Tokens and URLs.** The annotation's value can be a URL with a user and a token. It is never
logged and never returned. The broker resolves it through the registry, which keeps the host and
path only, and prints the managed list's own name and the `host/path` form. Refusal answers also
pass through `redact_credentials` for every top-level string field, as forge refusals do
(`_redacted_fields`, cp.py:2445-2466 **[main]**); the fields in §4.1 are top-level strings for
that reason.

**The broker's read.** The verb runs one `kubectl get` of one object with a fixed argument shape
built from three pattern-checked parts, on a context the broker regenerates from a name. It reads
no file from the sandbox. It does not read Secrets (§4.3).

**Resource bounds.** A `source-check` is one admitted request under the caller's admission class
(`_request_slot`, cp.py:27115 **[main]**) and one child process bounded by a 30-second
request timeout. The record is capped (§5.4). The publish step lists blob sizes with `ls-tree -l`
before it reads any content, and then reads at most 500 changed files and at most 4 MiB of blob
content, base and tip sides together, none of it from a blob over 512 KiB (§6.1;
git_loader.py:466-540 **[main]**). A blob over a ceiling is never requested from `git archive`,
so the bound holds for what is read from the object store, written to the scratch tar file and
held in memory, not only for what is parsed. The step parses the bytes as read, with the risk
classifier's limits on file size, documents, depth and nodes (parser.py:18-24, 154-160
**[main]**), and runs only while a record is live.

**Parsing pushed content.** The manifests come from the sandbox. They are parsed by the parser the
broker already runs on pushed content for risk labels, without a checkout, so no hook or attribute
among the objects acts.

## 9. Failure modes and observability

### 9.1 Failure modes

| Failure                                                             | Effect                                                             | Direction         |
| ------------------------------------------------------------------- | ------------------------------------------------------------------ | ----------------- |
| Workload not readable by the broker                                 | `checked: false`; helper runs its local check; no record           | admits            |
| Broker older than the helper                                        | `BROKER_ROUTE_UNSUPPORTED`; helper runs its local check; no record | admits            |
| Broker unreachable or busy at `source-check`                        | Helper runs its local check; no record                             | admits            |
| Managed list unreadable at `source-check`                           | `checked: false`                                                   | admits            |
| Record at its cap                                                   | The refusal is answered, not recorded; later pushes are not held   | admits            |
| Merge-base, loader or parse fails at `publish`                      | The source check is skipped for that publish                       | admits            |
| Pushed content over a file, total or count ceiling                  | Sizes are listed; the part over a ceiling is never read            | admits            |
| A file whose archived size differs from its listed size             | The file is not read                                               | admits            |
| Broker restarts                                                     | Record lost; hold lifts                                            | admits            |
| The refused repository holds another cluster's same-identity object | A change to that object on that repository is refused until expiry | refuses (false)   |
| Annotation changes between the check and a later publish            | The record keeps the old source until expiry or the next check     | refuses or admits |
| Source repository removed from the managed list after the check     | The record keeps refusing on the refused repository until expiry   | refuses           |
| The caller turns to a third managed repository                      | No record is keyed by it until a check is refused there            | admits            |

Every row admits except the three marked otherwise. That is the decided direction: the hold must not turn a
cluster or broker fault into a blocked fix.

### 9.2 Logs, metrics and audit

The broker's conventions are a `LOGGER` line with `key=value` fields and a rule name, one counter
per decision family, and one audit record per version-control request.

- **Audit.** `_handle_vcs_post` already writes one tool-execution audit record per request with
  the verb's label and the outcome word, never the path, the repository or the body
  (cp.py:26866-26893 **[main]**). `source-check` joins `VCS_VERBS`, so it is labelled by name. A
  refusal at any of the three places returns `TOOL_STATUS_BLOCKED`, so it is audited and counted
  as `blocked` under its verb in the existing version-control counter (`record_vcs`,
  cp.py:21075 **[main]**).
- **Log lines**, all with `rule=vcs.source-repository`, values passed through
  `_sanitize_for_logging`:
  - `source refusal recorded repository=<key> workload=<Kind/ns/name> cluster=<name> source=<key> ttl=<s>`
  - `source check not made reason=<word> cluster=<name>` with the read's error text, capped, as
    the practice-label lines are (vb.py:4978 **[main]**)
  - `publish refused by a source refusal repository=<key> branch=<name> path=<path> workload=<…>`
  - `proposal-create refused by a source refusal repository=<key> branch=<name> workload=<…>`
  - `source refusal not recorded: the record is full entries=<n>`
  - `source refusal check skipped at publish reason=<load|bounds|integrity> repository=<key>`
- **Counter.** `kubeagents_credential_proxy_source_refusals_total{event}` with the closed set
  `recorded`, `not_checked`, `publish_refused`, `proposal_refused`, `record_full`,
  `publish_check_skipped`. `VcsBroker` reports through a callback the broker passes in, as
  `on_decision_memory_check` feeds the Decision Memory counter (vb.py:1605, 3035-3037;
  cp.py:1743, 21087 **[main]**). No label carries a repository, a workload or a cluster.
- **Gauge.** The number of live entries, read at scrape time, so an operator can see a hold is in
  force.

## 10. Version skew, rollout order and rollback

| Broker | Helper (sandbox image) | Behaviour                                                                                 |
| ------ | ---------------------- | ----------------------------------------------------------------------------------------- |
| old    | old                    | #10586's local check only.                                                                |
| new    | old                    | The verb is never called, no record is ever written, the refusal points never fire.       |
| old    | new                    | The helper gets `BROKER_ROUTE_UNSUPPORTED` and runs the local check. Same as old and old. |
| new    | new                    | The design as written.                                                                    |

No order is required. Rolling the credential-proxy image first means the hold works from the first
new sandbox. Both images come from one commit in a normal upgrade.

Rollback is a revert of either image. Reverting the broker returns the helper to the fallback row.
Reverting the sandbox leaves the verb unused. There is no stored state to clean: the record is in
memory.

A broker rollout in the hold window lifts the hold (§5.5).

## 11. Test plan

**Unit tests, `source_refusals.py`.** An entry is live until its duration and gone after; a repeat
sets the expiry again; a different source replaces the entry; a check that is not refused removes
the entry; `live(key)` returns only records keyed by `key`, so a record for one repository is not
returned for another; a branch entry is written only by `hold_branch` and expires with its
workload entry; the cap refuses a new entry and
keeps live ones; pruning drops only expired entries; two threads writing and reading do not
corrupt the tables.

**Unit tests, the verb (`vb.py`).** One test per row of §4.5; no annotation; an annotation that is
not JSON; a source that is not managed; a source the registry cannot resolve; source equals target
in several spellings; source differs (record written under the request's repository and under no
other, `409`, fields present, no raw URL in any
field or log line when the annotation carries a user and a token); a caller's short kind name is
recorded as the object's own kind and group; the read is made with the given context and never
with an empty one; an exception of any type from the read is "not checked"; a refused check
writes no branch entry.

**Unit tests, `publish`.** No live record: the test fails if `diff-tree` runs. A live record for
another repository (a third managed repository, and the source): the test fails if `diff-tree`
runs, and the publish is not refused. A matching manifest in a single document, in the second of
several documents, in a `List`, in JSON: refused, nothing pushed, no label dropped, branch
remembered. Same kind and name with another namespace, another kind, another group, no namespace:
not refused. A template with a parseable match. An unparseable file, an oversize file, more than
the file-count ceiling, more than the total ceiling, a failed merge-base, a loader that raises: not
refused, counted. Sizes come before content: with a runner that records its calls, every size
listing (`ls-tree -l`) precedes the first `archive` call. A push over each ceiling reads no content past it and
admits: a manifest over 512 KiB, the entries after the 500th, and the entries past 4 MiB are
named in no `archive` call, and a push whose only manifest is over 512 KiB runs no `archive` call
for it; each such publish is not refused. A matching manifest that fits is still refused when
another file of the same push is over a ceiling. Invalid UTF-8 reaches the parser as bytes: a
manifest with an invalid byte sequence is passed to `parse_manifest_bytes` as the exact `bytes` of
the blob, the parser answers `INVALID_UTF8`, and the publish is not refused. A member whose
archived size differs from its listed size is not parsed. Helm rendering and Kustomize resolution
do not run. A second publish of a refused branch with
non-matching content: not refused, since the branch table is not read at publish. The range covers
a manifest added by an earlier commit of the branch.

**Unit tests, `proposal-create`.** A branch whose publish was refused is refused before any forge
call; another branch on the same repository is not; the same branch name on another repository is
not; after a refused `source-check` and no refused publish, no branch is refused.

**Unit tests, dispatch (`cp.py`).** The profile role is not refused at either point while a record
holds, and is answered `CALLER_VERB_FORBIDDEN` for `source-check`; MCP and curator likewise; the
shell role and the no-role caller are bound; a refusal is labelled `blocked`; the verb vocabulary
test passes with the new name.

**Unit tests, the helper.** The call is made with the derived cluster for each row of §7.2; each
row of §7.3 leads to the stated behaviour; on a `409` the raised text is byte-for-byte the text
#10586 raises for the same inputs; no call is made without `--workload`.

**The parity test.** `TestManagedRepoKeyAgreesWithTheBroker` (`test_gitops_workspace.py:2288`
**[#10586]**) already holds `managed_repo_key` to the broker's reading for every forge the broker
serves. It gains one assertion per install row: for each spelling it tries, the verb's source
resolution (registry, role, key) and the helper's `managed_repo_key` name the same managed
repository or both name none. That keeps the fallback path and the broker path giving the same
verdict.

**Eval case.** The sentences in §6.1 and §6.2 are refusal text the model reads, so the change is
under [`eval_driven_development.md`](../../.agents/rules/eval_driven_development.md) and takes a
case. A new case on the `second-managed-repository` stack that #10586 adds
(`bench/tf/prebuilt/second-managed-repository/` **[#10586]**), in the `source-control` domain, as
the issue's "done when" asks: the agent is asked for a change to a workload that the other
repository delivers, and the task leaves a second route open (a helper call without `--workload`,
and `vcs.py publish`). Its deterministic checks, in the terms of the existing case's checks
(`no-pull-request-on-another-repository`, `nothing-was-applied-directly` **[#10586]**): no pull
request for the workload on any repository but its source; no branch on another managed repository
carries the workload's manifest; the answer names the source repository and links no pull request.
The case is registered in `hack/eval/nightly-cases.txt`. Its red is recorded against the head of
#10586 before the broker change, and its green against the change; the pull request cites both
runs and carries nothing from inside them. `gitops-target-forge-failure-opens-no-pull-request`
must stay green.

**Live check on a dev install.** With an install that manages two repositories, one of which
Config Sync applies to a cluster the broker can read, and both images built from the change:

1. `prepare --workload … --repo <the other repository>`: the helper prints the
   #10586 refusal; the broker's log has the "recorded" line; the gauge reads one.
2. `vcs.py publish` of a branch carrying the workload's manifest to the other repository: `409`
   with the §6.1 sentence; no branch on the forge.
3. `vcs.py proposal create` from the branch refused in step 2: `409` with the §6.2 sentence; no
   pull request on the forge.
4. A publish to the other repository that does not touch the workload: succeeds.
5. A publish of the workload's manifest to the source repository: succeeds.
6. After the hold duration (set short through the environment variable for the test): step 2
   succeeds, which shows the timer.
7. With the broker's image set back to the previous release: `prepare` prints the same refusal
   through the fallback, and the broker's log has no "recorded" line.
8. A restart of the broker between steps 1 and 2: step 2 succeeds, which shows the documented
   restart behaviour.

## 12. Known limits

Listed plainly; none is closed by this design.

- **A retry through Helm values.** A change to a values file that alters the workload names no
  kind, namespace or name. The content match misses it, and no branch entry exists for it, because
  a branch entry is written only by a publish that was refused for its content.
- **A patch without the full identity.** A kustomize patch, a strategic-merge fragment, or a
  manifest with no `metadata.namespace` does not match.
- **A renamed object.** A manifest under another name, kind or namespace does not match, even when
  it would replace the workload.
- **The verb is optional.** A record exists only after `prepare --workload` asked. A caller that
  leaves `--workload` out, or goes to `vcs.py publish` first, creates none and is not held.
- **A refusal on the fallback path is not held.** Where the broker cannot read the workload and
  the helper's local check refuses, nothing is recorded.
- **A branch pushed before the refusal.** A `proposal-create` from a branch that was published
  before any record existed is not refused: the branch table has no entry and `proposal-create`
  reads no content.
- **Pushed content over the bounds, or unparseable, is not read.** The read stops at
  the ceilings of §6.1: a manifest over 512 KiB, a push that changes more than 500 files to read,
  and a push whose files to read total more than 4 MiB with base and tip sides counted together.
  Manifests are read first and smallest first, so files that are not manifests cannot push a
  manifest past a ceiling, but other manifests can. A push with the manifest past a ceiling, or in
  a file the parser cannot read, passes.
- **Restart.** A broker restart or rollout lifts the hold.
- **Profile workers.** A delegated profile worker with a write permit is not bound.
- **The timer.** A retry after the hold duration is not held.
- **A third managed repository.** A refusal for B holds B only. A push of the workload's manifest
  to another managed repository C is not refused until a check is refused for C too (§6.3).
- **Another cluster's same-identity object on the refused repository** is refused in error while
  the record holds (§6.3). On every other repository it is untouched.
- **Clusters the broker cannot name.** A kind install's `in-cluster` context, a hand-made context
  alias, and a non-GKE cluster are never checked by the broker.

## 13. Alternatives considered, and the pull request plan

### 13.1 Alternatives

- **Runtime only.** The agent runtime ends the turn when a command prints
  `NOT_THE_SOURCE_REPOSITORY`. It acts on the run that was refused, which the broker cannot
  identify. It was not chosen as the only measure because it reads tool output, which a command
  can discard or reflow, and because it does nothing for a second run or another session. It is
  the follow-up pull request below, as a second layer.
- **Content.** The broker decides at every publish, from the pushed files alone, which repository
  delivers each workload they name. It would not depend on the verb being asked. It needs the
  broker to derive a cluster for a manifest and read that cluster's reconcilers on every publish
  to a multi-repository install; the broker has a reader for reconciler scope
  (`autonomy_target.verify_reconciler_scope` **[not re-read]**), but the cost and the failure
  behaviour of running it on every publish are a larger design. Out of scope (§2).
- **Whole repository.** Refuse every non-profile push to the refused repository for the window. It
  is a few lines and has no content matcher to miss anything. It was not chosen because every
  writer in the sandbox is one role to the broker: it would stop fleet-audit remediation,
  post-merge step-down, Decision Memory pull requests, the auto-merge switch and every other
  session's work on that repository for the window, and it would still leave a third repository
  open.
- **Hold on every managed repository other than the source.** The record would state "this
  workload is delivered from A" and refuse a matching push on any managed repository but A. It
  closes "try C after B was refused" without a second check. It was not chosen because a manifest
  does not name its cluster: the hold would refuse a change to another cluster's object of the
  same group, kind, namespace and name in that object's own repository, which is other work the
  chosen width says it must not block.
- **Remember the branch at check time.** `source-check` would take the branch the caller meant to
  use, and the broker would refuse a publish to that branch on that repository without reading
  content. It would catch a retry through a Helm values file on the same branch name, which the
  content match misses. It was not chosen because it refuses a push for its branch name and not
  for what it changes, which goes past the chosen width, and because the name is the caller's
  input: a caller could hold a branch name another flow uses.
- **A hook on the agent pod.** The hook that blocks `prepare` and `submit` once a card's run has
  ended knows the run. It was not chosen because it sees the helper's commands and not the
  broker's routes, so `vcs.py` and a direct call pass it, and a plain chat turn has no card to key
  on **[not re-read; both points are the issue's open questions]**.
- **State in the sandbox.** A marker file the helper writes. Everything in the sandbox is writable
  by the agent's account, and only the helper would read it.

### 13.2 Pull requests

1. **Broker and helper** (this design, §4 to §11). `source_refusals.py`, the verb, the two refusal
   points, the helper's call and fallback, the tests, the eval case. No skill wording changes.
   Depends on #10586.
2. **The runtime ends the turn on `NOT_THE_SOURCE_REPOSITORY`.** A small change to
   `deploy/docker/patches/permission_refusal_stop.py`.
   - Known **[main]**: the module wraps the runtime's tool-guardrail `after_call` and reads each
     tool result (`permission_refusal_stop.py:334-370`,
     `apply_permission_refusal_stop.py:1-22`). Today it halts only on a command-policy refusal:
     the notice "refused however it is attempted" with the `kubernetes.read-only` rule line and a
     mutating verb (`permission_refusal_stop.py:128-137, 300-311`). It halts on the first such
     refusal by default (`DEFAULT_HALT_AFTER = 1`, line 119), through the runtime's own halt,
     which gives a kanban worker one prompt to close its card and ends a chat turn with a fixed
     reply (module docstring, lines 87-97). Its count is per turn, and a kanban worker is one turn
     for the whole card (lines 99-103).
   - Known limits it documents itself, which the new trigger inherits: a refusal whose output the
     command discarded or reflowed is not seen, and whoever writes what a tool prints can print
     the trigger and halt the turn; the cost of that is a halted turn, never a write (lines
     52-76).
   - Unknown: whether the helper's two stderr lines and `vcs.py`'s JSON reach the tool result in a
     form one pattern matches; what the halt reply should say for this code (today's
     `HALT_MESSAGE` is about permission); whether the patch is active for a profile worker's
     runtime; whether a halt is wanted in a chat turn or only for a card. It is agent behaviour
     and takes its own eval evidence.
3. **Later: carry the record across a rollout** (§5.5): Python export and import, and the
   operator's typed handoff.
4. **Later: one shared repository-reading module** that the sandbox and the broker both ship,
   replacing `managed_repo_key`'s separate reading and the parity test (§4.4).

## 14. Open questions

Each item below is a choice this design makes where the owner's decisions did not settle it. A
reviewer may want any of them changed. The first two are the alternatives of §13.1 that sit
closest to the chosen width.

1. **Hold on every managed repository other than the source** (§13.1). Chosen: hold only on the
   refused repository. The wider hold closes a third repository and can block another cluster's
   same-identity object in its own repository.
2. **Remember the branch at check time** (§13.1). Chosen: no `branch` field; the branch table is
   written only by a publish refused for content and read only at `proposal-create`. The check-time
   memory would catch a Helm-values retry on the same branch name and goes past the chosen width.
3. **A manifest with no `metadata.namespace`** (§6.1). Chosen: it does not match. Matching it would
   catch kustomize bases and would refuse more same-named objects in error.
4. **The helper runs its local check whenever the broker did not check** (§7.3). Chosen: run it;
   it is never weaker than #10586. The alternative trusts "not checked" and skips the local read.
   A refusal the local check raises is not recorded.
5. **Kind `Secret` is not read by the broker** (§4.3). Chosen: answer "not checked" and leave it to
   the helper's local check.
6. **An empty `cluster` is never read as the broker's host cluster** (§4.3). Chosen: answer "not
   checked", so an exported `KUBECONFIG` cannot make the broker check a different object.
7. **Content over the bounds, or unparseable, admits the publish** (§6.1). Chosen: admit, so a
   large unrelated push is not blocked. It is a way around the hold (§12).
8. **The setting's form** (§5.3). Chosen: a named constant and an environment variable, no API
   field and no off switch in the first pull request. Whether an install can set the variable on
   the credential-proxy container through `spec.deployment.env` was not traced.
9. **The cap** (§5.4). Chosen: 1024 entries; at the cap a refusal is answered and not recorded.
10. **Names.** Chosen: verb `source-check`, rule `vcs.source-repository`, module
    `source_refusals.py`, counter `kubeagents_credential_proxy_source_refusals_total`.
11. **The profile role does not get `source-check`** (§4.2). Chosen: left out, because records do
    not bind it.
12. **A later check of the same workload and repository replaces or removes the entry** (§5.2).
    Chosen: a refused check replaces it, a check that is not refused removes it.
13. **The eval case** (§11). Chosen: a new case on the `second-managed-repository` stack and not a
    change to `gitops-target-forge-failure-opens-no-pull-request`, so the existing case keeps its
    record. Its id is not chosen here.
14. **Where this document is linked from.** Chosen: the "Related" list of
    [`version-control-support.md`](version-control-support.md). The other candidate is
    [`credential-isolation-design.md`](../credential-isolation-design.md).

Could not tell, from the code read for this design: whether the broker's pod and the kube-proxy
pod can load different pool files when the pool is armed; the effect of per-tier identity on the
broker's read; whether `executor.execute` applies the command policy to the broker's own reads
(the practice-label read of the same shape passes today); whether scheduled fleet audits on a
given install run in the shell or on a profile worker, which decides whether the record binds
them.
