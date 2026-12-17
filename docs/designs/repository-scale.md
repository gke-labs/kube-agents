# Repositories at Scale: a Higher Limit and One Forge-Call Budget

**Status:** proposed 2026-12-09. Issue: gke-labs/kube-agents#6363. Section 5's budget and section
6.4's shared listing are built, each less the parts section 15 lists, and so are the issue poll's
walk and its one listing on the per-repository path (sections 7 and 6.3), the batch verb of section
6.1 with section 6.6's per-repository answers, which no job calls yet,
and the lag and listing-age series of section 9; nothing else in this document is. It extends
section 6 of [`version-control-support.md`](version-control-support.md), which
owns the `forges` and `repositories` lists, and it changes five statements of
[`proposal-outcome-readings.md`](proposal-outcome-readings.md), listed in section 6.4.

## Summary

| Decision              | What changes                                                                                                                                                                                                                                                                                                                     | Section |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- |
| The limit             | `spec.integration.repositories` accepts 800 entries instead of 64.                                                                                                                                                                                                                                                               | 4       |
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
- the conversation sweep, refused for rate limit on one repository, notes it and goes on to the
  next, which is refused too. The issue poll did the same until its walk was built (section 7): it
  now leaves the refused quota's repositories for a later run;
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
object. Going past 800 means splitting the minter's policies, and is later work.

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
runs. This design has it read the list from there at start as well, and the chart stops rendering
the variable for it. A console without a client (`webConsole.environment.enabled: false`) has no
other source, so the chart keeps the variable for that setup only, and refuses to render a list
too large for it with a message that names the setting.

The web console also has two caps of 50 entries of its own, `maxGitOpsRepos` in
`a2a/cmd/web-console/main.go` and `maxRepositoriesCount` in `repositories.go`. Section 8 raises
both with the list.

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

| Priority                              | Jobs                                                                                                                                                                                            | Why it sits there                                                                                                                            |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 1, a person or an incident is waiting | the API calls of an agent's own task (proposal create and update, views, comments); the first listing of each repository after a broker start, while the quota is above the reserve (section 7) | someone sees the delay                                                                                                                       |
| 2, the agent's intake                 | the issue poll, the pull request conversation sweep's visits, the refresh of the shared proposal listing (section 6.4)                                                                          | lateness here is the agent not noticing work, or an incident's pull request being refused (the incident count reads this listing, section 7) |
| 3, kept state                         | the background job's revision check, for the runbook lookup and the fleet audit's search                                                                                                        | lateness makes an answer older, not wrong                                                                                                    |
| 4, numbers and scans                  | the readings sweep's listing and details, memory scans, on-demand scans over every repository                                                                                                   | nobody acts on these within minutes                                                                                                          |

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
  of running freely for the first minutes of each window and then stopping until the reset.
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

On GitLab the two questions stay two shapes of the batch verb, because they differ in kind. "Open
issues carrying the in-progress label" finds stuck claims, which by definition were not updated
lately. "Issues updated since the last run" finds repositories with new activity. A repository
with a row in the second gets one ordinary listing of its open issues in the same run, so the
resolver chooses from the whole set as it does today, and the repository keeps getting that
listing for as long as the resolver leaves eligible issues there untaken. Which repositories those
are is kept in the poll's position file, with each repository's time T (section 5).

The batch verb has since gained a shape for the poll's second question itself, "open issues that
carry none of the skip labels" (`issues-unlabelled`). Section 6.6 describes it. The poll does not
call it yet.

### 6.4 Jobs that ask the same question share one answer

Today three jobs each ask every repository which pull requests the agent has open. The broker asks
once and keeps the answer, and two of the three jobs read it without calling the forge.

Three jobs ask each repository for the install's proposals. The conversation sweep and the
incident count need the open ones. The readings sweep's step 1 needs every state, up to a
thousand a repository, with the forge's total.

**The shared listing.** The broker keeps, for each managed repository, the open proposals the
install authored: number, branch, source repository, labels and update time. It refreshes them every
10 minutes as priority 2, and answers the conversation sweep and the incident count from them:

- on GitLab through the batch verb;
- elsewhere with one listing call per repository. On GitHub that is the pull request listing for
  state open, with the tag of section 6.2, paged to its end, and the author compared in the
  broker, because that listing takes no author filter. That is acceptable for open proposals,
  where the walk goes to the end. It is not for the readings sweep's walk over every state, which
  is bounded and stays filtered by author at the forge;
