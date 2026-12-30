# Fleet Audit — The Report Store

> **Status — implemented.** `finish` writes the store and reads its own previous-run memory from
> it; `report_status.py` projects it, the `fleet-audit-reports` skill answers questions off it, and
> `make fleet-audit-view` renders it for an operator.

**Scope:** where an audit run's structured output is kept after `finish` publishes it, what reads
it, and what a run does when it is missing.
**Builds on:** [`fleet-audit-issue-ledger.md`](fleet-audit-issue-ledger.md), which stays the design
of record for the ledger, delta, promotion and rendering contracts. This document changes one thing
there: where the delta's memory of the previous run comes from.
[`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.3 and §4 describe the
held set and the coverage gap a lost memory costs.

## 1. The problem

Two costs share one cause. A user asking "what did the last compliance audit find?" or "what changed
since last week?" cost a `gh issue view` plus model turns re-parsing rendered prose back into facts
the harness held in structured form seconds before it published. The findings document survived
only until the next run overwrote it in scratch, and the ledger rewrites itself in place, so
run-over-run comparison had no source at all. And `finish` re-fetched the previous ledger body every
run to parse its own hidden `<!-- audit-findings: … -->` block back out: a public issue body, which
anyone with write access can edit between runs, was the harness's database. It is still read on
every run, but as a check that the store is current (§4), and as the memory only once, to seed a
store that has never held this ledger (§4).

Both are the same missing thing: the run's structured output, kept where it was produced.

## 2. The store

`finish` keeps what it publishes. On the exit-0 path only — clean, findings and no-forge branches alike, never
on `--dry-run`, never after a rejection, never from `remediate` — it writes one envelope under
`<root>/<audit-id>/<owner>/<name>/`, the directory of the repository the run published to (a
no-forge run uses the reserved one below):

- `runs/<finished-at, UTC, filename-safe>.json` — the envelope. The ring prunes to the newest 14 at
  write time: two weeks of a daily stream.
- `latest.json` — a byte-identical copy of the newest envelope. A copy rather than a symlink, so the
  store asks nothing of the mount.
- `runs/<stamp>.writer` and `latest.writer` — who wrote that envelope, kept only for a write
  through the broker (§3).
- `run-starts/<run id>.json` — one run-start record per run (#6812): `start` writes it with the
  run's `run_id`, `started_at` and `scheduled`, and `finish` rewrites its own run's with `done_at`
  and `outcome`. It's a sibling of `runs/`, never inside it: every file store reader lists
  `runs/*.json` as the ring, and an older one would read a record there as the newest run. The
  store adds `received_at`, its own time of first receipt, and the stream keeps the newest 8 by it
  (§5).
- `<root>/_declared/<audit-id>/<owner>/<name>/<run id>.json` — a run's declared-intent record
  (#7950), outside every stream's directory, written once and kept to the newest 8 (§3).
- `<root>/_state/<audit-id>/<owner>/<name>/<run id>.json` and `<root>/_report/...` — a run's
  state and report records (#5619), for an audit that keeps them (the upgrade retrospective).
  Each sits outside every stream's directory, is written once, and is kept to the newest 14 (§3).

The repository is part of the path because a stream can publish to more than one repository over
time. One run publishes to one repository: the `role: gitops` repository, or the one a person gave
with `--repo`. But a `--repo` run, or a `role: gitops` that moved to another repository, gives the
stream a second ledger. A directory per stream would then hold whichever repository published last,
and the next run on the other repository would find a memory for the wrong ledger and read it as
lost. `repo` must be exactly `owner/name` with no `.` or `..` segment before it becomes a path; a
run whose repository fails that stores nothing. The path is lower-cased, because GitHub's names are
not case-sensitive: an on-demand `--repo Acme/GitOps` and a ConfigMap's `acme/gitops` are one
ledger, and two directories for it would each trust a memory the other had moved past.

An install that registers no GitOps repository has no ledger to publish to, and the store is then
the only record of the run. `start` and `finish` take that install from a raw `managed_repos` value
that is blank or `[]`. A value that does not parse, or whose entries this image cannot serve, still
fails, and so does one that could not be read. `finish` validates the document as usual, skips every
forge step, and writes the envelope under the reserved directory `no_forge/local` with `status:
NO_FORGE`, `issue_number: null` and an empty `ledger_body`. No GitHub owner contains `_`, and a
first segment without a dot is never another forge's host, so the key cannot name a real
repository's store. With no public body to check it against, the next no-forge run trusts that
`latest.json` on its own (its `status`, `repo` and `id_scheme`) and takes the delta from its
`current_ids`; when `latest.json` is missing or fails those checks, it reads the newest ring entry
that passes them, since a failed write drops `latest.json` and leaves the ring. A store with no
envelope is a first run, and one whose envelopes all fail is a lost memory, as in §4. A previous id the collector still flags is held in `current_ids` and not
counted as resolved, as the ledger holds it; so is a previous id on an object a target's note
names (`noted_objects`) — the collector read it but could not see the result, so the run did not
see the finding go away. Over a gap, so is a previous id on a target the run did
not check ([ledger design §7.4](fleet-audit-issue-ledger.md#74-partial-coverage)).

Two runs have a repository setting but take the no-forge path, and they store marked envelopes. A run
that could not reach its repository (the broker or the forge refused it) writes `status: NO_FORGE`
under that repository's own directory, with `unreachable_repo` (`repo`, `reason`). A run on an
install with several managed repositories and no `role: gitops` repository writes under
`no_forge/local`, with `no_repository_chosen` (`reason`). Both are reported to chat on every run, and
their new and resolved counts are unknown. No reader takes a marked envelope as a memory: the
no-forge path does not use one as its baseline, the forge path reads its memory from the newest
envelope in the ring that is not marked, and a run with no open ledger does not read the scheduled
baseline from one. A directory that holds only marked envelopes is a store
that no published run wrote, so the next run that reaches the repository seeds its memory once from
the open ledger, as in §4.

A repository on a forge with no issue tracker, or with issues and no labels, has no ledger issue
([`version-control-support.md`](version-control-support.md#the-ledger-without-issues) §8), and the
store is the ledger. Its run writes under the repository's own directory with `status:
STORE_LEDGER`, `issue_number: null`, `ledger: store`, the PR URL lists of the fixes it opened, found
and closed on the forge, and a `ledger_body`: the body the forge path would post, stored and never
posted. The envelope is not marked, because the run published. The next run of that repository
reads its memory as the forge path reads the memory of a ledger issue (§4), with no issue to check
it against. It trusts `latest.json` when its `status` is `STORE_LEDGER`, its `repo` is this
repository, and it has `current_ids` and a `ledger_body`. The identity scheme is not a trust
condition: a body from an earlier scheme is re-spelled and `resolved` is withheld on a findings run,
as in §4. A diverted `latest.json` defers to the newest envelope in the ring that is not marked. No
store directory is a first run when no remediation proposal of the stream is open; with one open it
is a lost memory, because the store is the only copy of this ledger. An absent or unreadable `latest.json` in a directory that exists is
a lost memory, and so is an envelope that fails the checks: the ring is not searched for an older
one, because a failed write drops `latest.json`, and the newest ring entry can then be the run
before the one that failed. A directory that holds only marked envelopes, in a ring shorter than
`REPORT_HISTORY`, is a first run on the same condition: no run stored a ledger there, and no fix can
close. With a full ring, which can have aged a stored ledger out, or with an open proposal, it is a
lost memory. The forge path seeds once from the issue there; this ledger has no other copy, so a
findings run, which stores a new ledger, is the exit. The run takes the delta from `current_ids`, and the held
set, the carried held rows and the locations of the findings from `ledger_body`, so the
clean-close guard of §4 reads them as on the forge path. A previous finding the collector still
flags holds the clean close as on the forge path. Held findings render on the stored
body as on the issue. A clean run that does not close keeps the previous body and ids, with
`ledger_held_open` true. A clean run over a lost memory has no body to keep: it stores
`ledger_held_open` true and `delta_known` false, and the next run reads that envelope as a lost
memory, not as an empty ledger.
The no-forge path and the forge path do not read it as a memory: its `status` is not
`NO_FORGE`, and it names no issue.

Both writes are atomic (`os.replace` from a temp file in the same directory). The envelope carries
`audit_id`, `repo`, `finished_at` and `started_at` (when the run opened: the stamp `start` wrote
in the run record, read as `finish` begins, else the in-flight note's, else null), the run's outcome (`status`, `issue_number`, `issue_url`,
`partial`, `coverage_gaps`, `declared`, `unaccounted`, the PR URL lists, `silent_ok`,
`silent_floor` when set, `ledger_held_open`), the ids that this and earlier runs reported as
dropped under a gap, or with no forge the ids that left under a gap, until a run with full coverage clears them (`reported_under_gap`, when not empty), whether the run was scheduled (`scheduled`) and the gaps of the last scheduled
run (`scheduled_coverage_gaps`), the ids the last scheduled run published (`scheduled_published_ids`), the ids of
its noted objects and set-aside keys (`scheduled_noted_ids`), and the
ids a scheduled run reported under a gap (`scheduled_reported_under_gap`) ([ledger design §7.5](fleet-audit-issue-ledger.md)).
The `scheduled_*` keys are the record of the last scheduled run, not this run's own answer: an
on-demand run copies them from the record before it. A run that `precheck` closed from the stored
document of the last scheduled run, because the collector manifest digested the same
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.7), carries
`precheck: unchanged`; a run whose document a worker drafted carries no `precheck` key. The envelope also carries the collector keys and the phase timers (`inspect_s`, `publish_s`, `collect_s`)
the JSON line carried, the delta as id lists (`new_ids`,
`resolved_ids`, `current_ids`, `id_scheme`), `ledger_body` — the body this run left on the issue —
and `document`, this run's validated findings document, whole rather than clipped to the body's
budget. The body's redaction backstop is applied to every string on the way in, so the envelope
never holds a credential shape the public issue blanked — except a finding's `id`, which the hidden
block publishes raw, and which a long object name can make look like a token. `current_ids` is
exactly what the body's hidden block lists: the findings the body named, in full or on one line,
the collector-held ids, and the ids under _Not re-checked this run_ ([ledger design §7.4](fleet-audit-issue-ledger.md#74-partial-coverage)).
When that last list is not empty, `not_rechecked` gives the title and place of each of its findings,
because the body may have no row for them and the document does not carry them. A held-open clean
run copies it from the previous record.
`report` is the chat-ready report the A2A gateway's relay posts for a scheduled run in place of its
final message (#5618, [`scheduling-on-profiles.md`](scheduling-on-profiles.md) §4 item 2):
`{"schema": "kube-agents.report/v1", "text", "silent"}`. `text` is this `finish`'s chat text for its
repository, cut to 24 KiB as written: the part it adds to the chat record, without the record's
refinish or rerun label and without other repositories' parts. `silent` is `finish`'s quiet verdict
as the relay should read it: on a run whose ledger was unreachable it is false even where the
envelope's own `silent_ok` is true. The gateway also reads an optional `card` (a `kube-agents.chat/v1` message), which
`finish` doesn't write yet: its builder, `slack_audit_report`, isn't in the sandbox a profile run
uses (#6162). The report is best-effort: one that cannot be built leaves the envelope without it,
and the store write goes on. A no-forge or store-ledger run renders it as stored, since it is
read only once the store holds it. Nothing reads `report` for whose run it is: the gateway trusts
only the broker's writer stamp beside the envelope.

The write is best-effort: a store that cannot be written logs a warning and never changes the run's
exit code. A failed write deletes `latest.json` on its way out, because the file left behind
describes an older run and nothing in it says so — the next run would trust it, and a reader would
quote it as current. A held-open clean run that only comments is the exception: the body is the
one the file describes, and a failed write keeps the file rather than cost the next run its memory.
A held-open clean run on a coverage ledger rewrites the body (the refresh below), so it is not this
exception. An absent store is unknowable, and every reader handles that; a stale one
passes the issue and repository checks, and only the comparison against the live block in §4 tells
it from a fresh one. For the same reason `finish` deletes `latest.json` just before each call that
rewrites the ledger: the findings rewrite, the coverage issue a clean run opens, and the refresh of
an open coverage ledger. A run killed
between that call and writing the store leaves no envelope rather than one describing the run before.
The clean close is the exception, and `finish` deletes the file just after it: the close leaves the
body as it was, so until it lands the stored memory is still exactly the open ledger, and a close
that fails leaves the memory in place. After the close, `finish` adds a banner and a new title to
the closed issue and keeps the id block. A run killed between the close and the delete, or a close that
lands on GitHub but reports failure, leaves a record naming an issue that is now closed. A later run
does not trust it while that issue stays closed, since the trust check needs it to be the open
ledger; a reader quoting it shows the last findings run as latest until the next run rewrites it.
Deleting first would trade that for a lost memory on every close that genuinely fails. A lookup that fails earlier, a run killed in the comment read or label sync that precede the
findings rewrite, or a clean run held open that only comments, has changed nothing the envelope
describes and leaves the memory in place. The ring is left alone, and the readers answer from its
newest entry with `latest_missing: true`: the stream did run, and a later run may have changed the
ledger unrecorded. A ring entry newer than a `latest.json` that is present is answered the same way,
flagged: the ring entry is written first, so a failure between the two writes leaves `latest.json`
one run behind the ring, and the readers compare its `finished_at` against the newest entry's name
rather than trust whichever file exists. Pruning runs in its own `try`: a
failed prune has not damaged the memory the run just wrote.

`issue_number` and `ledger_body` are a claim about the live ledger, so a clean run that leaves the
ledger open — over a coverage gap or an unaccounted previous finding — and only comments on it
leaves a body that still renders the previous run's findings. That path stores the previous body
and ids forward instead of its own empty set; recording `[]` would hand the next run a trusted memory of an empty
ledger, and every finding the body carries would be announced as new. A clean run with a gap on a
coverage ledger (a `coverage incomplete` title and no finding id in its block) rewrites the title
and body from its own document instead. It then stores the body the edit wrote, with no ids, and
`ledger_held_open` false; when the edit fails, it stores the previous body as above. The result of
the edit decides this, never the attempt. The document that body renders
rides beside it as `ledger_document`, which only `finish` reads, for titles and for the wording carry. It is known only from
a run that wrote the body; after a seed, whose memory has no document, it is absent until a
findings run rewrites the body, rather than a held-open run's empty document standing in for it. `document` stays this
run's, because it answers what this run checked and skipped, and a reader asking that must not be
handed the previous run's scope under this run's status; `ledger_held_open` tells that reader the
issue still lists findings this run's zero does not. Where the previous memory is itself lost, the
envelope names no issue, so the next run's trust check fails as a lost memory should. Any run over
a lost memory also writes `delta_known: false`: its `new_ids` and `resolved_ids` are empty because
the delta was withheld, and the readers (`make fleet-audit-view`, `report_query.py streams` and
`show`) render it as unknown rather than as a run that changed nothing. Envelopes written before the
key existed lack it and read as they always did. A run that
closes the ledger names no issue either: reopened by hand, the issue is not the empty ledger that
run left.

## 3. Where it lives

The root is `/opt/data/fleet-audit/reports`, overridable with `FLEET_AUDIT_REPORTS_DIR` (the test
suites point it at a temp tree). It is fixed rather than under `$HERMES_HOME` because the cron or
kanban worker that runs `finish` has `HERMES_HOME` set to its profile directory and a chat session
has it set to `/opt/data`; a store rooted there is written to one path and read from another, and
the only symptom is a chat path that never finds a report.

`finish` runs in the agent's shell, so the store is on whichever pod that shell runs in. With the
shell sandbox enabled that is the sandbox pod's `shell` container, whose `/opt/data` is a volume of
its own, separate from the gateway's; without it, the gateway pod's `platform-agent` container. The
in-flight notes `start` leaves in `/opt/data/scratch` are on the same pod. `make fleet-audit-view`
probes the agent pods for both containers and reads the sandbox first.

A profile worker runs in a pod with no PVC, so the store is also served over the
network, to the credential broker and to nothing else (#5619). `audit_report_store.py` listens on
port 8700 in the gateway pod's `agent-api-auth` container, over the same root on the gateway's data
volume. It is a process of its own rather than more routes on Session KV's 8699, so it serves the
store routes and nothing else. Each request carries the broker's projected ServiceAccount token,
bound to the audience `kubeagents-audit-report-store`. The listener verifies that token offline
against the cluster's JWKS, which it reads with the pod's own API-audience token: the default
`system:service-account-issuer-discovery` binding allows that, so the listener needs no new RBAC.
It checks the issuer, the audience, the expiry, that the subject is the broker's ServiceAccount and
that the token is bound to a pod of the broker's Deployment (the ServiceAccount is shared with the
exec tier). A failed check is 401, a wrong subject or pod 403, and a JWKS it cannot read 503, never
an accept. The API server, the token it reads the JWKS with and the store's root are fixed in the
listener, not read from the environment, which `spec.deployment.env` reaches.
A rule in the gateway policy `<agent>-gateway-netpol` admits only the broker's pods to the port.
It is a rule there rather than a policy of its own, so an operator rollback, which renders that
policy without it, drops it and leaves nothing isolating the pod. With
`spec.networkPolicy.enabled: false` it goes with the gateway policy, and the token check is the
whole control. A rollback leaves the `<agent>-report-store` Service behind, which is inert:
nothing listens on 8700 without this listener. The routes take the store key as one path
segment, the repository directory with its `/` escaped as `%2F`, and refuse any key that decodes to
an empty, `.` or `..` part, a control character or a path outside the root. Every file and
directory step is relative to an open directory and refuses a symlink (409), because the
`platform-agent` container writes the same volume as the same user; a read opens non-blocking and
takes regular files of at most 1 MiB alone, and a write holds a lock on its store directory. A ring write prunes to 14, and
`latest` must be a byte-identical copy of a ring entry. All of this renders with the A2A stack, on
every install.

The broker serves the same seven routes under `/v1/audit-reports`, plus the GET and PUT of one run-start record, of one run's declared-intent record, and of one run's state and report records (below), and relays each to the listener with its own token, read fresh from `AUDIT_REPORT_STORE_TOKEN_FILE` on every call; the listener's status and body come back, its 401 or 403 (the broker's own store credential refused, which the broker's log says) as a 502. The broker decides who may read and write, which the listener doesn't: a profile task whose profile is in `CREDENTIAL_PROXY_REPORT_PROFILES` reads every stream, and writes only its own builtin schedule's stream, to the repository `finish` publishes to (or `no_forge%2Flocal` when that rule yields none); with that list set, a profile task whose profile isn't in it reads and writes only its own builtin schedule's stream, on that same key, and only when its credential carries the trigger `schedule/<stream>` of origin `builtin` for that stream (#5622): it can't list the streams (`audit-report.own-stream-route`), and with no trigger it's refused as before (`audit-report.profile`), so a helper script's run keeps its own records without being able to read any other audit's; with the list unset or empty, no profile task reaches the store, as before; only the task the schedule started holds that trigger, since a child it fans out to runs at the `read` tier with none; the platform agent's shell reads every stream and writes that key or any repository `managed_repos` registers; the A2A gateway's relay, under the `a2a-reports` role its own `kubeagents-credential-proxy-a2a-reports` audience confers to the gateway's ServiceAccount alone, reads one finished report of any audit on that publish key alone, as `GET /v1/audit-reports/{audit_id}/publish/latest` or `.../publish/runs/{ts}`, and writes nothing (#5618): the gateway can't compute the publish key, so it sends the reserved word `publish`, which the broker replaces with the publish key before relaying and refuses any real key from it, and which no real key can equal, since each holds a `%2F`; the shell's or a profile's `publish` isn't resolved; the role may read any audit's report on the publish key, so the gateway's relay decides which conversation sees which report; every other caller is refused ([`scheduling-on-profiles.md`](scheduling-on-profiles.md) §1 item 4). It caps a body at the listener's 1 MiB, answers 503 with no store configured, answers 504 when the listener doesn't answer whole within 15 seconds, and logs the method, path, caller and status of each request, never a token or a body. One known window: the broker reads `managed_repos` through its 30-second managed-repository cache and `gitops_repo` fresh, so for up to that long after a ConfigMap edit a write can be checked against a key neither the old nor the new state alone gives. The key is still one a state registers, or `no_forge%2Flocal`. The exec tier doesn't serve these routes.

Each stored run records who wrote it. On a `PUT .../runs/{ts}` the broker sets `X-Report-Writer` from the caller it verified: `shell` for the shell, and `builtin-schedule:<audit_id>:<task_id>` for a profile task, the task id being the verified task credential's `task` claim. It strips any `X-Report-Writer` a caller sends, in any case and on every route, and sets that header on nothing else. The listener refuses a run `PUT` with a malformed writer or a builtin writer for another audit (400). A run `PUT` with no writer at all comes from a broker older than this change (the broker and the listener roll independently); it's written with no sidecar, and any old sidecar is dropped, so it reads back unstamped. Otherwise the listener keeps the value beside the envelope as `runs/<ts>.writer`, a small JSON object holding the writer and the SHA-256 of the exact envelope bytes, written inside the same lock with the same fd-relative, no-symlink, atomic discipline and 0644 mode, and pruned with its envelope. `PUT latest` copies the matched run's sidecar to `latest.writer`: the bytes are identical, so the hash is too. `DELETE latest` drops `latest.writer` with it, under the same lock. `GET latest` and `GET runs/{ts}` read the envelope and its sidecar under the store's lock and answer the stored writer as `X-Report-Writer` only when the sidecar's hash is that of the bytes returned, and the broker passes that one header on to the shell, a profile worker or the `a2a-reports` reader, and none of the listener's other headers. So a sidecar never vouches for another envelope. For a profile worker or the `a2a-reports` reader, the broker then replaces any credential shape in the body with `[REDACTED]`, after the listener's hash check, and passes the header on unchanged; a body with nothing to replace comes back byte for byte, and a body that this step cannot process, or that is not UTF-8 text (bytes that are not valid UTF-8, or a zero byte: the step decodes no other encoding), is the broker's own 502 `AUDIT_REPORT_UNREADABLE` with no content of the store ([`credential-isolation-design.md`](../credential-isolation-design.md#cli-commands)). There's no header when the hash doesn't match (a write that landed between the two reads, or an envelope a listener without sidecars rewrote after a rollback), or when there's no readable sidecar: an envelope written before this change, one `finish` wrote to the file store directly, or a sidecar that's a symlink or not a regular file, which is never followed and doesn't fail the envelope's read. The run index and the stream list don't include sidecars, and an envelope's bytes are never changed. A seeded envelope comes in through the shell, so it's stamped `shell`. The A2A gateway's relay (#6133) trusts a report only when the writer is `builtin-schedule:<audit_id>:<task_id>` naming its own task. The stamp records what the broker verified. It doesn't defend against the `platform-agent` container, which writes this volume as the same user and could write a sidecar as easily as an envelope.

A run-start record (§5) rides the run routes under a reserved name, `runs/started-<run id>`. It isn't a new route. The run id is a DNS-1123 label, so the name can't match a ring stamp (which starts with eight digits) or a `.writer` sidecar. The broker admits the name on `GET` and `PUT .../runs/{name}` alone, and decides the `PUT` as a run write: the same caller, stream and key rules (`report_write_permitted` doesn't read the route). Then a profile task may write only the record named for its own run: the run id must be the verified task credential's `task` claim, or the write is refused with `audit-report.run-start-task` (`report_run_start_permitted`). So a task can't overwrite another run's record, mark it done, or crowd it out of the 8. The shell isn't bound to a run id; it writes the ring itself. Every other route refuses it: there's no `DELETE` of a run, `latest` and the run index never name one, and the `a2a-reports` reader can neither read it (`REPORT_A2A_READ_ROUTES` holds `latest` and one run) nor write it. It isn't stamped. The broker sends no `X-Report-Writer` with it, and the listener checks a header as on a run's `PUT` but keeps no sidecar: the record is no report, and the A2A relay that trusts a stamp can't read it. The listener keeps it at `run-starts/<run id>.json` with the same fd-relative, no-symlink, atomic writes under the store's lock. It refuses a body over 4 KiB (413), and a body whose `run_id` isn't the name's, or with no `started_at` time with a zone, or one more than 60 seconds ahead of its clock (400). So a done mark with no start can't be written. The writer's clock orders nothing: the listener sets `received_at` to its own clock when it first takes a run's record, replacing any `received_at` the body sends, and a rewrite of that run's record (the done mark) keeps the first one, so marking a run done never moves it to the top. It never creates the store: a `PUT` for a store directory that doesn't exist yet is 404, because a store that exists is one a run published to (`store_never_published`), and a record that made one would turn the next run's first-run answer into a lost memory. After each write it prunes to the newest 8 by `received_at`. The cap bounds disk; with the run-id binding, the records a task can push out are older than 8 real runs. `GET /v1/audit-reports` carries each stream's newest record as `last_run_start`, when it has one; the run index and `newest_run` never include one. Version skew: a broker from before this change answers the name 404 (no route), and a listener from before it 400 (not a stamp). `start` logs that once and goes on, untracked. Older readers never ask for the name, and ignore the listing's extra key.

A run's declared-intent record (#7950) rides the run routes under a second reserved name, `runs/declared-<run id>`, where the run is a scheduled built-in run and the record holds the result of the declared-intent search the broker runs itself for it. The broker admits the name on `GET` and `PUT .../runs/{name}` alone. The `GET` is decided as a read. The `PUT` is the run asking for its record, with an empty body; a body is refused (400, `DECLARED_INTENT_BODY_REFUSED`), so nothing a task writes reaches the record. `report_declared_permitted` decides it: the caller must be a profile task that may write the stream's ring (`report_write_permitted`: the stream's builtin schedule trigger, a profile that reaches the store, the key `finish` publishes to), and the name must be `declared-<its own task id>` (`audit-report.declared-run`). The shell and the `a2a-reports` reader ask for none (`audit-report.declared-role`). A record the store already holds is the answer, and nothing is searched again. Otherwise the broker reads one revision of the whole of the install's publish repository through the vcs `snapshot` read: one bare clone one revision deep, held to the clone and tar ceilings, run inside the run's own request slot as a vcs read is, one search per record at a time. One read, so the intent file the search applies and the notes it walks are always of the one commit the record names. A repository whose tree is over the tar ceiling is refused (413) and its run has no record, so its declarable postures are withheld: a known limit of reading the whole tree. A stream with no declared-intent step reads nothing, and a repository the install doesn't manage is refused before any clone. Only the publish repository is searched: a declaration in a `context_repos` repository isn't in the record, and that repository's postures stay withheld for the run. It writes the tar into its own scratch directory (regular files and directories as they are, a symlink as a link to a name in no repository, any other member or a name outside the copy refused), runs `declared_intent_search.search_tree` on it, the code `start` runs on a checkout, and stores the result. A search that fails stores nothing (502), so the run's `finish` finds no record and withholds every declarable posture. An install with no repository has nothing searched (409), and a record over the listener's 256 KiB cap isn't stored (413). It isn't stamped. The listener keeps it outside every stream's store, at `_declared/<audit>/<owner>/<name>/<run id>.json` (`_` is no audit id, so the stream list never reads it), and creates those directories on the `PUT`, so a run that publishes nothing still has its record. It refuses a body over 256 KiB (413) and one that isn't a JSON object whose `run_id` is the name's (400); what else the record says is `finish`'s to check. It's written once: the same bytes again (a retried write) is answered 204, and other bytes for a run that has its record are refused 409, so nothing written later replaces the result `finish` reads. It keeps the newest 8 per store by modification time. As with the writer stamp, the broker's rule doesn't defend against the `platform-agent` container, which writes this volume as the same user and could write a record directly. Version skew: a broker from before #8026 answers the name 404, and a listener from before it 400; a broker from #8026 until this change refuses the empty `PUT` from a run (`audit-report.declared-no-report-run`), so the run's record is missing and its declarable postures are withheld.

A run's state and report records (#5619) ride the run routes under two more reserved names, `runs/state-<run id>` and `runs/report-<run id>`. They hold an audit's run-over-run state and the report a reader reads. The upgrade retrospective is the audit that keeps both; any other audit's scheduled profile run keeps a state record of its own, its carry (§4). The broker admits each name on `GET` and `PUT .../runs/{name}` alone. The `GET` is decided as a read. The `PUT` is decided first as a run write: the same caller, stream and key rules (`report_write_permitted`). Then `report_run_record_permitted` binds it. A profile task writes only its own run's record, named for its verified credential's `task` claim. The shell writes only the one-time seed's, `state-seed` and `report-seed`, and only on the upgrade retrospective's stream (`REPORT_SEED_STREAM`, `upgrade-retrospective`, compared exactly: its canary and every other stream start from their own first run). Any other name is refused with `audit-report.run-record`, and a seed on any other stream with `audit-report.seed-stream` (#10820). The allowance goes before Hermes cron does: a test fails once `hermesCronRemovalSince` is set while it remains. A task without the stream's schedule trigger, such as an on-demand run, writes none. Neither record is stamped. The listener keeps each under `_state/` or `_report/`, outside every stream's store. Each is a JSON object naming its run, under a 1 MiB cap of its own, and written once: the same bytes again is a retry, other bytes are refused (409). Each keeps the newest 14. The report record's index carries the report JSON's fields its readers use, including the clusters the run didn't review and those mid-upgrade. A record written before a key existed reads it as null, meaning unknown, not none. `upgrade_retrospective.py --latest-report` reads the current report and state records on profile work, and the files in the shell. Which record is current is the reader's call (`report_status.current_run_record`). It's the record of the newest run this stream published that saved one: the run `latest` came from, then the ring's other runs. So a run that died before `finish`, or whose save failed, never moves the baseline. Failing every run, it's the seed, which the prune never removes. A stream whose runs published without a record, and that has no seed, is refused rather than read as a first run. Once one of the stream's scheduled runs has completed, the listener refuses a `GET` of the stream's seed with 409 `seed-superseded`, whether or not a seed is stored (#10820). A run completes when it has both published a ring entry stamped `builtin-schedule:<audit_id>:<task_id>` and saved a record named for the same task, in either order. Whichever write lands second leaves a `had-builtin-run` file in the stream's store directory, under the store's lock. A stream with older history gets the file on the first seed read that finds such a pair. No route names the file, and nothing in the listener removes it: the ring prune works in `runs/` and the record prune in `_state/` and `_report/`. So a rewrite of the ring or of `latest` doesn't bring the stream back to its seed. A ring entry bound to a scheduled run's writer is replaced only by that same writer, its own retry: a `PUT` of that stamp from the shell, another task or with no stamp is refused with 409, so the shell can't rewrite such an entry in place. The ring prune still drops it once newer entries arrive, and `latest` stays writable, since on-demand audits publish it. So the ring and `latest` together can still leave a marked stream with no scheduled entry to walk: the reader then raises, as above. An entry whose sidecar no longer binds its bytes is nobody's, and is replaced as before. A stray at an entry's name that the listener can't read (a symlink, another file type, one over the cap) is refused rather than renamed over. From then the listener takes no seed either: a `PUT` of the stream's seed, a retry of the same bytes included, is refused with the same 409, so no seed lands where nothing will read it. When no scheduled run's record is reachable, the reader raises `SeedSuperseded`, naming the stream, rather than starting from the seed or from nothing. Every caller of the reader then stops: the retrospective, the project review's state and `sa_role_watch` each fail the run, and the fleet-audit carry runs without one and saves none over the record it can't reach. A run that published and failed its save, or saved and failed to publish, didn't complete, so the stream's seed still applies to the run after it. An operator recovers a stopped stream by removing `had-builtin-run`, with the gateway's store listener stopped, and nothing else: that lets one run read the seed (or start as a first run, if there's none), and that run's completion leaves the file again. As with every guarantee here, where the shell runs in the `platform-agent` container itself, with no shell sandbox, it writes this volume directly, and none of this holds against it.

The fleet-audit scripts use that broker store when `FLEET_AUDIT_REPORT_STORE` is `broker`, and the
file store above otherwise, as before the switch existed. The operator renders `broker` on the
shell sandbox's `shell` container and on every profile worker, on every install, and never on the
gateway's `platform-agent` container, whose shell writes the file store on the volume the listener
serves (#6110). The evaluation plants that write the report store follow the same switch. `audit_report.py`,
`report_status.py` and `report_query.py` read and write the same names (`latest.json` and the ring's
`<stamp>.json`) by the key `report_store_key` gives, which a test holds equal to the scripts' own.
The client is `report_status.py`'s, standard library only, so the status view can still stream it
into a pod. It sends each request to `CREDENTIAL_PROXY_URL` with the bearer from `CREDENTIAL_PROXY_TOKEN_FILE`, read
fresh per call, and the task credential from `CREDENTIAL_PROXY_TASK_TOKEN_FILE` when there is one,
under `credential_proxy_client`'s rule. Each script logs one line on stderr naming the store and
why (`report store: broker <url> (FLEET_AUDIT_REPORT_STORE=broker)`), and never a token;
`audit_report.py` stays silent with the switch unset, so `finish`'s output is unchanged there.
Everything in §2 holds through it: the ring entry is written first and `latest` as its byte copy,
the listener prunes, `finish` drops `latest` before each ledger rewrite and after a failed write,
and the readers flag a missing `latest` or a newer ring entry. A 404 is a missing file only when its body is the listener's `{"error": "not found"}`, which the
broker relays whole. Any other 404 (the broker's own `not_found`, as a broker that predates the
routes answers every one, or the listener's `no such route`), a 3xx, a 502, 503 or 504, or no answer
is a store that cannot be used now, which a write logs as a warning without
changing the exit code and a read treats as unreadable, so a run over it has a lost memory rather
than a first run. That includes a ring whose listing fails, or whose entries all fail to read, behind a
missing or marked `latest`. The in-flight notes and the precheck digest stay in the pod's scratch directory; on profile work the digest also rides the run's carry record (§4).

The sandbox's own file store holds every run from before the switch, and the broker store starts
empty. So the first time a script touches a stream through the broker (a read, or a write) while the
pod's local root holds it with no `.seeded-to-broker` marker, the script copies it in. It holds an
flock on the local stream directory throughout, and looks for the marker again once it has it, so two
seeds on the pod, or a seed and a `finish` there (whose writes seed first), take turns. Each attempt
copies every local ring entry the broker's ring lacks, oldest first, whatever other runs the broker
holds: a profile worker's, or this shell's own `finish`, that wrote the stream before the seed began
or while it copied. The one exception is an entry the listener would prune at once: with the broker's
ring already at its 14 entries, a local entry older than its oldest is skipped and counted as done.
Then `latest.json` goes, only when it is a byte copy of the newest local entry and, checked just
before the write, the broker's newest ring entry is that same run and it has no `latest`: a run that
landed through the broker (a profile worker takes no local lock) keeps its own, so a seed never rolls
`latest` back. Then the script leaves the marker so the copy never repeats, and logs one line for the
stream. The marker is left exactly when every local entry is on the broker or skipped as above,
including when nothing needed copying. A stream the broker refuses to take (a 403: a repository the
install does not register) is skipped and logged with no marker, so a later registration can still
seed it, and so is a stream whose run write it answers 409 (the store path, not the entry: a symlink, a
full directory). An entry it refuses alone (a 400 or 413) is skipped and the rest still copy. A store
that cannot be used now fails the read or write that started the seed, as an outage, and the next
touch in the same process seeds again, so a run never reads a stream half copied as a first run. Any
other failure (another refusal, a local file that cannot be read) is logged, leaves no marker, and
lets the read or write go on; the next process's seed copies what is still missing and marks the
stream, whatever the broker was written in between. A `PUT` of a stamp the listener already holds
rewrites it, so the copy is idempotent. It never deletes or changes a local envelope, so a rollback to the file store finds the history as it was at the seed. A profile
worker has no local store, so nothing is seeded there. The known limit: the copied envelopes are as
trustworthy as today's file store, which the agent can write; the seed is not attested (the ring envelopes; the state and report seed records need the [seed grant](#seed-grant)).

The store is written as 0755 directories and 0644 files whatever the writer's umask, and a `finish`
run as root, which is what a hand-run over `kubectl exec` is, gives each directory and file it
creates to the owner of the nearest directory that already existed. Mode alone would not do: the
tick and every session run as uid 1000, which can read a root-owned directory but cannot write the
next run into it. The residual is a store a root run wrote before this handover existed, or one
under a root-owned ancestor; the next run's warning names the path and both uids, and only an
operator restoring ownership clears it.

### Seed grant

The listener takes a seed only with the operator's grant for its exact bytes (#11097). A seed `PUT` that would write (no record stored yet under `state-seed` or `report-seed`) needs a grant for that stream. The grant must be unexpired and must name sha256 of the body for that record. Otherwise the listener answers 409 `seed-ungranted` and writes nothing, on every stream. A retry of bytes already stored is answered as before, 204 with nothing written, and needs no grant. A run's own records need none either. Once one of the stream's scheduled runs has completed, the 409 `seed-superseded` above comes first.

The grant is the Secret `<agent>-report-seed-grant`, which the operator writes. Its key is the stream and its value is one JSON object:
`{"stream": "<stream>", "nonce": "<8 to 32 lowercase letters and digits>", "not_after": <unix seconds>, "records": {"state-seed": "<sha256>", "report-seed": "<sha256>"}}`.
It's mounted read-only, and optional, into the gateway's `agent-api-auth` container alone, at the fixed path `/var/run/secrets/kubeagents/report-seed-grant`. No environment variable moves that path, since the PlatformAgent's `spec.deployment.env` reaches that container. The listener reads at most 4 KiB of the grant and allows nothing for a grant that is absent, malformed, for another stream, past `not_after`, or with a `not_after` more than an hour and five minutes ahead. Single use comes from write-once and the one-hour expiry; no consumed marker is kept.

A person asks for a grant by setting `kubeagents.x-k8s.io/report-seed-request: upgrade-retrospective@<nonce>` on the PlatformAgent, with a new nonce of 8 to 32 lowercase letters and digits for each request. A malformed value, including a stream that isn't a store id (up to 63 lowercase letters, digits and inner hyphens), is refused (`RequestInvalid`) and records no nonce. While a Secret at the grant's name isn't this PlatformAgent's, every request waits and the condition says so (`ObjectNotOwned`). The operator records the nonce it handled in `status.reportSeedHandledNonce` and ignores a request that repeats it. It then clones the shell sandbox's data claim (a CSI volume clone, `<agent>-report-seed-clone`, the source's class and size) and runs a one-shot pod on the clone. The scheduler places the pod: it isn't pinned to the sandbox's node, where a full node would refuse it outright. It's held to the zone of the sandbox's node, where the source disk is attached and so where a zonal clone is made, by the well-known `topology.kubernetes.io/zone` label (a CSI driver's own topology keys, which Autopilot refuses in a pod, are never copied), and takes the sandbox's node selector, tolerations and runtime class. A sandbox on a node that no longer exists is refused. The pod:

- mounts only the clone's `upgrade-retrospective` directory, read-only;
- runs the sandbox's own image, pinned by digest, and the script inside it, `upgrade_retrospective.py --export-digests /dev/termination-log`, which writes its line to the termination log the operator reads;
- has no service account token, a deny-all NetworkPolicy, a non-root user, a read-only root, no capabilities, resource limits and a two-minute deadline.

The script prints one line: the sha256 of the two records `--export-state` would write from those files, and the size@mtime of the ledger, guards and newest full report. The operator accepts only that exact line. It reads only the pod it created, after checking its spec, and writes the digests into the grant, valid until an hour after the hash pod finished, and puts the digests, sizes and mtimes on the `ReportSeedGranted` condition. That's what the person checks before running the export (`upgrade-retrospective.md`, §3.6). A missing claim, a claim that can't be cloned (not Bound, no StorageClass, an in-tree provisioner, or a class that retains volumes, which would leave the copy behind), no running sandbox replica, a sandbox image with no digest, another stream, or a StatefulSet, pod, NetworkPolicy or Secret this PlatformAgent doesn't control is refused on the condition with no grant. So is a hash pod that fails, doesn't start within ten minutes (the clone is provisioned and bound, and a node may be added, before it starts), or prints anything but the line; a clone or hash pod the API server won't create (a quota, an admission policy), since a retry would clone the claim again; an earlier clone still deleting after ten minutes; and a clone that isn't the one the operator created, or isn't bound. The clone is a full copy of the sandbox's data, so it exists only while a request is hashed: the operator deletes it after the pod on every outcome and on every pass with no request pending, deletes one it has no record of rather than mounting it, and garbage collection deletes it with the PlatformAgent. The operator needs no RBAC beyond what it has: pods, PersistentVolumeClaims, Secrets and NetworkPolicies in its namespaces, and reads of StorageClasses.

The annotation is the person's. The agent's Kubernetes service account only reads the PlatformAgent. On an install that grants the agent's Google service account a Kubernetes write role (the installer's warned `custom` roles: `roles/container.developer`, `admin` or `clusterAdmin`), the agent can set it too, as it can already write the namespace's other objects.

## 4. `finish`'s own memory

A scheduled `finish` with a collector manifest also leaves a second, smaller memory outside the
store: `/opt/data/scratch/last_scheduled_digest_<audit-id>.json`, the digest of its manifest with
the `finished_at` of the envelope it stored, which the next scheduled run's `precheck` reads
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.7). `finish` hands
the recorder that envelope itself, so a run whose store write failed leaves no record rather than
one naming the earlier envelope the store still holds. It is checked only
by its `audit` and that `finished_at` against the store's newest envelope; losing it costs one
full run (`first-run`), and nothing rebuilds it from the store.

On profile work that scratch is emptied after every task, so the digest record and patch_readiness's
per-project served order (`upgrade-readiness-state/<project>/last-run.json` under scratch) would be
lost between runs (#7466). A scheduled profile run's `finish` therefore also writes them as its own
state record, `state-<task>` (the run records of §3), a JSON object with `version` `carry-1` and the
pieces under `carry`: the digest record as it left it in scratch, or none when it removed it, and
each project's served order, the projects this run served over those of the current record, less
any project not served for 60 days. Only a published scheduled run of the stream writes one, once:
a `finish` again in the same task finds its own record current and writes nothing. A canary is a
shadow run and keeps no carry, and the upgrade retrospective's streams never do: their state
records are the retrospective's own ledger and guards. The next run's `start` reads the current record back into the same scratch files,
leaving any file the task already has, and keeps what it read for its own `finish`, which merges
over that rather than reading the store after it has published, so `precheck` and patch_readiness read scratch as they do in
the shell. A stream with no carry record, or one of another version, is a first run, as every
profile run was before; so is a store that can't answer at `start`, unlike the ledger's lost memory
(§3), because losing the carry costs one full run and hides nothing. At `finish`, a store that can't
answer saves no carry, so the record before stays current rather than one that dropped the
projects this run didn't serve. The shell keeps its scratch, which persists, and writes
no carry.

The in-flight note is not carried. In the shell it keeps two runs of a stream apart. On profile work,
two scheduled runs of one stream can't overlap: an AgentSchedule runs with `ConcurrencyPolicy`
`Forbid`, and only that schedule's builtin trigger lets a profile task write the stream. A shell run
and a profile run of the same stream are not kept apart. That costs at most a duplicate report, and
it ends when the shell's Hermes cron runs retire (#5625).

The previous run's memory is the `latest.json` in this run's repository directory, trusted when its
`issue_number` is the open ledger `find_existing_issue` just returned and its `repo` is this run's.
The path already selects the repository; the envelope's own `repo` is checked as well, so a file
moved or copied between directories is not trusted for a ledger it was not written for.

Those two say the record is about this ledger, not that it is the latest word on it. Anything that
rewrites the ledger without writing this store leaves a record that passes both: a `finish` from an
image that predates the store, during a revert or a mixed rollout, or the other pod's copy after the
shell sandbox is toggled (§3). Joined against it, the delta would re-announce what that window added
and resolved, and a clean run could close over findings only the window reported. So the record is
also checked against the ledger itself: `find_existing_issue` lists the open issue with its body (or,
when the label list omits the issue that this store names, reads that issue directly), and
the record is trusted only when that body's hidden block names the same ids as the stored
`ledger_body`'s. When the issue was read directly and `latest.json` named it, the store chose the
issue, so the issue-number check passes by construction, and only the hidden-block check guards the
memory. The block rather than the whole body, because it is what every join reads and it
survives the newline and prose edits GitHub or a person can make around it. The listed body is a
check on the store, never a memory in its place: a mismatch, or a listing that returned no body, is
a lost memory, and the store is not re-seeded from the issue. One consequence is deliberate: a
public edit that changes the block's id set makes the memory lost. That fails safe — no delta claim,
and a clean run holds the ledger open rather than closing it — and it lasts, because a held-open
clean run stores `issue_number: null` (it names the open ledger only in `open_issue_number`, which
this check does not read), until a findings run rewrites the body. While it lasts, a
clean run's comment gives the lost-record way out — a findings run or a maintainer, since coverage
may be complete and better coverage does not close it — and its heading says the store lost its
record unless a coverage gap stands beside it. With a manifest, the run answers a standing
`/remediate` the same way, except on a target the collector flags or holds, a posture withheld for
want of a declared-intent search, or one a declaration covers, which get their deferral or refusal
instead.

The identity scheme is not a trust condition. The stored body carries its own `audit-id-scheme`
stamp, and the readers that join against it re-spell a previous scheme's rows exactly as they did
when the body came from GitHub, so a scheme bump costs what it always cost.

`finish` parses the previous ids and titles out of the stored `ledger_body` with the same readers it
used on a fetched body, so every join — delta, held set, carried held rows, the clean-close hold —
is unchanged. Titles are also read from the stored document the body renders (`ledger_document`
where the body was carried, `document` otherwise), which names findings the body budget cut. The
issue body is not a fallback for a store that exists, because two memories with a precedence rule
is how a divergence becomes undetectable.

`start` joins against the same memory for the `carried` list it hands the model, seed included.

`finish` also reads that stored document (`ledger_document` where the body was carried, `document`
otherwise, or the newest `runs/` ring envelope with a findings document when a held-open
`latest.json` carries no `ledger_document`) one time before the dry-run split, to keep the previous
wording of a finding whose evidence did not change
([`fleet-audit-collector-manifest.md`](fleet-audit-collector-manifest.md) §3.2). That read checks
only the envelope's `repo` and `id_scheme`, not the issue. The issue checks above keep the delta
correct, and the carry counts no ids: it copies words only to a finding with the same id, evidence
and severity. A dry run does not ask the forge for the open issue, and the preview must show the
same words as the real run. A missing or unreadable store keeps the model's words.

The issue body is used as the memory once, where the store has never held this ledger (every run
still reads it, but only for the check above): no directory for the stream
and repository at all, as on the first run after an upgrade that introduces the store or after the
volume is replaced, or a directory that holds only marked envelopes from runs that could not reach
the repository (§2). That run would otherwise have no previous ids, so the guard that refuses to
close over findings the document does not account for would have nothing to check, and an empty
document would close the ledger and its pull requests. The body's hidden block is the id set the
last run published, so it stands in for the store this once; the run writes the store, and every
later run reads that. The seed is the body `find_existing_issue` already listed, so it has no failure
point of its own; `gh issue view` fetches it only when the listing brought no body. A memory seeded
from the ledger has no scheduled baseline (`scheduled_published_ids`), so the first scheduled run
that reads it speaks once.

When no ledger is open, the run is first and everything present is new. When a ledger is open but
its `latest.json` is missing, unreadable, written for another issue, or names a different id set from the ledger's
block, or the listing returned no body to check it against — or there is no store and
the body has no readable block or cannot be fetched — the memory is **lost**, unknowable rather than
empty:

- The run publishes with no delta claim: `new: 0`, `resolved: 0`, the delta comment skipped, and a
  log line saying the previous run's findings are unknowable.
- The body is rewritten. Freezing it until a run could read its memory would freeze it for good,
  since only a run that writes the body restores the store. Ids held on the lost body are no longer
  carried; with a manifest their pull requests stay protected by the still-flagged set.
- A clean run never closes the ledger and retires no pull request, the compliance shield's close (a fix a declaration forbids) aside. It files a lost-memory coverage gap, stays open, and reports partial:
  the collector's gap while it still flags something the document does not carry, and otherwise the
  gap saying nothing shows whether the ledger's findings were fixed. A manifest covers only the
  collector's checks, and without one there is nothing, while an empty document would close the
  ledger and the pull requests of findings no collector looks at.
- A run with neither a memory nor a manifest answers no `/remediate`; the next run with a memory
  answers them.

A lost memory therefore never puts a wrong count in a public issue. The delta annotation costs one
cycle when that run writes the body, which a findings run does. A clean run held open writes nothing
to it, so the memory stays lost, and each such run files the gap again, until a findings run
rewrites the body or a human who has checked the findings closes the ledger; the gap names both
ways out. The held rows cost more: a findings run rewrites the body
without them, so the next run's memory has no marker id to hold and they are not rendered again.
While the collector flags them they stay on each run's JSON line as `unpublished_candidates`, and
their pull requests stay open; what is lost for good is their row on the ledger. A seeded run keeps
them, since it holds the body's marker ids as any other memory does.

The hidden block stays in every ledger body. It was never only `finish`'s round-trip state: the
bench verifiers grade audit evals by parsing ids out of the published body, and it is the one way a
human or an external tool recovers a run's id set with no pod access. The identical block in
remediation pull request bodies keeps both its write and its read, because reconciliation has to
work from the live pull request list, which humans change between runs.

### Shadow streams

A shadow run (`start` and `finish` with `--store-only`, #5623) is a canary beside the job it may
replace. It writes its report to the store and nothing else: no ledger, no forge or git write, no
remediation and no chat. Its envelopes go to a stream of their own, so two runs of one audit never
move each other's baseline: the triggering schedule's name when the worker exports it
(`PROFILE_TRIGGER_STREAM`), or `<audit>-shadow` for a run started by hand. They are stored under the
install's own store key, which is the one key the broker lets a profile write to, and the stream is
the trigger's stream, as the broker also requires. A shadow envelope carries `shadow: true`, the
stream, and `shadow_summary`, the summary a live run would have posted. The store is a shadow run's
only output, so a write that fails fails the run.

### Report-only runs

A live fleet-audit built-in row carries `report_only=true` (#11071; the operator sets it, and never on a
canary). Its run is live on the audit's own stream, not a shadow one, but writes only the store: `start`
records the no-forge decision a shadow run does (no forge probe or clone), and `finish` stores the
envelope under the install's store key, as a shadow run's, with `silent_ok` computed as for any
scheduled run. No ledger, label, pull request or remediation. The JSON lines of `start` and `finish`
carry `report_only: true`. A shadow run wins when both are set.

## 5. Liveness

Whether a run is in flight comes from the lease `start` takes — the in-flight note
`/opt/data/scratch/inflight_<audit-id>.json` — not from a file in the store. `report_status.py`
reads it with the lease's own TTL (`INFLIGHT_TTL_SECONDS`, copied into `report_status.py` as
`INFLIGHT_TTL_S` and pinned equal by a test) and reports each stream, across all its repositories,
as `never` (no lease and no stored run), `completed`, `failed` (a stored run whose top-level
`outcome` is `failed`: a helper that stored a failure instead of a report, whose counts project as
null; an envelope with no `outcome`, as every fleet-audit run writes, is a report), `running`,
`died` (a lease older than the TTL that never finished), or `error` (a store file that would not parse, a scratch directory or note
that could not be read, or a repository directory spelled in a case no reader opens). The lease is
read first, so an unreadable store file does not hide a run that holds, or died on, the stream; the
error rides beside it. One repository's failed run fails the stream unless a good run in another
repository is newer. A ring whose `latest.json` was deleted is `completed` (or `failed`), projected from its
newest entry with `latest_missing`. A note that exists but cannot be parsed is a `start` that has
claimed the lease and not yet written it, and counts from its mtime. A first run in flight is
`running` before its store directory exists.

The lease is the stream's, on one pod's scratch directory, and a profile worker's scratch is its
own. So the store also keeps a run-start record per run (§2, #6812), which says when the newest run
of a stream started and never reached `finish`, whatever stopped it: a stop, an OOM, its deadline,
or a lost pod. `start` writes it as soon as it knows the repository the run publishes to, through
the same store client (the file store, or the broker's run route, §3). The run id is the profile
worker's task id, read from its own task credential, so no other run shares it. In the shell, where
no credential names a task, `start` makes a random `local-<hex>` id and keeps it in the in-flight
note for `finish`, unless the run is a cron run (below). A Hermes-scheduled run in the shell has a per-run name, the `<job>_<execution>`
of its working directory `<home>/cron/runs/<name>`, which `session-command.sh` exports as
`HERMES_CRON_RUN`. Its run id is `cron-` and the first 16 hex digits of that name's SHA-256, taken
from `HERMES_CRON_RUN` when set, else from the cwd, and `start` and `finish` each compute it, never
reading it from the note. Only a run started by hand in the shell gets a `local-<hex>` id.
`start` sets `scheduled` by itself, so no prompt has to remember a flag: a run is scheduled
when it is a Hermes cron run (`HERMES_CRON_RUN` is set, or the cwd lies under
`<home>/cron/runs/<name>`, the detection the run id uses), or a profile task whose task credential
carries a builtin schedule's trigger (`origin: builtin`, named `schedule/<name>`). The broker
verifies that credential on the record's write and admits a profile task's record only under the
builtin schedule of its stream. `start --scheduled` is still taken as an override, and any other
run, one started by hand in the shell, is recorded as not scheduled. `finish` reads its own run's record by run id, and only after a publish
rewrites it with `done_at` and `outcome` (the stored envelope's `status`, or `unstored`), keeping
`started_at`. A `precheck` that closes the run does the same. A `finish` that raised, or a
`--dry-run`, marks nothing, and a run with no record writes no done mark. A stream's first run on a
repository has no store yet and so no record, because a record never creates a store. A refused or
failed record write is one line on stderr and never fails the run.

Readers take the newest record by `received_at`, then run id, never by the writer's `started_at`,
ignoring any without a run id that matches its name and a `started_at`. A record written before
`received_at` existed has none and sorts below every record that has one, by its `started_at`. The
file store sets `received_at` itself as it writes, the same way. When it has no `done_at`, `report_status.py` sets the
repository's `unfinished_run` (`note: "the last run did not finish"`, `run_id`, `started_at`,
`scheduled`) beside its `latest`. `report_query.py streams` carries it on the row, and `show` beside
the envelope for the newest run. The report itself is never changed, and a finished run adds
nothing. A late `finish` of an older profile task, or of an older cron run in the shell, marks
that run's record alone, so a newer run that never finished still reads as unfinished. Only a shell
run started by hand takes its run id from the stream's note, which is the known limit
`release_in_flight` names: such a run that outlived its lease after a later `start` replaced the
note reads the later run's id.

## 6. Readers

**The agent.** The Planning Agent has no file tools; a question about an audit is delegated to the
platform specialist, which runs in the same shell `finish` does. The `fleet-audit-reports` skill
answers from the store through `report_query.py`, whose agent-facing subcommands (`streams`, `show`,
`findings`, `finding`, `checks`, `diff`, `runs`) each return one small JSON object. `streams` returns a row per
stream and repository; the others take `--repo`, which may be omitted when the stream has published
to exactly one. An owner directory that cannot be listed makes every per-stream answer the unreadable
one `streams` gives, not "no record". Every answer is bounded and
the full document is opt-in: `show` omits `document` so the cheap call stays cheap, and `finding`
returns one finding's prose. `checks` reaches `scope.clusters[].checks_run[]`, which a finding-heavy
ledger drops from its body with a notice pointing at the stored report. The reader is its own skill
because skill selection runs off the description, and `fleet-audit`'s describes publishing; a
question about a past run should not pull the publish procedure into context.

A `STORE_LEDGER` envelope is read like any other. `streams` rows show its `status` and no PR URL;
`show` carries the PR URLs (`prs_opened`, `prs_still_open`, `prs_closed`); the status view lists
only the PRs opened. The agent gives those links where it would give the ledger URL.

**The operator.** `make fleet-audit-view` streams `report_status.py` into the pod on stdin
(`kubectl exec -i … -- python3 -`), so it works against an image built before the script was, and
renders one row per stream and repository, labelled with the repository only when a stream has more
than one. A row taken from the ring carries the `UNRECORDED` flag, and a stream-level error (the
lease, a stray directory, a sibling repository) is shown on every row of that stream. `STALE` is
the stream's too, from its newest run across every repository: nothing prunes a repository's
directory, so one the stream stopped publishing to keeps its last row, unflagged, until an operator
deletes `<audit-id>/<owner>/<name>/` from the store. `report_status.py` therefore imports nothing outside the standard
library and references no `__file__`; `report_query.py` imports its reading helpers so the two do
not grow two parsers of the same files.

A shadow run's stream (#5623) holds a canary's results, not a live audit's. `report_status.project`
leaves it out and counts it as `shadow_hidden`, so the board snapshot and the status view never show
it, and `report_query.py` leaves it out of `streams` and refuses a question about one of its runs,
unless `--include-shadow` asks for it. That flag is for the canary's comparison and its eval, never
for an answer to a person. A stream is a shadow run's when its newest envelope carries `shadow: true`,
which is enough because a shadow run never writes to a live audit's stream. The broker's raw routes
don't filter; a reader that goes around these two must check the key itself.

`report_query.py compare` is that comparison, and `--help` does not list it. It reads one canary run,
found by its task: the ring entry whose writer sidecar names `builtin-schedule:<stream>:<task>` and
holds the digest of the entry's bytes. A shadow run records no run start, so a canary that died before
`finish` leaves `latest` on an older run, and only the task tells the two apart. The canary run is
paired with the live stream's run nearest it in time, start against start (finish against finish
where the canary records no start), within `--window-hours`, or with the run `--against-run` names.
A finding one run holds and the other lacks is grouped by why, using the writer's own rules
(`published_id`, `unread_target_reason`). The other run may have withheld it pending a
declared-intent search, declared it intended, found the check inapplicable on that cluster, skipped
or not listed a cluster this run audited, or not run the check there. Only `missed` remains, where by
the writer's rules the other run checked that target and found nothing. Coverage no finding shows (a
cluster or check one run covered and the other didn't) is listed per run. A slot whose task wrote no
entry is reported as a died run. `scripts/dev/audit_canary_compare.py` runs the comparison for each of a canary
AgentSchedule's `recentRuns` and gives each slot a verdict.

## 7. Rejected alternatives

- **A ConfigMap.** Findings documents at 60,000-character scale, times every stream, times history,
  are the wrong side of etcd's 1 MiB object cap.
- **A SQLite ring beside the agent's own databases.** The unit is one whole document per run, read
  with a query script, not rows anything joins; a second database on the volume buys only a new
  corruption class.
- **Committing reports into the GitOps repository.** Durable and diffable, but it writes machine
  telemetry into the user's repository, a commit per stream per day, and a network read is what the
  store exists to remove.
- **Keeping the ledger read-back as a fallback.** Rejected in §4; the one read left seeds a store
  that has never existed and is never consulted beside one. The body `find_existing_issue` lists
  only vouches for a store, by its id block, and never replaces one.
- **Removing the hidden block from bodies.** Breaks the bench verifiers and every external consumer
  of the published interface; only its read-back was worth retiring.
- **Giving the Planning Agent file tools** to skip a delegation hop. It would turn the one profile
  with no infrastructure access into one with filesystem access, for latency on a question that is
  already asynchronous.
