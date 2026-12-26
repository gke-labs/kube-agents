# Recorded API responses, one file per collaboration verb

`test_providers_contract.py` runs every forge in `providers.AVAILABLE` against
the same assertions, and it needs each forge to supply what its API actually
answers. That is what these are: test input, kept beside the tests under
`testdata/providers/<forge name>/` rather than inside the package the images
ship. A forge with no directory here fails the harness by name rather than
being skipped, because a contract test that silently covers one forge is the
failure mode the harness exists to prevent.

## Shape

Each file is one JSON object:

```json
{
  "payload": { "repository": "...", "...": "..." },
  "responses": [{ "...": "..." }]
}
```

`payload` is the request the broker would receive on `POST /v1/vcs/<verb>`.
`responses` are the API answers, in the order the forge asks for them — one
entry per request, so the count is however many requests the verb makes:
`issue-view` fetches the issue and then its comments and has two,
`proposal-view` fetches the pull request, its issue comments, its review
comments and its reviews and has four. The harness raises on any call the file
does not cover, so an implementation that grew one more request fails rather
than quietly reading `None`. One file differs: `branch-proposals.json` has no
entry for the read of the repository that github.com alone makes (see its
entry below).

## Provenance

Recorded against `api.github.com` from a real repository, then edited three
ways and never regenerated wholesale:

- **Trimmed.** GitHub answers a pull request with roughly 80 fields; what is
  left is what the translation reads plus enough neighbours that a field the
  translation should _not_ be reading is present to be gotten wrong. Trimming
  to exactly the fields used would make the harness unable to catch a
  translation that reached for the wrong one.
- **Redacted.** Every login, avatar URL, node ID, repository name and
  organisation name is replaced. No token, installation ID or `Authorization`
  header was recorded at any point — the recording sat below the transport.
- **Composed.** `proposal-list.json` carries three proposals in the three
  states the contract asserts (open, merged, closed-and-draft) and
  `issue-list.json` carries an issue-shaped pull request — GitHub returns both
  from `/issues` — so the filtering has something to filter. Those are
  arrangements of real responses, not invented ones. The open pull request
  carries a `merge_commit_sha`, as GitHub sends for its test merge, so the
  translation has to leave it out until a merge.

- **Refusals are recorded too.** A response of the form
  `{"__status__": 404, "__detail__": "..."}` is what the transport would have
  raised for that call; the harness raises it. `label-ensure.json` uses one, because
  the verb's logic is a read that 404s followed by a create.
- **The sweep's readings.** `proposal-list-by-author.json` and
  `proposal-tally.json` are search answers, one item in each state;
  `proposal-reviews.json` carries a bodiless approval and a pending review the
  forge drops; `proposal-closer.json` closes, reopens and closes again, so the
  last close decides. `proposal-commits.json` carries one commit linked to an
  App and one the install made under an address GitHub links to nobody.
- **The batch listing.** `batch-list.json` is keyed by shape, each with the
  `query` the forge is handed and the one response it reads. Not recorded
  anew: the rows are the ones in `issue-list.json`, `proposal-list.json` and
  `proposal-commits.json`, in the order the forge asks for them.
- **Three endpoints for one conversation.** `proposal-view.json` carries the
  conversation, the inline review comments and the review summaries as three
  responses, in the order the translation asks for them, with one empty-bodied
  approval among the reviews so the filter has something to drop.
- **The proposals of a branch.** `branch-proposals.json` carries the list that
  `branch_proposals` asks for one branch. The list is composed: a closed pull
  request of the branch that is not merged, and a merged pull request of
  another branch whose head is edited to this branch, so the read has a merged
  row to leave out. On github.com the read asks for the repository before the
  list. The file holds the list alone, and each test that replays it on
  github.com puts that answer in front.
- **The states of a proposal.** `proposal-armed-states/` carries what
  `proposal_armed_states` asks, one file for each call, each a bare answer with
  no `payload` and no `responses`: `pull.json` is a pull request with labels
  and no auto-merge request, `reviews-page-1.json` is its reviews, one
  approval, and `merge-queue.json` is the answer of the GraphQL endpoint to
  the merge-queue query, for a pull request that is not in the queue. They are
  in a subfolder because the tests replay each file at the top of this folder
  through the method of its name, on github.com and on a GitHub Enterprise
  Server host, and expect the same answer. On a GitHub Enterprise Server host
  this read raises: the read of the merge queue is not built there.
  `test_providers_github_forge_answers.py` loads the files of the subfolder by
  path.
- **Invented values in `branch-proposals.json` and in the subfolder.** Beside
  the redaction above, the numbers, titles, branch names, commit ids and times
  of these files are replaced with invented values.

## Changing them

Prefer re-recording over hand-editing when a translation changes, and keep the
three edits above. If a verb starts making a different number of calls, the
`responses` array is the file that has to say so; the harness will not infer
it.

These are not a mock of the forge. They are one recorded answer per verb, which
is enough to pin the shape the broker promises and deliberately not enough to
stand in for the real thing — `test_vcs_broker.py` exercises the broker's own
plumbing against a local repository instead.