- a proposal the broker itself opens is added to the kept listing at once.

**The readings sweep's step 1** keeps its own listing over every state and its own call (on GitHub
the search call, on its own quota and pace), as priority 4. It stops asking every repository every
240 seconds. It lists a repository when:

- that repository's shared listing changed: a proposal appeared in it, left it, or has a newer
  update time. A proposal changes state only by entering or leaving the open set, so this catches
  a merge, a close and a reopen, and the update time catches a review, a comment or a commit on
  an open proposal, which step 2 reads;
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
   change, the ones the three rules above name.
3. **How old a reading is.** A reading is at most one 240-second interval old today, so a merge
   reaches `status.usage` within two operator polls. After this change it is up to 10 minutes until
   the shared listing shows the merge, then the sweep's interval, then the operator's poll: about 19
   minutes, or four polls, and longer while the refresh is held. The intent that document states,
   latency of minutes to an hour, still holds where the refresh keeps its timer.
4. **When a reading counts as current.** Today a reading is taken when every repository completed
   step 1, and is left out once it is an hour old, so that a forge outage shows as an absent number
   and not a frozen one. After this change an unchanged shared listing is what confirms a
   repository's reading. A repository whose shared-listing entry is more than an hour old, or whose
   refresh failed, withholds its reading exactly as a failed step 1 does today. After a broker start
   step 1 lists every repository once as priority 4, and the numbers are absent until that pass is
   done: about two hours at 800 repositories on a per-repository forge with 5,000 calls an hour.
5. **Step 2's cap.** `VCS_READINGS_DETAIL_CALLS_PER_HOUR` stays as a cap on step 2. Step 2's calls
   are also priority 4 calls of the one budget, so they are held when section 5 says so.

The first statement exists because the sweep's readings are all-or-nothing and may be withheld,
which is right for a dashboard and wrong to decide from. The shared listing has its own contract:

- it is kept per repository, each with its own read time, never all-or-nothing;
- an answer served from it carries, for each repository, the time its rows were read: the time
  the listing of that repository began, however long it took;
- a caller may state the oldest age it accepts, and a repository older than that, not read yet since
  the broker started (`never_listed`), with no listing because the refreshes tried so far failed
  (`read_failed`, with their count), refused by the forge as missing or not readable, or holding more
  open pull requests than a refresh reads to their end, is answered "unknown" with the reason, never
  with rows passed off as current;
- the readings sweep reads it only as the signal above and keeps its own rule for withholding a
  reading.

**Switch.** The listing is off unless `CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING=on` (or `true`, `1`,
`yes`) is set in `spec.deployment.env`, because no job reads it yet and its refresh would spend
forge quota for nothing. Off, the broker starts no refresh, makes no forge or identity call for it,
and refuses `proposal-listing` with 503 `PROPOSAL_LISTING_UNAVAILABLE` and a message that names the
switch. Unset or `off` leaves it off, and so does any other value, with a warning. The change that
adds the first reader turns it on by default; installs that share one App installation, as the eval
lanes do, then set it off as they set the readings sweep's switch.

Where step 1 is an ordinary API call this removes the largest single spender of section 3. On GitHub
it takes the same load off the search quota.

### 6.5 Calls per repository, before and after

| Path                             | Calls an hour for one repository                                                                                                                                                                         |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Today                            | 33 to 39 (on GitHub 18 to 24 REST calls and 15 search calls)                                                                                                                                             |
| Per repository, with 6.3 and 6.4 | about 18: open issue listing 6, open proposal listing 6, runbook revision check 6. 6 more for a repository with 100 open issues or more, and one readings listing when the repository's proposals change |
| GitHub, with 6.2 as well         | close to 0 for a quiet repository, if section 6.2 holds with minted tokens                                                                                                                               |
| Combined requests, GitLab        | about 1.9 as built: 255 requests a run for 800 repositories. About 1 at the largest sizes that were answered: 135 requests a run. Both are broken down below                                             |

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
shape by the broker's refresh.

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
skips it in this pass and does not count it as a repository with nothing in it.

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
learns for each repository whether such an issue exists, and gets the rows it ranks. On GitLab it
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
  listing's "changed since" check, the poll's `since`), in the change that moves the job.

Upgrade order. The verb has no caller yet, so this change alone alters no job. For the changes
that follow:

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

## 7. Each job after the change

