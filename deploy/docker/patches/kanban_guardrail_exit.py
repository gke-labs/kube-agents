"""Keep a kanban worker on the board when its turn ends without a terminal call.

The contract and the hole
-------------------------
A dispatcher-spawned worker must finish with ``kanban_complete`` or
``kanban_block``. Upstream Hermes already knows this and guards it: at the end
of ``run_conversation``'s *no-tool-calls* branch it calls
``build_kanban_stop_nudge`` and, if the worker is about to exit without a
terminal call, appends a synthetic user turn and continues the loop
(``agent/turn_stop_gates.py``, the kanban stop gate of the text-response
phase; ``agent/conversation_loop.py`` before the v2026.9.14 split).

That guard sits in one branch of one loop. Every other way out of the loop is a
bare ``break`` several hundred lines earlier, and each one jumps straight over
it. The worker then exits ``rc=0`` having never touched the board, and the
dispatcher's reaper stamps a ``protocol_violation`` after the fact — a failure
with no explanation in it, because by the time it is detected the reason is
gone.

What that cost us on 2026-08-07
-------------------------------
Card ``t_d3efabef`` ("Evaluate Config Connector Setup Patterns") burned four
runs and 38 minutes producing nothing. Every run ended the same way::

    ⚠️ Tool guardrail halted web_search: loop_web_search_cap

``ToolCallGuardrailController._check_loop_cap`` blocks the 51st ``web_search`` of
a turn, ``_guardrail_block_result`` records the decision on the agent, and
``turn_tool_round.py`` ends the turn from the tool round. ``failed`` stays
``False``. The model never sees the block result, never gets another turn, and
never learns that it is one sentence away from a clean completion — it had 173
successful searches in hand.

The aggravating half is that the 50-search cap is documented as *per turn* and
resets in ``reset_for_turn``, but a non-goal-mode kanban worker is a single
``run_conversation`` for the whole card. For those workers the per-turn cap is
really a per-card research budget, and a genuine research card blows through it.
That part is addressed in ``agents/platform/config.yaml``; this module addresses
the exit path, which is the defect. Raising the cap alone would only move when
the bug fires.

The two fixes here
------------------
1. **Make the halt kanban-aware** (``guardrail_halt_nudge``). At the halt site
   the decision is visible and ``messages`` is still live and mutable, which is
   what makes it the only workable seam. Reuse upstream's own nudge helper — it
   is already bounded at two attempts and already returns ``None`` for
   non-workers, so non-kanban sessions are untouched by construction — and add
   the one thing the stock text does not say: the tool is gone for this run,
   stop trying to use it.

   The caller must clear ``agent._tool_guardrail_halt_decision`` before
   continuing. ``ToolCallGuardrailController.reset_for_turn`` clears it once per
   *turn*, not per iteration, so leaving it set makes the next iteration
   re-enter the halt branch and break anyway.

   The halt is re-armable and the search counter is still at the cap, so a model
   that ignores the instruction and searches again will re-halt and spend
   another nudge. Two nudges bounds that at three halts per run, after which
   today's behaviour resumes. Do **not** paper over it by resetting
   ``_turn_web_search_count`` — that hands out another 50 searches.

2. **Backstop every other exit** (``should_record_missing_terminal`` /
   ``record_missing_terminal_call``). ``finalize_turn`` is the single funnel
   every ``break`` passes through, so one check there covers the halt path and
   the six siblings that leak identically: ``all_retries_exhausted_no_response``,
   ``partial_stream_recovery``, ``fallback_prior_turn_content``,
   ``empty_response_exhausted``, ``local_processing_error`` and
   ``error_near_max_iterations``. Even the guarded ``text_response`` path leaks
   once its two nudges are spent. All of them leave ``failed=False`` with a
   non-``text_response`` exit reason and no board write.

   This converts an unexplained ``protocol_violation`` into a counted
   ``timed_out`` that names the exit reason in its payload, using the same
   ``_record_task_failure`` call the iteration-budget path directly above it
   already uses.

Four exclusions matter, and all of them are load-bearing:

* **``delegate_task`` children.** A child agent runs ``run_conversation`` *in the
  parent's own process*, so it reaches ``finalize_turn`` with the parent's
  ``HERMES_KANBAN_TASK`` still in the environment and no card of its own. Upstream
  treats that as the defining case: ``tools/kanban_tools.py``'s
  ``_reject_delegated_child_mutation`` refuses every board mutation from a child
  precisely because "stale or inherited ``HERMES_KANBAN_*`` env vars are not proof
  of dispatcher ownership", and both of upstream's own kanban gates open with the
  same short-circuit. Without it, a parent that delegates twice charges its own
  card two ``timed_out`` failures and has its claim released underneath it — mid
  run, while it is still working — and then completes a card it no longer holds.

* **Goal mode.** ``_run_kanban_goal_loop_q`` calls ``run_conversation`` once per
  turn, so ``finalize_turn`` runs many times for one card and intermediate turns
  legitimately end without a terminal call. The goal loop has its own bounded
  turn budget and its own ``block_fn``. Recording a failure on turn 1 of N would
  release the claim and close the run underneath it.

* **Cron runs.** ``cronjob(action='run')`` executes the job in-process inside the
  dispatching worker, and ``tools/cron_run_scope.py`` deliberately leaves
  ``HERMES_KANBAN_TASK`` pointing at the dispatcher's card for the duration —
  ``heartbeat_current_worker_from_env`` reads it on every kanban call to keep a
  15-minute claim alive across a 20-minute audit. So the env var this backstop
  keys off names a card the cron run is explicitly *barred* from terminating
  (upstream's ``_default_task_id`` returns ``None`` inside a run, and
  ``cron_ownership_violation`` rejects it by name). Its not having called a
  terminal tool is the design, not a leak. Record it and the dispatcher — still
  blocked on the run — has its claim released and a ``timed_out`` charged to its
  failure budget by its own child.

* **The task's own status and run.** The board is the authority: if the card is
  no longer ``running`` under this worker's run (``HERMES_KANBAN_RUN_ID``), a
  terminal tool already moved it and there is nothing to record.

  The run matters as much as the status. Nothing stops a worker after its own
  ``kanban_block`` succeeds: the model reads the result and carries on until it
  ends a turn in text, and ``block_task`` clears ``worker_pid`` without
  signalling the process. A ``dependency`` block goes to ``todo`` and back to
  ``ready`` within seconds, so by the time that worker reaches this backstop
  the card is ``running`` again under a *new* worker's run. A status-only check
  then charged the ``timed_out`` to the new run — ``_end_run`` closes whatever
  run is current — and the new worker's ``kanban_complete``, carrying a
  finished result, was refused with this module's own error text echoed back.
  Two of those trip the breaker. PR smoke tests from 2026-09-23 to 2026-10-08
  showed it on 52 cards (``t_5c64b295``, ``t_a256eb14``, ``t_46c49c08``…), and
  in all but one the charge came from a worker that had already blocked.

  It is also the *only* authority consulted, and that is deliberate. This check
  used to be preceded by ``agent.kanban_stop.session_called_kanban_terminal``,
  which asks the transcript instead of the board — and gets it wrong in both
  directions. Compaction can drop a terminal tool call out of ``messages``
  (false leak, harmless: the board check catches it). Worse, a terminal call
  that was *rejected* still lands in the transcript as a tool message named
  ``kanban_complete`` (``agent/tool_dispatch_helpers.py``), and that function
  matches on the name alone. ``tools/kanban_result_required.py`` rejects a
  completion with an empty ``result``, so one refused call made the transcript
  claim the card was terminated for the rest of the run — silencing this
  backstop, upstream's stop guard, and the halt nudge in one move, and leaving
  the card ``running`` on a worker that has exited rc=0. The dispatcher then
  charges it a ``protocol_violation`` naming none of that.

  Dropping the transcript check costs one SQLite read on an exit path that is
  already exceptional, and the board cannot be wrong about its own rows.

The third fix: a 429 storm (2026-09-03)
--------------------------------------
When the shared Gemini quota saturates, the worker's model call raises a 429
through LiteLLM. The loop retries ``api_max_retries`` times, gives up, and
``run_conversation`` returns ``failed=True, failure_reason="rate_limit"``;
``cli.py`` then exits with ``KANBAN_RATE_LIMIT_EXIT_CODE`` (75) so the
dispatcher's reaper can release the card back to ``ready`` without counting a
failure. The card itself is left ``running`` with an open run and *nothing on
the board says why the worker left*. Whatever the reaper then makes of the exit
(the storm recorded ``crashed``, three times, and a hard block), the card ends
with no reason a front-end can read, and the delegating agent reports the
delegation's status as its answer.

``record_rate_limit_block`` is the worker closing its own card before it exits:
``block_task(kind="transient", reason=<provider error text>)`` under the same
``expected_run_id`` the ``kanban_block`` tool uses. ``transient`` is the kind
upstream reserves for "this might clear on its own"; it lands the card in
``blocked`` with the 429 text as the reason and the run closed ``blocked``.
Like every truly-blocked kind it also counts in upstream's unblock-loop
breaker: ``unblock_task`` keeps ``block_kind``, so a card blocked ``transient``
once, unblocked, and blocked ``transient`` again (a worker re-run into the same
or the next storm) reaches ``BLOCK_RECURRENCE_LIMIT`` (2) and lands in
``triage`` with a ``block_loop_detected`` event instead of ``blocked``. That is
the breaker doing its job on a card the quota has refused twice, and the
``kanban_block`` tool would route it the same way; the reason text still names
the 429 either way. It runs from two sites, because the loop has two ways of
leaving on a rate limit:

* the single-query exits (``block_rate_limited_worker``), for the
  ``failed=True`` return the code shows a 429 taking. Two anchors in two
  files, because the worker has two single-query paths: the fully-quiet ``-Q``
  path goal-mode workers take ends in the exit-code block of ``cli.py``'s
  ``_run_quiet_single_query`` (the one that maps ``rate_limit`` to exit 75),
  while the non-quiet ``chat -q`` path every normal worker takes renders its
  turn through ``_chat_render_turn`` in ``hermes_cli/cli_chat_turn_mixin.py``
  and, unpatched, returns with exit 0, never reaching that block. The live run on
  2026-09-12 showed the second is the storm's path, so the block also sits in
  ``_chat_render_turn``, ahead of the response panel, where the failed result
  is last in hand. And
* the ``finalize_turn`` backstop above, for a retry loop that ends with no
  response at all (``all_retries_exhausted_no_response``): there the loop's
  error handler has stashed its last classified failure on the agent
  (``_kube_last_api_failure``), and when that failure was a rate limit the
  backstop blocks instead of charging a ``timed_out``.

Both sites share the exclusions above and the board check: only a card still
``running`` is blocked, so whichever site runs second finds nothing to do.
``billing`` is deliberately not treated the same way: a credit wall does not
clear on its own. On the ``-Q`` path it keeps the stock exit 75; on the chat
path it exits 1 (see the fourth fix). ``goal_mode`` is not blocked either:
the ``kanban_block`` tool refuses ``transient`` there and the goal loop owns
the card's lifecycle.

The fourth fix: a failed turn on the chat path exits 0 (2026-10-13)
-------------------------------------------------------------------
Card ``t_80ff98c9`` on ka-next-4, run 28. The worker's model call had been in
flight 628 seconds when the provider answered HTTP 401 (``mint used too
late``: the credential expired during the call). Hermes printed ``Non-retryable
client error (HTTP 401). Aborting.`` and ``run_conversation`` returned
``failed=True, failure_reason="auth"``. The worker then exited ``rc=0``, and the
reaper booked ``protocol_violation`` with nothing on the card or in chat about a
model error. Run 29 did the work.

The failed result never reaches ``finalize_turn``: a phase that ends the turn
with a result dict (``nonretryable_client_error_result``,
``max_retries_exhausted_result``, the content-policy and invalid-response exits,
and the rest) is returned straight out of ``run_conversation``. The only code
that sees it is the single-query site. The ``-Q`` path's exit-code block maps a
failed result to exit 1, and ``rate_limit``/``billing`` on a kanban worker to
75. The chat path never reaches that block and exits 0 for every failed turn.

``failed_turn_exit_code`` makes the chat path exit the way the quiet path
already does, with one divergence: ``billing`` exits 1, not 75. Exit 75 books
the run ``rate_limited``, which counts nothing and, once
``check_respawn_guard``'s five-minute cooldown has passed, respawns the card
with no limit. A credit wall would be retried every five minutes forever.
Today, on this path, the violation limit at least bounds it.

Before it exits, the worker records the failure itself
(``record_failed_turn``). An exit code alone is not enough, for two reasons.

* **The respawn guard.** ``check_respawn_guard`` refuses to respawn a card
  whose ``last_failure_error`` matches ``_RESPAWN_BLOCKER_RE`` (``auth…``,
  ``quota``, ``403``, ``billing``…). Nothing but a completion, an unblock or a
  reassign clears that column, so a charge carrying
  ``litellm.AuthenticationError`` parks the card in ``ready`` for good: no
  respawn, no ``gave_up``, one ``respawn_guarded`` event per dispatcher tick.
  So the charge carries ``FAILED_TURN_ERROR``, fixed text the pattern does not
  match, and the reason goes in a comment, written once the charge has
  landed so it never describes a run the board refused. A comment never
  reaches ``last_failure_error``, and the retry worker reads it under the
  card's comments.
* **The reaper's burst breaker.** ``_account_crashes`` trips a card on its
  first failure when three or more crashes in one sweep share an error
  fingerprint, and every exit-1 worker's text is ``pid N exited with code 1``.
  The 401 above came from a credential that expired while the shared LiteLLM
  stalled, which fails every in-flight worker together. Through the reaper,
  three or more of them would all give up on attempt 1. A charge the worker
  makes itself never enters that pass. The bound becomes ``max_retries`` per
  card instead (see ``FAILED_TURN_OUTCOME`` for what is booked and posted).

The charge is ``_record_task_failure`` with ``release_claim`` and ``end_run``,
as the backstop's ``timed_out`` uses, conditioned on this worker's run. The
card goes back to ``ready`` with the failure counted, or to ``blocked`` with
``gave_up`` at ``max_retries``. The worker then exits 1. With the card no
longer ``running`` the reaper skips it, so the code matters only when the
charge was refused (the card changed hands) or failed. In that case the reaper
books the exit as ``crashed``, through its usual path. ``rate_limit`` records
nothing and writes no comment. Its transient block already carries the text,
and it exits 75 like the quiet path.

Releasing the claim before the process exits has a cost, the same one the
backstop's ``timed_out`` charge has always had. After the turn,
``_finalize_single_query`` still waits for ``notify_on_complete`` background
processes, for up to ``terminal.oneshot_completion_wait_seconds`` (600s by
default). The card is back in ``ready`` during that wait, so a respawned
worker can run in the same workspace alongside the old process's background
children for up to that long. The old process also stops counting toward the
dispatcher's concurrency limits once its claim is released.

A worker whose ``chat()`` returns before any turn runs (credentials
unresolved, the agent failed to initialise) charges its own failure
(``record_no_turn``) before exiting 1, mirroring the ``-Q`` branch
(``sys.exit(1)  # credentials or agent init failed``). An exit 1 with no board
write there would reach the reaper's burst breaker, and those failures are
fleet-wide by nature, so every card spawned in that tick would give up on its
first attempt. Charged by the worker with ``NO_TURN_ERROR`` (which
``check_respawn_guard``'s ``_RESPAWN_BLOCKER_RE`` does not match), the card
returns to ``ready`` with the failure counted, staying retryable up to its
retry limit without feeding the breaker (gke-labs/kube-agents#3505).

No board write reaches chat without feeding the guard: ``commented`` is not a
kind the notifier posts. The ``crashed`` event the charge writes is, and it is
what tells the thread the run failed.

The comment names the reason when there is one. ``_init_agent`` catches the
exception that refused the agent (a context window below Hermes' minimum, a
bad model name) and prints it to the worker's log only; the image's edit to
its ``except`` keeps it on the CLI object, and ``no_turn_comment`` puts its
text, its lines joined into one, redacted and clipped (``init_error_text``),
in the comment. Before
that, every no-turn comment said "agent init or runtime credentials
unresolved", the platform agent relayed it, and a user chased credentials for
a stale context-window cache (gke-labs/kube-agents#8943). A credentials
failure raises nothing there (``_ensure_runtime_credentials`` returns
``False``), so its comment keeps the generic text.

The fifth fix: an exhausted budget threw its summary away (2026-11-06)
----------------------------------------------------------------------
Thirteen of sixteen blocked cards in one customer evaluation died on the
iteration budget, and the retries started cold every time
(gke-labs/kube-agents#4902). The path already does most of the work:
``_resolve_budget_fallback`` (``agent/turn_finalizer.py``) sees the budget
spent, asks the model for a closing summary and discards any tool call in the
answer (``_handle_max_iterations``), and charges the card ``timed_out`` through
``_record_task_failure``. What it never did was keep the summary. The run
closed with ``summary`` empty, no comment went on the card, ``tasks.result``
stayed ``NULL``, and the next worker's prompt showed the attempt as one error
line, ``Iteration budget exhausted (N/M)``.

``persist_budget_handoff`` saves it, from the ``finalize_turn`` insert that
runs right after that fallback and so has ``final_response`` in hand. The text
becomes the run's ``summary``, upstream's own hand-off column: ``hermes kanban
show`` prints it as "Latest summary", and ``build_worker_context`` puts it
under "Prior attempts on this task" in the retry worker's prompt, which is
what makes the retry warm. The same text goes on the card as a comment,
``budget_handoff_comment``, for the thread. ``tasks.result`` stays ``NULL``:
upstream reserves it for a completion and reads the run summary in its place.

Three guards shape it. The write is conditioned on the worker's own run row
being closed by the budget charge (``budget_charge_landed``): that charge
passes no ``expected_run_id``, so a worker that blocked its card, carried on,
and then ran out of budget finds its own run closed ``blocked`` and the charge
on somebody else's, and writes nothing. The text is the model's, never a
rewrite: ``budget_handoff`` takes the summary when the call produced one,
else the newest assistant row with visible text, else a fixed line saying
there was none; ``handle_max_iterations`` never returns an empty string (a
failed call yields its own "couldn't summarize" line), so the transcript, not
the return value, says whether the call succeeded (``summary_call_failed``).
And the comment is withheld when the text names a GitHub pull request URL:
``check_respawn_guard`` reads a card's recent comments for one and holds the
card for a day as ``active_pr``, which is the opposite of a warm retry; the
run summary, which that guard does not read, carries the hand-off alone. The
text also goes through the board redactor (``redact_store_text``, injected by
the insert) before the summary write, as every other kanban writer's text
does through ``apply_credential_redaction``'s prologue: a closing summary that
quotes a token from a tool result must not leave that token in the run row
``hermes kanban show`` prints and the retry's prompt renders. The 90%
checkpoint upstream injects already asks a kanban worker for a
``kanban_comment`` hand-off; this module does not touch that prompt, it covers
the wall after it.

What is deliberately *not* excluded is the halt nudge. It fires during a cron run
too — ``kanban_stop_nudge_enabled()`` is on whenever ``HERMES_KANBAN_TASK`` is
set, and upstream interpolates that id straight into the text — so the run is
told by name to complete a card it will be refused. That wastes at most two
turns and is upstream's behaviour in its own stop guard either way, and the two
answers are wanted in opposite directions: for the board write, a wrong "yes,
cron" is free (skip a record, never write a wrong one), while for the nudge it
would silence the fix on an unrelated worker, which is the whole thing this
module exists to prevent.
"""

