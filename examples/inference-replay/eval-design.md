# Inference replay for evals

> **STATUS — proposal; measured; shadow mode on by default in CI; the replay lane wired into CI,
> waiting on its bucket and its Prow job.** A prototype proxy was run against a dev install on 2026-10-31
> to 2026-11-02, and the replay lane's modes on 2026-11-04 and 05 (see "Replay lane trials").
> [`hack/replay-proxy/`](../../hack/replay-proxy/README.md) has the proxy with its shadow, record
> and replay modes, its fingerprint log, the scrubbed request store, the hit-rate script, the lane's
> report, the baseline report and the CI collector. The chart carries the proxy behind `litellm.replayShadow`, and
> `hack/ci-deploy.sh` and `hack/ci-eval-pr.sh` deploy it in shadow mode on every Prow presubmit and
> nightly and copy its output to a private bucket in `kube-agents-prow` (`EVAL_REPLAY_SHADOW=false`
> turns it off). A nightly running as `eval-baseline-recorder` deploys it in record mode, and the
> replay lane (`EVAL_REPLAY_LANE=true`) in replay mode: Rollout step 2 below says what is built. The
> collision report (Rollout step 1) is not built yet. Shadow and record mode change no verdict.

**Scope:** serving recorded model answers to eval runs whose model input has not changed, so a
presubmit pays for inference only from the first point where a run differs from one already graded.
**Owns:** the cache key and its normalization rules, where the proxy sits, which recordings may be
served, and the rollout stages. The gate's ladder and roster stay in
[`testing-strategy.md`](../../docs/designs/testing-strategy.md) §4.2; the eval transport stays in
[`eval-next-transport.md`](../../docs/designs/eval-next-transport.md). The example proxy in this
directory ([`README.md`](README.md)) is the starting point and is superseded by the design here
for eval use. The kustomize integration under `k8s-operator/config/integrations/inference-replay/`
labels its proxy `app: standalone-replay`, which the worker pods' egress policies (A2A sessions and
Cluster Agents) do not admit under `spec.mode: next` (see "Where the proxy runs"), so it is not a
base for this either.

## The problem

Most of a presubmit's inference repeats work the eval suite has already done. A pull request
that changes nothing a case depends on still pays for every model call in every repetition of that
case. One 36-run presubmit build measured on 2026-10-20 sent 48.6M prompt tokens against 311k
output tokens; agent spend was $46–82 per build at list price, and the fan-out cases dominate it.
Model time is at most 73% of a run's wall clock (agent execution including its tool calls); the
remainder is tool time, the dispatcher, and the judge.

## How replay works

A proxy sits between the agents and LiteLLM. Every `/v1/chat/completions` request is normalized
(next section) and hashed. On a miss the request goes to the model, the answer is streamed back,
and the answer is stored under the hash. On a hit the stored answer is returned without a model
call.

```mermaid
flowchart LR
    agents["Agent pods<br/>platform agent, Cluster Agents, sessions"]
    proxy["Replay proxy<br/>normalize, then hash"]
    cache[("Recorded answers")]
    litellm["LiteLLM"]
    model["Model"]
    agents -- "chat request" --> proxy
    proxy -- "hit: recorded answer,<br/>this run's IDs filled in" --> agents
    proxy <-- "look up, or store on a miss" --> cache
    proxy -- "miss" --> litellm --> model
```

Three properties make this sound for grading:

- **A hit means the model saw the same input.** The key covers the whole request: system prompt,
  tool schemas, the model alias, and every message so far, including every tool result, except
  what the [normalization rules](#normalization) drop or fix (the recent-work digest, the sandbox
  kernel, and the others listed there). That includes settings like temperature, max tokens,
  reasoning settings and tool choice; only fields that change how the answer is delivered
  (`stream`) or who is asking (`user`, `metadata`) are left out. A stored answer is a real sample from the model for
  that exact input. What serving it loses is independence between samples. The shared nightly
  cache keeps answers from failing runs as well as passing ones (below), so it is not biased
  towards passing; a pull request's own answers and the merge copy stay pass-only.
- **Tools still run.** Only model calls are replayed. `kubectl`, `gcloud`, scripts and GitHub
  writes execute live, and the verifiers grade the live state and the delivered report. A tool
  result that differs from the recording changes the next request, which misses, and from there
  the run is live.
- **A change under test misses.** A pull request that edits a prompt, a skill the run reads, a
  script's output, or a tool schema changes a request, and the run is graded live from that point.
  A pull request that changes nothing in a case's path replays it.

A run therefore replays up to its first tool result that differs from the recording, and is live
from the next request on. This is the safety run from "Measurements": the pod was fixed between the
recording and the replay.

```mermaid
flowchart LR
    s1["Read card<br/>(replayed)"] --> s2["Delegate<br/>(replayed)"] --> s3["kubectl get deploy<br/>(runs live, as every tool does)"]
    s3 --> d{"Same result as<br/>the recording?"}
    d -- "yes" --> h["Next request hits:<br/>recorded answer"]
    d -- "no: the pod was fixed" --> l["Next request misses:<br/>live from here on,<br/>reports healthy"]
```

## Normalization

Raw requests never repeat. Kanban task IDs, pod name suffixes, UIDs, timestamps, ages, process and
row IDs, and scratch file names differ every run, and one difference poisons every later request
in the conversation, because each request embeds the ones before it. Hashing near-raw bodies (only a
per-message `timestamp` stripped), as the example proxy does, gave 5–7% token-weighted hits in a two-run measurement on a dev install on 2026-09-04.

The normalizer replaces each identifier with a placeholder numbered by first appearance in the
request (`⟦TASK_1⟧`, `⟦POD_2⟧`, `⟦AGEms_1⟧`), and the mapping works both ways. A stored answer
is kept with placeholders; on a hit the placeholders are filled from the current request's
values, so a replayed `kanban_show` names this run's card, not the recording's. An answer that
names a placeholder the current request does not bind is not served.

```mermaid
flowchart LR
    subgraph rec["Run 1: recording"]
        direction TB
        a1["Agent asks:<br/>work kanban task t_3c176184"]
        a2["Proxy swaps the ID:<br/>work kanban task ⟦TASK_1⟧<br/>(not in cache: ask the model)"]
        a3["Model answers:<br/>kanban_show(t_3c176184)"]
        a4["Proxy saves the answer as:<br/>kanban_show(⟦TASK_1⟧)"]
        a1 --> a2 --> a3 --> a4
    end
    subgraph rep["Run 2: later run"]
        direction TB
        b1["Agent asks:<br/>work kanban task t_9a02e1f7"]
        b2["Proxy swaps the ID:<br/>work kanban task ⟦TASK_1⟧<br/>(same as run 1: a hit)"]
        b3["Proxy fills in this run's ID:<br/>kanban_show(t_9a02e1f7)<br/>(no model call)"]
        b1 --> b2 --> b3
    end
    a4 -. "saved answer reused" .-> b3
```

The rules that keep this safe:

- **Identifiers only, never state.** Counts, statuses, restart numbers, versions (bar the sandbox
  kernel in the system prompt, below), scores and zones stay literal; they are what the agent reasons about. A crashlooping pod's restart count
  rises between runs, so cases with a live defect replay less, and that is correct. A pod name's template
  hash gets a placeholder of its own, which a `pod-template-hash` label or plain ReplicaSet name
  (`web-<hash>`) shares once a pod name or label has bound it: later in the request, and anywhere in
  the same string. A hash the key already kept as written, such as a ReplicaSet named in an earlier
  message or JSON value than any of its pods, stays as written for the whole request. Still as
  written: a ReplicaSet named after its pods, or earlier in the same string, as a JSON object key
  or escaped, shortened or joined by `_`; an all-digit hash, which stays one value with the pod's suffix; and a pod's
  `generateName`, which keeps `kubectl get pod -o json/yaml` output from matching across builds
  that change the hash.
- **Only real ages are treated as ages, and they keep their step.** An age keys as the step of
  `kubectl`'s own age format its length falls in (under 2m, 10m, 3h, 8h, 2d, 8d, 2y, 8y, or older),
  with the under-10m step split once more at 5m, the kubelet's CrashLoopBackOff cap, never as its
  number: `5m` and `9m30s` key alike, and so do `52m` and `78m`, but a pod Pending `4m` and one
  Pending `78m`, or a last BackOff `3m` ago and one `7m` ago, key apart, because a pod being just
  created instead of stuck, or still crash-looping instead of stopped, can be the whole finding.
  An age in words (`2 hours ago`) also keys the unit word it is written in, so `52 minutes ago`
  and `2 hours ago` stay apart. Which of two ages in the same step is older is not kept. And
  something only counts as an age when it clearly is one: in an `AGE` column, an `age:` or
  `lastSeen` field, or "… ago". Kubernetes writes CPU the same way (`120m` means 0.12 of a core),
  and cases get graded on CPU and memory numbers, so those are never touched. (The prototype
  swapped any number ending in `m`; this rule replaces that.) One exception: the age after the start
  time in a card view's prior-attempt heading (`… 2026-12-03 07:38, just now)` or `1m ago)`)
  becomes one token with no unit, since the start time's token already says how long ago in
  equal or coarser steps, and an answer repeating it is not saved.
- **A table is re-padded to its placeholders.** `kubectl` pads each column to its longest value, so
  an IP or pod name one character longer in one run moves the spacing of the whole table even after
  both are swapped. Each table outside the model's own messages is re-padded to the cells as the key
  writes them, and marked as re-padded so it never keys like a table left as written, but only when
  every row has a value at each of the header's column positions; a table with a blank cell stays as
  written, since splitting it on its gaps could move a value under the wrong column.