**Issue poll.** Every 10 minutes, priority 2, over the managed repositories, as section 6.3
describes. On GitLab it is two batch shapes and a follow-up listing for each repository with new
activity; section 6.6 adds a shape that asks the poll's second question directly, which the poll
does not call yet. Elsewhere it is one listing of open issues per repository, five repositories at a time,
with a saved position and a time limit of 8 minutes a run. At the measured 0.8 to 1.4 seconds a
call that is 1,700 to 3,000 calls a run, so on such a forge the quota and not the clock sets the
lag at 800. The walking run's timeout is a fixed 585 seconds (`RESOLVER_TIMEOUT_S`): that limit,
60 seconds to finish and 45 for the hop into the sandbox. The timeout of 300 seconds times the
repository count stays, as `RESOLVER_PLAIN_TIMEOUT_PER_REPO_S`, for the plain poll the scan gate
runs when the resolver in the sandbox does not know the walk.

The walk is built, on every forge, GitLab included until its batch shapes are. The scan gate keeps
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
minutes after it is written, against 10 today.

**Readings sweep.** Step 1 lists a repository only when section 6.4 says so. Step 2 keeps its cap
of 1,000 calls an hour. Both are priority 4.

**Incident pull request count.** Reads the shared listing and makes no forge call of its own. The
count is the incident branches in each managed repository's latest listing, whatever its age,
plus every reservation in its own table that is not yet released. One thing changes in what is
counted: the listing holds proposals the install authored, so a pull request someone else opens
from a branch with the incident prefix no longer counts; the limit is on the install's own.

The reservation table keeps its columns. A reservation is made before the triage starts, when no
repository is known yet, so it cannot name one. It is released as today when a listing shows its
branch (the pull request is then counted from the listing), when its pull request card is done
or archived, or when its triage did not start. The time-based release
(`TRIAGE_PR_RESERVATION_MAX_S`) gets one more condition: it applies only once every managed
repository that has a listing was listed after the reservation was made. Without that, an old
listing could miss the reservation's pull request at the moment the reservation is dropped.

An old listing can over-count, by a pull request a person merged or closed since. It under-counts
in two ways, each until the next refresh. One is a pull request reopened since the listing. The
other is only in a repository with more than one page of open pull requests: the pages are read by
number with no snapshot, so a pull request merged or closed between two page reads moves the rows
after it up by one, and the open pull request that crosses the page boundary is skipped by that
refresh. A listing that a hold stops between two pages goes on from the next page when the hold
ends, so the time between its page reads, and with it the chance of a skipped row, grows by the
hold. So the install's limit holds on a slow forge and under a hold, except by such a skipped row
for one refresh.

A refresh is one call for one repository's open proposals, or one call a page where a repository
has more than a page of them. The first refresh for each credential after a start also makes one
identity call, to learn the login whose proposals are the install's. It ends in one of four ways:

| The call's outcome                                                                                               | What the broker does                                                                                                                                |
| ---------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| The forge returns the list                                                                                       | Stores it as the repository's listing and clears its count of failures                                                                              |
| No usable answer: a timeout, a connection error, a server error from the forge, or an answer that cannot be read | A failed refresh. A repository that has a listing keeps it; one never listed since the start has one more failure counted and answers `read_failed` |
| The forge refuses the repository as missing or not readable                                                      | Not a failure: the repository counts as holding none at once                                                                                        |
| The forge refuses for rate limit, or the broker holds the call                                                   | Not a failure: the repository stays as it was and is tried again                                                                                    |

One failed refresh has its own reason, `too_many_open`: the repository holds more open pull requests
than a refresh reads to their end. The Gitea adapter reads 20 pages of 50 and needs an empty page to
know the list ended, so it reads a repository to its end up to 950 open pull requests, and fewer on a
Gitea whose pages are smaller than 50; the `limit` it reports is 1000 either way. On every forge the
refresh itself stops after 100 pages of 100. The forge answered, so this is not counted as a
failure and the repository never counts as holding none for it. The broker logs one warning when it
starts and one when the repository is listed again. What the repository answers depends on whether it
had a listing before. With none, or with one older than the caller accepts, the answer is "unknown"
with that reason, the number of rows the refresh reads and a sentence saying so. With a listing from
before that the caller still accepts, the answer stays "listed" with those rows and their read time,
and carries the same reason and number with a sentence saying the rows are from the last listing
before and are not refreshed.

Three cases have no usable listing:

