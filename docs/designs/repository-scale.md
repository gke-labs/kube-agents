# Repositories at Scale: a Higher Limit and One Forge-Call Budget

**Status:** proposed 2026-12-09. Issue: gke-labs/kube-agents#6363. Section 5's budget, section
6.4's shared listing and section 7's incident pull request count are built, each less the parts
section 15 lists, and so are the issue poll's
walk and its one listing on the per-repository path (sections 7 and 6.3), the batch verb of section
6.1 with section 6.6's per-repository answers, which the issue poll calls (section 6.8) and no
other job yet, the shared listing's refresh on GitLab's combined request (section 6.7),
the lag and listing-age series of section 9, the web console of section 8, as section 8.1
describes it, the pinned-bases file of section 4, the two warnings on the assumed figure
(section 5, "When the assumed figure is wrong"), and the limit, which section 17 records as built
at 2,000 where sections 1 to 16 say 800; nothing else in this document is. It extends
section 6 of [`version-control-support.md`](version-control-support.md), which
owns the `forges` and `repositories` lists, and it changes five statements of
[`proposal-outcome-readings.md`](proposal-outcome-readings.md), listed in section 6.4.

## Summary

| Decision              | What changes                                                                                                                                                                                                                                                                                                                     | Section |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| The limit             | `spec.integration.repositories` accepts 2,000 entries instead of 64. Sections 1 to 16 were written for 800; section 17 says what changed.                                                                                                                                                                                        | 4, 17   |
| One budget            | The credential broker counts every forge API call the agent's jobs make against the forge's rate limit, spreads what is left over the window, and makes less important jobs wait first.                                                                                                                                          | 5       |
| Fewer calls           | One request covers many repositories on GitLab; unchanged listings are free on GitHub, if section 6.2 holds with minted tokens; on the per-repository path the poll makes one issue call instead of two; two jobs share one listing of open proposals, and the readings sweep lists a repository only when that listing changed. | 6       |
| Each job              | The issue poll, the conversation sweep, the readings sweep, the incident pull request count, the runbook lookup, the fleet audit's declared-intent search and the preflight printout each change as section 7 says.                                                                                                              | 7       |
| Web console           | The repository page takes 800 entries, with search and pages.                                                                                                                                                                                                                                                                    | 8       |
| What an operator sees | Metrics and log lines for calls, quota and lag, and a docs table of expected speed.                                                                                                                                                                                                                                              | 9, 10   |
| Order                 | This document, then four build steps in several pull requests; the limit rises in the last.                                                                                                                                                                                                                                      | 13      |

Terms used throughout:

| Term                | Meaning here                                                                                                                                       |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Forge               | The server that hosts the repositories: GitHub, GitLab, Gitea, Bitbucket.                                                                          |
| Broker              | The credential broker (`credential_proxy.py`), the one component that holds the forge credential and makes the forge calls of the agent's jobs.    |
| Quota               | The number of calls a forge allows one credential in a period: its rate limit.                                                                     |
| Job                 | A piece of the install that calls the forge on a timer or on an event, such as the issue poll.                                                     |
| Walking the list    | Doing something once for each declared repository, in a fixed order.                                                                               |
| Lag                 | For a job that walks the list, the longest time between two visits to the same repository.                                                         |
| Proposal            | A pull request or merge request, in the forge-neutral vocabulary of the version control design. Job names keep "pull request" where the code does. |
| Budget              | The broker's count of forge calls against the quota (section 5). The forge's own limit is always called the quota.                                 |
| Window              | The period over which a forge counts a quota: an hour on GitHub; an hour and, separately, a minute on gitlab.com.                                  |
| Tick                | One run of the agent's 10-minute cron.                                                                                                             |
| Held                | A call the broker does not send to the forge yet, because the budget says it must wait. The caller is told when to try again.                      |
| Per-repository path | A job reaching the forge with one call per repository, where no combined request is used: Gitea, Bitbucket, and GitHub in this design.             |

## 1. Intent

An install declares the repositories its agent works with in `spec.integration.repositories`. The
list is capped at 64 entries. Installs that manage several hundred repositories hit that cap on
their first apply and patch the CRD by hand, and the patch is lost at every upgrade.