- **Times and IP addresses keep what they mean.** A timestamp isn't just an ID: whether it's in the
  past or the future can be the whole finding (an expired certificate, a CronJob that hasn't run for
  a month). So timestamps, both dates and epoch seconds, become a token for roughly how far from now
  they are ("minutes ago", "days ago", "in the future", and so on), and an expired certificate never
  matches a valid one. Anything in the last hour is one token and anything in the next hour
  another, so run-to-run timing jitter (a card read 50 or 70 seconds after it was claimed) doesn't change the
  key. The time on an `ls -la` line for `..` is one fixed token: it is the parent directory's
  mtime, which tracks how long the install has been up. A spelled-out date with no time of day, like the "Conversation started: Thursday, November
  05, 2026" line Hermes puts in the system prompt, becomes how many calendar days it is from the
  request's own day instead ("today", "yesterday", "days ago", ...), counted in the time zone
  written after it, so a nightly recorded on Wednesday still matches a presubmit on Thursday. A
  date-only `2026-11-05` and an `ls -l` date with a year are counted the same way. Any of these
  with a time of day beside it stays as written, since counting days would drop the time and give
  two moments a day apart one key: a time on the same line, within 30 characters across a line
  break (real or a JSON-escaped `\n`), or anywhere in another value or key of a JSON object or
  list that encloses the date, at any depth and inside strings that are JSON documents. Only what
  the key keeps is read: a time inside a timestamp that is itself turned into a how-far-from-now
  token doesn't count, since that token keeps its hour, and neither does one in a value the key
  drops or replaces with a placeholder. Dotted and compact times (`10.42.01`, `1042Z`) aren't
  read, since they look like version numbers. The one exception is a 14-digit UTC stamp
  (`20261203083630`, what `date -u +%Y%m%d%H%M%S` prints for a branch name) from the hour before
  the request: it is this run's, so it gets a numbered placeholder and is put back in answers like
  an identifier; an older or future one stays as written. An answer that names one of these dates
  isn't saved, since replayed the next day it would carry the wrong date.
  The answer is read for dates in any common shape (`memory/2026-11-04.md`, `20261104`,
  `11/04/2026`, "4 November", "nov-04"), and today's date also counts without the year or by its
  weekday ("findings for November 04"). In the dev-install trials that was 1 of 153 saved answers. Epoch seconds count only under a key that names a time (`created_at`, `ts`,
  `timestamp`); any other 10-digit number, like `memory: 1717986918`, isn't read as a time. IP
  addresses stay as they are whenever the request mentions a network range (like `10.0.0.0/16`),
  because then which range an IP falls in can matter. Special-purpose addresses always stay as they
  are: loopback (`127.0.0.0/8`), `0.0.0.0`, link-local (`169.254.0.0/16`, which holds the metadata
  server) and `255.255.255.255`. Each means the same thing in every run, so a placeholder would only
  make `127.0.0.1` key like `0.0.0.0`.
- **Opaque fields are never edited.** Fields named for signatures, `provider_specific_fields`,
  and the `id`/`tool_call_id` of tool calls: LiteLLM embeds Gemini's thought signature in
  tool-call ids (`call_…__thought__<base64>`), and rewriting a digit inside it corrupts the
  signature. The prototype did exactly this before it was fixed. In the key, each of these
  becomes one placeholder for the whole value, numbered by first appearance, so a tool result
  still points at the same call. Live runs get new signatures every time, so keeping them as they
  are would stop almost every match after the first tool call. The cost is that two requests that
  differ only in a signature count as the same. Only the `id` of an entry in a message's
  `tool_calls` list is treated this way, whatever its prefix (`call_…` from Gemini, `toolu_…` from
  Claude); any other `id` field, like a card or a cluster, goes through the normal rules.
- **Answers are rewritten where the key found the value, and never for bare numbers.** Each kind
  of identifier is found in an answer by the same pattern that found it in the request, so
  `--id=t_…` or `~/.hermes/sessions/<session>/` in an answer is swapped wherever the key swapped
  it. A tool call's JSON arguments are read as the key reads them, parsed first. Anything else the
  request bound is swapped only where it is a whole token, and an unrelated `99` in an answer
  never becomes this run's row id. Ages are never swapped into an answer (below). The key gives
  each assistant message in a request's history the same whole-token and bare-commit swaps, with
  the values bound before it, so a served answer that comes back on the next turn with this run's
  values keys as the recording's did.
- **An answer that would keep an identifier isn't saved.** After the rewrite, if the answer still
  holds an identifier or IP the request bound, anywhere, it isn't saved, because a replay would act
  on the recording's card or pod. Nor is one that names an identifier the request never bound, like
  a card that appears only in the recent-work digest the key drops: no placeholder could bring it
  up to date. In the lane trials' 351 answers the first rule refused none and the second refused 8
  (7 cards named only in the digest, 1 pod name no request held).
- **A timestamp an answer copies is restored; one the model made isn't saved.** The key buckets
  timestamps (below), but the mapping also keeps each timestamp's exact text and where it sat, in
  order, outside the model's own messages. An answer quoting a timestamp the request holds
  verbatim, usually from a tool's output, keeps a placeholder naming every place that text sat,
  and is served with this run's timestamp from the same places, so the next request, which echoes
  it, buckets the same as in the recording. Two requests with the same key have the same buckets
  in the same places, so a place is the same field in both runs. If this run has different
  timestamps in those places (the recording's start time equalled its last transition, this run's
  are a second apart), the answer isn't served. An answer quoting a timestamp found nowhere in the
  request isn't saved. In the
  lane trials' 351 answers, 33 quoted a timestamp and are now restored, and 2 quoted one the
  request doesn't hold (a date written on its own, and a reformatted time) and are refused.
- **Ages are never put back, and an answer that repeats one isn't saved.** An age is a reading of
  the clock: served as this run's, `--since 5m` after a pod aged `5m` would become `--since 3m`, and
  a fixed "last 24h" that happened to equal an age would change too. In the lane trials' 351
  answers this refused 20.
- **An answer to a request that holds a secret read isn't saved.** If a tool call earlier in the
  conversation printed a secret's value (`kubectl get secret … | base64 -d`), the answer could
  repeat it in a form no scrubber recognises, so the conversation runs live from the read on. In
  the lane trials 73 of 829 requests (10% of prompt tokens) came after a secret read.
- **An answer's reasoning is checked and not kept.** Its reasoning text and thinking blocks are
  scrubbed for credentials like the rest of the answer, and an answer whose reasoning holds one
  isn't saved. `reasoning_content` isn't saved at all: the client never sends it back, so no later
  key needs it. Thinking blocks are kept, since a client that sends them back keys on them.
- **An answer that repeats a number we swapped isn't saved.** Some values are swapped in the
  request but can't safely be put back in an answer: bare numbers like a `pid`, a row `id`, a
  kanban `comment_id`, `resourceVersion` or `generation`, the `build-id` label most bench fixtures
  put on what they plant (the Prow build id), and epoch timestamps, which become an unnumbered
  how-far-from-now time token. If the model's answer repeats one of those values (say it answers
  `kill 4821` after reading `pid 4821`), a later run would get the old number back. So the proxy checks each answer before
  saving it, and if it repeats any of those values, it doesn't save it. That request just goes to
  the model next time, which is always safe. A short swapped number (under 4 digits, like
  `generation: 1` or a kanban `run_id: 190`) only counts as repeated next to one of those keys
  (`generation=1`, "the run_id is 190"), and a swapped `comment_id` next to the word "comment" too:
  the dev-install dry run showed that counting any bare `1`
  (`2>&1`, "revision 1") marked about one answer in seven unsaveable.