- after a broker start no repository has been listed yet. The first refresh of each repository after
  a start runs as priority 1 while the forge reports more quota left than the reserve, and as
  priority 2 otherwise. So the pass never spends the reserve, and a broker that keeps restarting
  cannot either. The pass is one call a repository on the per-repository path, and one identity
  call for each credential, and takes a few minutes at 800. Until a repository is listed the count is unknown, so a restart when the quota is
  already at the reserve leaves the count unknown until the reset. That is the one case in this
  design where an incident's pull request waits on the quota;
- a repository the forge refuses as missing or not readable, by the provider's error code and not
  the HTTP status (GitHub also answers a rate-limit refusal with 403), counts as holding none;
- a repository that has never been listed since the start and fails three refreshes in a row, each
  in a separate pass, for any other reason also counts as holding none (a rate-limit refusal or a
  broker hold is not a failure, and leaves the repository unknown), so one repository that keeps
  timing out among 800 does not stop every incident's pull request. A repository that was listed
  keeps its last listing through a failure.

The last two cases are bounded together. Today a count that cannot be read is taken as the limit
reached (`TRIAGE_PR_UNCOUNTED_AT_LIMIT`), so a forge outage cannot lift the install's limit. That
has to stay true. A few repositories that were renamed, removed or lost their access do not look
like an outage; many at once do, and so does a lost credential. So repositories count as holding
none only up to a bound: a tenth of the managed repositories, at least three for a smaller install,
and never as many as half. Past the bound the count is unknown.

| Managed repositories | Most that may count as none                | Why                                                                     |
| -------------------- | ------------------------------------------ | ----------------------------------------------------------------------- |
| 1 or 2               | 0                                          | one unreadable is already half or all; it cannot be told from an outage |
| 3 or 4               | 1                                          | fewer than half                                                         |
| 5 or 6               | 2                                          | fewer than half                                                         |
| 7 to 39              | 3                                          | a floor, so one or two bad repositories never block                     |
| 40 and more          | a tenth, rounded down (6 at 64, 80 at 800) |                                                                         |

The broker keeps the list of the repositories it counts as holding none, each with the reason and
the time it was first counted so. The list is in memory and is built again after a start. A
repository that enters or leaves the list writes one warning to the log, with its name and the
reason, and the size of the list is a metric, so an alert can fire before the bound is reached. When
a repository has been on the list for a day, the agent posts one chat notice that names it and asks
for the list or the access to be corrected: one notice for a repository, not one for each refresh.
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

## 8. The web console

- `maxGitOpsRepos` and the cap in `repositories.go` go to the CRD's limit, read from one constant.
- A console with a Kubernetes client reads its list from the PlatformAgent at start instead of
  from `GITOPS_REPOS`. The chart renders that variable only for a console without a client, and
  refuses a list too large for it (section 4).
- The 64 KiB limit on a save's body is raised to fit 800 entries at the schema's longest field
  lengths, and stays a named constant.
- The repository page gets a search box that filters by name as the user types, and pages of 25
  with a selector for 25, 50 or 100. Both live in the page; there is no install setting.
- A save still sends the whole list, so admission still sees the whole list.

## 9. What an operator sees

Metrics, on the broker's existing endpoint, with closed label sets:

- forge calls by job priority and provider, so the spend of each priority is a rate an operator can
  chart;
- each quota last reported, limit and remaining, by provider and by which of its quotas
  (`resource`): where a quota has several scopes, the one with the least remaining;
- calls held for budget, by job priority;
- for each job that walks the list, its lag;
- the age of the oldest entry in the shared listing;
- incident counts that came back unknown, and the number of repositories counted as holding none
  for the incident count, by reason ("not found or not readable", or failed refreshes).

Logs: one line when a priority starts being held for a quota scope and one when it stops, with the
remaining quota and the reset time; one line a pass when a walking job finishes behind its timer,
with how far behind; one line when a repository starts or stops counting as holding none for the
incident count.

Chat: one notice for a repository that has counted as holding none for a day, and one when the
issue poll has been stopped by the rate limit for more than an hour (section 7).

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
255 requests in 10 minutes with the sizes as built (section 6.5), 124 of them the issue poll's.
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
  or one never listed that fails three refreshes, counts as holding none (section 7). The reason is
  the size of the list: at 800 repositories, one that cannot be read would otherwise stop every
  incident's pull request. The loosening is bounded: past a tenth of the managed repositories (at
  least three for a smaller install, never as many as half) the count is unknown and the limit holds
  as it does today. Under that
  bound the limit can be passed by the incident pull requests open in the repositories counted as
  none, and each of those is a warning in the log and a count in a metric.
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
5. The limit, 64 to 800, with the docs table and the scale run as its evidence.