from __future__ import annotations

import logging
import os

try:  # In the image, /opt/hermes is on sys.path.
    from tools.kanban_ownership import in_cron_run, is_delegated_child
except ImportError:  # Local unittest discovery: the patches dir is top-level.
    from kanban_ownership import in_cron_run, is_delegated_child

try:  # Installed at /opt/hermes/gateway/kanban_handoff_clip.py by the Dockerfile.
    from gateway.kanban_handoff_clip import clip_handoff
except ImportError:  # Local unittest discovery: the patches dir is top-level.
    from kanban_handoff_clip import clip_handoff

logger = logging.getLogger(__name__)

# Mirrors ``agent.kanban_stop._DEFAULT_MAX_ATTEMPTS``. Duplicated rather than
# imported so this module stays importable on a host without Hermes, which is
# what lets the tests run outside the image.
DEFAULT_MAX_NUDGES = 2

OUTCOME = "timed_out"

#: How ``_record_task_failure`` closes the run when this charge trips the
#: breaker, instead of ``OUTCOME``.
TRIPPED_OUTCOME = "gave_up"

#: ``_record_task_failure`` stores ``error[:500]`` on the run it closes.
RECORDED_ERROR_MAX_CHARS = 500

DETECTOR = "kanban_guardrail_exit"

