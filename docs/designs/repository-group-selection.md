# Repository Group Selection: Naming a Forge Group in Place of Listing Every Repository

**Status:** draft, proposed 2026-12-19, for the owner's review. Issue: gke-labs/kube-agents#9930.
Nothing in this document is built. It extends [`repository-scale.md`](repository-scale.md), which
left group selection out
([its section 14](repository-scale.md#14-alternatives-considered)), and section 6 of
[`version-control-support.md`](version-control-support.md), which owns the `forges` and
`repositories` lists.

Each rule in this document carries one of three marks:

- **Decided**: the owner has chosen it. Sections 6.1 to 6.4, and the approach of section 4.
- **As proposed; owner to confirm**: a recommendation with its options. Section 7, and every
  field name, condition name, Event name, metric name and number that sections 4, 5 and 8 introduce.
- **Open**: no recommendation is settled. Section 15.

Each fact carries its source:

- **[code]**: read on `main` when this was written; the file is named.
- **[forge doc]**: read in the forge's official documentation on 2026-12-18. The text was read
  through a fetch tool, so quoted wording is close, not guaranteed exact.
- **[forge call]**: a read-only call on gitlab.com on 2026-12-18, against one private top-level
  test group of 51 projects, with a personal access token of an account that is Owner of the
  group, on the Free plan. Section 14 says what that setup cannot show.
- **[estimate]**: arithmetic from a stated assumption. Not run.
- **[not verified]**: neither read nor run. The sentence says why.

## Summary

| Topic                      | What this document says                                                                                                                                                                                                   | Mark        | Section |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------- | ------- |
| What an administrator does | Writes one line that names a forge group and a role. The product keeps the list of repositories for it.                                                                                                                   | Decided     | 1, 5    |
| Who lists the group        | The credential broker, on a timer, through the forge-call budget. The operator reads the answer and writes generated entries. The broker's check of the exact list stays as it is.                                        | Decided     | 4       |
| A group grows              | Each group line has a cap. Repositories are taken up to it. Past it they are not taken: they are listed as pending by name, with a warning. The administrator raises the cap, and names in `exclude` the ones not wanted. | Decided     | 6.1     |
| A repository leaves        | It comes off the agent's list at the next refresh. Hand-typed entries are never touched. Open merge requests are not closed.                                                                                              | Decided     | 6.2     |
| The install is full        | Hand-typed and generated entries together fill up to 2,000. The rest are pending by name, with a warning. What is applied keeps working. Nothing is truncated and the install is never stopped.                           | Decided     | 6.3     |
| The listing fails          | On an error the last list is kept, with a warning that gives the error and since when. A good answer that removes more than half of a group's entries is applied only when the next listing agrees.                       | Decided     | 6.4     |
| Everything else            | Forges in the first release, token kinds, roles, group identity, what is left out of a group, refresh interval, base branch, where the lists are stored, the console, rollback, migration, status and names.              | As proposed | 5, 7, 8 |
| Not settled                | What happens to work in progress on a removed repository; how "refresh now" is carried out; code readers the size estimate missed; forge behaviour that needs a write to test.                                            | Open        | 15      |

Terms used throughout:

| Term             | Meaning here                                                                                                                                                                                                                       |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Forge            | The server that hosts the repositories: GitHub, GitLab, Gitea, Bitbucket.                                                                                                                                                          |
| Group            | A named container of repositories on a forge: a GitLab group or subgroup, a GitHub organisation, a Gitea organisation, a Bitbucket workspace or project.                                                                           |
| Group line       | One entry of the new list `spec.integration.repositoryGroups`: a forge, a group, a role and a cap.                                                                                                                                 |
| Hand-typed entry | One entry of `spec.integration.repositories`, or one in the `managed_repos`, `context_repos` or `project_repos` key of the gitops-state ConfigMap (seeded from the spec, or written by an administrator). It names one repository. |
| Generated entry  | One repository the product put on the agent's list because a group line covers it.                                                                                                                                                 |
| Broker           | The credential broker (`credential_proxy.py`), the one component that holds the forge credential and makes the forge calls of the agent's jobs.                                                                                    |
| Operator         | The Kubernetes operator that reconciles the PlatformAgent.                                                                                                                                                                         |
| Listing          | One complete read of a group's repositories from the forge, every page.                                                                                                                                                            |
| Refresh          | One listing of every group line, followed by the operator applying the result.                                                                                                                                                     |
| Taken            | A repository of a group that has a generated entry, so the agent works with it.                                                                                                                                                    |
| Pending          | A repository of a group that has no generated entry because a cap or the whole-install limit was reached. The agent has no access to it.                                                                                           |
| Cap              | The largest number of generated entries one group line may have.                                                                                                                                                                   |
| Half rule        | A good listing that would remove more than half of a group line's generated entries is applied only after a second listing agrees (section 6.4).                                                                                   |
| Exact-list gate  | The broker's check that a repository's exact key is in the managed list before any write, and in the managed or context list before a read. It exists today and this design keeps it.                                              |
| Budget           | The broker's count of forge calls against the forge's rate limit ([`repository-scale.md`, section 5](repository-scale.md#5-one-forge-call-budget)).                                                                                |

## 1. Intent

An install declares the repositories its agent works with one by one, in
`spec.integration.repositories`. An install with several hundred repositories keeps a list of
several hundred lines, and the list goes out of date each time a team creates, renames, moves or
retires a repository. A new repository gets no agent until an administrator of the cluster edits
the PlatformAgent. A retired one stays on the list until an administrator removes it in two places,
because the operator only adds to its stored list [code: `reconcileGitopsStateConfigMap` in
`k8s-operator/internal/controller/platformagent_controller.go`].

Three kinds of people are affected:

- the administrator of the install, who keeps the list by hand and is asked for every change;
- the teams who own repositories, who wait for that edit before the agent reads their issues or
  opens a merge request;
- whoever answers for the install's security, because a list kept by hand drifts: it keeps write
  access to repositories that moved away, and nobody reviews it line by line at several hundred
  lines.

Forges already group repositories. A GitLab group or a GitHub organisation is, for many installs,
exactly the set the agent should work with. This design lets an administrator name the group once.
The product then lists the group on a timer and keeps the agent's list equal to it, inside limits
the administrator set.

That changes who decides which repositories the agent may write to. Today the administrator names
each one, and nobody on the forge can add one. With a group line the administrator decides the
group, and after that the forge's membership of the group decides the repositories. Whoever can
create a project in the group, transfer one into it or rename one inside it adds a repository the
agent may write to, and needs no access to the cluster. Section 10 is about that change, and the
rules of section 6 are what bound it.

## 2. Goals and non-goals

Goals:

- An administrator names a group and a role, and every repository of the group gets that role
  without being listed.
- The broker still refuses every repository that is not on its exact list. A `managed` repository
  may be written, a `context` repository may only be read, as today.
- A repository that leaves the group loses access at the next refresh, with no hand edit.
- A failed, partial or empty answer from the forge never widens access and never removes a group
  by mistake.
- Somebody who adds repositories to the group on the forge cannot stop the install, and cannot add
  more than the administrator allowed for.
- Every repository a refresh adds or removes is visible: an Event, a metric, a count in status.
- Hand-typed entries keep working unchanged, alone or beside a group line.
- The forge calls of the listing go through the budget.
- An install with no group line sees no change.

Non-goals:

- A group line for role `gitops` or `project`. Each of those names one repository.
- A whole-host line. A group line names at least one group segment.
- Matching by string prefix. `acme/infra` does not cover `acme/infra-secret`. Paths are compared
  segment by segment, as the broker's `allowedPaths` check already does [code: `parse` in
  `agents/platform/scripts/providers/gitlab/forge.py`].
- Access through a project that is only shared with the group, or through a fork that lives
  outside it.
- A forge credential in any pod but the broker's.
- Setting the whole-install limit. This document writes 2,000 throughout, the number the owner
  decided on for section 6.3. It is the list limit that a change of the same epic sets, and it
  is not on `main`: the CRD there has 64 and the scale design's text 800
  ([`repository-scale.md`, section 4](repository-scale.md#4-the-limit)). The whole-install limit
  of this design is one constant equal to that list limit, and follows it.
- Choosing the target repository of a change from workload annotations or from Argo CD and Flux
  sources. Section 7, decision 14.
- Closing or changing merge requests when a repository leaves a group.

## 3. What exists today

| Fact                                                                                                                                                                                                                                                                                                                 | Where                                                                                                                                | Source                                    |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------- |
| The list is `spec.integration.repositories`. Each entry has `forge`, `repository`, `namespace`, `role` and `baseBranch`. Roles are `gitops`, `managed`, `context` and `project`. `MaxItems` is 64 on `main`. The scale design sets 800 as the limit. A change of this epic that is not on `main` raises it to 2,000. | `RepositorySpec`, `IntegrationSpec` in `k8s-operator/api/v1alpha1/common_types.go`                                                   | code                                      |
| The operator copies the list into the `<agent>-gitops-state` ConfigMap, under the keys `managed_repos`, `context_repos` and `project_repos`. It only adds. An entry removed from the spec stays until an administrator removes it from the ConfigMap by hand.                                                        | `reconcileGitopsStateConfigMap`                                                                                                      | code                                      |
| The broker mounts that ConfigMap at `/etc/gitops` and reads the three keys, cached for 30 seconds. A write is allowed only when the exact key of the repository is in `managed_repos` and not in `project_repos`. A list that cannot be read raises an error. It is never read as empty.                             | `managed_repositories`, `repository_is_managed`, `MANAGED_REPOSITORY_CACHE_SECONDS` in `agents/platform/scripts/credential_proxy.py` | code                                      |
| On a forge with a stored token (GitLab, Gitea, Bitbucket) a second, wider check exists: `allowedPaths`. The operator renders it from the forge's `namespace` and the parent group of every accepted repository. The broker's provider compares it segment by segment before the token is used.                       | `servedNamespaces`, `BrokerForges` in `k8s-operator/api/v1alpha1/gitspec.go`; `parse` in `providers/gitlab/forge.py`                 | code                                      |
| `allowedPaths` reaches the broker in its policy ConfigMap (`vcs-forges.json`). A change of that ConfigMap restarts the broker.                                                                                                                                                                                       | `k8s-operator/internal/controller/vcs_forges.go`                                                                                     | code                                      |
| On GitHub the operator writes one token-minter policy per repository into one ConfigMap, and a token is minted per repository. The ConfigMap has a size limit, reported by the `MinterPolicyNearLimit` condition and the `MinterPolicyOverLimit` reason.                                                             | `k8s-operator/internal/controller/platformagent_controller.go`, `condition_docs.go`                                                  | code                                      |
| Pinned base branches reach the broker as a mounted file. The broker reads it once at start, so a changed pin restarts the broker. The file's format allows an entry of another kind later, and a broker that does not know an entry refuses the whole file (`load_pinned_bases` in `credential_proxy.py`).           | [`repository-scale.md`](repository-scale.md#the-pinned-bases-reach-the-broker-as-a-file)                                             | code                                      |
| The operator makes no forge call and holds no forge credential. Taken from the scale design, which has the broker make the forge calls of the agent's jobs; the operator's code was not searched again for this document.                                                                                            | [`repository-scale.md`, section 5](repository-scale.md#5-one-forge-call-budget)                                                      | not verified: taken from the scale design |
| The operator already reaches the broker on port 8766 every 5 minutes to read `/metrics`, and the same listener serves operator-only routes under `/control/` that need a bearer token.                                                                                                                               | `usageCountersPollInterval` in `usage_counters_poller.go`; `MetricsHandler` in `credential_proxy.py`                                 | code                                      |
| The broker counts forge calls in one budget. A job names itself from a closed list, and the name sets its priority.                                                                                                                                                                                                  | `JOBS` in `agents/platform/scripts/forge_budget.py`                                                                                  | code                                      |
| The broker keeps one shared listing of the install's open proposals per managed repository, refreshed every 600 seconds. A repository that leaves the managed list loses its rows.                                                                                                                                   | `LISTING_INTERVAL_SECONDS` and the module text of `agents/platform/scripts/proposal_listing.py`                                      | code                                      |
| The broker's API client refuses a redirect from the forge with `FORGE_REDIRECTED`.                                                                                                                                                                                                                                   | `_RefuseRedirect` in `agents/platform/scripts/providers/transport.py`                                                                | code                                      |
| The web console reads and saves the hand-typed list, up to 2,000 entries. Its ServiceAccount may `get` and `patch` the one PlatformAgent and nothing else of it.                                                                                                                                                     | `maxRepositoriesCount` in `a2a/cmd/web-console/repositories.go`; `charts/kube-agents/templates/web-console.yaml`                     | code                                      |
| Every job that works through the list (issue poll, shared proposal listing, readings sweep, runbook check, memory scan) assumes a finite list that it can sort and walk from a saved position.                                                                                                                       | [`repository-scale.md`](repository-scale.md), sections 3, 5 and 7                                                                    | code                                      |

## 4. The approach

**Decided.** The broker lists each group on a timer. The operator reads the broker's answer and
writes generated entries. The broker's exact-list gate is kept and reads hand-typed and generated
entries together. Section 12 has the approaches not chosen.

### 4.1 Who does what

| Part                        | What it does                                                                                                                                                                                     | New or existing                                  |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------ |
| Administrator               | Writes group lines in `spec.integration.repositoryGroups`. Raises a cap, adds to `exclude`, removes a line.                                                                                      | new list                                         |
| Operator, on a spec change  | Validates the group lines. Adds each group's path to the forge's `allowedPaths`. Hands the group lines to the broker.                                                                            | existing render, one more source                 |
| Broker, on a timer          | Lists each group from the forge, every page, as a named job of the budget. Keeps the last complete listing of each group in memory, with the time it was read, or the last error.                | new job                                          |
| Broker, on a request        | Serves the kept listings to the operator on a new read route of the listener that already serves `/control/`, behind the same bearer token.                                                      | new route                                        |
| Operator, on its own timer  | Reads that route. Works out what to add, what to remove and what is pending, by the rules of section 6. Writes the generated entries, the pending names, the status, the Events and the metrics. | new step                                         |
| Broker, on every forge call | Checks the repository against `allowedPaths`, then against the exact list: hand-typed keys and generated keys together.                                                                          | existing checks; the list reader reads more keys |
| Every job                   | Walks a finite list, as today. The list is longer.                                                                                                                                               | unchanged                                        |

Two properties follow from this split.

The forge token stays in the broker. The operator never calls the forge. It reads names from the
broker and writes them to a ConfigMap, and the broker reads them back from its mount. That round
trip is on purpose: the operator is the one writer of the lists, as it is today, and the rules of
section 6 run in one place that also writes status and Events.

The forge's answer never reaches the exact-list gate directly. A listing is first checked by the
broker (section 4.4), then filtered by the operator's rules (cap, limit, half rule), and only then
written where the gate reads it.

### 4.2 What is stored where

As proposed; owner to confirm (section 7, decision 15, has the options).

| Data                                                         | Where                                                                                                                                                           | Writer        | Readers                                                                                |
| ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- | -------------------------------------------------------------------------------------- |
| Group lines                                                  | `spec.integration.repositoryGroups`                                                                                                                             | administrator | operator                                                                               |
| Group lines as the broker needs them                         | a new key of the gitops-state ConfigMap, `repository_groups`                                                                                                    | operator      | broker                                                                                 |
| The group paths as an outer bound                            | `allowedPaths` of the forge, in the broker's policy ConfigMap                                                                                                   | operator      | broker                                                                                 |
| The last complete listing of each group, or the last error   | the broker's memory                                                                                                                                             | broker        | operator, through the new route                                                        |
| Generated entries                                            | new keys of the gitops-state ConfigMap, `generated_managed_repos` and `generated_context_repos`                                                                 | operator      | broker's exact-list gate and every reader of `managed_repos` and `context_repos` today |
| Pending names                                                | a new key of the same ConfigMap, `pending_repos`. No check reads it.                                                                                            | operator      | administrator, console                                                                 |
| Counts, the first pending names, times, the group's forge id | `status.repositoryGroups` of the PlatformAgent                                                                                                                  | operator      | administrator, console                                                                 |
| A large removal that is waiting                              | the count and the time in `status.repositoryGroups[].waitingRemoval`; the names in a new key of the same ConfigMap, `waiting_removal_repos`. No check reads it. | operator      | operator at the next refresh                                                           |

The broker's kept listing is in memory only. After a broker restart the broker has no listing
until its first one finishes. The operator treats "no listing yet" as an error of section 6.4:
it keeps what is applied.

### 4.3 One refresh, step by step

The example is a group line for `payments` on a GitLab forge, role `managed`, 400 repositories
taken, cap 450.

| Step | Who      | What happens                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ---- | -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Broker   | The 30-minute timer for group listing fires. The job names itself to the budget.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| 2    | Broker   | Reads the group itself: one call. It returns the group's numeric id, its full path and its project-creation setting. If the id differs from the one recorded for this line, the listing stops and reports "the group changed identity" (section 7, decision 6).                                                                                                                                                                                                                                                                                                                                                                                                   |
| 3    | Broker   | Lists the group's projects, 100 a page, with subgroups included, shared projects left out and archived projects left out: 4 calls for 400 projects. Each call passes through the budget. A held call stops the listing where it is, and the listing goes on from that page when the hold ends.                                                                                                                                                                                                                                                                                                                                                                    |
| 4    | Broker   | Checks every record: its namespace path must be the group's path or below it, compared by segment. A record that fails is dropped and counted. The repository's key is built the way the exact-list gate builds it.                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| 5    | Broker   | When the last page is read, stores the listing with its time. A listing that ended on an error, or was cut short, is not stored: the last complete listing stays, and the error is stored beside it with its time.                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| 6    | Operator | On its timer, reads the listings route. For `payments` it gets either a listing with its time, or the kept listing and an error.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| 7    | Operator | Applies the administrator's own edits first, whether or not there is a listing, and outside the half rule: removes the generated entry of every repository now named in `exclude`, now covered by a hand-typed entry, or whose group line was removed.                                                                                                                                                                                                                                                                                                                                                                                                            |
| 8    | Operator | On an error, or with no listing yet: applies no change that comes from the forge, so steps 9 and 10 are skipped, except that a raised cap still takes pending repositories from the kept listing when the broker has one (section 4.5). The result of step 7 is still written and reported as in step 11, and the warning of section 6.4 is set by the rules of section 8.1. With a complete listing and no error beside it, new or kept: drops from it every repository named in `exclude` or covered by a hand-typed entry, and goes on. A kept listing that the operator has read before confirms no waiting removal; only a later listing does (section 6.4). |
| 9    | Operator | Works out removals: the remaining generated entries of this group that the forge's listing no longer has. If they are more than half of the group's generated entries left after step 7, they wait (section 6.4). Otherwise they are removed.                                                                                                                                                                                                                                                                                                                                                                                                                     |
| 10   | Operator | Works out additions: repositories in the listing with no generated entry, oldest first. Each is taken while the group is under its cap (section 6.1) and the install is under 2,000 (section 6.3). The rest are pending.                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| 11   | Operator | Writes the generated keys, the pending key and, when a removal waits, the waiting-removal key in one update of the ConfigMap. Writes status. Emits one Event for each repository added and each removed, one log line for each removed, and moves the metrics.                                                                                                                                                                                                                                                                                                                                                                                                    |
| 12   | Broker   | Within 30 seconds of the mounted file changing, the exact-list gate reads the new keys. From then a removed repository is refused and an added one is served.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| 13   | Jobs     | At their next run the jobs that walk the list see the new list. A repository new to the list gets one full first read, as a new hand-typed entry does today.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

Steps 2 and 3 are 5 forge calls for this group. Step 12 also waits for the kubelet to refresh the
mounted ConfigMap in the broker's pod; that delay was not measured for this document.

### 4.4 What the broker enforces

Three checks stand between a forge answer and a write. The first two exist today.

| Check                       | When                             | What it guarantees                                                                                                                                                                                                |
| --------------------------- | -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `allowedPaths`              | every forge call, before a token | No call leaves the broker for a path outside the groups the administrator declared, whatever the lists say. A group line adds its group path here.                                                                |
| Exact-list gate             | every read and write             | A write needs the repository's exact key in the managed list. A group line of role `context` never makes a repository writable. A repository in `project_repos` is never managed. An unreadable list is an error. |
| Record check of the listing | every listing                    | A record whose namespace is not the group or below it never becomes a generated entry, even if the forge returns it. This is the guard against shared projects and against a wrong default of the listing call.   |

What the exact-list gate still guarantees after this design, in one sentence: at any moment the
set of repositories the agent can write to is a finite list of exact names that the operator
wrote, that an administrator can read in one ConfigMap, and that no forge answer changes without
passing the rules of section 6.

### 4.5 Refresh now

An administrator who has just raised a cap, or who knows a repository moved, does not want to wait
up to 30 minutes. An annotation on the PlatformAgent asks for a refresh at once. The proposed name
is `kubeagents.x-k8s.io/refresh-repository-groups`; the operator acts when its value changes, so
any new value (a timestamp is the convention) starts one refresh.

How the operator passes the request to the broker, and how quickly the result comes back, is section 6.4's
sub-point and is **proposed, owner to confirm**.

Some edits need no new listing. The operator applies them at its next reconcile, with no forge
call:

- a raised cap takes pending repositories from the listing the broker keeps, which the operator
  reads from the listings route. After a broker restart the broker has none until its first
  listing ends, and the raised cap waits for it;
- a name added to `exclude` removes that repository's generated entry;
- a hand-typed entry added for a repository removes its generated entry, and the hand-typed
  entry takes over;
- a removed group line removes all of its generated entries;
- a hand-typed entry removed from every list lets the group line take the repository from the
  listing the broker keeps, by the rules for additions, when the broker holds one with no error
  beside it (section 4.3, step 8).

These are the administrator's own edits, so the half rule of section 6.4 does not apply to them.

## 5. The API

As proposed; owner to confirm. The four decided rules fix the meaning of `maxRepositories` and
`exclude`; the names and bounds are proposals.

### 5.1 Fields

`spec.integration.repositoryGroups` is a new list beside `forges` and `repositories`.

| Field             | Required | Meaning                                                                                                                                                                                                                                                               |
| ----------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `forge`           | yes      | The name of an entry in `forges`, as in `repositories`.                                                                                                                                                                                                               |
| `group`           | yes      | The group's full path on the forge, at least one segment: `payments`, or `example-org/payments` for a subgroup. No host, no wildcard, no leading or trailing slash.                                                                                                   |
| `role`            | yes      | `managed` or `context`. Every repository taken from the group gets this role.                                                                                                                                                                                         |
| `maxRepositories` | yes      | The cap: the most generated entries this line may have. 1 to 2,000. Required so that an administrator states a number; no default is right for every group.                                                                                                           |
| `exclude`         | no       | Paths inside the group that are never taken: a repository (`payments/legacy-ledger`) or a subgroup with everything below it (`payments/sandbox`). Full paths, compared by segment. An excluded repository does not count toward the cap and is not listed as pending. |
| `baseBranch`      | no       | The branch every proposal onto a repository this line generated must target. It does not apply to a repository that has a hand-typed entry. Only with role `managed`. Section 7, decision 11.                                                                         |

Validation, at admission where the schema can express it and in the operator's status otherwise:

- `forge` names a declared forge whose provider supports group lines (section 7, decision 2). A
  line on another provider is refused with a message that names the provider.
- `group` is not empty and names no host. A line that would cover a whole host is refused.
- Two lines on one forge may not name the same group, and one may not be inside the other. An
  administrator who wants part of a group names the subgroup, or uses `exclude`.
- `exclude` entries are inside `group`.
- `baseBranch` follows the rules of `repositories[].baseBranch` and is refused with role
  `context`.
- The list and `exclude` have upper bounds. The numbers are set in the build from the API
  server's cost limit for validation rules: the scale design measured that an unbounded list with
  per-entry rules is refused
  ([`repository-scale.md`, section 4](repository-scale.md#4-the-limit)). Working figures: 32
  group lines, 200 `exclude` entries a line.

### 5.2 Example

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: PlatformAgent
metadata:
  name: platform-agent
  annotations:
    # Any new value starts one refresh.
    kubeagents.x-k8s.io/refresh-repository-groups: "2026-12-19T15:04:05Z"
spec:
  integration:
    forges:
      - name: gitlab
        provider: gitlab
        namespace: example-org
        credentialsRef:
          name: gitlab-token
    repositories:
      # Hand-typed entries work as before and are never touched by a refresh.
      - forge: gitlab
        repository: example-org/platform/gitops
        role: gitops
        baseBranch: main
      - forge: gitlab
        repository: example-org/payments/ledger
        role: context
    repositoryGroups:
      - forge: gitlab
        group: example-org/payments
        role: managed
        maxRepositories: 450
        baseBranch: main
        exclude:
          - example-org/payments/sandbox
          - example-org/payments/legacy-ledger
      - forge: gitlab
        group: example-org/docs
        role: context
        maxRepositories: 100
```

In this example `example-org/payments/ledger` stays a `context` repository although its group line
says `managed`: a hand-typed entry wins over a group line (section 7, decision 7). The line's
`baseBranch` does not apply to it either: a group's pin covers only the repositories that line
generated (section 7, decision 11).

### 5.3 Status

```yaml
status:
  repositoryGroups:
    - forge: gitlab
      group: example-org/payments
      groupID: "8841"
      role: managed
      taken: 450
      pending: 20
      pendingNames:
        - example-org/payments/fraud-rules
        - example-org/payments/refund-worker
      maxRepositories: 450
      projectCreation: developer
      lastListingTime: "2026-12-19T15:00:12Z"
      lastAppliedTime: "2026-12-19T15:03:40Z"
      lastError: ""
      lastErrorSince: null
      waitingRemoval: null
  conditions:
    - type: RepositoryGroupsPending
      status: "True"
      reason: GroupCapReached
      message: >-
        1 group has repositories that were not taken: example-org/payments has 20 pending
        (cap 450). Raise maxRepositories to take them, or name the ones you do not want in
        exclude. Names: status.repositoryGroups and key pending_repos of ConfigMap
        platform-agent-gitops-state.
```

`pendingNames` holds the first names only (working figure: 20 a group), so that status stays
small. The whole pending list is in the `pending_repos` key. `projectCreation` is the forge's
setting for who may create a project in the group, read in step 2 of section 4.3 at no extra
call, and shown so that the administrator sees who can add a repository (section 10).

## 6. The four decided rules

All four use one example: the group `payments`, role `managed`, with 400 repositories taken.

### 6.1 A group grows: cap and exclude

**Decided.** Each group line has a cap. Repositories are taken automatically up to the cap. Past
it, new repositories are not taken: they are listed as pending by name, and the PlatformAgent
shows a warning. To take all pending repositories the administrator raises the cap. To take only
some, the administrator raises the cap and also names the unwanted ones in the line's `exclude`
list. Each repository added produces one Event, and a metric counts additions.

Worked example, cap 450:

| Time  | What happens on the forge              | In the group | Taken | Pending | What the administrator sees                                                          |
| ----- | -------------------------------------- | ------------ | ----- | ------- | ------------------------------------------------------------------------------------ |
| start |                                        | 400          | 400   | 0       | No warning.                                                                          |
| 10:00 | Teams create 30 repositories.          | 430          | 430   | 0       | 30 Events, one for each repository added. The added-repositories metric rises by 30. |
| 11:00 | A migration creates 40 more.           | 470          | 450   | 20      | 20 Events for the 20 taken. The warning `RepositoryGroupsPending` with the 20 names. |
| 11:20 | The administrator sets the cap to 500. | 470          | 470   | 0       | 20 Events. The warning clears. No forge call was needed (section 4.5).               |

The other choice at 11:20: the administrator wants 15 of the 20, and 5 are experiments.

| Edit                                                    | Taken | Pending | Result                                                                                            |
| ------------------------------------------------------- | ----- | ------- | ------------------------------------------------------------------------------------------------- |
| Cap to 500, and the 5 unwanted paths added to `exclude` | 465   | 0       | The 15 wanted are taken. The 5 are never taken, do not count toward the cap, and are not pending. |
| Cap to 465 only                                         | 465   | 5       | 15 are taken, but which 15 is decided by age, not by the administrator. The warning stays.        |

The second row is why the rule says "raise the cap and exclude": a cap is a number and cannot
choose.

The parts of the rule that the decision does not fix are **as proposed; owner to confirm**:

- **Order.** When more repositories wait than the cap admits, the oldest are taken first: lowest
  forge project id first. The order is fixed, so two refreshes of the same listing take the same
  repositories.
- **A taken repository stays taken.** A repository that already has a generated entry is never
  displaced by another one, whatever their ids. The cap governs admission only.
- **Lowering the cap below the number taken** removes nothing. The line shows the warning
  `RepositoryGroupsPending` with the reason `CapBelowTaken` and "450 taken, cap 400", and no new repository is taken until the count falls under the cap.
  Removing access is done by `exclude` or by removing the line, which name what is removed.
- **Hand-typed entries do not count toward a cap.** A repository of the group that has a
  hand-typed entry is the administrator's own line. It counts once toward the whole-install
  limit.
- **Pending repositories get nothing.** No read access, no jobs. The broker's exact list does not
  hold them.

What the cap is for: section 10. In short, it is the administrator's statement of how far the
forge's membership may widen the agent's reach without the administrator being asked again.

### 6.2 A repository leaves the group: next refresh

**Decided.** A repository that is no longer in the group is taken off the agent's list
automatically at the next refresh. Each repository removed produces one Event and one operator
log line, and a metric counts removals. Hand-typed entries are never touched. Open merge requests
are not closed.

Worked example: two of the 400 repositories leave. `payments/old-gateway` is deleted, and
`payments/notifications` is transferred to another group.

| Step | What happens                                                                                                                                      |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | The next listing returns 398 repositories.                                                                                                        |
| 2    | 2 removals of 400 is under half, so they are applied at once (section 6.4).                                                                       |
| 3    | The operator removes the two generated entries. Taken: 398.                                                                                       |
| 4    | Two Events, two operator log lines with the repository, the group and the cause `left the group`, and the removed-repositories metric rises by 2. |
| 5    | Within 30 seconds of the mounted file changing, the broker refuses every read and write of the two repositories as not registered.                |
| 6    | The merge requests the agent had open on `payments/notifications` stay open on the forge, at its new path. The agent no longer updates them.      |

What "leaves" covers:

| Cause on the forge                                 | Seen by the listing as                         | Result                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| -------------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Deleted                                            | absent                                         | Removed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Transferred to another group                       | absent                                         | Removed. If the other group has its own group line, it is taken there at the same refresh, under that line's cap.                                                                                                                                                                                                                                                                                                                                                                                                |
| Renamed, or moved to another subgroup of the group | the old path absent, a new path present        | The old entry is removed and the new path is added, in the same refresh. Removals are applied before additions, so the freed place is available. Two Events. When more than half of the group's paths change at once, the removals wait (section 6.4): the old entries stay for one more listing, and the new paths are taken only into free places under the cap, the rest pending until the removals are confirmed. That last part follows the proposed rule on additions while a removal waits (section 6.4). |
| Archived                                           | absent, because archived projects are left out | Removed. As proposed (section 7, decision 7).                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Named in `exclude` by the administrator            | not a forge change                             | Removed at the operator's next reconcile, with no listing.                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Given a hand-typed entry by the administrator      | not a forge change                             | The generated entry is removed at the next reconcile and the hand-typed entry takes its place. The agent keeps the repository, under the hand-typed entry's role.                                                                                                                                                                                                                                                                                                                                                |
| The group line is removed by the administrator     | not a forge change                             | All of its generated entries are removed at the next reconcile.                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

What is and is not touched when a generated entry is removed:

| Thing                                                       | Effect                                                                                 | Source or mark                                                                  |
| ----------------------------------------------------------- | -------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| A hand-typed entry for the same or any other repository     | Never touched. The operator removes only entries in the generated keys.                | Decided                                                                         |
| Open merge requests on the forge                            | Not closed, not commented.                                                             | Decided                                                                         |
| The broker's shared listing of open proposals               | The repository's rows are dropped, as for any repository that leaves the managed list. | code: `proposal_listing.py`                                                     |
| A job's saved position that names the repository            | Skipped to the next name in order, as today.                                           | [`repository-scale.md`, section 5](repository-scale.md#5-one-forge-call-budget) |
| Work in progress: a task, a card, a branch not yet proposed | **Open.** Section 15.1 has the options.                                                | Open                                                                            |

After a transfer GitLab answers the old path with a redirect for as long as nobody claims that
path [forge doc]. A stale generated entry therefore still points at a live project until the
refresh removes it. The broker's API client refuses redirects [code: `_RefuseRedirect`], so an API
call on the old path fails in that time and does not reach the moved project. Whether git
transport over the old path follows the redirect on GitLab was not traced [not verified].

### 6.3 The groups together pass the whole-install limit: same rule

**Decided.** The same rule as the cap, for the whole install. Hand-typed and generated entries
together fill up to 2,000. The rest are listed as pending by name, with a warning. What was
already applied keeps working. Nothing that is applied is truncated, and the install is never
stopped.

Worked example: 300 hand-typed entries, `payments` with 400 taken (cap 450), and the administrator
adds a second line for the group `platform`, cap 1,600, which holds 1,500 repositories.

| Time  | What happens                                                                             | Hand-typed | `payments` taken | `platform` taken | Total | Pending                             |
| ----- | ---------------------------------------------------------------------------------------- | ---------- | ---------------- | ---------------- | ----- | ----------------------------------- |
| start |                                                                                          | 300        | 400              |                  | 700   | 0                                   |
| 12:00 | The `platform` line is added and listed.                                                 | 300        | 400              | 1,300            | 2,000 | 200 of `platform`                   |
| 13:00 | `payments` gains 10 repositories on the forge.                                           | 300        | 400              | 1,300            | 2,000 | 200 of `platform`, 10 of `payments` |
| 14:00 | The administrator excludes a subgroup of 250 repositories of `platform` that were taken. | 300        | 410              | 1,250            | 1,960 | 0                                   |

At 13:00 `payments` is under its own cap, and its 10 new repositories are still pending, because
the install is full. The warning says which limit held each group back (reason
`InstallLimitReached`, not `GroupCapReached`). At 14:00 the exclusion frees 250 places; the 10 of
`payments` and the 200 of `platform` are taken from the kept listings and 40 places stay free.

The administrator cannot raise this limit. The ways to make room are an `exclude`, removing a
group line, or removing hand-typed entries.

Why "never stop the install": the limit work of this epic refuses a whole spec whose additions do
not fit, which is right for an administrator's own edit. Growth of a group is not the
administrator's edit. If it went through the same refusal, somebody with the Developer role on the
forge could stop the install by creating repositories.

The parts the decision does not fix are **as proposed; owner to confirm**:

- **Order between groups.** Group lines are filled in the order they are written in the spec,
  and inside a line oldest first, as in section 6.1. A taken repository stays taken, so the order
  only matters for free places.
- **Other size limits use the same rule.** The gitops-state ConfigMap has a size limit of its own
  (1 MiB for the whole object), and long names reach it before 2,000 entries. An addition that
  would not fit is pending with the reason `StateSizeLimitReached`. The same applies to the
  GitHub minter's policy ConfigMap when GitHub gets group lines (section 7, decision 2).
- **A hand-typed entry added while the install is full.** Section 15.4: the decision says what is
  applied is never truncated, and it does not say whether the new hand-typed entry or the
  generated entries give way.

### 6.4 The listing fails, or comes back much smaller: keep and confirm

**Decided.** On any error the last list is kept, with a warning that gives the error and since
when. An error never counts as an empty group. A good answer that removes more than half of a
group's entries is not applied at once. It is applied only if the next listing gives the same
answer: the next scheduled one, or one forced by "refresh now". While it waits, a warning says a
large removal is waiting. A removal of half or less is applied at once.

Worked example, 400 taken:

| The listing returns                                             | Removals            | Result                                                                                                                                             |
| --------------------------------------------------------------- | ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| An error: a 5xx answer, a timeout, a refused token, a not-found | none                | The 400 stay. Warning `RepositoryGroupsStale`: the error, and the time of the first failure in this run of failures.                               |
| A hold by the budget, or a rate-limit refusal by the forge      | none                | The 400 stay. The listing continues when the hold ends. The warning appears only when no listing has completed for two intervals (working figure). |
| Pages 1 to 3 of 4, then an error                                | none                | A partial listing is never stored (section 4.3, step 5). The 400 stay.                                                                             |
| No listing yet, after a broker restart                          | none                | The 400 stay.                                                                                                                                      |
| 398 repositories                                                | 2, under half       | Applied at once.                                                                                                                                   |
| 200 repositories                                                | 200, exactly half   | Applied at once.                                                                                                                                   |
| 150 repositories                                                | 250, more than half | Not applied. The 400 stay. Warning `RepositoryGroupRemovalWaiting`: "250 of 400 would be removed; waiting for the next listing to confirm".        |
| 0 repositories, with a good answer                              | 400, more than half | Not applied. The same warning. A good empty answer is treated as a large removal, never as an error and never applied at once.                     |

What the second listing does to a waiting removal of 250:

| Second listing                           | Result                                                                                                                |
| ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| The same 150 repositories                | The 250 are removed. 250 Events, 250 log lines. The warning clears.                                                   |
| 400 repositories again                   | Nothing is removed. The waiting removal is dropped and the warning clears. The first answer was a fault of the forge. |
| An error                                 | Nothing is removed. The removal keeps waiting, and the error warning is added. An error confirms nothing.             |
| 180 repositories: 30 of the 250 are back | As proposed, below: the 220 that are missing from both listings are removed, and the 30 stay.                         |

"More than half" is counted per group line, on that line's generated entries. Small groups follow
the same arithmetic:

| Generated entries | Removals applied at once | Removals that wait |
| ----------------- | ------------------------ | ------------------ |
| 1                 | none                     | 1                  |
| 2                 | 1                        | 2                  |
| 10                | 1 to 5                   | 6 to 10            |
| 400               | 1 to 200                 | 201 to 400         |

A group line with one repository therefore loses it one refresh later than a larger group loses
one. That is the stated rule applied as written.

The parts the decision does not fix are **as proposed; owner to confirm**:

- **What "the same answer" means.** Proposed: a repository is removed when it is missing from
  both listings. Repositories that came back in the second listing stay. The alternative is to
  require the two listings to be equal name for name, and to start the wait again when they are
  not; on a group that changes every half hour that could wait for a long time.
- **Additions while a removal waits.** Proposed: additions from the same listing are applied.
  Each added record passed the record check of section 4.4, so it is a member; only the absence
  of the others is in doubt.
- **The waiting removal survives an operator restart.** Its
  count and time are kept in status and its names in the ConfigMap (section 4.2), so a restart
  between the two listings neither applies the removal nor loses the wait, and the operator can
  compare the second listing with the names of the first.
- **A deleted group.** A group the forge answers "not found" for is an error, so its entries are
  kept for as long as the administrator leaves the line in place. The repositories of a deleted
  group are gone from the forge, so the entries reach nothing; the warning tells the
  administrator to remove the line. Section 7, decision 6, covers a path that comes back as a
  different group.

**Sub-point: how "refresh now" confirms a large removal. Proposed, owner to confirm.**

| Option            | How it works                                                                                                                                                                                                                      | Time from the annotation to the removal applied                                                             |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| Direct (proposed) | The operator sees the annotation change, asks the broker on a new bearer-authenticated route under `/control/` to list the groups now, waits for the listing, and reads it in the same reconcile.                                 | Within one minute for a group of 2,000 on a forge that is not refusing calls [estimate: 21 calls; not run]. |
| Timer             | The annotation only makes the broker list now. The operator picks the result up at its existing read of the broker, every 5 minutes (`usageCountersPollInterval` in `k8s-operator/internal/controller/usage_counters_poller.go`). | Up to about 5 minutes, plus the listing.                                                                    |

The direct option adds a route by which the operator can cause forge calls. The listener's
`/metrics` route is unauthenticated, and its code states that no peer reaching the port can cause
a forge read [code: `MetricsHandler`]. The new route therefore sits behind the bearer token with
the other `/control/` routes, and the broker limits how often it lists on request (working
figure: once a minute for each group).

With either option, the scheduled read of the listings route by the operator is proposed to ride
the same 5-minute timer.

## 7. The proposed decisions

Each item below is **as proposed; owner to confirm**, except decision 1, which is decided, and
decisions 4, 5, 9 and 10, which are decided in section 6. The numbers are those of the decision list the owner reviewed before this document, which is not
in the repository; they are kept so that none is lost.

### Decision 1. Approach

Decided: the broker lists, the operator writes generated entries, and the exact-list gate is kept
(section 4). The options not chosen are in section 12.

### Decision 2. Forges in the first release, and which tokens can list a group

| Option                 | Effect                                                                                                                                  |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| GitLab only (proposed) | Groups and subgroups on gitlab.com and on a self-managed GitLab. The stored token the broker already holds can list the group.          |
| GitLab and GitHub      | GitHub needs a token that can list an organisation, which the install does not mint today, and a per-organisation policy in the minter. |
| All providers          | Adds Gitea, Bitbucket Cloud and Bitbucket Data Center, none of which was tried.                                                         |

Recommendation: GitLab first.

Which GitLab tokens can be used for a group line:

| Token kind                                                                     | Can list the group                                                                                                 | Source                                                 |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------ |
| Group access token on the group or a parent of it                              | Yes by the documentation: its bot user is a member of the group and inherits membership of subgroups and projects. | forge doc. A Developer-role group token was not tried. |
| Personal access token, or a service account's, whose account is a group member | Yes. An Owner's personal token with `api` and `read_api` listed all 51 private projects.                           | forge call                                             |
| Project access token                                                           | No. It is scoped to its project and cannot reach other projects.                                                   | forge doc                                              |

On gitlab.com, group access tokens need a Premium or Ultimate subscription [forge doc]. An
install on the Free plan uses the token of a dedicated account that is a member of the group,
which `credentialsRef` already allows [code: the `CredentialsRef` comment in `common_types.go`].
The listing needs read access to the API; whether `read_api` alone is enough for a Developer-role
group token is documented and not tried [not verified].

The operator cannot tell the token's kind. When the token cannot list the group, the listing
fails with the forge's refusal, and the warning of section 6.4 carries it with the reason
`TokenCannotList`.

Page sizes for the other forges are in section 9.1, and what each needs is in section 15.7.

### Decision 3. Roles a group line may give

| Option                             | Effect                                                                                    |
| ---------------------------------- | ----------------------------------------------------------------------------------------- |
| `context` only                     | Group lines give read access only. Does not meet the epic's case, which is write access.  |
| `managed` and `context` (proposed) | A line gives one of the two. Never `gitops` or `project`, which each name one repository. |

### Decision 4. A repository appears in the group

Decided: cap and exclude. Section 6.1.

### Decision 5. A repository leaves the group, or the group line is removed

Decided: next refresh. Section 6.2. Removal of the line itself, of a repository by `exclude`, and of a generated entry that a new
hand-typed entry replaces, is the administrator's edit and is applied at the next reconcile
(section 4.5); that part is as proposed.

### Decision 6. How the group is identified

| Option                                                   | Effect                                                                                                                                                    |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| By path only                                             | A group that is renamed away, followed by a new group created under the old path, is taken as the same group. Its repositories get the role with no edit. |
| By path, with the forge's numeric id recorded (proposed) | The id is recorded in status at the first listing. If the path later resolves to another id, refreshing stops for that line.                              |

Recommendation: record the id. GitLab documents that a released path can be claimed by another
group or user [forge doc], which is the case this guards against. Reading the id is the one call
of step 2 in section 4.3.

When the id differs: nothing new is taken, the entries already applied are kept, and the
condition `RepositoryGroupIdentityChanged` names the line, the recorded id and the id found. The
administrator confirms the new group by removing the line and adding it again, which records the
new id. Whether the kept entries should instead be removed at once is a question for the owner:
the proposal keeps them because the decided rule of section 6.4 keeps the last list whenever the
forge's answer is in doubt.

Whether a group's id is stable across a rename is not stated in the pages read, and was not
tried, because it needs a write [not verified]. If a rename changed the id, every rename would
stop the line until the administrator acted; the live test of section 13 settles it.

### Decision 7. What is left out of a group

| Kind of repository                  | Proposed rule                                                                                                     | How                                                                                                    | Source                                                                                     |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| In a subgroup of the group          | Included, at any depth. A subgroup is left out by naming it in `exclude`.                                         | `include_subgroups=true` on every call. The forge's default is `false`.                                | forge doc; no subgroup in the test group                                                   |
| Only shared with the group          | Never included.                                                                                                   | `with_shared=false` on every call, and the record check of section 4.4. The forge's default is `true`. | forge doc; the parameter was accepted in a forge call; no shared project in the test group |
| Archived                            | Left out. A repository archived later leaves the list by the rule of section 6.2.                                 | `archived=false` on the call, or the `archived` field of the full record.                              | forge doc; forge call                                                                      |
| A fork that lives inside the group  | Included. It is a real member of the group.                                                                       | No filter.                                                                                             | forge doc; no fork in the test group                                                       |
| A fork that lives outside the group | Never included. It is not in the group.                                                                           | Not returned; the record check would drop it.                                                          |                                                                                            |
| Named in `exclude`                  | Never included.                                                                                                   | Compared by segment in the operator.                                                                   |                                                                                            |
| Has a hand-typed entry in any list  | The hand-typed entry wins: its role and its base branch apply, and the group line adds no generated entry for it. | The operator drops it from the listing before the rules run (section 4.3, step 8).                     |                                                                                            |

Options the owner may prefer: leave forks out even inside the group (they often hold experiments);
keep archived repositories as `context` in place of dropping them.

Two details of the call follow from what was seen. The listing must not use GitLab's `simple=true`
form if it reads the `archived` field: that form's 20 fields have no `archived` and no fork field
[forge call]. And GraphQL's group listing refuses a `withShared` argument [forge call], so a
GraphQL listing must rely on the record check alone to drop shared projects.

### Decision 8. Refresh interval

| Option                                           | Listing calls an hour for 2,000 repositories [estimate] | Longest time a repository that left keeps access, from the interval alone |
| ------------------------------------------------ | ------------------------------------------------------- | ------------------------------------------------------------------------- |
| 10 minutes                                       | 126                                                     | 10 minutes                                                                |
| 30 minutes, fixed, with "refresh now" (proposed) | 42                                                      | 30 minutes                                                                |
| 60 minutes                                       | 21                                                      | 60 minutes                                                                |
| Configurable                                     | depends                                                 | depends; one more field to validate and to explain                        |

The figures are 20 pages of 100 plus one read of the group, for each listing. Section 9 has the
cost in full and section 10.4 the full time a removed repository keeps access.

### Decision 9. A listing larger than a limit

Decided: fill up to the limit, the rest pending by name. Section 6.3 for the whole install,
section 6.1 for a group's cap.

### Decision 10. A listing that fails or looks wrong

Decided: keep and confirm. Section 6.4.

### Decision 11. Base branch for a group

| Option                                                                  | Effect                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| None                                                                    | Each repository's own default branch. An install that pins a base today loses the pin for group repositories.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| One per line, written out as one pin for each repository                | Uses the pinned-bases file as it is. The broker reads that file once at start, so every membership change of the group restarts the broker.                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| One per line, held by the broker as a pin for the group path (proposed) | One entry in the pinned-bases file for each group line. A membership change does not change the file. The broker applies a group pin only to a repository that is in the generated keys and whose path is in the group, compared by segment. A repository with a hand-typed entry has no generated entry (decision 7), so no group pin reaches it: it keeps the pin of its own `baseBranch`, or with none it has no pin. The group entry must have a shape an older broker cannot read as a repository pin (no `repository` field), so that an older broker refuses it and does not apply it as a pin on one repository. |

Recommendation: the group pin. It is the one change to the broker's checks that this design
needs beyond the listing. The pinned-bases file was designed to take an entry of another kind,
"such as a default for a group", and a broker that does not know the entry refuses the whole file
([`repository-scale.md`](repository-scale.md#the-pinned-bases-reach-the-broker-as-a-file)); section
11 uses that for the upgrade.

### Decision 12. Where the group line lives

| Option                                                     | Effect                                                                                                                     |
| ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| A new list, `spec.integration.repositoryGroups` (proposed) | `repositories` keeps its meaning and its validation rules. The web console's save of `repositories` is unaffected.         |
| A field on the forge entry                                 | One group per forge, or a nested list. Mixes where a forge is with what the agent may reach on it.                         |
| A wildcard in `repositories[].repository`                  | No new list. Easy to write by mistake, and every reader of `repositories` would have to learn that an entry can mean many. |

### Decision 13. The web console in the first release

| Option                    | Effect                                                                                                                                                |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Nothing                   | Group lines and their state are visible only through `kubectl`.                                                                                       |
| Read-only view (proposed) | The repositories page shows each group line with its counts, its warning and its pending names, and marks generated repositories as such. No editing. |
| Editing group lines       | Raise a cap, add to `exclude`, add a line. Follows once the API is settled.                                                                           |

The console's ServiceAccount can read the PlatformAgent and no ConfigMap [code]. The read-only
view therefore shows what status holds: counts, and the first pending names. Showing every
generated and pending name in the console needs either a larger status or one more RBAC rule,
which is a choice for the build of the view.

### Decision 14. Resolving the target repository from workload annotations, Argo CD or Flux sources

| Option                    | Effect                                                                                                                   |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| In this design            | A second topic with its own trust questions.                                                                             |
| A later design (proposed) | It chooses a target inside the allowed set and changes no authorisation, so it does not depend on this design's choices. |

### Decision 15. Where generated entries are stored, and what a rollback does

| Option                                                             | Effect                                                                                                                                                                                                                                                       |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| New keys only, with an upgrade note (proposed)                     | Generated entries live in `generated_managed_repos` and `generated_context_repos`. The operator can remove them without touching a hand-typed entry. An older broker or operator does not read them, so a rollback loses access to the group's repositories. |
| Written into the existing keys `managed_repos` and `context_repos` | Every reader works unchanged and a rollback keeps access. Generated and hand-typed entries are mixed in keys that the operator only ever adds to, so the operator can no longer tell which entries it may remove. That breaks the rule of section 6.2.       |

Recommendation: new keys only.

The cost of that choice is wider than one reader. Each of these reads `managed_repos` or
`context_repos` today and must learn the generated keys, or generated repositories do not exist
for it:

| Reader                                                                                          | Where                                                                                                                    |
| ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| The agent-side list reader                                                                      | `agents/platform/scripts/gitops_workspace.py`                                                                            |
| The broker's list names                                                                         | `MANAGED_REPOS_LIST`, `CONTEXT_REPOS_LIST` in `credential_proxy.py`                                                      |
| The memory curator and the project query client, in Go, which read the mounted files themselves | `resolveConfiguredRepoRole` in `a2a/memory/curator.go`; `ConfiguredManagedRepos` in `a2a/memory/project_query_client.go` |
| The operator's copy of the state for profile workers, which copies four named keys              | `profileGitopsStateKeys` in `k8s-operator/internal/controller/agentprofile_pool.go`                                      |
| The GitHub minter policy sync, when GitHub gets group lines                                     | `syncGithubTokenMinterConfigMap`                                                                                         |

Callers were not traced further than these files, so the list may be incomplete (section 15.3).

A sub-choice: the generated keys can be keys of the gitops-state ConfigMap (proposed, because
every reader above already mounts or reads it) or a ConfigMap of their own, which would give the
generated entries their own 1 MiB and add a mount to every reader.

### Further proposed points, not numbered in that decision list

**P1. The group line reaches the broker in the mounted state, not in its pod template.** The
broker reads `repository_groups` from the mount it already reads, so adding a line or changing a
cap does not restart it. Adding a line can still restart the broker once, when the group's path
is not already under an `allowedPaths` entry: `allowedPaths` is in the policy ConfigMap, and a
change of it restarts the broker [code: `vcs_forges.go`]. A line that sets `baseBranch` also restarts
the broker once, because it adds an entry to the pinned-bases file, whose digest is on the
broker's pod template [code: `credential_proxy_pinned_bases.go`]. A restart empties the broker's
kept listings until the next listing ends.

**P2. The listing is a job of the budget at priority 3, and "refresh now" names no job.**
Section 9.2.

**P3. Status, conditions, Events, log lines and metric names.** Section 8.

**P4. Migration from a hand-typed list.** Section 11.3.

**P5. The forge's project-creation setting is shown in status.** Section 10.1.

## 8. What an administrator sees

Every name in this section is **as proposed; owner to confirm**. The decided rules require one
Event for each repository added, one Event and one operator log line for each removed, a metric
for each, and the warnings; they do not fix the names.

### 8.1 Conditions

Each condition is present only while it is true, as `MinterPolicyNearLimit` is today, and none of
them sets `Degraded`: the agent keeps working on what is applied.

| Condition                        | Reasons                                                                                                | Present while                                                                                                | Message carries                                                                             |
| -------------------------------- | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------- |
| `RepositoryGroupsPending`        | `GroupCapReached`, `InstallLimitReached`, `StateSizeLimitReached`, `CapBelowTaken`                     | any group line has a pending repository, or more repositories taken than its cap                             | each group with its pending count and its cap, the limit that held it, what to edit         |
| `RepositoryGroupsStale`          | `ListingFailed`, `ListingHeld`, `NoListingYet`, `TokenCannotList`, `BrokerUnreachable`, `BrokerTooOld` | the operator has no complete listing of a group newer than two intervals, or the last listing ended in error | each group, the error, the time of the first failure, the time of the last complete listing |
| `RepositoryGroupRemovalWaiting`  | `MoreThanHalf`                                                                                         | a removal of more than half of a group's entries waits for a second listing                                  | the group, the two counts, when the next listing is due, how to refresh now                 |
| `RepositoryGroupIdentityChanged` | `GroupIDChanged`                                                                                       | a group's path resolves to another forge id than the one recorded                                            | the group, both ids, how to confirm                                                         |

Messages carry counts and group paths. Repository names are in `status.repositoryGroups` and the
`pending_repos` key, not in condition messages, which stay short.

### 8.2 Events

| Event reason                      | Type    | When                                                | How many                      |
| --------------------------------- | ------- | --------------------------------------------------- | ----------------------------- |
| `RepositoryAddedFromGroup`        | Normal  | a generated entry is written                        | one for each repository       |
| `RepositoryRemovedFromGroup`      | Normal  | a generated entry is removed, with the cause        | one for each repository       |
| `RepositoryGroupPending`          | Warning | a group goes from no pending repository to some     | one for each group and change |
| `RepositoryGroupListingFailed`    | Warning | a run of failed listings starts                     | one for each group and run    |
| `RepositoryGroupRemovalWaiting`   | Warning | a large removal starts waiting                      | one for each group            |
| `RepositoryGroupRemovalConfirmed` | Normal  | a waiting removal is applied or dropped, with which | one for each group            |

The first listing of a group of 400 emits 400 Events in one reconcile, and a confirmed large
removal as many. Whether the operator's Event recorder delivers that many for one object, or
drops some, was not checked [not verified]. The log line and the metric are therefore the
complete record, and the build measures what the recorder delivers (section 15.6).

### 8.3 Log lines

| Component | Line                                                                                                                                                                                                                    | When                                 |
| --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------ |
| Operator  | repository removed: repository, group, role, cause (`left the group`, `excluded`, `group line removed`, `hand-typed entry added`). An archived repository is absent from the listing, so its cause is `left the group`. | one for each removal (decided)       |
| Operator  | repository added: repository, group, role                                                                                                                                                                               | one for each addition                |
| Operator  | large removal waiting, applied or dropped: group, counts                                                                                                                                                                | each change                          |
| Broker    | listing failed: group, error class, pages read                                                                                                                                                                          | once when a run of failures starts   |
| Broker    | listing recovered: group, count, seconds                                                                                                                                                                                | once when the run ends               |
| Broker    | records dropped by the record check: group, count                                                                                                                                                                       | once a listing, only when above zero |

Log lines name repositories. They never carry a token, and the broker's lines never carry a
forge answer's body.

### 8.4 Metrics

On the operator's metrics endpoint, by forge name and group-line index (a closed set bounded by
the spec, not a free string):

- repositories added from groups, a counter;
- repositories removed from groups, a counter, by cause;
- repositories taken, a gauge;
- repositories pending, a gauge, by the limit that holds them;
- seconds since the last complete listing was applied, a gauge;
- large removals waiting, a gauge.

On the broker's metrics endpoint, beside the budget's series (`kubeagents_vcs_forge_calls_total`
and the others already there):

- group listings, a counter, by outcome (complete, error, held, identity changed);
- seconds the last complete listing took, a gauge;
- records dropped by the record check, a counter.

The listing's forge calls appear in the budget's existing series under the new job's priority.

## 9. Scale and forge request cost

### 9.1 What one listing costs

| Forge                 | Page size                                         | Calls for 2,000 repositories        | Source                                                                          |
| --------------------- | ------------------------------------------------- | ----------------------------------- | ------------------------------------------------------------------------------- |
| GitLab, REST          | 100 at most; a request for 200 came back with 100 | 20, plus 1 for the group itself: 21 | forge doc; forge call                                                           |
| GitLab, GraphQL       | 100 at most                                       | 20                                  | forge doc. Query cost 39 to 53 of the limit of 250 at 100 a page: forge call    |
| GitHub                | 100 at most                                       | 20                                  | forge doc; not tried                                                            |
| Bitbucket Cloud       | 100 at most                                       | 20                                  | from a search summary of the API introduction, not a direct read [not verified] |
| Gitea                 | 50 with default server settings                   | 40                                  | forge doc; not tried                                                            |
| Bitbucket Data Center | not looked at                                     |                                     | not verified                                                                    |

The cost follows the size of the group on the forge, not the cap: a group of 10,000 projects
with a cap of 100 is still listed to its last page, 101 calls. Whether a listing stops at a page
ceiling, and what a group past it shows, is an item for the build (section 15.6).

Calls an hour for one group of 2,000 on GitLab, REST, at the proposed 30 minutes: 42. At 10
minutes 126, at 60 minutes 21 [estimate from the row above].

Size of the answers, measured on one page of 51 projects and scaled by size only [forge call for
the page; estimate for 2,000]: full REST records about 10.7 MB for 2,000, the `simple` form
about 2.0 MB, GraphQL about 0.45 MB. The wall time of a listing of 2,000 was not measured: the
test group has 51 [not verified]. One page of 51 took 1.2 to 1.5 seconds with full records and
0.3 seconds with GraphQL [forge call].

Paging: GitLab recommends keyset paging with `order_by=id` for a large group [forge doc], and it
answered in the test [forge call]. On a self-managed GitLab keyset paging is behind a feature
flag [forge doc], so the listing must also work with offset paging. Ordering by id is also what
gives section 6.1 its "oldest first".

### 9.2 The listing and the budget

The listing is a new name in the budget's closed list of jobs [code: `JOBS` in
`forge_budget.py`]. As proposed; owner to confirm:

| Call                               | Priority                                   | Reason                                                                                                                                                                                                                     |
| ---------------------------------- | ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The scheduled listing              | 3, kept state                              | Lateness makes the list older, not wrong. Priority 3 has a fixed tenth of the allowance that priority 2 cannot take [code: `KEPT_STATE_SHARE`]. The last row of the next table has the case where that share is too small. |
| A listing started by "refresh now" | 1: it names no job, as a person is waiting | 21 calls for a group of 2,000, and one more for each further 100 projects. These calls are never held, so the broker limits how often it accepts the request (section 6.4).                                                |

The option is priority 2 for the scheduled listing, on the argument that a late listing delays
the removal of access. Section 10.4 states that delay.

How the listing fits a forge's limits:

| Forge and plan                         | Limit                                                                                                                                                                       | 42 calls an hour is                                       | Note                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| -------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| gitlab.com, Free                       | 5,000 an hour and 100 a minute for a user [forge doc]; every answer carried a limit of 100 [forge call]                                                                     | under 1% of the hour                                      | One listing of 21 calls is a fifth of a minute's 100. On GitLab the budget counts against the minute only; it does not keep the hour limit beside it ([`repository-scale.md`, section 15](repository-scale.md#15-open-items-for-the-build)). A page the budget holds waits. Saved allowance can be spent at once, so the budget does not guarantee that the pages are spread.                                                                                                                                                                                                                                                                                                                                                                                                       |
| gitlab.com, Premium and Ultimate       | 15,000 and 25,000 an hour as the documentation read on 2026-12-18 gives them [forge doc]; the scale design, read on 2026-12-09, has them as announced and not yet in effect | under 1% of 5,000, and less of the two higher figures     | GitLab also documents 600 requests a minute for the group-projects endpoint itself.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Self-managed GitLab, no limit reported | the budget's assumed figure, 1,000 an hour unless `KUBEAGENTS_FORGE_CALLS_PER_HOUR` is set [code]                                                                           | more than the listing's own part of 27 an hour [estimate] | GitLab's window in the budget is a minute, so 1,000 an hour is 17 a minute. The reserve takes 8 of them, which leaves 9 a minute, 540 an hour. Priority 3's share is a tenth, 54 an hour. Jobs of one priority have equal parts, so with the runbook revision check the listing's own part is 27, under the 42 it needs for 2,000 repositories. It gets more only from what the other job and the other priorities leave unused, and on a window this small a part saves less than one call, so a busy priority 2 may leave the listing nothing. At this assumed figure a listing of 2,000 can therefore run much later than every 30 minutes. The build measures it and sets the remedy: a higher `KUBEAGENTS_FORGE_CALLS_PER_HOUR`, or priority 2 for the listing (section 15.6). |

A listing that is held part-way keeps the pages it has and continues, as the shared proposal
listing does today [code: `proposal_listing.py`]. It is not stored until its last page is read.

### 9.3 Each taken repository costs more than its listing

The listing is the small cost. Every repository a group line takes becomes one more repository
for every job that walks the list. The scale design calculated 255 requests a run for 800
repositories on GitLab with the combined request, six runs an hour
([`repository-scale.md`, section 10](repository-scale.md#10-expected-speed)). Scaled to 2,000
that is about 3,800 calls an hour [estimate on a calculated figure; not run], or 76% of the 5,000
an hour of gitlab.com's Free plan, before any listing. That is a limit of the existing jobs on
the Free plan and not of group selection, but a group line is how an install reaches that size
without anybody typing 2,000 lines.

Two consequences for this design:

- The cap is also a cost control. A group that doubles overnight doubles the jobs' calls, and
  with a cap it does so only up to a number the administrator chose.
- The scale work proposes two warnings for an install whose assumed request pace is too low for
  its list or is refused by the forge (conditions `ForgePaceBehind` and `ForgePaceRefused`; not on
  `main` when this was written). Those warnings are raised from what the budget measures, so they
  cover a list that grew through a group line with no change. A group's growth can be what
  raises them, and the message of `RepositoryGroupsPending` is where an administrator sees the
  growth itself.

### 9.4 Sizes inside the cluster

| Object                                            | Limit                              | At 2,000 generated entries                                                                                                                                                                                                                   | Source                                                                                                      |
| ------------------------------------------------- | ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| gitops-state ConfigMap                            | 1 MiB for the whole object         | Reported by the limit work of this epic as about 133 KiB with short names, and no longer fitting past about 520 bytes an entry.                                                                                                              | not verified: reported by the limit change, which is not on `main`; nothing in the tree holds these figures |
| Pending names, in the same ConfigMap              | the same 1 MiB                     | Names only. A group far over its cap could have more pending names than fit; the key then holds the first names and a count.                                                                                                                 | estimate                                                                                                    |
| Names of a waiting removal, in the same ConfigMap | the same 1 MiB                     | Up to a whole group's names, beside the same entries still applied in the generated keys. What the operator does when they do not fit is an item for the build (section 15.6); the removal must not be applied unconfirmed for lack of room. | estimate                                                                                                    |
| PlatformAgent status                              | the API server's object size limit | Counts, and 20 pending names a group line.                                                                                                                                                                                                   | proposed bound                                                                                              |
| Pinned-bases file                                 | 1 MiB                              | One entry for each group line with a `baseBranch`, under decision 11's recommendation.                                                                                                                                                       | [`repository-scale.md`](repository-scale.md#the-pinned-bases-reach-the-broker-as-a-file)                    |
| The answer on the broker's new route              | none set                           | Not measured. The route does not exist.                                                                                                                                                                                                      | not verified                                                                                                |
| Operator reconcile                                |                                    | The limit work reports 3.5 to 4.1 seconds for a settled list of 2,000. Replacing 2,000 generated entries at once was not measured.                                                                                                           | not verified: reported by the limit change, which is not on `main`                                          |

## 10. Security

### 10.1 Who can add a repository to the agent's reach

With a group line of role `managed`, a person who can put a repository into the group gives the
agent write access to it, with no access to the cluster and no edit of the PlatformAgent.

On GitLab:

| Action                            | Role needed                                                                               | Source                                                           |
| --------------------------------- | ----------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| Create a project in the group     | Developer, Maintainer or Owner, by default. A group or instance setting can raise it.     | forge doc; the test group's setting read `developer`: forge call |
| Transfer a project into the group | Maintainer or Owner of the group, and Owner of the project, with project creation allowed | forge doc; not tried                                             |
| Rename a project inside the group | Maintainer or Owner                                                                       | forge doc; not tried                                             |
| Create a subgroup                 | Maintainer or Owner; the test group's setting read `maintainer`                           | forge doc; forge call                                            |

So with default settings every Developer of the group can add a repository the agent may write
to. The default that a self-managed GitLab ships for "minimum role required to create projects"
was not found in the pages read [not verified].

What the person gains is limited by what the agent does with a managed repository: it reads the
repository's issues and opens merge requests there under the install's identity. The person
already has Developer access to that repository. The new exposure is on the install's side: the
agent now reads content (issues, files, merge request comments) written by whoever created the
repository, and spends forge quota and model budget on it. The existing rules for untrusted
repository content apply to it as they do to any managed repository.

### 10.2 What the cap and the pending list do about it

- The cap bounds how many repositories the forge's membership can add before an administrator
  of the cluster is asked. Set to the group's size, every new repository waits for an
  administrator. Set with headroom, new repositories are taken up to the headroom.
- Past the cap a repository gets nothing: it is not on the exact list, so the broker refuses it
  like any undeclared repository.
- Pending repositories are listed by name, so the administrator reviews names before raising the
  cap, and `exclude` keeps out the ones not wanted.
- The whole-install limit works the same way, so repositories created in bulk can neither push
  the install past 2,000 nor stop it (section 6.3).
- Each addition is an Event and a metric, so an alert on the added-repositories counter shows
  growth nobody expected.
- `status.repositoryGroups[].projectCreation` shows the forge's setting, so the administrator
  sees "every Developer can add here" on the object they edit.

The cap does not make an added repository safe. A repository created by a Developer inside the
headroom is taken with no review. An install that wants a review of every addition sets the cap
to the current count, and that costs one edit for each addition.

### 10.3 The token

No new credential and no new holder of one. The listing uses the forge token the broker already
holds, and the operator still has none. The token must be able to list the group (section 7,
decision 2). A token that can list a group can read every project of it, which a token granted
project by project could not: an install that moves from project access tokens to a group token
for this feature widens what the token can do on the forge. `allowedPaths` and the exact-list
gate bound what the broker does with the token; they do not bound the token itself if it leaks.

The listings route on the broker returns repository names of private groups. It is behind the
operator's bearer token, on the listener whose reach the operator's NetworkPolicy bounds [code:
the `MetricsHandler` comment]. The NetworkPolicy object itself was not read for this document
[not verified].

### 10.4 How long a removed repository keeps access

From the moment a repository leaves the group on the forge to the moment the broker refuses it:

| Part                                                               | Time                                                                                          | Source                                      |
| ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------- | ------------------------------------------- |
| Until the next scheduled listing starts                            | up to 30 minutes                                                                              | proposed interval                           |
| The forge's own delay before a listing shows the change            | not known                                                                                     | not verified; needs a write to test         |
| The listing, if the budget holds it                                | until the hold ends: one hold lasts an hour at most, and a listing can be held more than once | code: `MAX_HOLD_SECONDS`                    |
| Until the operator reads the listing                               | up to 5 minutes on the timer; none with "refresh now", if the direct option is chosen         | code: `usageCountersPollInterval`; proposed |
| Until the mounted file changes in the broker's pod                 | the kubelet's refresh                                                                         | not measured                                |
| The broker's cache of the list                                     | up to 30 seconds                                                                              | code: `MANAGED_REPOSITORY_CACHE_SECONDS`    |
| One more interval, when the removal is more than half of the group | up to 30 minutes more                                                                         | decided, section 6.4                        |
| While the listing fails                                            | for as long as it fails                                                                       | decided, section 6.4                        |

The usual case is therefore up to about 36 minutes, plus the two rows that were not measured. The last two rows are the cost of "keep and
confirm": a repository that left the group during a forge outage, or as part of a large change,
keeps its entry longer. Three things limit that:

- an administrator can remove access at once without any listing, by adding the repository to
  `exclude` or by removing the group line (section 4.5);
- the warning says since when the list is stale;
- a repository that was deleted, or that the token can no longer reach, is refused by the forge
  whatever the list says. The case that matters is a repository transferred to a group the token
  can still reach; `allowedPaths` refuses its new path unless that group is declared too, and the
  old path only redirects, which the API client refuses (section 6.2).

### 10.5 What a wrong forge answer can do

| Wrong answer                                              | Effect                                                                                                                                 |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| An error, a timeout, a partial listing                    | Nothing changes.                                                                                                                       |
| A good answer missing most of the group                   | Nothing changes until a second listing agrees.                                                                                         |
| A good answer missing a few repositories that still exist | They are removed, and added back at the next correct listing. Their jobs restart from a first read. Access is narrowed, never widened. |
| A good answer with a repository from outside the group    | Dropped by the record check; never written.                                                                                            |
| A good answer for another group under the same path       | Refreshing stops on the id check (decision 6).                                                                                         |

No forge answer can add a repository outside the declared group path, raise a cap, give `managed`
where the line says `context`, or touch a hand-typed entry.

## 11. Upgrade, migration and rollback

### 11.1 Upgrade

The change is additive. An install with no group line renders nothing new and its broker lists
nothing.

| Operator | Broker image | With no group line | With a group line                                                                                                                                                                                                                                                                                                                                                                 |
| -------- | ------------ | ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| old      | old          | As today.          | The API server refuses the unknown field, or drops it, depending on the CRD installed. Nothing is listed.                                                                                                                                                                                                                                                                         |
| old      | new          | As today.          | No group line is rendered, so the job does not run.                                                                                                                                                                                                                                                                                                                               |
| new      | old          | As today.          | The broker has no listings route. The operator sets `RepositoryGroupsStale` with reason `BrokerTooOld` and takes nothing. If the line sets `baseBranch`, the pinned-bases file holds an entry the old broker does not know, and that broker refuses to start (decision 11). The operator therefore writes a group pin only after the broker has answered the listings route once. |
| new      | new          | As today.          | The feature works.                                                                                                                                                                                                                                                                                                                                                                |

The agent image carries `gitops_workspace.py` and the Go memory readers. An agent image older
than the operator does not read the generated keys, so its jobs do not see generated
repositories, while the broker does. Nothing is unsafe in that state: the jobs do less. The
upgrade note says to move the images together.

### 11.2 Rollback

Removing every group line removes every generated entry at the next reconcile. That is the
supported way to turn the feature off.

Rolling the operator or the broker back to a release before this one, with group lines in place:
the old components do not read the generated keys (decision 15), so the agent loses access to
every repository it had only through a group line. Hand-typed entries are unaffected, with one
exception that must be handled before the rollback. If a group line sets `baseBranch`, the
pinned-bases file holds a group pin, and a broker from before this design refuses to start on a
file with an entry it does not know (decision 11). It then serves nothing, hand-typed
repositories included. So before rolling the broker back, the administrator removes `baseBranch`
from every group line, or removes the group lines, and waits for the operator to rewrite the
file. The keys
stay in the ConfigMap and are read again after a roll forward. The upgrade note states this, and
names the alternative for an install that needs the access through a rollback: write the
repositories it cannot lose as hand-typed entries.

### 11.3 Migration from a hand-typed list

An install that lists 400 repositories of `payments` by hand moves to a group line in three
steps, and can stop after the first.

| Step | The administrator                                                                                                               | Result                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ---- | ------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | Adds the group line, with a cap above the group's size.                                                                         | The 400 hand-typed entries win, so the line generates nothing for them. Repositories of the group that were not listed by hand are taken. From here new repositories arrive without an edit.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| 2    | Removes the hand-typed entries of the group from `spec.integration.repositories`.                                               | Access does not change: the operator only adds to `managed_repos`, so the entries stay in the ConfigMap [code], where they still count as hand-typed entries (decision 7, "in any list"), and the line still generates nothing for them. An entry that set `baseBranch` loses its pin: the operator builds the pins from the spec alone, so the broker restarts without it [code: `pinnedBases` in `credential_proxy_pinned_bases.go`]. That is how removing a `baseBranch` entry from the spec behaves today. An entry without `baseBranch` had no pin and loses none.                                                                                                                                                                         |
| 3    | Removes the same entries from the `managed_repos` key of the gitops-state ConfigMap (or `context_repos` for a `context` entry). | Once the broker has read the edit, the repositories are on no list and it refuses them, until the operator has taken them as generated entries and the broker has read that. The operator does that the first time it reads from the broker a complete listing of the group with no error beside it (section 4.3, steps 6, 8 and 10). When the broker holds such a listing, that is the operator's next read of the listings route, as with the places freed in section 6.3. After a broker restart it is after the broker's next complete listing. Once taken, a repository that leaves the group is removed automatically, and each migrated repository takes the group line's `baseBranch`, or no pin when the line sets none (decision 11). |

Each edit of the ConfigMap, the administrator's or the operator's, reaches the broker with the
delay of section 4.3, step 12.

A broker that restarted has no listing until its next one completes (section 4.2), and with no
listing the operator takes nothing (section 4.3, step 8). So what step 3 costs depends on whether
step 2 restarted the broker.

**An entry without `baseBranch`.** Step 2 changes no pin for it. The broker can still restart at
step 2, for example when the same edit removes an entry that set `baseBranch`, or when the removal
changes the rendered `allowedPaths`. The operator renders `allowedPaths` from the parent group of
every accepted repository (section 3), so removing the last entry that names a subgroup can change
it, and a change of it restarts the broker. With no restart, and a listing with no error held by
the broker, the only cost is at step 3: the repository is refused until the operator has taken it,
at its next read of the listings route, and the broker has read that. After a restart the
administrator waits for the broker's new listing before step 3. No pin is at stake for such an
entry, so the wait leaves its access as it was.

**An entry that set `baseBranch`.** Step 2 removes its pin and restarts the broker, and the
restarted broker has no listing. From step 2 until the operator takes the repository as a
generated entry, no pin applies to it: an entry in `managed_repos` is hand-typed, so no group pin
reaches it (decision 11). While it is in `managed_repos`, and until the broker has read its
removal, it is writable, and the broker accepts a proposal onto any branch of it. The
administrator chooses between two orders, and each has a cost.

| Order             | The administrator                                                                           | Cost                                                                                                                                                                                                                                                                                                                               |
| ----------------- | ------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| One (recommended) | Does step 3 at once after step 2.                                                           | The repository is writable with no pin between the two edits, and after step 3 until the broker reads the changed list (section 4.3, step 12). From then it is on no list and refused, until the broker has completed a new listing of the group, the operator has read it and taken the repository, and the broker has read that. |
| Two               | Waits until the restarted broker has a new complete listing of the group, then does step 3. | The repository stays writable with no pin for the whole of that wait, and after step 3 until the broker reads the changed list. From then it is refused until the operator has taken it, at its next read of the listings route, and the broker has read that.                                                                     |

Order one is recommended, because a refused repository is safer than one writable onto any
branch. With order one the administrator also asks for "refresh now" (section 4.5) once the
restarted broker is up, so that the new listing does not wait for the timer. Without "refresh
now" the wait is for the broker's next scheduled listing, which the budget can hold (section
9.2). With or without it, a forge that errors or refuses calls leaves the restarted broker with no
listing (section 6.4), and the repositories stay refused until a listing completes. A "refresh
now" is also the second listing that confirms a large removal that is waiting (section 6.4).

Step 3 removes hand-typed entries, and the half rule counts removals of generated entries only,
so it does not apply (section 6.4). The repositories come back by the rules for additions
(section 4.3, step 10). With the cap of step 1 above the group's size and the install under its
limit, all of them are taken. If the install is at its limit with repositories pending, the
places step 3 frees are filled in the order of section 6.3, which can be by other repositories;
the administrator makes room before step 3.

A migrated repository whose own `baseBranch` differed from the group line's moves to the group
line's branch when it is taken as a generated entry. Before step 2 the administrator makes the
two match, or leaves that repository hand-typed, which keeps its own `baseBranch` (decision 7).

A step that swaps the entries in one update, done by the operator when a hand-typed entry is
removed from the spec while a group line covers it, would close the refused time after step 3. It
is not proposed for the first release because it changes the operator's "only adds" rule for
`managed_repos`, which is a change of its own.

A hand-typed entry and a group line can disagree on role. The hand-typed entry wins (decision 7),
so a repository listed by hand as `context` inside a `managed` group stays read-only until the
hand-typed entry is removed from the spec and from the `context_repos` key.

## 12. Approaches not chosen

**The broker authorises by path prefix, with no stored list.** The group line is rendered to the
broker as a prefix with a role, and the broker's managed check becomes "on the exact list, or
under a managed prefix". A repository created in the group is writable at once, and one that
leaves loses access at once, which is the one point where this approach is stronger. It was not
chosen because there is then no moment at which a cap, a pending list or an Event can apply to a
new repository; because a path under the prefix cannot be told from a real member, so a shared
project or a fork is decided by its path alone; because every job that walks the list has nothing
to walk and must change; because on GitHub the minter mints by one policy for each repository, so
it does not work there until the minter has a policy for an organisation; and because rolling the
broker back removes access to every repository that was never listed. This is the approach the
scale design named and set aside.

**A separate controller and a new kind for each group line.** A `RepositoryGroup` object with its
own status, reconciled by its own controller, whose result the PlatformAgent reconcile merges.
What the broker enforces is the same as in the chosen approach. It gives each group its own
status object, at the cost of a new CRD, its controller, its RBAC, a chart change and one more
thing to apply in order during an upgrade. The chosen approach can grow into this later without
changing what the broker enforces.

**A console helper that fills the hand-typed list once.** The console lists a group on request,
the administrator reviews the names and saves them as ordinary entries. Nothing refreshes, the
administrator still decides every repository, and nothing about authorisation changes. It does
not meet the epic's aim of no list kept by hand: the list is still in the spec. It remains useful
beside the chosen approach, as a way to review a group before adding its line.

## 13. Tests

| Level                              | What is covered                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Unit, broker                       | The listing against a fake forge: paging to the end with keyset and with offset; `with_shared=false` and `include_subgroups=true` on every call; the record check by segment, including a record whose path starts with the group's string and is another group; archived left out; a hold in the middle keeps the pages read; a partial listing is not stored; an error keeps the last listing; the id check; the budget's job name and priority; the on-request limit; a group pin applies to a generated entry and not to a hand-typed entry inside the group, with or without a `baseBranch` of its own. |
| Unit, operator                     | The rules as pure functions over (spec, kept listing, applied entries): cap, order, taken stays taken, `exclude`, hand-typed wins, the whole-install limit across lines, half exactly and half plus one, confirm with equal and with different second listings, a waiting removal across a restart, the administrator's edits with no listing. Every table of section 6 becomes a table test.                                                                                                                                                                                                                |
| Unit, readers                      | Each reader of section 7, decision 15, reads the generated keys, and reads a state with no generated keys as today.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| envtest                            | The CRD with the new list is accepted at its bounds, with the validation rules inside the API server's cost limit; each refusal of section 5.1; generated keys written and removed; hand-typed keys never changed by a refresh; status, conditions and Events; the annotation.                                                                                                                                                                                                                                                                                                                               |
| Conformance (`tests/conformance/`) | Security invariants: a repository outside the group is refused although a forged listing names it; a `context` group line never yields a writable repository; a pending repository is refused; a `project` repository inside a group is never managed; an unreadable generated key raises, and is not read as empty.                                                                                                                                                                                                                                                                                         |
| Integration, operator and broker   | One refresh end to end against a fake forge: the route, the bearer token, an old broker without the route.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Live, on a test group              | Below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |

The live test needs a GitLab test group that the tester may write to, with a subgroup, a project
shared into it, an archived project and a fork, on an install with a group line for it. It runs
each row of the tables in section 6 on real data, and it settles the forge facts of section 14
that need a write:

- create a project and time how long until the listing shows it;
- transfer a project out, and read what the old path answers through the broker;
- rename the group and read its id; delete a group and create one under the same path;
- archive a project, share a project into the group, add a fork, add a subgroup with a project;
- list with a group access token of the Developer role and `read_api` only, where the plan
  allows one;
- push the group past its cap, raise the cap, exclude a name;
- make the listing fail (a revoked token) and recover;
- take more than half of the group's projects out of the listing by transfer or by archiving
  (an `exclude` is the administrator's edit and does not exercise the half rule), confirm with
  "refresh now", and time the removal.

A run at 2,000 repositories measures the listing's wall time, the size of the answer on the
route, and the reconcile when 2,000 generated entries change at once.

Whether any part of the build changes what the agent does, and so needs an eval case under the
repository's eval-driven rule, is decided for each build change. The refresh itself has no model
call in its path.

## 14. Verified and not verified

Verified, and how:

| Fact                                                                                                                        | How                                        |
| --------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ |
| A member's token lists every private project of a GitLab group: 51 of 51.                                                   | forge call, with an Owner's personal token |
| GitLab REST pages hold 100 at most; GraphQL connections 100 at most.                                                        | forge doc; forge call                      |
| GitLab's listing includes shared projects by default and leaves subgroups out by default.                                   | forge doc                                  |
| `with_shared=false`, `archived=false` and listing by numeric id are accepted.                                               | forge call                                 |
| The `simple` form drops `archived` and the fork field and keeps `namespace`.                                                | forge call                                 |
| GraphQL's group listing refuses a `withShared` argument, and its nodes carry `archived`, `isForked` and the namespace path. | forge call                                 |
| Keyset paging with `order_by=id` answers for a group's projects.                                                            | forge call                                 |
| gitlab.com Free: every answer carried a limit of 100 a minute, and GraphQL calls counted in the same bucket.                | forge call                                 |
| A Developer may create a project in a group by default; the test group's setting read `developer`.                          | forge doc; forge call                      |
| An old path redirects after a transfer for as long as the path is not claimed.                                              | forge doc                                  |
| GitHub: an installation token may call the installation's and the organisation's repository listings, 100 a page.           | forge doc                                  |
| Everything in section 3, except the row on the operator making no forge call, which is taken from the scale design.         | code                                       |

The live calls were made against a group that has no subgroup, no shared project, no archived
project and no fork, with an Owner's personal token. They show the call, its paging, its headers
and its cost. They show nothing about a Developer-role group access token, or about how shared,
archived, forked and subgroup projects appear in a real listing.

Not verified:

| Fact                                                                                                                                                         | Why not                                                                      |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| A Developer-role group access token with `read_api` lists its group and subgroups.                                                                           | Needs a paid plan or a self-managed instance, and a write.                   |
| How shared, archived, forked and subgroup projects appear in a listing.                                                                                      | The test group has none of them.                                             |
| How long after a create, transfer or rename the listing shows the change.                                                                                    | Needs a write.                                                               |
| What the old path answers after a transfer, as seen through the broker, for the API and for git.                                                             | Needs a write.                                                               |
| Whether a group's id survives a rename, and what a deleted and re-created group under one path returns.                                                      | Needs a write.                                                               |
| The wall time of a listing of 2,000 projects.                                                                                                                | The test group has 51.                                                       |
| A self-managed GitLab at the oldest supported version: the listing call, its page limit, keyset paging, and the shipped default for who may create projects. | No self-managed instance was available.                                      |
| GitHub: a live listing with a token minted for one repository and with an unrestricted one; whether the token minter accepts a policy for an organisation.   | No GitHub call was in scope; the minter's source was not read.               |
| Bitbucket Cloud's workspace listing and its page size; Bitbucket Data Center; Gitea on a real instance.                                                      | Read from documentation at most, and Bitbucket's only from a search summary. |
| The size and time of a 2,000-entry answer on the broker's new route, and the reconcile of a full replacement.                                                | The route does not exist.                                                    |
| How many Events the operator's recorder delivers for one object in one reconcile.                                                                            | Not read.                                                                    |
| The NetworkPolicy that admits the operator to the broker's listener.                                                                                         | The object was not read; the listener's code comment was.                    |
| The kubelet's delay in refreshing the mounted ConfigMap in the broker's pod.                                                                                 | Not measured.                                                                |

## 15. Open questions

### 15.1 Work in progress on a removed repository

**Open.** The decision fixes that the repository comes off the list at the next refresh and that
open merge requests are not closed. It does not fix what happens to work the agent had under way
there: a task that is running, a card waiting for an answer, a branch pushed and not yet proposed,
an issue the agent claimed.

| Option          | What happens                                                                                                                                                                              | For                                                                                           | Against                                                                                                                                                           |
| --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A. Nothing more | The broker refuses the next call on the repository as not registered. A running task fails at that call with the refusal. Cards and claims stay as they are.                              | No new code. Access ends exactly when the list says.                                          | A person sees a failed task with a refusal and no explanation. A claimed issue stays claimed on the forge.                                                        |
| B. Explain      | As A, and the refusal for a repository that was a generated entry until recently says so: "this repository left the group `payments` at 15:03". The agent's task ends with that text.     | A person learns why. Small: the operator records recent removals where the broker reads them. | The agent still leaves its claims and branches behind.                                                                                                            |
| C. Wind down    | A removed repository is kept for one more interval in a state where the agent may finish: comment on its open merge requests, release its claims. No new work starts. Then it is refused. | Nothing is left dangling on the forge.                                                        | Access lasts one interval longer than the decision says. A new state between "managed" and "not managed" in the broker's gate, which every write gate must learn. |
| D. Notify only  | As A, and one chat notice for each refresh that removed repositories with open work, naming them.                                                                                         | The team knows what to pick up by hand.                                                       | Needs the operator or the broker to know which repositories had open work.                                                                                        |

Options B and D can be combined. Option C conflicts with the decided "next refresh" unless the
owner accepts the extra interval.

### 15.2 How "refresh now" is carried out

Proposed, owner to confirm: the direct option of section 6.4, within one minute. The alternative
is the 5-minute timer. The direct option adds a bearer-authenticated route that causes forge
calls and needs a limit on how often it runs.

### 15.3 Readers the size estimate missed

That decision list estimated the chosen approach at 14 to 20 working days [estimate; no test
settles it]. Its list of code to change named one reader of the lists, `gitops_workspace.py`. Two
more read `managed_repos` and `context_repos` without going through it: the Go package
`a2a/memory`, and the operator's copy of four named keys into the profile namespace
(`profileGitopsStateKeys`). With "new keys only" (decision 15) each must learn the generated
keys. The estimate is therefore more likely low than high. By how much was not measured, and
callers were not traced beyond the files section 7 names. The owner should weigh decision 15
with that cost in view.

### 15.4 A hand-typed entry added while the install is full

The decision says what is applied is never truncated. When hand-typed and generated entries
together are at 2,000 and the administrator adds a hand-typed entry, one of two things gives way.
Proposed: the hand-typed entry is the one that waits, shown under the same warning, because the
generated entries are applied and the rule protects what is applied. The other reading is that an
administrator's explicit line should always win, and the newest generated entry gives way. A hand-typed entry for a repository that already has a generated entry is not this case: it
replaces the generated entry one for one, the count does not change, and it always fits. The limit work of this epic also bounds the hand-typed list itself, and the two limits need one
statement of which is checked first.

### 15.5 Whether entries are kept when a group's identity changes

Decision 6 proposes to keep the applied entries and stop refreshing. The other choice is to
remove them at once, on the argument that a path that now means another group should lose its
access first and be asked about second.

### 15.6 Facts and numbers the build settles

- Every row of section 14's second table that a live test can reach.
- Whether a rename of a group changes its id. If it does, decision 6 needs a rule for renames.
- The bounds of the new list and of `exclude`, from the API server's cost limit.
- A ceiling on the pages of one listing, for a group far larger than its cap, and what the line
  shows past it. A listing cut at a ceiling is partial and cannot be used for removals.
- The number of pending names in status, and what the `pending_repos` key holds when names do not
  fit.
- How many Events one reconcile can deliver, and whether additions past that number are folded
  into one Event with a count.
- The on-request limit of "refresh now", and the two-interval figure before a held listing warns.
- Whether the scheduled listing is priority 3 or priority 2 of the budget, from a measurement of
  how often it runs on a forge that reports no quota (section 9.2).
- What the operator does when the names of a waiting removal do not fit the ConfigMap.
- Whether forks inside the group are taken, and whether archived repositories are dropped or kept
  as `context`.

### 15.7 The other forges

GitHub follows the work on a minter policy for an organisation: it needs a token that can list
the organisation's repositories, which a token minted for one repository cannot be assumed to do
[not verified], and its policy ConfigMap bounds how many repositories fit. Gitea lists an
organisation at 50 a page by default, so a listing of 2,000 is 40 calls and 80 an hour at 30
minutes [estimate]. Bitbucket Cloud lists a workspace and can filter by project key; Bitbucket
Data Center was not looked at. Each is a provider's own listing method behind the same broker job
and the same rules of section 6, and none is in the first release (decision 2).
