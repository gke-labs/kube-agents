# Why a GitHub Token Request Failed

- **Author:** @Fuxiao-Gao
- **Date:** 2026-12-15
- **Status:** proposal for decision. Part of #7522 (epic #6342). No row of [§3](#3-the-proposal) is decided. Rows 1 to 3 are built in the operator, with the defaults that [§8](#8-what-is-built) names.
- **Companions:** [`credential-isolation-design.md`](../credential-isolation-design.md#logging), "Logging", the rule for the output of the refresh helper; the site page [`token-minter.md`](../site/src/content/docs/deploy/token-minter.md), the setup of the token minter.

## 1. Purpose and scope

When the agent gets no GitHub token for a repository, a person cannot see the cause. The cause is in one log line of the credential broker. The answer that reaches the agent has the same text for each cause. Before the build that [§8](#8-what-is-built) names, no condition in the table of conditions of the `PlatformAgent` (`condition_docs.go`) named the two setup faults that an install made with Helm alone meets first: the token minter is off, and a repository in another organization has no minter policy.

The issue asks for three things. An operator sees, with no read of a pod log, that a repository that the agent writes to gets no write token, and why, for these two causes. A person who gets a failed pull request can tell a fault of the token path from a fault of the repository, from the answer alone, and nothing of the helper's output crosses into the sandbox. A docs page lists each text of a failed pull request path.

This design proposes three parts: a condition on the `PlatformAgent` for these two causes, a reason from a closed list in the broker's answer, and one part of a site page that lists each text of a failed pull request path. The text itself builds nothing. Rows 1 to 3 are built since ([§8](#8-what-is-built)). The other code, its tests and the site page follow after the review of this text. Each row of §3 is a proposal, and each one names the area of [`ownership.md`](../ownership.md) that owns the code.

Beside one link from the credential isolation design, and the name of one function in the paragraph above that link, it edits no other text.

Out of scope:

- Repositories in more than one GitHub organization. The condition reports such a repository (row 3). Nothing here makes it work.
- A change of the token minter itself.
- A GitHub Enterprise Server host. Its write token has another credential strategy (`MintedWriteCredential`, which `agents/platform/scripts/providers/github/forge.py` picks for such a host), and this design does not change it.
- Other forges. The minter issues GitHub App tokens only.

## 2. What exists today

Facts of `main` at `baa3396ff`. Each was read in the code or in the text that is named. Nothing was run.

### The path of a token request

- A version-control verb from the sandbox reaches the broker. `Binding.ensure` (`agents/platform/scripts/vcs_broker.py`) makes the credential current once for each request. On github.com the credential is a `BrokeredCredential`, and its `ensure` calls the broker's refresh.
- `refresh_forge_credential` (`agents/platform/scripts/credential_proxy.py`) refuses a repository that the install does not manage before it starts a helper. For a managed repository it runs the helper `github_token_refresh.py` as a child process. The helper asks the token minter for a token.
- A second door to the same refresh is the route `POST /v1/forge/refresh` (`_handle_forge_refresh`).

### Where the cause is

- A refresh that fails ends the helper with exit code 1. The last line of its stderr, `FATAL: Failed to refresh git credentials: <text>`, has the cause as free text. Three of these texts: `Failed to connect to Minty at <URL>: <error>`, `Minty returned error (HTTP <code>): <body>`, and `Failed to retrieve Google OIDC token via gcloud after <seconds>s: <failures>`.
- `_run_forge_helper` writes the broker's log line `github credential refresh exited 1: <detail>`. The detail is the last 1000 characters of the helper's stderr, redacted first. It then raises one text for each cause: `credential refresh failed`, or `credential refresh timed out` for a timeout.
- So no layer above the helper passes the cause on: the broker logs it and raises a fixed text.

### One cause, three texts

| Caller                   | What it gets                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /v1/forge/refresh` | HTTP 502 with `"error": "credential refresh failed"` and `"code": "FORGE_TOKEN_REFRESH_FAILED"`.                                                                                                                                                                                                                                                                                                               |
| A version-control verb   | `BrokeredCredential.ensure` (`providers/credentials.py`) logs the failure and does not raise: "The broker may already hold a valid token, in which case the verb about to run succeeds and a refusal would have been the only thing that failed." The verb then answers with what the forge or `git` says. With no answer that the broker recognises, the code is `FORGE_CALL_FAILED` (`providers/errors.py`). |
| `gitops_preflight.py`    | Its probe is a version-control verb. The codes `FORGE_UNAUTHENTICATED`, `FORGE_FORBIDDEN` and `FORGE_NOT_FOUND` give the line `REPO_UNREACHABLE: <repo>: the broker could not read it (...)`. Each other code but `REPOSITORY_NOT_MANAGED` gives `BROKER_UNAVAILABLE: the broker, the forge or this sandbox could not answer for <repo> (...)`.                                                                |

### What the sandbox prints of an answer

Read at `accf789be`. Two clients in the sandbox read the broker's answer, and each prints only the fields that it names.

- A version-control verb: `_call` (`agents/platform/scripts/vcs_client.py`) builds the error of a failed verb from six fields of the answer: `error`, `code`, `detail`, `revision`, `entries` and `ceiling`. `VcsError.as_json` gives the first four, and the command of the version-control skill prints them.
- The refresh route: in the sandbox, `refresh_git_credentials` (`github_token_refresh.py`) calls the route. `_http_error_detail` reads only `error` from the answer, and the client raises `Credential sidecar failed to refresh GitHub auth: HTTP <status>: <error>`. Its `main` writes that text to the stderr of the client, in the line `FATAL: Failed to refresh git credentials: <text>`.

So a new field of an answer reaches neither print.

### The rule for the helper's output

The comment in `_handle_forge_refresh`: "The helper's own stderr is the only place the refusal exists, and `refresh_forge_credential` has already logged it redacted. It must not travel in the response, which crosses back into the sandbox -- the reason code is what the caller acts on."

Two unit tests in `agents/platform/scripts/test_credential_proxy_executor.py` hold it: `test_logs_broker_refusal_but_keeps_it_out_of_what_it_raises` and `test_a_failure_answers_a_reason_code_and_no_detail`.

### The operator

- The minter is a part of the chart: `githubMinter.enabled` in `charts/kube-agents/values.yaml`, with the default `false`. The operator learns of it from one read of the ConfigMap `github-token-minter-config`.
- `syncGithubTokenMinterConfigMap` (`k8s-operator/internal/controller/platformagent_controller.go`) returns with no log line when that ConfigMap is absent, has no data or has no `default.yaml`.
- For a repository in another organization, `minterBareRepos` writes one Info line, "skipping cross-org repository in minter policy sync; minter is scoped to primary org", and gives it no policy. `minterHeldEntries`, which the status uses, calls the same function with a logger that discards.
- `Degraded` with the reason `MinterPruningHeld` reports entries of the lists that the sync cannot read. It names at most three, by list and index, "never by value: a hand-written clone URL can carry a credential, and the names reach the operator's log and the CR's status".
- After `baa3396ff`, `main` got two reports on the size of the ConfigMap `github-token-minter-config` (read at `accf789be`). The condition type `MinterPolicyNearLimit` is present while the ConfigMap is past 75% of an API server limit. The `Degraded` reason `MinterPolicyOverLimit` reports that repositories get no policy past a limit; its message has counts and sizes and names no repository. Neither reports the two faults of §1.
- `ForgeConnected` (`usage_forge_connection.go`) comes from the broker's readings sweep. Its documented meaning gives the reason `Unauthorized` as "the forge refused the credential, or none could be had". It also says: "It names no repository, and the broker's log does." Its hint names the forge's credential and the GitHub App installation, and not the minter. It is removed while the sweep is off.

### The docs

- The site page for the minter says, for an install with Helm alone: "the minter is off by default", and "`helm install` without `--wait` shows no error: the minter does not become Ready, or each token request fails" ([Path 3](../site/src/content/docs/deploy/token-minter.md#path-3-helm-with-no-installer)).
- A search of `docs/site` and `INSTALL.md` for `FORGE_CALL_FAILED`, `BROKER_UNAVAILABLE`, `FORGE_TOKEN_REFRESH_FAILED`, "credential refresh failed" and "Failed to connect to Minty" gives no line.
- The nearest form of such a list is "Other answers" in the site page `install/gitlab.md`: three codes, each with its cause.

## 3. The proposal

Each row is open. "Area" is the row of `ownership.md` that owns the code.

| #   | Point                                        | Proposal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | Other ways, and why they are not the proposal                                                                                                                                                                                                                                                           | Area                                                                                                                          |
| --- | -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| 1   | Where the two setup causes show              | A condition type of its own, `WriteTokenUnavailable`. It is `True` only in that state and removed otherwise, as `DataVolumeNotExpanded` and `MinterPolicyNearLimit` are. Both status writers carry it. It does not change `Ready` or the phase.                                                                                                                                                                                                                                                                                                                                                                                                                                              | A reason on `Degraded`: one reason shows at a time, by rank, so this one can hide another or hide behind it. More reasons on `ForgeConnected`: that condition comes from the broker's sweep and is removed with the sweep off; these two causes need no call to a forge.                                | Operator and install                                                                                                          |
| 2   | "The token minter is off"                    | The reason `MinterNotInstalled`, when the lists hold a github.com repository that the agent writes to, and the ConfigMap `github-token-minter-config` is absent or has no `default.yaml`. This is the test that the policy sync makes today. The message says what the operator read and names the site page.                                                                                                                                                                                                                                                                                                                                                                                | A read of the minter Deployment: it is a new read for the operator. A minter that is installed and not ready shows through rows 4 and 5.                                                                                                                                                                | Operator and install                                                                                                          |
| 3   | "The repository has no minter policy"        | The reason `RepositoryWithoutPolicy`, when the ConfigMap is there and a repository of `managed_repos` that the sync can read gets no policy. The message names the repository as `owner/repo` and the cause, such as "in another organization than `<primary>`". It names at most three and then a count, as `MinterPruningHeld` does. An entry that the sync cannot read is not counted; `MinterPruningHeld` reports it while the sync runs and the operator has a policy that it could prune. A repository that gets no policy because the ConfigMap is past a size limit stays with `MinterPolicyOverLimit` (question 7 of §6).                                                           | Names by list and index for each entry: a person must then open the ConfigMap to find the repository. Question 1 of §6.                                                                                                                                                                                 | Operator and install                                                                                                          |
| 4   | How the broker learns the class of a failure | The helper ends with a different exit code for each class. The broker maps the exit code to one value of a closed list: `no-identity` (the helper got no Google identity token), `minter-unreachable` (no HTTP answer from the minter), `minter-refused` (the minter answered with a 4xx status), `unknown`. The broker reads no text of the helper for the answer. A timeout, a 5xx answer after the helper's retries, and each exit code with no entry are `unknown`.                                                                                                                                                                                                                      | A match on the helper's stderr in the broker: the body of the minter is a part of that text, so a body can read as another class, and the broker depends on the helper's words. One text for each cause, as today: a person still cannot tell a fault of the token path from a fault of the repository. | Credential proxy; Agent blueprints (the helper)                                                                               |
| 5   | Where the reason shows                       | On the refresh route: a field `reason` beside `code`. On a version-control verb: `ensure` still does not raise. The binding keeps, for the request, that its refresh failed and the reason. When the verb then fails, its answer gets that fact and the reason beside the verb's own code. A verb that succeeds answers as today. The two sandbox clients ([§2](#what-the-sandbox-prints-of-an-answer)) pass on what this row adds to an answer, and no other new field; what they print today stays. For the refresh route, the print is the stderr line of the client in the sandbox, which is not the stderr of the helper that the broker starts: one more place where the reason shows. | The verb stops at the failed refresh: it then also stops a verb that works on the token that the broker holds, which is the reason that the code gives for "logged and not raised".                                                                                                                     | Credential proxy; Forge abstraction (the version-control broker and `providers/`); Agent blueprints (the two sandbox clients) |
| 6   | The docs part                                | One part "Why the agent cannot open a pull request" in the site page `deploy/token-minter.md`: a table of each text, where it shows, and what it points to, in the form of "Other answers" in `install/gitlab.md`. It names the condition of rows 1 to 3, the reasons of row 4, and the `Degraded` reason `MinterPolicyOverLimit`, with which a repository also gets no token.                                                                                                                                                                                                                                                                                                               | A page of its own: the texts are few, and the minter page already owns the setup that most of them point to.                                                                                                                                                                                            | Documentation                                                                                                                 |

## 4. What crosses into the sandbox

Today a code and a fixed text cross. With rows 4 and 5, one value of a closed list of four crosses too.

These do not cross: the stderr and stdout of the helper, the status and the body of the minter, the URL of the minter, the text of an identity failure, and the text of an exception. They stay in the broker's log line, as today.

In the proposal, the broker gives a reason only for a failure of the helper. The check that the install manages the repository runs before the helper today. So a caller would learn nothing about a repository that the install does not manage.

The condition holds no URL, no token and no text of the helper. The operator computes it from the lists and from one ConfigMap.

## 5. The orders of events

1. An install with Helm alone, the minter off, one repository with the role `gitops`. The operator sets `WriteTokenUnavailable` with `MinterNotInstalled` in its first pass. The helper gets the Google identity token first and calls the minter after that. With an identity for the broker in place, a token request ends with no connection to the minter, and the reason is `minter-unreachable`. With no identity, the helper stops one step earlier, and the reason is `no-identity`.
2. The minter is installed later. The condition goes at the next pass that reads the ConfigMap (question 3 of §6).
3. The minter is on, and a repository of another organization is added. The condition has `RepositoryWithoutPolicy` and names the repository. For a verb on it, the refresh fails. This text did not read which status the minter gives for a repository with no policy; with a 4xx status the reason is `minter-refused`. The verb then runs on a token, if the broker holds one. Whatever code the forge gives, the answer also says that the refresh of this request failed, and why.
4. The minter is installed and not ready, or it refuses for a cause that the operator cannot read. This design gives no condition for it. The reason of row 4 shows in the answer, and `ForgeConnected` reports as today.
5. The refresh works and the forge refuses the write. The answer has no reason: the fault is with the repository itself. This is how a person tells the two apart.
6. Two callers wait for one refresh. The broker hands a failure to a caller that queued before it (the failure memo in `_refresh_under_lock`), so the reason travels with that failure and both callers get the same value. The memo does not keep a timeout.
7. A refresh fails and the verb succeeds on a token that the broker holds. The answer is as today, and the log line is as today.

## 6. Open questions

1. For a security approver (`OWNERS_ALIASES`): can the condition name a repository as `owner/repo`? The status is readable by each person who can read the `PlatformAgent`. The rule of today, by list and index, is for an entry that the sync cannot parse. Row 3 names only entries that it parsed.
2. For a security approver: are the four values of row 4 acceptable in an answer that a model reads? They say which step of the token path failed for a managed repository.
3. For the operator's owner: does a pass start when the minter ConfigMap appears or changes? This text did not read the watches of the controller.
4. For the owners of the broker and of the forge layer: the name and the form of the fields of row 5, and whether the read mint and the sweep mint, which use the same helper, get the reason too, and whether a 5xx answer of the minter gets a value of its own.
5. For a security approver: does the rule "nothing of the helper's output crosses" also get a row in `tests/conformance/`, beside the two unit tests of §2? `AGENTS.md` puts security and permissions invariants there.
6. Is the field of row 5 enough for a person to tell the two faults apart from the answer alone, or do the line of `gitops_preflight.py` and the text of the version-control skill change too? Such a change is wording that a model reads, and the eval rule decides its case.
7. For the operator's owner: row 3 leaves a repository that the size limit keeps out of the ConfigMap to `MinterPolicyOverLimit`, so that one state has one report. Is that the right border? And the one cause that row 3 then names is "in another organization": #9853 proposes minter policies for each organization, and #9856 holds the minter to the policies that the operator renders. Does row 3 keep a cause if policies exist for each organization?

## 7. Tests that the code step owes

- The operator: a test for each reason of rows 2 and 3, and for the pass that removes the condition; a row in `condition_docs.go`, which `TestEveryWrittenConditionIsDocumented` asks for; the generated table of the CRD page.
- The broker: for each exit code its value, and `unknown` for a code with no entry; a marker text in the helper's stderr that is in the log and in no answer, for the refresh route and for a failed verb. This extends the two tests of §2.
- The helper: each class of failure ends with its exit code.
- The sandbox clients: the print of a failed verb and the line of a failed refresh have what row 5 adds to the answer; a new field of the answer that no row names is in neither print; the fields that the clients print today, and an answer with no reason, print as today.

## 8. What is built

Rows 1 to 3 are built in the operator (`k8s-operator/internal/controller/platformagent_write_token_condition.go`), with the operator tests, the row of `condition_docs.go` and the generated table that §7 names. The rows are still proposals: the owner of the area decides them. Where a row or a question of §6 left a choice open, the build takes a default, and each default is here.

- Row 1: the condition type `WriteTokenUnavailable`, on both status writers. A pass that cannot tell leaves the condition as it stands. These are a failed read of a ConfigMap, and the three states in which the policy sync stops: one of the three repository lists does not parse, the git integration does not resolve, or validation refuses what the organization is read from. A validation error that does not stop the sync does not stop the condition.
- Row 2: `MinterNotInstalled` reads the ConfigMap `github-token-minter-config` and no pod. A minter that runs with a ConfigMap of another name reads as not installed; the chart and the kustomize copy of the minter both use this name. An install whose GitHub host is a GitHub Enterprise Server gets no condition.
- Row 3, and question 1: `RepositoryWithoutPolicy` names an entry by list and index (`managed_repos[2]`), with its cause, and not as `owner/repo`. This is narrower than the row. The name of the repository waits for the answer to question 1.
- Both messages count the entries of the list, not the repositories: one repository in two spellings is two entries.
- Row 3 has two causes, because the policy sync gives no policy for both: a repository in another organization than the primary one, and a repository with the name `default`, whose policy key would be the base template `default.yaml`.
- A project repository is not counted, by the rule of the policy sync: a managed entry whose name is in `project_repos`, read with the primary organization, gets the read policy of a project repository.
- Question 3: no new watch. The condition follows a change of the minter ConfigMap at the next pass of the operator, and the `MinterNotInstalled` message says so.
- Question 7: the border is as row 3 has it. An entry that the sync cannot read is not counted, and `MinterPruningHeld` reports such an entry while the sync runs and the operator has a policy that it could prune. A repository that a size limit keeps out stays with `MinterPolicyOverLimit`.