#: The kind ``block_task`` files a rate-limit exhaustion under. It is in
#: ``hermes_cli.kanban_db.VALID_BLOCK_KINDS`` and is the one upstream's tool
#: docstring reserves for "this might clear on its own".
RATE_LIMIT_BLOCK_KIND = "transient"

#: ``FailoverReason`` values, as ``result["failure_reason"]`` spells them, that
#: mean the provider throttled the call rather than the task being broken.
#: ``billing`` is absent on purpose: a credit wall does not clear on its own and
#: is not blocked ``transient``.
RATE_LIMIT_FAILURE_REASONS = frozenset({"rate_limit"})

#: The loop's ``_turn_exit_reason`` when the retry loop ends with no response.
RETRIES_EXHAUSTED_EXIT_REASON = "all_retries_exhausted_no_response"

#: How the block reason opens, so a human or a classifier can find it.
RATE_LIMIT_REASON_PREFIX = "provider rate limit: API retries exhausted"

#: Stands in for the provider text when none was captured.
RATE_LIMIT_REASON_NO_TEXT = "no provider error text was captured"

#: Longest block reason written. ``_summarize_api_error`` already truncates the
#: provider text to 1000 characters; this bounds a caller that hands us more.
BLOCK_REASON_MAX_CHARS = 1000

#: The attribute the loop's error handler stashes ``(reason, summary)`` on, for
#: the finalize_turn site.
LAST_API_FAILURE_ATTR = "_kube_last_api_failure"

#: The dispatcher's environment: the card this worker owns, its run row, and
#: the goal-mode flag.
TASK_ENV = "HERMES_KANBAN_TASK"
RUN_ID_ENV = "HERMES_KANBAN_RUN_ID"
GOAL_MODE_ENV = "HERMES_KANBAN_GOAL_MODE"
DB_ENV = "HERMES_KANBAN_DB"

#: The value ``_default_spawn`` sets ``HERMES_KANBAN_GOAL_MODE`` to for a
#: goal-mode card; anything else, including unset, is a normal worker.
GOAL_MODE_ON = "1"

#: How the loop spells a model that stopped with a plain-text answer:
#: ``text_response(finish_reason=<x>)``.
TEXT_RESPONSE_EXIT_PREFIX = "text_response"

#: How ``last_failure_error`` opens. It is what an operator reads first (the
#: CLI shows 160 characters), so it says what happened before it says why.
#: Neither may contain "protocol violation" (upstream's
#: ``_protocol_violation_streak`` counts it) or a word ``_RESPAWN_BLOCKER_RE``
#: matches (``auth…``, ``quota``, ``403``…), which would park the card as an
#: auth blocker. The retry worker also reads this text, under "Prior
#: attempts"; it describes and does not instruct, because an instruction there
#: would change what the retry worker does.
MISSING_TERMINAL_LEAD = "worker ended without a terminal kanban call"
TEXT_RESPONSE_LEAD = "model replied in text and made no terminal kanban call"

#: What a text-response exit leaves behind, for the operator.
TEXT_RESPONSE_CONSEQUENCE = (
    " The card was not closed and the reply was not saved as its result."
)

#: The chat path's exit codes for a kanban worker's failed turn, mirroring
#: ``cli.py``'s ``_run_quiet_single_query``: 1 for a failed result, and
#: ``hermes_cli.kanban_db.KANBAN_RATE_LIMIT_EXIT_CODE`` (75, duplicated so the
#: module imports without Hermes; the verifier pins it) for a rate limit.
FAILED_TURN_EXIT_CODE = 1
RATE_LIMIT_EXIT_CODE = 75

#: ``failure_reason`` values the chat path exits ``RATE_LIMIT_EXIT_CODE`` for.
#: The quiet path also sends ``billing`` there; the chat path does not, because
#: exit 75 respawns the card every cooldown with no limit. See the docstring.
RATE_LIMIT_EXIT_REASONS = RATE_LIMIT_FAILURE_REASONS

#: Stands in for a failed result that carries no ``failure_reason``
#: (content-policy blocks, invalid-response exhaustion, overflow partials).
UNCLASSIFIED_FAILURE_REASON = "unclassified"

#: How a failed chat-path turn's charge is booked: the run's outcome and the
#: event kind. ``crashed`` is what the reaper books for the same worker exiting
#: 1, so the run history reads the same whichever of the two recorded it, and
#: upstream's diagnostics already treat it as "the worker got off the ground
#: but died; read the log". The notifier posts upstream's line for it, "worker
#: crashed (pid gone); dispatcher will retry", and on Slack with a waking
#: subscription the creator's wake explains it. ``timed_out`` would post
#: "timed out (max_runtime=0s)", which is false.
FAILED_TURN_OUTCOME = "crashed"

#: The charge's error text, which ``_record_task_failure`` writes to
#: ``last_failure_error``, the run and the event. Fixed text on purpose: the
#: provider's message (``litellm.AuthenticationError``, "quota", "billing")
#: would match ``check_respawn_guard``'s ``_RESPAWN_BLOCKER_RE`` and park the
#: card in ``ready`` for good. It must also never contain "protocol violation"
#: (``_protocol_violation_streak`` counts that). The retry worker reads it
#: under "Prior attempts", so it describes and does not instruct. It does not
#: promise the comment exists: that write comes after the charge and can fail
#: on its own. The verifier
#: checks it against the pinned tree's real pattern.
FAILED_TURN_ERROR = (
    "worker turn failed and the run ended; any comment this run left on the "
    "card carries the error Hermes reported"
)

#: The comment a failed chat-path turn leaves on its card. It describes and does
#: not instruct: the retry worker reads it under the card's comments.
FAILED_TURN_COMMENT = (
    "Run {run} ended on a failed model turn (failure_reason={reason}). The run "
    "counts as a failure toward the card's retry limit, and the worker exited "
    "with code {code}. Error: {text}"
)

#: Longest error text put in that comment. Hermes has already summarised it
#: (``_summarize_api_error`` truncates at 1000 characters).
FAILED_TURN_COMMENT_MAX_CHARS = 1000

#: Who the comment is from when the worker has no ``HERMES_PROFILE`` (the
#: dispatcher always sets it; ``kanban_comment`` defaults its author to it).
PROFILE_ENV = "HERMES_PROFILE"
FAILED_TURN_COMMENT_AUTHOR = DETECTOR