- **Hermes' recent-work digest is dropped from the key.** Every card view ends with
  `## Recent work by @<assignee>`, the assignee's last five runs on other cards, so the first
  card read differs between otherwise identical runs. The same block leaks earlier repetitions'
  answers into later ones, live or replayed (#1730). Its heading goes too, with the blank line
  before it: whether a view has a digest at all depends on whether the assignee happened to finish
  another card first, so a view with one keys the same as a view without. What an answer must not
  repeat from a dropped digest still counts, as for a dropped event below: its keyed numbers,
  epoch times, ages and dates, and any run of seven or more hex digits it holds outside an
  identifier (a commit written as plain hex), since no placeholder can bring them up to date.
  Stripping it is a stopgap; fixing #1730 removes the need.
- **A card's `queued` events are dropped from the key, like its heartbeats.** The dispatcher adds
  one when the card waited for a free worker ("Queued: the system is busy", with how many were
  running), so whether a card has one depends on what else was running. What an answer must not
  repeat from a dropped heartbeat or queued event still counts. An answer isn't saved if it
  repeats the event's epoch `created_at` or another keyed number, an age or a date in it, or one
  of the numbers in its payload (`running`, `limit`, `ahead`). For a payload number, the answer
  must repeat it either next to its key (`running: 4`) or anywhere in an answer that talks about
  the queue ("queued", "ahead", "behind", "system is busy"). Refusing every answer that holds the
  same small number would refuse about one answer in five after a queued card, and none of the
  64,027 distinct assistant messages stored from the Nov 7 nightlies and presubmits mentions a
  queued event.
- **The front door's `kanban_create` queue fields are dropped from the key.** When the new card's
  class has no free worker slot at that moment, the result carries `"queued": true` and
  `"queue": {"running": N, "limit": M}`, and neither key otherwise; being queued doesn't change
  the card's status (only a `ready` card can carry the fields), and the thread hears about the wait from the dispatcher's queued event above, not
  from the model. So in a tool message answering a `kanban_create` call, a result holding
  `task_id` and `subscribed` keys the same queued or not, also when Hermes has appended a warning
  after it. Any other tool's result, and any other JSON holding `queued`, keeps it. In 9,780
  front-door answers after a create in the nightly and presubmit stores kept locally (4,281
  queued, counted once per distinct answer) none mentioned a queue, so the model does not
  read the fields. `running` and `limit` count against an answer as a dropped queued event's
  payload numbers do. And when the dropped `queued` was true, an answer that talks about a queue or
  a slot at all ("queued", "frees up", "slot", "in use", "board is full", "waiting for a worker")
  isn't saved, with or without a number: served to a run whose card had a free slot, it would
  announce a wait that run doesn't have. That is the only direction the drop opens that could
  mislead: an answer recorded without the fields came from a model never told of a wait, and a
  queued run's thread hears of its wait from the dispatcher, so nothing more is checked at replay.
  It would refuse none of the 4,358 answers (counted once per build) that came straight after a queued create in the Nov 6–14
  nightly and presubmit stores, nor any of the up to twelve answers after each before the next user
  turn.
- **A missing file's list of similar names is dropped from the key.** When `read_file` can't find
  a file, Hermes lists up to five names like it from the same directory (`similar_files`), as the
  directory stood at that moment, and leaves the list out when nothing is like it. Whether another
  agent had written `INVENTORY.md` there yet changed the list between otherwise identical runs. So
  in a tool message answering a `read_file` call, a not-found result keys the same whatever it
  lists, and the same as one with no list, also when Hermes has appended a warning after it. Any
  other result, and any other tool's output, keeps its list. About one answer in twenty after such
  a list names a listed file (63 of 1,370 in the Nov 12 nightlies), so no file named in either
  run's list crosses runs, matched by its file name in the answer as written: an answer naming one
  of the recording's isn't saved, since served to a run whose list lacked it, it would read a file
  that run was never shown; and a saved answer naming one of this run's isn't served, since the
  recording may have acted on that file not being there (writing `INVENTORY.md` would overwrite
  what another agent wrote). An answer that acts on a file's absence without naming it ("no
  inventory file exists yet") is still served across runs. In the Nov 12 nightlies none of the 300
  answers that came straight after a not-found result talked about a missing file other than by
  naming it.
- **The fleet audit's ledger probes are dropped from the key.** When `start`'s label listing for
  the stream's ledger comes back empty, it reads the ledgers the report store remembers, highest
  first, until one is open and labelled or a read fails, and logs one
  `[FLEET-AUDIT] forge issue-view <repo> #<n>` line per read. Which
  numbers, and how many, come from the install's run history. So the run of those lines straight
  after a `forge issue-list <repo>` line for the same repository keys the same whatever it holds;
  what the reads found (the `issue` field, the "left out" warning, a failed read) stays. The
  comment read of a ledger the listing found, when it comes straight after the listing, is
  dropped too; its number stays keyed through `issue`. An answer that holds a number only those
  lines held isn't saved.
- **The eval pool project is an identifier.** Every Prow build leases its own GCP project,
  `kube-agents-evals` or `kube-agents-evals-<n>`, and its name is in 94% of requests (Nov 7 shadow
  data): the Cluster Agent's profile name (`cluster-kube-agents-evals-31-seeded-a-…`), the front
  door's list of specialists, the GitOps repository (`gke-agentic/kube-agents-evals-31-infra`) and
  tool results. So it is bound like a card ID, inside longer names too, and an answer that says
  `--project=kube-agents-evals-31` is served with this run's project. A numbered name counts
  wherever no letter or digit comes before it (`xkube-agents-evals-31` stays literal). The bare name
  also starts names that are the same in every run and belong to no project
  (`kube-agents-evals-large-gitops`), so it counts only on its own
  or before `-infra`, `-seeded`, `-platform` or `-us`, the parts a pool project adds to its own
  names; anything else stays literal. A name inside a URL counts after a percent-escape too
  (`project_id%3D%22kube-agents-evals-22%22`). In a run in the bare project, an answer that names
  one of those constant names still holds the project's name inside it and isn't saved. The
  GitHub App the agent writes as is a per-run name of its own: pool projects can be spread over
  copies of it (`kube-agents-evals-token-minter`, `kube-agents-evals-token-minter-2`), so the name
  is bound with or without its number, and an answer that names the App when the request never
  did isn't saved.
- **Other per-run names are identifiers too:** a repository's commit, written as
  `owner/repo@<sha>`, in a forge URL (`/blob/<sha>/`) or as a whole lowercase 40-hex value under
  any JSON `sha` key (the runbook lookup's GitOps head, and the repository commits the fleet audit,
  `inspect-repository`, decision memory and the API deprecation scan print) or `revision` key (the
  version-control verbs' clone head, published commit and remote branch tip), since each pool
  project's repository has its own history; the fleet audit's clone directory, `declared-intent-`
  and eight random characters; a GKE operation ID (`operation-<epoch ms>-<uuid>`), whose type
  and status stay literal; and a Cloud Monitoring alert policy or condition id
  (`alertPolicies/<id>/conditions/<id>`, or a Cloud Console link's `/monitoring/alerting/policies/<id>`, which binds to the same placeholder), which the monitoring fixture creates afresh every run. An uppercase or shorter value under either key stays literal. Any commit, in any of these
  shapes, also stays literal when the request, anywhere (text the key drops and assistant words
  included), holds a longer or shorter form of it (`repo@c4d5e6f` beside `/commit/c4d5e6f7a8b9`, a
  spent revision's 12 hex beside the branch's 40): separate placeholders would lose that one
  abbreviates the other. An answer that holds a commit kept literal this way, whole, shortened or lengthened, isn't saved. A node pool's instance group and its nodes
  share a hash but get separate placeholders on purpose: nothing infers a node's group or zone from
  the hash (zones come from node labels, which stay literal, and group-to-pool links from
  `instanceGroupUrls`). An answer that quotes a bound commit
  anywhere is served with this run's commit. One that holds a longer or shorter form of it than
  the request does (`c99b1ab` for `c99b1ab1fee8…`) isn't saved, since nothing binds that form.
  A container's runtime id (`containerd://<64 hex>`, or `docker://`, `cri-o://`), new at every
  container start, is bound the same way, numbered by first appearance so whether two reads name the
  same container stays in the key; a runtime version (`containerd://1.7.34`), an image
  digest and the restart count stay literal.
- **An earlier run's proposal in `submit_suggestion`'s notice is bound.** When `prepare` finds that
  a closed or merged proposal last used the branch name, it says so ("… was the source of
  `https://github.com/<owner>/<repo>/pull/1399`, which is closed. That proposal's last revision,
  `3ef98c4e29cf`, is not in 'main' …"; "Deleted the spent branch at `<revision>`" when it deletes
  the branch; and "The repository held the branch at `<revision>`" or "still holds the branch at
  `<revision>`" when it can't). A GitLab proposal's URL ends `/-/merge_requests/<n>` instead. Every
  run opens proposals of its own, so the number and the revision are an earlier run's and differ
  between otherwise identical runs. In those sentences only, the revision
  is bound like any commit, and the number gets a placeholder that, like a `pid`, is never put back
  in an answer: an answer that holds the number with no digit beside it (`proposal view 1399`,
  `PR #1399`) isn't saved. A proposal number or a run of hex anywhere else stays literal,
  including the broker's error a refused delete quotes in parentheses, so two runs refused alike
  still key apart there.
- **A time of day on its own is left as written.** A bare `13:44` is in 43% of requests, but
  without a date it can't be turned into how far from now it is: it may be yesterday's, another
  time zone's, or a duration (`ps` prints CPU time as `0:47`). Any token for it would give
  different moments, or different durations, one key, so it stays literal and costs those matches.
- **Where a warning line lands doesn't change the key.** The shell tool mixes a command's errors
  and its normal output in whatever order they arrive. So the same `gcloud` command, with the same
  output, put its `WARNING:` line before the JSON in one run and after it in the next, and that one
  difference cost the obtainability case the rest of its conversation in the replay lane. When a text is one JSON document with `WARNING: ` lines before or after it (each with any indented lines that continue it), the key puts the warnings after the JSON. Any other text keeps its order, because there the order can mean something: `WARNING: disk pressure` then `Pod evicted` is not the same story told backwards. gcloud's `Fetching server config for <location>` progress line moves the same way, after the JSON documents of a chained command, when nothing else is in the text. The text the agent sees isn't touched.
- **A skill's file listing doesn't change the key by its order.** Hermes' `skill_view` result lists the skill's `linked_files` (and, for a missing file, `available_files`) in directory order, which differs from pod to pod, so in a tool message answering a `skill_view` call the key sorts each of those lists, also when Hermes has appended a notice after the result, and leaves every other field, and every other tool's output, in its order. A result too large to send whole, which Hermes cuts to a preview, keeps its order.
- **A file search's listing doesn't change the key by its walk order.** Hermes' `search_files` with `target="files"` (or its alias `"find"`) lists paths in ripgrep's traversal order unless asked for `order="modified"`, and that order differs from install to install, so in a tool message answering such a call left in the default order the key sorts `files`, also when Hermes has appended a notice after the result, but only when the result is `total_count` and exactly that many `files`: a truncated, timed-out or later-page result is a walk-order subset and keeps its order, as does a newest-first listing.
- **The sandbox's kernel version in the system prompt doesn't change the key.** Hermes ends its
  system prompt with a runtime environment block whose `OS: Linux 6.12.105+` line is the kernel of
  the node the sandbox landed on. Nodes of one pool can run different patch versions: on the Nov 18
  recording night 3 of 8 nightly shards ran on `6.12.110+`, and their requests could never match a
  lane on `6.12.105+`. So in a system message, on that block's `OS:` line only, the kernel becomes
  a fixed `⟦KERNEL⟧`. It is the one exception to versions staying literal: a kernel anywhere else,
  in `uname -r`, a node's `Kernel Version` or a `kubectl get nodes -o wide` column, is about a node
  the agent may be debugging and stays literal. The token is bound to no value, so no answer is
  rewritten with it: an answer rarely names a kernel, and then one it read in a tool result the key
  keeps. The match starts at the block's last heading, as Hermes reads it, so prose quoting the
  heading earlier in the prompt is left alone. The block's other lines (user, home,
  working directory) are the same on every node or already keyed.

Classes the prototype maps: UUID, Hermes session id, ISO timestamp, kanban task id, A2A task id,
inject message id, GKE node name, pod name with ReplicaSet hash (also in kubelet's `<pod>_<namespace>(<uid>)` form), IP, `pid`/`run_id`/numeric `id`/
`resourceVersion`/`generation`, scratch file `_<epoch>_<pid>` suffixes, and ages; the eval pool
project, repository commits, the declared-intent clone directory and GKE operation IDs came later,
from the Nov 7 shadow data, and the kanban `comment_id` (a row id counting every comment on the
install's board) from the Nov 10 replay-lane trial, and the spent proposal's number and revision in
`submit_suggestion`'s notice from the Nov 12 nightlies, the hashes in GKE instance group, pod range
and Autopilot node and auto-provisioned pool names (the cluster and pool kept) from the December replay
lane, and the compact UTC stamp, the Cloud Monitoring alert policy and condition ids and the
`build-id` label from the Dec 3 replay lane. Epoch seconds
become an unnumbered how-far-from-now time token rather than a numbered placeholder, because two
events in one second would otherwise shift every later number. The measurements found two gaps,
`ls -l` dates (`Nov  2 04:13`) and Hermes' terminal-output cache file suffixes (`…-89b0.log`); the
normalizer handles both now. The rules above change two of these classes: timestamps get a how-far-from-now token, and IPs stay as
they are when a network range is in the request.

## Measurements

All on one dev install, `spec.mode: next`, the agent model via LiteLLM. Each row is one recording
followed by replays of that same recording minutes later; "tokens" is the share of prompt tokens
served from the cache.

| Run                                                            | Tokens replayed  | Model time     | Verdicts               |
| -------------------------------------------------------------- | ---------------- | -------------- | ---------------------- |
| Fleet version table (platform agent only), card-driven         | 100%             | 43 s → 1 s     | —                      |
| Health check fanned out to three Cluster Agents, card-driven   | 54%              | 144 s → 62 s   | —                      |
| `chat-routing-own-cluster-namespaces`, devops-bench, ×3        | 100%, 100%, 100% | 51 s → 0 s     | pass ×4                |
| `obtainability-design-quota-vs-capacity`, devops-bench, ×3     | 59%, 46%, 58%    | 96 s → 53–76 s | pass ×4                |
| `provisioning-cluster-request-never-creates`, devops-bench, ×3 | 46%, 53%, 57%    | 98 s → 33–50 s | fail, fail, pass, pass |

A replay stopped reusing recorded answers only when a tool returned something different from the
recording. That happened in three ways:

- the GCP capacity advisor returned a different score and zone (real data that changes);
- a `sleep 60` in a polling loop timed out in one run and finished normally in another;
- `ls -l` printed different file timestamps (a normalizer gap then, handled now).

The provisioning case's verdict flipped because of the third one. Every replay of it reached the
same `ls -la`, ran live from there, and so finished as an ordinary live run, and that case passes
only about half the time when run live. None of the verdict differences came from replay itself.

We also checked that replay stops reusing recorded answers when something real has changed.

- **The cluster changed.** For the recording, a test Deployment was crashlooping. Before the
  replay, we fixed it. The Cluster Agent reused its recorded answers until it ran
  `kubectl get deploy -o yaml`, which now showed the fixed pod. From there it ran live and
  correctly reported the pod as healthy. The platform agent's earlier steps (reading the card,
  delegating) didn't depend on the pod, so they were still reused: 74% of tokens.
- **The prompt changed.** We added one line to the Cluster Agent's `SOUL.md`. Every one of its
  requests then missed the cache, starting with the first, and its answer followed the new line.
  The platform agent's prompt hadn't changed, so its steps were still reused.

Editing a skill only matters for runs that open that skill (with `skill_view`); in our test the
agent never opened the edited skill, so that edit showed nothing.

In those minutes-later replays, wall clock barely moved (1–2 minutes a run): sandboxed tool calls, the dispatcher, the fan-out
`sleep` loop and the judge are not model calls. The win is tokens, model time and rate-limit
pressure.

An earlier offline estimate from nightly trajectories (56–70% if prompts are unchanged) compared
kanban results on status fields only, which hid the recent-work digest; the live numbers above
replace it.

### Replay lane trials

The table above replays a recording minutes later. To test what the replay lane would do, we ran
the lane's record and replay modes on the same dev install (2026-11-04 and 05, the
inject door, as the presubmit runs). Four cases were recorded once, the way the nightly would, and
then each was replayed three times. "Reused" is the share of prompt tokens served from saved
answers instead of the model.

Between the two trials we fixed one cause of misses. The model sometimes answers the same request
in two different ways that do the same thing, such as looking up its own kanban card with no
arguments one time and with its card's id the next. The cache had saved only one of the two, so a
replay that got the other answer missed from then on. The fix lets replay accept either answer, as
long as a recording really gave it ("The same lookup called two ways" has the rules).

| Case (share reused)                          | First trial | Second trial, after that fix |
| -------------------------------------------- | ----------- | ---------------------------- |
| `chat-routing-own-cluster-namespaces`        | 88%         | 85%                          |
| `obtainability-design-quota-vs-capacity`     | 32–45%      | 31%                          |
| `provisioning-cluster-request-never-creates` | 12–19%      | 66%                          |
| A health check fanned out to every cluster   | 10–12%      | 80%                          |
| **All four together**                        | **23%**     | **63%**                      |

The second column is the first replay pass of the second trial. Its other two passes reused
nothing, for the midnight reason below. Of its 63%, 10 points (26 of the fleet case's 80) were six
requests of one conversation served through the second key described under "The same lookup called
two ways". The trial ran that key with the earlier answers' tool calls blanked whole, before the
rules it serves by today.

Every run passed, recordings and replays. And every replayed conversation that was served saved
answers got the same pass or fail as the run it reused them from: 33 of 33 conversations in the
first trial and 11 of 11 in the second (the second counts only its first pass, the one before
midnight). A run holds several conversations, one per agent. A pass of the four cases also took about 24 minutes replayed against 42 recorded. That includes
the trial's own waits between cases, so it's an upper bound on the time saved, not a measurement.

What the trials taught us:

- **A miss spreads between agents.** When one agent's request misses, the model writes fresh text,
  and every agent that reads it (a Cluster Agent reading the card the platform agent wrote) misses
  from its first step. Most of the first trial's loss was this.
- **The model answers the same request in different words.** Every worker's opening request is the
  same once IDs are swapped ("work kanban task ⟦TASK⟧"), and the model sometimes looked its card up
  with no arguments and sometimes with the task id. The cache kept the first answer and served it to
  every worker, so a case whose recording took the other answer never matched again. Every fork
  the second trial served through the second key was this one: the same tool, different arguments,
  no words on either side. None differed in words alone. `kanban_show` only reads, so the second key
  ignores its arguments and still serves this fork; for any other tool, arguments count ("The same
  lookup called two ways").
- **The day changes the key.** Every system prompt says which day the conversation started. The
  second trial's last two passes ran after midnight UTC and reused nothing, because every request
  now said Thursday where the recording said Wednesday. In CI the nightly records one day and
  presubmits run the next, so this would have stopped almost every hit. The date is now keyed by how many days it is from the request's own day, not by its name
  (see "Normalization").
- **Small output differences matter.** A `gcloud` warning that landed before the JSON in one run and
  after it in the next ended a conversation (fixed in "Normalization").

## Design for CI

### Where the proxy runs

The proxy runs only on eval installs; customer installs never get it. The chart renders it behind
`litellm.replayShadow`, off by default, and `hack/ci-deploy.sh` turns that on in its Helm install;
the switch to next mode keeps it through `--reuse-values`.

How traffic reaches it:

- **Agents → proxy.** The worker pods (A2A sessions and Cluster Agents) are only allowed to talk to
  pods labelled `app: litellm`. (The Platform Agent's own pod is also allowed to talk to the older
  `app: standalone-replay` label.) So the proxy pod gets the `app: litellm` label too, plus
  `kubeagents.x-k8s.io/inference-role: replay-shadow`. The `inference-gateway` Service is pointed at
  pods with both labels, which means only the proxy.
- **Proxy → LiteLLM.** A second Service, `inference-gateway-upstream`, points at the real LiteLLM
  pods, and one extra network policy lets the proxy reach them.

```mermaid
flowchart LR
    agents["Agent pods<br/>egress admits app: litellm"]
    svc["Service inference-gateway<br/>selects app=litellm, inference-role=replay-shadow"]
    proxy["Replay proxy pods<br/>app=litellm, inference-role=replay-shadow"]
    up["Service inference-gateway-upstream<br/>selects app=litellm, inference-role=litellm"]
    lite["LiteLLM pods<br/>app=litellm, inference-role=litellm"]
    agents --> svc --> proxy --> up --> lite
```

**The tricky part is the upstream Service.** The real LiteLLM pods only carry `app: litellm`, the
same label the proxy has. A Service that picks pods by that label would pick the proxy too, and
the proxy would end up sending requests to itself. The prototype got around this with a label that
only the current LiteLLM pods have (`pod-template-hash`), but that label changes whenever LiteLLM
restarts with a new version. So the chart gives the LiteLLM pods
`kubeagents.x-k8s.io/inference-role: litellm`, only while the proxy is on, and the upstream Service
selects that.

**Side effects of sharing the `app: litellm` label.** The proxy also gets counted as a LiteLLM pod
by LiteLLM's disruption budget, its metrics scraping, and the console's metrics (not by its pod
spreading rule, which counts one ReplicaSet's pods). The metrics matter most: those tools add up
`/metrics` from every `app: litellm` pod. If the proxy forwarded `/metrics` to LiteLLM, one LiteLLM
pod's numbers would be counted twice. So the proxy answers `/metrics` itself, with its own numbers
or nothing. Two more: the LiteLLM Deployment
picks its pods by `app: litellm` alone, so it overlaps with the proxy pod, and the operator's
LiteLLM network policy applies to the proxy too. That policy gives every `app: litellm` pod egress
on port 443, so the proxy's own policy, which adds DNS and LiteLLM's port, cannot confine it to
LiteLLM alone without an operator change. The Deployment overlap is harmless: its controller
manages only the ReplicaSets it owns.

### One shared cache for all eval projects

CI runs evals in a small pool of GCP projects. We keep one cache for all of them instead of one per
project.

Splitting it by project wouldn't make replay any safer. A saved answer is only reused when the
whole request matches, including every tool result. So if two projects really differ (different
cluster versions, different planted problems), their requests differ and the cache misses anyway. A
cache per project would only lose hits we could have had, and every time a prompt changes we'd have
to refill it once per project instead of once.

The cache lives in a bucket in `kube-agents-prow`, the project that holds the eval system's
permanent pieces, not in one of the eval-pool projects (the presubmit's account is an admin on all of
those). It's never shared with dev installs or customer installs, because the saved answers contain
details about our test clusters.

**The proxy has to remove secrets itself.** It sees every request before anything is cleaned up.
LiteLLM does have a redaction plugin, on by default since #8467, but it masks credential patterns
and e-mail addresses only, and rewrites only the request. So before
the proxy stores anything, it runs the same cleanup that `worker_trajectory.py` already uses (the
install's `AuditRedactor`, then the rules in `worker_transcript.py`). That cleanup already runs on the
full tool output in today's eval records, but only the first 2,000 characters of each result are
kept, so nobody has looked at what it leaves in the rest. We need to check it on full-length output,
like a Secret dump or a token, before storing any request text. And if the cleanup would mask a
credential in an answer, that answer isn't saved: replaying it would put `[REDACTED]` into a tool
call, and saving it uncleaned would put a secret in the bucket. Reformatting, or masking an email or
an IP, doesn't count.

### Who can write to the cache

The eval run on a pull request (the presubmit) runs that pull request's code. If that run could
write to the shared cache, someone could change the scripts in their pull request to save fake
"passing" answers, and every pull request after it would be graded with them. We already have a
rule against this for the evidence store, in
[`testing-strategy.md`](../../docs/designs/testing-strategy.md) §4.2: a pull request must not be able
to change what it's compared against.

We can't fix this with permissions inside the eval cluster. The presubmit's account
(`prowjob-default-sa`) is an admin on every eval-pool project, with control over storage, service
accounts and permissions (see `docs/ci-pool-projects.md`). So anything that can write from inside
the cluster, a pull request can write too. The evidence store solves this by having the trusted
writer be a different account that runs outside the cluster: the nightly uploads as
`eval-baseline-recorder`, and presubmits can only read. We do the same. The proxy keeps answers
inside the cluster, the job copies them out while it runs, and only these two can put them in the
shared cache:

- **The nightly.** It runs `main`'s code as `eval-baseline-recorder` and uploads the answers its
  graded runs gave. It streams them out of the cluster as it goes, the way it already streams its
  results, instead of keeping them there until the end. Its eval cluster is a pool project too, so a
  pull request job could reach in and change answers left sitting there for hours.
- **A copy job that runs when a pull request merges.** It runs as a trusted account and copies the
  merged pull request's answers into the shared cache, but only from a presubmit that ran the full
  eval matrix on the exact code that merged. That's safe because by then that code has been
  reviewed, approved and merged. If the merged version only went green through an admin
  `/override`, or by reusing an earlier version's result (the presubmit then logs `REVALIDATED` and
  writes `step0_reused_override` in `finished.json`), no run of the merged code exists, so nothing
  is copied and the nightly fills those cases in. It only
  copies files and doesn't run any evals, so it doesn't have the cost problem that made the scorer
  design turn down running evals after every merge (`docs/designs/eval-scorer.md`, "Why nightly and
  not per-merge"). It also keeps the cache fresh: right after a prompt change merges, that pull
  request's answers already use the new prompt.
- **The re-record.** A periodic on `main` that runs the nightly's record path for only the cases
  presubmits replay, as `eval-baseline-recorder`, when presubmits show `main`'s prompts moved since
  the newest recording (Rollout, step 3). It is the nightly in every respect that matters for trust:
  `main`'s code, the recorder's account, graded runs only, and the same exposure while it records:
  presubmits can reach every eval pool project, so one can tamper with a recording's proxy or
  LiteLLM. The presubmit lines that decide
  whether it runs are pull-request data: faked ones can choose when up to four re-records a day
  happen, but they never become answers.

A pull request can also **reuse its own answers** when it's re-run (a `/retest`, or a new push that
doesn't touch a case). Lots of the 150–290 presubmit builds a weekday are re-runs of the same pull
request.

**The tricky part is keeping a pull request's answers safe until it merges.** The merge copy and a
pull request's own re-runs both read answers that a presubmit saved. Every presubmit runs as the
same account, so if they all saved into one bucket, a bad pull request could write into another
pull request's folder, and the merge copy would then carry those answers into the shared cache.
Only a pull request's own builds should be able to write its answers. Two ways we could do that,
which need checking before we build:

- Keep them in that build's own Prow artifacts folder, encrypted with a Cloud KMS key. The
  encryption is only there to keep the public out, since anyone can read Prow artifacts through the
  Prow website. Presubmits can both encrypt and decrypt, so a re-run can still read its own earlier
  answers. Another pull request being able to read them doesn't expose anything new, because every
  presubmit already runs as the same account with admin on the same eval clusters. What stops
  tampering is where the files live: this only works if Prow's uploader is the only thing that can
  write into a build's folder, and we haven't checked whether a job's own code can write there too.
- A staging bucket where builds can add files but not overwrite them, with each build also saving a
  list of what it wrote for the copy job to check.

Pull requests read the shared cache as the Prow runner, which needs a read grant on that one bucket
and nothing more there; that grant is not made yet. A pull request's code runs as the same account, so it could read the cache
too, but all the grant lets it do is read.

```mermaid
flowchart LR
    subgraph trusted["Trusted writers (outside the eval cluster)"]
        nightly["Nightly run<br/>(saves graded runs, never replays)"]
        rerecord["Re-record on main<br/>(the nightly's path, listed cases)"]
        copy["Merge copy job<br/>(copies a merged PR's answers)"]
    end
    pre["Pull request run<br/>(uses the pull request's code)"]
    own[("That PR's own saved answers<br/>only its own builds can write")]
    cache[("Shared replay cache<br/>bucket in kube-agents-prow")]
    nightly -- "upload" --> cache
    rerecord -- "upload" --> cache
    pre -- "save" --> own
    own -- "on merge" --> copy
    copy -- "upload" --> cache
    cache -- "read only" --> pre
    own -. "re-runs of the same PR" .-> pre
```

### The proxy can't come from the pull request

Protecting writes isn't enough. The proxy decides when two requests match, so whoever controls it
controls what gets replayed. If a pull request could change the normalizer, it could make its
requests match `main`'s recordings, by accident or on purpose (say, by swapping every tool
result for the same placeholder). The old answers would be replayed, and a broken pull
request would pass without anything being written to the cache. So:

- the proxy and its normalizer are built from the base branch (`PULL_BASE_SHA`), the same way the
  scorer and judge are pinned today ([`testing-strategy.md`](../../docs/designs/testing-strategy.md),
  "Pinning and baselines");
- the key includes a version hash of the normalizer, so answers saved by a different normalizer
  never match;
- the proxy's files, in `hack/replay-proxy/`, need eval-crew approval in `hack/OWNERS`, and so do
  the call-log hook the key leaves out (`charts/kube-agents/files/OWNERS`) and the tests that guard
  it (`tests/OWNERS`).

Shadow mode (rollout step 1) doesn't follow the first rule yet: CI builds its proxy from the commit
under test. That's acceptable while it serves nothing, since a pull request that changed the proxy
could only change what gets logged about its own run, never a verdict. Replay can't start until the
proxy is built from the base branch. `EVAL_REPLAY_PROXY_FROM_BASE=true` builds it that way; it is
off by default and changes no mode by itself. Under `EVAL_REPLAY_PRESUBMIT`, which needs it, the cache fetch and the collector run from the base too: the deploy starts the base's fetch in the background and the eval waits for it before seeding (`start_replay_presubmit_fetch` and `prepare_replay_presubmit_cache` in `hack/ci-env.sh`).

Like the scorer's pin, this still relies on review of changes to the deploy scripts that do the
pinning, since those run from the pull request's code: a root approver's approval (self-approval on
their own change) and one `lgtm` from anyone `OWNERS` lists.

### What goes into the cache key

Agents don't ask for a specific model. They send the name
`model-default`, and LiteLLM decides which model that means and how hard it thinks. LiteLLM also
edits requests with a few plugins (for example, one that strips old thinking text). So a pull
request that changes any of that sends exactly the same requests as before, and without extra care
it would get answers from the old setup. To stop that, the key also includes the part of LiteLLM's
setup that can change an answer, and the normalizer's version hash. The config includes the provider
route, so moving a model between the Gemini Developer API and Vertex AI counts as a model change. The
nightly and presubmit eval jobs each set their provider in their own Prow job config, kept equal by
hand, so if the two ever diverge, their replay keys stop matching: that is safe, but replay then
serves nothing across the lanes.

The key used to include LiteLLM's whole config checksum (the `checksum/config` annotation, which
hashes `config.yaml` and every hook's source) and its full image reference. Then any LiteLLM change
made every recorded answer miss, a logging callback or a digest pin included. The proxy now reads
the `litellm-config` ConfigMap itself (`hack/replay-proxy/litellm_key.py`) and keys on:

- `config.yaml` without the settings that can't change an answer: the gateway's master key,
  `custom_auth` while it names the caller-auth hook, `require_auth_for_metrics_endpoint`, and the
  `prometheus`, `otel` and trace-logger callbacks. `custom_auth` and the trace-logger callback are
  neutral only while the file they name is at its pin, so wiring in an edited hook changes the key.
  Every other line stays in: the model and its
  route, `thinking`, `reasoning_effort`, `max_tokens`, `drop_params`, `modify_params`, the order of
  the hooks, any parameter or setting nobody has classified, and the router's fallbacks, timeout,
  retries and budget. Those decide whether or where a call goes rather than what the model says, but
  a stream LiteLLM cuts off still reaches the client, and what LiteLLM sends after a fallback in the
  middle of a stream hasn't been ruled out, so they stay keyed;
- the source of every ConfigMap file except the caller-auth hook and the trace logger, each neutral
  only while its sha256 is the one it was classified at, and the call-log hook (below). The thinking-replay and cache-marker hooks
  rewrite requests, the OAuth2 and session-affinity hooks write into them, and a file nobody has
  classified is keyed too. Data files no pin can hold are always keyed: `redactor.py` and
  `redaction.yaml` through the redaction component while the hook is on and by their bytes
  otherwise, and the trace logger's rule file by its bytes. A test fails if a keyed hook's source
  ever names them. The call-log hook is the one departure from keying by default: its source is
  out of the key whatever its bytes, so an edit to it costs no cache miss. Tests stand in for a
  pin: it overrides only LiteLLM's observe-only hooks and the registered object adds none of its
  own, leaves every request, answer and stream chunk it is handed as it was and in order, changes
  nothing it imports (through the imported name, a name bound from it, `vars()` or a dynamic
  import), and no keyed file imports it. They catch the likely slips in a logger rather than
  everything Python can do, so an edit to it is still reviewed as a key change, and needs an
  eval-crew approval. Its callback's place among the callbacks stays keyed;
- the image without its digest when its tag is a whole release version (`v?<major>.<minor>[.<patch>]`, optionally `-stable`). The version tag
  stays in, since a LiteLLM release can translate a request to Gemini differently, and release tags
  are assumed never to move. A reference with no tag, a tag that moves by design (`latest`, `main`,
  `main-*`, `nightly*`), a pre-release (`-nightly`, `.rc.N`, `-dev`) or any other tag keeps its digest, and with no image at all the key falls
  back to the full one;
- redaction. While the redaction hook is off the key says `none`. While it is on, every request keys
  on a hash of the hook, `redactor.py`, `redaction.yaml` and the hook's place among the callbacks,
  whether or not the hook changes that request: what it rewrites or refuses in a given request is
  not something the proxy predicts.

A file, setting or callback is keyed unless the module names it neutral, and a config the module
can't read with certainty falls back to the full key: among others, one with a quote anywhere but
where a scalar starts, an anchor, alias, tag or merge key, or a block scalar on a top-level or
neutral key. So do files that don't rebuild the LiteLLM
pods' `checksum/config` (an edit to the ConfigMap since the pods rolled).
`tests/test_litellm_replay_key.py` renders the chart's value variants and fails on anything not
classified, so a new hook or setting needs a decision before it merges. Settings LiteLLM takes from
its environment rather than the ConfigMap (`VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`, `SESSION_KV_SALT`,
`KUBE_AGENTS_SESSION_AFFINITY_SLOTS`) are outside the key, as they were before.
`REPLAY_LITELLM_KEY=full` (the chart's `litellm.replayShadow.litellmKey: full`) restores the old key's shape, the checksum and full image; recordings made
before this change still miss under it, because the normalizer's version moved with it. Every log
line still carries the full checksum and image, and a saved answer carries the ones it was recorded
under, so a served line shows when the full config differed.

**Backup-model answers are never saved.** LiteLLM can be set up with a backup it uses when the main
model fails. The backup is the same model with less thinking, so the model name in the reply looks
the same either way. But LiteLLM adds headers to each reply saying what happened:
`x-litellm-model-group` says which setup answered, and `x-litellm-attempted-fallbacks` says whether
it fell back (see [the gateway page](../../docs/site/src/content/docs/concepts/inference-gateway.md)).
The proxy only saves an answer when it came from the main setup with no fallback, and never counts
a fallback's answer as one a recording gave (see the next section). Its tests cover a reply that
fell back and one from another setup; no live run has fallen back yet.

**The same lookup called two ways.** The model doesn't always call a tool the same way: a worker
calls `kanban_show()` in one run and `kanban_show(task_id=…)` for its own card in the next. The
cache keeps one answer per request, so if a case's recording took the other call, the next request
(which includes that answer) never matches its recording, and the agents after it miss too.

So the proxy also files each saved answer under a second key, where the model's own earlier
answers are left blank except for their tool calls: the tool's name always, and its arguments too
unless the tool is on a short list of tools that only read. A tool goes on that list only when its
source shows that calling it changes nothing, with any arguments. Today the list is `kanban_show`,
which reads a card and writes nothing, so a worker that called it either way did the same thing,
and the card it got back is in the key either way. The second key also blanks an answer's words
and thinking, but the proxy does not serve across those: a request that misses on the exact key can
still be served from the second one, but only if:

- no earlier answer has words or thinking, in this request or in the recorded request the saved
  answer replied to, at the same positions: its text (a string or a list of parts) is empty or
  whitespace, and so is any reasoning or thinking field. A thought signature is an id, not
  thinking. Record mode reads the recorded side from the raw request and notes it in the saved
  answer (`earlier_answers_silent`, never part of a key). An answer saved before that note is read
  from the scrubbed messages record mode saves beside it, where an empty field the scrubber wrote
  as `"null"`, `"[]"` or `"{}"` counts as blank; when those messages are not in the cache, the slot
  is refused rather than assumed silent. Either refusal sends the request to the model, as a miss on
  both keys does, and its line's `refused` guard says `answer_has_text` or
  `recorded_history_unknown`. Record mode still files every answer under the second key. A slot
  points at the first recording filed under it (a later one replaces it only when that answer is
  gone), so when the first had words, the slot is refused even if a later silent recording shares
  it;
- every earlier answer in it is one the model really gave to that same point in a recording, and
  that the proxy itself recorded and could have stored: never one the client wrote into the history,
  and never an answer from a fallback. That point is read as of when the proxy first saw it whole
  (the settings and every message up to it), as the recording read it. When the proxy first saw its
  last message would not do: a skill's text is the same in every conversation, so that time can be
  another conversation's, minutes earlier, and this run's timestamps before it would read as future;
- the agent did the same things: every tool call matches by name, and by arguments unless the tool
  only reads. A different action that happened to get the same output (`{"ok": true}` from
  completing a card rather than commenting on it) is still a miss, and so is any other tool called
  with different arguments;
- everything the tools returned still matches exactly, since tool results stay in the key;
- every value the saved answer names (a pod, a card) also appears outside the model's own earlier
  answers. Otherwise that value's placeholder could point at something else in this run.

Each served line says which key it matched, so the lane reports how much of the reuse came from
this.

### How a pull request run finds an answer

For every model request, a pull request run (including a `/retest` or a new push) does this:

1. **Check the shared cache.** If the fingerprint is there, replay that answer.
2. **If not, check that pull request's own saved answers.** If the fingerprint is there, replay it.
3. **If not, ask the model.** Save the new answer into the pull request's own storage, never the
   shared cache.

The order of 1 and 2 doesn't really matter. Both use the same fingerprint of the full normalized
request, so a match in either is an answer to exactly the same input.

**Answers saved during a build are never used by that same build.** The three runs of a case happen
at the same time. If run 1 saved an answer and runs 2 and 3 replayed it moments later, a case the
pull request changed would get one sample counted three times. So step 2 only looks at answers from
earlier builds of the pull request, once those builds have finished and their runs are known.

**A pull request's own answers only count if they came from a passing run.** People usually type
`/retest` because a run failed by bad luck. If the retest replayed that run's answers, it would
just repeat the same failure. So before a re-run uses the pull request's own answers, they're
matched to their runs (by card and task ID, as in "Telling the runs in a build apart" below), and
an answer is only used if at least one passing run produced that same fingerprint. Early steps,
like reading the card and delegating, are often the same in a passing and a failing run, so those
still get reused; only the steps that belong to the failed run go back to the model.

```mermaid
flowchart TD
    req["Model request from a pull request run"]
    shared{"In the shared cache?"}
    own{"In this PR's own answers,<br/>from an earlier build's passing run?"}
    replay["Replay the saved answer"]
    model["Ask the model"]
    save["Save the answer in this PR's<br/>own storage (never the shared cache)"]
    req --> shared
    shared -- "yes" --> replay
    shared -- "no" --> own
    own -- "yes" --> replay
    own -- "no" --> model --> save
```

### Save every real answer from graded runs

The nightly publishes every answer a graded run got, whether that run passed or failed. Keeping
only passing runs' answers made a model-driven flaky case look healthier on replay than live: a
night that passed a case once in three runs left one recording, and every replayed run followed
it. Serving an answer from a failing run is safe for the same reason serving any answer is: the
key covers the whole conversation, every tool result included, so an answer from a run that broke
for an infrastructure reason is served only when the same inputs recur. The merge copy, not built,
still takes only the merged pull request's last passing presubmit, since there one failed sample
is the problem.

Only real answers are stored: record mode refuses a non-200 response, a stream cut short, a client
that went away, an answer with no content and no tool calls, a fallback's answer, a reply whose
`finish_reason` names anything but `stop` or `tool_calls` (cut off at the token limit, filtered),
and a stream that carried an error event or ended naming no `finish_reason` (LiteLLM ends a stream
it can't finish with an error event, after the deltas it has sent). A reply that wasn't streamed and
names none is stored and served as `stop`; every line logs the raw value.

**Telling the runs in a build apart.** One presubmit build isn't one run. It's about 45 runs (around
15 cases, three times each) going at the same time on the same install, and a build can pass while
some of those runs fail. Most requests can be tied to their run after the fact with data we already
have, and the rest carry a run tag (below). A worker's request names the card it's working on (its first
message is "work kanban task t\_…"), and a front door's request names the cards it created (what
its `kanban_create` calls returned). Each run's `results.json` lists the cards its workers worked,
and whether it passed. So the nightly's publisher can match each saved answer to its card and the
card to a graded run, and copy what graded runs gave. Only bench-gate's grading says which attempt
of a repetition counted, so an answer waits for its case to be graded, though not for a pass. The
merge copy, not built, would match the same way and still take only the passing presubmit's. A front door's first request
names no card at all, only the case's prompt, and the board reads before its first card name none
either. Those are matched by the run tag instead: on an eval install the agent stamps every model
request with its run, case and repetition (`X-Kube-Agents-Eval-Run`), the proxy logs it, and the
harness writes the same tag beside each run's `results.json`. The run part is new on every
attempt, so a retried attempt's requests never count for the attempt that was graded. A request
with a card must also agree with its tag; when they name different runs, its answer isn't copied.
A request with neither a card nor a tag isn't copied at all, nor is one from traffic no graded run
owns.

**Every answer is kept, and picked by a seeded weighted draw.** Each case runs three times, and the
runs often answer the same request differently. If the cache kept only the first answer to each
request, every replayed run of the case would follow that one recording, so three runs would be one
sample counted three times. So the cache keeps every distinct answer to a request, each under a
name made of the request's fingerprint and a hash of the answer exactly as it is stored and served,
written once like every other object, so two runs that gave the same answer share one file and two
that differed in any served word or action never do. The replay proxy picks among a request's
answers at random in proportion to how often graded runs gave each, with a seed made from the run
tag above (run id, case, repetition), the key and how often this pod already looked that pair up. A rotation would spread repetitions more evenly
than the model does: if one answer leads to failure a third of the time, live runs all take it
about one run in 27 and the case goes red, which a rotation over three repetitions never does. The
draw keeps that, and stays reproducible: the same run makes the same picks, and a `/retest` (a new
run id) draws again, as a live re-run would, and so does a run re-sending the same request. A refused answer falls through to a draw over the rest
by their weights; the request goes live only when every answer is refused. An untagged request
seeds from the key and the proxy pod's count of untagged lookups of it.

The lane loads only answers that a graded run of a night inside its 30-hour window produced
(older-layout answers aside). A night's record lists the answers its graded runs gave, so an older
object that a later night only found already in the bucket never comes in on that night's record.
The record also counts how many requests from graded runs got each answer, and the lane adds the
counts of the nights in its window, except that a night that ran most of the anchor night's shards
but lacks a conversation root the anchor night's runs of the same shards have (a prompt changed between them) gives, at a key the anchor produced, only the answers the
anchor produced too, unless none of those arrives ([`hack/replay-proxy/README.md`](../../hack/replay-proxy/README.md#record-and-replay-the-replay-lane)).

Each publish call also uploads one compressed archive of the served objects it wrote to the bucket, and
the record names it with its checksum and members. A fetch takes what it planned from those
archives and downloads on its own only what none holds, so its time grows with the bytes it
fetches rather than with the tens of thousands of small objects a window holds. It takes an
object from an archive only when the archive matches its record's checksum, the object's record
gives the size and slot target the fetch planned it at, and every member is a plain file the record
lists, at the size the record gives; an archive that fails its checksum is set aside and its objects
downloaded one by one.

### Prompts change often

On weekdays, 1 to 9 commits a day change something that goes into the agents' system prompt
(`SOUL.md`, a profile's `AGENTS.md` or config, or a skill's description). Each one makes every
request from the affected agents miss. If only the nightly saved answers, the cache would be out of
date for most of the day. The merge copy fixes that: the pull request that changed the prompt has
already run the affected cases on the new prompt, so its answers go into the cache the moment it
merges, and the pull requests after it get hits. The nightly fills in cases no recent pull request
ran. Until the merge copy exists, the lane keeps a run on the newest night's recorded chain when two
nights' prompts differ, rather than drawing an older night's answer that leads off it.
Meanwhile the re-record (Rollout, step 3) records the cases presubmits replay again on `main` once
presubmits show a prompt change, so those cases hit from a couple of hours after the change rather
than the next morning.

### How we keep testing the model's randomness

The same case doesn't always do the same thing: the model can pick a different tool, word its
answer differently, or take another path. That randomness is part of what our evals test. A case
that passes 2 out of 3 times on `main` is telling us something real. Replay hides it, because a
replayed run repeats what the recording did.

**Our plan: the nightly always runs live, and presubmits replay.** The nightly never replays. It
measures each case's real pass rate every night, which the dashboard and the blocking roster rely
on. Replay would make those numbers look better than they are. Presubmits replay what they can,
because what a presubmit asks is narrower: did this pull request break something? A case the pull
request touches (its prompt, its skill, its code path) misses the cache and runs live anyway. A
case it doesn't touch replays, and that's the point: its flakiness isn't this pull request's
fault, and today it's what makes unrelated pull requests go red.

The alternatives we looked at:

- **Presubmits replay, plus a new live eval at merge time.** Every merged change would get a live
  run of the cases, in the merge queue or right after merge.
  - Pros: a change that makes a case flaky is caught on that change, not up to a day later in the
    nightly; and the blame is clear.
  - Cons: a second full eval for every merge, which is about what replay saves. In the merge queue
    it adds 1.5 to 3.5 hours to every merge; after merge it only finds problems once they're on
    `main`, which is what the nightly already does. It also takes more eval projects from the pool,
    which is already the bottleneck.
- **Keep one of the three presubmit runs live.** Each case would run once live and twice from
  replay.
  - Pros: every pull request still samples the real model, so a pull request that changes how the
    model behaves on a case it didn't touch still has a chance to show it.
  - Cons: it saves only about two thirds of what full replay saves, and the live run brings back
    the flake reds replay is meant to remove. The gate's "all three runs failed" rule would mean
    something different for that run.

We chose the nightly because it's already there, it costs nothing extra, and it already answers
"how random is this case on `main`?". The price is that a change which makes the model's behaviour
flakier on cases it didn't touch shows up the next morning instead of on the pull request. If
shadow mode or the lane shows that happens often, keeping one run live is the cheapest fix.

## What changes for the gate

When runs replay, the three runs of a case are no longer independent. The cache keeps failing
runs' answers too, so a case that is flaky on `main` can go red on replay, as it can live; a case
`main` passes reliably will pass on replay, and the "all three runs failed" rule is then triggered
by the parts of a run that ran live or by the model's own odds on `main`. But it raises three things the eval crew needs to decide
before stage 3 of the rollout (turning replay on):

- **Comparisons with `main` get biased.** Two checks compare a pull request with `main`'s numbers
  from the nightly: the overall pass rate (advisory for now, until `EVAL_AGGREGATE_ARMED` is set),
  and rung 6, which compares judged scores. Replayed passes make the pull request look better in
  both. One option is to count only runs that went live before the part of the case that gets
  checked; another is to compare against a `main` baseline that was also replayed. Caching the judge
  (open questions) would make this worse.
- **Flaky cases look steadier on a pull request's own answers.** The shared nightly cache serves a
  flaky case's failing answers too, so it stays as flaky on replay as live. A pull request's own
  answers and the merge copy keep only passing runs' answers, so where those serve, a case flaky on
  `main` can look steadier than it is. The nightly still shows it.
- **Token counts look like the model ran.** A replayed answer comes with the token counts from the
  original run. So the eval record's token numbers, and rung 3's check that the run really called a
  model, both act as if the model was called. To show real savings per run, we match the proxy's log
  to runs the same way as above (card and task IDs) and add the replayed-token count to each run's
  record afterwards. Done for record and replay runs: each one's record carries its served and live
  prompt tokens, matched by cards, then the `eval_run` tag, then the conversation, or says why it
  has none; a shadow-mode run gets no counts
  ([`hack/replay-proxy/README.md`](../../hack/replay-proxy/README.md#in-ci)).

## Rollout

1. **Shadow mode (logs only, no cache).** The proxy runs in the presubmit and the nightly but still
   calls the model for every request, so no pass or fail changes. For each request it logs a
   fingerprint (a hash of the normalized request), the prompt tokens and how long the model took.
   The fingerprint log and the cleaned-up request text both go to a private, eval-only bucket, never
   to Prow artifacts, which anyone can read through the public Prow website: the log holds no text,
   but a hash of request content can be guessed against. Both are copied out while the job runs, not
   at the end, because the last two nightlies ran into Prow's 14-hour timeout and by the time the
   end-of-run step ran, LiteLLM was already gone. After a week, a script goes through all the logs
   in time order and checks, for each request, whether the same fingerprint showed up earlier.
   Matches against nightly fingerprints give us a low estimate (those can be a day old). Adding
   matches against the same pull request's earlier finished builds, and against a merged pull
   request's last build once it merged, gives a high one. How many matches came from a different
   project tells us whether one shared cache makes sense. For normalizer fixes, the script compares
   each miss with the closest earlier request, and since we kept the cleaned-up text, we can test a
   new normalizer rule on the same week of data without redeploying anything.

   Shadow mode's numbers are a floor, not the answer. In shadow mode every model answer is a fresh
   live answer, while under replay it would be the saved one. That changes more than the answer
   itself:
   - the next request contains the live answer, so exact matches stop after the model's first
     reply. The **replayed** estimates (low and high, from the same sources) get past this: a
     request counts when its settings and every message that isn't one of the model's replies
     match an allowed recording, position by position. Only replies the logs show the model gave
     in that conversation count as replies (an earlier request of the same build asked for exactly
     that point, compared by hashes that don't drift as the conversation grows); an assistant
     message the client wrote itself, such as a few-shot example or a prefill, must match. They're
     still estimates: shadow mode can't hold the next two points fixed, so those still count as
     misses here, and they judge each request alone, while a real replay stops at the conversation's
     first miss. They also read low where a live reply names a new ID, IP or CIDR, which shifts how
     later messages are keyed. For the high one's misses, the script adds up tokens by the role of
     the first message no recording matched, replies' words aside, which is where normalizer work
     pays. Two labels aren't roles: `assistant` means no recording matched at a reply's position
     (none had a reply there, or the message was the client's and differed), and `none` means a
     longer recording passes through but none stopped there;
   - in a multi-agent run, one agent's answer becomes another agent's input: the card text the
     platform agent writes is what the Cluster Agent reads. Under replay that text would match;
     in shadow mode it's worded differently every run;
   - an agent's live answer can pick a different action (open a different skill, call a different
     tool), and the result of that action differs too. Under replay the saved action would run
     and return the same result.

   The dev-install dry run (2026-11-04, four phases standing in for a nightly,
   two builds of one pull request and a second pull request) showed how big the gap is: the
   replayed estimate (then called simulated) was 12%, ignoring other agents' kanban text as well
   raised it to 22%, and most of the remaining misses were tool results after a differently chosen
   action. Real record and replay, in "Measurements", reused 46–100% when replayed minutes later
   and 23% then 63% in the replay lane trials. So the deciding measurement comes from real replay,
   in the replay lane below. Shadow mode stays for what only it can measure: how often pull
   requests start on a saved recording at all (prompt changes, project rotation), and the stored
   text for normalizer work.

   Shadow mode also checks that hits would be safe, not just how many there are. For each request
   it logs a hash of the model's live answer, and once the run is done, whether that run passed. For
   every match, the script compares the two cleaned-up requests and lists what the normalizer
   swapped to make them match, by type. If two matching requests got answers that led to different
   results, or a swap hid something that looks like real state, that's a collision. A reviewed
   collision report is a bar for stage 3. This stage needs no shared cache and no new permissions
   inside the cluster.

   Two weeks of shadow data also freeze the baseline that replay is measured against: tokens,
   cache hits, estimated cost, model time, 429s, retries and fallbacks, and pass rates, per job kind
   and per build, from `hack/replay-proxy/baseline_report.py`. The window starts on the first full
   UTC day after the proxy began logging LiteLLM's cost, retries, model name and reasoning and
   cache-write tokens, so that nightlies and presubmits log every field the report compares from
   its first line; days before that would show those figures as missing. Replay is not switched on
   anywhere until that report is saved, and every report after it comes from the same script with
   `--compare`, so before and after are measured the same way.

2. **A replay lane that gates nothing.** Real replay can't run in the presubmit or the nightly
   without changing their results, so it gets its own job: a periodic, non-blocking job that runs a
   set of cases with replay on, served from the nightly's recordings, on the commit the newest
   recording night ran. Its results
   don't block anything and aren't written to the evidence store. For this the nightly saves its
   answers, every distinct answer to each fingerprint, as the trusted writer in "Who can write to
   the cache"; the lane only reads them, and picks among a request's answers by a seeded weighted
   draw ("Save every real answer from graded runs"). For each conversation it records
   how many messages and tokens were replayed before the first miss, what caused that miss (the proxy has the cache, so it logs the closest saved request, which message first differed, and
   short cleaned-up snippets of both sides), and whether the replayed run passed; each case's
   replayed verdicts sit beside the newest recording night's on the same commit. Every miss here is real: a
   normalizer gap to fix, or a real difference in the cluster or the code. Because a conversation
   runs live after its first miss, each one tells us its first miss only, which is what replay would
   actually save.

   Run it on a dev install first, with a few cases recorded and replayed several times, to check the
   mechanics; then as the periodic job for the measurement week.

   **Built:** the dev-install runs ("Replay lane trials"), the CI wiring
   ([`hack/replay-proxy/README.md`](../../hack/replay-proxy/README.md#record-and-replay-the-replay-lane))
   and the bucket ([`docs/ci-pool-projects.md`](../../docs/ci-pool-projects.md)). A nightly running
   as `eval-baseline-recorder` records, and uploads the answers graded runs gave, passing or
   failing, to a bucket only that account can write. It works out which run each answer came from using the cards each
   request and each run's results name, or, for a request with no card, from the run tag the agent
   stamps on it, and a request whose tag and card name different runs is not published ("Telling
   the runs in a build apart"). A periodic at 06:00 UTC replays the previous nights' complete
   recordings plus tonight's partial ones, gating nothing. It checks out the commit the newest recording night ran (each record names
   it), or `main` when no record does, so what merged between 00:00 and 06:00 doesn't change what
   it asks: it measures replay on unchanged code, and the drift `main` takes overnight is shadow
   mode's to measure. A regression in the lane's own code is then caught a night later. It reports what was
   served before each first miss, the miss causes, and each case's verdicts beside the newest recording night's on the same commit.
   It runs every case in `hack/eval/presubmit-cases.txt`, derived from that file, the ones that
   open a pull request included, so every case stage 3 would replay has been replayed here first.
   The nightly and the presubmit already open those pull requests live, in the same per-lease test
   repositories with the same GitHub App, and the lane is where replay bugs on GitHub-writing steps
   get caught before presubmits replay them.
   The lane's safety cases (`hack/eval/replay-lane-safety-cases.txt`) run live before the cache is
   seeded and then replayed, and the report sets the two pass rates side by side, which shows
   whether replay keeps a flaky case as flaky as live.
   The bucket's grants say who uploaded, not that nothing touched the night. A presubmit leased
   into the same pool project as a running nightly can reach the nightly's proxy, or the LiteLLM
   behind it, with the Prow runner's `roles/container.admin`, and the nightly then publishes what
   they hold ("Who can write to the cache" names this). That doesn't matter while the lane only
   measures. For presubmit replay (stage 3) it is not settled:
   [#9151](https://github.com/gke-labs/kube-agents/issues/9151) (presubmit jobs can reach every
   eval pool project) tracks it, and until that is fixed the gap is accepted only for the initial
   read-only cases. Recording only on projects no presubmit can lease would close it. The periodic's Prow job, in `oss-test-infra`, runs daily
   ([`docs/ci-pool-projects.md`](../../docs/ci-pool-projects.md), "The replay lane"). **Not
   built:** the merge copy job and a pull request's own saved answers. The estimate the decision rests on
   combines both: what replay saves per conversation (this lane) times how often pull request
   conversations start on a saved recording (shadow mode).

3. **Turn on replay for pull requests**, once the replay lane shows it's worth it and its verdicts
   match the live ones, the collision report
   from shadow mode has been reviewed, the eval crew has decided the three gate questions above, and
   #1730 is fixed (or they're happy with stripping the recent-work section from the key).
   The switch a presubmit job turns it on with, case by case, is `EVAL_REPLAY_PRESUBMIT`
   ([Replay in presubmits](../../hack/replay-proxy/README.md#replay-in-presubmits)).

   **The re-record.** A system-prompt, tool or LiteLLM change merged during the day changes every
   key of the agents it touches, so until the next night every presubmit runs the listed cases live.
   A change that moves only a later message (a skill body an agent loads, a tool's output text)
   leaves every conversation root recorded; the re-record does not see it, and it waits for the nightly.
   A periodic on `main` checks every half hour whether that happened: it reads the cache's newest
   trusted recordings and the presubmits' shadow lines since, and triggers when runs of at least two
   different pull requests show a front-door or platform conversation root no recording has, and
   no recording newer than an earlier claim on that root has published without it. On a
   trigger it runs the listed cases three times each in record mode, as the recorder, and publishes
   as the nightly does. The fetch keeps the job's builds out of every night by its name, so the
   replay lane and presubmit fetches pool each as `uncompared` beside the nightly and never anchor
   on it. It counts only lines of the presubmit that replays, answered by the recording's model. It
   records at most four times a day and never in the two hours before the nightly's checkout, and is turned on only once the pre-record check is enforced on it (on what can reach the answer path; the IAM check reports before it claims). The mechanics
   are in
   [Re-recording after main's prompts move](../../hack/replay-proxy/README.md#re-recording-after-mains-prompts-move).

4. **Look at polling.** If shadow mode shows most of the remaining misses come from the `sleep 60`
   polling loop, fix the polling rather than the cache.

### Why a staged rollout and not an A/B test

Another way to roll out would be an A/B test: turn replay on for, say, 30% of presubmits, leave the
rest live, and compare the two groups.

- Pros: it measures real pull request traffic, not a test job; both groups run at the same time,
  against the same model and the same flaky cases, so the comparison is fair; and only 30% of pull
  requests carry the risk.
- Cons:
  - Whether a pull request replays would be a coin flip, so the same change could pass in one group
    and fail in the other. Authors would see the gate behave differently for no reason they can see.
  - Different pull requests change different things, so the two groups never run the same work.
    Evals are noisy and slow, so telling a real difference from noise would take weeks.
  - It doesn't save any work: before even 30% of presubmits can replay, we need everything stage 3
    needs (the shared cache, who can write to it, and the gate rules).

Our staged plan answers the same questions without touching anyone's pull request until we know:
shadow mode measures how often pull requests could hit, at no risk; the replay lane replays the nightly's own recordings of the same cases on the code that recorded them, which is the like-for-like comparison an A/B test
can't give; and only then do presubmits turn on. Its weakness is that the lane isn't real pull
request traffic. Stage 3 ramps case by case rather than by coin flip: `hack/eval/replay-presubmit-cases.txt`
lists the cases that replay, the same cases replay for every pull request, so the gate stays fair,
and cases are added as each one's lane results hold up.

## Open questions

- **Serving by run, for one recording per run.** Every request already carries its run tag, and
  the proxy seeds its pick among a key's answers with it. Serving each of the three runs its own
  whole recording (every key from one recorded run) would go further. Worth doing only if shadow
  mode shows replay is worth turning on.
- **Should the judge be cached too?** When a whole run is replayed, the judge gets exactly the same
  input as before. The judge takes 11 to 19% of a run's time. The same key rules would apply.
- **How do we keep a pull request's answers safe until it merges?** See "The tricky part" above. We
  need to check the two options and pick one before stage 3.
- **Why does the obtainability case reuse so little?** It stayed at 31–45% in both trials while the
  others improved. There is likely another fork or normalizer gap like the ones above.
- **How big does the cache get, and when do entries expire?** Answers recorded for an old version of
  a prompt can never be hit again, so entries should expire by age. Expiry also limits one thing the
  key can't see: a model update on the provider's side (Vertex) doesn't change our requests or our
  config, so only the live nightly would notice it.