Raising the number is one line. What the number hides is that the jobs in section 3 walk the list
one repository at a time, each on its own timer, each calling the forge, and all of them spend the
same forge rate limit without knowing about each other. At 64 repositories that fits. At 800 it does
not: the jobs that run on a timer ask for several times more calls than a common forge quota allows,
single runs take longer than the timer that starts them, and the calls a person is waiting on (an
incident's pull request, a runbook lookup) are refused because a background job spent the quota
first.

The decision this document records has three parts. The limit goes to 800. Every forge API call the
agent's jobs make is counted against one budget in the credential broker, which spreads the calls
over the forge's window and makes less important jobs wait first. And the jobs ask for less: one
request covers many repositories where the forge can answer that way, and jobs that need the same
listing share one copy of it. With those, the agent at 800 repositories is expected to notice new
issues as quickly as today on GitLab, and on GitHub if section 6.2 holds, and to run slower by a
stated, visible amount on a forge on the per-repository path with a small rate limit. Two things get
later on every forge: a comment on one of the install's proposals is seen up to 10 minutes later
than today (section 7), and the dashboard numbers of section 6.4 get older.

## 2. Goals, non-goals, anti-goals

Goals:

- An install can declare up to 800 repositories, in any mix of roles, without patching the CRD.
- It works for any install: no step depends on the token being granted for a whole group or
  organisation, or on a particular forge plan.
- A call a person or an incident is waiting on is not refused because a background job used the
  quota. Section 7 names the one exception, after a broker restart at a low quota.
- When the forge's rate limit is what sets the agent's speed, an operator can see that, and how far
  behind each job is.
- Nothing is skipped when a job is held or runs out of time. It continues where it stopped.

Non-goals:

- More than 800. Section 4 names the size limit that sits just above it.
- A group or prefix allow-list in place of a list of repositories. The issue raises it; section 14
  says why it is not in this design.
- Faster background jobs on a forge on the per-repository path. They get the
  general savings of section 6 and the budget, and their speed follows the server's rate limit.

Anti-goals:

- A second copy of forge state that the agent decides from and that can drift, such as a local
  count of open pull requests kept by adding and never reconciling.
- Spreading load across several credentials to get past a forge's rate limit.

## 3. What happens today

### The jobs that walk the list

Read from the code on `main` on 2026-12-09. The third column is the forge calls one run makes for
one quiet repository. A dash means the cell is not a count of API calls per repository, and says
what bounds the job instead. "Managed" below includes the one `gitops` entry. A context repository
is read by the runbook lookup, the memory scan and the fleet audit's declared-intent search.

| Job                                                                             | Trigger                                                            | Forge calls per repository per run                                                                                         | Where                                                                                                 |
| ------------------------------------------------------------------------------- | ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Issue poll                                                                      | the agent's cron, every 10 minutes                                 | 2 (in-progress issues, open issues)                                                                                        | `skills/github-issue-resolver/scripts/resolver.py` (`poll`), started by `scripts/github_scan_gate.py` |
| Pull request conversation sweep                                                 | the same cron run as the issue poll, every 10 minutes              | 1 listing, plus an identity lookup once per repository per tick                                                            | `scripts/github_scan_gate.py`                                                                         |
| Readings sweep, listing (step 1)                                                | the broker's timer, every 240 seconds                              | 1 or more; on GitHub a search call                                                                                         | `scripts/vcs_readings.py`                                                                             |
| Readings sweep, details (step 2)                                                | the same broker timer, every 240 seconds                           | - (per proposal; 1,000 calls an hour at most)                                                                              | `scripts/vcs_readings.py`                                                                             |
| Memory repository scan                                                          | the same cron run as the issue poll, every 10 minutes              | - (3 repositories a tick, skipping unchanged revisions; the same sweep backfills proposal history for 1 repository a tick) | `scripts/github_scan_gate.py`                                                                         |
| Runbook lookup                                                                  | each lookup                                                        | - (2 or more snapshots per repository, each a git fetch, not an API call)                                                  | `scripts/runbook_lookup.py`                                                                           |
| Fleet audit, declared-intent search                                             | each audit run that has declarable checks                          | - (2 or more snapshots for each context repository, each a git fetch, not an API call)                                     | `skills/fleet-audit/scripts/audit_report.py`                                                          |
| Incident pull request count                                                     | each incident, when the install sets `incidentMaxOpenPullRequests` | 1 or more                                                                                                                  | `scripts/session_kv_server.py`                                                                        |
| `pr-conversation` and the API deprecation scan, run without naming a repository | on demand                                                          | 1                                                                                                                          | their skill scripts                                                                                   |

All paths are under `agents/platform/`. Two more consumers do not call the forge per repository but
grow with the list: `gitops_preflight.py` prints the whole list into the model's context, and the
web console is given the whole list in one environment variable at start and reads it from the
PlatformAgent afterwards.

### What the jobs add up to

At 800 managed repositories, with every job at its own timer:

- the issue poll asks for 9,600 calls an hour, the conversation sweep 4,800 to 9,600, and the
  readings listing up to 12,000. On GitHub that listing is a search call, which has a quota of its
  own (30 a minute) and which the sweep paces at 25 a minute, so there it is 1,500 an hour at most
  and spends none of the REST quota;
- one incident count costs 800 calls or more, and one runbook lookup takes 1,600 snapshots or more.
  A fleet audit's declared-intent search takes two or more for each context repository. A snapshot
  is a git fetch: the forge does not count it against the API quota, and it is what makes a lookup
  slow;
- one run of the issue poll over the whole list takes 21 to 37 minutes with calls made one after
  another, against a 10-minute timer, which is why the poll now walks the list in runs of 8 minutes
  at most (section 7). One listing call was measured at 0.8 to 1.4 seconds (median, public projects
  on github.com and gitlab.com, 2026-12-09), with one stall of 30 seconds.

One repository therefore costs 33 to 39 calls an hour from the timer jobs alone: 12 from the
issue poll, 6 to 12 from the conversation sweep, 15 from the readings listing. On GitHub the 15
are search calls, so the REST quota carries 18 to 24. An install at today's limit of 64 spends
about 2,100 to 2,500 an hour, of which 1,150 to 1,550 are REST calls on GitHub.

### The quota those calls share

- GitHub counts calls per App installation, so every repository of one organisation shares one
  quota. Its documentation gives an installation 5,000 calls an hour at least, 50 more for each
  repository once it has more than 20, and 12,500 at most; an installation on a GitHub Enterprise
  Cloud organisation has 15,000. An installation with 800 repositories therefore has 12,500 or
  15,000. Searches have their own limit of 30 a minute. The readings sweep is written against
  the 5,000 (`vcs_readings.py`, the comment on `VCS_READINGS_DETAIL_CALLS_PER_HOUR`).
- gitlab.com documents three limits per user, and the lowest applies: a sustained limit of 5,000
  calls an hour on the Free plan (15,000 and 25,000 are announced for Premium and Ultimate and
  not yet in effect); a burst limit of 100 API calls a minute on the Free plan; and a current
  limit of 2,000 API calls a minute. A self-managed GitLab has no limit on authenticated API
  calls unless its administrator sets one.
- On every forge but GitHub the code treats the host as one quota (`providers/base.py`,
  `quota_scope`).

Sources for the figures above and for sections 6.1 and 6.2, read on 2026-12-09:

- GitHub, [rate limits for the REST API](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
  (installation limits) and [search](https://docs.github.com/en/rest/search/search) (30 a
  minute);
- GitHub, [best practices for using the REST API](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)
  (an authorized conditional request answered "not modified" does not count);
- GitLab, [GitLab.com rate limits](https://docs.gitlab.com/user/gitlab_com/rate_limits/) and
  [user and IP rate limits](https://docs.gitlab.com/administration/settings/user_and_ip_rate_limits/)
  (self-managed defaults);
- GitLab, [GraphQL API limits](https://docs.gitlab.com/api/graphql/) (query complexity of 250).

So on a 5,000-an-hour quota about 130 to 150 repositories run at today's timings, and 800 would
run five to six times slower if the jobs shared the quota evenly. On GitHub at 800 the REST calls
wanted are 14,400 to 19,200 an hour against 12,500. Most jobs do not share the quota today:

- the broker counts every call and keeps each quota's reading, but holds only the two jobs that
  name themselves, the shared listing's refresh and the issue poll (section 15); the readings sweep
  reads the quota the forge reports and pauses near a floor on its own;
- the conversation sweep and the issue poll, refused for rate limit on one repository, went on to
  the next, which was refused too, until each was changed: the poll's walk leaves the refused
  quota's repositories for a later run (section 7), and the sweep stops asking a quota at its first
  rate-limit refusal in a run (section 15, "What the conversation sweep does so far");
- the incident count, when it cannot finish in its 10 seconds, treats the install's limit as
  reached and opens no pull request (`TRIAGE_PR_UNCOUNTED_AT_LIMIT`).

## 4. The limit

`MaxItems` on `spec.integration.repositories` goes from 64 to 800, in
`k8s-operator/api/v1alpha1/common_types.go`, the generated CRDs, the chart's copy, and the site
pages that state the number (the generated field reference is regenerated, not edited). The rule
that at most one entry has role `gitops` stays. There is still one limit for the whole list and none
per role.

Two facts were measured against a real API server (envtest, 1.36.0, the schema-rules test):

- with `maxItems: 2000` the CRD is accepted;
- with `maxItems` removed it is refused: the estimated cost of a `baseBranch` rule exceeds the API
  server's cost limit 51.8 times over. The per-entry validation rules need a bound on the list, so
  the limit can be raised but not removed while those rules stay.

800 and not more, for now, because of one size limit just above it. On GitHub the operator writes
one token-minter policy per managed or context repository into one ConfigMap, about 1.08 KiB each
for a managed one and less for a context one, and a ConfigMap cannot pass 1 MiB. That is reached
near 950 managed repositories, and at 800 the ConfigMap is about 860 KiB. The figures depend on
name lengths, so they are estimates. Forges with a stored token have no minter and no such
object. The operator now spreads the minter's policies across nine ConfigMaps (#9647), which holds
about 10,000 repositories, so this limit no longer sits near 950; 800 stays the cap for the other
reasons here.

A second size limit sits in the web console and is removed by this design for the default setup. The
console is given the declared list as one environment variable, `GITOPS_REPOS`, and Linux refuses to
start a process with a single variable over 128 KiB. At about 105 bytes an entry plus its name, that
is reached near 1,000 entries, and sooner with long names.

At 800 entries the variable fits only while an entry averages under about 160 bytes (128 KiB
divided by 800). Admission accepts entries much longer than that (a `repository` may be 2,048
characters), so a list the API server accepts can still be too large for the variable, and the
console would then fail to start. The chart renders that variable
(`charts/kube-agents/templates/web-console.yaml`), and a template can only refuse.

A console that has a Kubernetes client, which is the default
(`webConsole.environment.enabled: true`), already reads the list from the PlatformAgent while it
runs, on each request for the list. This design has it take the list from there only, and the chart
stops rendering the variable for it. A console without a client (`webConsole.environment.enabled: false`) has no
other source, so the chart keeps the variable for that setup only, and refuses to render a list
too large for it with a message that names the setting.

The web console had two caps of 50 entries of its own, one on the list read from the variable and
one on a save. One constant of 2,000, `maxRepositoriesCount` in
`a2a/cmd/web-console/repositories.go`, has replaced both (section 8.1).

### The pinned bases reach the broker as a file

This part is built.

A third size limit sat in the credential broker. A `gitops` or `managed` entry may set `baseBranch`,
and the broker holds every proposal onto that repository to that branch and refuses a direct push
to it ([`version-control-support.md`](version-control-support.md)). The operator rendered all of
those bases into one environment variable of the broker, `CREDENTIAL_PROXY_PINNED_BASES`, as a
JSON array of `{"repository": "https://<host>/<path>", "branch": "<base>"}`. An entry is about 93
bytes, so the variable passed Linux's 128 KiB near 1,400 repositories that set a base, and sooner
with long names. Past it the broker's container does not start, and the install has no broker.
That is above the 800 of this section, and it is removed so that it is not the next limit met.

The operator now writes the same JSON array to a ConfigMap of its own,
`<agent>-credential-proxy-pinned-bases`, under the key `pinned-bases.json`. The PlatformAgent owns
it, so it is deleted with the PlatformAgent. It exists only while a base is set: when the last
base is removed the operator deletes it, after the broker's Deployment and the exec tier's have
both been applied without the mount, so a list never outlives its bases. While a base is set, the broker's pod, and each exec-tier pod,
mounts the key read-only at `/etc/credential-proxy/pinned-bases.json`, and
`CREDENTIAL_PROXY_PINNED_BASES_FILE` names that path. The format is unchanged so that one parser
reads both sources. An entry of another kind, such as a default for a group, can be added to the
array later: a broker that does not know it refuses the whole list, as it refuses any entry it
cannot read.

It is a ConfigMap of its own and not a key of the broker's policy ConfigMap. The list then has the
whole 1 MiB to itself, and a change of it does not move the policy hash that the gateway and
kube-proxy pods also carry.

The broker reads the file once, when it starts. A changed variable changed the pod template, so
the broker restarted on every changed base; a changed ConfigMap changes no pod template. The
operator therefore puts the SHA-256 of the list on the broker's pod template as the annotation
`kubeagents.x-k8s.io/pinned-bases-hash`, and a changed base restarts the broker's pods and the
exec tier's, whose template is a copy of the broker's, and no other pod, as before. The operator
applies the ConfigMap before either Deployment, and the mount is of one key
(`subPath`), which a running pod never sees change, so a broker keeps the list it started on.

The annotation restarts the pod, but it does not say which file the new pod is given. A node can
hand a starting pod the ConfigMap as it was before the change, and that pod would then run on the
old list under the new hash with nothing left to restart it. So the operator also renders the same
SHA-256 into the environment of both Deployments as `CREDENTIAL_PROXY_PINNED_BASES_SHA256`, and
the broker checks it when it starts: it hashes the bytes of the file and refuses to start when the
digest differs. The annotation and the variable are one value, the lowercase hexadecimal SHA-256
of exactly the bytes stored under `pinned-bases.json`, with no trailing newline. The digest covers
the file only, never the `CREDENTIAL_PROXY_PINNED_BASES` variable beside it; the broker that reads
the file is the one that checks, and a broker that reads the variable does not know the digest. A
test on each side hashes the same document to the same value, so the two cannot come to hash
different bytes unnoticed.

A broker that refuses this way exits, and its container restarts with the usual back-off. The
pod shows `CrashLoopBackOff` with the container's last state `Error`, and its Deployment counts
it as unavailable. The operator adds no event of its own. The broker's log names the file and the
first 12 characters of each digest, never the list. Each restart mounts the key again, so the pod
starts once the node serves the current ConfigMap. A node that never does keeps the pod from
starting: no broker runs on a list the operator did not render for it.

The same check has two more effects. A pod of the previous template that starts, or whose
container restarts, after the ConfigMap changed and before the rollout replaced it finds the new
file under its old digest and stays down until the rollout replaces it; if the operator wrote the
ConfigMap and then failed to apply a Deployment, that lasts until a reconcile succeeds. And a ConfigMap edited
by hand no longer matches: the next broker to start refuses it until the operator, which watches
the ConfigMap, writes its own list back.

The broker refuses to start, as it does on a variable that does not parse, when the file it is
given is missing, unreadable, empty, not the JSON array, an array of no entry, holds an entry it
refuses, or does not hash to the digest it is given. A digest that is not 64 lowercase
hexadecimal characters, or one with no file named, is refused too. It never
falls back from a named file to the variable or to "no base". The volume is not optional, so a pod
whose ConfigMap or key is missing does not start either. The operator names a file only while a
base is set; with none, the broker gets no mount, no file variable and no digest, and pins
nothing, as before. `spec.deployment.env` can set none of the three variables.

The upgrade keeps the variable for one release, because the operator and the broker image can be
at different versions for a time:

| Operator | Broker image | Short list (64 KiB or less)                                                    | Longer list                                                                                                      |
| -------- | ------------ | ------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| old      | old          | The variable, as before.                                                       | The variable, as before; past 128 KiB the broker does not start.                                                 |
| old      | new          | The broker is given no file and reads the variable.                            | The same, with the same 128 KiB limit: the old operator renders only the variable.                               |
| new      | old          | The operator renders the file and the variable; the broker reads the variable. | The variable holds a notice that is not JSON, and the broker refuses to start on it. It never runs with no base. |
| new      | new          | The broker reads the file and ignores the variable.                            | The broker reads the file. The variable holds the notice, which it ignores.                                      |

So an install upgrades in either order while its list is short, which every list of 64 entries
is: at 486 bytes an entry, 64 KiB holds 134. A list longer than 64 KiB needs the broker image of
this release or later, and a broker pinned to an older image stays down, logging that it cannot
read the variable, until the pin is moved. The release after this one stops rendering the variable and stops reading it.

The digest follows the file through the same mixes. An old operator renders no digest, and a new
broker under it reads the variable, or a file it is given, unchecked, as before the check. An old
broker under a new operator ignores the digest, as it ignores the file. A new broker under a new
operator reads the file and checks it. When the last base is removed the digest goes with the
mount and the file variable, in the same pod template.

The sizes: an accepted repository's URL is at most 256 characters and a base at most 200, so an
entry is at most 486 bytes and 2,000 entries at most 972,001 bytes of the ConfigMap's 1,048,576.
At 93 bytes an entry the ConfigMap holds about 11,000. The operator still checks the size, because the list
limit and this arithmetic are held in different places: a list past 1 MiB is refused before the
broker's step of the reconcile writes any of its objects (the control Secret, this ConfigMap, the
Service, the Deployment and the exec tier), the PlatformAgent gets a `PinnedBasesOverLimit`
Warning event and the reconcile fails, so the running broker keeps the bases it has. The steps
before it in the same pass, the broker's policy ConfigMap among them, have already run. The operator's existing
permission to write ConfigMaps in the agent's namespace covers the new object; no role changes.

Two cases are left as they are:

- A ConfigMap of this name that the PlatformAgent does not control is taken over when a base is
  set, because the name is reserved for the operator. Its `pinned-bases.json` key is overwritten
  with the operator's list, a key the operator does not write stays, and the PlatformAgent becomes
  its controller, so it is deleted with the last base like one the operator created. The operator
  says so once for a takeover, after the apply: a `PinnedBasesConfigMapTakenOver` Warning event on the
  PlatformAgent and a line in its log. A ConfigMap that has another controller owner is not taken
  over: the API server refuses the apply, the broker's step of the reconcile fails until that
  object is removed, and nothing is recorded as a takeover. With no base set, a ConfigMap the
  PlatformAgent does not control is left alone.
- When the last base is removed, the ConfigMap goes once both Deployments are applied without the
  mount, not once they have rolled. A pod of the old template that is replaced during a stalled
  rollout waits for the rollout to finish.

## 5. One forge-call budget

### Where the budget lives

In the credential broker. Every forge call the agent's jobs make already passes through it:

- the agent's jobs call `POST /v1/vcs/<verb>`, handled by `_handle_vcs_post` in
  `credential_proxy.py`;
- the readings sweep runs inside the broker on its own transport (`_SweepTransport`).

The budget only works if it counts every API call the broker sends to the forge. A call that is
not counted makes the broker believe more quota is left than there is.

Today the broker sends forge calls from four places in its code: two for requests from the
agent's jobs, one for the readings sweep, and one for GitHub's identity lookup. The build adds
the counting to all four, and all four add to the same single count. A list that the forge
returns in several pages counts once for each page.

The count is held in the broker's memory and is not saved. That is correct because only one
broker pod serves at a time ([`credential-proxy-single-pod.md`](credential-proxy-single-pod.md)).
When the broker restarts the count is lost, and the broker takes it again from the next answer of
the forge, which says how much quota is left.

What it does not count: git transfers. Clone, publish and snapshot run `git fetch` or
`git archive`, which forges limit separately from the API quota, if at all. Those keep their own
bounds (section 7 gives the runbook job one).

Two components call `api.github.com` on their own and are also outside it: the MCP bridge's pull
request tool (`a2a/mcpbridge/pr.go`) and the web console's assistant
(`a2a/cmd/web-console/assist.go`). Neither walks the list. Whether they draw on the same quota
depends on the credential each is given, which is an open item (section 15).

### What the budget counts against

The quota the forge reports, per quota scope and per resource. The scope is per owner on GitHub and
per host elsewhere, as `quota_scope` already defines. The resource matters on GitHub, which keeps
separate quotas for REST, search and GraphQL calls; before the budget, only the REST reading was parsed. A forge
can also have two limits on the same calls, as gitlab.com has one for the hour and one for the
minute; the budget keeps a count for each, and a call must fit both. Providers already parse the
forge's rate-limit headers (`quota_reading`). What changes:

- the reading is kept per quota scope and resource in one place in the broker, updated from every
  answer, instead of per transport;
- the request path on GitHub starts reporting its reading. Before the budget the CLI transport
  reported none, because `gh api` printed the body without the headers, so the broker did not see
  what the agent's own calls left. This is a change to that transport;
- where a forge reports no quota at all, the broker counts against a configured calls-per-hour
  figure with a conservative default, as the readings sweep's hourly cap is today:
  `KUBEAGENTS_FORGE_CALLS_PER_HOUR` in `spec.deployment.env`, read when the broker starts, 1,000
  when unset. A quota whose window is shorter than an hour gets that part of the figure in each
  window: 17 calls a minute of 1,000 an hour.

### Which job is asking

A call carries the caller's role and nothing about which job sent it. Priorities need the job, so
each caller adds a short job name to its request (a header set by `vcs_client` and by
`credential_proxy_client`), from a closed list the broker knows. A call with no name is priority 1,
which is how every call is treated today except those of the two jobs that name themselves (section
15), so a script that was never changed is not slowed. A job
that walks the list names itself and so takes a lower priority. A name not on the list is priority 4. The name is a hint for scheduling and nothing else: it grants nothing, and what a caller may do
is still decided by its role and the route table.

### The priorities

When the forge's quota runs short, the priority of a job decides whether it keeps calling the forge
or waits. Priority 1 is the most important. Priority 4 waits first, then priority 3, then priority 2. A priority 1 call also goes through the broker, and the broker always sends it on to the forge at
once.

| Priority                              | Jobs                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Why it sits there                                                                                                                            |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 1, a person or an incident is waiting | the API calls of an agent's own task (proposal create and update, views, comments); the first listing of each repository after a broker start, while the quota is above the reserve (section 7); the readings sweep's calls for a repository it has not yet read whole since the broker started or whose listing disagreed with the shared listing's on the sweep before, and its read of one proposal a sweep for each quota whose read a hold cut part-way (section 6.4) | someone sees the delay                                                                                                                       |
| 2, the agent's intake                 | the issue poll, the pull request conversation sweep's visits, the refresh of the shared proposal listing and the readings sweep's listing of a repository that listing shows changed (section 6.4)                                                                                                                                                                                                                                                                         | lateness here is the agent not noticing work, or an incident's pull request being refused (the incident count reads this listing, section 7) |
| 3, kept state                         | the background job's revision check, for the runbook lookup and the fleet audit's search                                                                                                                                                                                                                                                                                                                                                                                   | lateness makes an answer older, not wrong                                                                                                    |
| 4, numbers and scans                  | the readings sweep's details, memory scans, on-demand scans over every repository                                                                                                                                                                                                                                                                                                                                                                                          | nobody acts on these within minutes                                                                                                          |

A piece of kept state is refreshed at the priority of its most important reader. The shared proposal
listing is read by the incident count and the conversation sweep, so its refresh is priority 2 and
not priority 3.

### What the budget does

- **An allowance that refills evenly.** For each quota scope the broker takes the forge's limit for
  the window and sets aside a reserve for priority 1: a tenth of the limit, at least 300 calls and
  never more than half the limit. That is the readings sweep's existing floor, applied to every job.
  The rest is an allowance for priorities 2, 3 and 4 that refills evenly through the window and can
  save up to half a window's worth. An install whose jobs ask for less than the forge allows never
  empties it and sees no change. An install that asks for more is slowed to a steady pace, instead
  of running freely for the first minutes of each window and then stopping until the reset. A job
  whose work arrives all at once does not fit an even refill: the readings sweep's pass over every
  repository after a broker start names no job for that reason (section 6.4).
- **Quota that something else also spends.** Several installs can share one GitHub App
  installation (`vcs_readings.py` already allows for it), and another tool can spend the same
  credential's quota. The broker does not see those calls, but the count the forge reports as left
  includes them. So the broker also works out what the forge reports as left above the reserve,
  spread evenly over the time to the reset, and priorities 2, 3 and 4 get the smaller of that and
  the broker's own allowance. Two installs on one installation then each slow down as the other
  spends, with nothing to configure. Where a forge reports no count, the broker's own allowance is
  the only pace.
- **Shares.** Of that allowance priority 3 and priority 4 each keep a small fixed share (a tenth
  each in the figures of section 10) that priority 2 cannot take, so kept state and numbers still
  move on a slow forge. Jobs of the same priority that walk the list have equal parts, so the issue
  poll and the refresh of the shared listing cannot take each other's calls. A share or a part that
  is not used passes to the others.
- **The reserve.** When the quota the forge reports falls to the reserve, priorities 2, 3 and 4 are
  held until the reset, whatever the allowance says. A priority 1 call is never held: the broker
  sends it on at once, and only the forge itself can refuse it.
- **A held call** is answered with the existing `FORGE_RATE_LIMITED` code and two new fields: the
  time the caller may try again (the error carries no time today), and a marker that the broker held
  the call and the forge did not refuse it. It is not queued inside the broker: the broker keeps no
  backlog, and a caller that retries after that time costs nothing in between.
- **The forge itself refuses a call for rate limit.** The broker records the reset time for that
  quota scope and holds priorities 2 to 4 until then. A refusal that carries a `retry-after` time
  holds for that long instead. One with neither holds for a minute, and for longer on each refusal
  that follows, as GitHub's documentation asks. No hold lasts more than an hour, as the readings
  sweep's `VCS_READINGS_MAX_PAUSE_SECONDS` does today. GitHub's secondary limits (100 requests at a
  time, 900 points a minute for REST calls, 80 content-creating requests a minute and 500 an hour)
  are not counted by the budget; a refusal for one of them is handled by this rule.
- **What people see of a hold.** Today a `FORGE_RATE_LIMITED` answer becomes a chat notice from the
  scan gate and a rate-limited connection state from the readings sweep. Both stay for a refusal by
  the forge. A broker hold produces neither: callers read the marker, and the hold shows in the
  metrics and logs of section 9. Otherwise a slow forge at 800 repositories would post that notice
  every hour. The issue poll does not read the marker: it treats a rate-limit answer from the broker
  and one from the forge alike, posts nothing for either, and posts one notice once its runs have
  been stopped that way, with no repository answering, for more than an hour (section 7).

### What a job does when it is held

Every job that walks the list keeps a position, and a `FORGE_RATE_LIMITED` answer ends its work on
the quota that gave it: the job does not try that quota's next repository. A job whose list spans
several quotas goes on with the others, as the issue poll does (section 7); on one quota the answer
ends the run:

- a job that asks "what changed since time T" keeps T per repository and does not move it forward
  for a repository it did not finish. A repository with no T yet (new to the list, or after the
  agent's volume was reset) gets one full listing;
- a job that goes repository by repository stores the name of the last repository it finished, in
  a small file on the agent's volume, as the memory scans already do in
  `memory/repo_scan_state.json`. The next run sorts the list the same way and continues after that
  name. A name that has left the list is skipped to the next in order.

The same holds for work a job put off for any other reason. A job marks a repository or a proposal
as done only when it finished everything there; what was held, deferred or unreadable is tried
again on the next run.

Nothing is skipped. It is visited later, and section 9 makes the lateness visible.

### When the assumed figure is wrong

Where a forge reports no quota, the pace is `KUBEAGENTS_FORGE_CALLS_PER_HOUR`, and nothing checks that
figure against the forge or against the list. It can be wrong in two ways, and before this step
both were silent:

- too low for the repository list. The jobs that walk the list are held for most of every hour and
  run hours behind. The hold shows only as a counter and one log line per priority;
- higher than the forge allows. The forge refuses calls, and the broker holds priorities 2 to 4
  after each refusal: for the time the forge names, or 60 seconds, doubling, up to an hour, when
  it names none.

The budget raises a warning for each. A warning changes no decision: the same calls are sent and
held with it as without it. Each is one log line when it starts and one when it ends, a set of
gauges on the broker's metrics endpoint, and a condition on the PlatformAgent that the operator
writes from those gauges, by the path the `ForgeConnected` condition takes.

| Warning   | Condition          | Raised when                                                                                                                                                   | Ends when                                                                    |
| --------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `behind`  | `ForgePaceBehind`  | a call of priority 2 to 4 was held for allowance in three of the six 10-minute periods the budget keeps                                                       | none of those periods holds such a hold: 50 to 60 minutes after the last one |
| `refused` | `ForgePaceRefused` | three different minutes of the last hour held a call the forge refused for rate limit, while the calls sent in that hour were no more than the assumed figure | 59 to 60 minutes after the last such refusal                                 |

The 10-minute periods are the budget's own clock's, not a job's runs, so three of them can hold a
hold a little over 10 minutes apart: one late in a period, one in the next, one early in the third.

Both need the assumed figure to be what paces: the forge has answered a call on that quota, and no
answer on any quota of that host has reported a count. The host is the unit because one kind of
call can answer with no reading on a forge that reports its quota everywhere else: GitHub's
identity lookup through the CLI reads no headers. A forge that reports its quota raises neither, however long its jobs
are held and however often it refuses; its pace is the forge's own, and the quota gauges and the
hold lines of section 9 already show it. A warning ends at once when the forge starts to report a
count.

**Why a measured trigger.** "Behind" is raised from holds the budget made, never from the length of
the list. A list short enough for the figure is never held, so it raises nothing; no formula has to
be right for that. A 10-minute period is the walking jobs' timer: one period with a hold is a
first pass spending what a start saved, and three is three runs that each met a hold. The budget
sees the hold and not what the job did next: a job that stops its run and a job that waits and
goes on count the same, so a job that waits, retries and still ends inside its timer is reported
behind as well.

**Why the needed figure is arithmetic.** The budget cannot measure what the jobs want. A held call
is not queued, and a job that is held stops its run, so "calls wanted" never reaches the budget:
counting attempts gives the sent calls plus one held call for each run or retry, whatever the true
need. So the figure a warning names is calculated: for each job that has asked on the quota, its
calls an hour for one repository on the per-repository path (6 for the issue poll, its one
listing a run of section 6.3; 6 for the refresh of the shared listing, section 6.5; 12 for each on
Gitea, where the adapter reads a listing as a page of 50 and the empty page that ends it), times
the managed repositories that spend that quota, and then the smallest figure whose allowance after
the priority 1 reserve carries that many. The repositories that spend a quota are the whole host's,
except on GitHub, where the budget keeps a quota per repository owner and they are that owner's.
The setting is one figure, assumed of each quota alike, so where a host has several the figure
reported is the largest any of them needs, with that quota's repositories beside it. Each change that moves a job onto the budget, or onto a
combined request, sets that job's figure (`JOB_CALLS_PER_REPOSITORY_HOUR`, and
`PROVIDER_JOB_CALLS_PER_REPOSITORY_HOUR` for a forge whose listing costs more). The message gives the
needed figure only when it is above the figure in force; otherwise it says the jobs are held and
names no number.

That figure is an hour's average, and a run sends its calls in a burst at the start of each
10-minute period. The average is enough only where the allowance the budget saves, half a window's
worth, carries one period: a quota counted over 20 minutes or more, in practice the hour. On a
quota counted over a minute, as GitLab's is, the budget saves half a minute of allowance, so a
run is held at a figure whose hourly average would carry the list: at the figure the average gives
for 2,000 repositories, the issue poll reaches under 300 of them a run. No figure is named there,
in the log line, the gauge or the message: they say the jobs are held and to set what the forge
allows.

**What "refused" counts.** Answers of the forge with its rate-limit code that the broker saw, at
any priority, by the minute they came in: three different minutes, not three answers. A call that
names no job is never held, so one pass over many repositories can be refused many times in a
second; that is one burst and raises nothing. The broker's own holds are not refusals. Priority 1 is never held, so it can send
more than the assumed figure, and a forge that refuses then is not refusing because of the figure:
the warning needs the calls sent in the hour to be within it. While a forge is refused it is not
also reported behind, since asking for a higher figure is the wrong advice for it. That holds for
the host as a whole: one that is refused on one of its quotas is not reported behind on another.

**Two forges.** Each host is judged on its own, and the log names the host. The gauges are by
provider, the closed label set the other forge series have: of two hosts of one provider the one
that refuses is shown, then the one behind, then the one that needs the largest figure, so a
refusing host is never hidden by one that is behind. The setting is one figure for every forge,
so while any forge is reported refusing the operator writes no `ForgePaceBehind`, for that forge or
for another. A condition's message
names each provider with the hosts the spec declares for it; where it declares two or more, the
message says the repositories counted are those of one of the hosts, and on GitHub it says they
are one repository owner's. It holds no repository name, no
count that moves from poll to poll, and nothing of a credential, since anyone who can read the
PlatformAgent can read it.

**After a broker restart** the budget has no history, and a restart is how a new figure is applied.
A broker that has watched for less than an hour therefore cannot say a warning is over: the
operator removes a condition only when the broker reports no warning and has watched an hour
(`kubeagents_vcs_forge_pace_watched_seconds`), and writes one at once when the broker raises it. So
a condition stays for up to an hour after the figure is corrected, and is not removed and written
again around each restart. Two removals do not wait: when the broker reports a forge refusing,
`ForgePaceBehind` goes at once, and when it reports a forge behind and none refusing,
`ForgePaceRefused` goes at once, so advice to raise the figure never stands beside advice to lower
it.

A broker that serves none of these series leaves both conditions as they stand, as a poll that
cannot read the broker does. So a condition written before the broker is rolled back to an image
without the series stays on the PlatformAgent: nothing removes it until a broker that serves them
has watched an hour.

**The figure needed, by list size.** Arithmetic from the figures above, not a measurement, and no
run has checked it. The value is the smallest `KUBEAGENTS_FORGE_CALLS_PER_HOUR` at which
the walking jobs that name themselves today keep their 10-minute timer on a forge that reports no
quota and counts its limit over an hour. There is no column for a quota counted over a minute:
no figure is named for one, for the reason above.

| Managed repositories on the forge | Issue poll | Issue poll and shared listing | Issue poll, Gitea | Issue poll and shared listing, Gitea |
| --------------------------------- | ---------- | ----------------------------- | ----------------- | ------------------------------------ |
| 64                                | 684        | 1,068                         | 1,068             | 1,836                                |
| 100                               | 900        | 1,500                         | 1,500             | 2,700                                |
| 250                               | 1,800      | 3,333                         | 3,333             | 6,666                                |
| 500                               | 3,333      | 6,666                         | 6,666             | 13,333                               |
| 800                               | 5,333      | 10,666                        | 10,666            | 21,333                               |
| 1,000                             | 6,666      | 13,333                        | 13,333            | 26,666                               |
| 2,000                             | 13,333     | 26,666                        | 26,666            | 53,333                               |

The figure is a floor. A repository with 100 open issues or more takes two calls a run of the
issue poll, not one (section 6.3), and the readings sweep lists a repository when its proposals
change (section 6.4); the arithmetic counts neither. On Gitea the figure counts two requests a
listing, which is a repository with 1 to 50 open issues or open pull requests: one with 51 or more
takes three or more, and one with none takes one. An install that sets the figure and is still
held is told so with no number.

On an hour window the default of 1,000 carries 116 repositories for the issue poll alone and 58
with the shared listing; on Gitea, 58 and 29. On a minute window a run of the issue poll at the default is held after
about nine repositories, whatever the list's length. The figure is an upper bound on
what the broker sends for priorities 2 to 4, so it must also be one the forge allows: an
administrator sets it in `spec.deployment.env` of the PlatformAgent, to what the forge's own rate
limit setting permits and at least the needed figure, and the broker restarts to read it.

## 6. Fewer calls

To reduce the number of forge calls, this design does four things:

| Subsection | What it does                                                     | Where it applies                  | What it saves                                    |
| ---------- | ---------------------------------------------------------------- | --------------------------------- | ------------------------------------------------ |
| 6.1        | One request asks about many repositories at once.                | GitLab                            | Hundreds of calls a run become a few dozen.      |
| 6.2        | An answer that has not changed since last time costs nothing.    | GitHub                            | A quiet repository costs no quota.               |
| 6.3        | The issue poll asks each repository one question instead of two. | Forges on the per-repository path | Half of the poll's calls.                        |
| 6.4        | Jobs that ask the same question share one answer.                | Every forge                       | Two of three jobs stop calling the forge for it. |

Section 6.5 adds these up into calls per repository, before and after. Every figure marked
"measured" was read on 2026-12-09 against public projects.

### 6.1 One request for many repositories (GitLab)

**What it is.** GitLab and GitHub each have a GraphQL API in which one request can name several
repositories, and each counts such a request as one call or two.

**What it needs.** One token that can read every repository named in the request.

**Which forge uses it in this design.**

| Forge            | Used here | Why                                                                                                                                                                                                 |
| ---------------- | --------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GitLab           | Yes       | The install's stored token reads all its repositories.                                                                                                                                              |
| GitHub           | No        | Every token is minted for one repository, for the request path and for the readings sweep alike. A token for a whole owner would be a new credential (section 14). GitHub uses section 6.2 instead. |
| Gitea, Bitbucket | No        | This design has no combined request for them. One call per repository.                                                                                                                              |

**GitLab: what was measured.** GitLab scores a request and refuses one that scores over 250.

| One request asks for                                            | Result                                             |
| --------------------------------------------------------------- | -------------------------------------------------- |
| open issues and open merge requests of 22 projects, 5 rows each | answered, score 245, about 2 seconds, 1 call       |
| the same for 23 projects                                        | refused, score 256, still 1 call                   |
| the same for 15 projects, 50 rows each                          | answered, score 228                                |
| open issues only, 40 projects                                   | answered, score 243                                |
| `lastActivityAt` of 100 projects                                | answered, score 203                                |
| head commit of 20 projects                                      | refused, score 343 (about 17 a project, so 14 fit) |

**GitHub: what was measured.** Recorded for the alternative in section 14; this design does not
use it. GitHub counts these requests against a GraphQL quota of its own, apart from the quota for
REST calls.

| One request asks for                                               | Result                                             |
| ------------------------------------------------------------------ | -------------------------------------------------- |
| open issues and open pull requests of 50 repositories, 5 rows each | answered, cost 1, 2.7 seconds                      |
| the same for 81 repositories                                       | answered, cost 2, 5.5 seconds                      |
| the same for 81 repositories, 20 rows each                         | refused, "Resource limits for this query exceeded" |
| head commit and one folder's id for 81 repositories                | answered, cost 1                                   |

**What the design adds.** One read verb in the broker, a batch listing: the caller names a set of
declared repositories and what it wants from each, in one of the shapes below. The provider
answers it with as few combined requests as the forge's scoring allows, in batches whose size is
a constant per provider and per shape, set under the measured cut-off (a refused request still
costs a call). For every shape but `issues-unlabelled` a provider without a combined request
answers the same verb with one call per repository, so callers have one code path; section 6.6
has that one.

Three rules keep it within what the broker already enforces:

- every repository named must pass the same declared-set check as a single-repository read
  (managed, context or project, as the verb requires), before any request is sent, and the answer
  carries rows for those repositories only;
- the token must be able to read every repository in a batch, so on GitHub a batch is one
  repository;
- a request asks for one shape out of five: issues updated since a time, open issues carrying a
  label, open issues carrying none of a list of labels, open proposals the install authored, or
  the head revision. The first four return a
  small fixed number of rows per repository (5 by default), most recently updated first. A
  repository's answer is complete when it holds fewer rows than the number asked for. When it
  holds exactly that number there may be more, and that repository gets one ordinary paged
  listing in the same run. Section 12's scale run measures how often that happens.

The verb is `batch-list`
([Version control support](version-control-support.md#the-batch-listing) has its request and
answer). It is a library verb, served to the shell role alone, and every repository it names must
be a managed one: no single-repository read but `snapshot` and `clone` serves a context or a
project repository, so the verb does not either.

One repository does not fail a request. A repository the forge has no answer for, because it is
gone or the token cannot read it, is answered `missing: true` in its own entry, and the others
answer. A caller that wants the saving alone sends `combined: "only"`, and a repository on a forge
with no combined request is then answered `combined: false` at no forge call. Section 6.6 has the
reasons and the upgrade order.

### 6.2 Using the "not modified" answer (GitHub)

A forge returns a tag with a listing. Sent back on the next request, it gets a short "not modified"
answer when nothing changed. GitHub documents that such an answer to an authorized request does not
count against the rate limit, and the measurement agrees. On GitLab, with and without a login, it is
counted like any call.

So on GitHub the per-repository path keeps the tag and the answer of each listing in the broker's
memory and sends the tag back. On "not modified" the broker serves the kept answer, so the caller
always gets the whole listing, and a quiet repository costs nothing against the quota. The kept
answers have a size limit in bytes; one that is dropped costs one call. This is GitHub only, and
it is lost on a broker restart, which costs one full pass. The measurement used one
token throughout; an install's calls use a token minted per repository and renewed, and whether the
tag still matches across two such tokens is not yet measured (section 15). If it does not, GitHub
pays for every listing, and section 10 gives that case its own row.

### 6.3 The issue poll asks each repository once instead of twice

Today the poll asks each repository it visits two questions, and a run every 10 minutes visits
part of a long list (section 7). One question answers both, which halves the poll's calls.

The poll asks each repository twice. The first call lists open issues carrying the in-progress
label, up to 100 of them: that is how a claim left stuck for two hours is found and
released. The second lists open issues without the skip labels: that is the new work. Both are
open issues.

On the per-repository path one listing of open issues, one page of 100 in one forge request,
serves both, with the labels checked in the resolver. This is built for the walking poll: the
`issue-list` field `onePage`. A page that comes back full may not be the whole repository, and on
GitHub its pull requests count towards the 100. That visit then makes today's two filtered calls
as well, so a stuck claim or an eligible issue behind the first hundred rows is still found, and
the choice is the one the two calls make. A listing the forge refuses for anything but rate limit,
on a forge that has an issue tracker, is treated as a full page: the two calls decide the answer.

Such a repository is kept as large in the poll's position file, and from the next run it takes the
two filtered calls with no first listing. Every sixth visit since it was kept or last tested
(`POLL_LARGE_TEST_EVERY`) takes the single listing again as a test. A whole answer is that visit's
answer, one call, and the repository is no longer large. Any other answer is followed by the two
filtered calls, three calls in that visit, and the count starts again. Short filtered calls alone
do not end it: a GitHub repository with few issues and a page of open pull requests has short
filtered calls and a full listing on every visit, so it takes 3, 2, 2, 2, 2, 2 calls and then the
same again. A repository that shrinks goes back to one call at its next test, after five more
two-call visits at most.

The file keeps each large repository's count of visits since it was kept or last tested. Only a
visit that listed the repository with the two filtered calls and no test listing counts. One whose
filtered calls were refused or stopped by rate limit, or that was left unfinished, leaves the count
where it was, and a test listing stopped by rate limit is tried again at the next visit. A test
listing that answered full, or was refused for anything else, starts the count again whatever the
two calls after it answer. A visit left unfinished changes nothing here, whenever it ends: its
repository is neither counted, nor forgotten, nor started again at 0. A saved count that is not a
whole number from 0 to 5 is read as 0, and so is a bare list of names. The file keeps 64 large
repositories, the first in name order; one past that takes three calls a visit. A repository that
left the managed list is dropped. So is one a visit finds on a forge with no issue tracker, whatever
its count: it has no listing to count or test, and kept it would take the two refused calls on every
visit. A run with no walk report forgets them all: the plain poll the scan gate runs when the
resolver in the sandbox refuses an argument it does not know gives none.

The plain poll the agent runs keeps the two calls: a planned follow-up makes it a manual path only.
Gitea reads one listing in pages of the server's size, so there it is one call of the broker and
not always one request.

On GitLab the two questions are two shapes of the batch verb, asked at different times, because
they differ in kind. The second question, "open issues that carry none of the skip labels", is the
`issues-unlabelled` shape of section 6.6, asked in every run. A repository it answers with no row
has no new work and is not listed. A repository with a row gets one ordinary listing of its open
issues in the same run, so the resolver chooses from the whole set as it does today, and the
repository keeps getting that listing for as long as the resolver leaves eligible issues there
untaken. Nothing is kept between runs for this: no time and no set of repositories. The first
question, "open issues carrying the in-progress label", finds stuck claims. An issue in progress
carries a skip label, so the second shape never shows it. It is the `issues-labelled` shape, asked
every 30 minutes. Section 6.8 has both as built.

### 6.4 Jobs that ask the same question share one answer

Today three jobs each ask every repository which pull requests the agent has open. The broker asks
once and keeps the answer, and two of the three jobs read it without calling the forge.

Three jobs ask each repository for the install's proposals. The conversation sweep and the
incident count need the open ones. The readings sweep's step 1 needs every state, up to a
thousand a repository, with the forge's total.

**The shared listing.** The broker keeps, for each managed repository, the open proposals the
install authored: number, branch, source repository, labels and update time. It refreshes them every
10 minutes as priority 2, and answers the conversation sweep and the incident count from them:

- on GitLab with the combined request the batch verb sends (section 6.7);
- elsewhere with one listing call per repository. On GitHub that is the pull request listing for
  state open, with the tag of section 6.2, paged to its end, and the author compared in the
  broker, because that listing takes no author filter. That is acceptable for open proposals,
  where the walk goes to the end. It is not for the readings sweep's walk over every state, which
  is bounded and stays filtered by author at the forge;
- a proposal the broker itself opens is added to the kept listing at once.

**The readings sweep's step 1** keeps its own listing over every state and its own call (on GitHub
the search call, on its own quota and pace). It stops asking every repository every 240 seconds. It
lists a repository when:

- that repository's shared listing changed: a proposal appeared in it, left it, or has a newer
  update time, or the listing's count of changes to the repository moved. A proposal changes state
  only by entering or leaving the open set, so this catches a merge, a close and a reopen that a
  refresh sees, and the update time catches a review, a comment or a commit on an open proposal,
  which step 2 reads. The
  listing counts, for each repository, every refresh that stored a different set and every
  proposal the broker added on opening it, so a proposal the broker opened that was merged or
  closed before the next refresh, with no sweep in between, is caught though the open set is as it
  was, when nothing else in that repository changed in the same interval; when something did, the
  sweep keeps its first listing, and a listing that does not show the proposal yet is corrected at
  the repository's next change or the daily pass. A change that leaves the open set as it was between two refreshes and that the broker did
  not make is not caught: a closed proposal reopened and merged inside one refresh interval stays
  counted as closed until the repository's next change or the daily pass. A merged or closed
  proposal deleted on the forge while its step-2 read is still pending is not caught either: the
  open set is as it was, the sweep's kept listing still names the proposal, and its read fails
  every sweep, so the details reading is withheld until the repository's next change or the daily
  pass, 24 hours at most. A forge that cannot delete a proposal is not affected;
- the shared listing's signal named a proposal the sweep's last listing did not hold, as when the
  forge's search does not yet show one the broker has just opened. A listing whose walk stopped at
  its bound is not expected to show every open proposal: the signal names all of them, and the walk
  reads the most recently updated proposals of every state. So a proposal that walk did not read,
  whose update time is no later than that of every proposal it did read, is one the walk stopped
  before, and does not count here. The update times are compared as instants, and with the oldest
  the walk read, so the rule does not depend on the forge's order; a time that cannot be read as an
  instant excuses nothing. When such a proposal is updated it moves into the walk, and when it is
  closed or merged it leaves the signal; either changes the signal, and the sweep lists. If the
  listing after a close does not show the proposal yet, the next sweep lists once more;
- the open proposals the sweep's last listing held were not the ones the signal named: one more,
  one fewer (the signal named a proposal the listing showed merged or closed, as after a reopen),
  or one at another update time. On GitHub the sweep lists through the search index, which can lag the listing the
  shared listing reads, so a listing taken just after a change can still show the proposal as it
  was. The next sweep lists again. When that listing repeats the last one beside the same signal,
  the difference is the forge's steady answer and the sweep stops: a forge whose two listings date
  a proposal differently costs one more listing a change. A search index more than one sweep
  behind is not caught until the next change or the daily pass;
- the signal's count of changes moved while its rows stayed the same, which is a proposal the
  broker opened that left the open set again before the next refresh. The rows cannot say whether
  the sweep's listing showed that proposal yet, so the next sweep lists once more, and stops there
  by the same rule of the repeated listing;
- the shared listing has no signal for it (its last refresh did not store a list, or the list is
  more than an hour old), so nothing says whether it changed;
- the repository has not been read since the broker started;
- its last reading is more than a day old, as a backstop. A comment on a proposal that is already
  merged or closed is seen only by this pass.

This changes five statements of [`proposal-outcome-readings.md`](proposal-outcome-readings.md):

1. **"No answer depends on the cache."** That document and the readings sweep's docstring say
   nothing the broker answers depends on what the sweep keeps. The shared listing is state that
   answers do depend on. So are the quota reading and the hold of section 5, and the tags and
   answers of section 6.2. All of it is in memory, is rebuilt from the forge after a restart, and is
   never the only record of anything.
2. **Which repositories step 1 lists.** Every managed repository every sweep today; after this
   change, the ones the rules above name.
3. **How old a reading is.** A reading is at most one 240-second interval old today, so a merge
   reaches `status.usage` within two operator polls. After this change it is up to 10 minutes until
   the shared listing shows the merge, then the sweep's interval, then the operator's poll: about 19
   minutes, or four polls, and longer while the refresh is held. The intent that document states,
   latency of minutes to an hour, still holds where the refresh keeps its timer.
4. **When a reading counts as current.** Today a reading is taken when every repository completed
   step 1, and is left out once it is an hour old, so that a forge outage shows as an absent number
   and not a frozen one. After this change an unchanged shared listing is what confirms a
   repository's reading. A repository whose shared-listing entry is more than an hour old, or whose
   refresh failed, has nothing to confirm it: the sweep lists it itself that sweep, as it does today,
   and publishes what that listing reads. After a broker start
   step 1 lists every repository once, naming no job ("The sweep's priority" below), and once more
   on the next sweep where it reached the repository before the shared listing's first refresh of
   it had ended, and the numbers
   are absent until that pass is done: on GitHub, where the sweep sends 25 searches a minute, 28
   minutes at 700 repositories.
5. **Step 2's cap.** `VCS_READINGS_DETAIL_CALLS_PER_HOUR` stays as a cap on step 2. Step 2's calls
   are also priority 4 calls of the one budget, so they are held when section 5 says so.

The first statement exists because the sweep's readings are all-or-nothing and may be withheld,
which is right for a dashboard and wrong to decide from. The shared listing has its own contract:

- it is kept per repository, each with its own read time, never all-or-nothing;
- an answer served from it carries, for each repository, the time its rows were read: the time
  the listing of that repository began, however long it took;
- an answer names each repository twice: by its key, which is the registration as it was written,
  and by its `path`, the forge's own name for it as the forge's parser reads the key, casefolded. A
  row of the repository's own carries that name as `sourceRepo`, so a reader tells the install's
  own row from a fork's by comparing the two whole, and names the repository in chat by the `path`.
  A Bitbucket Data Center repository registered by its clone URL or its page's URL has a key
  longer than that name;
- a caller may state the oldest age it accepts, and a repository older than that, not read yet since
  the broker started (`never_listed`), with no listing because the refreshes tried so far failed
  (`read_failed`, with their count), or holding more open pull requests than a refresh reads to
  their end, is answered "unknown" with the reason, never with rows passed off as current;
- a repository the broker cannot list (section 7: the forge refuses it as missing or not readable,
  or its refreshes keep failing) is answered `none` with the rows the broker last knew of it and no
  read time, so no reader takes them for a current listing. Past the bound of section 7 it is
  answered "unknown";
- the readings sweep reads it only as the signal above and keeps its own rule for withholding a
  reading.

**Switch.** The broker keeps the listing where a job reads it. Two jobs do: the readings sweep,
whose step 1 reads the signal above, and the incident count, which runs when
`INCIDENT_TRIAGE_OPEN_PULL_REQUEST` is `true` and `INCIDENT_TRIAGE_MAX_OPEN_PULL_REQUESTS` is above
0, both of which the broker reads from the same `spec.deployment.env` literal entries the agent
container gets; the operator drops both names from an `AgentPlugin`'s `spec.env`. So the listing is
on wherever the readings sweep runs. Where the sweep is off (`CREDENTIAL_PROXY_VCS_READINGS=off`), as
on installs that share one App installation, the eval lanes among them, the listing is on only
when the incident count runs, because otherwise its refresh would spend forge quota for no reader.
The eval lanes set no limit, so the listing is off there with nothing set. The conversation sweep
reads the listing too (section 15), and does not count here: where the broker keeps none, the sweep
asks each repository as before.
`CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING` in `spec.deployment.env` says otherwise either way: `on`
(or `true`, `1`, `yes`) keeps the listing with no reader, and `off` (or `false`, `0`, `no`) keeps
none beside one. Any other value is read as unset, with a warning. Off, the broker starts no
refresh, makes no forge or identity call for it, and refuses `proposal-listing` with 503
`PROPOSAL_LISTING_UNAVAILABLE`, a message that names the switch and a `detail` that starts
`the listing is off`, and counts the request `blocked`, not `error`. An incident count on an
install that set it off while the count runs comes back unknown, and its watcher, which still asks,
posts and logs nothing for that answer. Off beside a running sweep, the
broker logs one warning at start, and the sweep lists every managed repository every pass and
names no job to the budget. The `listing_none` notice reports on the
incident count, so the watcher asks for the listing only on an install whose count runs.

**The sweep's priority.** The sweep names a repository's calls once it has read the repository
whole since the broker started, with the shared listing's signal kept beside its listing. Step 1's
listing and tally are then priority 2 (`readings-listing`), and step 2's details are priority 4
(`readings-sweep`). The pass after a start, and every pass with the listing off, names no job: that
pass asks every repository at once, which a share that refills evenly cannot carry, and held at
priority 4 it would withhold the readings for hours
([`proposal-outcome-readings.md`](proposal-outcome-readings.md), section 5).

Step 1 lists a repository after its first pass because the shared listing, refreshed at priority
2, showed a change, and both readings are withheld for the sweep when one such listing is not made.
With these listings at priority 4 instead, and the rest of this change the same, that happened
often: in a simulation of 30 hours on GitHub's quotas, with the shared listing's refresh and an
issue poll running beside the sweep, one repository changing every 10 minutes withheld a reading
in 89 of 445 sweeps at 100 repositories and 95 of 417 at 700. So the listing is read at the
priority of the refresh that saw the change.

The priority alone changes nothing: what holds these listings is the budget's even spread of the
search quota to its reset, which is the same for priorities 2 to 4. So the sweep also waits for a
held listing or tally. When the budget says the call may go within 30 seconds
(`VCS_READINGS_HOLD_WAIT_SECONDS`) the sweep waits and asks again; the waits measured averaged
about 7 seconds. A longer hold ends the sweep's listings for that forge host and, on GitHub, that
owner, and a refusal by the forge is not waited for. One sweep waits 20 minutes in all at most
(`VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS`, a third of the hour after which a reading is left out);
past that a held listing ends the listings in the same way. A hold ends only the step it held: a
held step-2 read ends the sweep's step-2 reads for that host and owner and leaves its listings
going, and a held listing leaves step 2 going, since the two are different jobs at different
priorities and, on GitHub, spend different quotas.

A step-2 read of one proposal is several calls and is kept only whole. Where priority 4 earns
fewer calls in a sweep than one proposal's read takes, a read named every time would be cut at the
same call in every sweep and never finish, and it would stop every read behind it. So when a hold
cuts a proposal's read after one of its calls has gone out, the next sweep reads that one proposal
naming no job, and names the job again for the rest. The sweep remembers such proposals for each quota (the forge host and, on GitHub, the
owner), since a hold ends one quota's reads and several quotas can each have a read cut in one
sweep. For each quota it reads the one cut first, before the repository's other reads, and a
proposal cut since waits behind it: a later cut does not take the place of one not read yet, and
the sweep keeps two for a quota, the one cut first and the latest. That is at most one proposal's
calls a sweep for each quota at priority 1 (a handful every 240 seconds, under step 2's own cap
and quota floor). A proposal's read finishes in the sweep after priority 4 first admits one of
its calls, or the sweep after that when another proposal of its quota was cut before it, so a
backlog ends. While the repository that holds a quota's first cut proposal cannot reach step 2,
because its listing fails or is held, that quota's cut reads wait, and the backlog is worked down
again once it can. A sweep's length has no other bound of its own: it is the sweep's calls at their pace (on GitHub 25 searches a minute, so 28 minutes for a
pass over 700 repositories, the longest sweep measured) plus these waits.

`readings-listing` is a job of its own, not the refresh's name, so each job's calls are counted
against its own part and the sweep's listings cannot spend the refresh's. Priority 2 then has four
equal parts where it had three. An unused part passes on, so with the sweep's listings idle the
other three jobs, each asking for more than the forge allows, got 1% fewer calls between them on a
forge of 1,000 calls an hour. With all four asking for more than the forge allows each got a
quarter less: about 174 calls an hour against about 231.
The parts are kept for each quota, and on GitHub the sweep's listings spend the search quota
alone.

Three things still run without a job after the first pass, each at no more forge calls than before
this change for that repository. In the sweep after one that kept no signal beside a repository's
listing (the listing disagreed with the shared listing's, or the count of changes moved while the
rows did not), all of that repository's calls name no job, the listing and its
per-proposal reads alike, under step 2's own cap: the sweep names its job for a repository only
while it holds a listing the shared listing confirms. A repository stays unnamed while the sweep has not read it whole:
one with a proposal whose step-2 read keeps failing, one whose signal names a proposal the sweep's
listing never returns, and one the shared listing gives no signal for. An open proposal the walk
stopped before is not such a proposal (the rule above for a walk that stopped at its bound). It
still is when a proposal the walk read has an older update time, or when one of the update times
cannot be read as an instant. Every forge whose walk can stop at its bound lists the most recently
updated first, so none gives the first. And unnamed listings spend the same search quota as named ones: on GitHub, 15 or more
of them for one owner inside a minute take that quota under the budget's reserve, and a named
listing is then held to the quota's reset, usually longer than the sweep waits, so that owner's
changed repositories are read on the next sweep, which starts with them.

The simulation runs the sweep and the budget on a stand-in forge for 30 hours, with the shared
listing's refresh and an issue poll sending calls beside the sweep, and each change also moves a
proposal's update time, so step 2 reads it again. "Before" is the sweep without this change, which
lists every repository every pass and names no job. Forge calls of the sweep that named no job
(priority 1) in the 30 hours:

| Forge and repositories | Repositories changing every 10 minutes | Before (calls) | After (calls) |
| ---------------------- | -------------------------------------- | -------------- | ------------- |
| GitHub, 100            | 0                                      | 45,400         | 500           |
| GitHub, 100            | 1                                      | 45,937         | 500           |
| GitHub, 100            | 5                                      | 48,076         | 500           |
| GitHub, 100            | 20                                     | 56,104         | 525           |
| GitHub, 100            | 60                                     | 75,103         | 547           |
| GitHub, 700            | 0                                      | 48,300         | 3,500         |
| GitHub, 700            | 1                                      | 48,843         | 3,500         |
| GitHub, 700            | 5                                      | 50,154         | 3,531         |
| GitHub, 700            | 20                                     | 50,685         | 3,676         |
| GitHub, 700            | 60                                     | 50,685         | 4,249         |
| GitLab, 700            | 5                                      | 216,600        | 3,510         |
| GitLab, 700            | 20                                     | 216,499        | 3,647         |

The readings in the same runs. "First whole" is the time from the start to the first sweep that
published both readings, "never" where none did. "Withheld" is the sweeps that withheld a reading,
of the sweeps after that one. Before the change a sweep at 700 repositories on GitHub takes 28
minutes every time, so the 30 hours hold 65 sweeps where they hold 450 after.

| Forge and repositories | Repositories changing every 10 minutes | First whole, before | Withheld, before (sweeps) | First whole, after | Withheld, after (sweeps) |
| ---------------------- | -------------------------------------- | ------------------- | ------------------------- | ------------------ | ------------------------ |
| GitHub, 100            | 0                                      | 20 min              | 0 of 445                  | 16 min             | 0 of 445                 |
| GitHub, 100            | 1                                      | 20 min              | 0 of 445                  | 16 min             | 0 of 445                 |
| GitHub, 100            | 5                                      | 20 min              | 0 of 445                  | 16 min             | 0 of 445                 |
| GitHub, 100            | 20                                     | 20 min              | 0 of 445                  | 48 min             | 1 of 437                 |
| GitHub, 100            | 60                                     | never               | none whole                | 651 min            | 287 of 287               |
| GitHub, 700            | 0                                      | 868 min             | 0 of 34                   | 148 min            | 0 of 418                 |
| GitHub, 700            | 1                                      | 980 min             | 0 of 30                   | 152 min            | 3 of 417                 |
| GitHub, 700            | 5                                      | 1,288 min           | 0 of 19                   | 156 min            | 3 of 416                 |
| GitHub, 700            | 20                                     | never               | none whole                | 188 min            | 114 of 408               |
| GitHub, 700            | 60                                     | never               | none whole                | 450 min            | 334 of 343               |
| GitLab, 700            | 5                                      | 204 min             | 0 of 270                  | 144 min            | 0 of 415                 |
| GitLab, 700            | 20                                     | 294 min             | 0 of 245                  | 164 min            | 0 of 410                 |

The longest sweep was 28 minutes at 700 repositories on GitHub before and after. At 100 it was 242
seconds before. After, it was 240 seconds with 1, 5 or 20 repositories changing and 264 with 60,
and with none changing it was longer, 422 seconds: the sweep a day after the start, which lists
every repository again. On GitHub the issue poll sent 3 calls in the 30 hours before the change
and about 1,440 after: before, the sweep's unnamed searches kept the search quota under the
budget's reserve, and the poll, a named job, was held. On GitLab it sent 27,000 before and after.
The refresh of the shared listing sent as many calls as before at 100 repositories and within 10%
at 700.

The change has a cost at 100 repositories on GitHub: before it no sweep withheld a reading with up
to 20 repositories changing, and after it 1 of 437 did with 20 changing, because the sweep's calls
now wait their turn in the budget where they went ahead of every named job. What remains is step
2, whose details are priority 4 on GitHub's hourly quota: every sweep counted as withheld after the
change withheld the details reading, and the outcomes reading was withheld in 1 of the 408 sweeps
at 700 repositories with 20 changing, in 2 of the 343 with 60 changing and in no other row. With
60 changing nearly every sweep withheld the details.

Where step 1 is an ordinary API call this removes the largest single spender of section 3. On GitHub
it takes the same load off the search quota.

### 6.5 Calls per repository, before and after

| Path                             | Calls an hour for one repository                                                                                                                                                                         |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Today                            | 33 to 39 (on GitHub 18 to 24 REST calls and 15 search calls)                                                                                                                                             |
| Per repository, with 6.3 and 6.4 | about 18: open issue listing 6, open proposal listing 6, runbook revision check 6. 6 more for a repository with 100 open issues or more, and one readings listing when the repository's proposals change |
| GitHub, with 6.2 as well         | close to 0 for a quiet repository, if section 6.2 holds with minted tokens                                                                                                                               |
| Combined requests, GitLab        | at most 1.9 as built: 255 requests in the largest run for 800 repositories. About 1 at the largest sizes that were answered: 135 requests a run. Both are broken down below                              |

At the largest sizes that were answered one run for 800 repositories is at least 20 requests for
updated issues, 20 for in-progress issues, 37 for open proposals and 58 for head revisions. Those
sizes are 40 projects for open issues alone,
22 for open issues with open merge requests (used here for open proposals alone, which was not
measured), 14 for head revisions, which is calculated from the refused request of 20. The build sets
its sizes under the cut-off and with the filters it really uses (section 15), so the counts are
higher: with the sizes as built, 62 requests for either issue shape, about three times as many, 73
for open proposals, about twice as many, and 58 for head revisions, the same. One run is then 255
requests against 135, and at six runs an hour that is about 1.9 calls an hour for one repository.
Each shape is its own request: the issue shapes are sent by the poll in the agent, the proposal
shape by the broker's refresh. As the poll is built (section 6.8) it sends the `issues-unlabelled`
shape in place of "updated issues", at the same size, and the in-progress shape in every third
run, so its 124 requests a run for 800 repositories are 62 in two runs of three, and the 1.9 calls
an hour are about 1.6.

### 6.6 What the batch verb needs before a job calls it

The batch verb of section 6.1 was built with no caller. Four things stood between it and the
first job. They are changed together, and no job is moved onto the verb in the same change.

**One repository must not fail the request.** A combined request names up to 14 projects, and a
job sends several in one broker request. Before, a project GitLab answered null for failed the
whole request with a 404, after the earlier combined requests were spent. On an install with
2,000 repositories one deleted project, or one the token lost access to, would have stopped every
pass of every job that names it. Now that repository's entry is `missing: true` and the others
answer. On the per-repository path the forge's not-found (404) and forbidden (403) answers become
the same entry. A rate limit, a refused credential and a forge that does not answer still fail the
whole request: the next repository would meet the same refusal, and the job has to wait, not skip.
A job treats a missing entry as it treats a repository its per-repository call cannot read: it
does not count it as a repository with nothing in it. The issue poll makes its ordinary visit of
such a repository, and the visit's refusal names it (section 6.8).

The managed list still decides what may be named. The broker's HTTP layer refuses a name outside
it before the verb is entered, with one answer for every such name, and asks no forge. `missing`
is therefore never said of a repository outside the list, and it cannot be used to learn whether
one exists.

**The broker's own jobs could not send a combined request.** The readings sweep and the refresh
of the shared listing reach a forge through a read transport of their own
(`sweep_transport_for`), and it was built without the forge's GraphQL endpoint, so a combined
request from a job would have been refused inside the broker. It is now built with the endpoint
where the forge declares one: the same host, the same token, and the same CA and deadline
settings as before. A forge that declares none (Gitea) is unchanged. GitHub's read transport is
unchanged too: GitHub has no combined request.

**A caller could not ask for the saving alone.** On a forge with no combined request the verb
costs one call for each repository, which is what the job's own per-repository path costs. That
path also pages, and is where the "not modified" answer of section 6.2 would save calls, so a job
that calls the verb for every repository gains nothing there and can lose both. With `combined: "only"` in the request, a repository on such a
forge is answered `combined: false` and the forge is not asked. The job then reads that
repository as it does today.

**The poll's second question had no shape.** The issue poll asks each repository for open issues
that carry none of its skip labels: that is the new work (section 6.3). The four shapes could not
ask it, so the poll would have needed one ordinary listing for every repository with activity.
The new shape, `issues-unlabelled`, asks it: open issues carrying none of the labels in
`excludeLabels` (1 to 10 names), most recently updated first, `rows` rows a repository. The poll
learns for each repository whether such an issue exists (section 6.8). On GitLab it
is `issues(state: opened, not: {labelName: $labels})`, with the names sent as one variable.
Measured on gitlab.com: an issue carrying any one of the names is left out, and a request scores
as the other issue shapes do (3, plus 16 for each project, at 20 rows, with 1 to 10 names), so a
combined request names 13 projects.

Only a combined request answers this shape. GitHub's and Gitea's issue listings have no filter
for "none of these labels", and a per-repository call that filtered in the broker could return a
page with every row dropped, so the verb has no per-repository call for it. A forge with no
combined request refuses the shape with 501 before any call; under `combined: "only"` its
repositories are answered `combined: false`. The poll keeps its per-repository path there.

A self-managed GitLab from before the negated label filter refuses the request when it checks
it. The broker answers that with 501 `FORGE_FILTER_UNSUPPORTED`, a code of its own, so the poll
can tell it from a rate limit or a refused credential, stop asking the shape of that forge, and
list each repository as it does today.

Limits:

- A request that a forge refuses part of the way through returns none of the answers that came
  before the refusal. A job that must not lose them names at most one combined request's worth of
  repositories in a request (11 to 14 on GitLab, by shape).
- `missing` does not say whether the repository is gone or unreadable. GitLab does not say, and a
  forge's 404 for a private repository means either.
- A request that names a GitLab too old for the new shape's filter is refused whole with its
  own code (above), and the job reads those repositories one by one. The broker recognises that
  refusal by the forge's wording, within the first five error strings the transport keeps of the
  forge's answer (`_http_detail` in `providers/transport.py`). A filter error behind them is
  answered as any refused combined request is, with 502 `FORGE_CALL_FAILED`: still the whole
  request, and the job cannot tell it from another fault of the forge.
- A combined request needs one token that reads every repository in it. Each provider that
  declares a size holds one stored token for the whole forge, and the broker cuts requests within
  one forge, so a request never spans two credentials.
- `updated` in a batch row is to the second on GitLab, and to the millisecond in `issue-list` and
  `proposal-list`. A job that compares a batch row with a kept row from the per-repository path
  must compare times, not text. The place for that is the job's own comparison (the shared
  listing's "changed since" check, the stuck-work check's reading of `updated` in section 6.8), in
  the change that moves the job. The shared listing's check does so (section 6.7).

Upgrade order. The verb had no caller when these four things were changed, so that change alone
altered no job. For the changes that follow, of which section 6.8 is the first:

- A new job on an older broker. The older broker ignores `combined` and has no `missing`. The job
  tells by the answer: a broker that read `combined: "only"` sends it back at the top level of
  the answer, and an older one does not. On the older broker every entry is still a correct
  answer, each repository of a forge with no combined request cost one call, and a null project
  fails the request with a 404 `REPOSITORY_NOT_FOUND`. The job falls back to its per-repository
  path for that pass in both cases. The older broker does not know the new shape: it refuses an
  `issues-unlabelled` request with a 400 that carries no code ("shape must be one of ..."), with
  or without `combined: "only"`, and the job falls back to its per-repository path.
- An older job on a new broker. No older job calls the verb.
- The broker's own jobs run inside the broker image, so the read transport and the verb change
  together there.
- The operator, the console and the chart are not touched.

### 6.7 The shared listing's refresh on the combined request

**What it does.** The refresh of the shared listing (section 6.4) asks a forge that has a combined
request for open proposals that way first. GitLab is the one such forge. One request names up to
11 repositories and asks each for the open merge requests the install authored, 20 rows at most,
most recently updated first. Every other forge is listed one repository at a time, as before.

**Why.** One listing call a repository is 800 calls a pass for 800 repositories, and 2,000 for
2,000. The combined request is 73 and 182. At six passes an hour that is 438 and 1,092 calls an
hour in place of 4,800 and 12,000.

**How a pass runs.** The refresh sends the request itself, inside the broker, through its read
transport and under its own job name. It does not go through the `batch-list` verb's HTTP route,
which the issue poll calls (section 6.8). A pass has three steps:

1. A listing walk that a hold stopped part of the way goes on first, from the page it stopped at.
2. Each forge with a combined request is asked for its pending repositories, 11 a request, in
   the pass's order.
3. Every repository still pending is listed on its own.

**What one repository's answer does.**

| The combined request answers a repository with           | What the refresh does                                                                                                                            |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| fewer than 20 rows                                       | Stores them as the repository's listing. No other call.                                                                                          |
| exactly 20 rows                                          | Lists the repository on its own, paged to its end, at once. It may hold more than 20.                                                            |
| no answer (GitLab's null project: gone, or not readable) | Lists the repository on its own at once. That call's not-found or forbidden answer ends the refresh as it does today, with its connection state. |
| something that is not the promised shape                 | Stores nothing from it, lists the repository on its own, and sends that forge no more combined requests in this pass.                            |

**What a refused request does.**

- A rate limit from the forge, or a hold by the budget, stops the pass. Nothing more is asked in
  that run: the request is not sent again, and no repository of it is listed on its own, because
  that call would meet the same limit. The repositories keep what they had: their rows, their read
  time, and no failure counted. The pass goes on from them when the wait is over, as a held
  listing does ("What the shared listing does not do yet", section 15).
- Any other failure (the forge refuses the request, does not answer, or the read transport has no
  GraphQL endpoint) writes one warning. The repositories of that request, and the rest of that
  forge's in this pass, are listed on their own. The next pass sends a combined request again. So
  a forge that always refuses costs one wasted call a pass, not one a request.
- A credential that cannot name itself sends no combined request. Its repositories fail as they
  do today.

**Priority.** A combined request is the listing's job, priority 2, and counts as one call of the
quota. It names no job (priority 1) only when every repository in it is on its first refresh
since the broker started and the forge reports quota above the reserve, as a first listing does.

**A proposal the broker opens** while a combined request is in flight is kept with the answer the
request stores, as it is for a listing.

**Update times.** GitLab's combined request dates a row to the second, and its listing to the
millisecond. A repository can be read by either from one pass to the next. So the shared listing's
signal, and the readings sweep's comparison of its own listing with it, compare update times as
instants cut to the whole second, in UTC. A text that is not a time is compared as text. The rows
an answer carries keep the forge's own text, so a reader of `proposal-listing` that compares
`updated` must compare times too.

Limits:

- Two updates to one proposal inside one second, with a refresh between them, look like one. The
  next change to the repository or the sweep's daily pass corrects it. On a forge that dates to
  the second this was so already.
- The readings sweep's rule for a walk that stopped at its bound (section 6.4) compares a
  signal's time, cut to the second, with the oldest time the walk read. An open proposal the walk
  did not read, updated in the same second as that oldest row and after it, now counts as one the
  walk stopped before, so the sweep does not list the repository again for it. The repository's
  next change or the daily pass corrects it.
- Both requests ask GitLab for the `opened` state, so a merge request in GitLab's `locked` state,
  the moment it is being merged, is in neither answer, as before.
- A repository with 20 or more open proposals of the install costs the combined request and its
  own listing in every pass. When a hold stops such a listing, the repositories of the same
  request that were not listed yet are asked in a combined request again when the pass goes on.
- A repository GitLab answers null for costs one more call a pass, which says whether it is
  missing or forbidden. Section 7's bound on such repositories is unchanged.
- The requests of a pass are sent one after the other. The refresh's own request was not timed.
  At the 2 seconds measured for a request of a similar score (section 6.1), 182 requests take
  about 6 minutes of the 10-minute interval.
- Not measured: the request on a self-managed GitLab, on very large projects, and how its
  `updatedAt` rounds against `updated_at` on a live instance. The comparison assumes both cut the
  same instant, which is what the two formats say.

Upgrade order. The refresh, the provider and the read transport are all in the broker image, so
they change together. An older broker lists one repository at a time. Nothing an agent, the
operator, the console or the chart reads changes: the `proposal-listing` answer has the same
fields, and on GitLab its `updated` is to the second for a repository the combined request read.
A broker restart reads every listing again, as before. Rolling back the broker image goes back to
one call a repository.

### 6.8 The issue poll asks the combined request

**What.** The walking poll puts its second question, "which repositories hold an open issue with
none of the skip labels", to the batch verb's `issues-unlabelled` shape. A repository the forge
answers with no row has nothing to pick up, and the poll does not list it. A separate check, every
30 minutes, asks the `issues-labelled` shape for the in-progress label and escalates the claims
left stuck. Both are in `resolver.py`; the scan gate (`github_scan_gate.py`) says when.

**Why.** On the per-repository path a quiet repository costs one forge call in every visit. With
2,000 repositories that is 2,000 calls a round, and most of them answer "nothing". One combined
request asks 13 repositories for one call. The poll remembers nothing between runs to do this: it
asks the forge the question it has, in every run.

**The request.** One broker request names up to 13 repositories of one forge
(`POLL_BATCH_REPOS`, one combined request's worth on GitLab for either issue shape), the 7 skip
labels in `excludeLabels`, `rows: 1` and `combined: "only"`, under the job name `issue-poll`. One
row is enough: it says the repository has work, and the listing that follows reads it. The poll
tells a forge by the host in the repository's name; names with no host are one forge. The sorted
names of a forge are cut into sets of 13 once, when the run begins, and a visit asks for the set
its repository is in. So which names share a request, and how many requests a run sends, do not
depend on which of the visits made at once asks first.
A repository is asked once in a run. One request is in flight on a forge at a time, and the visits
of a set wait for the answer they share.

**What each answer leads to.**

| Answer for a repository                        | What the poll does                                                           |
| ---------------------------------------------- | ---------------------------------------------------------------------------- |
| No row, and `complete: true`                   | Nothing to pick up. No listing. The walk counts the repository as answered.  |
| A row, or `complete: false`                    | The visit the poll has always made: one listing, or the two filtered calls.  |
| `missing: true`                                | The same visit. Its refusal names the repository unreachable, as before.     |
| `combined: false`                              | The same visit. The forge has no combined request and was asked nothing.     |
| The request refused for rate limit             | The forge is asked nothing more in this run, by a request or by a visit.     |
| The request refused for anything else          | The same visit, for every repository of that forge, for the rest of the run. |
| An answer that is not one entry for each name  | As a refusal for anything else.                                              |
| No `combined: "only"` at the top of the answer | The entries are used. The forge takes no further request in the run.         |
| Every entry of the answer is `combined: false` | The forge takes no further request in the run: one broker request, no call.  |

"Anything else" covers a GitLab that refuses the filter (501 `FORGE_FILTER_UNSUPPORTED`), a broker
from before the shape (a 400 with no code), a broker with no such route, a forge fault (502) and a
broker that cannot be reached. In each case the poll lists those repositories as it does today, so
a refusal the forge would give a listing is reported by that listing, with its own code. The next
run asks again: one request for each forge (up to five in a run that makes a stuck-work check,
which sends five at a time), which is how an upgraded GitLab or broker is found.

A rate-limit refusal is not tried again in the run. The repositories of that forge answer as a
repository whose listing was refused for rate limit does: the walk leaves their quotas behind
(section 7) and the next run starts with them. A forge with one quota for the whole host costs one
refused request in a run (up to five when the stuck-work check meets the refusal), where the per-repository path costs one refused call for each first
segment of its names.

**Stuck work.** A claim left in progress for two hours is released by the stale sweep, which was
part of every visit. A repository the combined request answers with no row is not visited, and an
issue in progress carries a skip label, so that request never shows it. The stuck-work check
covers it:

- It runs every 30 minutes, counted from the start of the check before. The interval is one named
  constant in the scan gate (`ISSUE_POLL_STUCK_CHECK_EVERY_S`). The gate asks for a check in the
  run whose time limit ends 30 minutes or more after the last check began, so a tick that comes a
  few seconds early is still the third.
- A check begins only after a run in which the combined request left a repository unlisted. Where
  it leaves none (a forge with no combined request, a GitLab that refuses the filter, a list in
  which every repository has work) every repository is visited and swept, and no check is asked
  for. A check under way goes on whatever the last run counted.
- It goes through the sorted list once, before the walk, with the `issues-labelled` shape for the
  in-progress label, 20 rows a repository, 13 repositories a request, five requests at a time.
- A repository that answers fewer than 20 rows has shown every claim. The stale ones are escalated
  from those rows, with the same comment and label move as today and no listing. A repository
  that answers 20 may hold more, and takes the stale sweep's own listing.
- It may use a quarter of the run's time limit (`POLL_STUCK_RUN_SHARE`, 2 minutes of 8), and one
  set of requests is waited for 20 seconds longer. A check that time stopped, or a rate limit, or
  a request that did not end, goes on in the next run from the last repository before the first
  set it did not finish. The gate keeps that name in the poll's position file.
- A forge with no combined request is passed: each of its visits sweeps, as today.
- A forge that refuses a request of the check for anything but a rate limit has its repositories
  swept by the check one by one, with the stale sweep's own listing: the walk lists that forge
  one by one in the run and may not reach them.
- A combined request of the check that answers after the check has ended starts no escalation. A
  repository whose sweep had begun by then is finished, its other stale claims included.

So a stuck claim in a repository with no other work is released within 2 hours and 30 minutes,
plus the runs a check needs to finish, where it was 2 hours and one round of the walk.

**Who decides that the poll asks.** The resolver runs from the sandbox image and the scan gate
from the agent image, and the stuck-work check needs both. So the resolver asks the combined
request only when the gate hands it `--combined`, and the gate hands it only to a resolver whose
last walk report carried `combined`: how many repositories the combined request left unlisted,
which every walking run of this resolver reports (0 in a run that was not handed the argument).
`--stuck` asks for a check and `--stuck-after` says where to go on. The position file keeps three
values for this: `combined`, the last report's count, `stuck_at`, when the last check began, and
`stuck_after`, where a check under way got. They are not part of the walk's place: a run whose
card was not filed still saves them, and a run with no walk report forgets them. So the first run
after an upgrade reports, the second asks the combined request, and the third makes the first
check.

**What does not change.** The plain poll a worker runs (`poll` with no argument) asks no combined
request and prints what it printed. The walking poll's answer is the same for the same
repositories and issues: the status, the issue chosen and the unreachable repositories. Its walk
report gains `combined`, and `stuck` in a run that made a check; only the gate reads the report.
The gate's chat lines are unchanged. On a forge with no combined request (GitHub, Gitea,
Bitbucket) a run sends one broker request for each forge (up to five in a run that makes a
stuck-work check), which is answered at no forge call, and
then lists every repository as before.

**Limits.**

- The combined request is used on a forge only while the provider declares a size for the shape,
  which is GitLab today.
- A repository with work still costs one listing a run, for as long as its issues are left
  untaken.
- The stuck-work check has one place in the sorted list. A forge that keeps refusing for rate
  limit holds the check in front of its repositories, and the forges after it in the list wait.
- A request of the check that never ends costs each run up to 2 minutes and 20 seconds until it
  ends. A request that the broker's own deadline ends is a refusal, and the check goes on.
- A check that is due waits for a run that follows one with a repository left unlisted. On a list
  that mixes forges, where one run can see only repositories that are listed one by one, a check
  can begin a few runs late.
- The check asks every repository of a combined forge, also the ones with work, which their visit
  sweeps anyway.
- `updated` in a row of the check is to the second (section 6.6). The check compares it as a time.
- A request of the check that is refused for anything but a rate limit costs one listing for each
  repository of that forge in the rest of that check.

**Calls.** For 2,000 quiet repositories on one GitLab a run sends 154 combined requests, and 154
more in the run that makes the check: 1,232 calls an hour, where the per-repository path makes
2,000 calls for each round of the list. Sent one at a time at the 2 seconds of section 6.1, 154
requests take about 5 minutes of the run's 8. Not measured: the time of a request with one row a
repository, which is expected to be shorter.

**Upgrade order.** The agent image carries the gate and a resolver; the sandbox image carries the
resolver that runs; the broker serves the verb.

| Gate (agent image) | Resolver (sandbox image) | Broker           | What happens                                                                                                                                                      |
| ------------------ | ------------------------ | ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| New                | New                      | New              | As this section says.                                                                                                                                             |
| New                | Older                    | Any              | The walk report has no `combined`. The gate hands the resolver neither argument, and the poll is today's.                                                         |
| Older              | New                      | Any              | The gate never hands `--combined`. The resolver asks no combined request, and every visit sweeps, as today. The gate ignores `combined` in the report.            |
| New                | New                      | Before the shape | Each run sends one request for each forge, refused with a 400 at no forge call, and lists each repository as today. No repository is left unlisted, so no check.  |
| New                | New, then put back       | Any              | The older resolver refuses the argument once. The gate runs its plain poll for that run, as it does for any argument it does not know, and forgets the arguments. |

The operator, the console and the chart are not touched. No setting turns this on or off.

## 7. Each job after the change

**Issue poll.** Every 10 minutes, priority 2, over the managed repositories, as section 6.3
describes. On GitLab it is the `issues-unlabelled` shape in every run, a follow-up listing for each
repository it answers with a row, and the `issues-labelled` shape every 30 minutes for the claims
left stuck (section 6.8). Elsewhere it is one listing of open issues per repository, five repositories at a time,
with a saved position and a time limit of 8 minutes a run. At the measured 0.8 to 1.4 seconds a
call that is 1,700 to 3,000 calls a run, so on such a forge the quota and not the clock sets the
lag at 800. The walking run's timeout is a fixed 585 seconds (`RESOLVER_TIMEOUT_S`): that limit,
60 seconds to finish and 45 for the hop into the sandbox. The timeout of 300 seconds times the
repository count stays, as `RESOLVER_PLAIN_TIMEOUT_PER_REPO_S`, for the plain poll the scan gate
runs when the resolver in the sandbox does not know the walk.

The walk is built, on every forge. On GitLab the combined request answers inside it (section 6.8):
a repository with nothing to pick up costs the walk no listing. The scan gate keeps
the walk's place in `github-repo-watcher/issue-poll.json` under the profile home and hands it to
`resolver.py poll --walk`, which sorts the list, continues after the saved name, asks five
repositories at a time, names its calls `issue-poll`, and stops at 8 minutes. A repository still in
flight 20 seconds after that is left unfinished and visited again, so the run answers inside its
hop into the sandbox. One set of visits is waited for 4 minutes at most. A repository still in
flight then is left unfinished too: the position, or its quota's place, stays at it, its quota is
not visited again in that run, and the run goes on with the other quotas. Where it is the position
that stays, it does not move again in that run, so the next run visits what this one went on to a
second time; where it is a quota's place, the position goes on moving. The saved
place keeps up to 8 repositories left unfinished. A run that is handed one and leaves it unfinished
again passes it: the position moves beyond it, the answer names it unreachable as it names a
repository that refused, and the next round visits it again. Where that run does not move beyond it,
because the position stays at a repository in front of it or its quota's place stops at one, it is
not named and stays handed on. Only a visit waited for the whole 4
minutes counts, the first time and the second: one the end of the run cut short is neither kept nor
passed, and a kept one stays kept. So a repository whose visit never ends costs, in each round, half
a run twice and the second visits of what the first of those runs went on to, and is reported each
time it is passed. Each repository takes the one listing of section 6.3, or the two filtered calls
while the saved place names it large, with that section's test listing every sixth visit. A run
chooses the best issue among the repositories it saw, by the poll's own
ranking, so a run that saw the whole list chooses as today. A run files one card and the position
moves past every repository that answered, so while runs see part of the list a repository holding
several new issues gets one card each time the walk comes round to it, one a round and not one a
run: with 60 repositories and runs that visit 10, three new issues in one repository are carded at
runs 1, 7 and 13. The gate saves the place once it has filed the run's card. When the card is not
filed, because the board is unavailable or the card cannot be made, the place stays where that run
started, so the next run lists the same repositories and finds the issue again; a gate that stops
between the poll and the save leaves it there too. After three runs in a row whose card was not
filed, the next one lets the place move, so a card the board never takes does not hold the walk, and
the issue is found when the walk comes round. A place kept that way drops what that run reported of
quotas left behind and repositories left unfinished, and keeps what it learned about a pause. Each
of those runs visits the same repositories, so one that it passes, or that refuses, is waited for
and named again in each: up to four lines for one passing. When
the saved place cannot be written, every run starts where the last saved place says, the script logs
a line each run, and repositories beyond one run's reach are not listed until the volume is
writable. The `poll` a worker runs in the skill's
first step takes no argument and answers as before: it visits the whole list in the declared order
and names no job, now five repositories at a time. So after a run that saw part of the list, the
card can name one issue and the worker's poll answer with another, of higher priority, from a
repository that run did not see. Two such runs one after the other can file cards for two issues,
and both workers' polls then answer with the same issue; the claim does not check for a claim
already made, so both can take it.

A rate-limit answer does not stop the walk. The quota that gave it is left behind: the walk passes
its repositories and goes on with the other quotas, and the saved place keeps, for up to 32 quotas,
the repository to continue at and the last one the walk had still to visit. The quota is read from
the repository's name: its owner, under its host when the name has one, in lower case as the budget
keeps it. The name does not say which forge a host is (a GitHub Enterprise Server host is named
`host/owner/name` like any other), so the poll never takes two quotas the budget keeps apart for
one. On a forge with one quota for the whole host, each first segment is left behind on its own.
They draw on the one allowance in turn, as the next paragraph says, and each one a run reaches after
the allowance is spent costs that run one refused call.

Each run starts with the quotas left behind, one repository at a time until one finishes and five
after that, so a small allowance is not spent on five visits that all stop half way. They have half
of the run's 8 minutes before the walk goes on, so a quota with room is not kept waiting by one with
a long place and a small allowance. The walk's own position moves in every run but three kinds (the
saved place also stays where a card was not filed or the gate stopped before the save, as above): one that
leaves a repository unfinished at the position, where it stays, one that has 32 quotas left behind
already and meets a rate-limit answer from another quota at the first repository it visits, and one
in which every quota is left behind, so the walk has no repository to visit and ends where it began
while the places of those quotas move. A visit for a quota left behind that began near the end of
that half and did not end is waited for 4 minutes at most, which ends before the run's limit, and the walk still
makes one set of visits after it, so the position moves. The run
after one that left a repository unfinished visits that repository again and passes it if both runs
waited the whole 4 minutes for it. A run in between in which the rate limit answers for that repository leaves
the count as it was. While the half of the quotas left behind ends later than 260 seconds into
every run, a repository at the walk's position whose visit never ends is never counted as waited for
the whole 4 minutes, and the position stays at it for as long as that lasts. The time the walk leaves
over goes back to the quotas left behind that have not refused in that run. They take turns, and the
saved place keeps whose turn it is: when a rate limit answers for one of them in a run, the next run
starts with the one after the first that got an answer in that run, whether or not time also stopped
the run among them, so first segments under one host quota are listed in turn and the first of them
does not spend the allowance in every run. When only time stops a run among several of them, the
next run starts with the one after the last it went on with. A run in which a rate limit answered
and none of them got an answer leaves the turn as it was, unless time stopped it among them too. With 32
quotas left behind, the walk stops at the next one that refuses. A quota that finishes its place in
its half of the run is in the walk again in the same run, and the repositories of it that run
already got an answer from are not visited twice. One that finishes it in the time the walk left
over is in the walk again from the next run.

Of a stale claim's two writes only the comment names the job: the label move that follows it cannot
be held. No such pair is begun once the run's 8 minutes have passed, and the run waits for one under
way before it answers, up to 40 seconds past the limit. A visit the run left unfinished keeps the
job's name and that limit until it ends, and the process exits with the answer's code without
waiting for it. The walking poll does not read the comments of the issue it chose: the gate does not
use them.

A run in which the rate limit answered and no repository did posts nothing. When runs have ended
that way for more than an hour, none of them more than 30 minutes after the one before, the gate
posts one notice that the issue resolver is paused and resumes by itself, and nothing more until a
run gets an answer from a repository. A stopped run that comes more than 30 minutes after the last
one, because the job was suspended or the poll could not be asked in between, starts the hour again.
So does one whose saved time is later than the clock, because the clock was set back.
A run in which no repository answered and the rate limit did not either, every visit left
unfinished, neither ends the stop nor counts towards the hour. A run the rate limit kept from
some repositories is the budget at work: it never answers with the poll's fault, whatever the
repositories it did reach said, and at 700 repositories most runs end that way. A repository that
refuses for another reason is still named as unreachable. A run its time limit alone stopped, in
which every repository it reached refused, answers with the fault as a whole pass does, and says
how many of the managed repositories it reached, whether the refusals share one sentence or differ.
The gate does not post that as the resolver not running: its line says the resolver could not
list issues this run. The line is posted again by each run that ends that way.

The agent pod and the shell sandbox each carry a copy of the resolver, and the gate's is the agent
pod's. When the sandbox's copy is one release older and refuses the walk's arguments, the gate asks
for its plain poll for that run and keeps the saved place.

**Pull request conversation sweep.** Reads the shared listing for the install's open proposals and
visits those whose update time is newer than the sweep's last complete visit. A visit is complete
only when every request in the conversation was handled. Today the sweep re-reads every proposal
every tick, and that is how it comes back to a request it deferred past its cap for one tick, held
because write access could not be determined, or could not load. So the sweep keeps, per
proposal, the update time of its last complete visit, and a proposal with anything left over is
visited again on the next tick whether or not its update time moved. Priority 2 for the visits. The
identity lookup the sweep makes for every repository on every tick today goes: the broker already
knows the install's login for the listing's author check and answers with it. Because the listing
is refreshed every 10 minutes and the sweep runs every 10 minutes, a new comment is seen up to 20
minutes after it is written, against 10 today. Section 15, "What the conversation sweep does so
far", says which parts of this paragraph are built.

**Readings sweep.** Step 1 lists a repository only when section 6.4 says so. Step 2 keeps its cap
of 1,000 calls an hour. Once the sweep has read a repository whole, step 1's listing is priority 2
(`readings-listing`) and step 2's per-proposal reads are priority 4 (`readings-sweep`); before
that its calls name no job (section 6.4).

**Incident pull request count.** Reads the shared listing and makes no forge call of its own. The
count is the incident branches in each managed repository's latest listing, when none is more
than a day old, plus every reservation in its own table that is not yet released. One thing
changes in what is counted: the listing holds proposals the install authored, so a pull request
someone else opens from a branch with the incident prefix no longer counts; the limit is on the
install's own.

The reservation table keeps its columns. A reservation is made before the triage starts, when no
repository is known yet, so it cannot name one. It is released as today when a listing shows its
branch (the pull request is then counted from the listing), when its pull request card is done
or archived, or when its triage did not start. That holds for a pull request opened in a
repository the broker cannot list (section 7) too: the broker adds the pull request to the rows it
last knew of that repository, the answer carries those rows, and the count reads them as it reads
a listing. The time-based release
(`TRIAGE_PR_RESERVATION_MAX_S`) gets one more condition: it applies only once every managed
repository that has a listing was listed after the reservation was made. Without that, an old
listing could miss the reservation's pull request at the moment the reservation is dropped. The
release for a done or archived card has the same condition: the card opened no pull request after
the oldest listing was read. A listing kept through failed refreshes is left out of both
conditions, and so is one kept from before its repository grew past what a refresh reads. The first
answers with the count of failed refreshes in `failures` and the second with the reason
`too_many_open`, and the broker adds each pull request it opens there to the kept rows, so one
repository whose refreshes fail, or that no refresh reads to its end, does not hold the
reservations of every other repository's settled cards.

The count accepts no listing older than that same time limit, one day: it asks `proposal-listing`
with `maxAge` of a day, and a repository listed longer ago is answered "unknown", so the count is
unknown. Without that, a listing that stopped refreshing would keep every later reservation for
good, since none is ever older than it, and each incident would be held at the limit with no word
that the count is stale.

An old listing can over-count, by a pull request a person merged or closed since. A repository
the broker cannot list over-counts the same way and for longer: the rows the broker last knew of
it stay until a refresh succeeds or it leaves the managed list, so a pull request merged or closed
there meanwhile still counts. A listing that is old for another reason still holds the reservation
of every settled card: one whose refresh a hold on the budget keeps back. Those reservations count until that listing is refreshed
or is a day old, when the count is unknown. The count under-counts in six ways. Two last until the next
refresh that succeeds, which in a repository that cannot be listed, or whose listing is kept through failed refreshes or from before the repository grew past what a refresh reads, is not the next one. One is a pull request reopened since the listing. The other is only in a repository with more than one page of open pull requests: the pages are read by
number with no snapshot, so a pull request merged or closed between two page reads moves the rows
after it up by one, and the open pull request that crosses the page boundary is skipped by that
refresh. A listing that a hold stops between two pages goes on from the next page when the hold
ends, so the time between its page reads, and with it the chance of a skipped row, grows by the
hold. The third is a broker restart. The last known rows are in the broker's memory and are not
written to disk, so after a restart a repository that still cannot be listed has none: it counts
as holding no open pull requests until a refresh lists it, and the incident pull requests open in
it are not counted. A pull request the broker opens there after the restart is added again, and so
is one it opens in a repository no refresh has reached yet: one that joined the managed list since
the last pass, or one the pass after a start has not come to. The fourth is a repository that
leaves the managed list and comes back. Leaving drops its last known rows, so if it is added back
while the forge still cannot list it, it counts only the pull requests the broker opens there from
then on, until a refresh succeeds. The fifth is a pull request the forge made whose create
answer the broker never got: it is not added to the last known rows, and in a repository that
cannot be listed nothing repairs that until a refresh lists it. The same holds in a repository
whose listing is kept through failed refreshes, or from before the repository grew past what a refresh reads, once the card that opened it has settled. The sixth is a pull request the broker opens in a repository no refresh has reached yet, at a moment the managed list cannot be read: it is not recorded, and it is counted only once a refresh of that repository succeeds. So the install's limit holds on a slow forge and under a
hold, except in those six ways. Triages that start together do not add a seventh: one claim at a time reads the listing and acts on it, so no claim releases a reservation or counts on an answer older than one another claim already acted on, and a broker that does not answer holds each waiting start for up to the 10 seconds a read may take for each claim ahead of it.

A refresh is one call for one repository's open proposals, or one call a page where a repository
has more than a page of them. The first refresh for each credential after a start also makes one
identity call, to learn the login whose proposals are the install's. It ends in one of four ways:

| The call's outcome                                                                                               | What the broker does                                                                                                                                                                                                                                                                                                                                          |
| ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The forge returns the list                                                                                       | Stores it as the repository's listing and clears its count of failures                                                                                                                                                                                                                                                                                        |
| No usable answer: a timeout, a connection error, a server error from the forge, or an answer that cannot be read | A failed refresh, counted. A repository that has a listing keeps it, unless the listing is older than a day and this is at least the third failure in a row, when it ends; one with no listing that the broker is not already counting at its last known rows answers `read_failed` until its third failure in a row, when it is counted that way (section 7) |
| The forge refuses the repository as missing or not readable                                                      | Not a failure: the repository has no listing from then and is counted at its last known rows at once                                                                                                                                                                                                                                                          |
| The forge refuses for rate limit, or the broker holds the call                                                   | Not a failure: the repository stays as it was and is tried again                                                                                                                                                                                                                                                                                              |

One failed refresh has its own reason, `too_many_open`: the repository holds more open pull requests
than a refresh reads to their end. The Gitea adapter reads 20 pages of 50 and needs an empty page to
know the list ended, so it reads a repository to its end up to 950 open pull requests, and fewer on a
Gitea whose pages are smaller than 50; the `limit` it reports is 1000 either way. On every forge the
refresh itself stops after 100 pages of 100. The forge answered, so this is not counted as a
failure and the repository never answers `none` for it. The broker logs one warning when it
starts and one when the repository is listed again. What the repository answers depends on whether it
had a listing before. With none, or with one older than the caller accepts, the answer is "unknown"
with that reason, the number of rows the refresh reads and a sentence saying so. With a listing from
before that the caller still accepts, the answer stays "listed" with those rows and their read time,
and carries the same reason and number with a sentence saying the rows are from the last listing
before and are not refreshed.

Three cases have no usable listing. In the last two the broker cannot list the repository, and
the repository is counted at its last known rows: the rows of the last listing it had since the
broker started, with every proposal the broker itself opened in it since. The broker answers
`none` with those rows, and the count reads them as it reads a listing. A repository never listed
since the start has only the rows of the pull requests the broker opened in it. A refresh that
succeeds replaces the rows with the new listing, and a repository that leaves the managed list
loses them: added back while it still cannot be listed, it starts again with no rows.

- after a broker start no repository has been listed yet. The first refresh of each repository after
  a start runs as priority 1 while the forge reports more quota left than the reserve, and as
  priority 2 otherwise. So the pass never spends the reserve, and a broker that keeps restarting
  cannot either. The pass is one call a repository on the per-repository path, and one identity
  call for each credential, and takes a few minutes at 800. Until a repository is listed the count is unknown, so a restart when the quota is
  already at the reserve leaves the count unknown until the reset. That is the one case in this
  design where an incident's pull request waits on the quota;
- a repository the forge refuses as missing or not readable, by the provider's error code and not
  the HTTP status (GitHub also answers a rate-limit refusal with 403), is counted at its last
  known rows from that refresh on;
- a repository that fails three refreshes in a row, each in a separate pass, for any other reason
  is also counted at its last known rows when it has no listing the count accepts (a rate-limit
  refusal or a broker hold is not a failure, and leaves the repository unknown), so one repository
  that keeps timing out among 800 does not stop every incident's pull request. That is a
  repository never listed since the start, and one whose last listing is older than the day the
  count accepts: the broker ends that listing at the failed refresh, or the read of the listing,
  that first finds it that old, keeps
  its rows as the last known ones, and the repository answers `none` with the reason
  `failed_refreshes` from then until a refresh succeeds. A listing
  the count still accepts is kept through a failure. A listing that is old with fewer than three
  failed refreshes in a row, because the pass is held, is kept too and leaves the count unknown.

The last two cases are bounded together. Today a count that cannot be read is taken as the limit
reached (`TRIAGE_PR_UNCOUNTED_AT_LIMIT`), so a forge outage cannot lift the install's limit. That
has to stay true. A few repositories that were renamed, removed or lost their access do not look
like an outage; many at once do, and so does a lost credential. So repositories are counted at
their last known rows only up to a bound: a tenth of the managed repositories, at least three for a smaller install,
and never as many as half. Past the bound the count is unknown.

| Managed repositories | Most counted at their last known rows      | Why                                                                     |
| -------------------- | ------------------------------------------ | ----------------------------------------------------------------------- |
| 1 or 2               | 0                                          | one unreadable is already half or all; it cannot be told from an outage |
| 3 or 4               | 1                                          | fewer than half                                                         |
| 5 or 6               | 2                                          | fewer than half                                                         |
| 7 to 39              | 3                                          | a floor, so one or two bad repositories never block                     |
| 40 and more          | a tenth, rounded down (6 at 64, 80 at 800) |                                                                         |

The broker keeps the list of the repositories it cannot list, each with the reason and the time
it was first counted so. The list and the last known rows are in memory; after a start the list is
built again and the rows are not. A
repository that enters or leaves the list writes one warning to the log, with its name and the
reason, and the size of the list is a metric, so an alert can fire before the bound is reached. When
a repository has been on the list for a day, on an install whose incident count runs, the agent posts one chat notice that names it and asks
for the list or the access to be corrected: one notice for a repository, not one for each refresh.
One round of notices names at most five repositories and counts the rest in one line that points at
the broker's log, and a round of more than one repository says what the broker does with them and
what an admin can do once. When the list goes past the bound after a notice, the agent posts that
automatic incident pull requests are on hold, at most once a day however often the bound is
crossed. It posts nothing when the hold ends: the hold line says the hold ends by itself. The log
says when the list goes past the bound and when it comes back within it.
Unknown is handled as a
missed deadline is today: no pull request for that incident, the note in its thread, the warning
in the log, and a new counter (section 9). The 10-second listing loop and
`TRIAGE_PR_LIST_MAX_PAGES` go away.

**Runbook lookup.** Split in two. A background job in the agent keeps the runbooks of every managed
and context repository in a folder on the agent's volume: every 10 minutes it asks, through the
batch verb, for each repository's head revision, and takes a fresh snapshot only of those whose
revision moved. The revision check is priority 3. Snapshots are git transfers outside the budget, so
the job bounds them itself: a fixed number a run, the rest on the next run, with the first pass over
a large install spread over several runs. A lookup searches that folder and calls the forge for
nothing. It still searches every repository. Its answer already cites the revision each runbook came
from; it now also says when the folder was last refreshed, and a repository never yet downloaded is
listed as not searched instead of silently missing. A repository with no runbooks is remembered as
such against its revision, so it is not downloaded again until it changes. On GitLab the
head-revision request fits 14 projects; `lastActivityAt` fits 100 but may lag a push, so that is
measured before choosing (section 15).

**Fleet audit, declared-intent search.** Reads the same kept folder. Today each audit run with
declarable checks copies, for every context repository (and for the GitOps repository when the audit's workspace
is not a checkout of it), the `.kube-agents/` directory and then each path its intent file names, or the whole tree under the
script's caps when there is no usable intent file. The background job keeps those same files for
each repository beside its runbooks, at one revision, and takes them again only when the revision
moved. The search reads the folder and records each repository as `owner/name@sha` from the kept
revision. A kept copy is of one revision, so the case where a repository moved between two copies
and was not searched goes away. A repository not yet downloaded, or one the caps stop, is left out
of the searched list as a failed copy is today, and the audit withholds its declarable postures as
today.

**Memory scans.** Unchanged; they already rotate three repositories a tick. Their calls are
priority 4.

**On-demand scans over every repository.** Unchanged in shape, priority 4, with a saved position.
Named with a repository they are priority 1.

**Post-merge follow-ups.** The `post-merge-check` job runs every 5 minutes. For a fix that merged on
its own and is still broken it runs the step-down in the shell sandbox: a revert pull request and,
with auto-merge on, a deny rule. A step-down that fails is run again on later runs, 5 attempts in
all, and then the fix gets one comment that says the step-down stopped. Every failure used to count
as an attempt. A forge that refused for rate limit for 20 minutes used all 5, and the revert was
never opened.

A rate-limit refusal no longer uses up an attempt. The step-down script answers
`code: FORGE_RATE_LIMITED` when rate-limit refusals were the only failures of its run. The job reads
the code, never the message text. It leaves the count of attempts as it was, keeps the answer in the
record's `followup_detail` column, and runs the record again on the next run, 5 minutes later.
Nothing is tried twice inside one run. The offer of auto-merge runs through the same code and follows
the same rule.

A refusal that carries a time to try again is honoured: the script answers it as `retryAt` (epoch
seconds) and the job does not run the record before it. No refusal on this path carries a time
today. Only the broker's hold names one (`retry_at`); the step-down's calls name no job, so they are
priority 1 and the broker never holds them, and a refusal by the forge itself reaches the sandbox
with the code and no time. Until the broker passes the forge's own wait on, the wait is the next
run.

Two rules keep the refused records from costing the others. A run acts on at most 20 records,
newest first. Records whose last answer was a rate-limit refusal are run after all the others in the
run, so they cannot fill the 20 ahead of an older record that would succeed. And after one
follow-up is refused for rate limit, the other records of the same repository are not run in that
run: they stay as they were, with no attempt counted, and the refusing forge gets one follow-up a
repository a run. Each refusal by the forge makes the broker hold the background jobs for longer
(section 5), so fewer refused calls also means a shorter hold. Two repositories that share one quota
are still asked once each.

The limits stay. A failure of any other kind, or a run with one rate-limit refusal and one other
failure, counts as an attempt, and 5 of them end the step-down. An outcome more than 1 day old is
given up with the comment whatever the count, so a forge that refuses all day costs at most 289
runs for one fix. A time to try again that lies past that day does not move the day's end.

No table changes and nothing is migrated. The agent image and the sandbox image can roll in either
order. A sandbox script from before this change reports no code, so the job counts every failure
as it did. A new sandbox script under an agent from before this change adds two keys the job does
not read, and every failure counts as it did.

**Preflight printout.** `gitops_preflight.py` prints the whole managed list in three places: the
`REGISTERED:` line of its default form, the `(registered: ...)` part of the refusal that `--repo`
gives for a name that is not registered, and the `MANAGED:` and `CONTEXT:` lines of `--list`. The
first two print the count and the first 50 names instead, and a new `--filter <text>` prints the
names that contain the text. `--list` keeps its lines whole: it is the answer to "which
repositories do you manage", the registered eval case for that question requires it, and
`deploy/docker/patches/kanban_verified_claims.py` parses it. What changes is the instruction text
that has the agent run `--list` to check one repository (in `SOUL.md`, `agents/platform/AGENTS.md`
and the skills): it asks `--repo <name>` or `--filter` instead, so the whole list, about 25 KB at
800, is read into context only when the whole list is the question. The claims check takes its
state from a recorded `--list` call today, so in the same build pull request it learns to take it
from the default and `--repo` forms as well. This is a change to text the model reads, so that
pull request carries an eval case (section 12).

**Preflight and a rate limit.** `gitops_preflight.py --repo <name>` sends one read through the
broker to learn whether the repository answers. The read names no job, so it is priority 1: the
broker never holds it, and only the forge can refuse it for rate limit. Such a refusal used to end
the check at once with the `BROKER_UNAVAILABLE` line, which tells the agent to block the card for
a person's input, though a rate limit needs a wait and no person. The script now waits 60 seconds
and sends the same read once more, and prints the line for the second answer, whatever that answer
is. The refusal carries no time to wait when it reaches the sandbox, so the wait is fixed: 60
seconds is what GitHub asks for a refusal that names no time, and it is the broker's first hold
after one. There is one more read and never a third, because each refused read lengthens the hold
the broker puts on priorities 2 to 4. The terminal tool ends a command at 180 seconds, so the wait
starts only when it and a second read that takes its full 60 seconds would still end within 170
seconds of the script's start; otherwise the script answers at once as before. No printed line and
no instruction text changes. What stays as it was: a rate limit that lasts longer than the wait,
such as a used-up hourly quota, still prints `BROKER_UNAVAILABLE` and blocks the card for a person.
Ending that needs a new line and new instruction text, which the model reads, and so an eval case.
The script runs from the sandbox image, so the change arrives with that image alone and needs no
upgrade order. An install whose operator does not yet set the terminal's limit to 180 seconds runs
its terminal at 60 seconds, and there a wait is cut by the terminal before the line prints.

### Answers that print one row for each repository

Some scripts print one row for each repository into text the model reads, the quiet repositories
included. At 2,000 repositories that is tens to hundreds of kilobytes in one answer. It costs
tokens, and the rows that matter are harder to find among the rest. One rule covers these answers:

- A list of 50 repositories or fewer prints exactly what it printed before, byte for byte. The
  number is a named constant in each script (`FULL_LIST_MOST`).
- Over 50, every repository that needs attention is still printed, however many there are.
  Nothing is capped, paged or dropped. Only the rows that say "nothing to do here" give way to one
  count, with the totals beside it, for example "2,000 repositories checked, 120 need attention;
  1,880 repositories checked and quiet".
- `--all-repositories` prints every row as before, for when the agent or a person needs every name.
- The script still checks every repository. Only the printed text changes.
- A row counts as quiet only when it plainly says there is nothing to do. An error, a repository
  that was skipped or not read, a warning and a partial read are all attention rows.
- An answer a program parses is not changed unless every reader changes with it.

The count is on the rows of the answer, not on the install's `managed_repos` length, so an answer
that also covers context repositories counts those rows too.

**Issue poll, the plain form.** `resolver.py poll` without `--walk` is what the
`github-issue-resolver` skill has the model run. Its `NO_ISSUES` answer carried `managed_repos`,
every name, and any answer carried `untracked_repos` when there were some: every repository on a
forge with no issue tracker or no labels. Over 50 both are left out and `repository_summary` takes
their place: `checked`, `need_attention`, `quiet`, `untracked`, and `line`, the same in words with
the flag named. `unreachable_repos`, `refusals` and `errors` are attention rows and keep every entry, so an
answer in which all 2,000 repositories refused is as long as before (about 310 KB). A quiet answer
at 2,000 goes from about 60 KB to under 1 KB. The answer that found an issue never carried
`managed_repos`; it gains the summary, about 400 bytes, and loses `untracked_repos`. That answer
names one issue, and other repositories may hold more, so its summary does not call the others
quiet: it has `not_named` where the other answers have `quiet`, and its line says they answered
and may hold other open issues. The walking
poll (`--walk`) is read by `github_scan_gate.py`, a program, which reads `status`,
`unreachable_repos`, `walk` and the issue's fields; its answer is unchanged at any size. The skill
text says what the summary is, that a count of quiet repositories is not a fault, and when to add
the flag.

Upgrade order for the poll: the model runs the script from the sandbox image and reads the skill
text from the agent image. A newer sandbox with an older agent prints the summary to a model whose
skill text does not describe it; `line` says what it is and names the flag. An older sandbox with
a newer agent prints every name as before, and refuses `--all-repositories` as an unknown argument
with exit 2, which the model reads as a usage error and can drop. Neither mix changes what the gate
does.

**Runbook lookup.** `runbook_lookup.py` prints, as JSON, one `searched_repos` row for each managed
and context repository it searched: the name, the role, the pin, the revision read and the number
of runbooks scanned, about 186 bytes a row. `decision_memory.py runbook` prints the same result.
The model reads both; the instructions act on `status`, `matches`, `stale` and `warnings`, and a
match carries its own repository and revision. Over 50 rows the printed `searched_repos` keeps
only the rows that need attention, and `searched_repos_summary` (`searched`, `need_attention`,
`quiet`, `line`) follows it. A row needs attention when it has no revision, which means the
repository was not read, or when any warning contains its name, which covers a path that failed
and a pin that was refused. The name is matched anywhere in the warning, so a repository whose
name is part of another's is kept when in doubt. `matches`, `stale` and `warnings` are never
shortened. A quiet answer at 2,000 goes from about 372 KB to under 1 KB; an answer in which every
repository failed is as long as before (about 442 KB). The shortening is in the two command lines
only: `lookup_runbooks()`, the function other code calls, returns every row, and `--markdown`
never printed the rows. When the lookup moves to the kept folder of this section, a repository
never yet downloaded is an attention row by the same rule, as long as it is listed without a
revision or named in a warning.

Upgrade order for the lookup: as for the poll, the model runs the sandbox image's copy of the
script and reads the agent image's instruction text. A newer sandbox with an older agent prints
the summary, and `line` explains it. An older sandbox with a newer agent prints every row and
refuses `--all-repositories` as an unknown argument. The Cluster Agent runs the same script and
its instructions do not mention `searched_repos`; `line` explains the count there too.

**API deprecation scan.** `api_deprecation_scan.py` prints a Markdown report with one section for
each source: a managed repository when none is named, or each `--repo` and `--manifests-dir`. A
clean section is a heading with the commit read and one `Clean:` line, about 170 bytes. The model
reads the report and is told to carry each section's `repo manifests as of <sha>` line into its
answer, so at 2,000 repositories both the report (about 339 KB) and the answer would carry 2,000
lines that say nothing was found. Over 50 sources the report opens with a `## Sources` paragraph
(sources scanned, how many need attention, how many scanned and clean) and prints a section only
for a source that needs attention: a failed read, a hit, a source in which no Kubernetes
document was read, because it holds no manifest file or only files with none (its
"0 document(s) read" line stays in the text), or any line beyond the clean verdict
(read in parts, the branch moved during the read, a part not read, a cap reached, a file skipped).
The test for "quiet" is that the section is exactly the four lines of a plain clean section, so a
line added to a section later makes that section an attention one without a change here. A clean
report at 2,000 goes from about 339 KB to about 1.3 KB; a report in which every repository has a
hit is as long as before (about 771 KB). The `--output` JSON is never shortened and names every
source with the commit it was read at, which is what keeps a "clean" verdict checkable. The
paragraph names that file and the flag for the agent; the skill text has the agent restate the
counts in its reply in plain words, without the flag or the file path, since a reply carries
neither. The exit code is unchanged.

Upgrade order for the scan: the model runs the sandbox image's copy of the script and reads the
agent image's skill text. A newer sandbox with an older agent prints the `## Sources` paragraph to
a model whose skill text does not describe it; the paragraph says what it stands for and names the
flag and the file. An older sandbox with a newer agent prints every section as before, and refuses
`--all-repositories` as an unknown argument with exit 2, which the model reads as a usage error
and can drop.

**Left as they are.** `gitops_preflight.py` has its own step (the preflight printout above), and
a program parses its `--list` lines. The fleet audit's `start` prints `context_repos`,
`declared_intent_repos`, `declared_intent_searched`, `declared_intent_sources` and
`declared_intent_unsearched`: these cover the GitOps repository and the context repositories, not
the managed list, and the worker needs every row, because `finish` requires the document's
`declared_intent_searched` to cover every repository `start` named that the harness did not read.
The broker's answer to `identity` with no repository is the list of managed repositories itself,
which is the question asked. The refusals that print the whole managed list when a named
repository is not in it (`audit_report.py`, `pr_conversation.py`, `submit_suggestion.py`,
`gitops_workspace.resolve_repo`, and `resolver.py`'s `claim` and `transition`) are not shortened here; they have no quiet rows to count and
need the "first 50 names and the count" form the preflight step uses. The scan gate's chat
warnings name only repositories with a fault.

## 8. The web console

- The console's two caps of 50, on the list read from `GITOPS_REPOS` and on a save, go to the CRD's
  limit, read from one constant.
- A console with a Kubernetes client reads its list from the PlatformAgent at start instead of
  from `GITOPS_REPOS`. The chart renders that variable only for a console without a client, and
  refuses a list too large for it (section 4).
- The 64 KiB limit on a save's body is raised to fit 800 entries at the schema's longest field
  lengths, and stays a named constant.
- The repository page gets a search box that filters by name as the user types, and pages of 25
  with a selector for 25, 50 or 100. Both live in the page; there is no install setting.
- A save still sends the whole list, so admission still sees the whole list.

### 8.1 The web console as built

The console is built for a list of 2,000 repositories: its constant is 2,000. The CRD's limit is
2,000 too (section 17), so the console is not a reason to stop lower.

**Where the list comes from.** A console with a Kubernetes client
(`webConsole.environment.enabled: true`, the default) reads the list from the PlatformAgent on each
request, as it did before, and the chart no longer gives it `GITOPS_REPOS`. Its pod's environment
is a few kilobytes at any list length. The console's ServiceAccount already had `get` and `patch`
on the one PlatformAgent, so no RBAC rule changes. A console without a client still gets
`GITOPS_REPOS`. The chart refuses to render a list whose JSON is over 131,000 bytes for it, because
Linux does not start a process with one environment string over 131,072 bytes. The message names
`webConsole.environment.enabled`.

When the PlatformAgent cannot be read (it is missing, the answer is not JSON, the API server is
down), the console keeps the last list it read, or the environment's list, or an empty one, and
every list answer carries a `notice` that says the list could not be read, and `unread: true`.
The notice is a fixed sentence; the error of the failed read, which names the API server's
address, goes to the console's log only.
The page shows the notice above the list. A change that starts from such a list would write it
back and drop what it lacks, so none is made: connect and disconnect answer 503 `list_unread`, and
the Configure dialog turns Save off. An entry of `GITOPS_REPOS` past the limit is not read, and the console logs the
count. On a console without a client, where that variable is the list, the notice names the count
too; a console with a client shows the PlatformAgent's list and no such notice.

**The limit.** `maxRepositoriesCount` in `a2a/cmd/web-console/repositories.go` is the one number,
2,000, and replaces both caps of 50. The console's role cannot read the CRD, so the console cannot
learn the limit at run time. A test reads the chart's copy of the CRD and fails when the CRD's
`maxItems` is higher than the constant. The list answer carries the limit as `max_repositories`, so
the page holds no second copy. While the CRD's limit is lower than 2,000, the API server refuses a
longer list and the console shows that refusal.

**A save.** A save is one merge patch of the whole list, which the API server applies whole or not
at all. The console never saves part of a list:

| Case                                                                 | Answer                      | What the user reads                                                                                         |
| -------------------------------------------------------------------- | --------------------------- | ----------------------------------------------------------------------------------------------------------- |
| More than 2,000 repositories, in the page                            | No request is sent          | "The list has 2001 repositories and at most 2000 can be saved. Remove 1 and save again. Nothing was saved." |
| More than 2,000 repositories, at the API (save or connect)           | 400 `too_many_repositories` | The same count and limit, and "Nothing was saved."                                                          |
| More than 16 forges in the body of a save, at the API                | 400 `too_many_forges`       | The count and the limit, and "Nothing was saved."                                                           |
| A body over 3 MiB (3,145,728 bytes)                                  | 413 `request_too_large`     | The size limit, and "Nothing was saved."                                                                    |
| The API server refuses the patch (CRD limit, admission, object size) | 422 `save_refused`          | "The cluster refused the repository list, so nothing was saved:" and the API server's own message           |
| The PlatformAgent cannot be read for a connect or disconnect         | 503 `list_unread`           | "The repository list could not be read from the PlatformAgent, so it was not changed. Try again."           |

The body limit of a save is 3 MiB, the most the API server takes as the body of one patch. A list
that fills it could not be stored anyway, because an object is held to about 1.5 MiB, and the
console reads the body whole before it counts the entries, so more room would only cost memory.
2,000 entries with names of 1,000 characters fit. Other routes keep the 64 KiB limit. The entries
are decoded one at a time and none past the limit is kept, so a body of a million empty entries
is counted without the entries being held in memory. The forges a save names are read the same way, up to
16, the CRD's limit on `spec.integration.forges`; the page sends back the forges the cluster declares, so it names no more. The API server's answers 400, 403, 413 and 422 are refusals; any other failure of the
patch, a conflict or a throttled call among them, is answered 500 `patch_failed` with the error's
text, which the page shows after "Failed to update repositories:". The console keeps the first 4 KiB of a
failed call's answer, so of a longer refusal the user reads the start of the API server's message,
followed by a note that it is shortened.

A save used to write every repository's category into one annotation. It now writes only a
category the user chose that the name does not already give. A reader infers the rest, as it
already did for a repository with no entry, so an older console reads the new annotation
correctly. At 2,000 repositories with names of 40 characters the old form took about 110 KiB of
the 256 KiB an object's annotations may hold together, and more with longer names.

**The list API.** `GET /api/repositories` with no parameter answers the whole list, which the
Configure dialog needs for a save. With `page` (from 1), `page_size` (1 to 100, default 25) or `q`
(at most 200 characters) it answers one page: the entries whose name contains `q`, compared without
case, in the list's own order, with `total`, and under `page` the page number, the page size, the
number of pages and the number of matches. A page number past the end gives the last page. A paged
answer leaves out the Helm values text. `GET /api/insights`, which the page reads every 30 seconds,
carries the first 50 entries and `repositories_total`. When the gitops repository is further down
than 50, it is put first, because the page names it as the pull request target. A list of 50 or
fewer is carried whole and in order.

**The page.** The Repositories panel asks the server for one page at a time: a labelled search box,
Previous and Next buttons, a status line ("Page 2 of 80 · 2000 repositories") and a selector for
25, 50 or 100 a page. The Configure dialog reads the whole list once and keeps it in memory. It
shows one page of rows with the same controls, writes each edit to the kept list at once, and a
save sends the kept list, so a row that is not on screen is saved as it was read. When the whole
list cannot be read, or the server could not read the PlatformAgent for it, the dialog says so
and turns Save off, because a save from part of the list would remove the rest. The dialog takes "whole" from the list
answer only: a short insights answer does not show it, because that answer is as short when the
server could not read the PlatformAgent.

This differs from the bullets at the top of section 8 in four points:

- "The CRD's limit, read from one constant": the constant is the console's own number, 2,000, not
  the CRD's limit, which the console cannot read (see "The limit" above).

- "At start": the console reads the PlatformAgent on each list request, as it already did while
  running, not once at start.
- "800 entries": the body limit of a save is 3 MiB, as above, not a figure sized for 800 entries.
- "Both live in the page": the panel's search and pages are done by the server, so the page never
  holds 2,000 rendered rows. The dialog's are done in the page, because the dialog must hold the
  whole list for the save.

**What the console does not do.**

- The search palette, the upgrade dialog and the target list of the Submit PR dialog read the 50
  entries of the insights answer, where they read the whole list before. The palette does not find
  a repository past those 50. The Submit PR dialog says how many more there are, and a repository
  picked in the Repositories panel is added to it. The upgrade dialog offers the pull request
  path only when one of those 50 is a gitops or managed repository.
- Each list request reads the PlatformAgent from the API server; no read is skipped because of a
  cached copy. The console keeps the last list it read only to serve it, with the notice, when a
  read fails.
- Saving from the split or monorepo layout replaces the list with that layout's one to three
  repositories, as before.

**Upgrade order.** The console's image and the chart ship together, and each mix works:

| Console | Chart | What happens                                                                                                                                             |
| ------- | ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| new     | old   | The chart still renders `GITOPS_REPOS`. The console prefers the PlatformAgent's list and uses the variable only while the PlatformAgent cannot be read.  |
| old     | new   | With a client, the old console gets no variable and reads the PlatformAgent on each request, as it already did. It still refuses a save of more than 50. |
| old     | old   | A list near 1,000 entries would make the variable too large for the pod to start. The CRD's limit keeps a list far below that until the limit rises.     |

A console without a client behaves the same under both charts, up to the size the variable holds.

## 9. What an operator sees

Metrics, on the broker's existing endpoint, with closed label sets:

- forge calls by job priority and provider, so the spend of each priority is a rate an operator can
  chart;
- each quota last reported, limit and remaining, by provider and by which of its quotas
  (`resource`): where a quota has several scopes, the one with the least remaining;
- calls held for budget, by job priority;
- for each job that walks the list, its lag;
- the age of the oldest entry in the shared listing;
- `proposal-listing` answers that were unknown, by reason, one for each repository in each answer
  (`kubeagents_vcs_forge_proposal_listing_unknown_answers_total{reason}`): the incident count is
  unknown whenever its read holds one. The watcher's read of the listing every 10 minutes, for
  the chat notice of section 7, on an install whose incident count runs, adds to it too, so the series rises while a repository is unknown
  with no incident held. So does the conversation sweep's read every 10 minutes, where it reads
  the listing (section 15), which accepts a listing at most 1 hour old. A refused request adds none, the listing being off included. And the number of repositories
  the broker cannot list and would count at their last known rows for the incident count, by
  reason ("not found or not readable", or failed refreshes).

For a forge that reports no quota, the six pace gauges, the two log lines and the two conditions
of section 5, "When the assumed figure is wrong".

Logs: one line when a priority starts being held for a quota scope and one when it stops, with the
remaining quota and the reset time; one line a pass when a walking job finishes behind its timer,
with how far behind; one line when a repository starts or stops being counted at its last known
rows for the incident count.

Chat: one notice for a repository the broker has not been able to list for a day, on an install
whose incident count runs, one when the issue poll has been stopped by the rate limit for more
than an hour (section 7), and one for each quota on which the conversation sweep stopped early at
a rate-limit refusal, said again each hour the stop holds (section 15).

Docs, on the site pages that describe the `repositories` list: the limit of 800; the statement that
how quickly the agent notices work in a repository depends on the forge's rate limit; and the table
of section 10. The CRD reference gets the new number.

## 10. Expected speed

The issue poll's lag; normal is 10 minutes. The conversation sweep's lag is the same figure plus up
to 10 minutes (section 7). Calculated, and not yet run at these sizes (section 12). The figures are
the steady pace once any saved allowance is used. They take the priority 1 reserve of section 5, a
tenth of the allowance each for priorities 3 and 4, equal parts for the two walking jobs of priority
2, and no spending by priority 1, by the conversation sweep's visits (which are paid from priority 2
ahead of those parts) or by priority 4 beyond its share.

| Forge                                | Quota (calls an hour)   | Condition                                                       | 250 repositories | 512          | 800          |
| ------------------------------------ | ----------------------- | --------------------------------------------------------------- | ---------------- | ------------ | ------------ |
| GitHub                               | 12,500                  | unchanged answers are free (section 6.2 holds)                  | 10 min           | 10 min       | 10 min       |
| GitHub                               | 12,500                  | unchanged answers are not free                                  | 10 min           | 10 min       | about 11 min |
| GitLab                               | 5,000, and 100 a minute | gitlab.com Free                                                 | 10 min           | 10 min       | 10 min       |
| GitLab                               | no limit, or 120,000    | self-managed with no limit set, or gitlab.com at 2,000 a minute | 10 min           | 10 min       | 10 min       |
| Any forge on the per-repository path | 5,000                   |                                                                 | 10 min           | about 17 min | about 27 min |
| Any forge on the per-repository path | 20,000                  |                                                                 | 10 min           | 10 min       | 10 min       |

How the fifth row is reached: 5,000 less the reserve of 500 leaves 4,500 an hour, of which priority
2 has 3,600. One pass of the issue listing and the open proposal listing is two calls a repository:
1,600 calls at 800, so a pass every 27 minutes. The second row takes the 12,500 an installation of
that size has (section 3): priority 2 has 9,000 against 9,600 wanted. On the third row one run is
255 requests in 10 minutes with the sizes as built (section 6.5), 124 of them the issue poll's in
a run that makes the stuck-work check and 62 in the other runs (section 6.8).
The batch shapes can send several requests close together, and
the budget's count for the minute (section 5) is what keeps them under 100 a minute.

The runbook revision check is priority 3. On the fifth row it has 450 calls an hour and comes round
about every 14 minutes at 250 repositories (priority 2 leaves it some of its share there), every 1
hour 10 minutes at 512 and every 1 hour 45 minutes at 800. On the second row it comes round about
every 43 minutes at 800. A runbook changed in a repository is in the lookup's folder that much
later.

The rule an operator can apply on the per-repository path, for a quota of 3,000 an hour or more:
the intake jobs keep their 10-minute timer while 12 calls an hour for each repository fit in 72%
of the quota, and the runbook check keeps its timer as well while 18 fit in 81%. At 5,000 that is
about 300 and about 225 repositories.

## 11. Security

- The batch verb reads only. It names repositories one by one, each checked against the broker's
  declared sets before a request leaves the broker, and its answer is cut to those repositories. A
  group or organisation is never named, so nothing outside the declared list is asked for.
- The shared listing holds what `proposal-list` already returns for the install's own proposals and
  is served only to roles that may call `proposal-list` today. An answer kept for section 6.2 is
  served only after the same role and declared-set checks as the call it stands in for.
- The job name on a request changes when a call is made and never whether it is allowed. Naming is
  how a job gives way: a caller that sends no name, or the name of a priority 1 job, has priority 1
  and can use quota that lower priorities of any role would have had. That is what every caller
  that names no job can do today, when such a call is not held, and the per-priority call metric
  shows it.
- The kept folder weakens one guarantee and needs a control in its place. Today a lookup reads only
  a temporary directory it filled from broker snapshots in the same run, never files an agent wrote.
  A kept folder is on the agent's volume, where a planted file could later be cited as a runbook or
  read as a repository's declared intent. The folder is therefore placed outside the directories the
  agent's tools are given, and a conformance test shows that no agent tool can write there. If that
  cannot be shown, the kept copies move into the broker, which then answers the snapshot verb from
  them (section 15). The lookup keeps the same framing of untrusted runbook bodies.
- The incident count loosens one rule that fails closed today, on purpose. Today a listing that
  cannot be read counts as the limit reached, so no forge failure can lift the install's limit on
  incident pull requests. In this design a repository the forge refuses as missing or not readable,
  or one with no listing under a day old that fails three refreshes, is counted at the rows the
  broker last knew of it (section 7). The reason is
  the size of the list: at 800 repositories, one that cannot be read would otherwise stop every
  incident's pull request. The loosening is bounded: past a tenth of the managed repositories (at
  least three for a smaller install, never as many as half) the count is unknown and the limit holds
  as it does today. Under that
  bound the count of such a repository can be too high and not too low, with five exceptions. The
  last known rows do not survive a broker restart, so after one the limit can be passed by the
  incident pull requests open in the repositories the broker still cannot list. And a pull request
  whose create answer the broker never got is not in those rows (section 7). And a repository
  removed from the managed list and added back while it still cannot be listed has lost its rows. A pull request reopened in such a repository is not in the rows either, until a refresh succeeds. And a pull request opened in a repository no refresh has reached yet, while the managed list cannot be read, is not recorded. Each of those
  repositories is a warning in the log and a count in a metric.
- Installs that share one App installation share its quota. Each broker paces to the count the
  forge reports as left (section 5), so one install's lower priorities slow as another spends. No
  broker can hold another install's calls: an install that spends the shared quota down to the
  reserve leaves the others with priority 1 only until the reset. That is so today, when a call
  that names no job is not held.
- No new credential, role or IAM grant.

## 12. Tests and validation

- Unit tests beside each module: the budget's priorities, shares and reserve, the hold answer,
  positions that survive a stop, a deferred conversation request visited again without a new
  update time, the batch verb's batching under each provider's cut-off, the shared
  listing's age rule and its "unknown" answer, the incident count on a complete, a stale and a
  missing listing, with a reservation made before and after the listing, and with a repository
  the forge answers "not found" for.
- Conformance (`tests/conformance/`): the batch verb refuses a repository that is not declared, a
  batch that mixes declared and undeclared repositories is refused whole, and the answer never
  carries a row from an undeclared repository. A mutation for each in
  `hack/conformance-mutations.py`.
- The provider contract test gains the batch verb for every provider, the per-repository fallback
  included.
- Envtest: the CRD at 800 is accepted, and 801 entries are refused.
- A scale run before the limit is raised: a GitLab group and a GitHub organisation with 800
  small repositories each, an install pointed at them, and one hour of readings for the calls an
  hour by priority, the lag of each walking job, the quota left, and how often a repository needed
  the follow-up listing of section 6.1. The figures of section 10 are replaced by what that run
  measures.
- A dev install check that an incident with the limit set opens its pull request at 800
  repositories; that a count at an exhausted quota still answers from the kept listing; and that
  a count right after a broker restart produces the "could not be counted" note and the counter
  until the first pass completes.

Each build pull request settles its eval case or exemption there, per
[`eval_driven_development.md`](../../.agents/rules/eval_driven_development.md). The preflight change
edits text the model reads, so it needs a case: one in which the repository asked about is past the
fiftieth name. The existing case for "which repositories do you manage" keeps passing unchanged. The
runbook change alters what a lookup's answer says and is expected to need one too, and the
fleet-audit cases that read declared intent keep passing on the folder.

## 13. Order of the work

1. This document.
2. The budget in the broker with its metrics and logs, the job name on requests, the batch verb,
   the shared listing of open proposals, and the issue poll, conversation sweep, readings step 1
   and incident count moved onto them. This step lands in parts: the budget on its own, the
   shared listing on its own, then each job in its own change (section 15).
3. The background job that keeps the folder, and the runbook lookup and the fleet audit's
   declared-intent search on it.
4. The preflight printout with its instruction text, and the web console.
5. The limit, 64 to 2,000, with the tests section 17 names as its evidence. The docs table of
   sections 9 and 10 and the scale run of section 12 were not made.

The limit went last. Section 17's "Order of merging" names the steps it waited for. Until step 5
an install stays at 64 or fewer and gets the changes of steps 2 to 4 as they land, the older
dashboard reading of section 6.4 and the kept folder included.

## 14. Alternatives considered

**A group-level call** ("list the open merge requests of this group", "issues updated since T in
this organisation"). Tested and working on GitLab, GitHub, Gitea and Bitbucket Cloud, and the
cheapest of all where it applies: one or two calls a run. Not the base of this design because it
needs a token that can read the whole group, which an install whose token is granted for a set of
repositories does not have, and because the broker would have to admit a request that names no
declared repository. The combined request of section 6.1 gets close to the same cost with the
token and the checks an install already has. A group-level call can be added later as one more way
for a provider to answer the batch verb.

**The combined request on GitHub.** Measured to work and to cost one call for 50 repositories
(section 6.1). It needs one token that reads every repository in the batch, and the minter issues
a token per repository by one policy per repository. A token for a whole owner, read-only and used
only inside the broker, would be a new credential scope with its own security review. Section 6.2
is expected to make it unnecessary; if the scale run shows otherwise, this is the next step.

**Counting open incident pull requests from the agent's own record.** The agent knows when it
opens one and not when a person merges or closes it, so the record drifts, and it is lost on a
volume reset and empty after an upgrade. Reconciling it needs the forge listing anyway.

**Asking every repository, several at a time, within a longer deadline.** At a measured 1.36
seconds a listing, 800 repositories sixteen at a time take about 68 seconds and 800 calls for
every count. The shared listing costs the count nothing.

**Removing the limit.** Refused by the API server (section 4).

**Webhooks**, the forge telling the install what changed. It removes polling, and it needs the
forge to reach the install from outside, which a private install does not allow. Later work if at
all.

**A group or prefix allow-list instead of a list.** The issue's second half. It changes what the
broker's managed-repository check means, the minter's one-policy-per-repository model, and every
job in section 3, each of which assumes a finite list it can walk. It is a design of its own, and
nothing here blocks it: the budget and the batch verb are what such a list would need first.
[`repository-group-selection.md`](repository-group-selection.md) is the draft of that design.

## 15. Open items for the build

These are the open questions. The design gives an expected answer or a working figure for each,
and the build pull request that depends on one settles it and reports the result.

### Facts to test

- Section 6.2 on GitHub with tokens minted per repository and renewed between calls: does the tag
  still get a "not modified" answer, and is that answer still free. The GitHub rows of section 10
  depend on it.
- The combined request on GitHub Enterprise Server and on the oldest self-managed GitLab the
  project supports.
- Whether `lastActivityAt` on GitLab moves promptly enough after a push to stand in for the head
  revision.
- Whether a token mint on GitHub spends the installation's REST quota, which decides whether mints
  are counted in the budget.
- How long one combined request takes against very large repositories. The 2 seconds of section
  6.1 were measured on public projects of ordinary size.
- Whether a PlatformAgent with 800 long entries still fits the 256 KiB annotation that a
  client-side `kubectl apply` writes, and what the docs say if it does not.
- Which credential the MCP bridge's pull request tool and the web console's assistant use on
  GitHub, and so whether their calls draw on the quota the budget counts.

### Numbers to set from a measurement

- The batch sizes per provider. Set for GitLab, from the requests the build sends, measured on
  gitlab.com at 20 rows a project, the most a request may ask: a request scores 3, and for each
  project 16 for either issue shape, 19 for open proposals and 15 for the head revision. The sizes
  are 13 projects for either issue shape, 11 for open proposals and 14 for head revisions, which
  keeps a request near 210 of the 250 allowed. They are constants in the GitLab provider
  (`BATCH_SIZES`). Not measured: a self-managed GitLab, and very large projects.
- How many calls at a time a walking job makes, and how many snapshots a run the runbook job
  takes. The issue poll asks five repositories at a time.
- The shares of priorities 3 and 4, how much allowance can be saved, and the default figure for a
  forge that reports no quota.
- The size limit of the answers kept for section 6.2.
- The bound on repositories counted at their last known rows for the incident count (section 7): a
  tenth,
  with a floor of three, is a first figure.

### Code and choices not yet settled

- Where the kept folder lives so that no agent tool can write it, or the move of the kept copies
  into the broker.
- How large the kept folder gets at 800 repositories, in particular for repositories with no
  intent file, whose whole tree the search reads today.
- `post_merge_check.py` and `chat_delivery_watch.py` were not traced for per-repository loops.

### What the shared listing does not do yet

The shared listing of section 6.4 is built on its own (`agents/platform/scripts/proposal_listing.py`):
the broker, where the listing is on (section 6.4, "Switch"), refreshes it every 10 minutes as `proposal-listing` and answers it through the
`proposal-listing` verb, for one repository or for every repository it keeps a listing for (the
managed list less the project repositories), with each repository's read time and the "unknown"
answer.

A refresh that the budget holds, or that the forge refuses for rate limit, stops the pass ("What a
job does when it is held"). A listing stopped between two pages keeps the pages it has read and
goes on from the next one, so every call the budget allows moves it forward. When the pass goes on,
the broker reads the managed list again and reads no repository that has left it. A forge refusal
that names no wait is tried again after 60 seconds, and each such refusal in a row doubles the
wait, up to one hour.

What is built so far, and the parts that come with later changes:

- These read it. The incident count (`_open_triage_pull_request_branches` in
  `session_kv_server.py`, through `forge.call_install`): one read for the install, of listings
  at most a day old, and no forge call. The readings sweep's step 1, as the signal of section
  6.4 ([`proposal-outcome-readings.md`](proposal-outcome-readings.md), section 5). And the
  conversation sweep, to tell which repositories to ask ("What the conversation sweep does so
  far" below).
- The lag, listing-age, counted-at-last-known and unknown-answer series of section 9 are built:
  `kubeagents_vcs_forge_job_lag_seconds{job}`, so far for `proposal-listing` alone,
  `kubeagents_vcs_forge_proposal_listing_oldest_age_seconds`,
  `kubeagents_vcs_forge_proposal_listing_counted_none{reason}` and
  `kubeagents_vcs_forge_proposal_listing_unknown_answers_total{reason}`. The issue poll walks the
  list and has no lag series and no behind-its-timer log line yet.
- The broker counts each repository it answers unknown, by reason (section 9). The session server
  exports no metrics: an unknown count writes its warning to the log and its note in the incident's
  thread, whatever made it unknown. A count that is unknown because the broker refused or did not
  answer adds nothing to the broker's series, so the log and the thread note are its only record.
- GitLab is asked with the combined request (section 6.7). Every other forge takes the
  per-repository path.
- The listing call sends no tag (section 6.2), so an unchanged listing still costs a call.
- The author is compared in the broker on every forge.
- A first refresh is priority 1 only while the forge has reported, for that repository's quota (its
  host and scope), a count above the reserve in a window that has not ended. It is priority 2 on a
  forge that reports no count, for the first call on each quota after a start, and again once a
  reported window has ended, until a call reports the next one.
- The broker keeps the list of repositories it cannot list, with the bound of section 7 at its
  first figures, and answers a repository on it as `none` with its last known rows, or as
  `unknown` past the bound. Its series is
  `kubeagents_vcs_forge_proposal_listing_counted_none{reason}`. The incident count reads the rows
  of a `none` as it reads a listing's and takes any `unknown` as a count it cannot give. The last
  known rows are kept in memory only: a broker restart loses them, and writing them to disk is
  not built. The chat
  notice is the `listing_none` sweep of `github_scan_gate.py`, which reads the list every 10
  minutes on an install whose incident count runs and asks the broker nothing on any other.

### What the conversation sweep does so far

The conversation sweep is `sweep_pr_comments` in `agents/platform/scripts/github_scan_gate.py`. It
runs in the agent pod every 10 minutes. This is what is built of section 7's paragraph for it, and
what is not.

**It reads the shared listing to choose which repositories to ask.** One `proposal-listing` read
for the install, from the broker's memory, with no forge call. A repository is not asked at all,
neither for its identity nor for its open proposals, when the broker answers it as listed, the
listing is at most 1 hour old, and it holds no open proposal that is the sweep's: one on a branch
with the agent's prefix, in the repository itself and not a fork, without the `agent:ignore`
label. Every other repository is asked as before, with one identity lookup and one listing:

- a repository whose listing holds such a proposal. The sweep does not take the proposal from the
  listing's row, because a row carries neither the proposal's description, where a forge with no
  labels keeps the `agent:ignore` line, nor its URL, which the chat lines link. A sweep that went
  by the rows alone would act on a proposal a person parked on such a forge;
- a repository the broker answers as `unknown` or `none`, or whose kept rows are from before it
  grew past what a refresh reads (`too_many_open`), or that the answer does not name;
- a repository whose answer the sweep cannot read (no login, no path, a row of another shape), and
  one that two listing keys could both be.

So the calls the sweep saves are those to the repositories with no open proposal of the install,
which at 700 repositories is nearly all of them. For an install with open proposals in 10 of 700
repositories, a run sends 20 calls where it sent 1,400, plus the visits.

How late a comment is seen. A proposal the broker opens is in the listing at once, and its
repository is asked on every run from then on, so a comment on it is seen within 10 minutes, as
before. A proposal that becomes the sweep's another way (reopened, opened other than through the
broker, or already listed and the `agent:ignore` label taken off) shows so in the listing after
the next refresh that succeeds:
up to 20 minutes for its first comment, and up to 1 hour while the refresh of that repository is
failing or held, after which the listing is too old and the sweep asks the repository itself.

**When it reads the listing.** By itself on an install of more than 50 managed repositories. At 50
or fewer it asks each repository, as before this change. `PR_AGENT_SHARED_LISTING` in
`spec.deployment.env` decides it whatever the count: `on` (or `true`, `1`, `yes`) reads the
listing, `off` (or `false`, `0`, `no`) does not. Any other value is read as unset, with a line on
the job's stderr. The count is the managed list's length at the start of the run.

The sweep does not make the broker keep the listing (section 6.4, "Switch"). Where the broker
keeps none, does not answer, or answers in a shape the sweep does not know, the sweep writes one
line to stderr and asks every repository. It posts nothing for that.

**A rate-limit refusal stops the quota for the run.** A quota is one owner on GitHub, where the
broker mints a token for each owner and each has an allowance of its own, and the whole host on any
other forge. GitHub is `github.com` or the install's GitHub Enterprise Server host, as the broker's
GitHub adapter has it. The sweep reads the quota from the repository's name, in lower case. It walks
each quota's repositories in sorted order, and it reads the comments of a repository's proposals as
soon as it has listed that repository. At the first `FORGE_RATE_LIMITED` answer from a quota, to an
identity lookup, a listing or a read of a proposal's comments, the sweep reads nothing more from
that quota in the run: not the refused call again, not the repository's other proposals, and not the
quota's next repository. The other quotas go on, the other owners on GitHub among them. What the run
read before the stop is kept: the requests found there are acknowledged and filed as in a run that
did not stop.

Two things are outside the stop. The lookup of a comment author's write access, which the forge
module makes inside the read of a proposal's comments, answers "not known" when it is refused, and
the request is held for the next run as before. And the sweep still posts its refusal comments and
acknowledgements for the proposals it read before the stop.

Take four repositories on `github.com`: `aab/x` with a proposal, `aac/x` and `aac/y` whose owner
is refused, and `bbb/y` with a proposal. `aab/x` is listed and its comments are read. `aac/x` is
refused, so `aac/y` is not asked. `bbb/y` is listed and its comments are read. Chat gets one line,
for `aac`.

A host that is not GitHub is one quota whatever the owner. On such a host one owner's refusal ends
the run for the host's other owners.

Because comments are read right after each listing, a forge that admits only part of a quota's
calls in a window still gets every repository read in turn. With four repositories and a forge
that admits two a run, the first run reads the first two and the next run reads the other two.

This holds with and without the shared listing, so an install of 50 or fewer repositories gets it
too. Before this change the sweep listed every repository first, went on past a refused one to
the next, which was refused as well, and posted one line for each repository and each proposal.

**One chat line for each quota, said again each hour.** The run that stops posts one line for the
quota, not one for each repository or proposal: that the sweep stopped early there, how many of the
quota's repositories are still to read, and that the next run starts with what was not read. On
GitHub the line names the owner: "⚠️ **Kage stopped reading pull request comments early on GitHub
for `acme`:** GitHub's rate limit was reached before Kage had read 3 of the 12 repositories there.
The next run, in 10 minutes, starts with what it did not read." On another forge it says "on
GitLab", or the host's name, and a quota of one repository reads "the only repository there". A
repository the listing shows quiet is not counted as not read. An install with several refused
owners gets one line for each.

While every following run stops on the same quota, nothing more is posted for an hour. A run that
still stops 1 hour or more after the last line posts a second form of it: "⚠️ **Kage is still
stopping early when it reads pull request comments on GitHub for `acme`:** GitHub's rate limit has
been reached in every run for at least 2 hours, and this run did not read 3 of the 12 repositories
there. Each run starts with what the last one did not read." The hours count from the first stopped
run of the row. A run that finishes the quota ends the row, and a later stop posts the first form
again. A saved time that is later than the clock, because the clock was set back, is read as now:
nothing is posted, and the hour starts again. A proposal the sweep did not read because of the stop
is not recorded as unreadable and is not reported as answered again.

A refusal for any other reason is reported as before: one line that names the repository. The one
line that says the watcher is not running at all is posted when every repository the sweep asked
refused. With the listing those are the few that hold a proposal, so the line is then posted only
when two or more were asked and all refused for one reason on one forge. Beside a stopped quota a
repository's line does not say that the other repositories were swept.

**The saved position.** For each quota it stopped on, the sweep saves the name of the last
repository it finished, in `github-repo-watcher/pr-sweep.json` on the agent's volume. The next run
starts that quota after that name, so the repositories not reached come first, and wraps round to
the start of the list. A run that finishes no repository keeps the saved name. A saved name that has
left the list starts at the next name in order. A run that finishes a quota whole removes its entry,
and the following run starts from the first repository. A repository counts as finished when the
listing showed it quiet, or when it was asked and every proposal of the sweep's in it was read, or
when it was skipped or reported for a reason other than rate limit, as before. A repository in which
the stop came between two proposals is not finished, and the next run starts with it.

The same file holds, for each quota chat was told about, when it was last told and when the row of
stopped runs began. A file that holds the position and the told quotas only, with no times, loads: a
time that is missing is read as the time of the run that reads the file. An entry whose key is no
quota of the install's, such as a bare `github.com`, is dropped. A file that cannot be read or
written costs the position, and the line for a stopped quota is then posted by every run that stops.

**Not built yet.**

- The sweep names no job to the budget (`conversation-sweep`, priority 2), so the broker counts its
  calls and never holds them. The stop above is for the forge's own refusal. Naming the job needs
  the job name carried from the agent pod through the sandbox hop, and the sweep reading the
  marker of a broker hold, so that a hold posts nothing.
- The update time of the last complete visit, per proposal. The sweep still reads every open
  proposal of the install's on every run.
- The identity lookup and the listing for a repository that has open proposals. They go when a
  listing row carries what the sweep needs: whether the description parks the proposal, and the
  URL.

- A lag series for the sweep (section 9).

**Upgrade.** The sweep's change is in the agent image. A new agent image beside an older broker
that knows no `proposal-listing` verb, or keeps no listing, gets a refusal, and asks every
repository. An older agent image beside a new broker does not read the listing. The operator
changes in one place: it passes `PR_AGENT_SHARED_LISTING` from `spec.deployment.env` to the agent
container, which takes only the names on the operator's list. An older operator drops the entry,
so beside it the setting has no effect and the count of repositories alone decides; an older agent
image ignores the variable. The console and the CRD do not change. The saved position is a new file; an older image ignores it, and a newer
image that finds none starts from the first repository. An install of more than 50 repositories
that upgrades starts reading the listing with nothing set. The sentence about a rate limit that the
sweep posted for one pull request is no longer posted; a record of it from before the upgrade
clears, with the line that says the comments are answered again, when the pull request is next
read.

### What the budget does not do until a job is moved onto it

The budget of section 5 is built first and on its own (`agents/platform/scripts/forge_budget.py`):
it counts every call, keeps the forge's reading per quota scope and resource, and holds a named
job. The request path on GitHub reports its reading: `gh api --include` prints the answer's headers
before the body, and the CLI transport reads the quota from them and hands on the body alone. These
parts of section 5 come with the work that moves a job onto it:

- The refresh of the shared listing (`proposal-listing`), the scan gate's issue poll and the
  broker's readings sweep (`readings-listing` for step 1, `readings-sweep` for step 2) name their
  jobs; the sweep names a repository's calls only after its first whole reading of it, and only
  with the shared listing on (section 6.4). Every other call is priority 1 and is never held. Each
  job names itself in the change that moves it.
- The budget keeps one count and one window for each quota. A second limit on the same calls, as
  gitlab.com's minute beside its hour, is not kept. Every window is an hour except GitHub's search
  quota and GitLab's quota, which are a minute: the limit GitLab's answers report is the limit of
  the current minute. A reading is dropped at the end of the window the forge reported, which can
  be seconds after the last call, so the two quota gauges of section 9 are absent from then until
  the next answer. The issue poll names itself on every forge, GitLab included, and is counted there
  against the minute.
- A call is placed on a quota by its route before it is sent: search and GraphQL on GitHub, the
  main quota everywhere else. A route GitHub counts in a quota of its own that the provider does not
  name (code search, for one) is admitted against the main quota; its answer is not kept, because
  a reading is kept only under a quota name the provider declares.
- `KUBEAGENTS_FORGE_CALLS_PER_HOUR` is read once, when the broker starts, and is one figure for
  every forge that reports no quota. It stays calls an hour on a quota with a shorter window,
  which gets its part of the figure in each window until the forge reports a limit. A value that
  is not a whole number from 1 to 1,000,000 is logged once and the default of 1,000 is used.
- A refusal by the forge holds until the reset only when the forge reported nothing left. With
  calls left, which is how GitHub's secondary limits refuse, it holds for the growing wait.
- The readings sweep takes a repository's connection state from the shared listing's last refresh
  of it (`ProposalListing.connection`) in a sweep where it does not list the repository itself, so
  the forge-connection report is no older than one refresh that ended. A refresh the forge
  rate-limits or the budget holds reports nothing, and the report is then as old as the last one
  that ended.
- The readings sweep reads the marker of a broker hold: a held call leaves the connection state
  as it was. The issue poll does not need it: it leaves a quota behind at a rate-limit answer from
  the broker or the forge alike, and posts only as section 7 says. The scan gate's other sweeps do
  not read it. They would treat a hold as the forge's refusal, with the chat notice section 5
  rules out, so each learns the marker in the change that names its job.
- A hold says when one call is earned. A request that makes several forge calls can be held again
  part of the way through, with its earlier calls sent.

## 16. Relation to the project set

The broker already keeps a third set, `project_repos`, beside the managed and context ones. A
`project` role in the CRD field would change what kinds of entry the list holds; this design
changes how many it holds and how the list is walked. A repository in any role counts toward the
same limit of 800, and a job that walks the project set takes a priority and a position like the
ones here.

## 17. The limit as built: 2,000

Sections 2 and 4 set the limit at 800 because the token minter's policies lived in one ConfigMap.
The operator now spreads them across nine ConfigMaps, so the limit as built is 2,000 for every
forge. This section replaces the limit number. The figures sections 1 to 16 computed for 800 were
not recomputed for 2,000. The scale run of section 12 and the docs table of sections 9 and 10 were
not made; the evidence for 2,000 is the tests this section names.

### Why 2,000

Nothing larger was asked for, and the consumers of the list were sized and tested at 2,000. The
schema would take more: the API server estimates the cost of each validation rule from `maxItems`,
and an offline run of its own check accepts the PlatformAgent CRD up to 18,148 entries, where the
rule "every repository names a declared forge" reaches its budget. With `maxItems` removed it
refuses the CRD, 51.8 times over on a `baseBranch` rule. The proof for 2,000 is the API server
itself: on envtest 1.36.0 it installs the CRD, accepts a PlatformAgent with exactly 2,000
repositories that each name the last of 16 forges, and refuses 2,001.

### What fits with the GitHub token minter

The operator writes one policy per same-organisation GitHub repository. Each policy lives on one
of eight hashed ConfigMaps, `github-token-minter-config-1` to `-8`, fixed by the repository's
name, and on `github-token-minter-config` (shard 0) too while that has room. The API server holds
each ConfigMap to 1 MiB of data and 256 KiB of annotations. With the chart's base policy (757
bytes), measured from the operator's own rendering:

| Repository name length | Managed policy | Read-only policy (context, project) |
| ---------------------- | -------------- | ----------------------------------- |
| 10 characters          | 769 bytes      | 278 bytes                           |
| 40 characters          | 859 bytes      | 308 bytes                           |
| 100 characters         | 1,039 bytes    | 368 bytes                           |

The eight hashed ConfigMaps hold about 10,000 repositories. A test puts 2,000 managed repositories
with 10-character names through the policy sync, with the minter reading the hashed ConfigMaps:
every repository has its policy, none is withheld, and the fullest ConfigMap holds 266 policies
in 204,554 bytes of data, 19.5% of its limit. That is under the 75% at which
`MinterPolicyNearLimit` is set.

Nothing refuses a list for the minter's size. While the minter's Deployment does not yet read the
hashed ConfigMaps (its rollout has not finished, or its manifest predates them), it reads shard 0
alone: a repository shard 0 holds no policy for cannot be minted for, and `Degraded` reads
`MinterPolicyOverLimit` with the count until the Deployment reads them all.
[Token minter](../site/src/content/docs/deploy/token-minter.md) has the layout.

### A CRD raised by hand

`helm upgrade` does not update CRDs, so the upgrade applies `charts/kube-agents/crds/` first.
`upgrade.sh` forces its apply, which replaces a hand-raised `maxItems`. A server-side apply run by
hand stops on a conflict with the patch's field manager unless it is forced too:
`kubectl apply --server-side --force-conflicts -f charts/kube-agents/crds/`.

- Raised to 2,000 or lower: nothing to do. The patch is no longer needed.
- Raised higher, with 2,000 repositories or fewer stored: nothing to do.
- Raised higher, with more than 2,000 stored: the stored PlatformAgent is still read and
  reconciled. On Kubernetes 1.30 or later, status writes, the operator's finalizer and annotation
  writes, and edits elsewhere in the spec are accepted, because the API server holds a write to
  `maxItems` only when the write changes the list (CRD validation ratcheting; observed on envtest
  1.36.0 only). The chart requires Kubernetes 1.30 or later, where ratcheting is on by default; an
  unguarded manual apply on Kubernetes 1.29, where ratcheting is off by default, was not tested and
  can refuse a write that carries the over-long list, changed or not, until the list is 2,000 or
  fewer. The list can be saved again only at 2,000 or fewer. Re-applying the hand patch after the upgrade keeps the higher number,
  and stays unsupported.

### Other things that grow with the list

Measured at 2,000 repositories on a stored-token forge, with names of about 20 characters. A KiB
here is 1,024 bytes:

| Thing                                     | At 2,000                                                                     | Limit                                            | Owner                                                                                                                  |
| ----------------------------------------- | ---------------------------------------------------------------------------- | ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| The PlatformAgent object                  | 125 KiB                                                                      | 1.5 MiB a request                                | Fits                                                                                                                   |
| `kubectl apply`'s last-applied annotation | about 125 KiB                                                                | 256 KiB of annotations                           | Fits; past about 130 bytes an entry, use server-side apply                                                             |
| The gitops-state ConfigMap                | 133 KiB                                                                      | 1 MiB of data                                    | Fits; past about 520 bytes an entry it would not                                                                       |
| The broker's pinned bases                 | 152 KiB when every repository sets a base                                    | 1 MiB a ConfigMap                                | Fits, as a mounted file (section 4); past 64 KiB the variable carries a notice in its place                            |
| The web console's `GITOPS_REPOS`          | 291 KiB                                                                      | 128 KiB an environment variable                  | Not rendered for a console with a Kubernetes client, the default (section 8.1); without one the chart refuses the list |
| The web console's save of the list        | 2,000 entries                                                                | 2,000 entries a save                             | Fits (section 8.1)                                                                                                     |
| The Helm release record                   | 83 KiB more than with no list; 123 KiB more while `GITOPS_REPOS` is rendered | 1,024 KiB, of which the chart uses about 792 KiB | Fits; a long list with long names is the first thing to cross it                                                       |
| One reconcile                             | 3.5 to 4.1 seconds in the test                                               | none                                             | Fits; 43.7 seconds before the lookups below                                                                            |

The Helm figures are an estimate: the record was rebuilt from `helm template` and the packaged
chart in Helm's storage encoding, with the chart's two largest default-off renders on.

The web console's admission policy holds at the limit too. Its costliest evaluation is two forges
that declare one host, which makes it compare every repository of either forge, old against new.
With 2,000 such repositories of 560 characters, about the longest the 1.5 MiB object limit leaves
room for, the API server admits the console's save, so the evaluation is inside its cost budget
(envtest 1.36.0). The field's own limit of 2,048 characters cannot be reached by 2,000 entries at
once.

The reconcile row is a change this step carries. The merge of the declared repositories into the
lists compared every declared entry with every stored one, parsing both, which is 4 million
comparisons at 2,000 entries: the test's settled pass took 43.7 seconds against a first pass of
3.7. The merge now looks each declared repository up instead, first by its exact spelling, which
finds every entry of a list the operator wrote, and then by what the entry resolves to (its type,
host and path), with each stored entry resolved once. The second lookup gives the answer the
comparison gave, for a stored entry in another spelling (`org/repo`, a `.git` suffix, a remote)
and for a repository the list does not hold yet.

With only the exact lookup, a declared repository with no exact match was still compared with
every stored entry, and with every repository added before it. Measured on the development machine
with other work running, at 2,000 declared GitHub repositories:

| Stored lists                              | Merge, exact lookup only | Merge, both lookups |
| ----------------------------------------- | ------------------------ | ------------------- |
| None (a first install)                    | 0.02 s                   | 0.02 s              |
| An empty list, `[]`                       | 16.4 s                   | 0.05 s              |
| 1,000 of them, as the operator wrote them | 12.1 s                   | 0.04 s              |
| All 2,000 as `org/repo`                   | 15.2 s                   | 0.04 s              |
| All 2,000 with a `.git` suffix            | 20.1 s                   | 0.04 s              |
| All 2,000 as the operator wrote them      | 0.02 s                   | 0.02 s              |

The reconcile paid that time on each pass. The test that holds the merge to this counts
allocations at two list sizes, so it does not depend on the machine.

The two environment variables were asserted in tests as expected failures that named their step.
Both steps have merged, so both are plain assertions now.

### Order of merging

This step merges last, after every step that makes 2,000 safe: the pinned bases, the web console's
caps and its `GITOPS_REPOS`, the agent-read outputs, the forge pace default, and the combined
GitLab request. Merged earlier, it would let an install declare a list those consumers cannot
take.

A later design adds selection of repositories by group or subgroup. Nothing here blocks it.