#: The attribute the chat-render site leaves on the CLI object for the
#: single-query exit in ``cli.py``: the exit code.
EXIT_CODE_ATTR = "_kube_kanban_exit_code"

#: The exit code a kanban worker leaving before any turn ran exits with.
#: Matches the -Q branch's exit 1 for agent-init or credential failure.
NO_TURN_EXIT_CODE = 1

#: Outcome booked for a no-turn exit. Matches FAILED_TURN_OUTCOME.
NO_TURN_OUTCOME = "crashed"

#: Failure reason recorded in the event payload for a no-turn exit.
NO_TURN_FAILURE_REASON = "no_turn"

#: The charge's error text for a no-turn worker. Fixed text: check_respawn_guard's
#: _RESPAWN_BLOCKER_RE must not match it, and it must not contain "protocol violation".
NO_TURN_ERROR = (
    "worker exited before any turn ran and the run ended; any comment this run "
    "left on the card carries details"
)

#: The comment left on a card when a worker exits before any turn ran and
#: no init error was caught (a credentials failure raises none).
NO_TURN_COMMENT = (
    "Run {run} ended before any turn ran (agent init or runtime credentials "
    "unresolved). The run counts as a failure toward the card's retry limit, "
    "and the worker exited with code {code}."
)

#: The comment when ``_init_agent`` caught the exception that refused the agent.
NO_TURN_INIT_ERROR_COMMENT = (
    "Run {run} ended before any turn ran: the agent failed to initialize: "
    "{reason} The run counts as a failure toward the card's retry limit, and "
    "the worker exited with code {code}."
)

#: The CLI attribute the image's ``_init_agent`` edit leaves the exception on.
INIT_ERROR_ATTR = "_kube_agent_init_error"

#: How much of the init error's text the comment carries, after redaction.
INIT_ERROR_MAX_CHARS = 400

#: What ends a clipped init error.
INIT_ERROR_ELLIPSIS = "..."

NO_TURN_COMMENT_AUTHOR = DETECTOR

#: The attribute marked on the CLI object when a turn is rendered in chat.
TURN_SEEN_ATTR = "_kube_kanban_turn_seen"

#: The outcomes upstream's budget charge (``_record_kanban_budget_exhausted``
#: in ``agent/turn_finalizer.py``, through ``_record_task_failure``) closes
#: the worker's run with: ``timed_out``, or ``gave_up`` on the attempt that
#: trips the breaker. The hand-off is written only onto a run closed by one of
#: them; any other closed outcome means something else ended this run.
BUDGET_EXHAUSTED_OUTCOMES = frozenset({OUTCOME, TRIPPED_OUTCOME})

#: Longest hand-off text persisted, as the run summary and in the comment.
#: ``build_worker_context`` shows a prior attempt's summary capped at 4 KiB
#: (``_CTX_MAX_FIELD_BYTES``) and a comment at 2 KiB, so more is never read
#: by the retry; the summary call's own output is far shorter in practice.
#: Cut with ``clip_handoff``, on whitespace, so a trailing URL stays whole.
BUDGET_HANDOFF_MAX_CHARS = 4000

#: Stands in when neither the summary call nor the transcript left any
#: assistant text to hand off. Written anyway: the run then still says, on the
#: card, that it ended on the budget with nothing to carry forward.
BUDGET_HANDOFF_NO_TEXT = "the worker produced no summary before the run ended"

#: Where the hand-off text came from: the closing summary the budget fallback
#: asked for, the newest assistant text in the transcript when that call
#: failed or was not made, or nothing.
HANDOFF_SOURCE_SUMMARY = "summary"
HANDOFF_SOURCE_TRANSCRIPT = "transcript"
HANDOFF_SOURCE_NONE = "none"

#: The comment the hand-off leaves on the card. It describes and does not
#: instruct: the retry worker reads it under the card's comments.
#: ``{consequence}`` is ``HANDOFF_CONSEQUENCES[outcome]``: what the charge did
#: to the card, which differs between a counted failure and the one that
#: tripped the limit. ``{origin}`` is one of ``HANDOFF_ORIGINS`` and
#: ``{text}`` is the model's own text, verbatim, last so a reader who wants
#: only the hand-off can stop at the framing. "The next worker on this card"
#: is true for both outcomes: a counted failure's retry, or the run an
#: unblock starts.
BUDGET_HANDOFF_COMMENT = (
    "Run {run} ended on an exhausted iteration budget ({used}/{maximum}). "
    "{consequence} {origin}\n\n{text}"
)
HANDOFF_CONSEQUENCES = {
    OUTCOME: "The run counts as a failure toward the card's retry limit.",
    TRIPPED_OUTCOME: (
        "It was the card's last permitted failure: the card is blocked until "
        "someone unblocks it."
    ),
}
HANDOFF_ORIGINS = {
    HANDOFF_SOURCE_SUMMARY: (
        "Hand-off from the worker's own closing summary, saved for the next "
        "worker on this card:"
    ),
    HANDOFF_SOURCE_TRANSCRIPT: (
        "The closing summary call produced nothing, so this is the worker's last "
        "written answer, saved for the next worker on this card:"
    ),
    HANDOFF_SOURCE_NONE: "Nothing was left to hand off:",
}

#: Who the comment is from when the worker has no ``HERMES_PROFILE``.
BUDGET_HANDOFF_COMMENT_AUTHOR = DETECTOR

#: The shape of a transcript row: its role key, the two roles read here, and
#: the content-part key a list-shaped ``content`` carries its text under.
MESSAGE_ROLE_KEY = "role"
MESSAGE_CONTENT_KEY = "content"
ASSISTANT_ROLE = "assistant"
USER_ROLE = "user"
MESSAGE_TEXT_PART_KEY = "text"

#: Printed for the run when the worker has none.
UNKNOWN_RUN_ID = "?"

_HALT_SUFFIX = (
    "\n\n[System: `{tool}` is exhausted for the rest of this run "
    "({code}) — every further call will be blocked, so do not try again. "
    "Write up what you already have and call `kanban_complete`, or call "
    "`kanban_block` if what you have is genuinely unusable.]"
)
# The halt hermes_cli/permission_refusal_stop.py raises: the tool is not
# exhausted, the change is refused, and the card closes with that fact.
PERMISSION_REFUSAL_HALT_CODE = "permission_refusal_halt"
_REFUSAL_HALT_SUFFIX = (
    "\n\n[System: the command policy refused this change — a permission "
    "boundary, not an error to work around. Do not try another route. "
    "If the card asked for a pull request, propose the change through "
    "`submit-suggestion` and `kanban_complete` with the refusal quoted; "
    "otherwise call `kanban_block(kind=\"needs_input\", reason=...)` now with "
    "what was refused, quoting the policy's message, and a note that the "
    "change can be proposed as a pull request if the requester wants one.]"
)


def guardrail_halt_nudge(build_nudge, *, messages, attempts, decision):
    """Return the follow-up for a kanban worker whose turn a guardrail halted.

    ``build_nudge`` is ``agent.kanban_stop.build_kanban_stop_nudge``, injected so
    this module never imports Hermes. It already returns ``None`` when the guard
    should not fire — not a kanban worker, a terminal tool was already called, or
    the nudge budget is spent — and those are exactly the cases where the caller
    should fall through to the original ``break``.

    Returns ``None`` on any failure. A broken nudge must never wedge a worker;
    the old exit path is always the safe answer.
    """
    try:
        base = build_nudge(messages=messages, attempts=attempts)
    except Exception:
        return None
    if not base:
        return None
    tool = getattr(decision, "tool_name", None) or "that tool"
    code = getattr(decision, "code", None) or "tool guardrail"
    if code == PERMISSION_REFUSAL_HALT_CODE:
        return base + _REFUSAL_HALT_SUFFIX
    return base + _HALT_SUFFIX.format(tool=tool, code=code)


def missing_terminal_error(turn_exit_reason, stop_nudges=None) -> str:
    """The ``last_failure_error`` text: what happened and how the turn ended.

    ``stop_nudges`` is ``agent._kanban_stop_nudges``, the count of synthetic
    "finish on the board" turns the worker got. It is reported rather than
    assumed: upstream's stop nudge goes silent after any ``kanban_complete``
    attempt, refused ones included, so a text exit can follow zero or one
    nudges as easily as two. The halt nudge shares the counter.
    """
    reason = str(turn_exit_reason)
    text_response = reason.startswith(TEXT_RESPONSE_EXIT_PREFIX)
    lead = TEXT_RESPONSE_LEAD if text_response else MISSING_TERMINAL_LEAD
    detail = f"turn_exit_reason={reason}"
    if stop_nudges is not None:
        detail += f"; kanban nudges sent: {stop_nudges}"
    consequence = TEXT_RESPONSE_CONSEQUENCE if text_response else ""
    return f"{lead} ({detail}).{consequence}"