The limit is last, so that an install is not invited past 64 while any consumer of the list
cannot take it. Until step 5 an install stays at 64 or fewer and gets the changes of steps 2 to
4 as they land, the older dashboard reading of section 6.4 and the kept folder included.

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
- The bound on repositories counted as holding none for the incident count (section 7): a tenth,
  with a floor of three, is a first figure.

### Code and choices not yet settled

- Where the kept folder lives so that no agent tool can write it, or the move of the kept copies
  into the broker.
- How large the kept folder gets at 800 repositories, in particular for repositories with no
  intent file, whose whole tree the search reads today.
- The exact metric name and label set of the incident-count series (section 9), in the style of
  the existing `kubeagents_vcs_*` series. The lag and listing-age series are built:
  `kubeagents_vcs_forge_job_lag_seconds{job}`, so far for `proposal-listing` alone, and
  `kubeagents_vcs_forge_proposal_listing_oldest_age_seconds`. The issue poll walks the list and has
  no lag series and no behind-its-timer log line yet.
- `post_merge_check.py` and `chat_delivery_watch.py` were not traced for per-repository loops.

### What the shared listing does not do yet

The shared listing of section 6.4 is built on its own (`agents/platform/scripts/proposal_listing.py`):
the broker, on an install that turns it on, refreshes it every 10 minutes as `proposal-listing` and answers it through the
`proposal-listing` verb, for one repository or for every repository it keeps a listing for (the
managed list less the project repositories), with each repository's read time and the "unknown"
answer.

A refresh that the budget holds, or that the forge refuses for rate limit, stops the pass ("What a
job does when it is held"). A listing stopped between two pages keeps the pages it has read and
goes on from the next one, so every call the budget allows moves it forward. When the pass goes on,
the broker reads the managed list again and reads no repository that has left it. A forge refusal
that names no wait is tried again after 60 seconds, and each such refusal in a row doubles the
wait, up to one hour.

These parts come with later changes:

- No job reads it. The conversation sweep, the incident count and the readings sweep's step 1 each
  move onto it in their own change.
- Every forge takes the per-repository path. The batch verb of section 6.1 is built, and the
  refresh does not call it yet.
- The listing call sends no tag (section 6.2), so an unchanged listing still costs a call.
- The author is compared in the broker on every forge.
- A first refresh is priority 1 only while the forge has reported, for that repository's quota (its
  host and scope), a count above the reserve in a window that has not ended. It is priority 2 on a
  forge that reports no count, for the first call on each quota after a start, and again once a
  reported window has ended, until a call reports the next one.
- The broker keeps no list of repositories counted as holding none. A repository the forge refuses,
  and one with no listing whose refresh failed, from the first failure, is answered "unknown". The
  list, its warnings, its metric and its bound (sections 7 and 9) come with the incident count.

### What the budget does not do until a job is moved onto it

The budget of section 5 is built first and on its own (`agents/platform/scripts/forge_budget.py`):
it counts every call, keeps the forge's reading per quota scope and resource, and holds a named
job. The request path on GitHub reports its reading: `gh api --include` prints the answer's headers
before the body, and the CLI transport reads the quota from them and hands on the body alone. These
parts of section 5 come with the work that moves a job onto it:

- Only the refresh of the shared listing (`proposal-listing`) and the scan gate's issue poll name
  their jobs. Every other call is priority 1, the broker's readings sweep included, and is never
  held. Each job names itself in the change that moves it.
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
- Nothing reads the marker of a broker hold. The issue poll does not need it: it leaves a quota
  behind at a rate-limit answer from the broker or the forge alike, and posts only as section 7
  says. The scan
  gate's other sweeps and the readings sweep would treat a hold as the forge's refusal, with the
  chat notice and the rate-limited connection state section 5 rules out, so each learns the marker
  in the change that names its job.
- A hold says when one call is earned. A request that makes several forge calls can be held again
  part of the way through, with its earlier calls sent.

## 16. Relation to the project set

The broker already keeps a third set, `project_repos`, beside the managed and context ones. A
`project` role in the CRD field would change what kinds of entry the list holds; this design
changes how many it holds and how the list is walked. A repository in any role counts toward the
same limit of 800, and a job that walks the project set takes a priority and a position like the
ones here.