def should_record_missing_terminal(
    *,
    task_id,
    interrupted,
    failed,
    iteration_limit_fallback,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
) -> bool:
    """Whether this exit is one ``record_missing_terminal_call`` should look at.

    A cheap pre-filter, not the verdict: it rules out the exits that are somebody
    else's business, and ``record_missing_terminal_call`` then asks the board
    whether the card is actually still ``running``. Deliberately says nothing
    about the transcript — see the docstring for what that cost.

    ``goal_mode`` defaults to reading ``HERMES_KANBAN_GOAL_MODE`` from the
    environment; ``cron_run`` and ``delegated_child`` default to the predicates
    in ``tools/kanban_ownership.py``, which read
    ``tools.cron_run_scope.current_cron_job()`` and
    ``agent.delegation_context.is_delegated_child_context()`` respectively.

    Every uncertain answer is ``False`` — this function's verdict never writes to
    a board it cannot justify. Both ownership predicates are asked with
    ``on_unknown=True`` for exactly that reason: they name the contexts that must
    *not* record, so an unreadable one has to answer "somebody else's card".
    """
    if not task_id:
        return False
    if interrupted or failed or iteration_limit_fallback:
        # Interrupts are the caller's business, ``failed`` turns belong to the
        # single-query sites (most never reach finalize_turn at all, and on the
        # chat path failed_turn_exit_code is what makes them exit nonzero),
        # and the iteration-budget path records its own failure immediately
        # above this check.
        return False
    return not card_is_somebody_elses(
        goal_mode=goal_mode, cron_run=cron_run, delegated_child=delegated_child
    )


def card_is_somebody_elses(*, goal_mode, cron_run, delegated_child) -> bool:
    """Whether ``HERMES_KANBAN_TASK`` names a card this turn may not terminate.

    The one exclusion chain both board-writing predicates in this module share,
    so the next context that must not write is added in one place. Each
    argument is the caller's own answer, or ``None`` to read the process:
    ``delegated_child`` and ``cron_run`` default to the predicates in
    ``tools/kanban_ownership.py``, asked with ``on_unknown=True`` because a
    reader that raises must not let this charge or block a card somebody else
    is working; ``goal_mode`` defaults to the flag the dispatcher sets.
    """
    if delegated_child is None:
        delegated_child = is_delegated_child(on_unknown=True)
    if delegated_child:
        # task_id here is the PARENT's card, inherited through the shared
        # process. The child owns no card and must not touch that one.
        return True
    if cron_run is None:
        cron_run = in_cron_run(on_unknown=True)
    if cron_run:
        # task_id here is the DISPATCHER's card, inherited: this run has none of
        # its own and may not terminate that one. See the docstring.
        return True
    if goal_mode is None:
        goal_mode = os.environ.get(GOAL_MODE_ENV) == GOAL_MODE_ON
    return bool(goal_mode)


def task_is_still_running(conn, task_id: str, run_id=None) -> bool:
    """Whether the board still shows this card as ``running`` — under
    ``run_id``, when one is given.

    ``kanban_complete`` moves it to ``done`` and ``kanban_block`` to ``blocked``,
    so anything else means a terminal tool ran and the transcript check was
    wrong — most plausibly because compaction dropped the tool call out of
    ``messages``. A ``running`` card whose ``current_run_id`` is not ``run_id``
    belongs to a newer worker: this one's run already ended. ``run_id=None``
    asks nothing about the run, as ``expected_run_id=None`` does upstream.
    """
    try:
        row = conn.execute(
            "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    try:
        status, current_run_id = row["status"], row["current_run_id"]
    except (TypeError, IndexError, KeyError):
        status, current_run_id = row[0], row[1]
    if str(status or "") != "running":
        return False
    return run_id is None or current_run_id == run_id


def record_missing_terminal_call(
    *,
    task_id: str,
    turn_exit_reason,
    connect,
    record_failure,
    block_task=None,
    last_api_failure=None,
    run_id=None,
    stop_nudges=None,
) -> bool:
    """Charge a leaked exit to the card's failure budget. Returns whether it did.

    ``connect`` is ``hermes_cli.kanban_db_connect.connect`` and ``record_failure``
    is ``hermes_cli.kanban_db_dispatch._record_task_failure``, both injected. The
    ``release_claim`` / ``end_run`` pair is the same one the iteration-budget
    path uses: the card is still ``running`` with an open run, and this hands
    both back. Upstream's ``_record_task_failure`` closes whatever run is
    current, so the charge is conditioned on this worker's own run
    (``run_id``, ``HERMES_KANBAN_RUN_ID``): ``apply_kanban_guardrail_exit``
    gives it an ``expected_run_id`` that it checks inside its own write
    transaction, as ``block_task`` does, and a card running under a newer
    worker's run is left alone. The read before it answers the common case
    without a write; the check inside the transaction covers a hand-over
    between the two. ``_record_task_failure``'s own return means "tripped the
    breaker", not "wrote", so whether the charge landed is read back from the
    board (``charge_landed``): this worker's own run row, closed with this
    charge's outcome and error text, and nothing else.

    ``stop_nudges`` (``agent._kanban_stop_nudges``) is reported in the error
    text; see ``missing_terminal_error``.

    One exit is not charged but blocked: ``all_retries_exhausted_no_response``
    when ``last_api_failure`` (the ``(reason, summary)`` pair the loop's error
    handler stashed) says the last failure was a rate limit and ``block_task``
    (``hermes_cli.kanban_db.block_task``) was given. That is
    ``record_rate_limit_block``; see the module docstring for why a 429 is a
    reason on the board rather than a count against the card.

    ``event_payload_extra`` reaches only the ``gave_up`` event, on the attempt
    that trips the breaker — the per-attempt ``timed_out`` event carries a fixed
    ``{error, failures}`` payload. So the exit reason has to travel in the error
    *text* to be legible on every attempt, which is what
    ``missing_terminal_error`` is for; the structured copy is a convenience for
    the one event a human is most likely to read.
    """
    if block_task is not None and is_rate_limit_exhaustion(
        turn_exit_reason, last_api_failure
    ):
        failure_reason, error_text = last_api_failure
        return record_rate_limit_block(
            task_id=task_id,
            failure_reason=failure_reason,
            error_text=error_text,
            connect=connect,
            block_task=block_task,
            run_id=run_id,
        )
    conn = connect()
    try:
        if not task_is_still_running(conn, task_id, run_id):
            return False
        error = missing_terminal_error(turn_exit_reason, stop_nudges)
        record_failure(
            conn,
            task_id,
            error=error,
            outcome=OUTCOME,
            release_claim=True,
            end_run=True,
            expected_run_id=run_id,
            event_payload_extra={
                "turn_exit_reason": str(turn_exit_reason),
                "detector": DETECTOR,
            },
        )
        return charge_landed(conn, task_id, run_id, error)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def charge_landed(conn, task_id: str, run_id, error: str, outcome=OUTCOME) -> bool:
    """Whether the charge just attempted was written, read back from the board.

    With ``run_id``, the answer is this worker's own run row: closed with
    ``outcome`` (default ``OUTCOME``; ``TRIPPED_OUTCOME`` when the charge
    tripped the breaker)
    and this charge's error text. The card's status cannot answer it: a
    charge refused because the card changed hands leaves it ``running`` under
    the newer run, and that worker can close the card before this read, so
    "not running" says nothing about who moved it. Without ``run_id`` there is
    no row to ask, and the card leaving ``running`` is the best signal. A read
    that fails answers ``False``: say nothing was recorded rather than claim it.
    """
    if run_id is None:
        return not task_is_still_running(conn, task_id)
    try:
        row = conn.execute(
            "SELECT outcome, error FROM task_runs WHERE id = ? AND task_id = ?",
            (run_id, task_id),
        ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    try:
        run_outcome, run_error = row["outcome"], row["error"]
    except (TypeError, IndexError, KeyError):
        run_outcome, run_error = row[0], row[1]
    return run_outcome in (outcome, TRIPPED_OUTCOME) and run_error == error[
        :RECORDED_ERROR_MAX_CHARS
    ]


def is_rate_limit_failure(failure_reason) -> bool:
    """Whether a ``failure_reason`` names a provider throttle, not a task error."""
    return str(failure_reason or "") in RATE_LIMIT_FAILURE_REASONS


def is_rate_limit_exhaustion(turn_exit_reason, last_api_failure) -> bool:
    """Whether a retries-exhausted exit was the retry loop losing to a 429.

    ``last_api_failure`` is the ``(reason, summary)`` pair the loop's error
    handler stashes on the agent after every classified failure. Anything but a
    two-item pair whose reason is a rate limit answers ``False``, which keeps
    the other six leaking exits on the ``timed_out`` path.
    """
    if str(turn_exit_reason) != RETRIES_EXHAUSTED_EXIT_REASON:
        return False
    try:
        failure_reason, _ = last_api_failure
    except (TypeError, ValueError):
        return False
    return is_rate_limit_failure(failure_reason)


def rate_limit_block_reason(failure_reason, error_text) -> str:
    """The reason written on the card: what happened, then the provider's text.

    The text is what ``_summarize_api_error`` produced, already redacted and
    truncated by upstream; the bound here covers a caller that hands us more.
    """
    text = " ".join(str(error_text or "").split()) or RATE_LIMIT_REASON_NO_TEXT
    return (
        f"{RATE_LIMIT_REASON_PREFIX} (failure_reason={failure_reason}): "
        f"{text[:BLOCK_REASON_MAX_CHARS]}"
    )


def worker_run_id(environ=None):
    """This worker's dispatcher run id, or ``None`` when unset or unparseable.

    Mirrors ``tools.kanban_tools._worker_run_id``: passing it as
    ``expected_run_id`` pins the block to the run the dispatcher opened, so a
    worker that has been superseded cannot block a card someone else now holds.
    """
    env = os.environ if environ is None else environ
    raw = env.get(RUN_ID_ENV)
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def should_block_rate_limited(
    *,
    task_id,
    failure_reason,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
) -> bool:
    """Whether a rate-limited exit is one this worker may block its card for.

    The exclusions are ``should_record_missing_terminal``'s, for the same
    reasons: a delegated child or a cron run holds somebody else's task id, and
    a goal-mode card is owned by the goal loop (whose ``kanban_block`` refuses
    ``transient``). ``failed`` is not consulted: this predicate exists for the
    ``failed=True`` return that the finalize_turn backstop rules out.
    """
    if not task_id:
        return False
    if not is_rate_limit_failure(failure_reason):
        return False
    return not card_is_somebody_elses(
        goal_mode=goal_mode, cron_run=cron_run, delegated_child=delegated_child
    )


def record_rate_limit_block(
    *,
    task_id: str,
    failure_reason,
    error_text,
    connect,
    block_task,
    run_id=None,
) -> bool:
    """Block the card with the provider's 429 text. Returns whether it did.

    ``connect`` is ``hermes_cli.kanban_db_connect.connect`` and ``block_task`` is
    ``hermes_cli.kanban_db.block_task``, both injected. The board is consulted
    first, as everywhere in this module: a card no longer ``running`` was moved
    by a terminal tool or by the other site, and is left alone. ``block_task``
    itself re-checks under its write transaction and returns ``False`` when the
    card or its run moved in between.
    """
    conn = connect()
    try:
        if not task_is_still_running(conn, task_id):
            return False
        return bool(
            block_task(
                conn,
                task_id,
                reason=rate_limit_block_reason(failure_reason, error_text),
                kind=RATE_LIMIT_BLOCK_KIND,
                expected_run_id=run_id,
            )
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _default_connect(db_path=None):
    """The board opener: ``hermes_cli.kanban_db_connect.connect`` since the
    v2026.9.14 split of ``kanban_db``, else the pre-split
    ``hermes_cli.kanban_db.connect`` (the split module only forwards that name
    through a revert-scheduled compat shim)."""
    try:
        from hermes_cli.kanban_db_connect import connect
    except ImportError:
        from hermes_cli.kanban_db import connect
    if db_path is not None:
        from pathlib import Path
        p = Path(db_path).expanduser()
        return lambda: connect(p)
    return connect


def block_rate_limited_worker(
    result,
    *,
    connect=None,
    block_task=None,
    environ=None,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
) -> bool:
    """The ``cli.py`` site (``_run_quiet_single_query``): block the card for a
    ``failed`` rate-limit result. The chat site, ``_chat_render_turn`` in
    ``hermes_cli/cli_chat_turn_mixin.py``, calls this same function on the
    turn result.

    ``result`` is what ``run_conversation`` returned. Anything that is not a
    ``failed`` dict with a rate-limit ``failure_reason`` is not this function's
    business and returns ``False`` without touching the board. ``connect``
    defaults to :func:`_default_connect` and ``block_task`` to
    ``hermes_cli.kanban_db.block_task``, imported here so the module stays
    importable on a host without Hermes.
    """
    if not isinstance(result, dict) or not result.get("failed"):
        return False
    env = os.environ if environ is None else environ
    task_id = env.get(TASK_ENV)
    failure_reason = result.get("failure_reason")
    if goal_mode is None:
        goal_mode = env.get(GOAL_MODE_ENV) == GOAL_MODE_ON
    if not should_block_rate_limited(
        task_id=task_id,
        failure_reason=failure_reason,
        goal_mode=goal_mode,
        cron_run=cron_run,
        delegated_child=delegated_child,
    ):
        return False
    if connect is None:
        connect = _default_connect(env.get(DB_ENV))
    if block_task is None:
        from hermes_cli import kanban_db as _kb

        block_task = _kb.block_task
    return record_rate_limit_block(
        task_id=task_id,
        failure_reason=failure_reason,
        error_text=result.get("error"),
        connect=connect,
        block_task=block_task,
        run_id=worker_run_id(env),
    )


def failed_turn_exit_code(
    result,
    *,
    environ=None,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
):
    """The exit code a kanban worker's failed chat-path turn should leave with.

    ``None`` means "not this function's business, exit as the chat path always
    has": the result did not fail, the process is not a kanban worker, or the
    card is somebody else's (the exclusion chain the board writes share).
    Otherwise it is what ``_run_quiet_single_query`` would exit with for the
    same result, except ``billing``: ``RATE_LIMIT_EXIT_CODE`` for a rate limit,
    ``FAILED_TURN_EXIT_CODE`` for everything else, ``billing`` included. See
    the module docstring for why ``billing`` does not get 75 here.
    """
    if not isinstance(result, dict) or not result.get("failed"):
        return None
    env = os.environ if environ is None else environ
    if not env.get(TASK_ENV):
        return None
    if goal_mode is None:
        goal_mode = env.get(GOAL_MODE_ENV) == GOAL_MODE_ON
    if card_is_somebody_elses(
        goal_mode=goal_mode, cron_run=cron_run, delegated_child=delegated_child
    ):
        return None
    if str(result.get("failure_reason") or "") in RATE_LIMIT_EXIT_REASONS:
        return RATE_LIMIT_EXIT_CODE
    return FAILED_TURN_EXIT_CODE


def failed_turn_comment(*, run_id, failure_reason, error_text, exit_code) -> str:
    """The comment body: which run, the classified reason, the exit, the error."""
    text = " ".join(str(error_text or "").split()) or RATE_LIMIT_REASON_NO_TEXT
    return FAILED_TURN_COMMENT.format(
        run=run_id if run_id is not None else "?",
        reason=failure_reason or UNCLASSIFIED_FAILURE_REASON,
        code=exit_code,
        text=text[:FAILED_TURN_COMMENT_MAX_CHARS],
    )


def record_failed_turn(
    *,
    task_id: str,
    run_id,
    comment: str,
    author: str,
    failure_reason,
    failure_retryable,
    connect,
    add_comment,
    record_failure,
    error: str = FAILED_TURN_ERROR,
    outcome: str = FAILED_TURN_OUTCOME,
) -> bool:
    """Charge the failed run to the card, then comment the reason. Returns
    whether the charge landed.

    ``connect`` is ``hermes_cli.kanban_db_connect.connect``, ``add_comment`` is
    ``hermes_cli.kanban_db.add_comment`` and ``record_failure`` is
    ``hermes_cli.kanban_db_dispatch._record_task_failure``, all injected.
    Nothing is written unless the card is still ``running`` under this
    worker's run, and the charge is conditioned on that run again inside
    ``_record_task_failure``'s own transaction (``expected_run_id``, the
    keyword ``apply_kanban_guardrail_exit`` adds), so a card that changed hands
    in between is left to its new worker.

    The charge carries ``FAILED_TURN_ERROR`` (or ``error``), fixed text that
    ``check_respawn_guard`` cannot mistake for an auth or quota blocker. The
    comment carries the reason, ``failure_reason`` and the error Hermes
    summarised, and is written only when ``charge_landed`` confirms the charge,
    because it says the run counted as a failure. A charge refused inside its
    transaction (the card changed hands after the read above) leaves no
    comment on a card a newer run now owns. A comment that fails to write
    leaves the charge standing, which is why ``FAILED_TURN_ERROR`` does not
    promise one.

    With no run id (``HERMES_KANBAN_RUN_ID`` unset or unparseable, so a
    hand-launched or misconfigured worker) nothing is written. Without it
    neither the read nor ``_record_task_failure``'s ``expected_run_id`` can
    tell this worker's run from another's, and the charge would book whichever
    run is current and release another worker's claim, putting two workers on
    one card. The exit falls back to the reaper, as without this patch.
    """
    if run_id is None:
        turn_kind = "no-turn run" if failure_reason == NO_TURN_FAILURE_REASON else "turn"
        logger.warning(
            "kanban: task %s's %s failed in a worker with no run id "
            "(HERMES_KANBAN_RUN_ID unset or unparseable); not charging it, "
            "so the reaper settles the exit",
            task_id,
            turn_kind,
        )
        return False
    conn = connect()
    try:
        if not task_is_still_running(conn, task_id, run_id):
            return False
        record_failure(
            conn,
            task_id,
            error=error,
            outcome=outcome,
            release_claim=True,
            end_run=True,
            expected_run_id=run_id,
            event_payload_extra={
                "failure_reason": str(failure_reason or UNCLASSIFIED_FAILURE_REASON),
                "failure_retryable": failure_retryable,
                "detector": DETECTOR,
            },
        )
        if not charge_landed(
            conn, task_id, run_id, error, outcome=outcome
        ):
            return False
        try:
            add_comment(conn, task_id, author, comment)
        except Exception:
            label = "no-turn" if failure_reason == NO_TURN_FAILURE_REASON else "failed-turn"
            logger.debug("%s comment for task %s failed", label, task_id, exc_info=True)
        return True
    finally:
        try:
            conn.close()
        except Exception:
            pass


def close_failed_chat_turn(
    result,
    *,
    connect=None,
    add_comment=None,
    record_failure=None,
    environ=None,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
):
    """The chat-render site: settle a failed kanban turn on the board and
    return the exit code. ``None`` leaves the exit alone.

    Runs after ``block_rate_limited_worker`` at the same site. A rate limit
    gets its exit code and nothing else, because the transient block (or the
    board having moved on) already says why. Every other failed result gets
    ``record_failed_turn``: a counted ``crashed`` charge that hands the card
    back to ``ready``, then a comment with the reason once the charge landed. The exit code is
    returned either way. When the charge landed the card is no longer
    ``running`` and the reaper skips it, so the code only matters when the
    charge was refused or failed; then the reaper books the exit as it would
    without this patch (``crashed``, counted, through its burst breaker).
    """
    env = os.environ if environ is None else environ
    code = failed_turn_exit_code(
        result,
        environ=env,
        goal_mode=goal_mode,
        cron_run=cron_run,
        delegated_child=delegated_child,
    )
    if code is None or code == RATE_LIMIT_EXIT_CODE:
        return code
    run_id = worker_run_id(env)
    try:
        if connect is None:
            connect = _default_connect(env.get(DB_ENV))
        if add_comment is None:
            from hermes_cli import kanban_db as _kb

            add_comment = _kb.add_comment
        if record_failure is None:
            from hermes_cli.kanban_db_dispatch import _record_task_failure

            record_failure = _record_task_failure
        landed = record_failed_turn(
            task_id=env.get(TASK_ENV),
            run_id=run_id,
            comment=failed_turn_comment(
                run_id=run_id,
                failure_reason=result.get("failure_reason"),
                error_text=result.get("error"),
                exit_code=code,
            ),
            author=env.get(PROFILE_ENV) or FAILED_TURN_COMMENT_AUTHOR,
            failure_reason=result.get("failure_reason"),
            failure_retryable=result.get("failure_retryable"),
            connect=connect,
            add_comment=add_comment,
            record_failure=record_failure,
        )
        if not landed:
            # Not landed covers a card that moved on, a charge refused inside
            # its transaction, and a read-back that failed; the line names no
            # cause because it cannot tell them apart.
            logger.info(
                "kanban task %s run %s: failed-turn charge not confirmed on the "
                "board; exiting %s",
                env.get(TASK_ENV),
                run_id,
                code,
            )
    except Exception:
        logger.debug("failed-turn charge for task %s failed", env.get(TASK_ENV), exc_info=True)
    return code


def _default_redact(text: str) -> str:
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(text, force=True, redact_url_credentials=True)


def init_error_text(error, *, redact=None) -> str:
    """``error``'s text as one redacted, clipped line for a card comment; "" when
    there is nothing to say or redaction is unavailable, so the comment never
    carries unredacted text."""
    if error is None:
        return ""
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    if not lines:
        return ""
    try:
        text = (redact or _default_redact)(" ".join(lines))
    except Exception:
        logger.debug("init error redaction failed; comment carries no reason", exc_info=True)
        return ""
    if len(text) > INIT_ERROR_MAX_CHARS:
        text = text[: INIT_ERROR_MAX_CHARS - len(INIT_ERROR_ELLIPSIS)].rstrip() + INIT_ERROR_ELLIPSIS
    return text


def no_turn_comment(*, run_id, exit_code, init_error=None, redact=None) -> str:
    """The comment body for a no-turn worker: run, reason, exit code."""
    run = run_id if run_id is not None else "?"
    reason = init_error_text(init_error, redact=redact)
    if reason:
        if not reason.endswith((".", "!", "?")):
            reason += "."
        return NO_TURN_INIT_ERROR_COMMENT.format(run=run, reason=reason, code=exit_code)
    return NO_TURN_COMMENT.format(run=run, code=exit_code)


def record_no_turn(
    *,
    task_id: str,
    run_id,
    comment: str,
    author: str,
    connect,
    add_comment,
    record_failure,
) -> bool:
    """Charge the no-turn exit to the card, then comment the reason. Returns
    whether the charge landed.
    """
    return record_failed_turn(
        task_id=task_id,
        run_id=run_id,
        comment=comment,
        author=author,
        failure_reason=NO_TURN_FAILURE_REASON,
        failure_retryable=True,
        connect=connect,
        add_comment=add_comment,
        record_failure=record_failure,
        error=NO_TURN_ERROR,
        outcome=NO_TURN_OUTCOME,
    )


def close_no_turn_chat(
    *,
    connect=None,
    add_comment=None,
    record_failure=None,
    environ=None,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
    init_error=None,
    redact=None,
):
    """The single-query exit site: settle a kanban worker whose chat() ran no
    turn and return the exit code (1). Returns None for non-kanban workers or
    cards that belong to somebody else. ``init_error`` is the exception
    ``_init_agent`` caught, if any; the comment names it.
    """
    env = os.environ if environ is None else environ
    task_id = env.get(TASK_ENV)
    if not task_id:
        return None
    if goal_mode is None:
        goal_mode = env.get(GOAL_MODE_ENV) == GOAL_MODE_ON
    if card_is_somebody_elses(
        goal_mode=goal_mode, cron_run=cron_run, delegated_child=delegated_child
    ):
        return None
    code = NO_TURN_EXIT_CODE
    run_id = worker_run_id(env)
    try:
        if connect is None:
            connect = _default_connect(env.get(DB_ENV))
        if add_comment is None:
            from hermes_cli import kanban_db as _kb

            add_comment = _kb.add_comment
        if record_failure is None:
            from hermes_cli.kanban_db_dispatch import _record_task_failure

            record_failure = _record_task_failure
        landed = record_no_turn(
            task_id=task_id,
            run_id=run_id,
            comment=no_turn_comment(
                run_id=run_id,
                exit_code=code,
                init_error=init_error,
                redact=redact,
            ),
            author=env.get(PROFILE_ENV) or NO_TURN_COMMENT_AUTHOR,
            connect=connect,
            add_comment=add_comment,
            record_failure=record_failure,
        )
        if not landed:
            logger.info(
                "kanban task %s run %s: no-turn charge not confirmed on the "
                "board; exiting %s",
                task_id,
                run_id,
                code,
            )
    except Exception:
        logger.debug("no-turn charge for task %s failed", task_id, exc_info=True)
    return code


def _message_text(content) -> str:
    """The visible text of an assistant row's ``content``: a string as is, a
    list of parts by their ``text`` keys joined, anything else nothing."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                text = part.get(MESSAGE_TEXT_PART_KEY)
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(part, str):
                parts.append(part)
        return "\n".join(parts)
    return ""


def _rows(messages) -> list:
    try:
        return list(messages) if messages else []
    except TypeError:
        return []


def _is_row(row, role) -> bool:
    return isinstance(row, dict) and row.get(MESSAGE_ROLE_KEY) == role


def summary_call_failed(messages, summary_request) -> bool:
    """Whether the budget fallback's summary call left no answer.

    ``handle_max_iterations`` (``agent/chat_completion_helpers.py``) appends
    the request, ``MAX_ITERATIONS_SUMMARY_REQUEST``, as a user row, and on a
    usable answer appends that answer as an assistant row after it. It never
    returns an empty string: two empty answers yield its fixed "couldn't
    generate a summary" line and an exception its "couldn't summarize. Error:
    ..." line, so ``final_response`` alone cannot tell a summary from a
    failure. The transcript can: a failed call leaves the request as the
    newest row. ``summary_request`` is that text, handed in by the caller so
    this module stays importable without Hermes; with none, nothing is judged
    failed.
    """
    if not summary_request:
        return False
    rows = _rows(messages)
    if not rows or not _is_row(rows[-1], USER_ROLE):
        return False
    return _message_text(rows[-1].get(MESSAGE_CONTENT_KEY)).strip() == str(summary_request).strip()


def budget_handoff(final_response, messages=None, summary_request=None):
    """``(text, source)``: the partial conclusions to persist when the
    iteration budget ran out, and where they came from.

    ``final_response`` is what ``_resolve_budget_fallback`` left: the summary
    ``_handle_max_iterations`` asked the model for (any tool call in the
    answer discarded), or a composed answer a verification gate had withheld.
    It is the hand-off (``HANDOFF_SOURCE_SUMMARY``) unless it is empty or the
    transcript shows the summary call failed (``summary_call_failed``); then
    the newest assistant row in ``messages`` that carries visible text stands
    in (``HANDOFF_SOURCE_TRANSCRIPT``), so a worker that had already written
    up part of its findings hands those on rather than Hermes's line about
    the failed call. Newlines are kept: the summary is prose the retry worker
    and the operator read. With nothing at all, ``BUDGET_HANDOFF_NO_TEXT``
    and ``HANDOFF_SOURCE_NONE``. Bounded at ``BUDGET_HANDOFF_MAX_CHARS`` on a
    whitespace boundary (``clip_handoff``), so a trailing URL stays whole.
    """
    rows = _rows(messages)
    text = "" if summary_call_failed(rows, summary_request) else str(final_response or "").strip()
    source = HANDOFF_SOURCE_SUMMARY
    if not text:
        source = HANDOFF_SOURCE_TRANSCRIPT
        for row in reversed(rows):
            if _is_row(row, ASSISTANT_ROLE):
                text = _message_text(row.get(MESSAGE_CONTENT_KEY)).strip()
                if text:
                    break
    if not text:
        return BUDGET_HANDOFF_NO_TEXT, HANDOFF_SOURCE_NONE
    return clip_handoff(text, BUDGET_HANDOFF_MAX_CHARS), source


def budget_handoff_text(final_response, messages=None, summary_request=None) -> str:
    """The text half of :func:`budget_handoff`."""
    return budget_handoff(final_response, messages, summary_request)[0]


def budget_handoff_comment(
    *,
    run_id,
    api_call_count,
    max_iterations,
    text,
    source=HANDOFF_SOURCE_SUMMARY,
    outcome=OUTCOME,
) -> str:
    """The comment body: which run, how much of the budget it used, what the
    charge did to the card (``outcome``: a counted ``timed_out`` or the
    ``gave_up`` that blocked it), where the hand-off came from, the hand-off."""
    return BUDGET_HANDOFF_COMMENT.format(
        run=run_id if run_id is not None else UNKNOWN_RUN_ID,
        used=api_call_count,
        maximum=max_iterations,
        consequence=HANDOFF_CONSEQUENCES.get(outcome, HANDOFF_CONSEQUENCES[OUTCOME]),
        origin=HANDOFF_ORIGINS.get(source, HANDOFF_ORIGINS[HANDOFF_SOURCE_SUMMARY]),
        text=text,
    )


def should_persist_budget_handoff(
    *,
    task_id,
    iteration_limit_fallback,
    interrupted,
    failed,
    goal_mode=None,
    cron_run=None,
    delegated_child=None,
) -> bool:
    """Whether this exit is a budget exhaustion whose hand-off this worker may
    write to the card.

    The mirror image of ``should_record_missing_terminal``: that predicate
    hands the iteration-budget path off to upstream's own charge, and this one
    takes only that path. ``iteration_limit_fallback`` is upstream's
    ``budget_exhausted`` predicate, computed by the caller from the same
    expression. The exclusions are the module's usual chain; every uncertain
    answer is ``False``.
    """
    if not task_id or not iteration_limit_fallback:
        return False
    if interrupted or failed:
        return False
    return not card_is_somebody_elses(
        goal_mode=goal_mode, cron_run=cron_run, delegated_child=delegated_child
    )


def budget_charge_outcome(conn, task_id: str, run_id):
    """The outcome upstream's budget charge closed this worker's own run with,
    or ``None`` when it did not.

    ``_record_kanban_budget_exhausted`` calls ``_record_task_failure`` with no
    ``expected_run_id``, so it closes whatever run is current. If that was this
    worker's run, the row is closed with one of ``BUDGET_EXHAUSTED_OUTCOMES``
    (``timed_out``, or ``gave_up`` on the attempt that tripped the limit) and
    the hand-off describes it truthfully. Any other outcome on the row
    (``blocked``, ``completed``) means this run ended on its own terms earlier
    and the card moved on; an open row means the charge did not land (upstream
    logs and continues). Both answer ``None``: write nothing.
    """
    try:
        row = conn.execute(
            "SELECT outcome FROM task_runs WHERE id = ? AND task_id = ?",
            (run_id, task_id),
        ).fetchone()
    except Exception:
        # A read that fails answers None, as everywhere in this module, but
        # loudly: the hand-off is lost and the retry starts cold.
        logger.warning(
            "budget hand-off for task %s run %s: could not read the run row", task_id, run_id,
            exc_info=True,
        )
        return None
    if row is None:
        return None
    try:
        outcome = row["outcome"]
    except (TypeError, IndexError, KeyError):
        outcome = row[0]
    outcome = str(outcome or "")
    return outcome if outcome in BUDGET_EXHAUSTED_OUTCOMES else None


def budget_charge_landed(conn, task_id: str, run_id) -> bool:
    """Whether upstream's budget charge closed this worker's own run."""
    return budget_charge_outcome(conn, task_id, run_id) is not None


def persist_budget_handoff(
    *,
    task_id: str,
    run_id,
    api_call_count,
    max_iterations,
    text: str,
    connect,
    add_comment,
    author=None,
    source=HANDOFF_SOURCE_SUMMARY,
    withhold_comment=None,
    redact=None,
) -> bool:
    """Save the hand-off of a run that exhausted its budget. Returns whether
    the summary landed.

    ``redact`` is ``agent.credential_redaction.redact_store_text``, injected
    like the other Hermes callables: every other writer that puts worker text
    on the board (``complete_task``'s ``summary``, ``add_comment``'s ``body``)
    goes through it, by the prologue ``apply_credential_redaction`` gives
    them, and the ``UPDATE`` below is a writer too. It runs on the text before
    the summary write, so the run row never holds a token the comment would
    have had removed; with none given the text is written as it is.

    Two writes, in this order. First the text becomes the run's ``summary``,
    the column upstream reserves for a worker's hand-off: ``hermes kanban
    show`` prints the newest one as the card's "Latest summary"
    (``latest_summary``), and ``build_worker_context`` renders it under
    "Prior attempts on this task" in the retry worker's prompt, which is what
    lets the retry start warm. Then the same text goes on the card as a
    comment, framed by ``budget_handoff_comment`` with ``source``, for the
    comment thread an operator or a front-end reads. ``tasks.result`` is left
    alone: upstream's contract is that it holds a completion's result and
    stays ``NULL`` otherwise, and the views read the run summary in its place.

    ``withhold_comment`` is a predicate on the text; when it answers ``True``
    the comment is not written and the summary alone carries the hand-off.
    The caller passes upstream's respawn-guard pattern for it:
    ``check_respawn_guard`` (``hermes_cli/kanban_db_dispatch.py``) reads every
    comment on the card from the last day and holds the card in ``ready``, as
    ``active_pr``, when one names a GitHub pull request URL. A closing summary
    of a worker that was reviewing or filing a pull request names that URL as
    a matter of course, and a comment carrying it would park the card for a
    day instead of letting the retry start warm. The run summary is not read
    by that guard.

    ``connect`` is ``hermes_cli.kanban_db_connect.connect`` and ``add_comment``
    is ``hermes_cli.kanban_db.add_comment``, both injected. The summary write
    is conditioned on the row being this worker's run, closed by upstream's
    charge (``budget_charge_landed``) and carrying no summary yet; the
    ``UPDATE`` repeats both conditions so a second pass, or a hand-over between
    the read and the write, changes nothing. The connection is autocommit
    (``isolation_level=None``), as every ``kanban_db`` connection is, so the
    single-statement write needs no transaction of its own. A comment that
    fails to write leaves the summary standing: the summary is the hand-off,
    the comment is its echo. A write that fails outright is logged at
    WARNING, as upstream logs its own charge failing: the retry starts cold
    and the log is the only place that says so.

    With no run id (``HERMES_KANBAN_RUN_ID`` unset or unparseable) nothing is
    written, for the reason ``record_failed_turn`` gives: without it no row can
    be told to be this worker's.
    """
    if run_id is None:
        logger.warning(
            "kanban: task %s exhausted its iteration budget in a worker with no "
            "run id (HERMES_KANBAN_RUN_ID unset or unparseable); not saving a "
            "hand-off, because no run row can be told to be this worker's",
            task_id,
        )
        return False
    if author is None:
        author = os.environ.get(PROFILE_ENV) or BUDGET_HANDOFF_COMMENT_AUTHOR
    if redact is not None:
        text = redact(text)
    conn = connect()
    try:
        outcome = budget_charge_outcome(conn, task_id, run_id)
        if outcome is None:
            return False
        placeholders = ",".join("?" for _ in BUDGET_EXHAUSTED_OUTCOMES)
        cursor = conn.execute(
            "UPDATE task_runs SET summary = ? WHERE id = ? AND task_id = ? "
            "AND summary IS NULL AND outcome IN (" + placeholders + ")",
            (text, run_id, task_id, *sorted(BUDGET_EXHAUSTED_OUTCOMES)),
        )
        if getattr(cursor, "rowcount", 0) != 1:
            return False
        try:
            if withhold_comment is not None and withhold_comment(text):
                logger.info(
                    "kanban task %s run %s: budget hand-off saved as the run summary "
                    "only; the comment is withheld because the text names a pull "
                    "request URL the dispatcher's respawn guard would hold the card on",
                    task_id,
                    run_id,
                )
            else:
                add_comment(
                    conn,
                    task_id,
                    author,
                    budget_handoff_comment(
                        run_id=run_id,
                        api_call_count=api_call_count,
                        max_iterations=max_iterations,
                        text=text,
                        source=source,
                        outcome=outcome,
                    ),
                )
        except Exception:
            logger.warning("budget hand-off comment for task %s failed", task_id, exc_info=True)
        return True
    except Exception:
        logger.warning("budget hand-off for task %s run %s failed", task_id, run_id, exc_info=True)
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass

